---
name: manga-editor
description: >-
  Use when turning manga or manhwa chapter PDFs into 16:9 Hinglish YouTube episodes or compilations
  with persistent series memory and thumbnails. Do NOT use for live-action video or AI image generation.
metadata:
  author: Manhwa Studio
  tags:
    - manga
    - manhwa
    - youtube
    - ffmpeg
    - tts
---

# Manga & Manhwa Video Editor

## Purpose

Turn raw manga/manhwa chapter PDFs across any genre (action, fantasy, romcom, slice-of-life, thriller) into clean 16:9 Hinglish YouTube chapters (`chapter_clean.mp4` with a top-right `え` watermark), multi-chapter episodes, or mega-compilations with a single dynamic color-matched Subscribe outro, persistent 100-chapter series memory, and zero-AI-generation thumbnails.

## Prerequisites

- **Runtime:** Python `3.10+`, `ffmpeg` & `ffprobe` on `PATH`, Pillow, NumPy, Pydantic v2, PyMuPDF (`fitz`).
- **Cloud Audio/Render (when executing Steps 4–5):** Active Kaggle account + Kaggle MCP (`NvidiaTeslaT4` for Drama 3 female voiceover; CPU kernels for 1080p FFmpeg render) and `shared_assets/` BGM/SFX library. Helper scripts auto-resolve Kaggle tokens in order: `--token` -> `KAGGLE_API_TOKEN` -> `~/.kaggle/access_token` -> Antigravity `mcp_config.json` (`Bearer KGAT_...`).
- **Optional Typesetting:** Chrome/Chromium/Edge on host (`CHROME_BIN` override supported); falls back automatically to Pillow when absent.

## Reference Blueprints (Load On Demand)

- [visual-style-guide.md](resources/visual-style-guide.md) — 16:9 canvas (`1920x1080`, `30 fps`), upright blurred-backdrop style, camera presets, `IMPACT_CAPS`, transitions, ambient layers.
- [narration-rules.md](resources/narration-rules.md) — Casual urban Hinglish (Devanagari + English Latin, zero Shuddh/Romanized Hindi), female narrator, Drama 3 `[emotion, tone, pace]` cues.
- [audio-sfx-guide.md](resources/audio-sfx-guide.md) & [audio-catalog.json](resources/audio-catalog.json) — Real BGM/SFX filenames, `-15 LUFS` mastering, `sidechaincompress` ducking, `lead_s` pre-roll.
- [youtube-packaging-guide.md](resources/youtube-packaging-guide.md) & [thumbnail-design-guide.md](resources/thumbnail-design-guide.md) — Browse-first CTR packaging, 168px mobile feed test, `1280x720 < 2 MB` gate.

## Available Scripts

Invoke scripts deterministically (`run_script` / `python .agents/skills/manga-editor/scripts/<script>.py --help`):

| Script | Purpose | Arguments |
| --- | --- | --- |
| `init_series.py` | Scaffold `series/<slug>/` 3-tier memory | `--slug --title [--series-root]` |
| `extract_pdf.py` | Unpack chapter PDF + <=600px thumbs | `--pdf --out-dir` |
| `stitch_and_chunk.py` | Drop promo/blank chunks, write 720px previews + `chunks_meta.json` | `--work-dir --mode --dropped-pages` |
| `merge_panel_parts.py` | Merge direct-to-disk `@panel-cutter` part JSONs (`promo\|detect\|curate`) | `--mode --parts-dir --out [--cleanup]` |
| `crop_and_prep_16x9.py` | Crop directly from source pages, seam-union & validate | `--work-dir --detections --chapter-number --series-slug` |
| `build_contact_sheets.py` | Build 4x4 Peek-Window curate / 3x2 story sheets | `--work-dir --preset [curate\|story]` |
| `recut_panels.py` | Helium Gatekeeper Mode 4 ruler cards & exact re-cuts | `[build-cards\|apply-recuts] --work-dir ...` |
| `apply_curation.py` | Transfer gutter text & renumber panels | `--work-dir --curation` |
| `validate_stage.py` | Validate stage JSONs & 2-step Pre-Voiceover Sync Audit | `--stage --file [--panels] [--sync-audit\|--approve-sync-audit]` |
| `apply_memory_delta.py` | Update `series_bible.json` & 3-tier memory | `--series --delta` |
| `prepare_kaggle_voice_job.py` | Manual/debug Phase 5A TTS packager/guard/push/verify | `[package\|guard\|push\|enqueue\|status\|sync-auth\|verify]` |
| `prepare_kaggle_render_job.py` | Sync shared assets + manual/debug WebP CPU render packager | `[sync-assets\|package\|push-dataset\|verify]` |
| `run_kaggle_episode.py` | Default 3-lane parallel Kaggle orchestrator (GPU voice + 5x CPU render + QA) | `--series-dir --chapters [--episode-slug] [--num-chunks auto\|1..5] [--watch] [--watch-timeout-min 30] [--resume]` |
| `assemble_episode.py` | Lossless merge + single color-matched outro + timestamps | `--series-dir --range --out [--episode] [--badge]` |
| `qa_video.py` | Check 1080p, sync, LUFS, 6 frames & memory gate | `--video --timeline --series-dir --out-dir` |
| `fetch_series_art.py` | 3-tier peak art lookup (AniList/web/local) | `--title --out-dir [--series-dir] [--panels-dir]` |
| `build_thumbnail.py` | Lock master thumbnail & `<1s` `#N`/badge bump | `[build-master\|bump-episode\|gate\|feed]` |

---

## Instructions

### Step 0: Initialize or Resume Series

New series: `python .agents/skills/manga-editor/scripts/init_series.py --slug <slug> --title "<Series Title>"`. Existing series: confirm `series/<slug>/series_bible.json`, `story_memory.md`, and `chapter_index.json` exist.

### Step 1: PDF Unpack & Promo Filter (`extract_pdf.py` + `@panel-cutter`)

1. Run `python .agents/skills/manga-editor/scripts/extract_pdf.py --pdf "<input.pdf>" --out-dir "<work_dir>"`.
2. Fan out `@panel-cutter` subagents (`22–24` compact `<=600px` thumbs per call; inspecting 100% of pages) in **Promo Filter Mode** on `pages/thumbs/*.jpg`, passing `output_path="<work_dir>/tmp_parts/promo_part_<k>.json"` so each subagent writes JSON directly to disk and returns only a 1-line receipt. Merge via:
   `python .agents/skills/manga-editor/scripts/merge_panel_parts.py --mode promo --parts-dir "<work_dir>/tmp_parts" --out "<work_dir>/dropped_pages.json" --cleanup`

### Step 2: Stitch, Detect, Seam-Union & Curate Panels

1. Stitch kept pages (`manhwa` heals page breaks and snaps chunk boundaries to clean uniform horizontal gutters; `--mode manga` for RTL), automatically skip `>98.5%` blank spacer chunks with zero text/art, and write `chunks_preview/*.jpg` + `chunks_meta.json` (pass `--keep-full-chunks` only for debugging):
   `python .agents/skills/manga-editor/scripts/stitch_and_chunk.py --work-dir "<work_dir>" --mode manhwa --dropped-pages "<work_dir>/dropped_pages.json"`
2. Fan out `@panel-cutter` in **Panel Detection Mode** (`5–6` `720px` preview chunks per subagent; never exceeding `6–8` dense chunks per call) on `chunks_preview/chunk_*.jpg`, passing `output_path="<work_dir>/tmp_parts/detect_part_<k>.json"`, then merge via:
   `python .agents/skills/manga-editor/scripts/merge_panel_parts.py --mode detect --parts-dir "<work_dir>/tmp_parts" --out "<work_dir>/detections.json" --cleanup`
3. Crop raw panels (`panels/p_NNNN.png`) directly in memory from kept source pages (shaving 3–4px left/right PDF edges, auto-trimming white/black empty top/bottom gutters, splitting thick double-panel horizontal gutters, and auto-dropping `>85%` blank empty filler slivers):
   `python .agents/skills/manga-editor/scripts/crop_and_prep_16x9.py --work-dir "<work_dir>" --detections "<work_dir>/detections.json" --chapter-number <N> --series-slug "<slug>"`
4. **Helium Gatekeeper (Mode 3 Peek-Window Curate + Mode 4 Zoomed Re-Cut):**
   - Build 4x4 Peek-Window curation sheets (`--preset curate` shows each cut at full brightness inside a green border with a `+200px` dimmed ~45% peek outside all 4 edges; `story` preset stays unchanged), fan out `@panel-cutter` Mode 3 (`2–3` sheets per call) writing `<work_dir>/tmp_parts/curate_part_<k>.json`, and merge with `merge_panel_parts.py --mode curate --parts-dir "<work_dir>/tmp_parts" --out "<work_dir>/curation.json" --cleanup` (outputs both `"drops"` and `"recuts"`).
   - If `curation.json["recuts"]` is non-empty, run `recut_panels.py build-cards --work-dir "<work_dir>" --curation "<work_dir>/curation.json"` (`+350px` zoomed cards with orange old box & `0–1000` dual rulers), fan out `@panel-cutter` **Mode 4** (`4–6` cards per call) writing `<work_dir>/recuts_fixed.json` (`{"fixes": [{"panel_id": "...", "bbox": [y_min, x_min, y_max, x_max]}]}`), and apply **before** dropping/renumbering:
     `python .agents/skills/manga-editor/scripts/recut_panels.py apply-recuts --work-dir "<work_dir>" --fixes "<work_dir>/recuts_fixed.json"`
   - Finally run `apply_curation.py --work-dir "<work_dir>" --curation "<work_dir>/curation.json"` to drop flagged panels, transfer gutter texts, and renumber `p_0001..p_NNNN`.

### Step 3: Story, Storyboard & 3-Tier Memory (`@story-director`, Sequential Per-Chapter)

Run **sequentially via `@story-director` — one fresh isolated subagent per chapter (`ch_0001` -> `ch_0002` -> `ch_0003`...)** so **zero `story_sheets/` or `sync_audit/` images ever enter the main chat**:
1. Build 3x2 story sheets before (or inside) the subagent call:
   `python .agents/skills/manga-editor/scripts/build_contact_sheets.py --work-dir "<work_dir>" --preset story`
2. Spawn **one fresh `@story-director` subagent for Chapter `N`** (wait for Chapter `N` to commit memory before spawning Chapter `N+1`). Inside `@story-director`, the subagent loads:
   - Exact guides: [narration-rules.md](resources/narration-rules.md), [visual-style-guide.md](resources/visual-style-guide.md), [audio-sfx-guide.md](resources/audio-sfx-guide.md), and [audio-catalog.json](resources/audio-catalog.json).
   - 200-chapter-scalable continuity package: `series/<slug>/series_bible.json`, `series/<slug>/story_memory.md`, full summaries of the last 3 chapters (`chapters/ch_{k:04d}/summary.md` / `memory_log.jsonl`), exact **last 6 beats** of `ch_{N-1:04d}/storyboard.json` (text only), and **ONLY the last 1 story contact sheet** of `ch_{N-1:04d}` (`story_sheets/story_*.jpg`, never earlier sheets).
   - All `<work_dir>/story_sheets/story_*.jpg` and `<work_dir>/panels.json` (`gutter_text_before`/`after`) of Chapter `N`.
3. Inside `@story-director`, author `storyboard.json` + `memory_delta.json` enforcing Avni's detailed explanation voice (`b_0001` curiosity hook, sticky names within 20–30s, natural spoken Hinglish with zero bookish Hindi/calques, varied dialogue structures, warm dost reactions without over-explaining jokes, subscribe-free curiosity chapter ending, `>= 50%` Devanagari, English loanwords in Latin, zero Romanized Hindi, valid upright presets/transitions/SFX) AND **Panel-First Sync Rules (Strict)**:
   - **Panel-First Grouping:** Group panels into visual moments FIRST (`1–2` panels per beat by default; `3` panels ONLY for fast action/montage). Whenever a brief setup panel (e.g., shoe, hand, door sliver) precedes a reveal inside one beat, **require `panel_weights`** (e.g. `[0.15, 0.35, 0.50]`) so `phase5b_render_cpu.py` gives the reveal full cue-aligned screen time instead of an equal split. Zero skipped or duplicated panels.
   - **Strict Visual-Boundary Rule:** Each beat's Hindi narration must describe **ONLY** what visibly happens inside its own `panel_ids`—never narrating a reveal, object, or action sitting in the previous or next beat.
4. **Two-Step Pre-Voiceover Sync Audit Gate & Memory Commit (Inside `@story-director`):**
   - Run `validate_stage.py --stage storyboard --file "<work_dir>/storyboard.json" --panels "<work_dir>/panels.json" --sync-audit` (`PENDING_VISION_REVIEW` blocks Kaggle GPU packaging until approved).
   - Visually inspect **every** `sync_audit/sync_audit_*.jpg` sheet inside `@story-director` via `read_file` and fix any `±1` beat drift until 100% aligned.
   - Approve & commit 3-tier memory:
     ```bash
     python .agents/skills/manga-editor/scripts/validate_stage.py --stage storyboard --file "<work_dir>/storyboard.json" --panels "<work_dir>/panels.json" --approve-sync-audit
     python .agents/skills/manga-editor/scripts/validate_stage.py --stage memory_delta --file "<work_dir>/memory_delta.json"
     python .agents/skills/manga-editor/scripts/apply_memory_delta.py --series "<slug>" --delta "<work_dir>/memory_delta.json"
     ```
5. **Main-Chat Receipt:** `@story-director` returns **ONLY a compact 5-line text receipt** (`CHAPTER`, `BEATS_AND_PANELS`, `SYNC_AUDIT`, `MEMORY_DELTA`, `FILES`) to the main chat—never full JSON or images. After Chapter `N` finishes, launch a fresh `@story-director` for Chapter `N+1`.

### Steps 4–5: Parallel Cloud Voiceover, Audio Mix & Clean Render (`run_kaggle_episode.py`)

1. **One-Time Cloud Setup (0 GPU quota):**
   - Sync auth token once: `python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py sync-auth --kaggle-user "<kaggle_user>"` (private `<user>/manga-editor-kaggle-auth`).
   - Run `cache_drama3_model_cpu.py` once on Kaggle CPU (`<user>/manga-editor-drama3-cache`).
   - Sync BGM/SFX + `watermark_e.png` once: `python .agents/skills/manga-editor/scripts/prepare_kaggle_render_job.py sync-assets --kaggle-user "<kaggle_user>"` (`<user>/manga-editor-shared-assets`).
2. **Default Orchestrated Run (Recommended — Replaces Manual Polling Loops):**
   Launch `run_kaggle_episode.py` once in the background; it verifies sync-audit approvals fail-fast, persists atomic crash-safe state (`kaggle_episode_state.json`), batches voiceovers (`<= 2` concurrent Dual T4 GPUs, `80m` watchdog with auto-split on timeout), automatically picks smart `--num-chunks auto` (`1` ch -> `5` chunks, `2` ch -> `2` chunks, `>=3` ch -> `1` `MODE="all"` kernel per chapter with isolated normalized dataset slugs) across `<= 5` concurrent Kaggle CPU render slots (`-15 LUFS`, top-right `え`, **no outro baked in**), and runs `qa_video.py` non-blockingly as each `chapter_clean.mp4` completes:
   ```bash
   python .agents/skills/manga-editor/scripts/run_kaggle_episode.py --series-dir "series/<slug>" --chapters ch_0001..ch_0012 --kaggle-user "<kaggle_user>"
   ```
   Pass `--num-chunks 1..5` to override `auto`, or `--resume` after any interruption to recover in-flight GPU/CPU kernels with zero duplicate pushes (saves logs to `series/<slug>/logs/`).
   - **Rolling Watch Start (Multi-Chapter Episodes `>= 4` ch):** In multi-chapter episodes (`>= 4` chapters), launch `run_kaggle_episode.py --chapters <full-range> --watch` in the background as soon as the first 3 chapters pass Sync Audit while `@story-director` continues the remaining chapters:
     ```bash
     python .agents/skills/manga-editor/scripts/run_kaggle_episode.py --series-dir "series/<slug>" --chapters ch_0001..ch_0010 --kaggle-user "<kaggle_user>" --watch
     ```
     `--watch` computes `--num-chunks auto` from the full requested `--chapters` count (e.g. `10` ch -> `1` `MODE="all"` kernel/ch), skips already-done chapters (`chapter_clean.mp4` + passed QA), dynamically queues `vbXX` batches whenever `>= voice_batch_size` (or all remaining tail chapters) are ready (`storyboard.json` + `vision_sync_approved == true` + non-empty `panels/`), persists dynamic batches for `--resume`, and uses `--watch-timeout-min` (default `30`, ticking only when `0` GPU/CPU/QA jobs are active and unready chapters remain).
3. **Manual / Debug Fallback (`prepare_kaggle_voice_job.py` + `prepare_kaggle_render_job.py`):**
   - Single-batch manual voiceover: `prepare_kaggle_voice_job.py package --storyboards ...` (supports `--hold-seconds 300` + `enqueue` + Option A lightweight `status.json` pings), `guard` / `push`, download `outputs/ch_NNNN/{voice.wav,timeline.json,report.json}` + `outro_signoff.wav` (skip `beats/*.wav`), and `verify`.
   - Single-chapter manual render: `prepare_kaggle_render_job.py package --panel-codec webp --voice-kernel "<kaggle_user>/<voice_slug>" --num-chunks 5`, `push-dataset`, run `chunk_1_of_5.py`..`chunk_5_of_5.py` + `join_job.py` (`enableGpu=false`), save `chapter_clean.mp4`, and `verify`.

### Step 5.5: Interactive Gate, Batch Mode & Episode Assembly (`assemble_episode.py`)

- **Interactive mode (default):** After each `chapter_clean.mp4`, **pause and ask** whether to render another chapter OR assemble + package now.
- **Autonomous batch mode:** When multiple PDFs arrive up front with no-ask instructions, pipeline all chapters cleanly (`hold` GPU + CPU chunks), then assemble once at the end.
- **Assemble:** Merge any chapters (`--range 1-3 --episode 1`, `4-6 --episode 2`, or `1-6 --badge "CH 1-6"`) via lossless `-c copy` + **one** smooth `0.4s` dissolve into a blurred theme-tinted `え` Subscribe outro + female sign-off (`outro_signoff.wav`), emitting timestamps + `episodes` ledger:
  ```bash
  python .agents/skills/manga-editor/scripts/assemble_episode.py --series-dir "series/<slug>" --range 1-3 --episode 1 --out "<ep_dir>/episode_1.mp4" --outro-wav "<work_dir>/voice_out/outro_signoff.wav" --youtube-package "<ep_dir>/youtube_package.md"
  ```

### Step 6: Final QA (`@video-qa`) & YouTube Packaging

1. Run `python .agents/skills/manga-editor/scripts/qa_video.py --video "<mp4>" --timeline "<work_dir>/voice_out/timeline.json" --series-dir "series/<slug>" --out-dir "<work_dir>/qa_out"`.
2. Spawn `@video-qa` to inspect `qa_frames.jpg` and write `youtube_package.md` (3 browse-first titles, SEO description, `8–12` tags, chapter timestamps).

### Step 7: Series Thumbnail Engine (`fetch_series_art.py` + `build_thumbnail.py`)

Zero AI image generation — real manhwa art composited with Chromium (`CHROME_BIN` optional) + Pillow fallback:
- **Chapter 1:** Run `fetch_series_art.py` -> `build_thumbnail.py build-master --series-dir "series/<slug>" --panels-dir "<work_dir>/panels" --right-art "<art_dir>/right_peak.png" --easter-egg "<WORD>" --duration "<MM:SS>"`; visually inspect `thumb_ep1.jpg` and `thumb_feed_test.jpg` (`168px` dark/light preview, `1280x720 < 2 MB`).
- **Chapter 2+ / Compilations (`< 1s`):** Run `build_thumbnail.py bump-episode --series-dir "series/<slug>" --episode <N>` (or `--badge "CH 1-6"`).

## Examples

1. **Interactive Chapter-by-Chapter:** User drops `ch1.pdf` -> run Steps 0–5 -> save `ch_0001/chapter_clean.mp4` -> pause and ask whether to continue to `ch2.pdf` or assemble Episode `#1` now.
2. **Autonomous Multi-Chapter + Compilation:** User provides Chapters 1–6 with *"run all and make Ep 1, Ep 2, and CH 1-6 mega compilation"* -> pipeline voiceover with `--hold-seconds 300`, render `ch_0001..ch_0006/chapter_clean.mp4`, then run `assemble_episode.py` + `build_thumbnail.py bump-episode` for `#1`, `#2`, and `CH 1-6`.

## Limitations

- Designed strictly for static-panel manga/manhwa PDFs (no live-action footage editing).
- Uses real artwork only (never calls AI image generation models).
- Cloud Drama 3 voice synthesis requires Kaggle Dual T4 access; offline verification checks schemas, crops, thumbnails, assembly, and dry-synth/synthetic audio only.

## Troubleshooting

| Error / Symptom | Cause | Solution |
| --- | --- | --- |
| `GetKernelSessionStatus` returns `{}` | Kaggle session is `QUEUED` | Wait or pass `--cancel-existing` before `push`; never duplicate GPU jobs |
| `ffmpeg` not found on `PATH` | Missing local FFmpeg binary | Install FFmpeg or `pip install imageio-ffmpeg` |
| Hinglish validation fails | Romanized Hindi or `< 50%` Devanagari | Rewrite Hindi verbs/grammar in Devanagari; keep only loanwords in Latin |
| `bump-episode` slow or Chromium missing | Offline container without Chrome | Automatic Pillow fallback engages; pass `--no-chromium` for instant `<0.3s` badge swaps |
| `Kaggle API token missing` | Env / `~/.kaggle/access_token` unset | Helpers automatically check Antigravity `mcp_config.json` (`Bearer KGAT_...`); otherwise save token to `~/.kaggle/access_token` or set `KAGGLE_API_TOKEN` |
