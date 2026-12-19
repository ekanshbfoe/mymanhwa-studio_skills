#!/usr/bin/env python3
"""Stateful 3-lane parallel Kaggle orchestrator for Steps 4-5 (Voiceover -> Render -> QA)."""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from kaggle_io import download_file_resilient, normalize_kaggle_ref, normalize_kaggle_slug  # noqa: E402
from prepare_kaggle_render_job import (  # noqa: E402
    SHARED_ASSETS_SLUG,
    main as render_job_main,
    push_render_dataset,
)
from prepare_kaggle_voice_job import (  # noqa: E402
    ACTIVE_SESSION_STATES,
    AUTH_DATASET_SLUG,
    CACHE_DATASET_SLUG,
    KAGGLE_API,
    _enforce_pre_voiceover_sync_audit,
    _kaggle_post,
    dataset_exists,
    get_kernel_session_status,
    main as voice_job_main,
    normalize_session_status,
    resolve_kaggle_token,
    verify_wav_byte_integrity,
)

SPEECHCPP_DATASET_SLUG = "jumbo-speechcpp-cuda75"
DEFAULT_BACKOFF_DELAYS = (45.0, 90.0, 180.0, 180.0, 180.0)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically persist JSON state using temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically persist plain text logs/reports."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def sanitize_kaggle_slug(raw: str, max_len: int = 50) -> str:
    """Normalize a string into a valid lowercase Kaggle slug (`[a-z0-9-]+`)."""
    return normalize_kaggle_slug(raw, max_len=max_len)


def parse_chapters_arg(spec: str) -> list[str]:
    """Parse `ch_0001..ch_0004`, `1..4`, or `ch_0001,ch_0002` into canonical `ch_NNNN` list."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("--chapters cannot be empty")
    out: list[str] = []
    seen: set[str] = set()

    def _to_num(token: str) -> int:
        tok = token.strip().lower()
        if tok.startswith("ch_"):
            tok = tok[3:]
        elif tok.startswith("ch"):
            tok = tok[2:]
        if not tok.isdigit():
            raise ValueError(f"Invalid chapter identifier {token!r}")
        return int(tok)

    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ".." in part:
            left, right = part.split("..", 1)
            start_n, end_n = _to_num(left), _to_num(right)
            if end_n < start_n:
                raise ValueError(f"Invalid descending chapter range {part!r}")
            nums = range(start_n, end_n + 1)
        elif "-" in part and not part.lower().startswith("ch"):
            left, right = part.split("-", 1)
            start_n, end_n = _to_num(left), _to_num(right)
            if end_n < start_n:
                raise ValueError(f"Invalid descending chapter range {part!r}")
            nums = range(start_n, end_n + 1)
        else:
            nums = [_to_num(part)]
        for n in nums:
            cid = f"ch_{n:04d}"
            if cid not in seen:
                seen.add(cid)
                out.append(cid)
    if not out:
        raise ValueError(f"No valid chapters resolved from {spec!r}")
    return out


def _format_kaggle_log(raw_log: Any) -> str:
    """Format Kaggle ListKernelSessionOutput `log` field cleanly into readable text."""
    if raw_log is None:
        return ""
    if isinstance(raw_log, str):
        stripped = raw_log.strip()
        if not stripped:
            return ""
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                raw_log = parsed
        except json.JSONDecodeError:
            return raw_log
    if isinstance(raw_log, list):
        lines: list[str] = []
        for entry in raw_log:
            if isinstance(entry, dict):
                t = entry.get("time", "")
                st = entry.get("stream_name", "stdout")
                data = str(entry.get("data", "")).rstrip("\r\n")
                prefix = f"[{t}] ({st}) " if t != "" else ""
                lines.append(f"{prefix}{data}")
            else:
                lines.append(str(entry))
        return "\n".join(lines) + "\n"
    return json.dumps(raw_log, ensure_ascii=False, indent=2) + "\n"


def _is_transient_or_429(exc: Exception, error_text: str = "") -> bool:
    """Return True if an exception or error message indicates HTTP 429 or transient network/server fault."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (429, 500, 502, 503, 504):
            return True
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        return True
    low = (str(exc) + " " + error_text).lower()
    return any(tok in low for tok in ("429", "too many requests", "rate limit", "temporarily unavailable", "timed out"))


def _is_dataset_propagation_error(err_text: str) -> bool:
    """Return True when Kaggle rejects SaveKernel because a newly pushed dataset hasn't propagated yet."""
    low = err_text.lower()
    return any(
        tok in low
        for tok in (
            "dataset not found",
            "not ready",
            "still initializing",
            "propagat",
            "does not exist yet",
            "data source",
            "no data found",
        )
    )


class KaggleClient:
    """Thin resilient Kaggle REST wrapper with backoff, propagation retry, and download helpers."""

    def __init__(
        self,
        token: str,
        kaggle_user: str = "oceanhave",
        backoff_delays: tuple[float, ...] = DEFAULT_BACKOFF_DELAYS,
        dataset_settle_s: float = 5.0,
        dataset_prop_wait_s: float = 12.0,
        push_stagger_s: float = 2.0,
    ) -> None:
        self.token = token
        self.kaggle_user = kaggle_user
        self.backoff_delays = backoff_delays
        self.dataset_settle_s = dataset_settle_s
        self.dataset_prop_wait_s = dataset_prop_wait_s
        self.push_stagger_s = push_stagger_s
        self.transient_retries = 0
        self.prop_retries = 0

    def _call_with_backoff(self, fn_name: str, fn: Any) -> Any:
        delays = list(self.backoff_delays)
        for attempt in range(len(delays) + 1):
            try:
                return fn()
            except Exception as exc:
                err_body = ""
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        err_body = ""
                if attempt < len(delays) and _is_transient_or_429(exc, err_body):
                    self.transient_retries += 1
                    wait_s = delays[attempt]
                    print(
                        f"[kaggle-retry] {fn_name} transient/429 ({exc}); backing off {wait_s:.1f}s "
                        f"(attempt {attempt + 1}/{len(delays)})",
                        flush=True,
                    )
                    time.sleep(wait_s)
                    continue
                if err_body:
                    raise RuntimeError(f"{fn_name} failed: {exc} | {err_body[:300]}") from exc
                raise

    def dataset_exists(self, dataset_ref: str) -> bool:
        norm_ref = normalize_kaggle_ref(dataset_ref, default_owner=self.kaggle_user)
        return bool(self._call_with_backoff(f"dataset_exists({norm_ref})", lambda: dataset_exists(norm_ref, self.token)))

    def get_kernel_status(self, user: str, slug: str) -> tuple[str, dict]:
        norm_slug = normalize_kaggle_slug(slug)

        def _run() -> tuple[str, dict]:
            try:
                raw = _kaggle_post(
                    "kernels.KernelsApiService",
                    "GetKernelSessionStatus",
                    {"userName": user, "kernelSlug": norm_slug},
                    self.token,
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404):
                    return "NONE", {}
                raise
            return normalize_session_status(raw), raw

        return self._call_with_backoff(f"status({user}/{norm_slug})", _run)

    def push_dataset_tar(self, tar_path: Path, dataset_ref: str, notes: str) -> dict:
        norm_ref = normalize_kaggle_ref(dataset_ref, default_owner=self.kaggle_user)
        res = self._call_with_backoff(
            f"push_dataset({norm_ref})",
            lambda: push_render_dataset(tar_path=tar_path, dataset_ref=norm_ref, notes=notes, token=self.token),
        )
        if self.dataset_settle_s > 0:
            time.sleep(self.dataset_settle_s)
        return res

    def push_kernel(self, payload: dict[str, Any], prop_retries: int = 3) -> dict[str, Any]:
        """Push a kernel safely: never duplicates QUEUED/RUNNING sessions, handles 429 + dataset propagation."""
        norm_payload = dict(payload)
        full_slug = normalize_kaggle_ref(str(norm_payload["slug"]), default_owner=self.kaggle_user)
        norm_payload["slug"] = full_slug
        user, slug_only = full_slug.split("/", 1) if "/" in full_slug else (self.kaggle_user, full_slug)
        if "datasetDataSources" in norm_payload:
            norm_payload["datasetDataSources"] = [
                normalize_kaggle_ref(str(ds), default_owner=self.kaggle_user)
                for ds in (norm_payload.get("datasetDataSources") or [])
                if str(ds).strip()
            ]
        if "kernelDataSources" in norm_payload:
            norm_payload["kernelDataSources"] = [
                normalize_kaggle_ref(str(ks), default_owner=self.kaggle_user)
                for ks in (norm_payload.get("kernelDataSources") or [])
                if str(ks).strip()
            ]

        cur_status, _ = self.get_kernel_status(user, slug_only)
        if cur_status in ACTIVE_SESSION_STATES:
            return {"status": "already_active", "session_status": cur_status, "slug": full_slug}

        last_err: Exception | None = None
        for prop_try in range(prop_retries + 1):
            try:
                res = self._call_with_backoff(
                    f"SaveKernel({full_slug})",
                    lambda: _kaggle_post("kernels.KernelsApiService", "SaveKernel", norm_payload, self.token),
                )
            except Exception as exc:
                last_err = exc
                if prop_try < prop_retries and _is_dataset_propagation_error(str(exc)):
                    self.prop_retries += 1
                    time.sleep(self.dataset_prop_wait_s)
                    continue
                raise

            err_msg = str(res.get("error") or "")
            if err_msg:
                if prop_try < prop_retries and _is_dataset_propagation_error(err_msg):
                    self.prop_retries += 1
                    time.sleep(self.dataset_prop_wait_s)
                    continue
                if prop_try < prop_retries and _is_transient_or_429(RuntimeError(err_msg), err_msg):
                    self.transient_retries += 1
                    wait_s = self.backoff_delays[min(prop_try, len(self.backoff_delays) - 1)]
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"SaveKernel rejected {full_slug}: {err_msg}")
            new_status, _ = self.get_kernel_status(user, slug_only)
            return {"status": "pushed", "push_result": res, "session_status": new_status, "slug": full_slug}

        if last_err:
            raise last_err
        raise RuntimeError(f"SaveKernel failed for {full_slug}")

    def cancel_kernel(self, user: str, slug: str) -> None:
        """Best-effort cancel/delete for a watchdog-expired kernel session."""
        norm_slug = normalize_kaggle_slug(slug)

        def _cancel() -> None:
            try:
                status, raw = self.get_kernel_status(user, norm_slug)
            except Exception:
                return
            if status not in ACTIVE_SESSION_STATES:
                return
            sid = raw.get("kernelSessionId") if isinstance(raw, dict) else None
            if sid is not None:
                try:
                    _kaggle_post(
                        "kernels.KernelsApiService",
                        "CancelKernelSession",
                        {"kernelSessionId": int(sid)},
                        self.token,
                    )
                    return
                except Exception:
                    pass
            try:
                _kaggle_post(
                    "kernels.KernelsApiService",
                    "DeleteKernel",
                    {"userName": user, "kernelSlug": norm_slug},
                    self.token,
                )
            except Exception:
                pass

        self._call_with_backoff(f"cancel({user}/{norm_slug})", _cancel)

    def list_outputs_and_log(self, user: str, slug: str) -> tuple[list[dict[str, str]], str]:
        """Paginate ListKernelSessionOutput and return (files, formatted_log)."""
        norm_slug = normalize_kaggle_slug(slug)
        files: list[dict[str, str]] = []
        log_text = ""
        page_token: str | None = None
        while True:
            body: dict[str, Any] = {"userName": user, "kernelSlug": norm_slug, "pageSize": 100}
            if page_token:
                body["pageToken"] = page_token
            res = self._call_with_backoff(
                f"ListKernelSessionOutput({user}/{norm_slug})",
                lambda b=body: _kaggle_post("kernels.KernelsApiService", "ListKernelSessionOutput", b, self.token),
            )
            if not log_text and res.get("log"):
                log_text = _format_kaggle_log(res.get("log"))
            for item in res.get("files") or []:
                if isinstance(item, dict) and item.get("fileName") and item.get("url"):
                    files.append({"fileName": str(item["fileName"]), "url": str(item["url"])})
            page_token = res.get("nextPageToken") or None
            if not page_token:
                break
        return files, log_text

    def download_url_to_path(self, url: str, dest: Path) -> dict[str, Any] | None:
        """Download a Kaggle signed output URL to `dest` via 4-thread HTTP 206 Range + atomic rename."""
        return self._call_with_backoff(
            f"download({dest.name})",
            lambda: download_file_resilient(url, dest, threads=4, chunk_mb=4, retries=4),
        )


def _slug_with_attempt(base_slug: str, attempt: int) -> str:
    if attempt <= 0:
        return normalize_kaggle_slug(base_slug, max_len=50)
    suffix = f"-r{attempt}"
    prefix = normalize_kaggle_slug(base_slug, max_len=50 - len(suffix))
    return normalize_kaggle_slug(f"{prefix}{suffix}", max_len=50)


def _split_user_slug(full_or_short: str, default_user: str) -> tuple[str, str]:
    if "/" in full_or_short:
        u, s = full_or_short.split("/", 1)
        return u, s
    return default_user, full_or_short


def _build_kernel_payload_from_voice_pkg(pkg_dir: Path, override_slug: str, kaggle_user: str, enable_gpu: bool) -> dict[str, Any]:
    meta = json.loads((pkg_dir / "kernel-metadata.json").read_text(encoding="utf-8-sig"))
    script_text = (pkg_dir / "phase5a_voiceover_job.py").read_text(encoding="utf-8")
    ds_sources = [normalize_kaggle_ref(str(d), default_owner=kaggle_user) for d in meta.get("dataset_sources", []) if str(d).strip()]
    for key in ("cache_dataset", "whisper_cache_dataset", "auth_dataset"):
        extra = (meta.get(key) or "").strip()
        if extra:
            norm_extra = normalize_kaggle_ref(extra, default_owner=kaggle_user)
            if norm_extra not in ds_sources:
                ds_sources.append(norm_extra)
    norm_slug = normalize_kaggle_slug(override_slug)
    full_slug = f"{kaggle_user}/{norm_slug}"
    k_sources = [normalize_kaggle_ref(str(k), default_owner=kaggle_user) for k in meta.get("kernel_sources", []) if str(k).strip()]
    payload: dict[str, Any] = {
        "slug": full_slug,
        "newTitle": norm_slug,
        "text": script_text,
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": enable_gpu,
        "enableTpu": False,
        "dockerImagePinningType": None,
        "enableInternet": True,
        "datasetDataSources": ds_sources,
        "kernelDataSources": k_sources,
        "competitionDataSources": [],
        "modelDataSources": [],
        "categoryIds": [],
    }
    if enable_gpu:
        payload["machineShape"] = meta.get("machine_shape", "NvidiaTeslaT4")
    return payload


def _build_kernel_payload_from_render_meta(
    script_path: Path,
    meta_path: Path,
    override_slug: str,
    kaggle_user: str,
    override_kernel_sources: list[str] | None = None,
) -> dict[str, Any]:
    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    norm_slug = normalize_kaggle_slug(override_slug)
    full_slug = f"{kaggle_user}/{norm_slug}"
    raw_k_sources = override_kernel_sources if override_kernel_sources is not None else list(meta.get("kernel_sources", []))
    k_sources = [normalize_kaggle_ref(str(k), default_owner=kaggle_user) for k in raw_k_sources if str(k).strip()]
    ds_sources = [normalize_kaggle_ref(str(d), default_owner=kaggle_user) for d in meta.get("dataset_sources", []) if str(d).strip()]
    return {
        "slug": full_slug,
        "newTitle": norm_slug,
        "text": script_path.read_text(encoding="utf-8"),
        "language": "python",
        "kernelType": "script",
        "isPrivate": True,
        "enableGpu": False,
        "enableTpu": False,
        "dockerImagePinningType": None,
        "enableInternet": True,
        "datasetDataSources": ds_sources,
        "kernelDataSources": k_sources,
        "competitionDataSources": [],
        "modelDataSources": [],
        "categoryIds": [],
    }


def _match_chapter_voice_files(
    files: list[dict[str, str]],
    ch_id: str,
    allow_root_fallback: bool,
) -> dict[str, str]:
    """Map expected local voice_out filenames to Kaggle output download URLs (skipping beats/*.wav)."""
    url_by_name = {
        f["fileName"].replace("\\", "/").lstrip("/"): f["url"]
        for f in files
        if not f["fileName"].replace("\\", "/").lstrip("/").startswith("beats/")
        and "/beats/" not in f["fileName"].replace("\\", "/")
    }
    mapped: dict[str, str] = {}
    for target in ("voice.wav", "timeline.json", "report.json"):
        ch_rel = f"outputs/{ch_id}/{target}"
        if ch_rel in url_by_name:
            mapped[target] = url_by_name[ch_rel]
        elif allow_root_fallback and target in url_by_name:
            mapped[target] = url_by_name[target]
    for shared_file in ("narrator_female.voice.gguf", "outro_signoff.wav"):
        if shared_file in url_by_name:
            mapped[shared_file] = url_by_name[shared_file]
        else:
            matches = [k for k in url_by_name if k.endswith(f"/{shared_file}")]
            if matches:
                mapped[shared_file] = url_by_name[matches[0]]
    return mapped


def resolve_num_chunks(spec: str | int | None, num_chapters: int) -> int:
    """Resolve `--num-chunks` (`auto` -> 1ch:5, 2ch:2, >=3ch:1; or explicit integer 1..5)."""
    raw = "auto" if spec is None else str(spec).strip().lower()
    if not raw or raw == "auto":
        if num_chapters <= 1:
            return 5
        if num_chapters == 2:
            return 2
        return 1
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"--num-chunks must be 'auto' or an integer 1..5, got {spec!r}") from exc
    if not (1 <= val <= 5):
        raise ValueError(f"--num-chunks must be between 1 and 5, got {val}")
    return val


def _chapter_sort_key(ch_id: str) -> tuple[int, int | str]:
    if ch_id.startswith("ch_") and ch_id[3:].isdigit():
        return (0, int(ch_id[3:]))
    return (1, ch_id)


class EpisodeOrchestrator:
    """Stateful 3-lane parallel Kaggle orchestrator (Voice -> Render -> QA)."""

    def __init__(
        self,
        series_dir: Path,
        chapters: list[str],
        episode_slug: str,
        kaggle_user: str = "oceanhave",
        voice_batch_size: int = 3,
        max_gpu: int = 2,
        max_cpu: int = 5,
        num_chunks: int | str = "auto",
        poll_seconds: float = 30.0,
        gpu_watchdog_minutes: float = 85.0,
        cpu_watchdog_minutes: float = 30.0,
        max_retries: int = 2,
        resume: bool = False,
        dry_synth: bool = False,
        no_gpu: bool = False,
        token: str | None = None,
        client: KaggleClient | None = None,
        qa_runner: Any = None,
        voice_verifier: Any = None,
        render_verifier: Any = None,
        download_retries: int = 4,
        watch: bool = False,
        watch_timeout_minutes: float = 30.0,
    ) -> None:
        resolved_chunks = resolve_num_chunks(num_chunks, len(chapters))
        if voice_batch_size < 1 or max_gpu < 1 or max_cpu < 1:
            raise ValueError("Concurrency and batch size limits must be >= 1")
        if watch_timeout_minutes <= 0:
            raise ValueError("watch_timeout_minutes must be > 0")

        self.series_dir = series_dir.resolve()
        self.chapters = chapters
        self.episode_slug = normalize_kaggle_slug(episode_slug, max_len=24)
        self.kaggle_user = kaggle_user
        self.voice_batch_size = voice_batch_size
        self.max_gpu = max_gpu
        self.max_cpu = max_cpu
        self.num_chunks = resolved_chunks
        self.poll_seconds = poll_seconds
        self.gpu_watchdog_s = gpu_watchdog_minutes * 60.0
        self.cpu_watchdog_s = cpu_watchdog_minutes * 60.0
        self.max_retries = max_retries
        self.resume = resume
        self.dry_synth = dry_synth
        self.no_gpu = no_gpu
        self._cli_token = token
        self.client = client
        self.qa_runner = qa_runner
        self.voice_verifier = voice_verifier
        self.render_verifier = render_verifier
        self.download_retries = max(1, download_retries)
        self.watch = bool(watch)
        self.watch_timeout_s = float(watch_timeout_minutes) * 60.0

        self.state_path = self.series_dir / "kaggle_episode_state.json"
        self.logs_dir = self.series_dir / "logs"
        self.run_dir = self.series_dir / "kaggle_run"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.state: dict[str, Any] = {}
        self._qa_executor = ThreadPoolExecutor(max_workers=min(4, max(1, len(chapters))))
        self._qa_futures: dict[str, Future] = {}

    def _preflight(self) -> None:
        """Fail fast before launching any Kaggle kernel: verify token, sync audit approvals, and datasets."""
        if not self.series_dir.is_dir():
            raise FileNotFoundError(f"Series directory not found: {self.series_dir}")

        if self.client is None:
            tok = resolve_kaggle_token(self._cli_token)
            self.client = KaggleClient(tok, kaggle_user=self.kaggle_user)

        if not self.watch:
            for ch_id in self.chapters:
                ch_dir = self.series_dir / "chapters" / ch_id
                panels_path = ch_dir / "panels.json"
                sb_path = ch_dir / "storyboard.json"
                if not panels_path.is_file():
                    raise FileNotFoundError(f"Pre-flight failed: missing {panels_path}")
                if not sb_path.is_file():
                    raise FileNotFoundError(f"Pre-flight failed: missing {sb_path}")
                sb_data = json.loads(sb_path.read_text(encoding="utf-8-sig"))
                gate_err = _enforce_pre_voiceover_sync_audit(sb_path, sb_data, skip_sync_audit=False)
                if gate_err:
                    raise RuntimeError(f"Pre-flight sync-audit gate refused {ch_id}: {gate_err}")

        required_datasets = [
            normalize_kaggle_ref(f"{self.kaggle_user}/{SPEECHCPP_DATASET_SLUG}"),
            normalize_kaggle_ref(f"{self.kaggle_user}/{AUTH_DATASET_SLUG}"),
            normalize_kaggle_ref(f"{self.kaggle_user}/{CACHE_DATASET_SLUG}"),
            normalize_kaggle_ref(f"{self.kaggle_user}/{SHARED_ASSETS_SLUG}"),
        ]
        missing = [ds for ds in required_datasets if not self.client.dataset_exists(ds)]
        if missing:
            raise RuntimeError(f"Pre-flight failed: missing required Kaggle datasets: {missing}")

    def _save_state(self) -> None:
        self.state["updated_at"] = _utc_now_iso()
        atomic_write_json(self.state_path, self.state)

    def _make_voice_batch_record(self, bid: str, chapters_slice: list[str]) -> dict[str, Any]:
        """Build a standardized voice batch state entry."""
        base_slug = sanitize_kaggle_slug(f"{self.episode_slug}-v-{bid}", max_len=44)
        return {
            "batch_id": bid,
            "chapters": list(chapters_slice),
            "primary_chapters": list(chapters_slice),
            "state": "PENDING",
            "attempt": 0,
            "retries_used": 0,
            "base_slug": base_slug,
            "active_slug": _slug_with_attempt(base_slug, 0),
            "started_at": None,
            "completed_at": None,
            "error": "",
        }

    def _init_or_load_state(self) -> None:
        if self.resume and self.state_path.is_file():
            loaded = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
            if loaded.get("chapters_order") == self.chapters:
                self.state = loaded
                assert self.client is not None
                changed = False
                if self.state.get("watch_timed_out"):
                    self.state["watch_timed_out"] = False
                    changed = True
                for bid in self.state.get("voice_batch_order", []):
                    b = self.state["voice_batches"][bid]
                    if b.get("state") == "PUSHING":
                        st, _ = self.client.get_kernel_status(self.kaggle_user, b["active_slug"])
                        b["state"] = "ACTIVE" if (st in ACTIVE_SESSION_STATES or st == "COMPLETE") else "PENDING"
                        changed = True
                for ch_id in self.chapters:
                    ch_st = self.state["chapters"][ch_id]
                    if ch_st.get("qa_state") == "RUNNING":
                        ch_st["qa_state"] = "PENDING"
                        changed = True
                    for task in list(ch_st.get("chunks", [])) + [ch_st.get("join", {})]:
                        if task.get("state") == "PUSHING":
                            st, _ = self.client.get_kernel_status(self.kaggle_user, task["active_slug"])
                            task["state"] = "ACTIVE" if (st in ACTIVE_SESSION_STATES or st == "COMPLETE") else "PENDING"
                            changed = True
                if changed:
                    self._save_state()
                return

        voice_batches: dict[str, dict[str, Any]] = {}
        batch_order: list[str] = []
        if not self.watch:
            for idx in range(0, len(self.chapters), self.voice_batch_size):
                slice_chs = self.chapters[idx : idx + self.voice_batch_size]
                bid = f"vb{len(batch_order) + 1:02d}"
                voice_batches[bid] = self._make_voice_batch_record(bid, slice_chs)
                batch_order.append(bid)

        chapters_state: dict[str, dict[str, Any]] = {}
        for ch_id in self.chapters:
            ch_short = sanitize_kaggle_slug(ch_id.replace("_", ""), max_len=10)
            render_base = sanitize_kaggle_slug(f"{self.episode_slug}-{ch_short}-r", max_len=36)
            chunk_specs: list[dict[str, Any]] = []
            if self.num_chunks > 1:
                for c_idx in range(1, self.num_chunks + 1):
                    c_base = sanitize_kaggle_slug(f"{render_base}-c{c_idx}", max_len=44)
                    chunk_specs.append({
                        "role": f"chunk_{c_idx}",
                        "index": c_idx,
                        "state": "PENDING",
                        "attempt": 0,
                        "retries_used": 0,
                        "base_slug": c_base,
                        "active_slug": _slug_with_attempt(c_base, 0),
                        "started_at": None,
                        "completed_at": None,
                        "error": "",
                    })
                j_base = sanitize_kaggle_slug(f"{render_base}-join", max_len=44)
                join_spec = {
                    "role": "join",
                    "state": "PENDING",
                    "attempt": 0,
                    "retries_used": 0,
                    "base_slug": j_base,
                    "active_slug": _slug_with_attempt(j_base, 0),
                    "started_at": None,
                    "completed_at": None,
                    "error": "",
                }
            else:
                a_base = sanitize_kaggle_slug(f"{render_base}-all", max_len=44)
                chunk_specs.append({
                    "role": "all",
                    "index": 1,
                    "state": "PENDING",
                    "attempt": 0,
                    "retries_used": 0,
                    "base_slug": a_base,
                    "active_slug": _slug_with_attempt(a_base, 0),
                    "started_at": None,
                    "completed_at": None,
                    "error": "",
                })
                join_spec = {
                    "role": "join_unused",
                    "state": "SKIPPED",
                    "attempt": 0,
                    "retries_used": 0,
                    "base_slug": "",
                    "active_slug": "",
                    "started_at": None,
                    "completed_at": None,
                    "error": "",
                }

            chapters_state[ch_id] = {
                "chapter_id": ch_id,
                "voice_state": "PENDING",
                "voice_kernel": "",
                "voice_pkg_dir": "",
                "render_state": "WAIT_VOICE",
                "render_dataset": sanitize_kaggle_slug(f"{self.episode_slug}-{ch_short}-job", max_len=44),
                "render_pkg_dir": "",
                "render_dataset_pushed": False,
                "chunks": chunk_specs,
                "join": join_spec,
                "qa_state": "WAIT_RENDER",
                "qa_report": {},
                "error": "",
            }

        self.state = {
            "schema_version": 1,
            "series_dir": str(self.series_dir),
            "episode_slug": self.episode_slug,
            "kaggle_user": self.kaggle_user,
            "watch": self.watch,
            "watch_timed_out": False,
            "num_chunks": self.num_chunks,
            "chapters_order": list(self.chapters),
            "voice_batch_order": batch_order,
            "voice_batches": voice_batches,
            "chapters": chapters_state,
            "metrics": {
                "started_at": _utc_now_iso(),
                "peak_concurrent_gpu": 0,
                "peak_concurrent_cpu": 0,
                "max_simultaneous_render_chapters": 0,
                "voice_render_overlap": False,
                "qa_cloud_overlap": False,
                "total_gpu_pushes": 0,
                "total_cpu_pushes": 0,
                "http_429_or_transient_handled": 0,
            },
        }
        self._save_state()

    def _save_kernel_log(self, slug: str) -> Path:
        assert self.client is not None
        log_path = self.logs_dir / f"kaggle_{slug}.log"
        try:
            _, log_txt = self.client.list_outputs_and_log(self.kaggle_user, slug)
            atomic_write_text(log_path, log_txt or f"(no log content returned for {self.kaggle_user}/{slug})\n")
        except Exception as exc:
            atomic_write_text(log_path, f"(failed to fetch Kaggle log for {self.kaggle_user}/{slug}: {exc})\n")
        return log_path

    def _verify_local_voice_outputs(self, ch_id: str) -> None:
        ch_dir = self.series_dir / "chapters" / ch_id
        voice_out = ch_dir / "voice_out"
        if self.voice_verifier is not None:
            self.voice_verifier(voice_out, ch_dir / "storyboard.json")
            return
        verify_wav_byte_integrity(voice_out / "voice.wav")
        rc = voice_job_main(["verify", "--out-dir", str(voice_out), "--storyboard", str(ch_dir / "storyboard.json")])
        if rc != 0:
            raise RuntimeError(f"prepare_kaggle_voice_job verify failed for {ch_id} (rc={rc})")

    def _download_and_verify_chapter_voice(self, slug: str, ch_id: str, allow_root_fallback: bool) -> bool:
        """Download outputs for `ch_id` with integrity retries; auto-deletes corrupt/truncated files."""
        assert self.client is not None
        ch_dir = self.series_dir / "chapters" / ch_id
        voice_out = ch_dir / "voice_out"
        voice_out.mkdir(parents=True, exist_ok=True)
        required = ("voice.wav", "timeline.json", "report.json", "narrator_female.voice.gguf")

        last_err: Exception | None = None
        for dl_try in range(self.download_retries):
            try:
                files, _ = self.client.list_outputs_and_log(self.kaggle_user, slug)
                mapped = _match_chapter_voice_files(files, ch_id, allow_root_fallback=allow_root_fallback)
                missing = [req for req in required if req not in mapped]
                if missing:
                    raise RuntimeError(f"Missing expected output files for {ch_id} on {slug}: {missing}")
                for fname, url in mapped.items():
                    self.client.download_url_to_path(url, voice_out / fname)
                if (voice_out / "outro_signoff.wav").is_file() and not (self.series_dir / "outro_signoff.wav").is_file():
                    shutil.copy2(voice_out / "outro_signoff.wav", self.series_dir / "outro_signoff.wav")
                self._verify_local_voice_outputs(ch_id)
                return True
            except Exception as exc:
                last_err = exc
                print(
                    f"[voice-download] {ch_id} from {slug} failed integrity check (try {dl_try + 1}/{self.download_retries}): {exc}",
                    flush=True,
                )
                for bad_name in ("voice.wav", "timeline.json", "report.json", "narrator_female.voice.gguf", "outro_signoff.wav"):
                    (voice_out / bad_name).unlink(missing_ok=True)
                if dl_try + 1 < self.download_retries:
                    time.sleep(min(5.0, max(0.05, self.poll_seconds * 0.25)))
        self.state["chapters"][ch_id]["error"] = f"Voice download/verify failed: {last_err}"
        return False

    def _download_and_verify_chapter_video(self, ch_id: str, slug: str) -> bool:
        """Download final.mp4 into chapter_clean.mp4 with integrity retries; auto-deletes corrupt files."""
        assert self.client is not None
        ch_dir = self.series_dir / "chapters" / ch_id
        out_mp4 = ch_dir / "chapter_clean.mp4"
        tl_path = ch_dir / "voice_out" / "timeline.json"

        last_err: Exception | None = None
        for dl_try in range(self.download_retries):
            try:
                files, _ = self.client.list_outputs_and_log(self.kaggle_user, slug)
                match = next((f for f in files if Path(f["fileName"]).name == "final.mp4"), None)
                if not match:
                    raise RuntimeError(f"final.mp4 missing from {slug} outputs")
                self.client.download_url_to_path(match["url"], out_mp4)
                if self.render_verifier is not None:
                    self.render_verifier(out_mp4, tl_path)
                else:
                    rc = render_job_main(["verify", "--video", str(out_mp4), "--timeline", str(tl_path)])
                    if rc != 0:
                        raise RuntimeError(f"prepare_kaggle_render_job verify failed for {ch_id} (rc={rc})")
                return True
            except Exception as exc:
                last_err = exc
                print(
                    f"[render-download] {ch_id} from {slug} failed verify (try {dl_try + 1}/{self.download_retries}): {exc}",
                    flush=True,
                )
                out_mp4.unlink(missing_ok=True)
                if dl_try + 1 < self.download_retries:
                    time.sleep(min(5.0, max(0.05, self.poll_seconds * 0.25)))
        self.state["chapters"][ch_id]["error"] = f"Render download/verify failed: {last_err}"
        return False

    def _run_qa_task(self, ch_id: str) -> tuple[str, bool, dict]:
        ch_dir = self.series_dir / "chapters" / ch_id
        mp4 = ch_dir / "chapter_clean.mp4"
        tl = ch_dir / "voice_out" / "timeline.json"
        qa_out = ch_dir / "qa_out"
        qa_out.mkdir(parents=True, exist_ok=True)
        if self.qa_runner is not None:
            return ch_id, *self.qa_runner(mp4, tl, self.series_dir, qa_out, ch_id)

        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "qa_video.py"),
            "--video", str(mp4),
            "--timeline", str(tl),
            "--series-dir", str(self.series_dir),
            "--out-dir", str(qa_out),
            "--chapter-id", ch_id,
        ]
        delta_path = ch_dir / "memory_delta.json"
        if delta_path.is_file():
            cmd.extend(["--delta", str(delta_path)])
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        rep_path = qa_out / "qa_report.json"
        rep = json.loads(rep_path.read_text(encoding="utf-8-sig")) if rep_path.is_file() else {
            "status": "PASS" if proc.returncode == 0 else "FAIL",
            "stdout": proc.stdout[-500:],
            "stderr": proc.stderr[-500:],
        }
        return ch_id, (proc.returncode == 0), rep

    def _split_voice_batch(self, batch: dict[str, Any], reason: str) -> None:
        """Auto-split a failed/timed-out multi-chapter voice batch into individual solo GPU jobs."""
        assert self.client is not None
        slug = batch["active_slug"]
        unresolved: list[str] = []
        multi_chs = list(batch["chapters"])
        for idx, ch_id in enumerate(multi_chs):
            ch_st = self.state["chapters"][ch_id]
            if ch_st["voice_state"] == "VERIFIED":
                continue
            ok = self._download_and_verify_chapter_voice(slug, ch_id, allow_root_fallback=(idx == 0))
            if ok:
                ch_st["voice_state"] = "VERIFIED"
                ch_st["voice_kernel"] = f"{self.kaggle_user}/{slug}"
                ch_st["render_state"] = "WAIT_PREP"
            else:
                unresolved.append(ch_id)

        batch["state"] = "SPLIT"
        batch["completed_at"] = _utc_now_iso()
        batch["error"] = f"{reason}; split remaining {unresolved}"
        for ch_id in unresolved:
            ch_short = sanitize_kaggle_slug(ch_id.replace("_", ""), max_len=10)
            solo_bid = f"{batch['batch_id']}_{ch_short}"
            solo_base = sanitize_kaggle_slug(f"{self.episode_slug}-v-{ch_short}", max_len=44)
            solo_attempt = 0
            self.state["voice_batches"][solo_bid] = {
                "batch_id": solo_bid,
                "chapters": [ch_id],
                "primary_chapters": [ch_id],
                "state": "PENDING",
                "attempt": solo_attempt,
                "retries_used": 0,
                "base_slug": solo_base,
                "active_slug": _slug_with_attempt(solo_base, solo_attempt),
                "started_at": None,
                "completed_at": None,
                "error": "",
            }
            if solo_bid not in self.state["voice_batch_order"]:
                self.state["voice_batch_order"].append(solo_bid)
        self._save_state()

    def _active_gpu_batches(self) -> list[dict[str, Any]]:
        if self.no_gpu:
            return []
        return [
            self.state["voice_batches"][bid]
            for bid in self.state["voice_batch_order"]
            if self.state["voice_batches"][bid]["state"] == "ACTIVE"
        ]

    def _active_cpu_tasks(self) -> list[tuple[str, dict[str, Any]]]:
        active: list[tuple[str, dict[str, Any]]] = []
        if self.no_gpu:
            for bid in self.state["voice_batch_order"]:
                b = self.state["voice_batches"][bid]
                if b["state"] == "ACTIVE":
                    active.append((f"voice:{bid}", b))
        for ch_id in self.chapters:
            ch_st = self.state["chapters"][ch_id]
            for c_spec in ch_st["chunks"]:
                if c_spec["state"] == "ACTIVE":
                    active.append((ch_id, c_spec))
            if ch_st["join"]["state"] == "ACTIVE":
                active.append((ch_id, ch_st["join"]))
        return active

    def _prepare_render_chapter(self, ch_id: str) -> None:
        assert self.client is not None
        ch_st = self.state["chapters"][ch_id]
        ch_dir = self.series_dir / "chapters" / ch_id
        pkg_dir = self.run_dir / "render" / ch_id
        ds_slug = ch_st["render_dataset"]
        ch_short = sanitize_kaggle_slug(ch_id.replace("_", ""), max_len=10)
        kernel_prefix = sanitize_kaggle_slug(f"{self.episode_slug}-{ch_short}-r", max_len=36)

        rc = render_job_main(
            [
                "package",
                "--panels-manifest", str(ch_dir / "panels.json"),
                "--storyboard", str(ch_dir / "storyboard.json"),
                "--timeline", str(ch_dir / "voice_out" / "timeline.json"),
                "--voice-kernel", ch_st["voice_kernel"],
                "--shared-assets-dataset", f"{self.kaggle_user}/{SHARED_ASSETS_SLUG}",
                "--out-dir", str(pkg_dir),
                "--kaggle-user", self.kaggle_user,
                "--dataset-slug", ds_slug,
                "--kernel-prefix", kernel_prefix,
                "--panel-codec", "webp",
                "--num-chunks", str(self.num_chunks),
                "--token", self.client.token,
            ]
        )
        if rc != 0:
            raise RuntimeError(f"prepare_kaggle_render_job package failed for {ch_id} (rc={rc})")
        ch_st["render_pkg_dir"] = str(pkg_dir)

        if not ch_st["render_dataset_pushed"]:
            tar_path = pkg_dir / "dataset" / "job.tar"
            self.client.push_dataset_tar(tar_path, f"{self.kaggle_user}/{ds_slug}", f"render:{ch_id}")
            ch_st["render_dataset_pushed"] = True

        ch_st["render_state"] = "CHUNKS_READY"
        self._save_state()

    def _record_parallel_metrics(self) -> None:
        m = self.state["metrics"]
        gpu_now = len(self._active_gpu_batches())
        cpu_tasks = self._active_cpu_tasks()
        cpu_now = len(cpu_tasks)
        render_chs_now = len({ch for ch, _ in cpu_tasks if not ch.startswith("voice:")})
        m["peak_concurrent_gpu"] = max(m["peak_concurrent_gpu"], gpu_now)
        m["peak_concurrent_cpu"] = max(m["peak_concurrent_cpu"], cpu_now)
        m["max_simultaneous_render_chapters"] = max(m["max_simultaneous_render_chapters"], render_chs_now)
        if gpu_now > 0 and cpu_now > 0:
            m["voice_render_overlap"] = True
        if any(not f.done() for f in self._qa_futures.values()) and (gpu_now > 0 or cpu_now > 0):
            m["qa_cloud_overlap"] = True

    def _all_done(self) -> bool:
        voice_pending_or_active = any(
            self.state["voice_batches"][bid]["state"] in ("PENDING", "ACTIVE")
            for bid in self.state["voice_batch_order"]
        )
        if voice_pending_or_active:
            return False
        for ch_id in self.chapters:
            ch_st = self.state["chapters"][ch_id]
            if ch_st["voice_state"] not in ("VERIFIED", "VOICE_FAILED"):
                return False
            if ch_st["voice_state"] == "VERIFIED":
                if ch_st["render_state"] not in ("VERIFIED", "RENDER_FAILED"):
                    return False
                if ch_st["render_state"] == "VERIFIED" and ch_st["qa_state"] not in ("PASS", "QA_FAILED"):
                    return False
        if any(not fut.done() for fut in self._qa_futures.values()):
            return False
        return True

    def _is_chapter_already_done(self, ch_id: str) -> tuple[bool, dict[str, Any] | None]:
        """Return (True, qa_report) if chapter already has a valid chapter_clean.mp4 and passed QA."""
        ch_dir = self.series_dir / "chapters" / ch_id
        mp4 = ch_dir / "chapter_clean.mp4"
        qa_rep_path = ch_dir / "qa_out" / "qa_report.json"
        tl_path = ch_dir / "voice_out" / "timeline.json"
        if not mp4.is_file() or mp4.stat().st_size == 0 or not qa_rep_path.is_file():
            return False, None
        try:
            qa_rep = json.loads(qa_rep_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return False, None
        if not isinstance(qa_rep, dict) or qa_rep.get("status") != "PASS":
            return False, None
        try:
            if self.render_verifier is not None:
                self.render_verifier(mp4, tl_path)
            elif tl_path.is_file():
                rc = render_job_main(["verify", "--video", str(mp4), "--timeline", str(tl_path)])
                if rc != 0:
                    return False, None
        except Exception:
            return False, None
        return True, qa_rep

    def _is_chapter_ready(self, ch_id: str) -> bool:
        """Return True when panels/ is non-empty, storyboard.json parses cleanly, and vision_sync_approved == true."""
        ch_dir = self.series_dir / "chapters" / ch_id
        panels_dir = ch_dir / "panels"
        panels_path = ch_dir / "panels.json"
        sb_path = ch_dir / "storyboard.json"
        audit_report_path = ch_dir / "sync_audit" / "sync_audit_report.json"
        try:
            if not panels_dir.is_dir() or not any(p.is_file() for p in panels_dir.iterdir()):
                return False
            if not panels_path.is_file() or not sb_path.is_file() or not audit_report_path.is_file():
                return False
            panels_data = json.loads(panels_path.read_text(encoding="utf-8-sig"))
            sb_data = json.loads(sb_path.read_text(encoding="utf-8-sig"))
            rep = json.loads(audit_report_path.read_text(encoding="utf-8-sig"))
            if not isinstance(panels_data, dict) or not isinstance(sb_data, dict) or not isinstance(rep, dict):
                return False
            if rep.get("vision_sync_approved") is not True or rep.get("status") != "PASS":
                return False
            return _enforce_pre_voiceover_sync_audit(sb_path, sb_data, skip_sync_audit=False) is None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError):
            return False

    def _next_voice_batch_id(self) -> str:
        """Return next sequential vbXX identifier without colliding with split or resumed batches."""
        max_n = 0
        for bid in self.state.get("voice_batches", {}):
            m = re.fullmatch(r"vb(\d+)", str(bid))
            if m:
                max_n = max(max_n, int(m.group(1)))
        return f"vb{max_n + 1:02d}"

    def _scan_and_batch_watch_chapters(self) -> bool:
        """Scan unbatched chapters in ascending order, skip already-done ones, and form vbXX batches."""
        assigned: set[str] = set()
        for bid in self.state.get("voice_batch_order", []):
            assigned.update(self.state["voice_batches"][bid].get("chapters", []))
        for ch_id in self.chapters:
            if self.state["chapters"][ch_id]["voice_state"] in ("VERIFIED", "VOICE_FAILED"):
                assigned.add(ch_id)

        changed = False
        for ch_id in self.chapters:
            if ch_id in assigned:
                continue
            done, qa_rep = self._is_chapter_already_done(ch_id)
            if done:
                ch_st = self.state["chapters"][ch_id]
                ch_st["voice_state"] = "VERIFIED"
                ch_st["render_state"] = "VERIFIED"
                ch_st["qa_state"] = "PASS"
                ch_st["qa_report"] = qa_rep or {}
                ch_st["skipped_already_done"] = True
                for c_spec in ch_st["chunks"]:
                    if c_spec["state"] == "PENDING":
                        c_spec["state"] = "SKIPPED"
                if ch_st["join"]["state"] == "PENDING":
                    ch_st["join"]["state"] = "SKIPPED"
                assigned.add(ch_id)
                changed = True

        unbatched = sorted((c for c in self.chapters if c not in assigned), key=_chapter_sort_key)
        ready_unbatched = [c for c in unbatched if self._is_chapter_ready(c)]

        while len(ready_unbatched) >= self.voice_batch_size:
            slice_chs = ready_unbatched[: self.voice_batch_size]
            bid = self._next_voice_batch_id()
            self.state["voice_batches"][bid] = self._make_voice_batch_record(bid, slice_chs)
            self.state["voice_batch_order"].append(bid)
            ready_unbatched = ready_unbatched[self.voice_batch_size :]
            slice_set = set(slice_chs)
            unbatched = [c for c in unbatched if c not in slice_set]
            changed = True

        if ready_unbatched and len(ready_unbatched) == len(unbatched):
            bid = self._next_voice_batch_id()
            self.state["voice_batches"][bid] = self._make_voice_batch_record(bid, ready_unbatched)
            self.state["voice_batch_order"].append(bid)
            changed = True

        if changed:
            self._save_state()
        return changed

    def _has_active_or_pending_ready_work(self) -> bool:
        """Return True if any GPU, CPU, or QA job is active or queued for already-ready chapters."""
        if self._active_gpu_batches() or self._active_cpu_tasks():
            return True
        if any(not fut.done() for fut in self._qa_futures.values()):
            return True
        if any(
            self.state["voice_batches"][bid]["state"] in ("PENDING", "PUSHING")
            for bid in self.state["voice_batch_order"]
        ):
            return True
        for ch_id in self.chapters:
            ch_st = self.state["chapters"][ch_id]
            if ch_st["voice_state"] == "VERIFIED" and ch_st["render_state"] in (
                "WAIT_PREP",
                "CHUNKS_READY",
                "CHUNKS_RUNNING",
            ):
                return True
            if ch_st["render_state"] == "VERIFIED" and ch_st["qa_state"] in ("PENDING", "RUNNING"):
                return True
        return False

    def run(self) -> dict[str, Any]:
        """Run pre-flight checks and execute the 3-lane parallel event loop until all chapters finish."""
        self._preflight()
        assert self.client is not None
        self._init_or_load_state()
        last_gpu_push_at = 0.0
        watch_idle_since: float | None = None
        watch_timed_out = False

        while True:
            # 1. Reap completed local QA futures (non-blocking)
            for ch_id in list(self._qa_futures.keys()):
                fut = self._qa_futures[ch_id]
                if not fut.done():
                    continue
                self._qa_futures.pop(ch_id)
                ch_st = self.state["chapters"][ch_id]
                try:
                    _, passed, rep = fut.result()
                    ch_st["qa_report"] = rep
                    ch_st["qa_state"] = "PASS" if passed else "QA_FAILED"
                    if not passed:
                        ch_st["error"] = f"QA failed: {rep.get('failures', [])}"
                except Exception as exc:
                    ch_st["qa_state"] = "QA_FAILED"
                    ch_st["error"] = f"QA exception: {exc}"
                self._save_state()

            # 2. Poll ACTIVE Voice Batches
            for bid in list(self.state["voice_batch_order"]):
                batch = self.state["voice_batches"][bid]
                if batch["state"] != "ACTIVE":
                    continue
                slug = batch["active_slug"]
                elapsed = time.time() - float(batch["started_at"] or time.time())
                status, _ = self.client.get_kernel_status(self.kaggle_user, slug)

                timed_out = elapsed > self.gpu_watchdog_s and status != "COMPLETE"
                failed_state = status in ("ERROR", "CANCEL_ACKNOWLEDGED")
                if timed_out or failed_state:
                    reason = f"watchdog ({elapsed:.0f}s > {self.gpu_watchdog_s:.0f}s)" if timed_out else f"kernel {status}"
                    if timed_out:
                        self.client.cancel_kernel(self.kaggle_user, slug)
                    log_p = self._save_kernel_log(slug)
                    print(f"[voice-fail] {bid} ({slug}) {reason}; log saved to {log_p.name}", flush=True)

                    if len(batch["chapters"]) > 1:
                        self._split_voice_batch(batch, reason)
                    elif batch["retries_used"] < self.max_retries:
                        batch["retries_used"] += 1
                        batch["attempt"] += 1
                        batch["active_slug"] = _slug_with_attempt(batch["base_slug"], batch["attempt"])
                        batch["state"] = "PENDING"
                        batch["started_at"] = None
                        batch["error"] = reason
                        self._save_state()
                    else:
                        batch["state"] = "FAILED"
                        batch["completed_at"] = _utc_now_iso()
                        batch["error"] = f"{reason} (max retries exhausted)"
                        for ch_id in batch["chapters"]:
                            ch_st = self.state["chapters"][ch_id]
                            if ch_st["voice_state"] != "VERIFIED":
                                ch_st["voice_state"] = "VOICE_FAILED"
                                ch_st["render_state"] = "SKIPPED"
                                ch_st["qa_state"] = "SKIPPED"
                                ch_st["error"] = batch["error"]
                        self._save_state()
                    continue

                if status == "COMPLETE":
                    batch_chs = list(batch["chapters"])
                    all_ok = True
                    failed_chs: list[str] = []
                    for idx, ch_id in enumerate(batch_chs):
                        ch_st = self.state["chapters"][ch_id]
                        if ch_st["voice_state"] == "VERIFIED":
                            continue
                        ok = self._download_and_verify_chapter_voice(slug, ch_id, allow_root_fallback=(idx == 0))
                        if ok:
                            ch_st["voice_state"] = "VERIFIED"
                            ch_st["voice_kernel"] = f"{self.kaggle_user}/{slug}"
                            ch_st["render_state"] = "WAIT_PREP"
                        else:
                            all_ok = False
                            failed_chs.append(ch_id)

                    if all_ok:
                        batch["state"] = "COMPLETE"
                        batch["completed_at"] = _utc_now_iso()
                        self._save_state()
                    else:
                        self._save_kernel_log(slug)
                        if len(batch_chs) > 1:
                            self._split_voice_batch(batch, f"incomplete/corrupt outputs for {failed_chs}")
                        elif batch["retries_used"] < self.max_retries:
                            batch["retries_used"] += 1
                            batch["attempt"] += 1
                            batch["active_slug"] = _slug_with_attempt(batch["base_slug"], batch["attempt"])
                            batch["state"] = "PENDING"
                            batch["started_at"] = None
                            self._save_state()
                        else:
                            batch["state"] = "FAILED"
                            batch["completed_at"] = _utc_now_iso()
                            for ch_id in failed_chs:
                                ch_st = self.state["chapters"][ch_id]
                                ch_st["voice_state"] = "VOICE_FAILED"
                                ch_st["render_state"] = "SKIPPED"
                                ch_st["qa_state"] = "SKIPPED"
                            self._save_state()

            # 3. Poll ACTIVE Render CPU Tasks (chunks + joins across ALL chapters)
            for ch_id in self.chapters:
                ch_st = self.state["chapters"][ch_id]
                if ch_st["render_state"] in ("VERIFIED", "RENDER_FAILED", "SKIPPED"):
                    continue

                # Poll chunks
                for task in ch_st["chunks"]:
                    if task["state"] != "ACTIVE":
                        continue
                    slug = task["active_slug"]
                    elapsed = time.time() - float(task["started_at"] or time.time())
                    status, _ = self.client.get_kernel_status(self.kaggle_user, slug)
                    timed_out = elapsed > self.cpu_watchdog_s and status != "COMPLETE"
                    failed_state = status in ("ERROR", "CANCEL_ACKNOWLEDGED")
                    if timed_out or failed_state:
                        reason = f"cpu watchdog ({elapsed:.0f}s)" if timed_out else f"kernel {status}"
                        if timed_out:
                            self.client.cancel_kernel(self.kaggle_user, slug)
                        self._save_kernel_log(slug)
                        if task["retries_used"] < self.max_retries:
                            task["retries_used"] += 1
                            task["attempt"] += 1
                            task["active_slug"] = _slug_with_attempt(task["base_slug"], task["attempt"])
                            task["state"] = "PENDING"
                            task["started_at"] = None
                            task["error"] = reason
                        else:
                            task["state"] = "FAILED"
                            task["error"] = f"{reason} (max retries exhausted)"
                            ch_st["render_state"] = "RENDER_FAILED"
                            ch_st["qa_state"] = "SKIPPED"
                            ch_st["error"] = task["error"]
                        self._save_state()
                    elif status == "COMPLETE":
                        if task["role"] == "all":
                            if self._download_and_verify_chapter_video(ch_id, slug):
                                task["state"] = "COMPLETE"
                                task["completed_at"] = _utc_now_iso()
                                ch_st["render_state"] = "VERIFIED"
                                ch_st["qa_state"] = "RUNNING"
                                self._qa_futures[ch_id] = self._qa_executor.submit(self._run_qa_task, ch_id)
                            elif task["retries_used"] < self.max_retries:
                                task["retries_used"] += 1
                                task["attempt"] += 1
                                task["active_slug"] = _slug_with_attempt(task["base_slug"], task["attempt"])
                                task["state"] = "PENDING"
                                task["started_at"] = None
                            else:
                                task["state"] = "FAILED"
                                ch_st["render_state"] = "RENDER_FAILED"
                                ch_st["qa_state"] = "SKIPPED"
                            self._save_state()
                        else:
                            task["state"] = "COMPLETE"
                            task["completed_at"] = _utc_now_iso()
                            self._save_state()

                # Poll join
                j_task = ch_st["join"]
                if j_task["state"] == "ACTIVE":
                    slug = j_task["active_slug"]
                    elapsed = time.time() - float(j_task["started_at"] or time.time())
                    status, _ = self.client.get_kernel_status(self.kaggle_user, slug)
                    timed_out = elapsed > self.cpu_watchdog_s and status != "COMPLETE"
                    failed_state = status in ("ERROR", "CANCEL_ACKNOWLEDGED")
                    if timed_out or failed_state:
                        reason = f"join watchdog ({elapsed:.0f}s)" if timed_out else f"kernel {status}"
                        if timed_out:
                            self.client.cancel_kernel(self.kaggle_user, slug)
                        self._save_kernel_log(slug)
                        if j_task["retries_used"] < self.max_retries:
                            j_task["retries_used"] += 1
                            j_task["attempt"] += 1
                            j_task["active_slug"] = _slug_with_attempt(j_task["base_slug"], j_task["attempt"])
                            j_task["state"] = "PENDING"
                            j_task["started_at"] = None
                            j_task["error"] = reason
                        else:
                            j_task["state"] = "FAILED"
                            j_task["error"] = f"{reason} (max retries exhausted)"
                            ch_st["render_state"] = "RENDER_FAILED"
                            ch_st["qa_state"] = "SKIPPED"
                            ch_st["error"] = j_task["error"]
                        self._save_state()
                    elif status == "COMPLETE":
                        if self._download_and_verify_chapter_video(ch_id, slug):
                            j_task["state"] = "COMPLETE"
                            j_task["completed_at"] = _utc_now_iso()
                            ch_st["render_state"] = "VERIFIED"
                            ch_st["qa_state"] = "RUNNING"
                            self._qa_futures[ch_id] = self._qa_executor.submit(self._run_qa_task, ch_id)
                        elif j_task["retries_used"] < self.max_retries:
                            j_task["retries_used"] += 1
                            j_task["attempt"] += 1
                            j_task["active_slug"] = _slug_with_attempt(j_task["base_slug"], j_task["attempt"])
                            j_task["state"] = "PENDING"
                            j_task["started_at"] = None
                        else:
                            j_task["state"] = "FAILED"
                            ch_st["render_state"] = "RENDER_FAILED"
                            ch_st["qa_state"] = "SKIPPED"
                        self._save_state()

            # 4. Prepare render packages/datasets for any newly voice-verified chapters (and resume pending QA)
            for ch_id in self.chapters:
                ch_st = self.state["chapters"][ch_id]
                if ch_st["render_state"] == "VERIFIED" and ch_st["qa_state"] == "PENDING" and ch_id not in self._qa_futures:
                    ch_st["qa_state"] = "RUNNING"
                    self._qa_futures[ch_id] = self._qa_executor.submit(self._run_qa_task, ch_id)
                    self._save_state()
                if ch_st["voice_state"] == "VERIFIED" and ch_st["render_state"] == "WAIT_PREP":
                    try:
                        self._prepare_render_chapter(ch_id)
                    except Exception as exc:
                        ch_st["render_state"] = "RENDER_FAILED"
                        ch_st["qa_state"] = "SKIPPED"
                        ch_st["error"] = f"Render prep/upload failed: {exc}"
                        self._save_state()

            # 4.5. In --watch mode, scan newly ready chapters and form dynamic vbXX batches
            if self.watch:
                self._scan_and_batch_watch_chapters()

            # 5. Dispatch PENDING Voice Batches (<= max_gpu, or shared <= max_cpu if --no-gpu)
            for bid in list(self.state["voice_batch_order"]):
                batch = self.state["voice_batches"][bid]
                if batch["state"] != "PENDING":
                    continue
                if self.no_gpu:
                    if len(self._active_cpu_tasks()) >= self.max_cpu:
                        break
                elif len(self._active_gpu_batches()) >= self.max_gpu:
                    break

                if not self.no_gpu and last_gpu_push_at > 0 and self.client.push_stagger_s > 0:
                    gap = time.time() - last_gpu_push_at
                    if gap < self.client.push_stagger_s:
                        time.sleep(self.client.push_stagger_s - gap)

                slug = batch["active_slug"]
                pkg_dir = self.run_dir / "voice" / slug
                sb_args: list[str] = []
                for ch_id in batch["chapters"]:
                    sb_args.append(str(self.series_dir / "chapters" / ch_id / "storyboard.json"))
                cmd = [
                    "package",
                    "--storyboards", *sb_args,
                    "--out-dir", str(pkg_dir),
                    "--kaggle-user", self.kaggle_user,
                    "--kernel-slug", slug,
                    "--token", self.client.token,
                ]
                if self.dry_synth:
                    cmd.append("--dry-synth")
                if self.no_gpu:
                    cmd.append("--no-gpu")
                rc = voice_job_main(cmd)
                if rc != 0:
                    raise RuntimeError(f"prepare_kaggle_voice_job package failed for {bid} (rc={rc})")

                payload = _build_kernel_payload_from_voice_pkg(pkg_dir, slug, self.kaggle_user, enable_gpu=not self.no_gpu)
                batch["state"] = "PUSHING"
                batch["started_at"] = batch["started_at"] or time.time()
                self._save_state()
                self.client.push_kernel(payload)
                last_gpu_push_at = time.time()
                batch["state"] = "ACTIVE"
                self.state["metrics"]["total_gpu_pushes"] += 1 if not self.no_gpu else 0
                if self.no_gpu:
                    self.state["metrics"]["total_cpu_pushes"] += 1
                self._save_state()

            # 6. Dispatch CPU Render Jobs across ALL ready chapters simultaneously (<= max_cpu)
            # 6a. Prioritize join jobs for chapters whose chunks are all COMPLETE
            for ch_id in self.chapters:
                if len(self._active_cpu_tasks()) >= self.max_cpu:
                    break
                ch_st = self.state["chapters"][ch_id]
                if ch_st["render_state"] not in ("CHUNKS_READY", "CHUNKS_RUNNING"):
                    continue
                if self.num_chunks > 1 and all(c["state"] == "COMPLETE" for c in ch_st["chunks"]) and ch_st["join"]["state"] == "PENDING":
                    j_task = ch_st["join"]
                    pkg_dir = Path(ch_st["render_pkg_dir"])
                    winning_chunks = [f"{self.kaggle_user}/{c['active_slug']}" for c in ch_st["chunks"]]
                    k_sources = [ch_st["voice_kernel"]] + winning_chunks
                    payload = _build_kernel_payload_from_render_meta(
                        pkg_dir / "scripts" / "join_job.py",
                        pkg_dir / "scripts" / "join_job_meta.json",
                        j_task["active_slug"],
                        self.kaggle_user,
                        override_kernel_sources=k_sources,
                    )
                    j_task["state"] = "PUSHING"
                    j_task["started_at"] = j_task["started_at"] or time.time()
                    self._save_state()
                    self.client.push_kernel(payload)
                    j_task["state"] = "ACTIVE"
                    self.state["metrics"]["total_cpu_pushes"] += 1
                    self._save_state()

            # 6b. Fill ALL remaining free CPU slots across ALL chapters with PENDING chunks (never wait chapter-by-chapter)
            for ch_id in self.chapters:
                if len(self._active_cpu_tasks()) >= self.max_cpu:
                    break
                ch_st = self.state["chapters"][ch_id]
                if ch_st["render_state"] not in ("CHUNKS_READY", "CHUNKS_RUNNING"):
                    continue
                pkg_dir = Path(ch_st["render_pkg_dir"])
                for task in ch_st["chunks"]:
                    if len(self._active_cpu_tasks()) >= self.max_cpu:
                        break
                    if task["state"] != "PENDING":
                        continue
                    if self.num_chunks > 1:
                        script_name = f"chunk_{task['index']}_of_{self.num_chunks}.py"
                        meta_name = f"chunk_{task['index']}_of_{self.num_chunks}_meta.json"
                    else:
                        script_name = "all_in_one.py"
                        meta_name = "all_in_one_meta.json"
                    payload = _build_kernel_payload_from_render_meta(
                        pkg_dir / "scripts" / script_name,
                        pkg_dir / "scripts" / meta_name,
                        task["active_slug"],
                        self.kaggle_user,
                    )
                    task["state"] = "PUSHING"
                    task["started_at"] = task["started_at"] or time.time()
                    ch_st["render_state"] = "CHUNKS_RUNNING"
                    self._save_state()
                    self.client.push_kernel(payload)
                    task["state"] = "ACTIVE"
                    self.state["metrics"]["total_cpu_pushes"] += 1
                    self._save_state()

            self._record_parallel_metrics()
            self._save_state()

            if self._all_done():
                break
            if self.watch:
                if self._has_active_or_pending_ready_work():
                    watch_idle_since = None
                else:
                    now_mono = time.monotonic()
                    if watch_idle_since is None:
                        watch_idle_since = now_mono
                    elif (now_mono - watch_idle_since) >= self.watch_timeout_s:
                        watch_timed_out = True
                        print(
                            f"[watch-timeout] Idle {now_mono - watch_idle_since:.1f}s with 0 active jobs "
                            "and unready chapters remaining; saving state and exiting cleanly.",
                            flush=True,
                        )
                        break
            time.sleep(self.poll_seconds)

        self._qa_executor.shutdown(wait=True)
        self.state["watch_timed_out"] = watch_timed_out
        self.state["metrics"]["finished_at"] = _utc_now_iso()
        self.state["metrics"]["http_429_or_transient_handled"] = getattr(self.client, "transient_retries", 0)
        self.state["metrics"]["dataset_propagation_retries"] = getattr(self.client, "prop_retries", 0)
        self._save_state()

        summary = {
            "schema_version": 1,
            "series_dir": str(self.series_dir),
            "episode_slug": self.episode_slug,
            "watch_timed_out": watch_timed_out,
            "chapters": {
                ch_id: {
                    "voice_state": self.state["chapters"][ch_id]["voice_state"],
                    "render_state": self.state["chapters"][ch_id]["render_state"],
                    "qa_state": self.state["chapters"][ch_id]["qa_state"],
                    "voice_kernel": self.state["chapters"][ch_id]["voice_kernel"],
                    "error": self.state["chapters"][ch_id]["error"],
                }
                for ch_id in self.chapters
            },
            "metrics": self.state["metrics"],
            "all_passed": all(self.state["chapters"][c]["qa_state"] == "PASS" for c in self.chapters),
        }
        atomic_write_json(self.logs_dir / "kaggle_episode_summary.json", summary)
        return summary


def format_compact_summary(summary: dict[str, Any]) -> str:
    """Render a compact <= 10-line summary for main-chat consumption."""
    chs = summary["chapters"]
    m = summary["metrics"]
    passed = [c for c, v in chs.items() if v["qa_state"] == "PASS"]
    failed = [f"{c}({v['qa_state']})" for c, v in chs.items() if v["qa_state"] != "PASS"]
    status_label = "PASS" if summary["all_passed"] else ("WATCH_TIMEOUT" if summary.get("watch_timed_out") else "PARTIAL_FAIL")
    lines = [
        f"EPISODE: {summary['episode_slug']} | status={status_label} ({len(passed)}/{len(chs)} passed)",
        f"PARALLEL: peak_gpu={m['peak_concurrent_gpu']} | peak_cpu={m['peak_concurrent_cpu']} | max_sim_chapters={m['max_simultaneous_render_chapters']} | voice_render_overlap={m['voice_render_overlap']} | qa_overlap={m['qa_cloud_overlap']}",
        f"PUSHES: gpu={m['total_gpu_pushes']} | cpu={m['total_cpu_pushes']} | failed={failed or 'none'}",
        f"SUMMARY_JSON: {Path(summary['series_dir']) / 'logs' / 'kaggle_episode_summary.json'}",
    ]
    return "\n".join(lines[:10])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_kaggle_episode.py",
        description="Stateful 3-lane parallel Kaggle orchestrator (Dual T4 Voice + 5x CPU Render + Local QA).",
    )
    p.add_argument("--series-dir", required=True, type=Path, help="Series directory (contains chapters/ch_NNNN/).")
    p.add_argument("--chapters", required=True, help="Chapter range/list (e.g. ch_0001..ch_0012 or ch_0001,ch_0002).")
    p.add_argument("--episode-slug", default="", help="Kaggle slug prefix (auto-derived if omitted).")
    p.add_argument("--kaggle-user", default="oceanhave", help="Kaggle username (default: oceanhave).")
    p.add_argument("--voice-batch-size", type=int, default=3, help="Chapters per GPU voice batch (default: 3).")
    p.add_argument("--max-gpu", type=int, default=2, help="Max concurrent GPU notebooks (default: 2).")
    p.add_argument("--max-cpu", type=int, default=5, help="Max concurrent CPU render notebooks across all chapters (default: 5).")
    p.add_argument(
        "--num-chunks",
        default="auto",
        help="CPU chunks per chapter: 'auto' (1ch->5, 2ch->2, >=3ch->1) or 1..5 (default: auto).",
    )
    p.add_argument("--poll-seconds", type=float, default=30.0, help="Status polling interval in seconds (default: 30).")
    p.add_argument("--gpu-watchdog-minutes", type=float, default=85.0, help="GPU kernel timeout in minutes (default: 85).")
    p.add_argument("--cpu-watchdog-minutes", type=float, default=30.0, help="CPU kernel timeout in minutes (default: 30).")
    p.add_argument("--max-retries", type=int, default=2, help="Max retries per failed/timed-out kernel (default: 2).")
    p.add_argument("--resume", action="store_true", help="Resume from <series-dir>/kaggle_episode_state.json without duplicate pushes.")
    p.add_argument("--dry-synth", action="store_true", help="Bake MANGA_DRY_SYNTH=1 into voice jobs.")
    p.add_argument("--no-gpu", action="store_true", help="Run voice jobs on CPU (0 GPU quota) instead of Dual T4 GPU.")
    p.add_argument(
        "--watch",
        action="store_true",
        help="Rolling watch mode: start with initially ready chapters and dynamically batch newly approved chapters.",
    )
    p.add_argument(
        "--watch-timeout-min",
        type=int,
        default=30,
        help="Idle timeout in minutes when 0 GPU/CPU/QA jobs are active and unready chapters remain (default: 30).",
    )
    p.add_argument("--token", default=None, help="Optional Kaggle Bearer token override.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        chapters = parse_chapters_arg(args.chapters)
        ep_slug = args.episode_slug.strip() or sanitize_kaggle_slug(
            f"{args.series_dir.resolve().name}-{chapters[0].replace('_', '')}-{chapters[-1].replace('_', '')}",
            max_len=24,
        )
        orch = EpisodeOrchestrator(
            series_dir=args.series_dir,
            chapters=chapters,
            episode_slug=ep_slug,
            kaggle_user=args.kaggle_user,
            voice_batch_size=args.voice_batch_size,
            max_gpu=args.max_gpu,
            max_cpu=args.max_cpu,
            num_chunks=args.num_chunks,
            poll_seconds=args.poll_seconds,
            gpu_watchdog_minutes=args.gpu_watchdog_minutes,
            cpu_watchdog_minutes=args.cpu_watchdog_minutes,
            max_retries=args.max_retries,
            resume=args.resume,
            dry_synth=args.dry_synth,
            no_gpu=args.no_gpu,
            token=args.token,
            watch=args.watch,
            watch_timeout_minutes=args.watch_timeout_min,
        )
        summary = orch.run()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(format_compact_summary(summary))
    return 0 if summary["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
