# Visual Style Guide — 16:9 Manhwa & Manga Explainer Spec

This blueprint merges the visual polish of our priority YouTube references with the battle-tested motion, framing, and safety invariants ported from `Project_Jumbo`.

---

## 1. Reference Creator Audit (Ranked by Priority)

| Priority | Channel / Video | 16:9 Framing | Motion & Multi-Panel | Transitions & Ambient | Bubbles, Subtitles & Branding |
|---|---|---|---|---|---|
| **#1 (Primary Target)** | **Queen Manga** (`@QueenManga-s7u`) — e.g. `x4cAySxoNm4` (10h13m), `q1hVo0KgidE` (7h06m) | Centered vertical/square panel with crisp comic borders/gutters over a **blurred, darkened duplicate-panel backdrop** | Single panel at a time; slow, steady Ken Burns push/pan; calm beats stay calm | Hard cuts and short smooth dissolves; **subtle drifting white dust particles** + soft dark vignette | Original English bubbles & Korean/JP SFX **kept intact**; **no burned-in subtitles**; clean frame (no watermark/intro card) |
| **#2 (Secondary)** | **Recap Sage Hindi** (`-WvA5a9AtP8`, 8h52m) | Centered panel over blurred/darkened pillarbox sidebars; thin gutter edges | Single panel, gentle zoom/pan matched to tight action descriptions | Clean cuts/dissolves; light ambient particle depth on action scenes | Minimal/cropped bubbles; no burned-in subtitles; small bottom-right Subscribe icon |
| **#3 (Secondary)** | **Manga oi** (`wYzslgizL2o`, 3h04m) | **Full-screen tight crop/zoom** onto single panels, faces, or even a standalone speech bubble over black | Single-focus crop with slow drift/zoom | Hard cuts & smooth pans | Original English bubbles kept intact (even full-screened for hooks); no subtitles; no watermark |
| **#4 (Selective)** | **Manga2Listen** (`JtzrKMnXr6U`, 2h48m) | Wide ~95% frame crop with dark edges | Single panel + **directional whip/motion-blur** energy on fast beats | Whip-blur slides; heavy retro VHS (`PLAY` OSD, CRT scanlines, RGB chromatic aberration) — *we skip the VHS filter* | **Erases bubble text** (leaves blank white bubbles) — *we avoid this*; burned-in watermark |
| **#5 (Selective)** | **NTC Anime Explain** (`p8lmhBH0Wuc`, 44m52s) | Textured light-gray/paper 16:9 backdrop with **floating drop-shadowed cards** layered in depth | Layered horizontal/vertical cards with soft drop shadows | Smooth card slides & layered opacity | Original bubbles kept intact; no subtitles; ~1 min live talking-head intro (*we skip live cam*) |
| **#6 (Script/Energy)** | **UI Sky** (`nC514An28uU`, 11m46s) | Vertical/square panels over blurred/darkened sidebars (plus custom meme intro composites) | **Aggressive face/expression zooms, dutch tilts**, rain streaks, blood/speed-line energy | Punchy fast cuts synced to comedic/action beats | Tight crops on faces/reactions; no burned-in subtitles; human commentary energy |

### Merged Aesthetic Decision
- **Visual Baseline = #1 Queen Manga + #2 Recap Sage Hindi** (one upright panel at a time over blurred, darkened pillarbox sidebars, intact speech bubbles, no burned-in subtitles, subtle dust/vignette, cold-open straight into the story).
- **Selective Upgrades from #3, #4, #6**:
  - Use **tight face/bubble focus zooms** (#3 / #6) for hooks, emotional reactions, and cliffhangers—subject to `MAX_UPSCALE = 2.0`.
  - Keep **all framing strictly upright (`0°`)**—even on 2–3 panel beats, sequence panels cleanly one upright full-height panel at a time using standard upright camera presets (`hold`, `zoom`, `pan`, `shake`, `action_tilt` punch, `kinetic_jitter`, `panoramic_fade`, `hud_popup`) instead of complex split-screen/tilted/floating collages.
  - **Explicitly Excluded**: Complex split-screen/floating collages, diagonal tilts (`angle != 0`), retro VHS overlays / RGB chromatic aberration (#4), blanked-out empty white speech bubbles (#4), burned-in word-by-word subtitles, and live talking-head intros (#5).

---

## 2. Canvas & Framing Rules (`1920x1080`, `30 fps`) — Applied at Video Assembly (Step 6)

> **Pipeline Boundary:** Step 2 (`crop_and_prep_16x9.py`) outputs **clean, tightly cropped raw panels ONLY** (`panels/p_NNNN.png`). Do **not** bake `1920×1080` blurred backdrops into static panel PNGs in Step 2—blurred backdrops, drop shadows, radial vignettes, and continuous ambient layers are rendered dynamically in **Step 6 (Video Assembly)** so camera pans and zooms operate directly on raw panel pixels.

Ported from `Project_Jumbo` (`episode.ts`, `backdrop.py`, `framing.ts`):

- **Output Canvas**: `1920 × 1080` (16:9), `30 fps`, base background `#0b0b10` (near-black obsidian).
- **Blurred Pillar-Box Backdrop**:
  - Scale the beat's primary panel image to **120% cover** (`2304 × 1296` bounding box) behind the foreground panel.
  - Pre-render optimization (for fast FFmpeg compositing): downscale to `480 px` width first, apply Gaussian blur scaled proportionally to **`40–44 px` at 1080p**, then apply **`brightness = 0.52`** and **`saturation = 1.12`** (balanced color-harmonized pillarbox matching `-WvA5a9AtP8`).
- **Clean Upright Full-Height Framing (`visual-clean-v2`):**
  - Keep panels **strictly upright (`0°`)**—zero tilted cards or rotated impact angles.
  - Fit upright panels **flush full-height (`1080 px`, `0%` top/bottom padding)** centered horizontally with a subtle crisp edge shadow over the blurred backdrop (capped at `MAX_UPSCALE = 2.0`). Multi-panel storyboard beats (`panel_ids.length` = `2` or `3`) use standard upright camera presets and sequence their panels cleanly one upright full-height panel at a time rather than tilted/sliding collages.
  - **Render-Time White-Gutter Overhang Trim:** Before compositing, auto-trim overhanging white top/bottom gutter strips (e.g. bubbles dangling outside the drawn panel border) while keeping raw `panels/` PNGs untouched.
  - **Overscan Cap (`OVERSCAN = 0.02`)** and **`MAX_UPSCALE = 2.0`** remain enforced.
- **Speech Bubbles & Watermark**:
  - Keep original English speech bubbles and stylized SFX intact (`hide_bubbles = false` by default).
  - Keep the frame clean (no intrusive Subscribe stickers). If a channel watermark is enabled, restrict it to bottom-right text at low opacity (`0.35–0.55`).

---

## 3. Timing & Synchronization Invariant ("Panel Waits for Audio")

Ported from `drama3.py` & `episode.ts` (`buildEpisodeSpec`):
- **Audio drives visual duration** — never time-stretch narration to fit a preset panel timer.
- `beat_duration = ceil_to_frame(max(min_beat, audio_duration + post_padding + next_transition_overlap))`
  - `min_beat = 1.5 s`
  - `post_padding = 0.12 s` (120 ms breath after voice ends)
  - `max_transition = 0.30 s` (keep recap pacing snappy)
- **No Voice Overlap**: A transition into beat `N+1` starts after beat `N`'s narration clip finishes (`beat[N].duration - transition_in[N+1].duration >= beat[N].audio_duration`).
- **Multi-Panel Beat Timing (`panel_weights`)**: When a beat groups `2–3` panels (`1–2` default; `3` only for fast action/montage), optional positive `panel_weights` allocate uneven share of `beat_duration` (normalized to `1.0`, minimum `0.05` per panel) so brief setup shots yield promptly to reveal panels instead of using a blind equal `1/N` split.

---

## 4. Camera Presets & Motion Caps

Every panel is **never dead frozen**—even `hold` applies a `3%/s` gentle push-in (`HOLD_PUSH_PER_SECOND = 0.03`). All impact presets obey `Project_Jumbo`'s `IMPACT_CAPS` (proven in video test 2 so hits read as hits rather than chaotic shaking).

### A. Standard Upright Camera Presets (`panel_ids.length` = 1, 2, or 3)

| Preset | Parameters (with defaults) | When to Use | FFmpeg Implementation Strategy |
|---|---|---|---|
| `hold` | `{}` | Quiet exposition, dialogue-heavy beats | `zoompan` / `scale+crop` gentle `1.0 → 1.0 + 0.03 * dur` push-in (capped by `MAX_UPSCALE`) |
| `zoom` | `from` (`1.0`), `to` (`1.15`), `focus` (`[0.5, 0.5]`) | Push in on faces/clues (`to > from`) or pull out for reveals (`to < from`) | Smooth cubic-eased `scale` + `crop` anchored at `(focus_x, focus_y)` |
| `pan` | `direction` (`left\|right\|up\|down`), `distance` (`0.08`, max `0.5`) | Tall webtoon strips, wide establishing shots | Sine-eased `x(t)` or `y(t)` slide at slight base zoom (`1 + distance/2`) |
| `shake` | `intensity` (`<= 10 px` @1080p), `frequency` (`<= 12 Hz`) | Rumbling, aura pressure, sustained tension | Seeded sinusoidal/noise `x, y` offset (±10 px) + tiny `1.03` scale |
| `action_tilt` | `angle` (`0°` upright enforced at render), `punch` (`1.0..1.10` capped) | Sudden hits, weapon draws, dramatic reveals | Fast spring-like ease-out upright scale punch (`1.06 → 1.01`, `0°` rotation) |
| `kinetic_jitter` | `intensity` (`<= 14 px`), `decay` (`<= 0.35`) | Sharp impacts, shock moments, screams | Exponentially decaying `x, y` jitter (`intensity * decay^t`) + quick scale pop (`1.05 → 1.01`) |
| `panoramic_fade` | `direction`, `fade` (`0.2`, max `0.5`) | Time skips, flashbacks, location shifts | Wide `0.12` pan + fade-in/out alpha envelope over `fade * duration` |
| `hud_popup` | `text` (`1-120 chars`), `position` (`top\|center\|bottom`), `accent` (`#3ad6ff`) | System windows, stat boosts, quest alerts | Subtle `1.0 → 1.05` panel zoom + glowing game-UI overlay |

### B. Multi-Panel Beats & Legacy Presets

- **Default for Multi-Panel Beats (`2–3` panels):** Use standard upright presets (`hold`, `zoom`, `pan`, `shake`, `action_tilt`, `kinetic_jitter`, `panoramic_fade`, `hud_popup`). `phase5b_render_cpu.py` sequences all panels in the beat cleanly one upright full-height panel at a time over the blurred backdrop.
- **Backward Compatibility:** Older storyboards that still contain `split_screen`, `floating_panels`, or `horizontal_slices` remain schema-valid when paired with `2–3` panels and render sequentially upright at `0°` without complex split-screen/floating collages.

---

## 5. Transitions & Continuous Ambient Layer

- **Allowed Transitions (`transition_in`)**:
  - `cut` (`0 s`) — default (`~70%+` of beats) for snappy anime/manhwa recap rhythm.
  - `fade` (`0.25–0.30 s`) — scene shifts, flashbacks, emotional pauses.
  - `slide` (`0.20–0.30 s`, directional) — fast momentum shifts, chases, whip-style energy (inspired by #4 without heavy blur artifacts).
  - `wipe` (`0.25–0.30 s`) — chapter/location dividers or dramatic reveals.
- **Continuous Ambient Layer**:
  - Rendered **across the episode clock** (not reset per beat!) so particles never jump at cuts.
  - Presets:
    - `dust` (**default**, Queen Manga style): sparse, soft-alpha warm/white motes drifting diagonally at low speed (`opacity 0.15–0.35`).
    - `smoke`: soft drifting low-contrast mist for dark/horror/dungeon arcs.
    - `city_bokeh`: warm out-of-focus bokeh circles for modern/slice-of-life/urban chapters.
    - `rain`: optional fast diagonal streaks (`#6 UI Sky` style) reserved strictly for rainy/grim fight scenes.
    - `none`: clean backdrop when artwork is already dense.
  - Always add a subtle **radial edge vignette** (`~15–20%` corner darkening) so the centered panel pops cleanly off the blurred sidebars.

---

## 6. Panel & Text Inclusion Rules (Audited from Recap Sage Hindi `-WvA5a9AtP8` + Queen Manga)

Visual audit of `https://youtu.be/-WvA5a9AtP8` (`0:35`, `0:52`, `1:15`, `5:00`, `15:30`, `49:45`, `1:42:30`) established these strict panel-selection rules for Step 2 (`@panel-cutter`):

1. **Skip Standalone Plain Gutter Text Boxes**:
   - Never extract plain white/black narration or dialogue text boxes floating alone in blank gutters (e.g., *"SOMEONE ONCE SAID THIS."*, *"THOSE WHO ARE WEAK"*) as their own panels—our Hinglish narration already tells that story line.
   - If a speech/narration box sits inside or tightly attached to an artwork panel, keep it **inside that artwork panel's single bounding box** (never split it off).
2. **Keep Styled System/HUD Windows & Ornate Lore/Title Cards**:
   - Game-style RPG System status screens, skill popups, and ornate/decorated narration or chapter title cards (`0:52` Vermouth lore card, status windows) **are** kept as their own panel.
3. **Keep Artwork Speech Bubbles & SFX Intact**:
   - Never blur, paint over, or erase speech bubbles or Korean/Japanese SFX sitting inside artwork panels. Tight framing or vertical camera panning in Step 6 may naturally crop margin bubbles, which is fine.
4. **Keep Tall Vertical Splash Panels Unbroken**:
   - Never slice one continuous vertical splash/scenery/action panel into multiple horizontal fragments. Keep it as **one tall raw panel** so Step 6 can traverse it smoothly with `pan` (`up` / `down`) over the blurred `16:9` backdrop.
