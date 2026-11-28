# Audio, BGM Mixing & SFX Cue Guide

This specification combines our reference channel pacing (`#1`–`#6`), `Project_Jumbo`'s mastered audio QC (`library.json`), and an exact inventory of every real audio file currently inside `shared_assets/`.

---

## 1. Mixing & Loudness Targets (YouTube 16:9 Standard)

All assets in `shared_assets/sfx/jumbo-sfx-library/` are mastered to **`48 kHz`, stereo, 16-bit PCM**, normalized around **`-18 LUFS`** (true peak `<= -1.0 dBTP`). Our single current BGM track (`hybrid_trap_s1003.mp3`) measures **`-16.06 LUFS`**, **`-1.16 dBTP`**, `LRA 1.80 LU` at `48 kHz` stereo.

| Bus | Target Level / Integrated Loudness | Mixing & Ducking Rule |
|---|---|---|
| **Final Master Output** | **`-14.0 LUFS`** integrated, **`-1.0 dBTP`** true peak ceiling | Use 2-pass `loudnorm` or `alimiter` on final mux so YouTube does not attenuate unevenly |
| **Narration Voice (Lead)** | **`-15.0` to `-14.0 LUFS`** (dominant foreground) | Female narrator lead; high-pass at `80 Hz`; keep centered (mono/dual-mono) |
| **BGM (Background Music)** | **`-30` to `-34 LUFS`** under active speech (**`-16` to `-20 dB`** below voice); **`-22 LUFS`** during silent gaps `>= 0.8 s` | Carve a gentle **vocal EQ pocket (`-2.5` to `-3.5 dB` bell around `1–3 kHz`, `Q ≈ 1.0`)** out of BGM + apply `sidechaincompress` keyed by voice (`ratio=4`, `threshold=-28 dB`, `attack=40 ms`, `release=350 ms`) so the female narrator stays crystal-clear |
| **SFX (Tiers from `library.json`)** | Relative gain offsets applied over the `-18 LUFS` base (`tiers_db`):<br>• `soft`: **`-6 dB`** (effective `~ -24 LUFS`)<br>• `medium`: **`-3 dB`** (effective `~ -21 LUFS`)<br>• `loud`: **`0 dB`** (effective `~ -18 LUFS`) | Never let SFX mask consonants during key plot lines; trigger risers/whooshes using `lead_s` so the peak lands **on the visual cut** |

### Special SFX Mastering Rules (`library.json` QC Notes)
- **`lead_s` Pre-Roll**: `whoosh` (`01_whoosh.wav`, `lead_s: 0.72 s`) and `riser` (`08_riser.wav`, `lead_s: 1.82 s`) start **before** their target beat's cut so their energy peak hits right as the new panel appears. All impact/hit SFX (`lead_s: 0.0 s`) start at `t = 0` on the beat cut (or synced to action frame).
- **`tail` Echo**: `01_whoosh.wav` and `08_riser.wav` are flagged `"tail": true` — add a light short stereo delay/reverb tail (`~250–350 ms`) in FFmpeg (`aecho`) if cutting abruptly so they dissolve smoothly into the next beat.
- **`phone_layer` for Sub-Bass**: `09_heartbeat.wav` is flagged `"phone_layer": true` — optionally blend a copy ring-modulated at `220 Hz` with `+10 dB` boost in the `200 Hz–2 kHz` band so the thump translates clearly on smartphone speakers.

---

## 2. Beat-to-Beat SFX Cue Mapping (Editorial Restraint + Real Filenames)

> **Core Editorial Rule — SFX Restraint:** Default every beat to **`sfx: []`**. Calm stretches, dialogue exchanges, and ordinary pans stay quiet so the narrator's voice and BGM carry the pacing. Save SFX **only for moments that truly earn them** (~**15–25% of beats**): major reveals/cliffhangers, heavy combat hits, `System` UI popups, sharp comedic punches, or major scene/music bridges. Sell **emotional realism**—never add literal foley on every footstep or pan, and never stack SFX across consecutive ordinary talking beats.

Every cue tag maps directly to an exact file in `shared_assets/sfx/jumbo-sfx-library/` (see `audio-catalog.json` for full technical metadata):

| Cue Tag | Real File Path (`shared_assets/...`) | Duration | Tier (`dB`) | `lead_s` | When to Trigger (Visual + Emotion Pairing) |
|---|---|---|---|---|---|
| `whoosh` | `sfx/jumbo-sfx-library/01_whoosh.wav` | `1.76 s` | `soft` (`-6 dB`) | `0.72 s` | `slide` / `wipe` transitions, `pan` speed-ups, quick scene shifts (`tail: true`) |
| `punch` | `sfx/jumbo-sfx-library/02_punch.wav` | `1.25 s` | `medium` (`-3 dB`) | `0.00 s` | Close-quarters hits, fist impacts, `action_tilt` punches |
| `impact` | `sfx/jumbo-sfx-library/03_impact.wav` | `2.85 s` | `loud` (`0 dB`) | `0.00 s` | Heavy boss slams, aura pressure drops, `kinetic_jitter` heavy blows |
| `slash` | `sfx/jumbo-sfx-library/04_slash.wav` | `1.53 s` | `medium` (`-3 dB`) | `0.00 s` | Sword/dagger/claw swings, speed-line cuts, `action_tilt` blade reveals |
| `clash` | `sfx/jumbo-sfx-library/05_clash.wav` | `1.09 s` | `medium` (`-3 dB`) | `0.00 s` | Metal-on-metal parries, weapon collisions, duel exchanges |
| `explosion` | `sfx/jumbo-sfx-library/06_explosion.wav` | `4.00 s` | `loud` (`0 dB`) | `0.00 s` | Magic blasts, building collapses, sustained `shake` climaxes |
| `boom` | `sfx/jumbo-sfx-library/07_boom.wav` | `5.35 s` | `loud` (`0 dB`) | `0.00 s` | Major plot-twist reveals, villain entrances, `shock` / `triumphant` drops (instant 20 ms attack) |
| `riser` | `sfx/jumbo-sfx-library/08_riser.wav` | `1.91 s` | `soft` (`-6 dB`) | `1.82 s` | Lead-in beat right before a reveal, cliffhanger, or power awakening (`tail: true`) |
| `heartbeat` | `sfx/jumbo-sfx-library/09_heartbeat.wav` | `4.31 s` | `medium` (`-3 dB`) | `0.00 s` | Rising dread, near-death paralysis, `tense` / `mysterious` stare-downs (`phone_layer: true`) |
| `shatter` | `sfx/jumbo-sfx-library/10_shatter.wav` | `2.60 s` | `medium` (`-3 dB`) | `0.00 s` | Glass/barrier breaks, illusion breaking, mental shock (`shock`) |
| `power` | `sfx/jumbo-sfx-library/11_power.wav` | `2.54 s` | `medium` (`-3 dB`) | `0.00 s` | Mana/aura charge-up, awakening, transformation, `triumphant` surge |
| `system` | `sfx/jumbo-sfx-library/12_system.wav` | `2.35 s` | `soft` (`-6 dB`) | `0.00 s` | `hud_popup` game-system windows, level-ups, status/quest notifications |
| `footsteps` | `sfx/jumbo-sfx-library/13_footsteps.wav` | `3.43 s` | `soft` (`-6 dB`) | `0.00 s` | Menacing slow walk-ups, alley/dungeon approaches, `mysterious` entrances |
| `slam` | `sfx/jumbo-sfx-library/14_slam.wav` | `0.46 s` | `medium` (`-3 dB`) | `0.00 s` | Door/desk slams, abrupt cutoffs, sharp punctuation |
| `comedic` | `sfx/jumbo-sfx-library/15_comedic.wav` | `1.23 s` | `loud` (`0 dB`) | `0.00 s` | `comedic` emotion beats, desi roast punchlines, arrogant character humiliation |

*(Note: `sfx/jumbo-sfx-library/audition-reel.mp3` (`51.64 s`) is a preview reel for human listening—do **not** assign it to pipeline beats.)*

---

## 3. BGM Mood Categories & Real Asset Mapping

Reference channels switch BGM mood across story arcs (`#2` Recap Sage `[संगीत]` transitions, `#1` Queen Manga dark/epic beds). Always crossfade BGM switches over **`1.5–2.0 s`** at scene boundaries—never hard-cut music mid-sentence.

### Currently Available in `shared_assets/bgm/`

| Mood Tag | Emotion Pairing | Real File Path (`shared_assets/...`) | Duration & Specs | Loop / Usage Notes |
|---|---|---|---|---|
| `action_hype` / `tense_trap` | `action`, `tense`, `triumphant`, `shock` | `bgm/jumbo-brand-music/hybrid_trap_s1003.mp3` | `90.00 s`, `48 kHz` stereo, `-16.06 LUFS`, `-1.16 dBTP` | Primary brand bed for fights, training montages, cold-open hooks, and power reveals. Loop seamlessly with `1.0 s` crossfade if a scene exceeds `90 s`. |

### Optional Future BGM Gaps (Not Yet in `shared_assets/bgm/`)
Right now `hybrid_trap_s1003.mp3` covers high-energy `action`/`tense`/`triumphant` scenes cleanly, so it serves as our default fallback for all scenes until you drop additional mood beds into `shared_assets/bgm/`:

- [ ] `calm_ambient` (`calm`, `romantic` — soft lo-fi / subtle piano pad for slice-of-life & dialogue stretches)
- [ ] `sad_emotional` (`sad` — slow strings / minimalist piano for grief, loss, & tragic backstories)
- [ ] `mysterious_dark` (`mysterious`, `tense` — low atmospheric drone / dark synth for dungeons, secrets, & horror)
- [ ] `comedic_light` (`comedic` — bouncy pizzicato / light groove for lighthearted banter)
