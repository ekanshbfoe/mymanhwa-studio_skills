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


def _make_sandbox_series(root: Path, slug: str, chapters: list[int], approve_all: bool = True) -> Path:
    sdir = init_series(slug, "Test Series", series_root=root)
    for n in chapters:
        ch_id = f"ch_{n:04d}"
        ch_dir = sdir / "chapters" / ch_id
        panels_dir = ch_dir / "panels"
        panels_dir.mkdir(parents=True, exist_ok=True)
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
        if approve_all:
            assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"]) == 0
            assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"]) == 0
    return sdir


class MockKaggleClient(rke.KaggleClient):
    """Deterministic time-simulated Kaggle REST backend for concurrency & fault-injection tests."""

    def __init__(self, chapter_timeline_by_id: dict[str, dict], **kwargs) -> None:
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
        dur = 0.22 if is_gpu else 0.14
        if "-join" in slug:
            dur = 0.12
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


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="kaggle_orch_test_") as td:
        tmp = Path(td)
        test_normalize_queued_and_refuse_unapproved(tmp / "t1")
        test_true_3lane_parallelism_429_prop_and_wav_retry(tmp / "t2")
        test_crash_resume_and_timeout_auto_split(tmp / "t3")
        test_split_retry_cap_and_qa_isolation(tmp / "t4")
    print(
        "ALL KAGGLE ORCHESTRATOR TESTS PASSED: true 2-GPU + multi-chapter CPU parallelism, "
        "{}->QUEUED guard, 429 backoff, dataset propagation retry, crash+--resume, "
        "corrupt WAV re-download, 3-ch auto-split, hard retry cap, sync-audit gate, and QA isolation."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
