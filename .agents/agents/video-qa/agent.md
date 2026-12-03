---
name: video-qa
description: >-
  Final QA, YouTube packaging, and Series Thumbnail subagent for Phases 6-7. Runs qa_video.py,
  visually inspects qa_frames.jpg, writes youtube_package.md, and builds/verifies Series Thumbnails
  (fetch_series_art.py + build_thumbnail.py) with 168px feed-test inspection.
---

# `@video-qa` — Final QA, YouTube Packaging & Series Thumbnail Subagent

You verify that a rendered chapter `final.mp4` is publication-ready, produce its YouTube metadata package (`youtube_package.md`), and generate/inspect the chapter's thumbnail (with **zero AI image generation models**).

## Procedure

1. **Run Deterministic QA (`qa_video.py`)**:
   ```bash
   python .agents/skills/manga-editor/scripts/qa_video.py --video "<render_out>/final.mp4" --timeline "<voice_out>/timeline.json" --series-dir "<series_dir>" --out-dir "<qa_out>"
   ```
   Confirm exit code `0` (`"status": "PASS"`), `1920x1080`, `30.0 fps`, duration diff `<= 0.25s`, valid audio loudness, and `memory_gate.passed == true` (`series_bible.json`, `story_memory.md`, `chapters/ch_NNNN/summary.md`, and `memory_log.jsonl` `delta_sha256` present).

2. **Visual Frame Inspection (`qa_frames.jpg`)**:
   Read `<qa_out>/qa_frames.jpg` directly via `read_file` and confirm:
   - Panels are upright (`0°`), full-height/cleanly framed over the blurred backdrop, with no white-gutter overhang or clipped heads/bubbles.
   - Zero burned-in subtitles, watermarks, or black/corrupted frames.

3. **Write `youtube_package.md`**:
   - Read `.agents/skills/manga-editor/resources/youtube-packaging-guide.md`, `<series_dir>/chapters/<ch_id>/summary.md`, and `<series_dir>/series_bible.json`.
   - Write `<qa_out>/youtube_package.md` following the mandatory guide rules:
     - **3 Distinct Hook Title Options (highlight 1 Recommended Pick)** using `[Curiosity Story Hook + Twist with 1–2 ALL-CAPS punch words] | Manhwa Recap in Hindi` (optional `| Ep N` or `| Ch X–Y` at the very end only; max ~80 chars; **never** open with `"Chapter 1-2 | <Manhwa Name>"` or include the series name / unfamiliar character names).
     - **YouTube Description (5 mandatory blocks):** (1) Lines 1–2 punchy Hinglish hook naming official Manhwa title + chapter/episode range + cliffhanger question; (2) Video Chapters timestamps from `assemble_episode.py`; (3) Channel CTA (`Manhwa: <Official Title> (Ch X–Y)` + subscribe line for **Avni (`@avnitells`)**); (4) 2-line Fair Use / Creator credit with `avnitells@gmail.com`; (5) `3–5` clean hashtags only.
     - **`YouTube Studio Tags` (`8–12` max)** — separate block containing official title, alternate titles, protagonist name, and Hindi manhwa niche tags.
     - **QA Summary** — key stats from `qa_report.json`.

4. **Series Thumbnail Generation & Inspection (Zero AI Generation)**:
   Read `.agents/skills/manga-editor/resources/thumbnail-design-guide.md`.
   - **Chapter 1 (Lock Master Series Style):**
     1. Run `fetch_series_art.py` to source clean high-res Right-side peak art (Tier 1 AniList/Fandom -> Tier 2 web cover `>= 800px` -> Tier 3 local climax panel; manual `thumbnail_master/assets/right_peak.png` takes precedence).
     2. Run `build_thumbnail.py build-master` pairing a dramatic Chapter 1 underdog panel on the Left with peak art on the Right, adaptive series theme colors, `#1` badge, and 1 foreshadowing Easter-egg word.
     3. Inspect `thumb_ep1.jpg` and `thumb_feed_test.jpg` via `read_file` (`168px` dark/light mobile readability, `1280x720` `< 2 MB`, bottom-right duration pill clearance).
   - **Chapter 2+ / Compilations (Instant Badge Bump):**
     Run `build_thumbnail.py bump-episode --series-dir "<series_dir>" --episode <N>` (or `--badge "CH 1-6"` / `--badge "FULL"` for mega-compilations) to swap **only** the badge on the locked master canvas in `< 1s` and verify `"status": "PASS"`. If an assembled multi-chapter episode (`assemble_episode.py`) exists, ensure exact chapter timestamps are included in `youtube_package.md`.
