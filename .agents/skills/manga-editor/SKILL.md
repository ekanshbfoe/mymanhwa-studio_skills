---
name: manga-editor
description: >-
  End-to-end production pipeline for turning manga and manhwa chapter PDFs into 16:9 Hindi/Hinglish
  YouTube explainer videos with persistent 100-chapter series memory. Use this skill whenever the user
  wants to process a manga/manhwa chapter PDF, extract and curate panels, initialize or update a
  series bible/story memory, write Hinglish Drama 3 narration and camera storyboards, or prepare
  episode audio and FFmpeg renders—even if they just drop a chapter PDF and ask to edit or recap it.
---

# Manga & Manhwa Video Editor

Turns raw manga/manhwa chapter PDFs into 16:9 Hinglish explainer videos modeled on clean blurred-backdrop storytelling (`Queen Manga` / `Recap Sage` visual polish + `UI Sky` human commentary wit), backed by a strict 3-tier memory ledger.

## Reference Blueprints & Schemas (Load On Demand)

Read these before writing storyboards, prompts, or audio/video specs:
- [visual-style-guide.md](resources/visual-style-guide.md) — 16:9 canvas (`1920x1080`, `30 fps`), camera presets, `IMPACT_CAPS`, transitions, ambient layers, and Recap Sage panel/text inclusion rules.
- [narration-rules.md](resources/narration-rules.md) — Devanagari + Latin Mixed Hinglish rules (zero Romanized Hindi), cold-open hook format, word density, and Drama 3 `[emotion, tone, pace]` cues.
- [audio-sfx-guide.md](resources/audio-sfx-guide.md) & [audio-catalog.json](resources/audio-catalog.json) — Real WAV/MP3 filenames, LUFS targets, `sidechaincompress` BGM ducking, and `lead_s` SFX pre-roll timings.

All scripts live in `scripts/`. Call any script with `--help` first when checking CLI flags; treat them as deterministic black boxes.

---

## Step 0: Initialize or Resume Series

For a **new series**, scaffold its 3-tier memory directory under `series/<slug>/`:
```bash
python .agents/skills/manga-editor/scripts/init_series.py --slug <series_slug> --title "<Series Title>"
```
For an **existing series**, verify `series/<slug>/series_bible.json`, `story_memory.md`, and `chapter_index.json` exist before running a new chapter.

---

## Step 1: PDF Unpack & Promo Filter (`extract_pdf.py` + `@panel-cutter`)

1. Unpack the chapter PDF into `pages/page_XXXX.png` and compact `<=600 px` thumbnails (`pages/thumbs/page_XXXX.jpg`):
   ```bash
   python .agents/skills/manga-editor/scripts/extract_pdf.py --pdf "<input.pdf>" --out-dir "<chapter_work_dir>"
   ```
2. Spawn disposable `@panel-cutter` subagents (6–8 thumbnails per call) in **Promo Filter Mode** on `pages/thumbs/*.jpg` to identify scanlation credits, Discord/Patreon banners, ads, and blank spacers (`{"dropped_pages": [...], "reasons": {...}}`).

---

## Step 2: Stitch, Detect, Seam-Union & Curate Raw Panels

1. Stitch kept pages (healing panels cut across PDF page breaks in `manhwa` mode, `4800 px` height / `1200 px` overlap) and build `720 px` detection previews (`chunks_preview/`):
   ```bash
   python .agents/skills/manga-editor/scripts/stitch_and_chunk.py --work-dir "<chapter_work_dir>" --mode manhwa --dropped-pages "<1,14>"
   ```
   *(Pass `--mode manga` for page-based right-to-left manga.)*
2. Fan out parallel `@panel-cutter` subagents (2–4 `chunks_preview/chunk_*.jpg` per subagent) in **Panel Detection Mode**. Each chunk returns BOTH:
   - `panels`: visual artwork + styled HUD/ornate title boxes (skipping standalone plain gutter text boxes).
   - `gutter_texts`: `[{"y_center": int, "text": "..."}]` verbatim text of every skipped gutter box.
   Merge all chunk outputs into `<chapter_work_dir>/detections.json`.
3. Run seam-aware overlap union, gutter-text deduplication/attachment, and **raw** panel cropping (`panels/p_NNNN.png` — never bake static 16:9 backdrops in Step 2):
   ```bash
   python .agents/skills/manga-editor/scripts/crop_and_prep_16x9.py --work-dir "<chapter_work_dir>" --detections "<chapter_work_dir>/detections.json" --chapter-number <N> --series-slug "<slug>"
   ```
4. Build 4×4 curation contact sheets and curate via `@panel-cutter` **Contact-Sheet Curate Mode** (2–3 sheets per subagent):
   ```bash
   python .agents/skills/manga-editor/scripts/build_contact_sheets.py --work-dir "<chapter_work_dir>" --preset curate
   ```
5. Save curation JSON (`{"drops": [...]}`) and apply it so any dropped panel's `gutter_text` transfers cleanly to the surviving neighbor before renumbering `panels/p_0001..p_NNNN.png` and validating:
   ```bash
   python .agents/skills/manga-editor/scripts/apply_curation.py --work-dir "<chapter_work_dir>" --curation "<chapter_work_dir>/curation.json"
   ```

---

## Step 3: Story, Storyboard & 3-Tier Memory (Main Chat ONLY — No Subagents!)

Run this step **directly in the main conversation** so long-horizon story voice, pacing, and character continuity stay coherent across the whole chapter:

1. **Generate 3×2 compressed story reading sheets** (`~1600 px` wide, `q=70`, ~40× lighter than raw PNGs):
   ```bash
   python .agents/skills/manga-editor/scripts/build_contact_sheets.py --work-dir "<chapter_work_dir>" --preset story
   ```
2. **Load continuity & style rules**:
   - Read `series/<slug>/series_bible.json` and `series/<slug>/story_memory.md`.
   - If `chapter_number > 1`, read `series/<slug>/chapters/ch_{N-1:04d}/summary.md`.
   - Read `<chapter_work_dir>/panels.json` (paying close attention to every `gutter_text_before` and `gutter_text_after` entry).
   - Follow `resources/narration-rules.md`, `resources/visual-style-guide.md`, `resources/audio-sfx-guide.md`, and `resources/audio-catalog.json`.
3. **Inspect & author directly**:
   - View `<chapter_work_dir>/story_sheets/story_*.jpg` with `read_file` in reading order to read every speech bubble, facial expression, and action beat.
   - Write `<chapter_work_dir>/storyboard.json` (`StoryboardDoc`):
     - Cover every panel in reading order (`1–3` panels per beat; match single vs. multi-panel camera presets).
     - Write natural Hinglish in **Devanagari + English Latin** (`>= 50%` Devanagari words, zero Romanized Hindi, numbers as Hindi words, cold-open directly into the story).
     - Use valid Drama 3 `emotion` + `voice` (`tone`, `pace`, `intensity`), presets obeying `IMPACT_CAPS`, `transition_in <= 0.30 s`, and real `sfx` tags/filenames from `audio-catalog.json`.
   - Write `<chapter_work_dir>/memory_delta.json` (`MemoryDelta`): new/updated characters, `merge_entities` when a mystery alias resolves to a real character, new world terms, 3–5 `summary_bullets`, `ending_cliffhanger`, and optional `arc_compression`.
4. **Validate & commit continuity**:
   ```bash
   python .agents/skills/manga-editor/scripts/validate_stage.py --stage storyboard --file "<chapter_work_dir>/storyboard.json"
   python .agents/skills/manga-editor/scripts/validate_stage.py --stage memory_delta --file "<chapter_work_dir>/memory_delta.json"
   python .agents/skills/manga-editor/scripts/apply_memory_delta.py --series "<slug>" --delta "<chapter_work_dir>/memory_delta.json"
   ```
   Fix any schema/Hinglish/SFX validation error immediately before moving on.
5. **Context Hygiene Rule**: Every 2–3 chapters in a multi-chapter session, right after `apply_memory_delta.py` succeeds, remind the user to run:
   `/compact Keep active series slug only; reload series_bible.json and story_memory.md for next chapter.`

---

## Step 4: Voiceover & Timing on Kaggle Dual T4 (`prepare_kaggle_voice_job.py` + Kaggle MCP)

1. Package the validated `storyboard.json` for Kaggle (`NvidiaTeslaT4`, embedding the storyboard + `audio-catalog.json` metadata into `phase5a_voiceover_job.py`):
   ```bash
   python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py package --storyboard "<chapter_work_dir>/storyboard.json" --out-dir "<chapter_work_dir>/kaggle_pkg" --kaggle-user "<kaggle_user>"
   ```
   *(Optional one-time CPU caching: push [cache_drama3_model_cpu.py](resources/kaggle_templates/cache_drama3_model_cpu.py) on CPU (`0` GPU quota) to cache `Drama-35B-A3B-v3-Q5_K.gguf` into a private Kaggle Dataset; otherwise [phase5a_voiceover.py](resources/kaggle_templates/phase5a_voiceover.py) downloads weights automatically into `/tmp`.)*
2. **Duplicate-GPU-Push Guard & Launch:** Before pushing a GPU version, check active session status (`prepare_kaggle_voice_job.py guard --kaggle-user "<kaggle_user>" --kernel-slug "<slug>"` or `push --job-dir "<chapter_work_dir>/kaggle_pkg"`). Remember `{}` from Kaggle `GetKernelSessionStatus` means **`QUEUED`** (not unstarted/failed)—**never** push a second GPU version over a `QUEUED` or `RUNNING` session unless you explicitly cancel it first (`--cancel-existing` or `DeleteKernel`), or Kaggle's 2-session batch GPU cap will lock the queue. Use `prepare_kaggle_voice_job.py push` (or raw `SaveKernel` with `machineShape="NvidiaTeslaT4"` and `datasetDataSources=["<kaggle_user>/jumbo-speechcpp-cuda75", ...]`) rather than bare MCP `save_notebook` if dataset attachments are needed. Wait cleanly until `COMPLETE`, then download `voice.wav`, `timeline.json`, `narrator_female.voice.gguf`, and `report.json` (plus `beats/*.wav`) into `<chapter_work_dir>/voice_out/`.
3. **Optional Safe Two-Way 5-Minute Hold Mode (Back-to-Back Chapters, No Tunnels):** Pass `--hold-seconds 300 --poll-seconds 30 --queue-dataset "<kaggle_user>/manga-editor-voice-queue" --status-dataset "<kaggle_user>/manga-editor-voice-status"` to `package` (requires `KAGGLE_API_TOKEN` via Kaggle Secrets or mounted token dataset on the worker). After each chapter finishes, the warm GPU writes `outputs/<ch_id>/voice.wav` + `timeline.json` and pushes two-way `status.json` updates (`picked_up` → `completed` with chapter audio/timeline → `idle_hold` → `exited`) while polling `QUEUE_DATASET_REF`. Enqueue the next chapter and read live status/pull completed chapters mid-session without stopping the GPU:
   ```bash
   python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py enqueue --storyboard "<next_ch>/storyboard.json" --queue-dataset "<kaggle_user>/manga-editor-voice-queue"
   python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py status --status-dataset "<kaggle_user>/manga-editor-voice-status" --pull-dir "<series_work_dir>/voice_pulled"
   ```
4. Verify downloaded outputs and validate `TimelineDoc` (`lead_s` SFX pre-roll, `>= 1.5s` beat slots, WAV duration sync):
   ```bash
   python .agents/skills/manga-editor/scripts/prepare_kaggle_voice_job.py verify --out-dir "<chapter_work_dir>/voice_out" --storyboard "<chapter_work_dir>/storyboard.json"
   ```

## Step 5: Audio Mixing & CPU 1080p Render (`prepare_kaggle_render_job.py` + Kaggle CPU Fan-Out)

1. Package raw `panels/p_NNNN.png`, `panels.json`, `storyboard.json`, `timeline.json`, `voice.wav`, and `shared_assets/` into `job.tar` + parallel CPU scripts (`CHUNK_INDEX` `1..N`, `NUM_CHUNKS <= 5`, `0` GPU quota):
   ```bash
   python .agents/skills/manga-editor/scripts/prepare_kaggle_render_job.py package --panels-manifest "<chapter_work_dir>/panels.json" --storyboard "<chapter_work_dir>/storyboard.json" --timeline "<chapter_work_dir>/voice_out/timeline.json" --voice-wav "<chapter_work_dir>/voice_out/voice.wav" --out-dir "<chapter_work_dir>/render_pkg" --kaggle-user "<kaggle_user>" --num-chunks 5
   ```
2. Upload `<chapter_work_dir>/render_pkg/dataset/job.tar` to private Kaggle Dataset `<kaggle_user>/manga-editor-render-job`, then fan out **up to 5 concurrent Kaggle CPU kernels** (`enableGpu=false`, attaching `<kaggle_user>/manga-editor-render-job`) running `chunk_1_of_5.py` … `chunk_5_of_5.py` (each using all 4 CPU cores via `ProcessPoolExecutor`).
3. Run `join_job.py` on Kaggle CPU (attaching the render dataset + the 5 completed chunk kernels via `kernelDataSources`) to run [phase5b_render_cpu.py](resources/kaggle_templates/phase5b_render_cpu.py) audio mastering (`-3.0 dB` vocal EQ pocket at `1–3 kHz`, `sidechaincompress` ducking, `lead_s` SFX triggers, 2-pass `-15 LUFS / -1 dBTP` `loudnorm`), lossless `-c:v copy` concat, and AAC mux into `final.mp4`.
4. Download `final.mp4` into `<chapter_work_dir>/render_out/final.mp4` and verify resolution (`1920x1080 @ 30fps`), timeline duration sync, and integrated LUFS:
   ```bash
   python .agents/skills/manga-editor/scripts/prepare_kaggle_render_job.py verify --video "<chapter_work_dir>/render_out/final.mp4" --timeline "<chapter_work_dir>/voice_out/timeline.json"
   ```

## Step 6: Final QA (`@video-qa`) & YouTube Packaging

1. Run deterministic video/audio/frame/memory QA on the rendered `final.mp4`:
   ```bash
   python .agents/skills/manga-editor/scripts/qa_video.py --video "<chapter_work_dir>/render_out/final.mp4" --timeline "<chapter_work_dir>/voice_out/timeline.json" --series-dir "series/<slug>" --out-dir "<chapter_work_dir>/qa_out"
   ```
   Confirms `1920x1080 @ 30fps`, duration diff `<= 0.25s`, valid audio loudness, 6 non-black sample frames (`qa_frames.jpg`), and **Memory Gate** (`series_bible.json`, `story_memory.md`, `chapters/ch_NNNN/summary.md`, and `memory_log.jsonl` `delta_sha256`).
2. Spawn `@video-qa` to inspect `<chapter_work_dir>/qa_out/qa_frames.jpg`, verify `qa_report.json` (`"status": "PASS"`), read [youtube-packaging-guide.md](resources/youtube-packaging-guide.md), and generate `<chapter_work_dir>/youtube_package.md` (3 browse-first title options, SEO description, and `8–12` tags grounded in `ch_NNNN/summary.md` + `series_bible.json`).

## Step 7: Series Thumbnail Engine (`fetch_series_art.py` + `build_thumbnail.py`, Zero AI Generation)

Every thumbnail uses **real manhwa artwork** composited locally with Pillow + headless Chromium (with Pillow fallback)—never AI image generation models. See [thumbnail-design-guide.md](resources/thumbnail-design-guide.md).

- **Chapter 1 (Create & Lock Master Series Style):**
  1. Fetch high-res Right-side peak/cover art via 3-tier lookup (AniList/Fandom -> web cover art `>= 800px` -> local climax panel, honoring manual `series/<slug>/thumbnail_master/assets/right_peak.png`):
     ```bash
     python .agents/skills/manga-editor/scripts/fetch_series_art.py --title "<Series Title>" --series-dir "series/<slug>" --panels-dir "<chapter_work_dir>/panels" --out-dir "<chapter_work_dir>/thumb_art"
     ```
  2. Build and lock `series/<slug>/thumbnail_master/master_spec.json`, `thumbnail_theme` (`primary`, `accent`, `glow`) in `series_bible.json`, `thumb_ep1.jpg` (`1280x720`, `< 2 MB`), `thumb_feed_test.jpg` (`168px` mobile dark/light preview), and `thumb_gate_report.json`:
     ```bash
     python .agents/skills/manga-editor/scripts/build_thumbnail.py build-master --series-dir "series/<slug>" --panels-dir "<chapter_work_dir>/panels" --right-art "<chapter_work_dir>/thumb_art/right_peak.png" --easter-egg "<1-WORD-ENDGAME-HINT>" --duration "<MM:SS>"
     ```
  3. Visually inspect `thumb_ep1.jpg` and `thumb_feed_test.jpg` via `@video-qa` before upload.
- **Chapter 2+ (Instant `< 1s` Episode Bump):**
  ```bash
  python .agents/skills/manga-editor/scripts/build_thumbnail.py bump-episode --series-dir "series/<slug>" --episode <N>
  ```
  Reuses the locked master composition and swaps **only** `#N` (`#2`, `#3`, ..., `#104`) while running the `1280x720` `< 2 MB` Quality Gate.
