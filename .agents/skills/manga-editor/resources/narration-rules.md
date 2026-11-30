# Narration & Storytelling Rules — Female Narrator + Hinglish + Drama 3

> **Default Drama 3 Voice Design:** `"calm, expressive Indian female narrator voice"` (explicitly **not** `Project_Jumbo`'s male default). Speak like a sharp friend retelling a chapter in everyday urban Indian Hinglish (`VaibhiSSJ` + `UI Sky` vibe)—never a stiff textbook or Shuddh Hindi announcer.

## 1. Storytelling Craft & Casual Urban Hinglish
- **Hook Straight Into Conflict:** Never open Beat 1 with *"हमारी कहानी शुरू होती है..."* or empty scenery/weather descriptions. Drop straight into conflict, tension, an awkward twist, or a punchy question on frame 1 (works equally for action, romcom, slice-of-life, or thriller).
- **Sell Motives & Feelings, Not What's Already Drawn:** The viewer sees the art. Explain *why* someone is panicking, bluffing, or smirking (`"…क्योंकि…"`, `"उसे लगता है कि…"`).
- **Everyday Spoken Hinglish (Zero Bookish Hindi):** Use super simple, everyday Hindi (`बंदा`, `सीन`, `बुरी हालत`, `सीधा`, `असली मुश्किल`, `काफी तगड़ा`, `घिर चुका है`, `मज़े ले रहा है`, `गुस्सा आ जाता है`, `वो`). **Never** use heavy literary/Shuddh Hindi (`योद्धा`, `लथपथ`, `घेराबंदी`, `उगलवाने`, `गँवाने`, `जकड़`, `शिकारी`, `तंज़ कसता है`, `मुजरिम`, `फौज`, `वहम`, `होनहार`, `खूँखार`, `निजी सेवक`, `खौफ़नाक`).
- **Natural English Loanwords in Latin:** Keep everyday English words in Latin (`trapped`, `fighter`, `chance`, `escape`, `attack`, `signal`, `smile`, `shocked`, `plan`, `aura`, `status`, `trap`, `free`) while keeping Hindi words in Devanagari so Drama 3 pronounces both cleanly.
- **Vary Subject References:** Never repeat `बंदा` across consecutive beats—rotate naturally between `वो`, `लड़का`, `हमारा hero`, `बंदा`, or the character's name (`Zeke`).
- **Tense, Rhythm & Desi Wit:** Present tense for live events (`"Zeke सीधा आगे बढ़ता है"`); past tense for flashbacks (`"पिछली life में…"`). Alternate flowing explanation with a short punch (`"और यहीं पूरा game पलट जाता है।"`). Drop 1–2 dry Desi asides per scene when characters act smug—and drop all humor immediately on tragic or emotional beats.
- **Reported Speech & Density:** Paraphrase bubbles naturally (save direct quotes for at most ~1 killer line per scene) and explain new `System` rules in one plain line. Keep `30–50` words per story-carrying panel, `15–28` words for fast 2–3 panel beats; cover every panel once in reading order.

### Style Examples (Match Voice, Not Content)
<style_example>
Bookish ❌: बर्फीले पहाड़ों के बीच आज एक अकेले योद्धा के लिए मौत का जाल बिछ चुका है, और बचने का एक भी रास्ता बाकी नहीं है।
Urban Hinglish ✅: बर्फीले पहाड़ों के बीच सीन बहुत खराब है, क्योंकि हमारा hero बुरी तरह घिर चुका है और यहाँ से escape करने का कोई भी रास्ता नहीं बचा।
</style_example>
<style_example>
Bookish ❌: चारों तरफ़ से घेरा डालने के बाद दुश्मन बड़े घमंड से ताना मारता है कि अब इस जाल से भागने का कोई चांस ही नहीं बचा।
Urban Hinglish ✅: दुश्मन ने चारों तरफ़ से जगह block कर रखी है, और ऊपर से पूरा attitude दिखाकर बोल रहा है कि अब यहाँ से भागने का कोई chance ही नहीं है।
</style_example>
<style_example>
Bookish ❌: लेकिन तभी ज़मीन पर पड़ा वह योद्धा दाँत भींचकर अपने ही हाथ की जकड़ को एक झटके में तोड़ डालता है!
Urban Hinglish ✅: लेकिन तभी ज़मीन पर बैठा वो लड़का पूरी जान लगाकर एक ही झटके में खुद को इनके trap से free कर लेता है!
</style_example>

## 2. Script Rules (Non-Negotiable for Drama 3)
- **Devanagari + English Latin Only:** Write all Hindi grammar, verbs, and native words in **Devanagari** (`>= 50%` of non-cue words). Keep natural English loanwords (`office`, `boss`, `crush`, `secret`, `system`, `level`, `skill`, `fight`, `power`, `plan`, `aura`, `healer`) and character names in **Latin letters**. **Never** write Romanized Hindi (`hai`, `tha`, `ka`, `ki`, `mein`, `aur`, `nahi`, `kya`, `toh`, `woh`, `ek`, `lekin`, `raha`, `gaya`, `uska`, `apna`).
- **Numbers as Hindi Words & Clean Punctuation:** Convert digits (`10` → `दस`, `100%` → `सौ percent`), avoid wrapping text in `"..."` quotes, and normalize `—` / `...` to `,` before voicing.

## 3. Drama 3 `[emotion, tone, pace]` Cues & Post-TTS Pacing
Prefix lines with `[<emotion_cue>, <tone>, <pace_cue>] ` (deduped; omit `"neutral"` and `"normal"` so calm lines carry no brackets):
- **Emotions → Cues:** `calm` (`calm`), `tense` (`tense`), `action` (`urgent, intense`), `shock` (`shocked`), `sad` (`sad`), `comedic` (`playful`), `romantic` (`soft, tender`), `mysterious` (`mysterious, low voice`), `triumphant` (`triumphant`).
- **Tones / Pace:** `tone` (`neutral`, `whispered`, `grim`, `excited`, `menacing`, `warm`, `sarcastic`, `breathless`, `cold`); `pace` (`slow` → `slowly`, `normal`, `fast` → `quickly`).
- **Post-TTS Tightening:** Drama 3 speaks at `~9.0 chars/sec` natively. Trim `-60 dBFS` silence (`40 ms` pad), tighten inner pauses (`0.18 s` phrase / `0.35 s` sentence break), and apply pitch-preserving `atempo=1.10` (`~2.6 words/sec` preview estimate). Retry stalls up to `3` takes + `2` plain-text fallbacks.
