"""常驻 vm_agent 对访客机监听程序（ocrswc Core）的启停、暂停与账号核验控制。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)

_DEFAULT_ENDPOINTS = {
    "status": ("GET", "/api/agent/relay/status"),
    "start": ("POST", "/api/agent/relay/start"),
    "pause": ("POST", "/api/agent/relay/pause"),
    "resume": ("POST", "/api/agent/relay/resume"),
    "stop": ("POST", "/api/agent/relay/stop"),
    "recheck": ("POST", "/api/agent/relay/recheck"),
    "switch_account": ("POST", "/api/agent/relay/switch-account"),
}

# 任务还在监听程序里执行，不能当成最终结果。
_PENDING_JOB = {"QUEUED", "RUNNING", "PENDING"}
_FAILED_JOB = {"FAILED", "CANCELLED", "CANCELED", "ERROR"}

# 控制中心进程已在，但还没点「开始监听」。
_IDLE_STATES = {"", "idle", "stopped", "not_started"}
# 这些状态再等一会儿，不要误调开始监听。
_WAIT_STATES = {"starting", "rechecking", "stopping"}
_RETRY_START_CODES = {"not_ready", "control_timeout"}


class RelayController:
    """探测本机监听程序状态，并在未运行时系统拉起、在运行时调用本机控制接口。"""

    def __init__(self, config: dict[str, Any]) -> None:
        raw = config.get("relay")
        cfg = raw if isinstance(raw, dict) else {}
        self._start_cmd = _parse_cmd(cfg.get("start_cmd"))
        self._workdir = str(cfg.get("workdir") or "").strip()
        self._process_names = {
            str(item).strip().lower()
            for item in (cfg.get("process_names") or [])
            if str(item).strip()
        }
        self._cmd_keywords = [
            str(item).strip().lower()
            for item in (cfg.get("cmd_line_keywords") or [])
            if str(item).strip()
        ]
        self._control_url = str(cfg.get("control_url") or "http://127.0.0.1:8765").strip().rstrip("/")
        self._control_token = str(cfg.get("control_token") or "").strip()
        self._stop_timeout = max(5.0, float(cfg.get("stop_timeout_sec") or 30.0))
        custom_ep = cfg.get("endpoints") if isinstance(cfg.get("endpoints"), dict) else {}
        self._endpoints = dict(_DEFAULT_ENDPOINTS)
        for key, (default_method, default_path) in _DEFAULT_ENDPOINTS.items():
            val = str(custom_ep.get(key) or "").strip()
            if val:
                self._endpoints[key] = (default_method, val if val.startswith("/") else f"/{val}")
        extra_preserve = cfg.get("upgrade_preserve")
        self._upgrade_preserve = [
            str(item).strip()
            for item in (extra_preserve or [])
            if str(item).strip()
        ]
        self._op_lock = asyncio.Lock()
        self._launched_pid: int | None = None

    def is_running(self) -> bool:
        """探测监听程序是否在本机运行（心跳使用，不阻塞）。"""
        return bool(self._find_pids())

    async def ensure_process_started(self) -> dict[str, Any]:
        """仅确保 ocrswc 进程已拉起，不立即发送「开始监听」指令（供开机编排按序启动）。"""
        async with self._op_lock:
            pids = await asyncio.to_thread(self._find_pids)
            if pids:
                return {
                    "ok": True,
                    "code": "already_running",
                    "message": f"监听程序进程已在运行 (pids={pids})",
                    "relay_state": "running",
                }
            return await asyncio.to_thread(self._launch_process)

    async def handle_command(self, cmd_type: str) -> dict[str, Any]:
        """串行执行监听控制指令，并发请求直接返回 busy。"""
        if self._op_lock.locked():
            return _err("busy", "上一条监听控制指令正在执行，请稍后再试")
        async with self._op_lock:
            if cmd_type == "cmd.start_relay":
                return await self._start_or_resume()
            if cmd_type == "cmd.pause_relay":
                return await self._pause()
            if cmd_type in ("cmd.stop_relay", "cmd.restart_relay"):
                # restart 是旧指令：只做优雅退出，不再拉起。
                return await self._stop()
            if cmd_type == "cmd.recheck_relay_account":
                return await self._recheck()
            if cmd_type == "cmd.switch_relay_account":
                return await self._switch_account()
            return _err("unsupported_command", f"未知监听指令 {cmd_type}")

    async def upgrade_ocrswc(
        self,
        payload: dict[str, Any],
        *,
        token: str = "",
        on_status: Any = None,
    ) -> dict[str, Any]:
        """下载校验后替换监听程序；失败则还原 backup_prev 并回滚。"""
        if self._op_lock.locked():
            return _err("busy", "上一条监听控制指令正在执行，请稍后再试")
        async with self._op_lock:
            return await self._upgrade_ocrswc_locked(payload, token=token, on_status=on_status)

    async def _upgrade_ocrswc_locked(
        self,
        payload: dict[str, Any],
        *,
        token: str,
        on_status: Any,
    ) -> dict[str, Any]:
        from agent.relay_upgrade import (
            apply_staging,
            backup_workdir,
            cleanup_backup,
            download_and_stage_ocrswc,
            restore_backup,
        )

        version = str(payload.get("version") or "").strip()
        download_url = str(payload.get("download_url") or "").strip()
        sha256 = str(payload.get("sha256") or "").strip().lower()
        size_bytes = int(payload.get("size_bytes") or 0)
        workdir = Path(self._workdir) if self._workdir else None
        current_version = await self._current_relay_version()

        async def _emit(stage: str, progress: int = 0, error: str = "") -> None:
            if on_status is None:
                return
            result = on_status(
                stage=stage,
                progress=progress,
                error=error,
                current_version=current_version,
                target_version=version,
            )
            if asyncio.iscoroutine(result):
                await result

        if workdir is None or not workdir.is_dir():
            msg = "vm_agent 未配置有效的 relay.workdir，无法升级监听程序"
            await _emit("failed", error=msg)
            return _err("workdir_missing", msg)

        try:
            await _emit("downloading", 0)
            loop = asyncio.get_running_loop()

            def _progress(pct: int) -> None:
                if on_status is None:
                    return
                asyncio.run_coroutine_threadsafe(
                    _emit("downloading", pct),
                    loop,
                )

            expected_exe = Path(self._start_cmd[0]).name if self._start_cmd else ""
            staging_dir = await asyncio.to_thread(
                download_and_stage_ocrswc,
                version=version,
                download_url=download_url,
                sha256=sha256,
                size_bytes=size_bytes,
                token=token,
                expected_exe=expected_exe,
                on_progress=_progress,
            )
            top_items = sorted(p.name for p in staging_dir.iterdir())
            logger.info(
                "监听升级包下载与 SHA256 校验通过: version=%s staging=%s top=%s",
                version,
                staging_dir,
                top_items,
            )
            await _emit("verifying", 100)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "下载或校验监听升级包失败"
            logger.warning("监听升级包下载或校验失败: %s", msg)
            await _emit("failed", error=msg)
            return _err("download_failed", msg)

        # 同时用进程扫描（含工作目录/子进程树）和本机控制接口双判定运行态，避免遗漏未登记的进程名
        initial_pids = await asyncio.to_thread(self._find_upgrade_pids)
        status_ok, _http, status_data = await asyncio.to_thread(self._call_control, "status", 3.0)
        was_running = bool(initial_pids) or status_ok
        was_listening = False
        was_paused = False
        logger.info(
            "监听升级准备替换: workdir=%s was_running=%s pids=%s status_ok=%s",
            workdir,
            was_running,
            initial_pids,
            status_ok,
        )
        if was_running:
            state = str((status_data or {}).get("relay_state") or "").strip().lower() if status_ok else ""
            was_listening = state == "running"
            was_paused = state == "paused"
            logger.info("升级前监听状态: relay_state=%s，开始优雅停止", state or "unknown")
            await _emit("restarting", 100)
            stopped = await self._stop_for_upgrade()
            if not stopped.get("ok"):
                msg = str(stopped.get("message") or "停止监听程序失败")
                logger.warning("升级前停止监听程序失败: %s", msg)
                await _emit("failed", error=msg)
                return stopped
            logger.info("旧版监听程序已完全退出，开始备份与替换")

        replaced = False
        try:
            await asyncio.to_thread(backup_workdir, workdir, self._upgrade_preserve)
            await asyncio.to_thread(apply_staging, staging_dir, workdir, self._upgrade_preserve)
            replaced = True
            after_items = sorted(p.name for p in workdir.iterdir())
            logger.info("监听程序文件替换完成: workdir=%s items=%s", workdir, after_items)
        except Exception as exc:  # noqa: BLE001
            msg = f"替换监听程序文件失败：{exc}"
            logger.exception(msg)
            if replaced or (workdir / "backup_prev").is_dir():
                try:
                    await asyncio.to_thread(restore_backup, workdir, self._upgrade_preserve)
                except Exception:  # noqa: BLE001
                    logger.exception("替换失败后回滚也失败")
            if was_running:
                await self._relaunch_after_upgrade(was_listening, was_paused)
            await _emit("failed", error=msg)
            return _err("replace_failed", msg)

        if not was_running:
            await asyncio.to_thread(cleanup_backup, workdir)
            logger.info("监听程序升级完成（原为未运行状态，不自动拉起）: version=%s", version)
            await _emit("succeeded", 100)
            return {
                "ok": True,
                "code": "upgraded",
                "message": f"监听程序已升级至 {version}",
                "relay_state": "stopped",
            }

        logger.info("文件替换完成，正在拉起新版监听程序并探活…")
        launched = await self._relaunch_after_upgrade(was_listening, was_paused)
        if launched.get("ok"):
            await asyncio.to_thread(cleanup_backup, workdir)
            logger.info("监听程序升级并探活成功: version=%s state=%s", version, launched.get("relay_state"))
            await _emit("succeeded", 100)
            return {
                "ok": True,
                "code": "upgraded",
                "message": str(launched.get("message") or f"监听程序已升级至 {version}"),
                "relay_state": str(launched.get("relay_state") or ""),
            }

        fail_msg = str(launched.get("message") or "新版监听程序启动失败")
        logger.warning("监听升级探活失败，开始回滚: %s", fail_msg)
        await self._kill_relay_pids()
        try:
            await asyncio.to_thread(restore_backup, workdir, self._upgrade_preserve)
        except Exception as exc:  # noqa: BLE001
            msg = f"{fail_msg}；回滚失败：{exc}"
            await _emit("failed", error=msg)
            return _err("rollback_failed", msg)
        relaunched = await self._relaunch_after_upgrade(was_listening, was_paused)
        if relaunched.get("ok"):
            await _emit("rolled_back", 0, fail_msg)
            return _err("rolled_back", fail_msg)
        msg = f"{fail_msg}；旧版重新拉起也失败：{relaunched.get('message') or ''}"
        await _emit("failed", error=msg)
        return _err("rollback_relaunch_failed", msg)

    async def _current_relay_version(self) -> str:
        ok, _http, data = await asyncio.to_thread(self._call_control, "status", 3.0)
        if not ok or not isinstance(data, dict):
            return ""
        for key in ("relay_version", "desktop_version", "version"):
            val = str(data.get(key) or "").strip()
            if val:
                return val
        return ""

    async def _stop_for_upgrade(self) -> dict[str, Any]:
        """升级前先调用 stop 安全停止采集，确认停采后按目录与进程树彻底关闭驻留进程。"""
        pids = await asyncio.to_thread(self._find_upgrade_pids)
        await asyncio.to_thread(self._call_control, "stop", 15.0)
        # /api/agent/relay/stop 仅停止采集、控制中心进程继续驻留：
        # 轮询最多 8 秒确认采集已安全停止（或进程已自行退出），无需白等 30 秒超时。
        stop_wait = time.monotonic() + min(8.0, self._stop_timeout)
        while time.monotonic() < stop_wait:
            if not await asyncio.to_thread(self._find_upgrade_pids):
                await asyncio.sleep(1.0)
                return {"ok": True}
            ok, _http, data = await asyncio.to_thread(self._call_control, "status", 2.0)
            if not ok:
                break
            state = str((data or {}).get("relay_state") or "").strip().lower()
            if state in _IDLE_STATES:
                break
            await asyncio.sleep(0.4)
        denied = await self._kill_relay_pids()
        if await self._wait_pids_gone(6.0):
            await asyncio.sleep(1.2)
            return {"ok": True}
        left = await asyncio.to_thread(self._find_upgrade_pids)
        if denied:
            return _err(
                "stop_access_denied",
                f"无权限关闭监听进程 {denied}（可能监听程序以管理员身份运行而 vm_agent 为普通权限）",
            )
        return _err(
            "stop_timeout",
            f"监听程序未能在升级前完全退出（残留 PID: {left}）",
        )

    async def _wait_pids_gone(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            pids = await asyncio.to_thread(self._find_upgrade_pids)
            if not pids:
                return True
            await asyncio.sleep(0.4)
        return not bool(await asyncio.to_thread(self._find_upgrade_pids))

    async def _kill_relay_pids(self) -> list[int]:
        """终止监听程序及其整棵子进程树，返回因权限不足无法终止的 PID 列表。"""
        denied: list[int] = []
        pids = await asyncio.to_thread(self._find_upgrade_pids)
        logger.info("准备关闭监听相关进程树: %s", pids)
        # 先优雅 terminate（从子到父反序）
        for pid in reversed(pids):
            try:
                psutil.Process(pid).terminate()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                if pid not in denied:
                    denied.append(pid)
                logger.warning("terminate 监听进程被拒绝访问 pid=%s", pid)
        await asyncio.sleep(1.2)
        # 仍存活的强制 kill + Windows taskkill /T /F 兜底
        still = await asyncio.to_thread(self._find_upgrade_pids)
        for pid in reversed(still):
            try:
                psutil.Process(pid).kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                if pid not in denied:
                    denied.append(pid)
                logger.warning("kill 监听进程被拒绝访问 pid=%s", pid)
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(pid)],
                        capture_output=True,
                        timeout=5,
                    )
                except Exception:  # noqa: BLE001
                    pass
        self._launched_pid = None
        await self._wait_pids_gone(5.0)
        await asyncio.sleep(1.0)
        # 复检确实仍活着的 denied PID
        alive_set = set(await asyncio.to_thread(self._find_upgrade_pids))
        return [p for p in denied if p in alive_set]

    async def _relaunch_after_upgrade(self, was_listening: bool, was_paused: bool) -> dict[str, Any]:
        launched = await asyncio.to_thread(self._launch_process)
        if not launched.get("ok"):
            return launched
        ready = await self._wait_relay_ready(30.0)
        if not ready.get("ok"):
            return ready
        if was_listening:
            started = await self._begin_listening()
            if not started.get("ok"):
                return started
            return started
        if was_paused:
            started = await self._begin_listening()
            if started.get("ok"):
                paused = await self._pause()
                if paused.get("ok"):
                    return paused
            return started if not started.get("ok") else ready
        return ready

    async def _wait_relay_ready(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + max(5.0, timeout)
        last_message = "新版监听程序启动后控制接口未就绪"
        while time.monotonic() < deadline:
            pids = await asyncio.to_thread(self._find_pids)
            if not pids:
                last_message = "新版监听程序启动后进程已退出"
                await asyncio.sleep(0.5)
                continue
            ok, http, data = await asyncio.to_thread(self._call_control, "status", 3.0)
            if ok:
                state = str(data.get("relay_state") or "").strip().lower()
                return {
                    "ok": True,
                    "code": "ready",
                    "message": "监听程序已就绪",
                    "relay_state": state or "idle",
                }
            if http == 404:
                return _err("status_api_missing", "监听程序未提供状态接口 /api/agent/relay/status")
            last_message = str(data.get("message") or last_message)
            await asyncio.sleep(0.5)
        return _err("ready_timeout", last_message)

    async def _start_or_resume(self) -> dict[str, Any]:
        """拉起控制中心后，再调监听程序内部的「开始监听」。"""
        pids = await asyncio.to_thread(self._find_pids)
        if not pids:
            launched = await asyncio.to_thread(self._launch_process)
            if not launched.get("ok"):
                return launched
        return await self._begin_listening()

    async def _begin_listening(self) -> dict[str, Any]:
        """进程在不代表已在采集。按本机状态恢复、幂等或调用开始监听。"""
        deadline = time.monotonic() + self._stop_timeout
        last_message = "监听程序已拉起，但本机控制接口未就绪"
        last_state = ""
        while time.monotonic() < deadline:
            ok, http, data = await asyncio.to_thread(self._call_control, "status", 4.0)
            if not ok:
                if http == 404:
                    return _err(
                        "start_api_missing",
                        "监听程序未提供开始监听接口 /api/agent/relay/start",
                    )
                last_message = str(data.get("message") or last_message)
                await asyncio.sleep(0.5)
                continue
            state = str(data.get("relay_state") or "").strip().lower()
            last_state = state
            if state == "running":
                return {
                    "ok": True,
                    "code": "already_running",
                    "message": "监听程序已在运行中",
                    "relay_state": "running",
                }
            if state == "paused":
                return await self._resume_listening()
            if state in _WAIT_STATES:
                await asyncio.sleep(0.5)
                continue
            if state not in _IDLE_STATES:
                return _err("unexpected_state", f"监听程序状态为 {state}，未执行开始监听")
            started = await self._request_start()
            if started.get("ok") or started.get("code") not in _RETRY_START_CODES:
                return started
            last_message = str(started.get("message") or last_message)
            await asyncio.sleep(0.5)
        if last_state == "starting":
            return _err("not_ready", "监听程序已打开，但一直停留在启动中，未确认开始监听")
        return _err("control_unreachable", last_message)

    async def _request_start(self) -> dict[str, Any]:
        """调用监听程序内部的开始监听（等价于控制中心「启动中转」）。"""
        ok, http, data = await asyncio.to_thread(self._call_control, "start", 20.0)
        if not ok:
            if http == 404:
                return _err(
                    "start_api_missing",
                    "监听程序未提供开始监听接口 /api/agent/relay/start",
                )
            return _err(
                str(data.get("code") or "control_error"),
                str(data.get("message") or f"开始监听失败（HTTP {http}）"),
            )
        if data.get("ok", True) is False:
            return _err(
                str(data.get("code") or "start_failed"),
                str(data.get("message") or "开始监听失败"),
            )
        state = str(data.get("relay_state") or "starting").strip().lower() or "starting"
        code = str(data.get("code") or ("already_running" if state == "running" else "started"))
        logger.info("已请求开始监听 code=%s state=%s", code, state)
        return {
            "ok": True,
            "code": code,
            "message": str(data.get("message") or "已开始监听"),
            "relay_state": state,
        }

    async def _resume_listening(self) -> dict[str, Any]:
        res_ok, res_code, res_data = await asyncio.to_thread(self._call_control, "resume", 10.0)
        if not res_ok or res_data.get("ok", True) is False:
            return _err(
                str(res_data.get("code") or "control_error"),
                str(res_data.get("message") or f"恢复监听失败（HTTP {res_code}）"),
            )
        return {
            "ok": True,
            "code": "resumed",
            "message": str(res_data.get("message") or "已恢复监听采集与发送"),
            "relay_state": str(res_data.get("relay_state") or "running"),
        }

    async def _pause(self) -> dict[str, Any]:
        pids = await asyncio.to_thread(self._find_pids)
        if not pids:
            return _err("relay_not_running", "监听程序未运行，无法暂停")
        ok, code, data = await asyncio.to_thread(self._call_control, "pause", 20.0)
        if not ok:
            return _err(
                str(data.get("code") or "control_error"),
                str(data.get("message") or f"暂停监听失败（HTTP {code}）"),
            )
        return {
            "ok": True,
            "code": str(data.get("code") or "paused"),
            "message": str(data.get("message") or "已暂停采集与发送，网关连接已保留"),
            "relay_state": str(data.get("relay_state") or "paused"),
        }

    async def _stop(self) -> dict[str, Any]:
        """通知监听程序优雅退出。不结束控制中心，也不再拉起。"""
        pids = await asyncio.to_thread(self._find_pids)
        if not pids:
            return _err("relay_not_running", "监听程序未运行，无法停止")
        ok, code, data = await asyncio.to_thread(self._call_control, "stop", 20.0)
        if not ok or data.get("ok", True) is False:
            return _err(
                str(data.get("code") or "stop_failed"),
                str(data.get("message") or f"停止监听失败（HTTP {code}）"),
            )
        return {
            "ok": True,
            "code": str(data.get("code") or "stopping"),
            "message": str(data.get("message") or "正在安全退出监听程序"),
            "relay_state": str(data.get("relay_state") or "stopping"),
        }

    async def _recheck(self) -> dict[str, Any]:
        pids = await asyncio.to_thread(self._find_pids)
        if not pids:
            return _err("relay_not_running", "监听程序未运行，无法核验账号")
        ok, code, data = await asyncio.to_thread(self._call_control, "recheck", 15.0)
        if not ok or (data.get("ok", True) is False and not _is_pending_job(data)):
            return _err(
                str(data.get("code") or "recheck_failed"),
                str(data.get("message") or f"重新核验账号失败（HTTP {code}）"),
            )
        if _is_pending_job(data):
            return await self._wait_job(_job_id(data), "重新核验账号")
        return _account_result(data, success_message="账号核验一致", failure_message="账号核验未通过")

    async def _switch_account(self) -> dict[str, Any]:
        """不提交目标微信号。省略请求体，由监听程序读取当前登录号。"""
        pids = await asyncio.to_thread(self._find_pids)
        if not pids:
            return _err("relay_not_running", "监听程序未运行，无法读取登录微信号")
        ok, code, data = await asyncio.to_thread(
            self._call_control,
            "switch_account",
            15.0,
            include_body=False,
        )
        if not ok or (data.get("ok", True) is False and not _is_pending_job(data)):
            return _err(
                str(data.get("code") or "switch_failed"),
                str(data.get("message") or f"更换监控账号失败（HTTP {code}）"),
            )
        if _is_pending_job(data):
            result = await self._wait_job(_job_id(data), "更换监控账号")
        else:
            result = _account_result(data, success_message="更换监控账号成功", failure_message="更换监控账号未通过")
        if result.get("ok") and not str(result.get("relay_state") or "").strip():
            result["relay_state"] = "stopped"
        return result

    async def _wait_job(self, job_id: str, action_name: str) -> dict[str, Any]:
        """QUEUED / RUNNING 只表示还在处理。job_status 为 COMPLETED 才交回控制台。"""
        if not job_id:
            return _err("job_id_missing", f"{action_name}已受理，但没有返回任务编号")
        path = "/api/agent/relay/jobs/" + urllib.parse.quote(job_id, safe="")
        deadline = time.monotonic() + max(self._stop_timeout, 60.0)
        last_message = f"{action_name}尚未完成"
        while time.monotonic() < deadline:
            ok, http, data = await asyncio.to_thread(self._call_control, "job", 8.0, path=path)
            if not ok:
                if http == 404:
                    return _err("job_not_found", f"找不到{action_name}任务")
                last_message = str(data.get("message") or last_message)
                await asyncio.sleep(1.0)
                continue
            if _is_pending_job(data):
                await asyncio.sleep(1.0)
                continue
            result = _account_result(
                data,
                success_message=f"{action_name}已完成",
                failure_message=f"{action_name}未通过",
            )
            if _job_status(data) in _FAILED_JOB:
                result["ok"] = False
                if not result.get("code"):
                    result["code"] = _job_status(data).lower()
            return result
        return _err("job_timeout", last_message)

    def _launch_process(self) -> dict[str, Any]:
        if not self._start_cmd:
            return _err(
                "start_cmd_missing",
                "vm_agent 未配置 relay.start_cmd，无法自动拉起监听程序",
            )
        exe = self._start_cmd[0]
        exe_path = Path(exe)
        if exe_path.is_absolute() and not exe_path.exists():
            return _err("start_cmd_not_found", f"找不到监听程序入口：{exe}")

        cwd = self._workdir or (str(exe_path.parent) if exe_path.is_absolute() else None)
        if cwd and not Path(cwd).is_dir():
            return _err("workdir_not_found", f"监听工作目录不存在：{cwd}")

        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            # 独立进程组拉起，避免 vm_agent 退出或重连时连带终止监听程序
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(self._start_cmd, **kwargs)
        except OSError as exc:
            logger.warning("拉起监听程序失败: %s", exc)
            return _err("launch_failed", f"启动监听程序失败：{exc}")
        self._launched_pid = proc.pid
        logger.info("已拉起监听程序 pid=%s cmd=%s", proc.pid, self._start_cmd)
        return {
            "ok": True,
            "code": "starting",
            "message": "已拉起监听程序，等待连接网关",
            "relay_state": "starting",
            "pid": proc.pid,
        }

    @staticmethod
    def _alive_from_set(pids: set[int]) -> list[int]:
        alive: list[int] = []
        for pid in pids:
            try:
                proc = psutil.Process(pid)
                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                    alive.append(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return alive

    def _find_pids(self) -> list[int]:
        found: list[int] = []
        self_pid = os.getpid()
        if self._launched_pid:
            if self._alive_from_set({self._launched_pid}):
                found.append(self._launched_pid)
            else:
                self._launched_pid = None

        if not self._process_names and not self._cmd_keywords:
            return found

        attrs = ["pid", "name", "cmdline"] if self._cmd_keywords else ["pid", "name"]
        for proc in psutil.process_iter(attrs):
            try:
                pid = int(proc.info.get("pid") or 0)
                if not pid or pid == self_pid or pid in found:
                    continue
                name = str(proc.info.get("name") or "").strip().lower()
                if self._process_names and name in self._process_names:
                    found.append(pid)
                    continue
                if self._cmd_keywords:
                    cmdline = " ".join(str(x) for x in (proc.info.get("cmdline") or [])).lower()
                    if cmdline and all(kw in cmdline for kw in self._cmd_keywords):
                        found.append(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return found

    def _find_upgrade_pids(self) -> list[int]:
        """升级专用进程查找：除配置进程名外，额外按 relay.workdir 目录归属与子进程树全量扫描。"""
        self_pid = os.getpid()
        found: list[int] = list(self._find_pids())
        seen = set(found)

        workdir_norm = ""
        if self._workdir:
            try:
                workdir_norm = os.path.normcase(str(Path(self._workdir).resolve())).rstrip("\\/") + "\\"
            except OSError:
                workdir_norm = os.path.normcase(self._workdir).rstrip("\\/") + "\\"

        start_exe_name = ""
        if self._start_cmd:
            start_exe_name = Path(self._start_cmd[0]).name.lower()

        if workdir_norm or start_exe_name:
            for proc in psutil.process_iter(["pid", "name", "exe", "cwd", "cmdline"]):
                try:
                    pid = int(proc.info.get("pid") or 0)
                    if not pid or pid == self_pid or pid in seen:
                        continue
                    matched = False
                    name = str(proc.info.get("name") or "").strip().lower()
                    if start_exe_name and name == start_exe_name:
                        matched = True
                    if not matched and workdir_norm:
                        exe = str(proc.info.get("exe") or "").strip()
                        cwd = str(proc.info.get("cwd") or "").strip()
                        cmdline = " ".join(str(x) for x in (proc.info.get("cmdline") or []))
                        for candidate in (exe, cwd):
                            if candidate:
                                norm_c = os.path.normcase(candidate).rstrip("\\/") + "\\"
                                if norm_c.startswith(workdir_norm):
                                    matched = True
                                    break
                        if not matched and cmdline and workdir_norm.rstrip("\\") in os.path.normcase(cmdline):
                            matched = True
                    if matched:
                        found.append(pid)
                        seen.add(pid)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

        # 递归展开所有子进程（如 OCRS_WC.exe 拉起的 app/ 内嵌 python/worker 进程）
        expanded: list[int] = []
        expanded_seen: set[int] = set()
        for pid in found:
            if pid not in expanded_seen and pid != self_pid:
                expanded.append(pid)
                expanded_seen.add(pid)
            try:
                for child in psutil.Process(pid).children(recursive=True):
                    cpid = int(child.pid)
                    if cpid != self_pid and cpid not in expanded_seen:
                        expanded.append(cpid)
                        expanded_seen.add(cpid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return expanded

    def _call_control(
        self,
        action: str,
        timeout: float,
        *,
        body: dict[str, Any] | None = None,
        path: str = "",
        include_body: bool = True,
    ) -> tuple[bool, int, dict[str, Any]]:
        if path:
            method = "GET"
            url_path = path if path.startswith("/") else f"/{path}"
        else:
            method, url_path = self._endpoints[action]
        url = f"{self._control_url}{url_path}"
        headers = {"Accept": "application/json"}
        if self._control_token:
            headers["Authorization"] = f"Bearer {self._control_token}"
        raw_body = None
        if method == "POST" and include_body:
            raw_body = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                data = parsed if isinstance(parsed, dict) else {}
                return True, int(resp.status), data
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {}
            data = parsed if isinstance(parsed, dict) else {}
            if not data.get("message"):
                data["message"] = str(data.get("detail") or data.get("error") or f"HTTP {exc.code}")
            return False, int(exc.code), data
        except Exception as exc:  # noqa: BLE001
            return False, 0, {"code": "control_unreachable", "message": f"无法连接本机监听控制接口：{exc}"}


def _parse_cmd(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str) and raw.strip():
        return shlex.split(raw.strip(), posix=(os.name != "nt"))
    return []


def _err(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _job_view(data: dict[str, Any]) -> dict[str, Any]:
    """任务字段可能在顶层，也可能包在 job / result 里。"""
    merged = dict(data)
    for key in ("job", "result"):
        nested = data.get(key)
        if isinstance(nested, dict):
            merged.update(nested)
    return merged


def _job_id(data: dict[str, Any]) -> str:
    view = _job_view(data)
    return str(view.get("job_id") or "").strip()


def _job_status(data: dict[str, Any]) -> str:
    """以回执顶层的 job_status 为准。旧回执可能写在 status。"""
    view = _job_view(data)
    return str(view.get("job_status") or view.get("status") or view.get("state") or "").strip().upper()


_TERMINAL_CODES = {
    "matched",
    "account_switched",
    "account_mismatch",
    "target_wechat_mismatch",
    "first_bind_required",
    "desktop_locked",
    "account_page_unreadable",
}


def _is_pending_job(data: dict[str, Any]) -> bool:
    """QUEUED / RUNNING 以及「已受理」都还不是最终结果。"""
    if not _job_id(data):
        return False
    status = _job_status(data)
    if status in _PENDING_JOB:
        return True
    if status in _FAILED_JOB or status == "COMPLETED":
        return False
    code = str(_job_view(data).get("code") or "").strip()
    if code == "account_operation_accepted":
        return True
    if code in _TERMINAL_CODES or _wechat_of(data):
        return False
    return True


def _wechat_of(data: dict[str, Any]) -> str:
    view = _job_view(data)
    for key in ("wechat_id", "wechat_key", "wxid"):
        value = str(view.get(key) or "").strip()
        if value:
            return value
    return ""


def _account_result(
    data: dict[str, Any],
    *,
    success_message: str,
    failure_message: str,
) -> dict[str, Any]:
    view = _job_view(data)
    status = _job_status(data)
    code = str(view.get("code") or "").strip()
    if status == "COMPLETED":
        result_ok = bool(view.get("ok", True))
    elif status in _FAILED_JOB or status in _PENDING_JOB or code == "account_operation_accepted":
        result_ok = False
    else:
        result_ok = bool(view.get("ok", True))
    wechat_id = _wechat_of(data)
    if not code:
        code = "matched" if result_ok else "recheck_failed"
    message = str(view.get("message") or "").strip()
    if not message or code == "account_operation_accepted":
        message = success_message if result_ok else failure_message
    return {
        "ok": result_ok,
        "code": code,
        "message": message,
        "relay_state": str(view.get("relay_state") or view.get("restored_state") or ""),
        "wechat_key": str(view.get("wechat_key") or wechat_id),
        "wechat_id": wechat_id,
        "nickname": str(view.get("nickname") or "").strip(),
        "account_id": str(view.get("account_id") or "").strip(),
        "job_status": status,
    }
