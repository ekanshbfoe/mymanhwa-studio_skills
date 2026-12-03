#!/usr/bin/env python3
"""Phase 6 unit & integration tests: multi-series memory isolation, qa_video.py, and compact hook."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from apply_memory_delta import apply_memory_delta  # noqa: E402
from init_series import init_series  # noqa: E402
from qa_video import check_memory_gate, run_qa  # noqa: E402


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _test_multi_series_progression_and_isolation(tmp: Path) -> None:
    series_root = tmp / "series"
    init_series("series_a", "Series A", series_root=series_root)
    init_series("series_b", "Series B", series_root=series_root)
    delta_a1 = _write_json(
        tmp / "a_ch1.json",
        {
            "schema_version": 1,
            "chapter_number": 1,
            "chapter_title": "Ash Blade",
            "add_characters": [
                {
                    "canonical_name": "Kael",
                    "hindi_spelling": "Kael",
                    "aliases": ["Masked Squire"],
                    "role": "Disgraced swordsman",
                    "status": "active",
                    "notes": "Escapes the burned fortress.",
                }
            ],
            "update_characters": [],
            "merge_entities": [],
            "new_terms": [
                {
                    "term": "Cinder Oath",
                    "hindi_spelling": "Cinder Oath",
                    "category": "power",
                    "definition": "Blood vow used by fallen knights.",
                }
            ],
            "summary_bullets": [
                "Kael survives the purge.",
                "He steals the Cinder Oath scroll.",
                "He flees toward the northern gate.",
            ],
            "ending_cliffhanger": "Hounds surround the northern gate.",
        },
    )
    apply_memory_delta("series_a", delta_a1, series_root=series_root)

    delta_a2 = _write_json(
        tmp / "a_ch2.json",
        {
            "schema_version": 1,
            "chapter_number": 2,
            "chapter_title": "Shattered Gate",
            "add_characters": [
                {
                    "canonical_name": "Veyra",
                    "hindi_spelling": "Veyra",
                    "aliases": [],
                    "role": "Captain of the Gate",
                    "status": "active",
                    "notes": "Ambushes Kael.",
                }
            ],
            "update_characters": [
                {
                    "target_name": "Kael",
                    "status": "injured",
                    "notes_append": "Breaks through the northern gate with a broken arm.",
                }
            ],
            "merge_entities": [
                {
                    "source_name": "Masked Squire",
                    "target_name": "Kael",
                    "reason": "Mask shatters during duel with Veyra.",
                }
            ],
            "new_terms": [],
            "summary_bullets": [
                "Veyra shatters Kael's mask.",
                "Kael breaks through the northern gate.",
                "Kael escapes into the valley.",
            ],
            "ending_cliffhanger": "A dragon shadow falls over the valley.",
        },
    )
    apply_memory_delta("series_a", delta_a2, series_root=series_root)

    delta_b1 = _write_json(
        tmp / "b_ch1.json",
        {
            "schema_version": 1,
            "chapter_number": 1,
            "chapter_title": "Neon Alchemist",
            "add_characters": [
                {
                    "canonical_name": "Mira",
                    "hindi_spelling": "Mira",
                    "aliases": [],
                    "role": "Underground potion brewer",
                    "status": "active",
                    "notes": "Runs Sector 9 clinic.",
                }
            ],
            "update_characters": [],
            "merge_entities": [],
            "new_terms": [
                {
                    "term": "Blue Vial",
                    "hindi_spelling": "Blue Vial",
                    "category": "item",
                    "definition": "Illegal mana stabilizer.",
                }
            ],
            "summary_bullets": [
                "Mira brews a Blue Vial.",
                "Syndicate enforcers raid the alley.",
                "Mira hides the formula in her coat.",
            ],
            "ending_cliffhanger": "Syndicate boss kicks down the door.",
        },
    )
    apply_memory_delta("series_b", delta_b1, series_root=series_root)

    # Verify Ch1 -> Ch2 progression on series_a
    bible_a = json.loads((series_root / "series_a" / "series_bible.json").read_text(encoding="utf-8"))
    assert bible_a["characters"]["Kael"]["status"] == "injured"
    assert bible_a["characters"]["Kael"]["last_updated_chapter"] == 2
    assert bible_a["merged_aliases"].get("Masked Squire") == "Kael"
    assert "Veyra" in bible_a["characters"]
    log_a = [json.loads(l) for l in (series_root / "series_a" / "memory_log.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert [r["chapter_id"] for r in log_a] == ["ch_0001", "ch_0002"]

    # Verify zero cross-series leak between series_a and series_b
    bible_b = json.loads((series_root / "series_b" / "series_bible.json").read_text(encoding="utf-8"))
    assert "Kael" not in bible_b["characters"] and "Veyra" not in bible_b["characters"]
    assert "Mira" not in bible_a["characters"]
    assert "Blue Vial" not in bible_a["terms"]
    assert "Cinder Oath" not in bible_b["terms"]

    ok_a2, rep_a2 = check_memory_gate(series_root / "series_a", "ch_0002", delta_a2)
    assert ok_a2, f"Expected memory gate pass, got {rep_a2}"

    # Verify Memory Gate catches mismatched delta_sha256 and missing chapter
    bad_ok, _ = check_memory_gate(series_root / "series_a", "ch_0002", delta_a1)
    assert not bad_ok
    missing_ok, _ = check_memory_gate(series_root / "series_b", "ch_0002")
    assert not missing_ok


def _test_qa_video_pass_and_fail(tmp: Path) -> None:
    ffmpeg = shutil.which("ffmpeg") or __import__("imageio_ffmpeg").get_ffmpeg_exe()
    series_dir = tmp / "series" / "series_a"
    tl_path = _write_json(
        tmp / "timeline.json",
        {
            "schema_version": 1,
            "chapter_number": 1,
            "chapter_id": "ch_0001",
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
                    "audio_duration_s": 1.7,
                    "sfx_triggers": [],
                }
            ],
        },
    )

    good_mp4 = tmp / "good.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=1920x1080:rate=30:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=7",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            str(good_mp4),
        ],
        check=True,
    )
    ok, rep = run_qa(good_mp4, tl_path, series_dir, tmp / "qa_good")
    assert ok, f"Expected QA PASS, got {rep}"
    assert (tmp / "qa_good" / "qa_frames.jpg").is_file()
    assert (tmp / "qa_good" / "qa_report.json").is_file()

    # Black-frame video must fail QA
    black_mp4 = tmp / "black.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=30:d=2",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=7",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            str(black_mp4),
        ],
        check=True,
    )
    bad_ok, bad_rep = run_qa(black_mp4, tl_path, series_dir, tmp / "qa_bad")
    assert not bad_ok
    assert any("black/corrupt" in f for f in bad_rep["failures"])


def _test_compact_hook(tmp: Path) -> None:
    repo_root = SCRIPT_DIR.parent.parent.parent.parent
    hooks_cfg = json.loads((repo_root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    cmd_str = hooks_cfg["manga-editor-compact-nudge"]["PreInvocation"][0]["command"]
    parts = cmd_str.split()
    rel_script = next((p for p in parts if p.endswith(".py")), "")
    assert rel_script, f"Expected python script path in hook command: {cmd_str!r}"
    resolved_script = (repo_root / rel_script).resolve()
    assert resolved_script.is_file(), f"Hook command path does not exist on disk: {resolved_script}"

    res = subprocess.run(
        [sys.executable, str(resolved_script)],
        input=json.dumps({"conversationId": f"phase6_test_conv_{tmp.name}", "workspacePaths": [str(tmp)]}),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(res.stdout)
    assert "injectSteps" in out and "systemMessage" in out["injectSteps"][0]


def main() -> int:
    subprocess.run([sys.executable, str(SCRIPT_DIR / "qa_video.py"), "--help"], check=True, stdout=subprocess.DEVNULL)
    with tempfile.TemporaryDirectory(prefix="manga_phase6_") as td:
        tmp = Path(td)
        _test_multi_series_progression_and_isolation(tmp)
        _test_qa_video_pass_and_fail(tmp)
        _test_compact_hook(tmp)
    print("ALL PHASE 6 TESTS PASSED: multi-series isolation, Ch1->Ch2 memory, qa_video pass/fail, and /compact hook.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
