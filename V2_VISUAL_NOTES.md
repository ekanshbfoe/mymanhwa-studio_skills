# `feat/v2-visual` — Branch Handoff & Resume Guide

## Branch Goal & Status
- **Scope:** Phase 3 Stage 1 — **Helium Gatekeeper v3** (Peek-Window Mode 3 curation + Zoomed Ruler Mode 4 exact re-cuts).
- **Status:** Ready & **11/11 offline test suites passing**. Intentionally kept unmerged on `feat/v2-visual` while `main` (`02f4a57`) is used for first public videos.
- **Safety backup:** `backup/pre-v2-visual` points to `02f4a57` (same commit as `main`).

## What Changed vs `main` (`02f4a57`)

| Commit | Summary |
| --- | --- |
| `09e4b91` | Initial Fix #1 experiment (auto pixel-edge snap & solid dead-void trim — superseded). |
| `f9e39a1` | Reverted Fix #1 so `crop_and_prep_16x9.py` returns cleanly to the baseline. |
| `aa9a328` | Implemented Helium Gatekeeper: Mode 3 `+200px` dimmed (`~45%`) **Peek-Window** `curate` contact sheets (`story` unchanged), new `recut_panels.py` (`build-cards` `+350px` dual `0–1000` rulers + `apply-recuts`), `merge_panel_parts.py` `recuts` passthrough, agent/skill docs, and unit tests. |
| `7432c1f` | Added artwork-first **Purpose**, tightened Mode 3/4 DO & DO NOT rules (no chasing outer gutter SFX/floating bubbles; pull inward past leaked neighbors/watermarks), and added `trim_blank_outer_slivers` (pure white `>=245` / pure black `<=10` outer strips only, syncing `bbox` + `source_size`). |
| `3b6e753` | Added artwork-protection rule: never flag or crop into real artwork to remove an overlaid corner watermark or tiny diagonal-panel corner leak. |

### Exact Modified Files (`git diff --stat 02f4a57..HEAD`)
```text
 .agents/agents/panel-cutter/agent.md               |  72 ++-
 .agents/skills/manga-editor/SKILL.md               |   9 +-
 .../manga-editor/scripts/build_contact_sheets.py   | 304 ++++++++++--
 .../manga-editor/scripts/merge_panel_parts.py      |  30 +-
 .../skills/manga-editor/scripts/recut_panels.py    | 518 +++++++++++++++++++++
 .agents/skills/manga-editor/scripts/test_phase3.py | 179 +++++++
 6 files changed, 1048 insertions(+), 64 deletions(-)
```

## Verified Dry-Run Results (Strictly Under Gitignored `tmp/`)
- **`the-heir/ch_0001` (186 panels):**
  - Recut counts converged: **v1: 34 → v2: 18 → v3: 12** (v3 = **2 Mode 4 calls**, **4 auto sliver-trimmed**, 0 regressions).
  - Rescued panels: `p_0023` (`934×453 -> 867×674`), `p_0028` (`1072×792 -> 1080×1042`), `p_0072` (`789×1379 -> 799×1497`, top `10px` blank sliver auto-trimmed), `p_0180` (`910×1272 -> 788×1406`).
  - Protected cleanly (left untouched): `p_0016` (diagonal wave) and corner-watermarked panels `p_0027`, `p_0041`, `p_0056`, `p_0151`, `p_0168`, `p_0181`.
  - Artifacts: `tmp/panel_gatekeeper_audit_v3/heir_ch0001_v3_before_after.pdf` (`2.24 MB`, 12 recuts + cover) and `tmp/panel_gatekeeper_audit_v3/heir_ch0001_ALL_186_panels.pdf` (`9.02 MB`, all 186 panels + cover).
- **`the-house-without-time/ch_0002` (87 panels, v2 run):**
  - Stripped giant dead white side pillars across the chapter (`47` recuts, `18` auto sliver-trimmed).
  - Dropped duplicate `p_0036` (`transfer_text_to: "p_0037"`).
  - Rescued chopped eye & blue smoke on `p_0073` (`988×538 -> 535×369`, right `7px` sliver auto-trimmed).
  - Artifact: `tmp/panel_gatekeeper_audit_v2/gatekeeper_v2_before_after.pdf` (`8.88 MB`).

## Only Unfinished Item (Pickup Point)
- Unchanged dark-background panels still retain Mode 2's black top/bottom bars around floating bubbles & Korean SFX (same behavior as `main`).
- **Planned fix:** Add a **render-time black-gutter trimmer in Phase 5B** mirroring the existing white-gutter trimmer so `@story-director` keeps reading bubbles in Step 3 while rendered 16:9 frames stay clean and tight.

## Parked Stages After Merge
- **Stage 2:** SFX + beat-length / panel-hold audit across 25 chapters.
- **Stage 3:** Tall panels (`H/W >= 1.8`), camera motion tuning, and pacing polish.

## How to Resume
```bash
# Inspect branch diff against main
git log --oneline main..origin/feat/v2-visual
git diff --stat main..origin/feat/v2-visual

# Continue working on feat/v2-visual
git checkout feat/v2-visual
git pull origin feat/v2-visual

# When ready to merge into main (fast-forward only)
git checkout main
git merge --ff-only feat/v2-visual
git push origin main
```
