#!/usr/bin/env python3
"""Unit tests for Speed Fix #2: Whisper large-v3 + faster-whisper offline cache."""

from __future__ import annotations

import asyncio
import json
import sys
import tarfile
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR.parent / "resources" / "kaggle_templates"
for p in (SCRIPT_DIR, TEMPLATES_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import cache_whisper_model_cpu  # noqa: E402
import phase5a_voiceover  # noqa: E402
import prepare_kaggle_voice_job  # noqa: E402


def _make_min_storyboard(path: Path, chapter_id: str = "ch_0001") -> None:
    doc = {
        "schema_version": 1,
        "chapter_id": chapter_id,
        "chapter_number": 1,
        "title": "Test Chapter",
        "ambient_effect": "dust",
        "beats": [
            {
                "beat_id": "b_0001",
                "panel_ids": ["p_0001"],
                "narration": "एक टेस्ट लाइन यहाँ चल रही है।",
                "emotion": "calm",
                "preset": {"name": "zoom"},
                "sfx": [],
            }
        ],
    }
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def test_prepare_voice_job_whisper_cache_attachment() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sb = root / "storyboard.json"
        _make_min_storyboard(sb)

        # Case 1: whisper cache exists -> auto-attached
        out1 = root / "pkg_with_cache"
        with patch.object(prepare_kaggle_voice_job, "_resolve_kaggle_token", return_value="dummy-tok"), patch.object(
            prepare_kaggle_voice_job,
            "dataset_exists",
            side_effect=lambda ds, tok: ds in {
                "oceanhave/manga-editor-drama3-cache",
                "oceanhave/manga-editor-whisper-cache",
                "oceanhave/manga-editor-kaggle-auth",
            },
        ):
            rc = prepare_kaggle_voice_job.main(
                [
                    "package",
                    "--storyboard",
                    str(sb),
                    "--out-dir",
                    str(out1),
                    "--kaggle-user",
                    "oceanhave",
                    "--skip-sync-audit",
                ]
            )
        assert rc == 0
        meta1 = json.loads((out1 / "kernel-metadata.json").read_text(encoding="utf-8"))
        assert "oceanhave/manga-editor-whisper-cache" in meta1["dataset_sources"]
        assert "oceanhave/manga-editor-drama3-cache" in meta1["dataset_sources"]
        assert meta1["whisper_cache_dataset"] == "oceanhave/manga-editor-whisper-cache"

        # Case 2: whisper cache does not exist -> omitted cleanly
        out2 = root / "pkg_absent"
        with patch.object(prepare_kaggle_voice_job, "_resolve_kaggle_token", return_value="dummy-tok"), patch.object(
            prepare_kaggle_voice_job,
            "dataset_exists",
            side_effect=lambda ds, tok: ds == "oceanhave/manga-editor-drama3-cache",
        ):
            rc = prepare_kaggle_voice_job.main(
                [
                    "package",
                    "--storyboard",
                    str(sb),
                    "--out-dir",
                    str(out2),
                    "--kaggle-user",
                    "oceanhave",
                    "--skip-sync-audit",
                ]
            )
        assert rc == 0
        meta2 = json.loads((out2 / "kernel-metadata.json").read_text(encoding="utf-8"))
        assert "oceanhave/manga-editor-whisper-cache" not in meta2["dataset_sources"]
        assert "oceanhave/manga-editor-drama3-cache" in meta2["dataset_sources"]

        # Case 3: --no-cache -> skips both Drama 3 and Whisper cache
        out3 = root / "pkg_no_cache"
        with patch.object(prepare_kaggle_voice_job, "_resolve_kaggle_token", return_value="dummy-tok"), patch.object(
            prepare_kaggle_voice_job, "dataset_exists", return_value=True
        ):
            rc = prepare_kaggle_voice_job.main(
                [
                    "package",
                    "--storyboard",
                    str(sb),
                    "--out-dir",
                    str(out3),
                    "--kaggle-user",
                    "oceanhave",
                    "--no-cache",
                    "--skip-sync-audit",
                ]
            )
        assert rc == 0
        meta3 = json.loads((out3 / "kernel-metadata.json").read_text(encoding="utf-8"))
        assert "oceanhave/manga-editor-whisper-cache" not in meta3["dataset_sources"]
        assert "oceanhave/manga-editor-drama3-cache" not in meta3["dataset_sources"]
        assert meta3["whisper_cache_dataset"] == ""


def test_load_whisper_offline_tar_and_wheels() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        input_root = root / "kaggle_input"
        ds_dir = input_root / "manga-editor-whisper-cache"
        src_model = root / "src_model"
        src_wheels = root / "src_wheels"
        work_root = root / "work"
        ds_dir.mkdir(parents=True, exist_ok=True)
        src_model.mkdir(parents=True, exist_ok=True)
        src_wheels.mkdir(parents=True, exist_ok=True)

        (src_model / "model.bin").write_bytes(b"MODEL")
        (src_model / "config.json").write_text("{}", encoding="utf-8")
        (src_wheels / "faster_whisper-1.1.1-py3-none-any.whl").write_bytes(b"WHL")

        cache_whisper_model_cpu._pack_uncompressed_tar(src_model, ds_dir / "whisper_large_v3.tar")
        cache_whisper_model_cpu._pack_uncompressed_tar(src_wheels, ds_dir / "whisper_wheels.tar")

        whisper_calls: list[tuple[tuple, dict]] = []
        pip_calls: list[list[str]] = []

        class FakeWhisperModel:
            def __init__(self, *args, **kwargs):
                whisper_calls.append((args, kwargs))

        fake_fw = types.SimpleNamespace(WhisperModel=FakeWhisperModel)

        import builtins

        real_import = builtins.__import__
        installed_after_pip = {"done": False}

        def fake_subproc(cmd, **kwargs):
            pip_calls.append(list(cmd))
            if "--no-index" in cmd:
                installed_after_pip["done"] = True
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "faster_whisper":
                if not installed_after_pip["done"]:
                    raise ImportError("not installed yet")
                return fake_fw
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(phase5a_voiceover, "bootstrap_cuda12_libs", return_value=""), patch.object(
            phase5a_voiceover.subprocess, "run", side_effect=fake_subproc
        ), patch.dict(sys.modules, {}, clear=False), patch("builtins.__import__", side_effect=fake_import):
            sys.modules.pop("faster_whisper", None)
            phase5a_voiceover.load_whisper(0, input_root=input_root, work_root=work_root)

        assert any("--no-index" in c and "--find-links" in c and "faster-whisper==1.1.1" in c for c in pip_calls), pip_calls
        assert len(whisper_calls) == 1
        loaded_arg, loaded_kwargs = whisper_calls[0]
        assert Path(loaded_arg[0]).is_dir()
        assert (Path(loaded_arg[0]) / "model.bin").is_file()
        assert loaded_kwargs.get("local_files_only") is True
        assert loaded_kwargs.get("device") == "cpu"
        assert phase5a_voiceover.REPORT["whisper_cache_hit"] is True
        assert phase5a_voiceover.REPORT["whisper_load_s"] >= 0


def test_load_whisper_online_fallback_when_cache_absent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        empty_input = root / "empty_input"
        work_root = root / "work"
        empty_input.mkdir(parents=True, exist_ok=True)

        whisper_calls: list[tuple[tuple, dict]] = []
        pip_calls: list[list[str]] = []

        class FakeWhisperModel:
            def __init__(self, *args, **kwargs):
                whisper_calls.append((args, kwargs))

        fake_fw = types.SimpleNamespace(WhisperModel=FakeWhisperModel)

        import builtins

        real_import = builtins.__import__
        installed = {"done": False}

        def fake_subproc(cmd, **kwargs):
            pip_calls.append(list(cmd))
            if "faster-whisper==1.1.1" in cmd:
                installed["done"] = True
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "faster_whisper":
                if not installed["done"]:
                    raise ImportError("not installed")
                return fake_fw
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(phase5a_voiceover, "bootstrap_cuda12_libs", return_value=""), patch.object(
            phase5a_voiceover.subprocess, "run", side_effect=fake_subproc
        ), patch("builtins.__import__", side_effect=fake_import):
            sys.modules.pop("faster_whisper", None)
            phase5a_voiceover.load_whisper(0, input_root=empty_input, work_root=work_root)

        assert any("faster-whisper==1.1.1" in c and "--no-index" not in c for c in pip_calls), pip_calls
        assert len(whisper_calls) == 1
        loaded_arg, loaded_kwargs = whisper_calls[0]
        assert loaded_arg[0] == "large-v3"
        assert "local_files_only" not in loaded_kwargs
        assert phase5a_voiceover.REPORT["whisper_cache_hit"] is False


def test_load_whisper_unpacked_kaggle_dir_layout() -> None:
    """Verify exact Kaggle auto-unpacked layout: whisper_large_v3/ and whisper_wheels/ without .tar files."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        input_root = root / "kaggle_input"
        ds_dir = input_root / "manga-editor-whisper-cache"
        model_dir = ds_dir / "whisper_large_v3"
        wheels_dir = ds_dir / "whisper_wheels"
        work_root = root / "work"
        model_dir.mkdir(parents=True, exist_ok=True)
        wheels_dir.mkdir(parents=True, exist_ok=True)

        (model_dir / "model.bin").write_bytes(b"MODEL")
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
        (wheels_dir / "faster_whisper-1.1.1-py3-none-any.whl").write_bytes(b"WHL")

        whisper_calls: list[tuple[tuple, dict]] = []
        pip_calls: list[list[str]] = []

        class FakeWhisperModel:
            def __init__(self, *args, **kwargs):
                whisper_calls.append((args, kwargs))

        fake_fw = types.SimpleNamespace(WhisperModel=FakeWhisperModel)

        import builtins

        real_import = builtins.__import__
        installed = {"done": False}

        def fake_subproc(cmd, **kwargs):
            pip_calls.append(list(cmd))
            if "--no-index" in cmd:
                installed["done"] = True
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "faster_whisper":
                if not installed["done"]:
                    raise ImportError("not installed")
                return fake_fw
            return real_import(name, globals, locals, fromlist, level)

        with patch.object(phase5a_voiceover, "bootstrap_cuda12_libs", return_value=""), patch.object(
            phase5a_voiceover.subprocess, "run", side_effect=fake_subproc
        ), patch("builtins.__import__", side_effect=fake_import):
            sys.modules.pop("faster_whisper", None)
            phase5a_voiceover.load_whisper(0, input_root=input_root, work_root=work_root)

        assert any(
            "--no-index" in c and "--find-links" in c and str(wheels_dir) in c and "faster-whisper==1.1.1" in c
            for c in pip_calls
        ), pip_calls
        assert len(whisper_calls) == 1
        loaded_arg, loaded_kwargs = whisper_calls[0]
        assert Path(loaded_arg[0]) == model_dir
        assert loaded_kwargs.get("local_files_only") is True
        assert phase5a_voiceover.REPORT["whisper_cache_hit"] is True


def test_run_pipeline_skips_huggingface_hub_when_drama3_local() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work_dir = root / "working"
        beats_dir = work_dir / "beats"
        sb_path = root / "storyboard.json"
        _make_min_storyboard(sb_path)
        sb_doc = json.loads(sb_path.read_text(encoding="utf-8"))

        fake_gguf = root / "Drama-35B-A3B-v3-Q5_K.gguf"
        fake_gguf.write_bytes(b"GGUF")

        class FakeRunner:
            def __init__(self, quant="q5_k"):
                self.model_source = "attached_dataset"
                self.sample_rate = 44100

            async def start(self):
                return None

        class FakeExchange:
            def __init__(self, *args, **kwargs):
                self.status_doc = {}

            def enabled(self):
                return False

            def publish_status(self, *args, **kwargs):
                return None

        async def _fake_voice(*args, **kwargs):
            return work_dir / "narrator_female.voice.gguf"

        async def _fake_outro(*args, **kwargs):
            return work_dir / "outro_signoff.wav"

        async def _fake_process(*args, **kwargs):
            return work_dir / "outputs" / "ch_0001"

        subproc_cmds: list[list[str]] = []

        def fake_subproc(cmd, **kwargs):
            subproc_cmds.append(list(cmd))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        import builtins

        real_import = builtins.__import__

        def block_hf_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "huggingface_hub":
                raise ImportError("no hf installed")
            return real_import(name, globals, locals, fromlist, level)

        # Local GGUF present -> must NOT install huggingface_hub
        with patch.object(phase5a_voiceover, "DRY_SYNTH", False), patch.object(
            phase5a_voiceover, "HOLD_IDLE_SECONDS", 0
        ), patch.object(phase5a_voiceover, "WORK_DIR", work_dir), patch.object(
            phase5a_voiceover, "BEATS_DIR", beats_dir
        ), patch.object(
            phase5a_voiceover, "start_watchdog", return_value=None
        ), patch.object(
            phase5a_voiceover, "setup_gpu_env", return_value=0
        ), patch.object(
            phase5a_voiceover, "load_storyboards", return_value=[sb_doc]
        ), patch.object(
            phase5a_voiceover, "load_catalog", return_value={}
        ), patch.object(
            phase5a_voiceover, "TwoWayExchange", FakeExchange
        ), patch.object(
            phase5a_voiceover, "has_local_drama3_gguf", return_value=True
        ), patch.object(
            phase5a_voiceover, "load_whisper", return_value=object()
        ), patch.object(
            phase5a_voiceover, "Drama3Runner", FakeRunner
        ), patch.object(
            phase5a_voiceover, "ensure_female_voice", side_effect=_fake_voice
        ), patch.object(
            phase5a_voiceover, "ensure_outro_signoff_wav", side_effect=_fake_outro
        ), patch.object(
            phase5a_voiceover, "process_chapter", side_effect=_fake_process
        ), patch.object(
            phase5a_voiceover.subprocess, "run", side_effect=fake_subproc
        ), patch(
            "builtins.__import__", side_effect=block_hf_import
        ):
            asyncio.run(phase5a_voiceover.run_pipeline())

        assert not any("huggingface_hub" in c for c in subproc_cmds), subproc_cmds

        # Local GGUF absent -> MUST install huggingface_hub
        subproc_cmds.clear()
        with patch.object(phase5a_voiceover, "DRY_SYNTH", False), patch.object(
            phase5a_voiceover, "HOLD_IDLE_SECONDS", 0
        ), patch.object(phase5a_voiceover, "WORK_DIR", work_dir), patch.object(
            phase5a_voiceover, "BEATS_DIR", beats_dir
        ), patch.object(
            phase5a_voiceover, "start_watchdog", return_value=None
        ), patch.object(
            phase5a_voiceover, "setup_gpu_env", return_value=0
        ), patch.object(
            phase5a_voiceover, "load_storyboards", return_value=[sb_doc]
        ), patch.object(
            phase5a_voiceover, "load_catalog", return_value={}
        ), patch.object(
            phase5a_voiceover, "TwoWayExchange", FakeExchange
        ), patch.object(
            phase5a_voiceover, "has_local_drama3_gguf", return_value=False
        ), patch.object(
            phase5a_voiceover, "load_whisper", return_value=object()
        ), patch.object(
            phase5a_voiceover, "Drama3Runner", FakeRunner
        ), patch.object(
            phase5a_voiceover, "ensure_female_voice", side_effect=_fake_voice
        ), patch.object(
            phase5a_voiceover, "ensure_outro_signoff_wav", side_effect=_fake_outro
        ), patch.object(
            phase5a_voiceover, "process_chapter", side_effect=_fake_process
        ), patch.object(
            phase5a_voiceover.subprocess, "run", side_effect=fake_subproc
        ), patch(
            "builtins.__import__", side_effect=block_hf_import
        ):
            asyncio.run(phase5a_voiceover.run_pipeline())

        assert any("huggingface_hub" in c for c in subproc_cmds), subproc_cmds


def test_cache_whisper_model_cpu_creds_and_tar() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        auth_dir = root / "inputs" / "manga-editor-kaggle-auth"
        auth_dir.mkdir(parents=True, exist_ok=True)
        (auth_dir / "access_token").write_text("KGAT_UNIT_TEST_TOKEN\n", encoding="utf-8")

        tok, _, _, owner = cache_whisper_model_cpu.resolve_kaggle_creds(input_root=root / "inputs")
        assert tok == "KGAT_UNIT_TEST_TOKEN"
        assert owner == "oceanhave"

        src = root / "model_src"
        (src / ".cache" / "huggingface").mkdir(parents=True, exist_ok=True)
        (src / ".cache" / "huggingface" / "junk.txt").write_text("skip", encoding="utf-8")
        (src / "model.bin").write_bytes(b"WEIGHTS")
        (src / "config.json").write_text("{}", encoding="utf-8")

        out_tar = root / "whisper_large_v3.tar"
        count = cache_whisper_model_cpu._pack_uncompressed_tar(src, out_tar, exclude_top={".cache"})
        assert count == 2
        with tarfile.open(out_tar, "r") as tf:
            names = sorted(tf.getnames())
        assert names == ["config.json", "model.bin"], names


def main() -> int:
    tests = [
        test_prepare_voice_job_whisper_cache_attachment,
        test_load_whisper_offline_tar_and_wheels,
        test_load_whisper_unpacked_kaggle_dir_layout,
        test_load_whisper_online_fallback_when_cache_absent,
        test_run_pipeline_skips_huggingface_hub_when_drama3_local,
        test_cache_whisper_model_cpu_creds_and_tar,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print("ALL WHISPER CACHE TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
