"""访客机开机应用拉起编排：NVDA -> ocrswc -> 微信 -> 延迟发 ocrswc 启动监听指令。"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import subprocess
import threading
from pathlib import Path
from typing import Any

import psutil

from agent.relay_control import RelayController

logger = logging.getLogger(__name__)

_DEFAULT_NVDA_PATHS = (
    r"C:\Program Files (x86)\NVDA\nvda.exe",
    r"C:\Program Files\NVDA\nvda.exe",
    r"D:\Program Files (x86)\NVDA\nvda.exe",
    r"D:\Program Files\NVDA\nvda.exe",
)

_DEFAULT_WECHAT_PATHS = (
    r"C:\Program Files\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
    r"C:\Program Files\Tencent\WeChat\WeChat.exe",
    r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
    r"D:\Program Files\Tencent\Weixin\Weixin.exe",
    r"D:\Program Files\Tencent\WeChat\WeChat.exe",
)


def _parse_cmd(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return shlex.split(raw.strip(), posix=False)
    return []


def _is_process_running(names: set[str]) -> list[int]:
    if not names:
        return []
    found: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = str(proc.info.get("name") or "").strip().lower()
            if name in names:
                found.append(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return found


def _reg_query_str(root_name: str, subkey: str, value_name: str) -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        root = getattr(winreg, root_name, None)
        if root is None:
            return ""
        with winreg.OpenKey(root, subkey) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val or "").strip()
    except OSError:
        return ""


def _detect_nvda_exe() -> str:
    for candidate in _DEFAULT_NVDA_PATHS:
        if Path(candidate).is_file():
            return candidate
    for root in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER"):
        for sub in (
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\nvda.exe",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\nvda.exe",
        ):
            val = _reg_query_str(root, sub, "")
            if val and Path(val).is_file():
                return val
    return ""


def _detect_wechat_exe() -> str:
    # 优先查注册表安装目录（兼容微信 4.x Weixin.exe 与 3.x WeChat.exe）
    reg_probes = (
        ("HKEY_CURRENT_USER", r"Software\Tencent\Weixin", "InstallPath", "Weixin.exe"),
        ("HKEY_LOCAL_MACHINE", r"SOFTWARE\WOW6432Node\Tencent\Weixin", "InstallPath", "Weixin.exe"),
        ("HKEY_LOCAL_MACHINE", r"SOFTWARE\Tencent\Weixin", "InstallPath", "Weixin.exe"),
        ("HKEY_CURRENT_USER", r"Software\Tencent\WeChat", "InstallPath", "WeChat.exe"),
        ("HKEY_LOCAL_MACHINE", r"SOFTWARE\WOW6432Node\Tencent\WeChat", "InstallPath", "WeChat.exe"),
        ("HKEY_LOCAL_MACHINE", r"SOFTWARE\Tencent\WeChat", "InstallPath", "WeChat.exe"),
    )
    for root, sub, val_name, exe_name in reg_probes:
        install_dir = _reg_query_str(root, sub, val_name)
        if install_dir:
            p = Path(install_dir)
            if p.is_file():
                return str(p)
            exe = p / exe_name
            if exe.is_file():
                return str(exe)
    for candidate in _DEFAULT_WECHAT_PATHS:
        if Path(candidate).is_file():
            return candidate
    return ""


def _launch_detached(cmd: list[str], label: str) -> int | None:
    if not cmd:
        return None
    exe_path = Path(cmd[0])
    if exe_path.is_absolute() and not exe_path.exists():
        logger.warning("[boot_seq] 找不到 %s 可执行文件: %s", label, cmd[0])
        return None
    cwd = str(exe_path.parent) if exe_path.is_absolute() else None
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
        logger.info("[boot_seq] 已拉起 %s pid=%s cmd=%s", label, proc.pid, cmd)
        return proc.pid
    except OSError as exc:
        # WinError 740（请求的操作需要提升）：NVDA 等带 uiAccess="true" 清单的程序
        # 不能用 CreateProcess 直接拉起，改走 ShellExecuteW("open") 由系统外壳正常启动。
        if os.name == "nt" and getattr(exc, "winerror", None) == 740:
            try:
                import ctypes

                params = subprocess.list2cmdline(cmd[1:]) if len(cmd) > 1 else ""
                ret = ctypes.windll.shell32.ShellExecuteW(
                    None, "open", cmd[0], params or None, cwd, 1
                )
                if int(ret) > 32:
                    logger.info(
                        "[boot_seq] 已通过 ShellExecuteW 拉起 %s cmd=%s",
                        label,
                        cmd,
                    )
                    return 0
                logger.warning(
                    "[boot_seq] ShellExecuteW 拉起 %s 失败 code=%s cmd=%s",
                    label,
                    ret,
                    cmd,
                )
            except Exception as shell_exc:  # noqa: BLE001
                logger.warning("[boot_seq] ShellExecuteW 拉起 %s 异常: %s", label, shell_exc)
            return None
        logger.warning("[boot_seq] 拉起 %s 失败: %s", label, exc)
        return None


async def _sleep_cancellable(seconds: float, stop_event: threading.Event) -> bool:
    """可中断等待。返回 True 表示正常等完，False 表示因进程退出被中断。"""
    if seconds <= 0:
        return not stop_event.is_set()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not stop_event.is_set():
        left = deadline - loop.time()
        if left <= 0:
            return True
        await asyncio.sleep(min(0.5, left))
    return False


class BootSequenceRunner:
    """按固定顺序拉起访客机应用：NVDA -> ocrswc -> 微信 -> 延迟 60s 发启动监听指令。"""

    def __init__(
        self,
        config: dict[str, Any],
        relay: RelayController,
        stop_event: threading.Event,
    ) -> None:
        raw = config.get("boot_sequence")
        cfg = raw if isinstance(raw, dict) else {}
        relay_cfg = config.get("relay") if isinstance(config.get("relay"), dict) else {}
        has_relay_cmd = bool(_parse_cmd(relay_cfg.get("start_cmd")))

        # 未显式写 boot_sequence.enabled 时：仅当配置了 relay.start_cmd 才自动启用，避免误打扰开发/压测机
        if "enabled" in cfg:
            self.enabled = bool(cfg.get("enabled"))
        else:
            self.enabled = has_relay_cmd

        self._initial_delay = max(0.0, float(cfg.get("initial_delay_sec", 5.0)))
        self._enable_nvda = bool(cfg.get("enable_nvda", True))
        self._nvda_cmd = _parse_cmd(cfg.get("nvda_cmd"))
        self._nvda_names = {
            str(x).strip().lower()
            for x in (cfg.get("nvda_process_names") or ["nvda.exe"])
            if str(x).strip()
        }
        self._after_nvda = max(0.0, float(cfg.get("after_nvda_sec", 5.0)))

        self._enable_ocrswc = bool(cfg.get("enable_ocrswc", True))
        self._after_ocrswc = max(0.0, float(cfg.get("after_ocrswc_sec", 5.0)))

        self._enable_wechat = bool(cfg.get("enable_wechat", True))
        self._wechat_cmd = _parse_cmd(cfg.get("wechat_cmd"))
        self._wechat_names = {
            str(x).strip().lower()
            for x in (cfg.get("wechat_process_names") or ["Weixin.exe", "WeChat.exe"])
            if str(x).strip()
        }
        self._listen_delay = max(0.0, float(cfg.get("listen_delay_sec", 60.0)))
        self._auto_start_listen = bool(cfg.get("auto_start_listen", True))

        self._relay = relay
        self._stop = stop_event

    async def run(self) -> None:
        if not self.enabled:
            logger.info("[boot_seq] 开机应用编排未启用，跳过")
            return

        logger.info(
            "[boot_seq] 启动开机编排：NVDA -> ocrswc -> 微信 -> %.0fs 后自动发送启动监听指令",
            self._listen_delay,
        )
        if not await _sleep_cancellable(self._initial_delay, self._stop):
            return

        # Step 1: NVDA
        if self._enable_nvda:
            await self._ensure_nvda()
            if not await _sleep_cancellable(self._after_nvda, self._stop):
                return
        else:
            logger.info("[boot_seq] 已关闭 NVDA 自动拉起 (enable_nvda=false)，跳过")

        # Step 2: ocrswc（仅拉起进程，先不发送启动监听指令）
        if self._enable_ocrswc:
            res_ocr = await self._relay.ensure_process_started()
            logger.info(
                "[boot_seq] ocrswc 拉起结果: ok=%s code=%s msg=%s",
                res_ocr.get("ok"),
                res_ocr.get("code"),
                res_ocr.get("message"),
            )
            if not await _sleep_cancellable(self._after_ocrswc, self._stop):
                return
        else:
            logger.info("[boot_seq] 已关闭 ocrswc 自动拉起 (enable_ocrswc=false)，跳过")

        # Step 3: 微信
        if self._enable_wechat:
            await self._ensure_wechat()
        else:
            logger.info("[boot_seq] 已关闭微信自动拉起 (enable_wechat=false)，跳过")

        # Step 4: 打开微信后等待 1 分钟，再自动向 ocrswc 发送「启动监听」指令
        if not self._auto_start_listen:
            logger.info("[boot_seq] auto_start_listen=false，不自动发送启动监听指令")
            return

        logger.info(
            "[boot_seq] 微信拉起完成，等待 %.0f 秒后自动向 ocrswc 发送启动监听指令...",
            self._listen_delay,
        )
        if not await _sleep_cancellable(self._listen_delay, self._stop):
            logger.info("[boot_seq] 进程退出，取消待执行的启动监听指令")
            return

        logger.info("[boot_seq] 到达延迟时间，开始向 ocrswc 发送启动监听指令 (cmd.start_relay)")
        listen_res = await self._relay.handle_command("cmd.start_relay")
        logger.info(
            "[boot_seq] ocrswc 启动监听结果: ok=%s code=%s state=%s msg=%s",
            listen_res.get("ok"),
            listen_res.get("code"),
            listen_res.get("relay_state"),
            listen_res.get("message"),
        )

    async def _ensure_nvda(self) -> None:
        pids = await asyncio.to_thread(_is_process_running, self._nvda_names)
        if pids:
            logger.info("[boot_seq] NVDA 已在运行 pids=%s，跳过拉起", pids)
            return
        cmd = list(self._nvda_cmd)
        if not cmd:
            detected = await asyncio.to_thread(_detect_nvda_exe)
            if detected:
                cmd = [detected]
        if not cmd:
            logger.warning("[boot_seq] 未探测到 NVDA（可在 boot_sequence.nvda_cmd 指定路径），跳过")
            return
        await asyncio.to_thread(_launch_detached, cmd, "NVDA")

    async def _ensure_wechat(self) -> None:
        pids = await asyncio.to_thread(_is_process_running, self._wechat_names)
        if pids:
            logger.info("[boot_seq] 微信已在运行 pids=%s，跳过拉起", pids)
            return
        cmd = list(self._wechat_cmd)
        if not cmd:
            detected = await asyncio.to_thread(_detect_wechat_exe)
            if detected:
                cmd = [detected]
        if not cmd:
            logger.warning("[boot_seq] 未探测到微信（可在 boot_sequence.wechat_cmd 指定路径），跳过")
            return
        await asyncio.to_thread(_launch_detached, cmd, "微信")
