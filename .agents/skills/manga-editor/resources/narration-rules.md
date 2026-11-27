# Narration & Storytelling Rules — Hinglish + Drama 3 Spec

This guide blends the gripping narrative pacing of **#1 Queen Manga**, the human reader wit and conversational energy of **#6 UI Sky**, and the proven TTS/Hinglish guardrails from **`Project_Jumbo`**.

---

## 1. Script & Language Rules (Non-Negotiable for Drama 3)

Ported from `Project_Jumbo` (`hinglish.ts`, `rules.py`, `passes.py`, `0003-voice-drama3.md`):

1. **Devanagari + English Latin Mixed Script Only**:
   - Write all Hindi grammar, verbs, postpositions, and native vocabulary in **Devanagari** (`बोलचाल की हिंदी`).
   - Write natural English loanwords (`office`, `boss`, `system`, `level`, `skill`, `fight`, `power`, `plan`, `train`, `phone`, `hospital`, `monster`, `hunter`, `stats`, etc.) and **character/place names** in **Latin script**, matching spelling across the series.
   - **NEVER write Hindi words in Latin letters** (Romanized Hindi like `hai`, `hain`, `tha`, `thi`, `ka`, `ki`, `ke`, `ko`, `ne`, `se`, `mein`, `aur`, `nahi`, `kya`, `kyun`, `toh`, `bhi`, `yeh`, `woh`, `ek`, `lekin`, `sirf`, `abhi`, `kuch`, `raha`, `rahi`, `gaya`, `gayi`, `uska`, `apna`). Drama 3 reads Romanized Hindi with a noticeable foreign accent.
   - **Minimum Devanagari Share**: At least **50% of non-cue words** in every line must contain Devanagari characters.
2. **Numbers Must Be Written as Hindi Words**:
   - Convert digits before voicing (`6 महीने` → `छह महीने`, `300 साल` → `तीन सौ साल`, `100%` → `सौ प्रतिशत`, `7:30` → `सात बजकर तीस मिनट`). Keep chapter/stat references natural in spoken form.
3. **Minimal Quote Marks & Clean Punctuation**:
   - Avoid wrapping lots of text in `"..."` quotes (they can stall TTS cadence). Use reported speech by default, and at most **one short direct quote per scene** when a line is iconic.
   - Convert em-dashes (`—`, `–`) and ellipses (`...`, `…`) to commas `,` during TTS cleanup so Drama 3 pauses naturally without stalling.

---

## 2. Cold Open & Narrative Voice

### Cold-Open Rule (Merged #1 Queen Manga + #3 Manga oi + #6 UI Sky)
- **No channel intro, no "subscribe" speech, no meta-preamble** at `0:00` (skip NTC Anime's 1-minute camera banter).
- **Start straight inside the hook** on frame 1 using one of two proven cold-open patterns:
  1. **Atmospheric Scene Drop (#1 Queen Manga)**: Drop straight into high-stakes action or a shocking visual (`"भारी बारिश में टूटे-फूटे खंडहर के अंदर हर तरफ़ लोग ज़मीन पर गिरे पड़े थे..."`).
  2. **Rhetorical Hook / Reader Tease (#3 Manga oi / #6 UI Sky)**: One punchy 1-sentence setup over the opening panel (`"क्या तुमने कभी ऐसे killer के बारे में सुना है, जिससे पूरी दुनिया की army भी पंगा लेने से डरती है?"` or a quick human punchline on the chapter's opener before diving in).

### Voice & Grammar
- **Tense**:
  - **Third-person present tense** for ongoing chapter events (`"वह दरवाज़ा खोलता है"`, `"Jin सीधे हमला कर देता है"`).
  - **Past tense** strictly for flashbacks, backstory, or recapping a prior event (`"तीन साल पहले वह..."`, `"पिछले chapter में हमने देखा था..."`).
- **Explain the "Why" Over the "What"**:
  - Viewers already see the drawing. Add motive, internal panic, stakes, and consequences (`"…क्योंकि…"`, `"वह मन में सोचता है कि…"`).
- **Reported Speech + Rare Direct Punch**:
  - Paraphrase speech bubbles naturally (`"उसका boss उसे डाँटते हुए कहता है कि…"`). Reserve direct quotes (`"अब खेल ख़त्म!"`) for ~1 killer line per scene.
- **Character Introductions**:
  - Introduce new characters by role/visual cue first, then name (`"उसका सख़्त boss, Kosugi"`). Unnamed minor characters get a crisp visual tag (`"चश्मे वाला senior"`, `"नीले बालों वाला fighter"`).
- **World Rules & Powers**:
  - When a magic rule, martial technique, or `system` window appears, explain what it actually does in **one plain sentence** immediately after.
- **Scene/Time Transitions**:
  - Anchor jumps with a short orienting phrase (`"तीन घंटे बाद…"`, `"उधर underground gym में…"`, `"इसी बीच…"`) paired with a `fade`/`wipe`/`panoramic_fade`.
- **Human Commentary Spice (UI Sky Influence, Controlled)**:
  - Keep **#1 Queen Manga's** clean storytelling spine (`75–85%`), and inject **#6 UI Sky's** human relatability (`15–25%`):
    - Allow **1–2 sharp desi observations or dry comedic asides per scene** when a character acts absurdly overconfident, gets humiliated, or makes an obvious mistake (e.g., `"मतलब सामने वाला ऐसे बात कर रहा है जैसे boss अभी माफ़ी माँग लेगा"`, `"बेचारे को पता भी नहीं चला कि वह कब एक से दो हो गया"`).
    - Never break continuity or go off on multi-minute tangents.

---

## 3. Beat Density & Pacing

Ported from `pass1_system.md`, `episode.ts`, and `takes.py`:

- **Target Word Density**:
  - **Story-carrying panel**: `30–50` spoken words per beat.
  - **Quick reaction / transition / multi-panel beat**: `15–28` spoken words per beat (2–3 rapid panels grouped into one fluid line).
  - **Pacing Rhythm**: Alternate a longer descriptive/explaining sentence with a short, sharp punch sentence (`"और फिर पूरा game पलट जाता है।"`). Tense/action beats use shorter sentences; sad beats use slower, quieter phrasing.
- **Panel Coverage**:
  - Every panel in a scene appears in reading order (`1–3 panels per line`), never skipped or shown out of order.
- **Speaking Rate & Post-TTS Tightening**:
  - Drama 3 speaks Devanagari + Mixed Hinglish at `~9.0 spoken chars/sec` natively (`~134 WPM` raw), whereas top Hindi recap channels (#1–#6) deliver at **`~220–250 WPM`**.
  - Therefore, post-process Drama 3 takes using `Project_Jumbo`'s non-destructive tightening:
    - Trim leading/trailing digital silence (`-60 dBFS`, keeping `40 ms` cushion).
    - Cap inner phrase pauses at `0.18 s` and sentence-break pauses (`>= 0.6 s`) at `0.35 s` with `5 ms` crossfades.
    - Apply pitch-preserving `atempo=1.10` (`FFmpeg` WSOLA) so delivery matches crisp YouTube recap cadence without sounding sped-up.
  - When estimating duration *before* voicing (preview mode), use `~2.6 words/sec` (or `9.0 chars/sec` adjusted by `1.10`).

---

## 4. Drama 3 `[emotion, tone, pace]` Direction Guide

Ported from `drama3.py` (`EMOTION_CUES`, `PACE_CUES`, `cue()`) and `script.ts`:

### Allowed `emotion` Enum (9 Values)
Every beat selects **one** primary emotion, which maps to Drama 3's bracketed prefix:

| Script `emotion` | Drama 3 Cue Token | Typical Delivery & Scene Use |
|---|---|---|
| `calm` | `calm` | Neutral exposition, establishing shots, quiet dialogue |
| `tense` | `tense` | Standoffs, sneaking, rising dread, countdowns |
| `action` | `urgent, intense` | Fights, chases, sword swings, rapid sequences |
| `shock` | `shocked` | Plot twists, betrayals, sudden system alerts, death reveals |
| `sad` | `sad` | Loss, grief, flashbacks of failure, emotional defeat |
| `comedic` | `playful` | Desi asides, absurd reactions, character humiliation |
| `romantic` | `soft, tender` | Quiet bonding, confession, protective moments |
| `mysterious` | `mysterious, low voice` | Hidden villains, shadowy lore, ominous prophecies |
| `triumphant` | `triumphant` | Level-ups, comebacks, villain crushed, victory speech |

### `voice` Sub-Fields (`tone`, `pace`, `intensity`)
- **`tone`** (`1–40 chars`, default `"neutral"`): free-form acting color appended inside brackets (omitted when `"neutral"`). Recommended tags: `neutral`, `whispered`, `grim`, `excited`, `menacing`, `warm`, `sarcastic`, `breathless`, `cold`.
- **`pace`**: `slow` (`"slowly"`), `normal` (omitted), `fast` (`"quickly"`).
- **`intensity`**: `0.0–1.0` (guides downstream SFX/BGM energy and voice reference selection).

### Bracket Formatting Rule (`cue()`)
- Format: `[<emotion_cue>, <tone>, <pace_cue>] <Devanagari+Latin narration>`
- Deduplicate repeated words and omit `"neutral"` / `"normal"` so clean neutral lines carry **no bracket prefix** at all.
- **Examples**:
  - Neutral exposition: `वह धीरे से दरवाज़ा खोलता है और अंदर का नज़ारा देखकर रुक जाता है।`
  - Tense whisper: `[tense, whispered, slowly] कमरे के कोने में कोई खड़ा था, और उसकी नज़र सीधे Jin पर टिकी थी।`
  - Action peak: `[urgent, intense, excited, quickly] अगले ही पल वह अपनी पूरी power के साथ सीधा उस पर टूट पड़ता है!`
  - Comedic aside: `[playful, sarcastic] बेचारे को लगा था कि इतना बड़ा speech देकर वह बच जाएगा, पर अगले ही second उसका पूरा plan धरा रह गया।`

### Failure Fallback (`takes.py`)
- Retry stalled/clipped takes up to `3` attempts with fresh seeds.
- If a line still fails (`stop != "complete"`, silent `<-45 dBFS`, `<0.4x` or `>2.5x` expected length, or mid-line stall `>3.5 s`), strip brackets/quotes and run up to `2` plain-text retries before flagging for manual review.
