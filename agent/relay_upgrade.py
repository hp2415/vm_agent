"""监听程序 ocrswc 升级辅助：下载校验、白名单判定、备份替换与回滚。"""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

DEFAULT_PRESERVE_PATTERNS = (
    "config*",
    "*.yaml",
    "*.yml",
    "*.ini",
    "*.env",
    "*.db",
    "*.sqlite*",
    "*.local.json",
    "data",
    "logs",
    "backup_prev",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def is_preserved_name(name: str, extra_patterns: Iterable[str] = ()) -> bool:
    """判断工作目录顶层名称是否属于升级保留白名单。"""
    raw = (name or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    patterns = list(DEFAULT_PRESERVE_PATTERNS)
    patterns.extend(str(item).strip() for item in extra_patterns if str(item).strip())
    return any(fnmatch.fnmatch(lower, pat.lower()) for pat in patterns)


def safe_extract_zip(
    zip_path: Path, staging_dir: Path, *, expected_exe: str = ""
) -> Path:
    """防路径穿越解压；自动剥离最多 3 层单目录外壳，并强制校验入口可执行文件存在。"""
    if staging_dir.exists():
        shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_root = staging_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            name = member.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeError(f"升级包包含非法路径: {member.filename}")
            target = (staging_root / name).resolve()
            if staging_root not in target.parents and target != staging_root:
                raise RuntimeError(f"升级包路径越界: {member.filename}")
        zf.extractall(staging_root)

    # 循环剥离单目录外壳（最多 3 层），兼容打包时外面套了一层或多层文件夹的情况
    for _ in range(3):
        if expected_exe and (staging_root / expected_exe).is_file():
            break
        children = [p for p in staging_root.iterdir()]
        if len(children) == 1 and children[0].is_dir():
            nested = children[0]
            for item in list(nested.iterdir()):
                shutil.move(str(item), str(staging_root / item.name))
            nested.rmdir()
        else:
            break

    top_names = sorted(p.name for p in staging_root.iterdir())
    if not top_names:
        raise RuntimeError("升级包解压后是空目录")
    if expected_exe and not (staging_root / expected_exe).is_file():
        raise RuntimeError(
            f"升级包目录结构不匹配：根目录缺少 {expected_exe}（当前解压顶层：{top_names[:10]}）"
        )
    return staging_root


def download_and_stage_ocrswc(
    *,
    version: str,
    download_url: str,
    sha256: str,
    size_bytes: int = 0,
    token: str = "",
    expected_exe: str = "",
    on_progress: Callable[[int], None] | None = None,
) -> Path:
    """从宿主机 18766 流式下载 ocrswc zip，校验 SHA256 并解压到 staging。"""
    expected = (sha256 or "").strip().lower()
    if len(expected) != 64:
        raise ValueError("升级指令缺少有效的 64 位 SHA256")
    if not download_url:
        raise ValueError("升级指令缺少 download_url")

    work_root = Path(tempfile.gettempdir()) / "ocrswc_updater"
    work_root.mkdir(parents=True, exist_ok=True)
    ver_tag = "".join(ch for ch in version if ch.isalnum() or ch in "._-") or "latest"
    zip_path = work_root / f"ocrswc_{ver_tag}.zip"
    part_path = work_root / f"ocrswc_{ver_tag}.zip.part"
    staging_dir = work_root / f"staging_{ver_tag}"

    if zip_path.is_file() and sha256_file(zip_path) == expected:
        if on_progress:
            on_progress(100)
        return safe_extract_zip(zip_path, staging_dir, expected_exe=expected_exe)

    existing = part_path.stat().st_size if part_path.is_file() else 0
    if size_bytes > 0 and existing > size_bytes:
        part_path.unlink(missing_ok=True)
        existing = 0

    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Agent-Token"] = token
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    req = urllib.request.Request(download_url, headers=headers, method="GET")
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and existing > 0:
            part_path.unlink(missing_ok=True)
            return download_and_stage_ocrswc(
                version=version,
                download_url=download_url,
                sha256=sha256,
                size_bytes=size_bytes,
                token=token,
                on_progress=on_progress,
            )
        raise RuntimeError(f"下载失败（HTTP {exc.code}）") from exc

    with resp:
        status = getattr(resp, "status", 200)
        mode = "ab" if status == 206 and existing > 0 else "wb"
        if mode == "wb":
            existing = 0
        clen = int(resp.headers.get("Content-Length") or 0)
        total = size_bytes or (existing + clen if clen > 0 else 0)
        downloaded = existing
        last_pct = -1
        with part_path.open(mode) as fp:
            while True:
                chunk = resp.read(1024 * 128)
                if not chunk:
                    break
                fp.write(chunk)
                downloaded += len(chunk)
                if on_progress and total > 0:
                    pct = max(0, min(100, int(downloaded * 100 / total)))
                    if pct != last_pct and (pct == 100 or pct - last_pct >= 5):
                        last_pct = pct
                        on_progress(pct)

    actual = sha256_file(part_path)
    if actual != expected:
        part_path.unlink(missing_ok=True)
        raise RuntimeError(f"SHA256 校验失败（期望 {expected[:12]}…，实际 {actual[:12]}…）")

    part_path.replace(zip_path)
    return safe_extract_zip(zip_path, staging_dir, expected_exe=expected_exe)


def backup_workdir(workdir: Path, extra_patterns: Iterable[str] = ()) -> Path:
    """把工作目录中非白名单项移到 backup_prev。"""
    backup_dir = workdir / "backup_prev"
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
    backup_dir.mkdir(parents=True, exist_ok=True)
    for item in list(workdir.iterdir()):
        if is_preserved_name(item.name, extra_patterns):
            continue
        shutil.move(str(item), str(backup_dir / item.name))
    return backup_dir


def apply_staging(staging_dir: Path, workdir: Path, extra_patterns: Iterable[str] = ()) -> None:
    """把 staging 新文件复制进工作目录，严格跳过白名单。"""
    for item in staging_dir.iterdir():
        if is_preserved_name(item.name, extra_patterns):
            continue
        dest = workdir / item.name
        if dest.exists():
            if dest.is_dir():
                shutil.rmtree(dest, ignore_errors=True)
            else:
                dest.unlink(missing_ok=True)
        if item.is_dir():
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)


def restore_backup(workdir: Path, extra_patterns: Iterable[str] = ()) -> None:
    """删除当前非白名单文件，并把 backup_prev 还原回去。"""
    backup_dir = workdir / "backup_prev"
    if not backup_dir.is_dir():
        raise RuntimeError("找不到 backup_prev，无法回滚监听程序")
    for item in list(workdir.iterdir()):
        if is_preserved_name(item.name, extra_patterns):
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
    for item in list(backup_dir.iterdir()):
        shutil.move(str(item), str(workdir / item.name))
    shutil.rmtree(backup_dir, ignore_errors=True)


def cleanup_backup(workdir: Path) -> None:
    backup_dir = workdir / "backup_prev"
    if backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)
