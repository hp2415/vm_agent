"""无界面 Agent 服务：WS 客户端 + 可选微信监听/外发 + 画面。"""

from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import os
import queue
import socket
import sys
import threading
import time
from typing import Any

from pathlib import Path

from __version__ import __version__ as AGENT_VERSION
from agent.boot_sequence import BootSequenceRunner
from agent.load_sim import DEFAULT_CPU_PERCENT, DEFAULT_MEMORY_MB, GuestLoad
from agent.mapper import sessions_to_snapshot, wx_message_to_event
from agent.metrics import HealthLog, ResourceSampler, sample_line
from agent.protocol import (
    PROTOCOL,
    WS_PATH,
    encode_remote_frame,
    make_frame,
    new_id,
    stable_msg_id,
    utc_now_iso,
)
from agent.relay_control import RelayController
from agent.updater import (
    download_and_stage_vm_agent,
    launch_vm_detached_updater,
    mark_upgrade_ok,
    pop_rollback_record,
)
from remote.input_lease import others_hold_input, release_modifiers, try_input_owner

logger = logging.getLogger(__name__)


def _hold_input_lease(seconds: float) -> bool:
    """握住本机键鼠租约。别的进程正占着时立刻返回。"""
    with try_input_owner() as ok:
        if not ok:
            return False
        time.sleep(max(0.0, seconds))
        return True


def _clamp_fps(raw: object) -> float:
    """缩略图可以低于 1 帧/秒，最快不超过 20。"""
    try:
        fps = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        fps = 6.0
    return max(0.2, min(fps, 20.0))


class AgentService:
    def __init__(self, config: dict[str, Any], health_dir: Path | None = None) -> None:
        self.config = config
        self.vm_id = str(config.get("vm_id") or "VM-01")
        self.token = str(config.get("token") or "CHANGE_ME")
        self.host = str(config.get("host") or "127.0.0.1")
        self.port = int(config.get("port") or 18765)
        self.enable_wechat = bool(config.get("enable_wechat", False))
        self.enable_remote = bool(config.get("enable_remote", True))
        self.include_self = bool(config.get("include_self", True))
        self.blacklist = list(config.get("listen_blacklist") or ["订阅号", "服务通知"])

        self._ws: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_lock = asyncio.Lock()
        self._heartbeat_interval = 15
        self._agent_busy = False
        self._wechat_running = False
        self._wechat_key = ""
        self._wechat_key_at = 0.0
        self._unread_hint = 0
        self._pending_send = 0
        self._stop = threading.Event()

        self._listener = None
        self._controller = None
        self._rpa_lock = None
        self._upgrading = False

        # remote streaming
        self._remote_active = False
        self._remote_mode = "preview"
        self._remote_view = "jpeg"
        self._remote_fps = 6
        self._remote_quality = 50
        self._remote_max_width = 640
        self._remote_task: asyncio.Task | None = None
        self._audio_stop: threading.Event | None = None
        self._audio_thread: threading.Thread | None = None
        self._audio_chunks: queue.Queue[bytes | None] | None = None
        self._audio_task: asyncio.Task | None = None
        self._clipboard_task: asyncio.Task | None = None
        self._clipboard_sig: str | None = None
        self._clipboard_seq: int | None = None
        self._capture_busy = False
        self._ws_ping_interval = int(config.get("ws_ping_interval_sec") or 60)
        self._ws_ping_timeout = int(config.get("ws_ping_timeout_sec") or 120)
        self._input_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._input_worker_task: asyncio.Task | None = None
        self._input_gate_task: asyncio.Task | None = None
        # 接管不长期占锁。为真表示当前没有外发占用，控制台可以注入。
        self._input_open = False
        self._metrics_watch = False
        # 入口会把这两项清成命令行结果。没有 --workload / --load 时保持关闭。
        self._workload = config.get("workload") is True
        self._load_enabled = config.get("load") is True
        self._load: GuestLoad | None = None
        self._sampler = ResourceSampler()
        self._relay = RelayController(config)
        self._boot_seq = BootSequenceRunner(config, self._relay, self._stop)
        log_dir = health_dir or Path.cwd()
        self._health_log = HealthLog(log_dir / "agent-health.log")
        atexit.register(self._note_exit)

    def _note_exit(self) -> None:
        self._health_log.line(f"vm={self.vm_id} 进程退出")

    async def run_forever(self) -> None:
        self._loop = asyncio.get_running_loop()
        metrics = asyncio.create_task(self._metrics_loop())
        boot_seq_task = None
        if self._boot_seq.enabled:
            boot_seq_task = asyncio.create_task(self._boot_seq.run())
        workload = None
        if self._workload:
            workload = asyncio.create_task(self._workload_loop())
            logger.info("外发占用模拟已开：约每 90 秒握住键鼠 8 秒")
        if self._load_enabled:
            self._load = GuestLoad(
                memory_mb=int(self.config.get("load_memory_mb") or DEFAULT_MEMORY_MB),
                cpu_percent=float(self.config.get("load_cpu_percent") or DEFAULT_CPU_PERCENT),
            )
            self._load.start()
        await self._start_input_worker()
        if self.enable_wechat:
            self._init_wechat()
        url = f"ws://{self.host}:{self.port}{WS_PATH}"
        logger.info("connecting to %s as %s", url, self.vm_id)
        import websockets

        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    url,
                    max_size=8 * 1024 * 1024,
                    ping_interval=self._ws_ping_interval,
                    ping_timeout=max(
                        self._ws_ping_interval + 10, self._ws_ping_timeout
                    ),
                ) as ws:
                    self._ws = ws
                    await self._handshake()
                    if self.enable_wechat and self._listener is not None:
                        self._start_listener()
                    hb = asyncio.create_task(self._heartbeat_loop())
                    try:
                        async for raw in ws:
                            if isinstance(raw, bytes):
                                continue
                            try:
                                frame = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            await self._dispatch_command(frame)
                    finally:
                        # Console 断开时只清理本会话，进程继续等待重连
                        await self._cancel_task(hb)
                        await self._stop_remote()
                        self._ws = None
                if self._stop.is_set():
                    break
                self._health_log.line(f"vm={self.vm_id} 控制台已断开")
                logger.info("console 已断开，%ss 后重连（Agent 保持运行）", 3)
                await self._pause(3)
            except asyncio.CancelledError:
                if self._stop.is_set():
                    raise
                logger.warning("连接任务被取消，3s 后重连")
                await self._pause(3)
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                logger.warning("disconnected: %s; retry in 3s", exc)
                await self._pause(3)

        metrics.cancel()
        await self._cancel_task(metrics)
        await self._cancel_task(boot_seq_task)
        await self._cancel_task(workload)
        if self._load is not None:
            self._load.stop()
            self._load = None
        await self._stop_input_worker()
        logger.info("agent stopped")

    @staticmethod
    async def _cancel_task(task: asyncio.Task | None) -> None:
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            pass

    async def _pause(self, seconds: float) -> None:
        """可被 stop() 打断的等待。托盘「退出」不必等满重连休眠。"""
        left = seconds
        while left > 0 and not self._stop.is_set():
            step = 0.2 if left > 0.2 else left
            await asyncio.sleep(step)
            left -= step

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:  # noqa: BLE001
                pass
        loop = self._loop
        ws = self._ws
        if loop and ws and loop.is_running():
            asyncio.run_coroutine_threadsafe(ws.close(), loop)

    def _init_wechat(self) -> None:
        try:
            from rpa.lock import rpa_lock
            from rpa.wechat_controller import WeChatController
            from rpa.wx_listener import ListenMode, WxListener

            self._rpa_lock = rpa_lock
            self._controller = WeChatController()
            self._listener = WxListener(
                mode=ListenMode.BLACKLIST,
                interval=float(self.config.get("listen_interval") or 1.2),
                skip_self=not self.include_self,
                default_callback=self._on_wx_message,
            )
            for name in self.blacklist:
                self._listener.add_listen_chat(name)
            self._wechat_running = self._probe_wechat()
            logger.info("wechat modules loaded; running=%s", self._wechat_running)
        except Exception as exc:  # noqa: BLE001
            logger.exception("wechat init failed (will run without RPA): %s", exc)
            self.enable_wechat = False

    def _current_wechat_key(self) -> str:
        """最多一分钟扫一次微信进程。窗口不在时不上报，避免把关窗当成换号。"""
        if not self.enable_wechat or not self._wechat_running:
            return ""
        now = time.monotonic()
        if self._wechat_key and now - self._wechat_key_at < 60:
            return self._wechat_key
        try:
            from rpa.wechat_controller import WechatController

            key = WechatController.get_current_wxid(self) or ""
        except Exception:  # noqa: BLE001
            return self._wechat_key
        self._wechat_key = key
        self._wechat_key_at = now
        return key

    def _probe_wechat(self) -> bool:
        try:
            from rpa.wechat_controller import _find_wechat_hwnd

            return _find_wechat_hwnd() is not None
        except Exception:  # noqa: BLE001
            return False

    def _start_listener(self) -> None:
        if self._listener is None:
            return
        try:
            if self._listener._thread is None or not self._listener._thread.is_alive():  # noqa: SLF001
                self._listener.start()
                logger.info("wx listener started")
        except Exception as exc:  # noqa: BLE001
            logger.warning("listener start failed: %s", exc)

    def _on_wx_message(self, msg: Any, chat: Any) -> None:
        # 在 listener 线程；需经事件循环发出
        if self._rpa_lock is not None and not self._rpa_lock.acquire(blocking=False):
            return
        try:
            # chat_name 可能已在 msg 上
            if not getattr(msg, "chat_name", None) and chat is not None:
                msg.chat_name = getattr(chat, "name", "") or ""
            frame = wx_message_to_event(self.vm_id, msg)
            self._emit_threadsafe(frame)
            self._unread_hint = max(0, self._unread_hint)
        finally:
            if self._rpa_lock is not None:
                try:
                    self._rpa_lock.release()
                except Exception:  # noqa: BLE001
                    pass

    async def _emit_input_open(self, open_: bool) -> None:
        """held=true 表示外发没占键鼠，控制台可以操作。"""
        await self._send_json(
            make_frame(
                "event.input_lease",
                vm_id=self.vm_id,
                payload={"held": bool(open_)},
            )
        )

    async def _input_gate_loop(self) -> None:
        """接管期间只观察外发是否占着键鼠，自己不握锁。"""
        try:
            await self._input_gate_body()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("键鼠观察循环异常退出")

    async def _input_gate_body(self) -> None:
        free = not await asyncio.to_thread(others_hold_input)
        if free:
            await asyncio.to_thread(release_modifiers)
        self._input_open = free
        await self._emit_input_open(free)
        while self._remote_active and self._remote_mode == "control":
            free = not await asyncio.to_thread(others_hold_input)
            if not (self._remote_active and self._remote_mode == "control"):
                break
            if free != self._input_open:
                self._input_open = free
                if free:
                    await asyncio.to_thread(release_modifiers)
                await self._emit_input_open(free)
                logger.info("键鼠%s", "可操作" if free else "外发占用")
            await asyncio.sleep(0.04)

    def _emit_threadsafe(self, frame: dict) -> None:
        loop = self._loop
        if loop is None or self._ws is None:
            return
        asyncio.run_coroutine_threadsafe(self._send_json(frame), loop)

    async def _send_json(self, frame: dict) -> None:
        if self._ws is None:
            return
        async with self._send_lock:
            await self._ws.send(json.dumps(frame, ensure_ascii=False))

    async def _send_bytes(self, data: bytes) -> None:
        if self._ws is None:
            return
        async with self._send_lock:
            await self._ws.send(data)

    async def _handshake(self) -> None:
        hello = {
            "type": "hello",
            "protocol": PROTOCOL,
            "token": self.token,
            "agent": {
                "vm_id": self.vm_id,
                "vm_name": str(self.config.get("vm_name") or self.vm_id),
                "desktop_version": f"vm_agent/{AGENT_VERSION}",
                "agent_version": AGENT_VERSION,
                "wechat_account_label": str(
                    self.config.get("wechat_account_label") or ""
                ),
                "hostname": socket.gethostname(),
                "role": self._seat_role(),
                "capabilities": self._capabilities(),
            },
        }
        await self._send_json(hello)
        raw = await asyncio.wait_for(self._ws.recv(), timeout=15)
        if isinstance(raw, bytes):
            raise RuntimeError("expected hello_ok text")
        resp = json.loads(raw)
        if resp.get("type") != "hello_ok":
            raise RuntimeError(f"handshake failed: {resp}")
        self._heartbeat_interval = int(resp.get("heartbeat_interval_sec") or 15)
        logger.info("handshake ok session=%s version=%s", resp.get("session_id"), AGENT_VERSION)
        self._health_log.line(f"vm={self.vm_id} 已连上控制台 v{AGENT_VERSION}")
        mark_upgrade_ok(AGENT_VERSION)
        rb = pop_rollback_record()
        if rb is not None:
            await self._send_json(
                make_frame(
                    "event.upgrade_status",
                    id_=str(rb.get("cmd_id") or "") or None,
                    vm_id=self.vm_id,
                    payload={
                        "component": "vm_agent",
                        "target_version": str(rb.get("target_version") or ""),
                        "current_version": AGENT_VERSION,
                        "stage": "rolled_back",
                        "progress": 0,
                        "error": str(rb.get("error") or "新版健康检查失败，已自动回滚"),
                    },
                )
            )

    def _seat_role(self) -> str:
        """没开微信时只占远控座席，避免和 ocrswc 抢同一条连接。"""
        if self.enable_wechat and self.enable_remote:
            return "combined"
        if not self.enable_wechat:
            return "remote"
        return "wechat"

    def _capabilities(self) -> list[str]:
        caps: list[str] = ["cmd.agent_upgrade", "cmd.relay_upgrade"]
        if self.enable_wechat:
            caps.extend(["msg.inbound", "cmd.send_text", "session.list"])
        if self.enable_remote:
            caps.extend(
                [
                    "remote.view",
                    "remote.input",
                    "remote.audio=loopback",
                    "relay.control",
                ]
            )
            # 口令在宿主机库存里。这里只声明「这台机器的画面走 VNC，不要再要 JPEG」。
            if str(self.config.get("remote_view") or "jpeg") == "vnc":
                caps.append("remote.view=vnc")
        return caps

    async def _metrics_loop(self) -> None:
        """没人看详情时每分钟采样一行。打开详情后约 2 秒上报，日志仍是每分钟。"""
        elapsed = 0.0
        while not self._stop.is_set():
            await asyncio.sleep(2.0)
            if self._stop.is_set():
                break
            elapsed += 2.0
            watching = self._metrics_watch
            if not watching and elapsed < 60.0:
                continue
            sample = self._sampler.take()
            if watching and self._ws is not None and sample.get("cpu_percent") is not None:
                await self._send_json(
                    make_frame(
                        "event.metrics",
                        vm_id=self.vm_id,
                        payload=sample,
                    )
                )
            if (not watching) or elapsed >= 60.0:
                self._health_log.line(sample_line(self.vm_id, sample))
                elapsed = 0.0

    async def _heartbeat_loop(self) -> None:
        while True:
            previous = self._wechat_running
            self._wechat_running = self._probe_wechat() if self.enable_wechat else False
            if self.enable_wechat and self._wechat_running != previous:
                state = "在跑" if self._wechat_running else "未开"
                self._health_log.line(f"vm={self.vm_id} 微信{state}")
            relay_running = await asyncio.to_thread(self._relay.is_running)
            frame = make_frame(
                "event.heartbeat",
                vm_id=self.vm_id,
                payload={
                    "role": self._seat_role(),
                    "wechat_running": self._wechat_running,
                    "wechat_key": self._current_wechat_key(),
                    "agent_busy": self._agent_busy,
                    "pending_send": self._pending_send,
                    "unread_hint": self._unread_hint,
                    "relay_running": relay_running,
                },
            )
            await self._send_json(frame)
            await asyncio.sleep(self._heartbeat_interval)

    async def _start_input_worker(self) -> None:
        if self._input_worker_task is not None and not self._input_worker_task.done():
            return
        self._input_queue = asyncio.Queue(maxsize=64)
        self._input_worker_task = asyncio.create_task(self._input_worker_loop())

    async def _stop_input_worker(self) -> None:
        task = self._input_worker_task
        self._input_worker_task = None
        self._input_queue = None
        await self._cancel_task(task)

    def _enqueue_remote_input(self, payload: dict[str, Any]) -> None:
        # VNC 接管的键鼠由宿主机虚拟键鼠注入，不再走 SendInput。
        if self._remote_view == "vnc":
            return
        action = str(payload.get("action") or "")
        mouse = action.startswith("mouse_")
        if self._remote_mode != "control" or (not self._input_open and not mouse):
            if action and not mouse:
                logger.info("丢弃远控输入 %s：外发占用", action)
            return
        q = self._input_queue
        if q is None:
            return
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            # 队列满时优先丢掉旧的 mouse_move，为点击/按键留位
            try:
                old = q.get_nowait()
            except asyncio.QueueEmpty:
                old = None
            if old is not None and old.get("action") != "mouse_move":
                try:
                    q.put_nowait(old)
                except asyncio.QueueFull:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                logger.warning(
                    "remote input queue full, dropped %s", payload.get("action")
                )

    async def _input_worker_loop(self) -> None:
        """串行执行键鼠；合并 mouse_move，避免暂停恢复后指令风暴。"""
        from remote.input import handle_input

        q = self._input_queue
        assert q is not None
        pending_move: dict[str, Any] | None = None
        while True:
            try:
                if pending_move is not None:
                    payload = await asyncio.wait_for(q.get(), timeout=0.03)
                else:
                    payload = await q.get()
            except asyncio.TimeoutError:
                payload = None

            if payload is not None:
                mouse = str(payload.get("action") or "").startswith("mouse_")
                if not self._input_open and not mouse:
                    pending_move = None
                    continue
                if payload.get("action") == "mouse_move":
                    pending_move = payload
                else:
                    if pending_move is not None:
                        await asyncio.to_thread(handle_input, pending_move)
                        pending_move = None
                    if self._input_open or mouse:
                        await asyncio.to_thread(handle_input, payload)
                continue

            if pending_move is not None:
                await asyncio.to_thread(handle_input, pending_move)
                pending_move = None

    async def _dispatch_command(self, frame: dict) -> None:
        """高频键鼠进队列，其它指令仍同步处理。"""
        type_ = frame.get("type") or ""
        if type_ == "cmd.remote_input":
            if self.enable_remote:
                self._enqueue_remote_input(frame.get("payload") or {})
            return
        await self._on_command(frame)

    async def _on_command(self, frame: dict) -> None:
        type_ = frame.get("type") or ""
        cmd_id = frame.get("id")
        payload = frame.get("payload") or {}
        if type_ == "cmd.ping":
            await self._send_json(
                make_frame(
                    "event.cmd_result",
                    id_=cmd_id,
                    vm_id=self.vm_id,
                    payload={"ok": True},
                )
            )
        elif type_ == "cmd.sync_sessions":
            await self._sync_sessions(payload.get("mode") or "full")
        elif type_ == "cmd.send_text":
            await self._handle_send_text(cmd_id, payload)
        elif type_ == "cmd.remote_start":
            await self._start_remote(payload)
            await self._send_json(
                make_frame(
                    "event.cmd_result",
                    id_=cmd_id,
                    vm_id=self.vm_id,
                    payload={"ok": True},
                )
            )
        elif type_ == "cmd.remote_clipboard":
            await self._handle_remote_clipboard(cmd_id, payload)
        elif type_ == "cmd.metrics_start":
            self._metrics_watch = True
            logger.info("管理端开始看 %s 的资源", self.vm_id)
        elif type_ == "cmd.metrics_stop":
            self._metrics_watch = False
            logger.info("管理端停止看 %s 的资源", self.vm_id)
        elif type_ == "cmd.remote_stop":
            await self._stop_remote()
            await self._send_json(
                make_frame(
                    "event.cmd_result",
                    id_=cmd_id,
                    vm_id=self.vm_id,
                    payload={"ok": True},
                )
            )
        elif type_ in (
            "cmd.start_relay",
            "cmd.pause_relay",
            "cmd.stop_relay",
            "cmd.restart_relay",
            "cmd.recheck_relay_account",
            "cmd.switch_relay_account",
        ):
            asyncio.create_task(self._handle_relay_command(cmd_id, type_))
        elif type_ == "cmd.agent_upgrade":
            asyncio.create_task(self._handle_agent_upgrade(cmd_id, payload))
        elif type_ == "cmd.relay_upgrade":
            asyncio.create_task(self._handle_relay_upgrade(cmd_id, payload))

    async def _emit_upgrade_status(
        self,
        cmd_id: str | None,
        *,
        target_version: str,
        stage: str,
        progress: int = 0,
        error: str = "",
    ) -> None:
        await self._send_json(
            make_frame(
                "event.upgrade_status",
                id_=cmd_id,
                vm_id=self.vm_id,
                payload={
                    "component": "vm_agent",
                    "target_version": target_version,
                    "current_version": AGENT_VERSION,
                    "stage": stage,
                    "progress": int(progress),
                    "error": error,
                },
            )
        )

    async def _emit_relay_upgrade_status(
        self,
        cmd_id: str | None,
        *,
        target_version: str,
        current_version: str = "",
        stage: str,
        progress: int = 0,
        error: str = "",
    ) -> None:
        await self._send_json(
            make_frame(
                "event.upgrade_status",
                id_=cmd_id,
                vm_id=self.vm_id,
                payload={
                    "component": "ocrswc",
                    "target_version": target_version,
                    "current_version": current_version,
                    "stage": stage,
                    "progress": int(progress),
                    "error": error,
                },
            )
        )

    async def _handle_relay_upgrade(self, cmd_id: str | None, payload: dict) -> None:
        """由常驻 vm_agent 代理执行监听程序升级，不退出自身进程。"""
        target_ver = str(payload.get("version") or "").strip()
        logger.info(
            "收到监听程序升级指令 cmd_id=%s target=%s url=%s",
            cmd_id,
            target_ver,
            payload.get("download_url") or "",
        )

        async def _on_status(**kwargs: Any) -> None:
            await self._emit_relay_upgrade_status(
                cmd_id,
                target_version=str(kwargs.get("target_version") or target_ver),
                current_version=str(kwargs.get("current_version") or ""),
                stage=str(kwargs.get("stage") or ""),
                progress=int(kwargs.get("progress") or 0),
                error=str(kwargs.get("error") or ""),
            )

        result = await self._relay.upgrade_ocrswc(
            payload,
            token=self.token,
            on_status=_on_status,
        )
        if result.get("ok"):
            return
        code = str(result.get("code") or "")
        if code == "rolled_back":
            return
        # upgrade_ocrswc 内部已上报 failed / rolled_back；busy 等未进入流程的错误在这里补发。
        if code in ("busy",):
            await self._emit_relay_upgrade_status(
                cmd_id,
                target_version=target_ver,
                stage="failed",
                error=str(result.get("message") or "监听升级忙碌"),
            )

    async def _handle_agent_upgrade(self, cmd_id: str | None, payload: dict) -> None:
        """执行远程升级：下载校验 → 等外发锁空闲 → 拉起独立更新器 → 优雅退出。"""
        target_ver = str(payload.get("version") or "").strip()
        download_url = str(payload.get("download_url") or "").strip()
        sha256 = str(payload.get("sha256") or "").strip().lower()
        size_bytes = int(payload.get("size_bytes") or 0)
        if self._upgrading:
            await self._emit_upgrade_status(
                cmd_id,
                target_version=target_ver,
                stage="failed",
                error="当前已有升级任务正在执行",
            )
            return
        self._upgrading = True
        loop = asyncio.get_running_loop()
        try:
            await self._emit_upgrade_status(
                cmd_id, target_version=target_ver, stage="downloading", progress=0
            )

            def _on_progress(pct: int) -> None:
                asyncio.run_coroutine_threadsafe(
                    self._emit_upgrade_status(
                        cmd_id,
                        target_version=target_ver,
                        stage="downloading",
                        progress=pct,
                    ),
                    loop,
                )

            staging_dir = await asyncio.to_thread(
                download_and_stage_vm_agent,
                version=target_ver,
                download_url=download_url,
                sha256=sha256,
                size_bytes=size_bytes,
                token=self.token,
                on_progress=_on_progress,
            )
            await self._emit_upgrade_status(
                cmd_id, target_version=target_ver, stage="verifying", progress=100
            )

            # 等待微信外发锁空闲，避免消息发到一半强杀进程
            if self._rpa_lock is not None:
                def _wait_lock() -> None:
                    with self._rpa_lock:
                        return

                await asyncio.to_thread(_wait_lock)

            if not getattr(sys, "frozen", False):
                logger.info("源码调试模式已完成 vm_agent 升级预检: %s", staging_dir)
                await self._emit_upgrade_status(
                    cmd_id,
                    target_version=target_ver,
                    stage="succeeded",
                    progress=100,
                    error="源码模式仅预检不覆盖",
                )
                self._upgrading = False
                return

            await self._emit_upgrade_status(
                cmd_id, target_version=target_ver, stage="restarting", progress=100
            )
            await asyncio.sleep(0.3)

            launch_vm_detached_updater(
                staging_dir=staging_dir,
                target_version=target_ver,
                cmd_id=str(cmd_id or ""),
                launch_args=list(sys.argv[1:]),
                guard_timeout_sec=60,
            )
            self.stop()
            # 托盘线程可能阻塞主线程退出，延迟 0.8s 兜底结束旧进程以便更新器立刻替换文件
            threading.Timer(0.8, lambda: os._exit(0)).start()
        except Exception as exc:  # noqa: BLE001
            logger.exception("vm_agent 远程升级失败")
            self._upgrading = False
            await self._emit_upgrade_status(
                cmd_id,
                target_version=target_ver,
                stage="failed",
                error=str(exc),
            )

    async def _handle_relay_command(self, cmd_id: str | None, cmd_type: str) -> None:
        """异步执行监听控制，避免阻塞 WebSocket 心跳与画面收包循环。"""
        result = await self._relay.handle_command(cmd_type)
        result["command"] = cmd_type
        await self._send_json(
            make_frame(
                "event.cmd_result",
                id_=cmd_id,
                vm_id=self.vm_id,
                payload=result,
            )
        )

    async def _sync_sessions(self, mode: str) -> None:
        sessions: list[Any] = []
        if self._listener is not None:
            try:
                if self._rpa_lock is not None:
                    with self._rpa_lock:
                        sessions = list(self._listener.get_sessions() or [])
                else:
                    sessions = list(self._listener.get_sessions() or [])
            except Exception as exc:  # noqa: BLE001
                logger.warning("get_sessions failed: %s", exc)
        await self._send_json(sessions_to_snapshot(self.vm_id, sessions, mode=mode))

    async def _workload_loop(self) -> None:
        """模拟外发占着键鼠。不点微信窗口，也不往会话里写字。"""
        try:
            await asyncio.sleep(15)
            while not self._stop.is_set():
                held = await asyncio.to_thread(_hold_input_lease, 8.0)
                logger.info("外发占用%s", "结束" if held else "没抢到键鼠")
                await asyncio.sleep(90)
        except asyncio.CancelledError:
            raise

    async def _handle_loadtest_send(self, cmd_id: str | None, chat_id: str) -> None:
        """压测外发只占键鼠并回执，不调用微信发送。回执在后台发，不堵住收包。"""
        if not self._workload:
            await self._finish_loadtest_send(
                cmd_id, chat_id, ok=False, error="未开启 --workload，未写入微信"
            )
            return
        asyncio.create_task(self._finish_loadtest_send(cmd_id, chat_id, ok=True, error=None))

    async def _finish_loadtest_send(
        self,
        cmd_id: str | None,
        chat_id: str,
        *,
        ok: bool,
        error: str | None,
    ) -> None:
        self._pending_send += 1
        self._agent_busy = True
        try:
            if ok:
                await asyncio.to_thread(_hold_input_lease, 8.0)
        finally:
            self._pending_send = max(0, self._pending_send - 1)
            self._agent_busy = False
        await self._send_json(
            make_frame(
                "event.send_result",
                id_=cmd_id or new_id("cmd"),
                vm_id=self.vm_id,
                payload={
                    "ok": ok,
                    "error": error,
                    "chat_id": chat_id,
                    "receiver_used": None,
                    "receiver_source": "loadtest",
                },
            )
        )

    async def _handle_send_text(self, cmd_id: str | None, payload: dict) -> None:
        if str(payload.get("client_tag") or "") == "loadtest":
            await self._handle_loadtest_send(cmd_id, str(payload.get("chat_id") or ""))
            return
        text = str(payload.get("text") or "")
        candidates = list(payload.get("candidates") or [])
        chat_id = str(payload.get("chat_id") or "")
        self._pending_send += 1
        self._agent_busy = True
        ok = False
        error = None
        receiver_used = None
        receiver_source = None
        try:
            if not self.enable_wechat or self._controller is None:
                raise RuntimeError("wechat disabled or not loaded")

            def _do_send():
                listener = self._listener
                if listener is not None:
                    try:
                        listener.stop(join_timeout=2.0)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    lock = self._rpa_lock
                    if lock is not None:
                        with lock:
                            return self._controller.send_message_with_candidates(
                                candidates, text
                            )
                    return self._controller.send_message_with_candidates(candidates, text)
                finally:
                    if listener is not None:
                        try:
                            listener.start()
                        except Exception:  # noqa: BLE001
                            pass

            result = await asyncio.to_thread(_do_send)
            ok = bool(getattr(result, "ok", False))
            error = getattr(result, "error", None)
            receiver_used = getattr(result, "receiver_used", None)
            receiver_source = getattr(result, "receiver_source", None)
            if ok:
                # 回显 outbound。会话编号用控制台传来的 title: 会话，不要把备注哈希当成客户微信号。
                title = ""
                if candidates:
                    title = str(candidates[0].get("keyword") or "")
                class _Msg:
                    content = text
                    type = "text"
                    sender = ""
                    chat_name = title
                    is_self = True
                    is_group = False

                frame = wx_message_to_event(self.vm_id, _Msg())
                echoed = frame.get("payload")
                if isinstance(echoed, dict):
                    session_id = str(chat_id or "").strip()
                    if session_id.startswith("title:"):
                        echoed["chat_id"] = session_id
                    echoed["sender_id"] = ""
                    if title:
                        echoed["chat_title"] = title
                    sales = str(payload.get("sales_wechat_id") or "").strip()
                    raw_id = str(payload.get("raw_customer_id") or "").strip()
                    if sales:
                        echoed["sales_wechat_id"] = sales
                    if raw_id:
                        echoed["raw_customer_id"] = raw_id
                    sent = utc_now_iso()
                    echoed["send_at"] = sent
                    echoed["sent_at"] = sent
                    msg_id = stable_msg_id(
                        self.vm_id,
                        str(echoed.get("chat_id") or ""),
                        "text",
                        text,
                        is_self=True,
                        bucket_sec=int(time.time()),
                    )
                    echoed["msg_id"] = msg_id
                    frame["id"] = f"evt_{msg_id}"
                await self._send_json(frame)
        except Exception as exc:  # noqa: BLE001
            ok = False
            error = str(exc)
            logger.exception("send_text failed")
        finally:
            self._pending_send = max(0, self._pending_send - 1)
            self._agent_busy = False

        await self._send_json(
            make_frame(
                "event.send_result",
                id_=cmd_id or new_id("cmd"),
                vm_id=self.vm_id,
                payload={
                    "ok": ok,
                    "error": error,
                    "receiver_used": receiver_used,
                    "receiver_source": receiver_source,
                    "chat_id": chat_id,
                },
            )
        )

    async def _start_remote(self, payload: dict) -> None:
        if not self.enable_remote:
            return
        mode = str(payload.get("mode") or "preview")
        view = str(payload.get("view") or "jpeg")
        self._remote_mode = mode
        self._remote_view = "vnc" if view == "vnc" else "jpeg"
        self._remote_fps = _clamp_fps(payload.get("fps"))
        self._remote_quality = max(30, min(int(payload.get("quality") or 50), 95))
        # 0 = 不缩放原分辨率
        self._remote_max_width = max(0, int(payload.get("max_width") or 640))
        self._remote_active = True
        logger.info(
            "remote %s view=%s fps=%s quality=%s max_width=%s",
            mode,
            self._remote_view,
            self._remote_fps,
            self._remote_quality,
            self._remote_max_width or "native",
        )
        if self._remote_view == "vnc":
            task = self._remote_task
            self._remote_task = None
            await self._cancel_task(task)
        elif self._remote_task is None or self._remote_task.done():
            self._remote_task = asyncio.create_task(self._remote_loop())
        if mode == "control":
            if self._input_gate_task is None or self._input_gate_task.done():
                self._input_gate_task = asyncio.create_task(self._input_gate_loop())
            self._start_clipboard_watch()
            self._ensure_audio()
        else:
            await self._stop_input_gate()
            await self._stop_clipboard_watch()
            await self._stop_audio()

    async def _stop_remote(self) -> None:
        self._remote_active = False
        self._remote_mode = "preview"
        self._remote_view = "jpeg"
        task = self._remote_task
        self._remote_task = None
        await self._cancel_task(task)
        await self._stop_audio()
        await self._stop_clipboard_watch()
        await self._stop_input_gate()

    def _ensure_audio(self) -> None:
        """接管时采集扬声器。画面走 VNC 或 JPEG 都推，预览不推。"""
        thread = self._audio_thread
        if thread is not None and thread.is_alive():
            if self._audio_task is None or self._audio_task.done():
                self._audio_task = asyncio.create_task(self._audio_send_loop())
            return
        if self._audio_stop is None or self._audio_chunks is None:
            self._audio_stop = threading.Event()
            self._audio_chunks = queue.Queue(maxsize=32)
        self._audio_thread = threading.Thread(
            target=self._audio_capture_main,
            name="remote-audio",
            daemon=True,
        )
        self._audio_thread.start()
        if self._audio_task is None or self._audio_task.done():
            self._audio_task = asyncio.create_task(self._audio_send_loop())
        logger.info("接管开始推送扬声器声音")

    async def _stop_audio(self) -> None:
        stop = self._audio_stop
        if stop is not None:
            stop.set()
        chunks = self._audio_chunks
        if chunks is not None:
            try:
                chunks.put_nowait(None)
            except queue.Full:
                try:
                    chunks.get_nowait()
                except queue.Empty:
                    pass
                try:
                    chunks.put_nowait(None)
                except queue.Full:
                    pass
        task = self._audio_task
        self._audio_task = None
        await self._cancel_task(task)
        thread = self._audio_thread
        self._audio_thread = None
        self._audio_chunks = None
        self._audio_stop = None
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 1.5)

    def _report_audio(self, state: str, detail: str) -> None:
        logger.info("远控声音 %s：%s", state, detail)
        self._emit_threadsafe(
            make_frame(
                "event.remote_audio",
                vm_id=self.vm_id,
                payload={"state": state, "detail": detail},
            )
        )

    def _audio_capture_main(self) -> None:
        from remote.audio import LoopbackCapture, pcm_peak

        stop = self._audio_stop
        chunks = self._audio_chunks
        if stop is None or chunks is None:
            return
        cap = LoopbackCapture()
        if not cap.open():
            self._report_audio(
                "unavailable",
                "虚拟机没有可用的播放回环。请确认系统里有默认扬声器，并且 Windows Audio 服务在运行",
            )
            return
        self._report_audio("opened", cap.describe())
        heard = False
        reported_quiet = False
        quiet_since = time.monotonic()
        try:
            while not stop.is_set():
                pcm = cap.read(0.2)
                if stop.is_set():
                    break
                if pcm and pcm_peak(pcm) >= 400:
                    quiet_since = time.monotonic()
                    reported_quiet = False
                    if not heard:
                        heard = True
                        self._report_audio("live", cap.describe())
                elif (
                    not heard
                    and not reported_quiet
                    and time.monotonic() - quiet_since > 2
                ):
                    reported_quiet = True
                    extra = ""
                    if cap.describe() != "进程回环":
                        extra = "。虚拟声卡没有把播放送进回环，需要 Windows 10 21H2 或 Windows 11"
                    self._report_audio("silent", "声音通道已接通，虚拟机里目前没有播出声音" + extra)
                if not pcm:
                    continue
                try:
                    chunks.put_nowait(pcm)
                except queue.Full:
                    try:
                        chunks.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        chunks.put_nowait(pcm)
                    except queue.Full:
                        pass
        finally:
            cap.close()

    async def _audio_send_loop(self) -> None:
        """接管声音走 JSON（IMA ADPCM 4:1 压缩 + 静音抑制），兼顾流畅度与低负载。"""
        from remote.audio import encode_ima_adpcm, pcm_peak

        chunks = self._audio_chunks
        # 80 ms（2 块 40 ms）一帧，兼顾低抖动与低包率；配合 4:1 压缩约 11 KB/s，静音时 0 KB/s。
        batch = 16000 * 2 * 80 // 1000
        silence_threshold = 32
        hangover_sec = 0.48
        pending = bytearray()
        held_since = 0.0
        active_until = 0.0
        adpcm_index = 0
        sent = 0
        skipped = 0
        loudest = 0
        logged = False
        last_log = time.monotonic()

        async def flush(*, force: bool = False) -> None:
            nonlocal adpcm_index, sent, skipped, loudest, logged, last_log, active_until
            if not pending:
                return
            pcm = bytes(pending)
            pending.clear()
            level = pcm_peak(pcm)
            now = time.monotonic()
            if level >= silence_threshold:
                active_until = now + hangover_sec
            elif not force and now > active_until:
                # 静音拖尾结束后停止发包，避免无声空跑占用带宽与网关队列。
                adpcm_index = 0
                skipped += 1
                return
            encoded, adpcm_index = encode_ima_adpcm(pcm, adpcm_index)
            if not encoded:
                return
            try:
                await self._send_json(
                    make_frame(
                        "event.remote_pcm",
                        vm_id=self.vm_id,
                        payload={
                            "codec": "ima_adpcm",
                            "pcm": base64.b64encode(encoded).decode("ascii"),
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("远控声音发送失败: %s", exc)
                await asyncio.sleep(0.05)
                return
            sent += 1
            if level > loudest:
                loudest = level
            if not logged or now - last_log >= 2.0:
                logger.info(
                    "远控声音已送出 %s 块（静音跳过 %s），峰值 %s",
                    sent,
                    skipped,
                    loudest,
                )
                logged = True
                last_log = now
                loudest = 0

        def _next_chunk(q: queue.Queue[bytes | None]) -> tuple[bool, bytes | None]:
            try:
                return True, q.get(timeout=0.06)
            except queue.Empty:
                return False, None

        while self._remote_active and self._remote_mode == "control":
            if chunks is None:
                return
            got, pcm = await asyncio.to_thread(_next_chunk, chunks)
            if not got:
                if pending and time.monotonic() - held_since >= 0.08:
                    await flush()
                continue
            if pcm is None or not self._remote_active or self._remote_mode != "control":
                await flush(force=False)
                return
            if not pending:
                held_since = time.monotonic()
            pending.extend(pcm)
            if len(pending) >= batch:
                await flush()

    async def _handle_remote_clipboard(self, cmd_id: str | None, payload: dict) -> None:
        """控制台文本写入访客机剪贴板。外发占着租约时拒绝，避免冲掉粘贴内容。"""
        ok = False
        error: str | None = None
        text = payload.get("text")
        if payload.get("kind") not in (None, "text"):
            error = "仅支持文本"
        elif not self.enable_remote or self._remote_mode != "control":
            error = "未在接管"
        elif not isinstance(text, str) or not text:
            error = "空文本"
        elif len(text.encode("utf-8")) > 256 * 1024:
            error = "文本过长"
        elif await asyncio.to_thread(others_hold_input):
            error = "键鼠正被占用"
        else:
            from remote.clipboard import sequence_number, text_signature, write_text

            self._clipboard_sig = text_signature(text)
            ok = await asyncio.to_thread(write_text, text)
            if ok:
                self._clipboard_seq = sequence_number()
            else:
                error = "写入剪贴板失败"
                self._clipboard_sig = None
        await self._send_json(
            make_frame(
                "event.cmd_result",
                id_=cmd_id or new_id("cmd"),
                vm_id=self.vm_id,
                payload={"ok": ok, "error": error},
            )
        )

    async def _stop_input_gate(self) -> None:
        self._input_open = False
        task = self._input_gate_task
        self._input_gate_task = None
        await self._cancel_task(task)

    def _start_clipboard_watch(self) -> None:
        if self._clipboard_task is not None and not self._clipboard_task.done():
            return
        from remote.clipboard import sequence_number

        # 只记录当前剪贴板序号，不主动 OpenClipboard，避免启动瞬间与其他进程争抢剪贴板。
        self._clipboard_seq = sequence_number()
        self._clipboard_sig = None
        self._clipboard_task = asyncio.create_task(self._clipboard_watch_loop())

    async def _stop_clipboard_watch(self) -> None:
        task = self._clipboard_task
        self._clipboard_task = None
        self._clipboard_sig = None
        self._clipboard_seq = None
        await self._cancel_task(task)

    async def _clipboard_watch_loop(self) -> None:
        """接管模式下监测访客机剪贴板变化并推 event.remote_clipboard。

        先看无锁序号，未变不 OpenClipboard；外发/其他进程占用键鼠租约时完全让开。
        """
        from remote.clipboard import read_text_if_changed, sequence_number, text_signature

        while self._remote_active and self._remote_mode == "control":
            if (not self._input_open) or await asyncio.to_thread(others_hold_input):
                # 外发占用期间跳过并推进序号，不与监听中转站/RPA 争抢剪贴板，也不回传其粘贴文本。
                self._clipboard_seq = sequence_number()
                await asyncio.sleep(0.35)
                continue
            handled, seq, text = await asyncio.to_thread(
                read_text_if_changed, self._clipboard_seq
            )
            if handled:
                self._clipboard_seq = seq
            if text is not None:
                sig = text_signature(text)
                if sig != self._clipboard_sig:
                    self._clipboard_sig = sig
                    await self._send_json(
                        make_frame(
                            "event.remote_clipboard",
                            vm_id=self.vm_id,
                            payload={"kind": "text", "text": text},
                        )
                    )
            await asyncio.sleep(0.35)

    async def _remote_loop(self) -> None:
        from remote.capture import grab_jpeg

        while self._remote_active:
            interval = 1.0 / max(float(self._remote_fps), 0.2)
            if self._capture_busy:
                await asyncio.sleep(min(0.1, interval))
                continue
            t0 = time.monotonic()
            self._capture_busy = True
            try:
                jpeg = await asyncio.to_thread(
                    grab_jpeg,
                    max_width=self._remote_max_width,
                    quality=self._remote_quality,
                )
            finally:
                self._capture_busy = False
            if jpeg:
                await self._send_bytes(encode_remote_frame(jpeg))
            elapsed = time.monotonic() - t0
            # 截屏已超时则跳帧，避免低配机越积越慢
            if elapsed > interval * 2:
                continue
            await asyncio.sleep(max(0.01, interval - elapsed))
