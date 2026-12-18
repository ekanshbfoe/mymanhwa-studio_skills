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
| `crop_and_prep_16x9.py` | Crop directly from source pages, seam-union & validate | `--work-dir --detections --chapter-number --series-slug` |
| `build_contact_sheets.py` | Build 4x4 curate / 3x2 story sheets | `--work-dir --preset [curate\|story]` |
| `apply_curation.py` | Transfer gutter text & renumber panels | `--work-dir --curation` |
| `validate_stage.py` | Validate stage JSONs & 2-step Pre-Voiceover Sync Audit | `--stage --file [--panels] [--sync-audit\|--approve-sync-audit]` |
| `apply_memory_delta.py` | Update `series_bible.json` & 3-tier memory | `--series --delta` |
| `prepare_kaggle_voice_job.py` | Package/guard/push/enqueue/auth/verify Phase 5A TTS | `[package\|guard\|push\|enqueue\|status\|sync-auth\|verify]` |
| `prepare_kaggle_render_job.py` | Sync shared assets + package lossless WebP CPU render + verify MP4 | `[sync-assets\|package\|verify]` |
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
2. Spawn `@panel-cutter` subagents (`12–16` compact `<=600px` thumbs per call) in **Promo Filter Mode** on `pages/thumbs/*.jpg` to drop scanlation credits, Discord banners, and blank spacers.

### Step 2: Stitch, Detect, Seam-Union & Curate Panels

1. Stitch kept pages (`manhwa` heals page breaks and snaps chunk boundaries to clean uniform horizontal gutters; `--mode manga` for RTL), automatically skip `>98.5%` blank spacer chunks with zero text/art, and write `chunks_preview/*.jpg` + `chunks_meta.json` (pass `--keep-full-chunks` only for debugging):
   `python .agents/skills/manga-editor/scripts/stitch_and_chunk.py --work-dir "<work_dir>" --mode manhwa --dropped-pages "<1,14>"`
2. Fan out `@panel-cutter` in **Panel Detection Mode** (`5–6` `720px` preview chunks per subagent; never exceeding `6–8` dense chunks per call) on `chunks_preview/chunk_*.jpg` returning `panels` + verbatim `gutter_texts`; merge into `detections.json`.
3. Crop raw panels (`panels/p_NNNN.png`) directly in memory from kept source pages (shaving 3–4px left/right PDF edges, auto-trimming white/black empty top/bottom gutters, splitting thick double-panel horizontal gutters, and auto-dropping `>85%` blank empty filler slivers):
   `python .agents/skills/manga-editor/scripts/crop_and_prep_16x9.py --work-dir "<work_dir>" --detections "<work_dir>/detections.json" --chapter-number <N> --series-slug "<slug>"`
4. Build 4x4 curation sheets (`--preset curate`), curate via `@panel-cutter`, save `curation.json`, and run `apply_curation.py --work-dir "<work_dir>" --curation "<work_dir>/curation.json"`.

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

### Step 4: Cloud Dual T4 Voiceover (`prepare_kaggle_voice_job.py`)

1. **One-Time Cloud Auth & Model Cache (0 GPU quota):** Sync local `~/.kaggle/access_token` once to private `<user>/manga-editor-kaggle-auth` via `prepare_kaggle_voice_job.py sync-auth --kaggle-user "<kaggle_user>"` (checked at `/kaggle/input/manga-editor-kaggle-auth/access_token` before Kaggle Secrets), and run `cache_drama3_model_cpu.py` on Kaggle CPU to pack `Drama-35B-A3B-v3-Q5_K.gguf` + `narrator_female.voice.gguf` + `outro_signoff.wav` into `<user>/manga-editor-drama3-cache`.
2. **Batch Multi-Chapter Push or Enqueue:** When 2+ storyboards are ready up front, pass `--storyboards ch0.json ch1.json ...` to load Drama 3 + `narrator_female.voice.gguf` ONCE in a single Dual T4 session writing every chapter to `/kaggle/working/outputs/ch_NNNN/`:
   `python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py package --storyboards "<ch0>/storyboard.json" "<ch1>/storyboard.json" --out-dir "<work_dir>/kaggle_pkg" --kaggle-user "<kaggle_user>" --hold-seconds 300 --queue-dataset "<kaggle_user>/manga-editor-voice-queue" --status-dataset "<kaggle_user>/manga-editor-voice-status"`
   If a warm GPU session is already active in its 5-min hold, push only the new chapter with `prepare_kaggle_voice_job.py enqueue` (`Option A` status pings upload only lightweight `status.json` + `timeline.json` + `report.json`—never `.wav` files; finished `voice.wav` + `timeline.json` stay in `/kaggle/working/outputs/ch_NNNN/` for direct cloud-to-cloud handoff).
3. Run `prepare_kaggle_voice_job.py guard` / `push` (`{}` from `GetKernelSessionStatus` = `QUEUED` — never push duplicate GPU jobs). Download `timeline.json`, `outro_signoff.wav`, and `report.json` (plus optional `voice.wav`; always skip `beats/*.wav`) into `<work_dir>/voice_out/` and run `verify`.

### Step 5: Audio Mix & Clean Chapter Render (`prepare_kaggle_render_job.py`)

1. One-time shared assets cache (0 GPU quota): `python .agents/skills/manga-editor/scripts/prepare_kaggle_render_job.py sync-assets --kaggle-user "<kaggle_user>"` uploads `shared_assets/{bgm,sfx}` + [watermark_e.png](resources/assets/watermark_e.png) to `<user>/manga-editor-shared-assets`.
2. Package lossless WebP panels (`--panel-codec webp`) + storyboard with **cloud-to-cloud** voice/shared-asset handoff (`--voice-kernel <user>/<voice_slug>` + `<user>/manga-editor-shared-assets`, omitting `voice.wav` and `shared_assets/` from `job.tar`):
   `python .agents/skills/manga-editor/scripts/prepare_kaggle_render_job.py package --panels-manifest "<work_dir>/panels.json" --storyboard "<work_dir>/storyboard.json" --timeline "<work_dir>/voice_out/timeline.json" --voice-kernel "<kaggle_user>/<voice_slug>" --out-dir "<work_dir>/render_pkg" --kaggle-user "<kaggle_user>" --num-chunks 5`
3. Fan out `chunk_1_of_5.py`..`chunk_5_of_5.py` on Kaggle CPU (`enableGpu=false`), then run `join_job.py` (`phase5b_render_cpu.py`: `-15 LUFS` audio master, top-right `え` watermark, **no outro baked in**).
4. Save to `series/<slug>/chapters/ch_NNNN/chapter_clean.mp4` and run `prepare_kaggle_render_job.py verify --video ... --timeline ...`.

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
