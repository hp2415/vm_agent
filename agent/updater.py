"""访客机 vm_agent 远程升级模块（纯标准库实现，无额外依赖）。

流程：
1. 从宿主机网关 18766 缓存端点流式下载 zip（支持 Range 断点续传 + X-Agent-Token 鉴权）。
2. 校验 SHA256 并安全解压预检（确认 vm_agent.exe 存在、无路径穿越）。
3. 移交脱离父进程的 PowerShell 静默独立更新器（继承交互桌面 Session 1 与原 sys.argv）。
4. 原地备份旧版（保留 config.yaml / logs）→ 跨盘符安全复制新版 → 拉起新版。
5. 60 秒 WS 握手守卫：新版在 hello_ok 后写入 .upgrade_ok；超时或崩溃则自动回滚旧版并写 .upgrade_rolled_back。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

UPGRADE_OK_FILENAME = ".upgrade_ok"
UPGRADE_ROLLED_BACK_FILENAME = ".upgrade_rolled_back"

_PRESERVE_NAMES = (
    "config.yaml",
    "config.local.yaml",
    "logs",
    "backup_prev",
)

_VM_UPDATER_PS1 = r'''
param(
    [Parameter(Mandatory=$true)][string]$ConfigPath
)

$ErrorActionPreference = "Stop"
$cfg = Get-Content -Path $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json

$AppDir = [string]$cfg.app_dir
$StagingDir = [string]$cfg.staging_dir
$ExeName = [string]$cfg.exe_name
$OldPid = [int]$cfg.old_pid
$CmdId = [string]$cfg.cmd_id
$TargetVersion = [string]$cfg.target_version
$MarkerFile = Join-Path $AppDir ([string]$cfg.marker_name)
$RollbackFile = Join-Path $AppDir ([string]$cfg.rollback_name)
$GuardTimeout = [int]$cfg.guard_timeout_sec
$Preserve = @($cfg.preserve_names)
$LaunchArgs = @($cfg.launch_args)
$LogFile = Join-Path $env:TEMP ("vm_agent_updater_" + (Get-Date -Format "yyyyMMdd_HHmmss") + ".log")

function Write-Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

$preserveSet = @{}
foreach ($n in $Preserve) { $preserveSet[$n.ToLowerInvariant()] = $true }

function Test-PreservedName([string]$name) {
    $lower = $name.ToLowerInvariant()
    if ($preserveSet.ContainsKey($lower)) { return $true }
    if ($lower -like "*.local.yaml" -or $lower -like "*.local.json") { return $true }
    return $false
}

function Get-SameDirProcs {
    $targetPath = [System.IO.Path]::GetFullPath((Join-Path $AppDir $ExeName)).ToLowerInvariant()
    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($ExeName)
    $result = @()
    foreach ($p in (Get-Process -Name $baseName -ErrorAction SilentlyContinue)) {
        try {
            $pPath = $p.MainModule.FileName
            if ($pPath -and ([System.IO.Path]::GetFullPath($pPath).ToLowerInvariant() -eq $targetPath)) {
                $result += $p
            }
        } catch {}
    }
    return $result
}

function Wait-OldProcessExit {
    $deadline = (Get-Date).AddSeconds(10)
    while ((Get-Date) -lt $deadline) {
        $alive = Get-SameDirProcs
        if ($alive.Count -eq 0) { break }
        Start-Sleep -Milliseconds 300
    }
    foreach ($p in (Get-SameDirProcs)) {
        Write-Log ("强杀残留进程 PID={0}" -f $p.Id)
        try { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } catch {}
    }
    Start-Sleep -Milliseconds 1200
}

function Start-VmAgent {
    $exeFull = Join-Path $AppDir $ExeName
    if ($LaunchArgs.Count -gt 0) {
        return Start-Process -FilePath $exeFull -ArgumentList $LaunchArgs -WorkingDirectory $AppDir -PassThru
    } else {
        return Start-Process -FilePath $exeFull -WorkingDirectory $AppDir -PassThru
    }
}

function Write-RollbackRecord([string]$reason) {
    $obj = @{
        cmd_id = $CmdId
        target_version = $TargetVersion
        error = $reason
        ts = [int][double]::Parse((Get-Date -UFormat %s))
    }
    try {
        $obj | ConvertTo-Json -Compress | Set-Content -Path $RollbackFile -Encoding UTF8
    } catch {}
}

$backupDir = Join-Path $AppDir "backup_prev"

try {
    Write-Log "开始升级 vm_agent -> v$TargetVersion (old_pid=$OldPid)"
    Wait-OldProcessExit

    if (Test-Path $MarkerFile) { Remove-Item -Path $MarkerFile -Force -ErrorAction SilentlyContinue }
    if (Test-Path $RollbackFile) { Remove-Item -Path $RollbackFile -Force -ErrorAction SilentlyContinue }
    if (Test-Path $backupDir) { Remove-Item -Path $backupDir -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

    Write-Log "备份旧版程序文件（保留 config.yaml 与 logs）"
    foreach ($item in (Get-ChildItem -Path $AppDir -Force)) {
        if (Test-PreservedName $item.Name) { continue }
        Move-Item -Path $item.FullName -Destination (Join-Path $backupDir $item.Name) -Force
    }

    Write-Log "写入新版文件"
    foreach ($item in (Get-ChildItem -Path $StagingDir -Force)) {
        if (Test-PreservedName $item.Name) { continue }
        $dest = Join-Path $AppDir $item.Name
        if (Test-Path $dest) { Remove-Item -Path $dest -Recurse -Force }
        Copy-Item -Path $item.FullName -Destination $dest -Recurse -Force
    }

    Write-Log "拉起新版 vm_agent 并开始 $GuardTimeout 秒握手守卫"
    $startedProc = Start-VmAgent

    $ok = $false
    $failReason = "60秒内未完成 WS 握手确认"
    $guardDeadline = (Get-Date).AddSeconds($GuardTimeout)
    while ((Get-Date) -lt $guardDeadline) {
        if (Test-Path $MarkerFile) {
            try {
                $mk = Get-Content -Path $MarkerFile -Raw -Encoding UTF8 | ConvertFrom-Json
                if ([string]$mk.version -eq $TargetVersion) {
                    $ok = $true
                    break
                }
            } catch {}
        }
        if ($null -ne $startedProc -and $startedProc.HasExited) {
            $failReason = "新版本提前退出 ExitCode=$($startedProc.ExitCode)"
            Write-Log $failReason
            break
        }
        Start-Sleep -Milliseconds 500
    }

    if ($ok) {
        Write-Log "升级成功！清理 backup_prev 与 staging"
        Remove-Item -Path $backupDir -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -Path $StagingDir -Recurse -Force -ErrorAction SilentlyContinue
    } else {
        Write-Log "健康检查未通过，触发自动回滚: $failReason"
        Wait-OldProcessExit
        foreach ($item in (Get-ChildItem -Path $AppDir -Force)) {
            if (Test-PreservedName $item.Name) { continue }
            Remove-Item -Path $item.FullName -Recurse -Force -ErrorAction SilentlyContinue
        }
        foreach ($item in (Get-ChildItem -Path $backupDir -Force)) {
            Move-Item -Path $item.FullName -Destination (Join-Path $AppDir $item.Name) -Force
        }
        Remove-Item -Path $backupDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-RollbackRecord $failReason
        Start-VmAgent | Out-Null
        Write-Log "已回滚并重新拉起旧版 vm_agent"
    }
} catch {
    $errMsg = $_.Exception.Message
    Write-Log ("更新器异常: " + $errMsg)
    if (Test-Path $backupDir) {
        try {
            Wait-OldProcessExit
            foreach ($item in (Get-ChildItem -Path $AppDir -Force)) {
                if (Test-PreservedName $item.Name) { continue }
                Remove-Item -Path $item.FullName -Recurse -Force -ErrorAction SilentlyContinue
            }
            foreach ($item in (Get-ChildItem -Path $backupDir -Force)) {
                Move-Item -Path $item.FullName -Destination (Join-Path $AppDir $item.Name) -Force
            }
            Remove-Item -Path $backupDir -Recurse -Force -ErrorAction SilentlyContinue
            Write-RollbackRecord ("更新异常: " + $errMsg)
            Start-VmAgent | Out-Null
        } catch {
            Write-Log ("回滚失败: " + $_.Exception.Message)
        }
    }
}
'''


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def mark_upgrade_ok(version: str, root: Path | None = None) -> None:
    """WS 握手 hello_ok 成功后写入 .upgrade_ok，供独立更新器 60 秒守卫确认。"""
    base = root or app_dir()
    marker = base / UPGRADE_OK_FILENAME
    payload = {
        "version": version,
        "pid": os.getpid(),
        "ts": int(time.time()),
    }
    try:
        marker.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def pop_rollback_record(root: Path | None = None) -> dict | None:
    """读取并清除上次升级自动回滚留下的记录，便于重连后上报 event.upgrade_status。"""
    base = root or app_dir()
    path = base / UPGRADE_ROLLED_BACK_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        data = None
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return data if isinstance(data, dict) else None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _safe_extract_zip(zip_path: Path, staging_dir: Path, expected_exe: str) -> None:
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

    if not (staging_root / expected_exe).is_file():
        subdirs = [p for p in staging_root.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / expected_exe).is_file():
            nested = subdirs[0]
            for item in list(nested.iterdir()):
                shutil.move(str(item), str(staging_root / item.name))
            nested.rmdir()

    if not (staging_root / expected_exe).is_file():
        raise RuntimeError(f"升级包缺少主程序 {expected_exe}")


def download_and_stage_vm_agent(
    *,
    version: str,
    download_url: str,
    sha256: str,
    size_bytes: int = 0,
    token: str = "",
    expected_exe: str = "vm_agent.exe",
    on_progress: Callable[[int], None] | None = None,
) -> Path:
    """从宿主机 18766 缓存端点流式下载、校验 SHA256 并安全解压至 staging 目录。"""
    expected = (sha256 or "").strip().lower()
    if len(expected) != 64:
        raise ValueError("升级指令缺少有效的 64 位 SHA256")
    if not download_url:
        raise ValueError("升级指令缺少 download_url")

    work_root = Path(tempfile.gettempdir()) / "vm_agent_updater"
    work_root.mkdir(parents=True, exist_ok=True)
    ver_tag = "".join(ch for ch in version if ch.isalnum() or ch in "._-") or "latest"
    zip_path = work_root / f"vm_agent_{ver_tag}.zip"
    part_path = work_root / f"vm_agent_{ver_tag}.zip.part"
    staging_dir = work_root / f"staging_{ver_tag}"

    if zip_path.is_file() and _sha256_file(zip_path) == expected:
        if on_progress:
            on_progress(100)
        _safe_extract_zip(zip_path, staging_dir, expected_exe)
        return staging_dir

    existing = part_path.stat().st_size if part_path.is_file() else 0
    if size_bytes > 0 and existing > size_bytes:
        part_path.unlink(missing_ok=True)
        existing = 0

    headers = {}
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
            return download_and_stage_vm_agent(
                version=version,
                download_url=download_url,
                sha256=sha256,
                size_bytes=size_bytes,
                token=token,
                expected_exe=expected_exe,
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

    actual = _sha256_file(part_path)
    if actual != expected:
        part_path.unlink(missing_ok=True)
        raise RuntimeError(f"SHA256 校验失败（期望 {expected[:12]}…，实际 {actual[:12]}…）")

    part_path.replace(zip_path)
    _safe_extract_zip(zip_path, staging_dir, expected_exe)
    return staging_dir


def launch_vm_detached_updater(
    *,
    staging_dir: Path,
    target_version: str,
    cmd_id: str = "",
    launch_args: list[str] | None = None,
    guard_timeout_sec: int = 60,
) -> Path:
    """拉起脱离父进程的静默独立更新器（继承交互桌面会话与原启动参数）。"""
    if sys.platform != "win32":
        raise RuntimeError("vm_agent 独立更新器仅支持 Windows")

    root = app_dir()
    exe_name = Path(sys.executable).name if getattr(sys, "frozen", False) else "vm_agent.exe"
    work_dir = Path(tempfile.gettempdir()) / "vm_agent_updater"
    work_dir.mkdir(parents=True, exist_ok=True)
    ps1_path = work_dir / "apply_vm_update.ps1"
    cfg_path = work_dir / "apply_vm_update_cfg.json"

    ps1_path.write_text(_VM_UPDATER_PS1, encoding="utf-8-sig")
    cfg = {
        "app_dir": str(root.resolve()),
        "staging_dir": str(staging_dir.resolve()),
        "exe_name": exe_name,
        "old_pid": os.getpid(),
        "cmd_id": cmd_id,
        "target_version": target_version,
        "marker_name": UPGRADE_OK_FILENAME,
        "rollback_name": UPGRADE_ROLLED_BACK_FILENAME,
        "guard_timeout_sec": int(guard_timeout_sec),
        "preserve_names": list(_PRESERVE_NAMES),
        "launch_args": list(launch_args or []),
    }
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    creationflags = (
        subprocess.CREATE_NEW_PROCESS_GROUP
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(ps1_path),
            "-ConfigPath",
            str(cfg_path),
        ],
        cwd=str(work_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
    return ps1_path
