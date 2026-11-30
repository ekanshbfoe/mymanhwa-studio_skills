# Manhwa Series Thumbnail Design Guide

> **Hard Rule — ZERO AI Image Generation Models:** Every thumbnail uses **real manhwa artwork** composited locally with **Pillow + headless Chromium** (with automatic Pillow fallback). Never call image-generation models or fabricate characters.

## 1. Core Layout Grammar: "Before / Underdog -> After / Peak Form"

Keep one unmistakable channel grammar across every series (no channel logo needed):

1. **Left Half (Before / Underdog):** Real Chapter 1 panel from `panels/` (auto-trimmed of white gutters, tight face/expression crop, cooler/desaturated shadow grade so it feels tense and vulnerable).
2. **Right Half (After / Peak Form):** Clean high-res official cover, Fandom Wiki key art, or climax/awakening art from `fetch_series_art.py` (boosted contrast, vivid rim glow, warmer/sharper highlight grade).
3. **Center Seam (Channel Signature):** Sharp angled glowing diagonal divider (`~6°–8°`) tinted in the series' adaptive theme palette (`primary`, `accent`, `glow`).
4. **Top-Left Episode Badge:** Crisp `#1` (then `#2`, `#3`, ..., `#104` via `bump-episode`) in high-contrast condensed type with dark backing pill and accent border.
5. **1 Punchy Foreshadowing Easter Egg:** A single short word or label (`DRAGONSLAYER`, `MONSTER`, `MONARCH`, `GOD`, `LEVEL 999+`) with a clean directional pointer/glow aimed toward the Right peak silhouette—hinting at the MC's endgame without spoiling how.

## 2. Attention Order & Safe Zones

- **Primary read:** Split face/action contrast (`Underdog Left` vs. `Peak Form Right`).
- **Secondary read:** Top-left `#N` badge + 1–2 word Easter-egg foreshadowing hook.
- **Duration pill safe zone:** Keep all text, badges, and Easter-egg labels **out of the bottom-right 16% x 16% corner** (`x >= 1075, y >= 605` on `1280x720`), where YouTube overlays the video length pill.
- **No clutter:** Never repeat the full YouTube title inside the thumbnail; keep the overlay ultra-short (`#N` + `1` Easter-egg word) so title + image complete each other.

## 3. Adaptive Per-Series Theme Colors

Store `thumbnail_theme` (`primary`, `accent`, `glow`) inside `series/<slug>/series_bible.json` so every episode of a series shares one coherent mood while different series stay visually distinct in the subscriber feed:

| Mood / Archetype | Primary | Accent | Glow | Example |
| --- | --- | --- | --- | --- |
| Frost-Steel / Dragon | `#0F1B2E` | `#38BDF8` | `#E11D48` | *A Dragonslayer's Peerless Regression* |
| Shadow / Necromancer | `#140B29` | `#A855F7` | `#22D3EE` | Shadow-monarch / dungeon hunters |
| Crimson / Murim | `#220A0E` | `#F97316` | `#FACC15` | Martial-arts / blood-sect series |
| Emerald / System | `#081C18` | `#10B981` | `#A3E635` | System / academy / slice-of-life builds |
| Sakura / Romcom | `#1E1024` | `#F472B6` | `#FB7185` | Office romcom / campus crush secrets |
| Noir / Thriller | `#0B0F17` | `#EAB308` | `#EF4444` | Mystery / psychological thriller |

## 4. Typesetting (`typeset`), 168px Feed Test (`feed`), & Quality Gate (`gate`)

1. **Razor-Sharp Typography (`typeset`):** Composite the badge, Easter-egg label, and directional pointer as HTML/CSS over the merged split art and screenshot via headless Chromium at exact `1280x720` (`--force-device-scale-factor=1`), measuring exact bounding boxes from the DOM. Fall back to Pillow `ImageDraw` automatically when Chromium is unavailable.
2. **168px Mobile Feed Test (`feed`):** Generate `thumb_feed_test.jpg` showing the candidate thumbnail at `400px` mobile width, `295px` desktop grid, and **`168px` sidebar/small-mobile width** in both **dark** and **light** YouTube themes with a simulated duration pill (`MM:SS`). Visually inspect before publishing: the `#N` badge, Easter-egg word, and split contrast must still read effortlessly at `168px`.
3. **Quality Gate (`gate`):** Every exported thumbnail (`thumb_epN.jpg`) must pass deterministic checks:
   - Exact `1280x720` (16:9) JPEG `< 2,000,000` bytes (`< 2 MB`).
   - Clear overlay safe zone (no text box intersecting the bottom-right duration zone).
   - Contrast ratio `>= 4.5:1` over actual background pixels at phone scale.
   - Squint tonal spread `>= 0.15`, focal weight `>= 0.25`, and feed-size edge density `<= 0.30`.

## 5. Episode 1 Lock vs. Episode 2+ One-Second Bump

- **Chapter 1 (`build-master`):** Run `fetch_series_art.py`, select the strongest Chapter 1 underdog panel, build and lock `series/<slug>/thumbnail_master/master_spec.json` + clean no-badge base canvas (`master_base.png`), persist `thumbnail_theme` & `thumbnail_master` into `series_bible.json`, and output `thumb_ep1.jpg` + `thumb_feed_test.jpg`.
- **Chapter 2+ (`bump-episode`):** Reuse the locked `master_spec.json` + `master_base.png` and swap **only** the top-left badge (`#2`, `#3`, ..., `#104`) in under 1 second—unless the user explicitly requests a new arc master.
