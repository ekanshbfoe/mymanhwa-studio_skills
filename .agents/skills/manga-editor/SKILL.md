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

## Step 4 (Phase 5 Placeholder): Kaggle Dual T4 Voice Synthesis & FFmpeg Video Assembly

- *To be implemented in Phase 5:* Push/run Kaggle Dual T4 Drama 3 TTS notebook (generating per-beat WAVs with `atempo=1.10` pause tightening), build `timeline.json` (`TimelineDoc`, enforcing `lead_s` SFX pre-roll and `duration >= audio_duration + 0.12s`), validate via `validate_stage.py --stage timeline`, and assemble the `1920x1080 @ 30 fps` Queen Manga video in CPU FFmpeg with dynamic blurred backdrops, camera motion, ambient layer, BGM sidechain ducking, and `-14 LUFS` master normalization.

## Step 5 (Phase 6 Placeholder): Final Video QA (`@video-qa`)

- *To be implemented in Phase 6:* Spawn `@video-qa` to spot-check rendered keyframes, pacing, subtitle-free framing, and audio/BGM balance before final delivery.
