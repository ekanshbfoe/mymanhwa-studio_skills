#!/usr/bin/env python3
"""Offline unit & fault-injection test suite for run_kaggle_episode.py."""

from __future__ import annotations

import email.message
import io
import json
import sys
import tempfile
import threading
import time
import urllib.error
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import run_kaggle_episode as rke  # noqa: E402
import validate_stage  # noqa: E402
from init_series import init_series  # noqa: E402


def _make_valid_wav_bytes(duration_s: float = 2.0, rate: int = 24000) -> bytes:
    n = int(round(duration_s * rate))
    samples = (8000.0 * np.sin(2.0 * np.pi * 440.0 * np.linspace(0, duration_s, n, endpoint=False))).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _populate_sandbox_chapter(
    sdir: Path,
    slug: str,
    n: int,
    approve: bool = True,
    write_panel: bool = True,
) -> Path:
    """Create a sandbox chapter directory with optional panel image and sync-audit approval."""
    ch_id = f"ch_{n:04d}"
    ch_dir = sdir / "chapters" / ch_id
    panels_dir = ch_dir / "panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    if write_panel:
        Image.new("RGB", (600, 900), (30 + n * 10, 60, 120)).save(panels_dir / "p_0001.png", format="PNG")
    (ch_dir / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "series_slug": slug,
                "chapter_number": n,
                "chapter_id": ch_id,
                "panels": [
                    {
                        "panel_id": "p_0001",
                        "order": 1,
                        "chunk_or_page": 1,
                        "bbox": [0, 0, 1000, 1000],
                        "image_path": "panels/p_0001.png",
                        "source_size": [600, 900],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sb_path = ch_dir / "storyboard.json"
    sb_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chapter_number": n,
                "chapter_id": ch_id,
                "title": f"Ch {n}",
                "ambient_effect": "dust",
                "beats": [
                    {
                        "beat_id": "b_0001",
                        "panel_ids": ["p_0001"],
                        "narration": "अचानक दरवाज़ा खुला और अंदर से अजीब सी रोशनी बाहर निकलने लगी।",
                        "emotion": "mysterious",
                        "voice": {"tone": "neutral", "pace": "normal", "intensity": 0.6},
                        "preset": {"name": "hold", "params": {}},
                        "transition_in": {"name": "cut", "duration": 0.0},
                        "bgm_mood": "action_hype",
                        "sfx": [],
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if approve:
        assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"]) == 0
        assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"]) == 0
    return ch_dir


def _make_sandbox_series(root: Path, slug: str, chapters: list[int], approve_all: bool = True) -> Path:
    sdir = init_series(slug, "Test Series", series_root=root)
    for n in chapters:
        _populate_sandbox_chapter(sdir, slug, n, approve=approve_all, write_panel=True)
    return sdir


class MockKaggleClient(rke.KaggleClient):
    """Deterministic time-simulated Kaggle REST backend for concurrency & fault-injection tests."""

    def __init__(self, chapter_timeline_by_id: dict[str, dict], gpu_dur_s: float = 0.22, cpu_dur_s: float = 0.14, **kwargs) -> None:
        super().__init__(
            token="KGAT_mock_token",
            kaggle_user="oceanhave",
            backoff_delays=(0.005, 0.01, 0.015),
            dataset_settle_s=0.0,
            dataset_prop_wait_s=0.005,
            push_stagger_s=0.0,
            **kwargs,
        )
        self.chapter_timeline_by_id = chapter_timeline_by_id
        self.gpu_dur_s = gpu_dur_s
        self.cpu_dur_s = cpu_dur_s
        self.lock = threading.Lock()
        self.kernels: dict[str, dict] = {}  # slug -> {payload, pushed_at, complete_at, polls, status_override}
        self.push_counts: dict[str, int] = {}
        self.datasets: set[str] = {
            "oceanhave/jumbo-speechcpp-cuda75",
            "oceanhave/manga-editor-kaggle-auth",
            "oceanhave/manga-editor-drama3-cache",
            "oceanhave/manga-editor-shared-assets",
        }
        self.missing_datasets: set[str] = set()
        self.fail_429_remaining = 0
        self.fail_prop_remaining = 0
        self.corrupt_wav_once: set[str] = set()
        self.timeout_slugs: set[str] = set()
        self.always_error_slugs: set[str] = set()
        self.crash_after_pushes: int | None = None
        self.total_pushes = 0
        self.valid_wav = _make_valid_wav_bytes(2.0, 24000)

    def dataset_exists(self, dataset_ref: str) -> bool:
        return dataset_ref in self.datasets and dataset_ref not in self.missing_datasets

    def push_dataset_tar(self, tar_path: Path, dataset_ref: str, notes: str) -> dict:
        assert tar_path.is_file()
        self.datasets.add(dataset_ref)
        return {"status": "uploaded", "dataset_ref": dataset_ref}

    def get_kernel_status(self, user: str, slug: str) -> tuple[str, dict]:
        with self.lock:
            rec = self.kernels.get(slug)
            if not rec:
                return "NONE", {}
            rec["polls"] += 1
            if rec.get("status_override"):
                return rec["status_override"], {"status": rec["status_override"], "kernelSessionId": 100}
            if slug in self.always_error_slugs:
                return "ERROR", {"status": "ERROR", "kernelSessionId": 101}
            if slug in self.timeout_slugs:
                return "RUNNING", {"status": "RUNNING", "kernelSessionId": 102}
            now = time.time()
            if now >= rec["complete_at"]:
                return "COMPLETE", {"status": "COMPLETE", "kernelSessionId": 103}
            if now >= rec["pushed_at"] + 0.02:
                return "RUNNING", {"status": "RUNNING", "kernelSessionId": 103}
            return "QUEUED", {}

    def push_kernel(self, payload: dict, prop_retries: int = 3) -> dict:
        full_slug = str(payload["slug"])
        user, slug = full_slug.split("/", 1) if "/" in full_slug else (self.kaggle_user, full_slug)

        cur_status, _ = self.get_kernel_status(user, slug)
        if cur_status in rke.ACTIVE_SESSION_STATES:
            return {"status": "already_active", "session_status": cur_status, "slug": full_slug}

        def _do_push() -> dict:
            if self.fail_429_remaining > 0:
                self.fail_429_remaining -= 1
                raise urllib.error.HTTPError(
                    f"{rke.KAGGLE_API}/SaveKernel", 429, "Too Many Requests", email.message.Message(), None
                )
            if self.fail_prop_remaining > 0:
                self.fail_prop_remaining -= 1
                return {"error": "Dataset not found or still initializing propagation"}
            return {"ref": full_slug}

        for prop_try in range(prop_retries + 1):
            res = self._call_with_backoff(f"SaveKernel({full_slug})", _do_push)
            err_msg = str(res.get("error") or "")
            if err_msg and prop_try < prop_retries and rke._is_dataset_propagation_error(err_msg):
                self.prop_retries += 1
                time.sleep(self.dataset_prop_wait_s)
                continue
            if err_msg:
                raise RuntimeError(err_msg)
            break

        is_gpu = bool(payload.get("enableGpu"))
        dur = self.gpu_dur_s if is_gpu else self.cpu_dur_s
        if "-join" in slug:
            dur = min(0.12, self.cpu_dur_s)
        with self.lock:
            now = time.time()
            self.kernels[slug] = {
                "payload": payload,
                "pushed_at": now,
                "complete_at": now + dur,
                "polls": 0,
                "status_override": None,
            }
            self.push_counts[slug] = self.push_counts.get(slug, 0) + 1
            self.total_pushes += 1
            if self.crash_after_pushes is not None and self.total_pushes >= self.crash_after_pushes:
                self.crash_after_pushes = None
                raise KeyboardInterrupt("Simulated mid-run Ctrl+C crash")
        return {"status": "pushed", "session_status": "QUEUED", "slug": full_slug}

    def cancel_kernel(self, user: str, slug: str) -> None:
        with self.lock:
            if slug in self.kernels:
                self.kernels[slug]["status_override"] = "CANCEL_ACKNOWLEDGED"

    def list_outputs_and_log(self, user: str, slug: str) -> tuple[list[dict[str, str]], str]:
        with self.lock:
            rec = self.kernels.get(slug)
        files: list[dict[str, str]] = []
        if rec and rec["payload"].get("enableGpu"):
            # Infer chapters from kernel slug or batch outputs
            for ch_id in self.chapter_timeline_by_id:
                # Only report outputs for chapters requested in script text, unless batch timed out (simulate ch_0001 saved only!)
                text = rec["payload"]["text"]
                if ch_id not in text and f"{ch_id}_" not in text:
                    # Script compresses inline storyboards, so detect single-ch vs multi-ch cleanly:
                    pass
            # Read storyboards dir next to kernel script? Even simpler: derive from batch chapters stored by caller/mock:
            files.append({"fileName": "narrator_female.voice.gguf", "url": f"mock://{slug}/narrator_female.voice.gguf"})
            files.append({"fileName": "outro_signoff.wav", "url": f"mock://{slug}/outro_signoff.wav"})
            # Inspect pkg storyboards dir if present
            chs_in_batch = list(self.chapter_timeline_by_id.keys())
            if "-v-ch" in slug:
                target = [c for c in chs_in_batch if c.replace("_", "") in slug]
            elif slug in self.timeout_slugs:
                # Multi-chapter batch timed out after finishing ch_0001 ONLY!
                target = [chs_in_batch[0]]
            else:
                target = chs_in_batch
            for ch_id in target:
                files.extend([
                    {"fileName": f"outputs/{ch_id}/voice.wav", "url": f"mock://{slug}/{ch_id}/voice.wav"},
                    {"fileName": f"outputs/{ch_id}/timeline.json", "url": f"mock://{slug}/{ch_id}/timeline.json"},
                    {"fileName": f"outputs/{ch_id}/report.json", "url": f"mock://{slug}/{ch_id}/report.json"},
                ])
        else:
            files.append({"fileName": "final.mp4", "url": f"mock://{slug}/final.mp4"})
        return files, f"[0.1s] mock log for {slug}\n"

    def download_url_to_path(self, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Parse mock://<slug>/...
        rest = url.removeprefix("mock://")
        slug, rel = rest.split("/", 1)
        if rel.endswith("voice.wav"):
            ch_id = rel.split("/")[0]
            if ch_id in self.corrupt_wav_once:
                self.corrupt_wav_once.remove(ch_id)
                dest.write_bytes(self.valid_wav[:-500])  # truncated RIFF!
                return
            dest.write_bytes(self.valid_wav)
        elif rel.endswith("outro_signoff.wav"):
            dest.write_bytes(self.valid_wav)
        elif rel.endswith("timeline.json"):
            ch_id = rel.split("/")[0]
            dest.write_text(json.dumps(self.chapter_timeline_by_id[ch_id]), encoding="utf-8")
        elif rel.endswith("report.json"):
            dest.write_text(json.dumps({"retry_count": 0, "plain_fallbacks": 0, "warnings": []}), encoding="utf-8")
        elif rel.endswith("narrator_female.voice.gguf"):
            dest.write_bytes(b"MOCK_VOICE_GGUF")
        elif rel == "final.mp4":
            dest.write_bytes(b"MOCK_MP4_STREAM")


def _sample_timelines(chapters: list[int]) -> dict[str, dict]:
    out = {}
    for n in chapters:
        ch_id = f"ch_{n:04d}"
        out[ch_id] = {
            "schema_version": 1,
            "chapter_number": n,
            "chapter_id": ch_id,
            "fps": 30,
            "total_duration_ms": 2000,
            "bgm_segments": [],
            "beats": [
                {
                    "beat_id": "b_0001",
                    "start_ms": 0,
                    "end_ms": 2000,
                    "duration_s": 2.0,
                    "audio_clip_path": "beats/b_0001.wav",
                    "audio_duration_s": 1.8,
                    "sfx_triggers": [],
                }
            ],
        }
    return out


def test_normalize_queued_and_refuse_unapproved(tmp: Path) -> None:
    """1. Verify {} -> QUEUED active guard, and 2. sync-audit refusal on unapproved chapter."""
    assert rke.normalize_session_status({}) == "QUEUED"
    assert rke.parse_chapters_arg("ch_0001..ch_0003") == ["ch_0001", "ch_0002", "ch_0003"]
    assert rke.parse_chapters_arg("ch_0001, ch_0002") == ["ch_0001", "ch_0002"]

    sdir = _make_sandbox_series(tmp, "unapproved-series", [1, 2], approve_all=False)
    # Approve ch_0001 only, leave ch_0002 unapproved
    sb1 = sdir / "chapters" / "ch_0001" / "storyboard.json"
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb1), "--sync-audit"]) == 0
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb1), "--approve-sync-audit"]) == 0

    client = MockKaggleClient(_sample_timelines([1, 2]))
    orch = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=["ch_0001", "ch_0002"],
        episode_slug="unapproved",
        client=client,
        poll_seconds=0.02,
    )
    try:
        orch.run()
        raise AssertionError("Expected preflight refusal when ch_0002 lacks approved sync_audit")
    except RuntimeError as exc:
        assert "sync-audit gate refused ch_0002" in str(exc)
    assert client.total_pushes == 0, "Preflight MUST fail before pushing any Kaggle kernel"

    # Active {} QUEUED guard never duplicate-pushes
    client.kernels["demo-q"] = {"payload": {"slug": "oceanhave/demo-q"}, "pushed_at": time.time(), "complete_at": time.time() + 10, "polls": 0, "status_override": None}
    res = client.push_kernel({"slug": "oceanhave/demo-q"})
    assert res["status"] == "already_active" and res["session_status"] == "QUEUED"


def test_true_3lane_parallelism_429_prop_and_wav_retry(tmp: Path) -> None:
    """Prove 2 concurrent GPUs, 2+ simultaneous CPU render chapters, voice+render+QA overlap, 429, prop, & corrupt WAV recovery."""
    sdir = _make_sandbox_series(tmp, "par-series", [1, 2, 3, 4], approve_all=True)
    client = MockKaggleClient(_sample_timelines([1, 2, 3, 4]))
    client.fail_429_remaining = 2
    client.fail_prop_remaining = 2
    client.corrupt_wav_once.add("ch_0001")

    def _qa_slow(mp4: Path, tl: Path, series_dir: Path, qa_out: Path, ch_id: str) -> tuple[bool, dict]:
        time.sleep(0.18)  # Keep QA active while remaining cloud chunks/voice finish
        return True, {"status": "PASS", "chapter_id": ch_id, "failures": []}

    orch = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=["ch_0001", "ch_0002", "ch_0003", "ch_0004"],
        episode_slug="par4",
        voice_batch_size=1,
        max_gpu=2,
        max_cpu=5,
        num_chunks=2,
        poll_seconds=0.02,
        client=client,
        qa_runner=_qa_slow,
        render_verifier=lambda mp4, tl: None,
    )
    summary = orch.run()
    m = summary["metrics"]
    assert summary["all_passed"] is True
    assert m["peak_concurrent_gpu"] == 2, f"Expected 2 concurrent GPUs, got {m}"
    assert m["peak_concurrent_cpu"] >= 4, f"Expected >=4 concurrent CPU slots, got {m}"
    assert m["max_simultaneous_render_chapters"] >= 2, f"Expected 2+ chapters rendering together, got {m}"
    assert m["voice_render_overlap"] is True, f"Expected voice & render overlap, got {m}"
    assert m["qa_cloud_overlap"] is True, f"Expected local QA to overlap cloud work, got {m}"
    assert client.transient_retries >= 2, "Expected HTTP 429 retries handled"
    assert client.prop_retries >= 2, "Expected dataset propagation retries handled"
    assert "ch_0001" not in client.corrupt_wav_once, "Expected truncated WAV auto-deleted & re-downloaded"
    for c in ("ch_0001", "ch_0002", "ch_0003", "ch_0004"):
        assert (sdir / "chapters" / c / "chapter_clean.mp4").is_file()
        assert (sdir / "chapters" / c / "voice_out" / "voice.wav").is_file()


def test_crash_resume_and_timeout_auto_split(tmp: Path) -> None:
    """Prove mid-run crash + --resume zero duplicate pushes, AND 3-ch voice timeout -> solo auto-split."""
    # A. Mid-run crash + --resume zero duplicate pushes
    sdir_r = _make_sandbox_series(tmp, "resume-series", [1, 2], approve_all=True)
    client_r = MockKaggleClient(_sample_timelines([1, 2]))
    client_r.crash_after_pushes = 2  # Crash right after pushing both GPU voice batches!
    orch1 = rke.EpisodeOrchestrator(
        series_dir=sdir_r,
        chapters=["ch_0001", "ch_0002"],
        episode_slug="res2",
        voice_batch_size=1,
        max_gpu=2,
        num_chunks=2,
        poll_seconds=0.02,
        client=client_r,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS"}),
        render_verifier=lambda m, t: None,
    )
    try:
        orch1.run()
        raise AssertionError("Expected simulated KeyboardInterrupt crash")
    except KeyboardInterrupt:
        pass

    assert (sdir_r / "kaggle_episode_state.json").is_file()
    assert client_r.push_counts["res2-v-vb01"] == 1
    assert client_r.push_counts["res2-v-vb02"] == 1

    # Resume with the SAME stateful backend -> must NOT duplicate push vb01 or vb02!
    orch2 = rke.EpisodeOrchestrator(
        series_dir=sdir_r,
        chapters=["ch_0001", "ch_0002"],
        episode_slug="res2",
        voice_batch_size=1,
        max_gpu=2,
        num_chunks=2,
        poll_seconds=0.02,
        resume=True,
        client=client_r,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS"}),
        render_verifier=lambda m, t: None,
    )
    res_r = orch2.run()
    assert res_r["all_passed"] is True
    assert client_r.push_counts["res2-v-vb01"] == 1, "Resume MUST NOT duplicate-push active/complete vb01"
    assert client_r.push_counts["res2-v-vb02"] == 1, "Resume MUST NOT duplicate-push active/complete vb02"

    # B. 3-chapter voice timeout -> salvage ch_0001, auto-split ch_0002 & ch_0003 into solo GPU jobs
    sdir_s = _make_sandbox_series(tmp, "split-series", [1, 2, 3], approve_all=True)
    client_s = MockKaggleClient(_sample_timelines([1, 2, 3]))
    client_s.timeout_slugs.add("spl3-v-vb01")
    orch_s = rke.EpisodeOrchestrator(
        series_dir=sdir_s,
        chapters=["ch_0001", "ch_0002", "ch_0003"],
        episode_slug="spl3",
        voice_batch_size=3,
        max_gpu=2,
        num_chunks=1,
        poll_seconds=0.02,
        gpu_watchdog_minutes=0.005,  # 0.30s timeout: catches hung spl3-v-vb01 while 0.22s solo batches finish
        client=client_s,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS"}),
        render_verifier=lambda m, t: None,
    )
    res_s = orch_s.run()
    assert res_s["all_passed"] is True, f"Expected all 3 chapters to pass after watchdog auto-split: {res_s}"
    assert "spl3-v-ch0002" in client_s.push_counts and "spl3-v-ch0003" in client_s.push_counts
    assert "spl3-v-ch0001" not in client_s.push_counts, "ch_0001 salvaged on timeout should not be re-run"
    assert (sdir_s / "logs" / "kaggle_spl3-v-vb01.log").is_file()


def test_split_retry_cap_and_qa_isolation(tmp: Path) -> None:
    """Verify 3-ch split finishes solo chapters cleanly, hard retry cap stops infinite loop, & QA failure is isolated."""
    # 1. Exact 3-ch timeout auto-split -> all 3 succeed when solo chapters complete before watchdog
    sdir_sp = _make_sandbox_series(tmp, "split-ok", [1, 2, 3], approve_all=True)
    client_sp = MockKaggleClient(_sample_timelines([1, 2, 3]))
    client_sp.always_error_slugs.add("spok-v-vb01")  # Simulates 3-ch batch failure after ch_0001 completed
    # Allow ch_0001 to be listed on spok-v-vb01 even in error
    client_sp.timeout_slugs.add("spok-v-vb01")
    orch_sp = rke.EpisodeOrchestrator(
        series_dir=sdir_sp,
        chapters=["ch_0001", "ch_0002", "ch_0003"],
        episode_slug="spok",
        voice_batch_size=3,
        max_gpu=2,
        num_chunks=1,
        poll_seconds=0.02,
        client=client_sp,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS"}),
        render_verifier=lambda m, t: None,
    )
    res_sp = orch_sp.run()
    assert res_sp["all_passed"] is True
    assert "spok-v-ch0002" in client_sp.push_counts and "spok-v-ch0003" in client_sp.push_counts
    assert "spok-v-ch0001" not in client_sp.push_counts, "ch_0001 salvaged from batch should NOT be re-queued"
    assert (sdir_sp / "logs" / "kaggle_spok-v-vb01.log").is_file()

    # 2. Hard retry cap + unique -r1/-r2 slugs + QA isolation on ch_0002 (ch_0001 fails retries, ch_0002 fails QA, ch_0003 passes!)
    sdir_iso = _make_sandbox_series(tmp, "iso-series", [1, 2, 3], approve_all=True)
    client_iso = MockKaggleClient(_sample_timelines([1, 2, 3]))
    client_iso.always_error_slugs.update({"iso-v-vb01", "iso-v-vb01-r1", "iso-v-vb01-r2"})
    orch_iso = rke.EpisodeOrchestrator(
        series_dir=sdir_iso,
        chapters=["ch_0001", "ch_0002", "ch_0003"],
        episode_slug="iso",
        voice_batch_size=1,
        max_gpu=2,
        num_chunks=2,
        max_retries=2,
        poll_seconds=0.02,
        client=client_iso,
        qa_runner=lambda m, t, s, o, c: (c != "ch_0002", {"status": "FAIL" if c == "ch_0002" else "PASS", "failures": ["mock qa fail"] if c == "ch_0002" else []}),
        render_verifier=lambda m, t: None,
    )
    res_iso = orch_iso.run()
    assert res_iso["all_passed"] is False
    assert res_iso["chapters"]["ch_0001"]["voice_state"] == "VOICE_FAILED"
    assert client_iso.push_counts.get("iso-v-vb01") == 1
    assert client_iso.push_counts.get("iso-v-vb01-r1") == 1
    assert client_iso.push_counts.get("iso-v-vb01-r2") == 1
    assert len([k for k in client_iso.push_counts if k.startswith("iso-v-vb01")]) == 3, "Hard retry cap = 1 initial + 2 retries"
    assert res_iso["chapters"]["ch_0002"]["qa_state"] == "QA_FAILED"
    assert res_iso["chapters"]["ch_0003"]["qa_state"] == "PASS"
    assert (sdir_iso / "logs" / "kaggle_episode_summary.json").is_file()


def test_watch_staggered_waves_and_num_chunks_auto(tmp: Path) -> None:
    """(a) 1-10 staggered waves (1-3, 4-6, 7-9, 10 tail) + GPU overlap/reuse + CPU overlap; (c) --num-chunks auto=1."""
    import shutil

    parsed_default = rke.build_parser().parse_args(["--series-dir", ".", "--chapters", "ch_0001..ch_0010"])
    assert parsed_default.watch is False
    assert parsed_default.watch_timeout_min == 30

    parsed_watch = rke.build_parser().parse_args(["--series-dir", ".", "--chapters", "ch_0001..ch_0010", "--watch"])
    assert parsed_watch.watch is True
    assert parsed_watch.watch_timeout_min == 30
    assert parsed_watch.num_chunks == "auto"

    sdir = _make_sandbox_series(tmp / "live", "watch10", [1, 2, 3], approve_all=True)
    # Pre-stage chapters 4..10 in a separate dir so wave release is instant (<5ms) during orch.run()
    staged_sdir = _make_sandbox_series(tmp / "staged", "watch10", list(range(4, 11)), approve_all=True)

    def _release_chapters(nums: tuple[int, ...]) -> None:
        for n in nums:
            ch_id = f"ch_{n:04d}"
            src = staged_sdir / "chapters" / ch_id
            dst = sdir / "chapters" / ch_id
            shutil.copytree(src, dst)
            rep_p = dst / "sync_audit" / "sync_audit_report.json"
            rep = json.loads(rep_p.read_text(encoding="utf-8"))
            rep["sheets"] = [str(dst / "sync_audit" / Path(s).name) for s in rep.get("sheets", [])]
            rep_p.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    all_chs = [f"ch_{i:04d}" for i in range(1, 11)]
    client = MockKaggleClient(_sample_timelines(list(range(1, 11))), gpu_dur_s=0.60, cpu_dur_s=0.35)

    orch = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=all_chs,
        episode_slug="w10",
        voice_batch_size=3,
        max_gpu=2,
        max_cpu=5,
        num_chunks="auto",
        poll_seconds=0.02,
        watch=True,
        watch_timeout_minutes=0.5,
        client=client,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS", "chapter_id": c, "failures": []}),
        render_verifier=lambda m, t: None,
    )
    # (c) Must compute num_chunks from full 10-ch episode (1 / MODE=all), not the 3 initially ready chapters
    assert orch.num_chunks == 1, f"Expected num_chunks=1 on 10-ch watch run, got {orch.num_chunks}"

    def _wait_until(pred, timeout_s: float = 30.0) -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if pred():
                return
            time.sleep(0.01)
        raise TimeoutError("Timed out waiting for orchestrator condition in watch test")

    def _producer() -> None:
        # Wait until vb01 is pushed on GPU#1, then release wave 2 (4-6) while vb01 is still RUNNING -> GPU#2 overlap
        _wait_until(lambda: client.push_counts.get("w10-v-vb01", 0) == 1)
        _release_chapters((4, 5, 6))

        # Wait until vb02 is pushed on GPU#2 AND vb01 finishes (GPU#1 freed), then release wave 3 (7-9) -> GPU#1 reuse
        _wait_until(
            lambda: client.push_counts.get("w10-v-vb02", 0) == 1
            and client.get_kernel_status("oceanhave", "w10-v-vb01")[0] == "COMPLETE"
        )
        _release_chapters((7, 8, 9))

        # Wait until vb03 is pushed, then release final tail chapter 10
        _wait_until(lambda: client.push_counts.get("w10-v-vb03", 0) == 1)
        _release_chapters((10,))

    prod_thread = threading.Thread(target=_producer, daemon=True)
    prod_thread.start()
    summary = orch.run()
    prod_thread.join(timeout=30.0)

    assert summary["all_passed"] is True, f"Expected all 10 chapters to pass: {summary}"
    assert summary["watch_timed_out"] is False
    assert orch.state["voice_batch_order"] == ["vb01", "vb02", "vb03", "vb04"]
    assert orch.state["voice_batches"]["vb01"]["chapters"] == ["ch_0001", "ch_0002", "ch_0003"]
    assert orch.state["voice_batches"]["vb02"]["chapters"] == ["ch_0004", "ch_0005", "ch_0006"]
    assert orch.state["voice_batches"]["vb03"]["chapters"] == ["ch_0007", "ch_0008", "ch_0009"]
    assert orch.state["voice_batches"]["vb04"]["chapters"] == ["ch_0010"]
    for c in all_chs:
        assert len(orch.state["chapters"][c]["chunks"]) == 1
        assert orch.state["chapters"][c]["chunks"][0]["role"] == "all"
        assert (sdir / "chapters" / c / "chapter_clean.mp4").is_file()

    m = summary["metrics"]
    assert m["peak_concurrent_gpu"] == 2, f"Expected GPU#1/GPU#2 overlap, got {m}"
    assert m["total_gpu_pushes"] == 4, f"Expected 4 GPU pushes (including GPU#1 reuse), got {m}"
    assert m["peak_concurrent_cpu"] >= 3, f"Expected >=3 concurrent CPU renders, got {m}"
    assert m["max_simultaneous_render_chapters"] >= 3, f"Expected >=3 chapters rendering together, got {m}"
    assert m["voice_render_overlap"] is True, f"Expected voice & render overlap, got {m}"


def test_watch_ignores_unready_and_skips_done(tmp: Path) -> None:
    """(b) Half-written JSON, vision_sync_approved=false, & empty panels/ ignored until ready; already-done skipped."""
    sdir = _make_sandbox_series(tmp, "watch-gate", [1, 2, 3, 4, 5], approve_all=False)
    # ch_0001: already done on disk (valid chapter_clean.mp4 + passed qa_report.json) -> skip completely
    ch1_dir = sdir / "chapters" / "ch_0001"
    (ch1_dir / "voice_out").mkdir(parents=True, exist_ok=True)
    (ch1_dir / "voice_out" / "timeline.json").write_text(
        json.dumps(_sample_timelines([1])["ch_0001"]), encoding="utf-8"
    )
    (ch1_dir / "chapter_clean.mp4").write_bytes(b"VALID_DONE_MP4")
    (ch1_dir / "qa_out").mkdir(parents=True, exist_ok=True)
    (ch1_dir / "qa_out" / "qa_report.json").write_text(
        json.dumps({"status": "PASS", "chapter_id": "ch_0001", "failures": []}), encoding="utf-8"
    )

    # ch_0002: fully approved & ready
    sb2 = sdir / "chapters" / "ch_0002" / "storyboard.json"
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb2), "--sync-audit"]) == 0
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb2), "--approve-sync-audit"]) == 0

    # ch_0003: half-written storyboard.json (invalid JSON)
    sb3 = sdir / "chapters" / "ch_0003" / "storyboard.json"
    valid_sb3_text = sb3.read_text(encoding="utf-8")
    sb3.write_text('{"schema_version": 1, "beats": [', encoding="utf-8")

    # ch_0004: sync-audit generated, vision_sync_approved == False
    sb4 = sdir / "chapters" / "ch_0004" / "storyboard.json"
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb4), "--sync-audit"]) == 0
    rep4 = json.loads((sdir / "chapters" / "ch_0004" / "sync_audit" / "sync_audit_report.json").read_text(encoding="utf-8"))
    assert rep4["vision_sync_approved"] is False

    # ch_0005: approved, BUT panels/ is empty
    sb5 = sdir / "chapters" / "ch_0005" / "storyboard.json"
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb5), "--sync-audit"]) == 0
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb5), "--approve-sync-audit"]) == 0
    p5_file = sdir / "chapters" / "ch_0005" / "panels" / "p_0001.png"
    p5_bytes = p5_file.read_bytes()
    p5_file.unlink()

    client = MockKaggleClient(_sample_timelines([1, 2, 3, 4, 5]))
    orch = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=["ch_0001", "ch_0002", "ch_0003", "ch_0004", "ch_0005"],
        episode_slug="wgate",
        voice_batch_size=3,
        max_gpu=2,
        max_cpu=5,
        num_chunks="auto",
        poll_seconds=0.02,
        watch=True,
        watch_timeout_minutes=0.5,
        client=client,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS", "chapter_id": c, "failures": []}),
        render_verifier=lambda m, t: None,
    )

    result_box: dict = {}

    def _run_orch() -> None:
        result_box["summary"] = orch.run()

    t = threading.Thread(target=_run_orch, daemon=True)
    t.start()

    # Wait a few poll ticks: ch_0001 skipped, only ch_0002 ready -> 0 GPU pushes!
    time.sleep(0.14)
    assert client.total_pushes == 0, f"Unready ch3/4/5 should block batch formation, got {client.total_pushes} pushes"
    assert orch.state["chapters"]["ch_0001"]["qa_state"] == "PASS"
    assert orch.state["chapters"]["ch_0001"].get("skipped_already_done") is True

    # Fix ch_0003 (valid storyboard + sync-audit approval) -> still 2 ready (< 3), still 0 pushes
    sb3.write_text(valid_sb3_text, encoding="utf-8")
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb3), "--sync-audit"]) == 0
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb3), "--approve-sync-audit"]) == 0
    time.sleep(0.08)
    assert client.total_pushes == 0

    # Approve ch_0004 -> now 3 ready (ch_0002, ch_0003, ch_0004) -> vb01 launches!
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb4), "--approve-sync-audit"]) == 0
    deadline = time.time() + 15.0
    while client.push_counts.get("wgate-v-vb01", 0) == 0 and t.is_alive() and time.time() < deadline:
        time.sleep(0.02)
    assert t.is_alive() or "summary" in result_box, "Orchestrator thread exited unexpectedly"
    assert client.push_counts.get("wgate-v-vb01", 0) == 1
    assert orch.state["voice_batches"]["vb01"]["chapters"] == ["ch_0002", "ch_0003", "ch_0004"]

    # Restore ch_0005 panel -> remaining tail (< 3) is ready -> vb02 launches!
    p5_file.write_bytes(p5_bytes)
    t.join(timeout=30.0)
    assert not t.is_alive(), "Orchestrator did not finish after ch_0005 became ready"

    summary = result_box["summary"]
    assert summary["all_passed"] is True
    assert orch.state["voice_batch_order"] == ["vb01", "vb02"]
    assert orch.state["voice_batches"]["vb02"]["chapters"] == ["ch_0005"]
    assert all("ch_0001" not in b["chapters"] for b in orch.state["voice_batches"].values())


def test_watch_timeout_and_resume_dynamic_batches(tmp: Path) -> None:
    """(d) --watch-timeout-min finishes active work before exiting cleanly; (e) --resume reloads vbXX with 0 dupes."""
    sdir = _make_sandbox_series(tmp, "watch-timeout", [1, 2, 3, 4], approve_all=True)
    all_chs = [f"ch_{i:04d}" for i in range(1, 7)]
    client = MockKaggleClient(_sample_timelines(list(range(1, 7))))

    def _qa_slow(mp4: Path, tl: Path, series_dir: Path, qa_out: Path, ch_id: str) -> tuple[bool, dict]:
        time.sleep(0.20)
        return True, {"status": "PASS", "chapter_id": ch_id, "failures": []}

    # Active work for vb01 (0.22s GPU + 0.14s CPU + 0.20s QA = ~0.56s) exceeds 0.004m (~0.24s) timeout:
    # idle clock MUST wait until 0 GPU/CPU/QA jobs are active, so ch_0001..ch_0003 MUST finish PASS before exit.
    orch1 = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=all_chs,
        episode_slug="wto",
        voice_batch_size=3,
        max_gpu=2,
        max_cpu=5,
        num_chunks="auto",
        poll_seconds=0.02,
        watch=True,
        watch_timeout_minutes=0.004,
        client=client,
        qa_runner=_qa_slow,
        render_verifier=lambda m, t: None,
    )
    summary1 = orch1.run()
    assert summary1["watch_timed_out"] is True
    assert summary1["all_passed"] is False
    for c in ("ch_0001", "ch_0002", "ch_0003"):
        assert summary1["chapters"][c]["qa_state"] == "PASS", f"{c} should finish before watch timeout: {summary1}"
    assert summary1["chapters"]["ch_0004"]["voice_state"] == "PENDING"
    assert orch1.state["voice_batch_order"] == ["vb01"]
    assert client.push_counts["wto-v-vb01"] == 1
    assert (sdir / "kaggle_episode_state.json").is_file()

    # Now ch_0005 & ch_0006 arrive; simulate a mid-run crash right after vb02 pushes, then --resume again
    for n in (5, 6):
        _populate_sandbox_chapter(sdir, "watch-timeout", n, approve=True, write_panel=True)
    client.crash_after_pushes = 1

    orch2 = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=all_chs,
        episode_slug="wto",
        voice_batch_size=3,
        max_gpu=2,
        max_cpu=5,
        num_chunks="auto",
        poll_seconds=0.02,
        resume=True,
        watch=True,
        watch_timeout_minutes=0.2,
        client=client,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS", "chapter_id": c, "failures": []}),
        render_verifier=lambda m, t: None,
    )
    try:
        orch2.run()
        raise AssertionError("Expected simulated KeyboardInterrupt after vb02 push")
    except KeyboardInterrupt:
        pass
    assert client.push_counts["wto-v-vb01"] == 1
    assert client.push_counts["wto-v-vb02"] == 1

    # (e) Resume again -> reloads dynamic vb01 & vb02 with zero duplicate pushes and finishes all 6 chapters
    orch3 = rke.EpisodeOrchestrator(
        series_dir=sdir,
        chapters=all_chs,
        episode_slug="wto",
        voice_batch_size=3,
        max_gpu=2,
        max_cpu=5,
        num_chunks="auto",
        poll_seconds=0.02,
        resume=True,
        watch=True,
        watch_timeout_minutes=0.2,
        client=client,
        qa_runner=lambda m, t, s, o, c: (True, {"status": "PASS", "chapter_id": c, "failures": []}),
        render_verifier=lambda m, t: None,
    )
    summary3 = orch3.run()
    assert summary3["all_passed"] is True
    assert summary3["watch_timed_out"] is False
    assert orch3.state["voice_batch_order"] == ["vb01", "vb02"]
    assert orch3.state["voice_batches"]["vb01"]["chapters"] == ["ch_0001", "ch_0002", "ch_0003"]
    assert orch3.state["voice_batches"]["vb02"]["chapters"] == ["ch_0004", "ch_0005", "ch_0006"]
    assert client.push_counts["wto-v-vb01"] == 1, "Resume MUST NOT duplicate-push vb01"
    assert client.push_counts["wto-v-vb02"] == 1, "Resume MUST NOT duplicate-push vb02"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="kaggle_orch_test_") as td:
        tmp = Path(td)
        test_normalize_queued_and_refuse_unapproved(tmp / "t1")
        test_true_3lane_parallelism_429_prop_and_wav_retry(tmp / "t2")
        test_crash_resume_and_timeout_auto_split(tmp / "t3")
        test_split_retry_cap_and_qa_isolation(tmp / "t4")
        test_watch_staggered_waves_and_num_chunks_auto(tmp / "t5")
        test_watch_ignores_unready_and_skips_done(tmp / "t6")
        test_watch_timeout_and_resume_dynamic_batches(tmp / "t7")
    print(
        "ALL KAGGLE ORCHESTRATOR TESTS PASSED: true 2-GPU + multi-chapter CPU parallelism, "
        "{}->QUEUED guard, 429 backoff, dataset propagation retry, crash+--resume, "
        "corrupt WAV re-download, 3-ch auto-split, hard retry cap, sync-audit gate, QA isolation, "
        "and --watch rolling dynamic batching / timeout / resume."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
