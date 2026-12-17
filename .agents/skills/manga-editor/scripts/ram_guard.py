#!/usr/bin/env python3
"""Crash-safe OS queue lock and pre-start RAM backpressure guard for heavy local image jobs."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import gc
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Callable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_LOCK_NAME = "manga_editor_image_pipeline.lock"
DEFAULT_MAX_RAM_PCT = float(os.environ.get("MANGA_MAX_RAM_PCT", "85.0"))
DEFAULT_RAM_WAIT_TIMEOUT_S = float(os.environ.get("MANGA_RAM_WAIT_TIMEOUT_S", "120.0"))

# Re-entrant within a single process so nested in-process calls don't self-deadlock while cross-process calls serialize strictly.
_ACTIVE_INPROC_LOCKS: set[Path] = set()


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("sullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def resolve_pipeline_lock_path(
    lock_path: Path | None = None,
    lock_name: str = DEFAULT_LOCK_NAME,
) -> Path:
    """Return resolved OS lock file path (honoring MANGA_PIPELINE_LOCK_PATH env override)."""
    if lock_path is not None:
        return Path(lock_path).resolve()
    env_p = os.environ.get("MANGA_PIPELINE_LOCK_PATH", "").strip()
    if env_p:
        return Path(env_p).resolve()
    return (Path(tempfile.gettempdir()) / lock_name).resolve()


def _try_lock_fd(fd: int) -> bool:
    if os.name == "nt":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def acquire_pipeline_lock(
    lock_path: Path | None = None,
    lock_name: str = DEFAULT_LOCK_NAME,
    poll_interval_s: float = 0.25,
    timeout_s: float = 1800.0,
    job_label: str = "image-job",
    log_fn: Callable[[str], None] | None = None,
) -> Iterator[Path]:
    """Serialize heavy local image jobs across processes using an OS advisory lock released automatically on crash."""
    resolved = resolve_pipeline_lock_path(lock_path=lock_path, lock_name=lock_name)
    if resolved in _ACTIVE_INPROC_LOCKS:
        yield resolved
        return

    resolved.parent.mkdir(parents=True, exist_ok=True)
    log = log_fn or (lambda msg: print(msg, file=sys.stderr, flush=True))

    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(str(resolved), flags, 0o666)
    acquired = False
    waited_logged = False
    t0 = time.monotonic()

    try:
        while not _try_lock_fd(fd):
            elapsed = time.monotonic() - t0
            if timeout_s > 0 and elapsed >= timeout_s:
                raise TimeoutError(
                    f"[ram-guard] Timed out after {elapsed:.1f}s waiting for pipeline lock {resolved} ({job_label})"
                )
            if not waited_logged:
                log(f"[ram-guard] {job_label}: another local image job is active; queued cleanly at ~0 MB image RAM ({resolved.name})...")
                waited_logged = True
            time.sleep(max(0.02, poll_interval_s))

        acquired = True
        _ACTIVE_INPROC_LOCKS.add(resolved)
        if waited_logged:
            log(f"[ram-guard] {job_label}: acquired queue lock after {time.monotonic() - t0:.2f}s.")
        yield resolved
    finally:
        if acquired:
            _ACTIVE_INPROC_LOCKS.discard(resolved)
            _unlock_fd(fd)
        try:
            os.close(fd)
        except OSError:
            pass


def get_system_ram_usage() -> dict[str, float]:
    """Return {'used_pct', 'total_mb', 'avail_mb'} using native OS APIs (zero external deps)."""
    if os.name == "nt":
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        if ok and stat.ullTotalPhys > 0:
            total_mb = stat.ullTotalPhys / (1024.0 * 1024.0)
            avail_mb = stat.ullAvailPhys / (1024.0 * 1024.0)
            used_pct = ((stat.ullTotalPhys - stat.ullAvailPhys) / float(stat.ullTotalPhys)) * 100.0
            return {
                "used_pct": round(used_pct, 2),
                "total_mb": round(total_mb, 1),
                "avail_mb": round(avail_mb, 1),
            }
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.split(":")
                if len(parts) == 2:
                    num = parts[1].strip().split()[0]
                    if num.isdigit():
                        vals[parts[0]] = int(num)
            tot_kb = vals.get("MemTotal", 0)
            avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
            if tot_kb > 0:
                return {
                    "used_pct": round(((tot_kb - avail_kb) / float(tot_kb)) * 100.0, 2),
                    "total_mb": round(tot_kb / 1024.0, 1),
                    "avail_mb": round(avail_kb / 1024.0, 1),
                }
    return {"used_pct": 0.0, "total_mb": 0.0, "avail_mb": 0.0}


def wait_for_ram_headroom(
    max_ram_pct: float = DEFAULT_MAX_RAM_PCT,
    poll_interval_s: float = 0.5,
    timeout_s: float = DEFAULT_RAM_WAIT_TIMEOUT_S,
    job_label: str = "image-job",
    ram_reader: Callable[[], dict[str, float]] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, float]:
    """Pause cleanly until system RAM drops below `max_ram_pct` (never deadlocks past `timeout_s`)."""
    reader = ram_reader or get_system_ram_usage
    log = log_fn or (lambda msg: print(msg, file=sys.stderr, flush=True))

    t0 = time.monotonic()
    info = reader()
    if float(info.get("used_pct", 0.0)) < max_ram_pct:
        return info

    log(
        f"[ram-guard] {job_label}: system RAM at {info.get('used_pct', 0.0):.1f}% "
        f"(>= {max_ram_pct:.1f}% limit, avail={info.get('avail_mb', 0.0):.0f} MB); waiting for headroom..."
    )
    while float(info.get("used_pct", 0.0)) >= max_ram_pct:
        elapsed = time.monotonic() - t0
        if timeout_s >= 0 and elapsed >= timeout_s:
            log(
                f"[ram-guard] {job_label}: RAM wait timeout ({timeout_s:.1f}s) reached at "
                f"{info.get('used_pct', 0.0):.1f}%; proceeding cautiously."
            )
            return info
        gc.collect()
        time.sleep(max(0.01, poll_interval_s))
        info = reader()

    log(
        f"[ram-guard] {job_label}: RAM dropped to {info.get('used_pct', 0.0):.1f}% "
        f"(< {max_ram_pct:.1f}%) after {time.monotonic() - t0:.2f}s; starting."
    )
    return info


@contextmanager
def guarded_image_job(
    job_label: str,
    lock_path: Path | None = None,
    max_ram_pct: float = DEFAULT_MAX_RAM_PCT,
    ram_timeout_s: float = DEFAULT_RAM_WAIT_TIMEOUT_S,
) -> Iterator[dict[str, float]]:
    """Hold cross-process OS queue lock and verify pre-start RAM headroom before heavy buffer allocations."""
    with acquire_pipeline_lock(lock_path=lock_path, job_label=job_label):
        ram_info = wait_for_ram_headroom(
            max_ram_pct=max_ram_pct,
            timeout_s=ram_timeout_s,
            job_label=job_label,
        )
        try:
            yield ram_info
        finally:
            gc.collect()
