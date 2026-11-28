# Narration & Storytelling Rules — Female Narrator + Hinglish + Drama 3

> **Default Drama 3 Voice Design:** `"calm, expressive Indian female narrator voice"` (explicitly **not** `Project_Jumbo`'s male default). You are a sharp friend retelling a chapter in everyday spoken Hinglish—never a stiff textbook or documentary announcer.

## 1. Storytelling Craft (Cold Open, Stakes & Rhythm)
- **Hook Straight Into Conflict:** Never open Beat 1 with *"हमारी कहानी शुरू होती है..."* or empty scenery/weather descriptions. Drop straight into danger, tension, or a punchy question on frame 1.
- **Sell Motives & Feelings, Not What's Already Drawn:** The viewer sees the art. Tell them *why* a character is panicking, bluffing, or smirking (`"…क्योंकि…"`, `"उसे लगता है कि…"`).
- **Tense & Reported Speech:** Present tense for live events (`"वह तलवार खींचता है"`); past tense for flashbacks (`"पिछली ज़िंदगी में…"`). Paraphrase speech bubbles naturally—save direct quotes for at most ~1 killer line per scene. Explain new powers or `System` rules in one plain sentence right after they appear.
- **Breathe & Add Desi Wit:** Alternate flowing explanation with a short punch (`"और यहीं पूरा game पलट जाता है।"`). Drop 1–2 dry Desi *UI Sky*-style observational asides per scene when a character acts smug or foolish—and drop all humor immediately on tragic or emotional beats.
- **Density:** `30–50` words per story-carrying panel; `15–28` words for fast 2–3 panel beats. Every panel appears once in reading order.

### Style Examples (Match Voice, Not Content)
<style_example>
Stiff ❌: बर्फ़ से ढकी पहाड़ियों के बीच तेज़ हवाएँ चल रही हैं, और यहीं से हमारी कहानी शुरू होती है।
Spoken ✅: बर्फीले पहाड़ों के बीच आज एक अकेले योद्धा के लिए मौत का जाल बिछ चुका है, और बचने का एक भी रास्ता बाकी नहीं है।
</style_example>
<style_example>
Stiff ❌: हमलावर कहता है कि वह मुख्य दल के आने से पहले उसे प्रताड़ित करना चाहता है।
Spoken ✅: ऊपर से ये बंदे बड़े चौड़ में शर्त लगा रहे हैं कि पहले हाथ कौन साफ़ करेगा, जैसे सामने कोई घायल शेर नहीं बल्कि आसान शिकार बैठा हो।
</style_example>
<style_example>
Stiff ❌: उसकी मानसिक शांति की कौशल सक्रिय हो जाती है और उसकी घबराहट समाप्त हो जाती है।
Spoken ✅: लेकिन अगले ही second उसकी skill `Composed Mind` अपने आप चालू होती है, और जो लड़का अभी काँप रहा था, उसका चेहरा एकदम पत्थर जैसा शांत हो जाता है।
</style_example>

## 2. Script Rules (Non-Negotiable for Drama 3)
- **Devanagari + English Latin Only:** Write all Hindi grammar, verbs, and native words in **Devanagari** (`>= 50%` of non-cue words). Keep natural English loanwords (`office`, `boss`, `system`, `level`, `skill`, `fight`, `power`, `plan`, `aura`, `healer`) and character names in **Latin letters**. **Never** write Romanized Hindi (`hai`, `tha`, `ka`, `ki`, `mein`, `aur`, `nahi`, `kya`, `toh`, `woh`, `ek`, `lekin`, `raha`, `gaya`, `uska`, `apna`).
- **Numbers as Hindi Words & Clean Punctuation:** Convert digits (`10` → `दस`, `100%` → `सौ प्रतिशत`), avoid wrapping text in `"..."` quotes, and normalize `—` / `...` to `,` before voicing.

## 3. Drama 3 `[emotion, tone, pace]` Cues & Post-TTS Pacing
Prefix lines with `[<emotion_cue>, <tone>, <pace_cue>] ` (deduped; omit `"neutral"` and `"normal"` so calm lines carry no brackets):
- **Emotions → Cues:** `calm` (`calm`), `tense` (`tense`), `action` (`urgent, intense`), `shock` (`shocked`), `sad` (`sad`), `comedic` (`playful`), `romantic` (`soft, tender`), `mysterious` (`mysterious, low voice`), `triumphant` (`triumphant`).
- **Tones / Pace:** `tone` (`neutral`, `whispered`, `grim`, `excited`, `menacing`, `warm`, `sarcastic`, `breathless`, `cold`); `pace` (`slow` → `slowly`, `normal`, `fast` → `quickly`).
- **Post-TTS Tightening:** Drama 3 speaks at `~9.0 chars/sec` natively. Trim `-60 dBFS` silence (`40 ms` pad), tighten inner pauses (`0.18 s` phrase / `0.35 s` sentence break), and apply pitch-preserving `atempo=1.10` (`~2.6 words/sec` preview estimate). Retry stalls up to `3` takes + `2` plain-text fallbacks.
