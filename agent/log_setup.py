"""把运行日志写到程序旁边的 logs 目录，按日期分文件。

源码运行时目录在仓库根的 logs/；打包后在 exe 旁边的 logs/。
当天文件超过约 5MB 就另开一份，文件名带序号。超过 7 天的文件删掉。
过了零点会换到新的一天，不必重启。
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_MAX_BYTES = 5 * 1024 * 1024
_KEEP_DAYS = 7
_MAX_PARTS = 99
_NAME = re.compile(
    r"^(?P<stem>[A-Za-z0-9]+)-(?P<day>\d{4}-\d{2}-\d{2})(?:-(?P<part>\d+))?\.log$"
)
_HOOKS_INSTALLED = False


def setup_logging(
    directory: Path,
    name: str,
    *,
    level: int = logging.INFO,
    stream: bool = False,
    on_open: Callable[[Path], None] | None = None,
) -> Path:
    """写入 logs/{name}-YYYY-MM-DD.log。stream 为真时同时打到当前 stderr。"""
    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(_FORMAT)
    if stream and not _has_stream_handler(root):
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)

    if not _has_daily_handler(root, name):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handler = _DailySizeHandler(directory, name, on_open)
        except OSError:
            logging.getLogger("vm_agent").warning("打不开日志目录 %s", directory, exc_info=True)
            return directory
        handler.setFormatter(formatter)
        root.addHandler(handler)
        _install_exception_hooks()
        logging.getLogger("vm_agent").info("运行日志写入 %s", handler.current_path)
    return _active_path(directory, name)


def active_log_path(directory: Path, name: str) -> Path:
    """今天正在写的那份日志。目录不存在时会创建。"""
    directory.mkdir(parents=True, exist_ok=True)
    return _active_path(directory, name)


class _DailySizeHandler(logging.Handler):
    """按本地日期写文件；当天超过上限就换下一个序号。"""

    def __init__(
        self,
        directory: Path,
        stem: str,
        on_open: Callable[[Path], None] | None = None,
    ) -> None:
        super().__init__()
        self.directory = directory
        self.stem = stem
        self.current_path = _active_path(directory, stem)
        self._on_open = on_open
        self._stream: TextIO | None = None
        self._day = ""
        self._part = 1

    def emit(self, record: logging.LogRecord) -> None:  # noqa: A003
        try:
            self._write(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def close(self) -> None:  # noqa: A003
        self.acquire()
        try:
            self._close_stream()
            super().close()
        finally:
            self.release()

    def _write(self, text: str) -> None:
        day = datetime.now().strftime("%Y-%m-%d")
        switched = self._stream is None or day != self._day
        if not switched and self._part < _MAX_PARTS and self._too_big():
            switched = True
        if switched:
            self._open(day)
        stream = self._stream
        if stream is None:
            return
        stream.write(text + "\n")
        stream.flush()

    def _too_big(self) -> bool:
        path = self.current_path
        try:
            return path.is_file() and path.stat().st_size >= _MAX_BYTES
        except OSError:
            return False

    def _open(self, day: str) -> None:
        if day != self._day:
            self._day = day
            self._part = _first_open_part(self.directory, self.stem, day)
            _prune(self.directory, self.stem)
        else:
            self._part = min(self._part + 1, _MAX_PARTS)
        self._close_stream()
        path = _log_path(self.directory, self.stem, day, self._part)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.current_path = path
        self._stream = path.open("a", encoding="utf-8")
        if self._on_open is not None:
            try:
                self._on_open(path)
            except Exception:  # noqa: BLE001
                logging.getLogger("vm_agent").warning("闪退日志没有挂上 %s", path, exc_info=True)

    def _close_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is None:
            return
        try:
            stream.flush()
            stream.close()
        except OSError:
            return


def _log_path(directory: Path, stem: str, day: str, part: int) -> Path:
    if part <= 1:
        return directory / f"{stem}-{day}.log"
    return directory / f"{stem}-{day}-{part}.log"


def _active_path(directory: Path, stem: str) -> Path:
    day = datetime.now().strftime("%Y-%m-%d")
    return _log_path(directory, stem, day, _first_open_part(directory, stem, day))


def _first_open_part(directory: Path, stem: str, day: str) -> int:
    part = 1
    while part < _MAX_PARTS:
        path = _log_path(directory, stem, day, part)
        try:
            if path.is_file() and path.stat().st_size >= _MAX_BYTES:
                part += 1
                continue
        except OSError:
            break
        return part
    return part


def _prune(directory: Path, stem: str) -> None:
    cutoff = (datetime.now() - timedelta(days=_KEEP_DAYS)).date()
    try:
        paths = list(directory.glob(f"{stem}-*.log"))
    except OSError:
        return
    for path in paths:
        match = _NAME.match(path.name)
        if match is None or match.group("stem") != stem:
            continue
        try:
            day = datetime.strptime(match.group("day"), "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < cutoff:
            try:
                path.unlink()
            except OSError:
                continue


def _has_stream_handler(root: logging.Logger) -> bool:
    return any(
        isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
        for handler in root.handlers
    )


def _has_daily_handler(root: logging.Logger, stem: str) -> bool:
    return any(
        isinstance(handler, _DailySizeHandler) and handler.stem == stem
        for handler in root.handlers
    )


def _install_exception_hooks() -> None:
    """未捕获异常写进日志。窗口模式里 stderr 看不到回溯。"""
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    _HOOKS_INSTALLED = True

    def _excepthook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logging.getLogger("vm_agent").critical("未捕获异常，进程退出", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None and issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            return
        logging.getLogger("vm_agent").critical(
            "线程 %s 未捕获异常",
            getattr(args.thread, "name", "") or "",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _thread_hook
