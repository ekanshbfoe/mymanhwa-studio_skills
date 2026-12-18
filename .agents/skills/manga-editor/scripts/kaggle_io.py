#!/usr/bin/env python3
"""Shared Kaggle I/O helpers: strict slug normalization (S4) and 4-thread HTTP 206 downloader (S3)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

RANGE_MIN_BYTES = 2 * 1024 * 1024  # 2 MiB threshold for multi-thread HTTP 206
TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


def normalize_kaggle_slug(raw: str, max_len: int = 50) -> str:
    """Normalize a string into a valid lowercase Kaggle slug (`[a-z0-9-]+`).

    Rules enforced:
    - Lowercases text
    - Converts underscores (`_`), whitespace, and any non-`[a-z0-9-]` chars to `-`
    - Collapses consecutive hyphens (`--`) into a single `-`
    - Strips leading/trailing `-`
    - Truncates to `max_len` (default 50) and strips any trailing `-` exposed by truncation
    - Falls back to `'job'` (truncated to `max_len`) if empty after cleaning
    """
    if max_len < 1:
        raise ValueError(f"max_len must be >= 1, got {max_len}")
    cleaned = re.sub(r"[^a-z0-9-]+", "-", (raw or "").lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip("-")
    if not cleaned:
        cleaned = "job"[:max_len]
    return cleaned


def normalize_kaggle_ref(ref: str, default_owner: str = "", max_len: int = 50) -> str:
    """Normalize a Kaggle `<owner>/<slug>` ref (preserving owner, normalizing slug part)."""
    raw = (ref or "").strip()
    if "/" in raw:
        owner, slug = raw.split("/", 1)
        owner = owner.strip()
        norm_slug = normalize_kaggle_slug(slug, max_len=max_len)
        return f"{owner}/{norm_slug}" if owner else norm_slug
    norm_slug = normalize_kaggle_slug(raw, max_len=max_len)
    owner = (default_owner or "").strip()
    return f"{owner}/{norm_slug}" if owner else norm_slug


def _is_retryable_download_exc(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in TRANSIENT_HTTP_CODES
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
            EOFError,
            OSError,
            ValueError,
        ),
    )


def _retry_delay(attempt: int) -> float:
    return min(8.0, 0.35 * (2**attempt))


def _parse_int_header(headers: Any, name: str) -> int | None:
    val = headers.get(name)
    if val is None:
        return None
    s = str(val).strip()
    return int(s) if s.isdigit() else None


def _probe_download_target(
    url: str,
    base_headers: dict[str, str],
    retries: int,
    timeout: float,
) -> tuple[bool, int | None, str, Any | None]:
    """Probe URL for HTTP Range support and total Content-Length.

    Returns `(supports_range, total_size, resolved_url, open_200_response)`.
    If `GET Range: bytes=0-0` yields HTTP 200 (server ignored Range), the open response
    is returned so single-stream fallback can consume it without a duplicate GET.
    """
    max_attempts = 1 + max(0, retries)
    last_exc: Exception | None = None
    resolved_url = url

    # 1) Fast HEAD probe (skipped cleanly on 403/405/501 where signed GET URLs reject HEAD)
    for attempt in range(max_attempts):
        req = urllib.request.Request(url, headers=dict(base_headers), method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resolved_url = resp.geturl() or url
                accept_ranges = (resp.headers.get("Accept-Ranges") or "").strip().lower()
                total_size = _parse_int_header(resp.headers, "Content-Length")
                if total_size is not None and accept_ranges == "bytes":
                    return True, total_size, resolved_url, None
                if accept_ranges == "none" or (total_size is not None and total_size < RANGE_MIN_BYTES):
                    return False, total_size, resolved_url, None
                break
        except urllib.error.HTTPError as exc:
            if exc.code in TRANSIENT_HTTP_CODES:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    time.sleep(_retry_delay(attempt))
                    continue
            # Signed/CDN URLs (e.g. kaggleusercontent.com, GCS) often return 403/404/405 on HEAD
            # while full GET + Range=0-0 works normally; let the GET probe decide definitively.
            break
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts and _is_retryable_download_exc(exc):
                time.sleep(_retry_delay(attempt))
                continue
            break

    # 2) Definitive Range: bytes=0-0 GET probe (verifies real 206 support + total length)
    for attempt in range(max_attempts):
        probe_headers = dict(base_headers)
        probe_headers["Range"] = "bytes=0-0"
        req = urllib.request.Request(resolved_url, headers=probe_headers, method="GET")
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            status = getattr(resp, "status", resp.getcode())
            resolved_url = resp.geturl() or resolved_url
            if status == 206:
                cr = (resp.headers.get("Content-Range") or "").strip()
                m = _CONTENT_RANGE_RE.search(cr)
                total_size = int(m.group(3)) if (m and m.group(3).isdigit()) else None
                try:
                    resp.read()
                finally:
                    resp.close()
                return (total_size is not None), total_size, resolved_url, None
            # HTTP 200: server does not honor Range; pass live stream to single-stream reader
            total_size = _parse_int_header(resp.headers, "Content-Length")
            return False, total_size, resolved_url, resp
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                # Requested 0-0 unsatisfiable (likely 0-byte resource)
                cr = (exc.headers.get("Content-Range") or "") if exc.headers else ""
                if "/0" in cr:
                    return False, 0, resolved_url, None
                return False, None, resolved_url, None
            last_exc = exc
            if attempt + 1 < max_attempts and _is_retryable_download_exc(exc):
                time.sleep(_retry_delay(attempt))
                continue
            raise
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts and _is_retryable_download_exc(exc):
                time.sleep(_retry_delay(attempt))
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to probe download URL: {url}")


def _read_exact_stream(resp: Any, dst_file: Any, block_size: int = 262144) -> int:
    total = 0
    while True:
        chunk = resp.read(block_size)
        if not chunk:
            break
        dst_file.write(chunk)
        total += len(chunk)
    return total


def _download_single_stream(
    url: str,
    tmp_path: Path,
    base_headers: dict[str, str],
    expected_size: int | None,
    retries: int,
    timeout: float,
    initial_resp: Any | None = None,
) -> tuple[int, int]:
    """Download URL sequentially into `tmp_path` with retries and byte-length verification."""
    max_attempts = 1 + max(0, retries)
    last_exc: Exception | None = None
    stream_retries = 0

    for attempt in range(max_attempts):
        resp = initial_resp if (attempt == 0 and initial_resp is not None) else None
        initial_resp = None
        try:
            if resp is None:
                req = urllib.request.Request(url, headers=dict(base_headers), method="GET")
                resp = urllib.request.urlopen(req, timeout=timeout)
            try:
                cl = _parse_int_header(resp.headers, "Content-Length")
                target_expected = expected_size if expected_size is not None else cl
                with tmp_path.open("wb") as out_f:
                    written = _read_exact_stream(resp, out_f)
                    out_f.flush()
                    os.fsync(out_f.fileno())
            finally:
                resp.close()

            if written == 0:
                raise IOError(f"Downloaded empty response from {url}")
            if target_expected is not None and written != target_expected:
                raise IOError(
                    f"Incomplete single-stream download: got {written} bytes, expected {target_expected}"
                )
            return written, stream_retries
        except Exception as exc:
            last_exc = exc
            tmp_path.unlink(missing_ok=True)
            if attempt + 1 < max_attempts and _is_retryable_download_exc(exc):
                stream_retries += 1
                time.sleep(_retry_delay(attempt))
                continue
            raise

    assert last_exc is not None
    raise last_exc


def _fetch_range_chunk(
    url: str,
    start: int,
    end: int,
    base_headers: dict[str, str],
    retries: int,
    timeout: float,
) -> tuple[int, bytes, int]:
    """Fetch exact `[start, end]` byte range via HTTP 206 with per-chunk retry."""
    expected = end - start + 1
    max_attempts = 1 + max(0, retries)
    chunk_retries = 0
    last_exc: Exception | None = None

    for attempt in range(max_attempts):
        hdrs = dict(base_headers)
        hdrs["Range"] = f"bytes={start}-{end}"
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                if status != 206:
                    raise IOError(f"Expected HTTP 206 for Range bytes={start}-{end}, got HTTP {status}")
                buf = bytearray()
                while len(buf) < expected:
                    part = resp.read(min(262144, expected - len(buf)))
                    if not part:
                        break
                    buf.extend(part)
                if len(buf) != expected:
                    raise IOError(
                        f"Truncated HTTP 206 chunk bytes={start}-{end}: got {len(buf)} bytes, expected {expected}"
                    )
                return start, bytes(buf), chunk_retries
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_attempts and _is_retryable_download_exc(exc):
                chunk_retries += 1
                time.sleep(_retry_delay(attempt))
                continue
            raise

    assert last_exc is not None
    raise last_exc


def download_file_resilient(
    url: str,
    out_path: Path | str,
    headers: dict[str, str] | None = None,
    threads: int = 4,
    chunk_mb: float = 4,
    retries: int = 4,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download `url` atomically to `out_path` using 4-thread HTTP 206 Range or single-stream fallback.

    - Probes `Accept-Ranges: bytes` + `Content-Length` via `HEAD` (with `GET Range: bytes=0-0` fallback
      for signed CDN URLs that disallow `HEAD`).
    - For files >= 2 MiB with Range support and `threads > 1`, downloads across parallel threads with
      per-chunk retries so dropped chunks never restart finished chunks from byte 0.
    - Writes to a temporary `.part` file in `out_path.parent`, fsyncs, verifies byte count, and
      atomically renames to `out_path`.
    """
    t0 = time.monotonic()
    dest = Path(out_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    base_headers = dict(headers or {})
    tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    tmp_path.unlink(missing_ok=True)

    initial_resp: Any | None = None
    try:
        supports_range, total_size, resolved_url, initial_resp = _probe_download_target(
            url, base_headers, retries=retries, timeout=timeout
        )

        if (
            supports_range
            and total_size is not None
            and total_size >= RANGE_MIN_BYTES
            and threads > 1
        ):
            if initial_resp is not None:
                initial_resp.close()
                initial_resp = None

            requested_chunk = max(64 * 1024, int(round(chunk_mb * 1024 * 1024)))
            per_thread = max(256 * 1024, (total_size + threads - 1) // threads)
            eff_chunk = min(requested_chunk, per_thread)

            ranges: list[tuple[int, int]] = []
            offset = 0
            while offset < total_size:
                end = min(total_size - 1, offset + eff_chunk - 1)
                ranges.append((offset, end))
                offset = end + 1

            worker_count = min(threads, len(ranges))
            write_lock = threading.Lock()
            total_chunk_retries = 0

            with tmp_path.open("w+b") as fh:
                fh.truncate(total_size)
                with ThreadPoolExecutor(max_workers=worker_count) as pool:
                    futures = [
                        pool.submit(
                            _fetch_range_chunk,
                            resolved_url,
                            start,
                            end,
                            base_headers,
                            retries,
                            timeout,
                        )
                        for start, end in ranges
                    ]
                    for fut in as_completed(futures):
                        chunk_start, chunk_bytes, c_retries = fut.result()
                        total_chunk_retries += c_retries
                        with write_lock:
                            fh.seek(chunk_start)
                            fh.write(chunk_bytes)
                fh.flush()
                os.fsync(fh.fileno())

            actual_size = tmp_path.stat().st_size
            if actual_size != total_size:
                raise IOError(f"Size mismatch after parallel download: {actual_size} != {total_size}")
            os.replace(tmp_path, dest)
            return {
                "path": str(dest),
                "bytes": actual_size,
                "mode": "range_206",
                "threads": worker_count,
                "chunks": len(ranges),
                "chunk_retries": total_chunk_retries,
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        written, stream_retries = _download_single_stream(
            resolved_url,
            tmp_path,
            base_headers=base_headers,
            expected_size=total_size,
            retries=retries,
            timeout=timeout,
            initial_resp=initial_resp,
        )
        os.replace(tmp_path, dest)
        return {
            "path": str(dest),
            "bytes": written,
            "mode": "single_stream",
            "threads": 1,
            "chunks": 1,
            "chunk_retries": stream_retries,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
    finally:
        if initial_resp is not None:
            try:
                initial_resp.close()
            except Exception:
                pass
        tmp_path.unlink(missing_ok=True)
