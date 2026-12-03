#!/usr/bin/env python3
"""Automated smoke tests for Phase 2 schemas, CLI validators, and 3-tier memory engine."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent


def _run_cli(script_name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_help_flags() -> None:
    for script in ("validate_stage.py", "init_series.py", "apply_memory_delta.py"):
        res = _run_cli(script, ["--help"])
        assert res.returncode == 0, f"{script} --help failed: {res.stderr}"
        assert "usage:" in res.stdout.lower(), f"{script} --help missing usage text"


def test_stage_validation(tmp: Path) -> None:
    panels = {
        "schema_version": 1,
        "series_slug": "shadow-blade",
        "chapter_number": 1,
        "chapter_id": "ch_0001",
        "title": "The Awakening",
        "layout": "strip",
        "dropped_pages": [1, 14],
        "panels": [
            {
                "panel_id": "p_0001",
                "order": 1,
                "chunk_or_page": 2,
                "bbox": [10, 50, 480, 950],
                "image_path": "chapters/ch_0001/panels/p_0001.png",
                "source_size": [1080, 720],
            },
            {
                "panel_id": "p_0002",
                "order": 2,
                "chunk_or_page": 2,
                "bbox": [500, 50, 960, 950],
                "image_path": "chapters/ch_0001/panels/p_0002.png",
            },
            {
                "panel_id": "p_0003",
                "order": 3,
                "chunk_or_page": 3,
                "bbox": [20, 40, 900, 960],
                "image_path": "chapters/ch_0001/panels/p_0003.png",
            },
        ],
    }
    panels_file = tmp / "panels.json"
    panels_file.write_text(json.dumps(panels, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "panels", "--file", str(panels_file)])
    assert res.returncode == 0, f"panels validation failed: {res.stderr}"

    valid_storyboard = {
        "schema_version": 1,
        "chapter_number": 1,
        "chapter_id": "ch_0001",
        "title": "The Awakening",
        "ambient_effect": "dust",
        "beats": [
            {
                "beat_id": "b_0001",
                "panel_ids": ["p_0001"],
                "narration": "[tense, whispered, slowly] अंधेरी गली में एक रहस्यमयी warrior खड़ा है, और उसका mask खून से सना हुआ है।",
                "emotion": "tense",
                "voice": {"speaker": "narrator", "tone": "whispered", "pace": "slow", "intensity": 0.75},
                "preset": {"name": "zoom", "params": {"from": 1.0, "to": 1.18, "focus": [0.5, 0.35]}},
                "transition_in": {"name": "fade", "duration": 0.25},
                "bgm_mood": "action_hype",
                "sfx": ["08_riser.wav"],
            },
            {
                "beat_id": "b_0002",
                "panel_ids": ["p_0002", "p_0003"],
                "narration": "[urgent, intense, quickly] अगले ही second वह अपनी sword निकालकर सीधा attack कर देता है!",
                "emotion": "action",
                "voice": {"speaker": "narrator", "tone": "excited", "pace": "fast", "intensity": 0.9},
                "preset": {"name": "split_screen", "params": {"orientation": "vertical", "stagger": 0.2}},
                "transition_in": {"name": "slide", "duration": 0.2},
                "bgm_mood": "action_hype",
                "sfx": [{"cue": "01_whoosh.wav", "offset_s": 0.0}, {"cue": "slash", "offset_s": 0.4}],
            },
        ],
    }
    sb_file = tmp / "storyboard.json"
    sb_file.write_text(json.dumps(valid_storyboard, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(sb_file)])
    assert res.returncode == 0, f"valid storyboard failed: {res.stderr}"

    # Invalid 1: Romanized Hindi
    bad_romanized = json.loads(json.dumps(valid_storyboard))
    bad_romanized["beats"][0]["narration"] = "Andheri gali mein ek warrior khada hai aur sword nikalta hai."
    bad_romanized_file = tmp / "bad_romanized.json"
    bad_romanized_file.write_text(json.dumps(bad_romanized, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(bad_romanized_file)])
    assert res.returncode != 0, "Romanized Hindi should be rejected"
    assert "romanized" in res.stderr.lower(), f"Expected Romanized Hindi error, got: {res.stderr}"

    # Invalid 2: Unknown SFX filename
    bad_sfx = json.loads(json.dumps(valid_storyboard))
    bad_sfx["beats"][0]["sfx"] = ["nonexistent_whoosh.wav"]
    bad_sfx_file = tmp / "bad_sfx.json"
    bad_sfx_file.write_text(json.dumps(bad_sfx, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(bad_sfx_file)])
    assert res.returncode != 0, "Invalid SFX filename should be rejected"
    assert "sfx" in res.stderr.lower(), f"Expected SFX error, got: {res.stderr}"

    # Multi-panel beats allow standard upright camera presets (e.g., hold/zoom),
    # while legacy split_screen/floating_panels/horizontal_slices still require 2-3 panels.
    upright_multi = json.loads(json.dumps(valid_storyboard))
    upright_multi["beats"][1]["preset"] = {"name": "zoom", "params": {"from": 1.0, "to": 1.12, "focus": [0.5, 0.4]}}
    upright_multi_file = tmp / "upright_multi.json"
    upright_multi_file.write_text(json.dumps(upright_multi, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(upright_multi_file)])
    assert res.returncode == 0, f"Multi-panel beat with standard upright preset should pass: {res.stderr}"

    bad_legacy_single = json.loads(json.dumps(valid_storyboard))
    bad_legacy_single["beats"][0]["preset"] = {"name": "split_screen", "params": {"orientation": "vertical"}}
    bad_legacy_file = tmp / "bad_legacy_single.json"
    bad_legacy_file.write_text(json.dumps(bad_legacy_single, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(bad_legacy_file)])
    assert res.returncode != 0, "Legacy multi-panel preset on 1 panel should still fail"

    # Invalid 3: IMPACT_CAPS & transition_in > 0.30s
    bad_caps = json.loads(json.dumps(valid_storyboard))
    bad_caps["beats"][0]["preset"] = {"name": "action_tilt", "params": {"angle": 12.0, "punch": 1.4}}
    bad_caps["beats"][0]["transition_in"] = {"name": "fade", "duration": 0.6}
    bad_caps_file = tmp / "bad_caps.json"
    bad_caps_file.write_text(json.dumps(bad_caps, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "storyboard", "--file", str(bad_caps_file)])
    assert res.returncode != 0, "IMPACT_CAPS / transition violations should be rejected"

    # Valid TimelineDoc (verifying lead_s pre-roll on riser/whoosh)
    timeline = {
        "schema_version": 1,
        "chapter_number": 1,
        "chapter_id": "ch_0001",
        "fps": 30,
        "total_duration_ms": 6200,
        "bgm_segments": [
            {
                "mood": "action_hype",
                "file_path": "shared_assets/bgm/jumbo-brand-music/hybrid_trap_s1003.mp3",
                "start_ms": 0,
                "end_ms": 6200,
            }
        ],
        "beats": [
            {
                "beat_id": "b_0001",
                "start_ms": 0,
                "end_ms": 3000,
                "duration_s": 3.0,
                "audio_clip_path": "chapters/ch_0001/audio/b_0001.wav",
                "audio_duration_s": 2.7,
                "sfx_triggers": [
                    {
                        "cue": "08_riser.wav",
                        "file_path": "shared_assets/sfx/jumbo-sfx-library/08_riser.wav",
                        "trigger_ms": 1180,
                        "lead_s": 1.82,
                        "gain_db": -6.0,
                    }
                ],
            },
            {
                "beat_id": "b_0002",
                "start_ms": 2800,
                "end_ms": 6200,
                "duration_s": 3.4,
                "audio_clip_path": "chapters/ch_0001/audio/b_0002.wav",
                "audio_duration_s": 3.1,
                "sfx_triggers": [
                    {
                        "cue": "01_whoosh.wav",
                        "file_path": "shared_assets/sfx/jumbo-sfx-library/01_whoosh.wav",
                        "trigger_ms": 2080,
                        "lead_s": 0.72,
                        "gain_db": -6.0,
                    },
                    {
                        "cue": "slash",
                        "file_path": "shared_assets/sfx/jumbo-sfx-library/04_slash.wav",
                        "trigger_ms": 3200,
                        "lead_s": 0.0,
                        "gain_db": -3.0,
                    },
                ],
            },
        ],
    }
    tl_file = tmp / "timeline.json"
    tl_file.write_text(json.dumps(timeline, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "timeline", "--file", str(tl_file)])
    assert res.returncode == 0, f"timeline validation failed: {res.stderr}"


def test_memory_engine(tmp: Path) -> None:
    series_root = tmp / "series"
    res = _run_cli(
        "init_series.py",
        ["--slug", "crimson-duke", "--title", "Crimson Duke", "--series-root", str(series_root)],
    )
    assert res.returncode == 0, f"init_series failed: {res.stderr}"

    sdir = series_root / "crimson-duke"
    for fname in ("series_bible.json", "story_memory.md", "chapter_index.json", "memory_log.jsonl"):
        assert (sdir / fname).is_file(), f"missing starter file {fname}"
    assert (sdir / "chapters").is_dir()

    # Chapter 1 delta: introduces Duke Kael + mysterious Masked Swordsman
    delta1 = {
        "schema_version": 1,
        "chapter_number": 1,
        "chapter_title": "Shadow at the Gate",
        "add_characters": [
            {
                "canonical_name": "Duke Kael",
                "hindi_spelling": "Duke Kael",
                "aliases": ["Lord Kael"],
                "role": "Northern commander",
                "status": "active",
                "notes": "Commands the border fortress during the winter siege.",
            },
            {
                "canonical_name": "Masked Swordsman",
                "hindi_spelling": "नक़ाबपोश तलवारबाज़",
                "aliases": ["Silver Mask"],
                "role": "Mysterious vigilante",
                "status": "active",
                "notes": "Rescued villagers near the obsidian bridge and vanished.",
            },
        ],
        "update_characters": [],
        "merge_entities": [],
        "new_terms": [
            {
                "term": "Aura Core",
                "hindi_spelling": "Aura Core",
                "category": "power",
                "definition": "An internal mana reservoir awakened by royal bloodline knights.",
            }
        ],
        "summary_bullets": [
            "Border guards fall back as monsters breach the outer obsidian bridge.",
            "A mysterious Masked Swordsman cuts down the vanguard in a single flash.",
            "Duke Kael arrives at dawn and inspects the aftermath silently.",
        ],
        "ending_cliffhanger": "Duke Kael hides a cracked silver mask inside his cloak.",
    }
    d1_file = tmp / "delta1.json"
    d1_file.write_text(json.dumps(delta1, ensure_ascii=False), encoding="utf-8")
    res = _run_cli("validate_stage.py", ["--stage", "memory_delta", "--file", str(d1_file)])
    assert res.returncode == 0, f"delta1 validation failed: {res.stderr}"

    res = _run_cli(
        "apply_memory_delta.py",
        ["--series", "crimson-duke", "--delta", str(d1_file), "--series-root", str(series_root)],
    )
    assert res.returncode == 0, f"apply delta1 failed: {res.stderr}"

    # Chapter 2 delta: merges Masked Swordsman -> Duke Kael + updates role + arc compression
    delta2 = {
        "schema_version": 1,
        "chapter_number": 2,
        "chapter_title": "The Broken Seal",
        "add_characters": [],
        "update_characters": [
            {
                "target_name": "Duke Kael",
                "add_aliases": ["Frost Blade"],
                "notes_append": "Revealed his secret identity to the High Priest.",
            }
        ],
        "merge_entities": [
            {
                "source_name": "Masked Swordsman",
                "target_name": "Duke Kael",
                "reason": "Chapter 2 confirms Kael wore the silver mask at the bridge.",
            }
        ],
        "new_terms": [],
        "summary_bullets": [
            "The High Priest confronts Duke Kael about the silver mask.",
            "Kael admits he fought at the obsidian bridge in secret to protect the border.",
            "Both decide to seal the northern rift before the council intervenes.",
        ],
        "ending_cliffhanger": "Royal scouts spot a second red rift opening behind the capital.",
        "arc_compression": {
            "arc_id": "arc_01",
            "arc_title": "Obsidian Bridge Prologue",
            "from_chapter": 1,
            "to_chapter": 2,
            "recap_summary": "Duke Kael secretly defends the northern bridge as the Masked Swordsman before teaming with the High Priest.",
        },
    }
    d2_file = tmp / "delta2.json"
    d2_file.write_text(json.dumps(delta2, ensure_ascii=False), encoding="utf-8")
    res = _run_cli(
        "apply_memory_delta.py",
        ["--series", "crimson-duke", "--delta", str(d2_file), "--series-root", str(series_root)],
    )
    assert res.returncode == 0, f"apply delta2 failed: {res.stderr}"

    bible = json.loads((sdir / "series_bible.json").read_text(encoding="utf-8"))
    assert "Masked Swordsman" not in bible["characters"], "Merged entity should fold out of top-level characters"
    assert "Duke Kael" in bible["characters"]
    kael = bible["characters"]["Duke Kael"]
    assert "Masked Swordsman" in kael["aliases"]
    assert "Silver Mask" in kael["aliases"]
    assert "Frost Blade" in kael["aliases"]
    assert "Rescued villagers near the obsidian bridge" in kael["notes"], "History from merged entity must be preserved"
    assert bible["merged_aliases"]["Masked Swordsman"] == "Duke Kael"
    assert len(bible["arcs"]) == 1

    index = json.loads((sdir / "chapter_index.json").read_text(encoding="utf-8"))
    assert index["chapters"]["1"]["status"] == "done"
    assert index["chapters"]["2"]["status"] == "done"
    assert (sdir / "chapters" / "ch_0001" / "summary.md").is_file()
    assert (sdir / "chapters" / "ch_0002" / "summary.md").is_file()

    log_lines = (sdir / "memory_log.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(log_lines) == 2, f"Expected 2 memory_log lines, got {len(log_lines)}"
    story_md = (sdir / "story_memory.md").read_text(encoding="utf-8")
    assert "Obsidian Bridge Prologue" in story_md
    assert "Royal scouts spot a second red rift" in story_md


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="test_phase2.py",
        description="Run automated Phase 2 verification smoke tests in an isolated temp directory.",
    )
    parser.parse_args()

    test_help_flags()
    with tempfile.TemporaryDirectory(prefix="manga_editor_phase2_") as tmp_dir:
        tmp = Path(tmp_dir)
        test_stage_validation(tmp)
        test_memory_engine(tmp)

    print("ALL PHASE 2 TESTS PASSED: --help, schemas/validators, Hinglish, SFX catalog, and Ch1->Ch2 memory merge.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
