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
}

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
        self._op_lock = asyncio.Lock()
        self._launched_pid: int | None = None

    def is_running(self) -> bool:
        """探测监听程序是否在本机运行（心跳使用，不阻塞）。"""
        return bool(self._find_pids())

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
            return _err("unsupported_command", f"未知监听指令 {cmd_type}")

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
        ok, code, data = await asyncio.to_thread(self._call_control, "recheck", 60.0)
        if not ok:
            return _err(
                str(data.get("code") or "recheck_failed"),
                str(data.get("message") or f"重新核验账号失败（HTTP {code}）"),
            )
        result_ok = bool(data.get("ok", True))
        return {
            "ok": result_ok,
            "code": str(data.get("code") or ("matched" if result_ok else "recheck_failed")),
            "message": str(data.get("message") or ("账号核验一致" if result_ok else "账号核验未通过")),
            "relay_state": str(data.get("relay_state") or data.get("restored_state") or ""),
            "wechat_key": str(data.get("wechat_key") or ""),
        }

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

    def _call_control(self, action: str, timeout: float) -> tuple[bool, int, dict[str, Any]]:
        method, path = self._endpoints[action]
        url = f"{self._control_url}{path}"
        headers = {"Accept": "application/json"}
        if self._control_token:
            headers["Authorization"] = f"Bearer {self._control_token}"
        body = b"{}" if method == "POST" else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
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
