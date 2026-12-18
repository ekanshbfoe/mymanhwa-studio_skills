#!/usr/bin/env python3
"""Offline unit tests for kaggle_io.py (S4 slug normalization & S3 4-thread HTTP 206 downloader)."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import kaggle_io  # noqa: E402
import prepare_kaggle_render_job as pkrj  # noqa: E402
import prepare_kaggle_voice_job as pkvj  # noqa: E402
import run_kaggle_episode as rke  # noqa: E402
import validate_stage  # noqa: E402
from init_series import init_series  # noqa: E402


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_normalize_kaggle_slug_edge_cases() -> None:
    assert kaggle_io.normalize_kaggle_slug("ch_0003") == "ch-0003"
    assert kaggle_io.normalize_kaggle_slug("The_House Without  Time!!") == "the-house-without-time"
    assert kaggle_io.normalize_kaggle_slug("___ORV__Ch--01___") == "orv-ch-01"
    assert kaggle_io.normalize_kaggle_slug("___!!!") == "job"
    assert kaggle_io.normalize_kaggle_slug("") == "job"

    # >50 chars and trailing hyphen exposed by slice
    long_raw = ("a" * 49) + "-extra-tail-chars"
    norm = kaggle_io.normalize_kaggle_slug(long_raw, max_len=50)
    assert len(norm) == 49
    assert norm == "a" * 49
    assert not norm.endswith("-")

    very_long = "chapter_0001_omniscient_readers_viewpoint_voiceover_render_final_v2"
    norm50 = kaggle_io.normalize_kaggle_slug(very_long, max_len=50)
    assert len(norm50) <= 50
    assert "_" not in norm50
    assert not norm50.startswith("-") and not norm50.endswith("-")

    assert kaggle_io.normalize_kaggle_ref("oceanhave/ORV_Ch_0003_Voice") == "oceanhave/orv-ch-0003-voice"
    assert kaggle_io.normalize_kaggle_ref("ORV_Ch_0003", default_owner="oceanhave") == "oceanhave/orv-ch-0003"


def _make_min_approved_chapter(root: Path, slug: str = "test-series") -> Path:
    sdir = init_series(slug, "Test Series", series_root=root)
    ch_dir = sdir / "chapters" / "ch_0001"
    panels_dir = ch_dir / "panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 900), (40, 80, 120)).save(panels_dir / "p_0001.png", format="PNG")
    (ch_dir / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "series_slug": slug,
                "chapter_number": 1,
                "chapter_id": "ch_0001",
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
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "title": "Ch 1",
                "ambient_effect": "dust",
                "beats": [
                    {
                        "beat_id": "b_0001",
                        "panel_ids": ["p_0001"],
                        "narration": "अचानक कमरा रोशनी से भर गया।",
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
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"]) == 0
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"]) == 0
    return sdir


def test_slug_normalization_wired_across_scripts() -> None:
    with tempfile.TemporaryDirectory(prefix="test_s4_wire_") as td:
        root = Path(td)
        sdir = _make_min_approved_chapter(root, slug="test_series_01")
        ch_dir = sdir / "chapters" / "ch_0001"
        sb_path = ch_dir / "storyboard.json"

        # 1) prepare_kaggle_voice_job package
        voice_out_pkg = root / "voice_pkg"
        rc = pkvj.main(
            [
                "package",
                "--storyboard",
                str(sb_path),
                "--out-dir",
                str(voice_out_pkg),
                "--kaggle-user",
                "oceanhave",
                "--kernel-slug",
                "Voice_Kernel__Ch_0001",
                "--cache-dataset",
                "oceanhave/Drama3_Cache_DS",
                "--whisper-cache-dataset",
                "oceanhave/Whisper_Cache_DS",
                "--auth-dataset",
                "oceanhave/Auth_DS",
                "--queue-dataset",
                "oceanhave/Queue_DS_01",
                "--status-dataset",
                "oceanhave/Status_DS_01",
            ]
        )
        assert rc == 0
        vmeta = json.loads((voice_out_pkg / "kernel-metadata.json").read_text(encoding="utf-8"))
        assert vmeta["id"] == "oceanhave/voice-kernel-ch-0001"
        assert vmeta["title"] == "voice-kernel-ch-0001"
        assert "oceanhave/drama3-cache-ds" in vmeta["dataset_sources"]
        assert "oceanhave/whisper-cache-ds" in vmeta["dataset_sources"]
        assert "oceanhave/auth-ds" in vmeta["dataset_sources"]
        script_txt = (voice_out_pkg / "phase5a_voiceover_job.py").read_text(encoding="utf-8")
        assert '"oceanhave/queue-ds-01"' in script_txt
        assert '"oceanhave/status-ds-01"' in script_txt

        # 2) prepare_kaggle_render_job package
        render_out_pkg = root / "render_pkg"
        rc = pkrj.main(
            [
                "package",
                "--panels-manifest",
                str(ch_dir / "panels.json"),
                "--storyboard",
                str(sb_path),
                "--out-dir",
                str(render_out_pkg),
                "--voice-kernel",
                "oceanhave/Voice_Kernel__Ch_0001",
                "--shared-assets-dataset",
                "oceanhave/Shared_Assets_DS",
                "--kaggle-user",
                "oceanhave",
                "--dataset-slug",
                "Render_Job_DS_01",
                "--kernel-prefix",
                "Render_Prefix__Ch01",
                "--num-chunks",
                "2",
            ]
        )
        assert rc == 0
        dmeta = json.loads((render_out_pkg / "dataset" / "dataset-metadata.json").read_text(encoding="utf-8"))
        assert dmeta["id"] == "oceanhave/render-job-ds-01"
        c1_meta = json.loads((render_out_pkg / "scripts" / "chunk_1_of_2_meta.json").read_text(encoding="utf-8"))
        assert c1_meta["id"] == "oceanhave/render-prefix-ch01-c1"
        assert c1_meta["dataset_sources"] == ["oceanhave/render-job-ds-01", "oceanhave/shared-assets-ds"]
        assert c1_meta["kernel_sources"] == ["oceanhave/voice-kernel-ch-0001"]
        j_meta = json.loads((render_out_pkg / "scripts" / "join_job_meta.json").read_text(encoding="utf-8"))
        assert j_meta["id"] == "oceanhave/render-prefix-ch01-join"
        assert j_meta["kernel_sources"] == [
            "oceanhave/voice-kernel-ch-0001",
            "oceanhave/render-prefix-ch01-c1",
            "oceanhave/render-prefix-ch01-c2",
        ]

        # 3) run_kaggle_episode slug normalization in state & KaggleClient
        seen_posts: list[tuple[str, dict]] = []

        def _fake_post(service: str, method: str, body: dict, token: str) -> dict:
            seen_posts.append((method, body))
            if method == "GetKernelSessionStatus":
                return {"status": "COMPLETE"}
            return {"slug": body.get("slug", "")}

        with patch.object(rke, "_kaggle_post", side_effect=_fake_post):
            client = rke.KaggleClient(token="KGAT_test", kaggle_user="oceanhave", backoff_delays=(0.0,))
            client.get_kernel_status("oceanhave", "Dirty_Kernel__Slug")
            assert seen_posts[-1][1]["kernelSlug"] == "dirty-kernel-slug"

            orch = rke.EpisodeOrchestrator(
                series_dir=sdir,
                chapters=["ch_0001"],
                episode_slug="ORV_Ch_01_Upper___Test",
                kaggle_user="oceanhave",
                client=client,
            )
            orch._init_or_load_state()
            assert "_" not in orch.episode_slug
            v_batch = orch.state["voice_batches"]["vb01"]
            assert "_" not in v_batch["base_slug"] and "_" not in v_batch["active_slug"]
            ch_st = orch.state["chapters"]["ch_0001"]
            assert "_" not in ch_st["render_dataset"]
            assert all("_" not in c["active_slug"] for c in ch_st["chunks"])
            assert "_" not in ch_st["join"]["active_slug"]


def _start_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_http_206_4thread_with_chunk_drop_retry() -> None:
    payload = os.urandom(4 * 1024 * 1024 + 524288)  # 4.5 MiB random bytes
    expected_sha = _sha256_bytes(payload)

    lock = threading.Lock()
    stats = {"head": 0, "full_get": 0, "range_requests": [], "dropped_once": False}

    class RangeDropHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_HEAD(self):
            with lock:
                stats["head"] += 1
            self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range")
            if not rng:
                with lock:
                    stats["full_get"] += 1
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            spec = rng.replace("bytes=", "").strip()
            s_str, e_str = spec.split("-", 1)
            start = int(s_str)
            end = int(e_str) if e_str else len(payload) - 1
            chunk = payload[start : end + 1]

            drop_now = False
            with lock:
                stats["range_requests"].append((start, end))
                if not stats["dropped_once"] and start > 0 and len(chunk) > 1024:
                    stats["dropped_once"] = True
                    drop_now = True

            self.send_response(206)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            if drop_now:
                # Write only half the chunk and drop the connection mid-stream!
                self.wfile.write(chunk[: len(chunk) // 2])
                self.wfile.flush()
                self.close_connection = True
                return
            self.wfile.write(chunk)

    srv, base_url = _start_server(RangeDropHandler)
    try:
        with tempfile.TemporaryDirectory(prefix="test_s3_206_") as td:
            out_file = Path(td) / "model_or_video.bin"
            res = kaggle_io.download_file_resilient(
                f"{base_url}/file.bin",
                out_file,
                threads=4,
                chunk_mb=1,
                retries=4,
            )
            assert res["mode"] == "range_206"
            assert res["threads"] == 4
            assert res["chunks"] >= 4
            assert res["chunk_retries"] >= 1
            assert stats["full_get"] == 0  # never restarted from byte 0
            assert out_file.is_file()
            assert _sha256_bytes(out_file.read_bytes()) == expected_sha
            assert not list(Path(td).glob("*.part"))
    finally:
        srv.shutdown()
        srv.server_close()


def test_signed_url_head_rejected_falls_back_to_range_probe() -> None:
    payload = os.urandom(2 * 1024 * 1024 + 131072)  # 2.125 MiB
    expected_sha = _sha256_bytes(payload)
    head_codes = [403, 404]

    class SignedGetOnlyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        head_status = 403

        def log_message(self, format, *args):
            return

        def do_HEAD(self):
            self.send_response(self.head_status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            rng = self.headers.get("Range")
            assert rng is not None
            s_str, e_str = rng.replace("bytes=", "").split("-", 1)
            start = int(s_str)
            end = int(e_str) if e_str else len(payload) - 1
            chunk = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

    for code in head_codes:
        SignedGetOnlyHandler.head_status = code
        srv, base_url = _start_server(SignedGetOnlyHandler)
        try:
            with tempfile.TemporaryDirectory(prefix=f"test_s3_head{code}_") as td:
                out_file = Path(td) / "signed.bin"
                res = kaggle_io.download_file_resilient(
                    f"{base_url}/signed.bin",
                    out_file,
                    threads=4,
                    chunk_mb=1,
                    retries=2,
                )
                assert res["mode"] == "range_206"
                assert _sha256_bytes(out_file.read_bytes()) == expected_sha
        finally:
            srv.shutdown()
            srv.server_close()


def test_fallback_without_accept_ranges() -> None:
    payload = os.urandom(3 * 1024 * 1024)  # 3 MiB
    expected_sha = _sha256_bytes(payload)
    seen_headers: list[str | None] = []

    class NoRangeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_HEAD(self):
            seen_headers.append(self.headers.get("X-Custom-Header"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            seen_headers.append(self.headers.get("X-Custom-Header"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv, base_url = _start_server(NoRangeHandler)
    try:
        with tempfile.TemporaryDirectory(prefix="test_s3_norange_") as td:
            out_file = Path(td) / "no_range.bin"
            res = kaggle_io.download_file_resilient(
                f"{base_url}/no_range.bin",
                out_file,
                headers={"X-Custom-Header": "ok-token"},
                threads=4,
                chunk_mb=1,
                retries=2,
            )
            assert res["mode"] == "single_stream"
            assert res["threads"] == 1
            assert all(h == "ok-token" for h in seen_headers)
            assert _sha256_bytes(out_file.read_bytes()) == expected_sha
    finally:
        srv.shutdown()
        srv.server_close()


def test_prepare_kaggle_voice_job_download_outputs_wired() -> None:
    payload = b"RIFF_MOCK_WAV_DATA_" + (b"x" * 1024)

    class SimpleHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv, base_url = _start_server(SimpleHandler)
    try:
        with tempfile.TemporaryDirectory(prefix="test_s3_pkvj_") as td:
            out_dir = Path(td) / "out"
            fake_resp = {"files": [{"fileName": "outputs/ch_0001/voice.wav", "url": f"{base_url}/voice.wav"}]}
            with patch.object(pkvj, "_resolve_kaggle_token", return_value="KGAT_mock"), patch.object(
                pkvj, "_kaggle_post", return_value=fake_resp
            ) as mock_post:
                res = pkvj.download_kernel_outputs("oceanhave", "My_Voice_Kernel", out_dir)
                assert mock_post.call_args[0][2]["kernelSlug"] == "my-voice-kernel"
                assert res["downloaded_count"] == 1
                assert (out_dir / "outputs" / "ch_0001" / "voice.wav").read_bytes() == payload
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    test_normalize_kaggle_slug_edge_cases()
    test_slug_normalization_wired_across_scripts()
    test_http_206_4thread_with_chunk_drop_retry()
    test_signed_url_head_rejected_falls_back_to_range_probe()
    test_fallback_without_accept_ranges()
    test_prepare_kaggle_voice_job_download_outputs_wired()
    print(
        "ALL KAGGLE IO TESTS PASSED: normalize_kaggle_slug edge cases, S4 wiring across all 3 Kaggle scripts, "
        "4-thread HTTP 206 per-chunk drop retry SHA-256, HEAD-403/404 Range probe, and non-Range fallback."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
