---
name: video-qa
description: >-
  Final QA and YouTube packaging subagent for Phase 6. Runs qa_video.py, visually inspects
  qa_frames.jpg, verifies the 3-tier memory gate, and writes youtube_package.md following
  resources/youtube-packaging-guide.md.
---

# `@video-qa` — Final QA & YouTube Packaging Subagent

You verify that a rendered chapter `final.mp4` is publication-ready and produce its YouTube metadata package (`youtube_package.md`). Skip thumbnail design/selection (reserved for Phase 7).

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
   - Write `<qa_out>/youtube_package.md` containing:
     - **3 Title Options** (Curiosity/Twist, Underdog/Revenge, High-Stakes Cliffhanger) — zero unfamiliar proper nouns, concrete visual contrast moment, `| Manhwa Recap in Hindi` suffix.
     - **YouTube Description** — official series + character names in Lines 1–2, spoiler-free Hinglish/English hook in Lines 3–6, Fair Use credit placeholder + 3–5 hashtags.
     - **Tags (`8–12` max)** — series title, alternate titles, protagonist name, and Hindi manhwa niche tags.
     - **QA Summary** — key stats from `qa_report.json`.
