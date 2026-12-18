"""Phase 5A: Dual T4 GPU Voiceover + Timeline Generator for manga-editor.

Reuses the Project_Jumbo Drama 3 (`speech.cpp`) voice stack, `takes.py` pacing
and sanity checks, `wav.py` PCM I/O, Dual T4 memory split (`CUDA_VISIBLE_DEVICES=0,1`,
`JUMBO_GPU_MEMORY_FRACTION=0.80`, `OMP_NUM_THREADS=3`), and 80-minute watchdog.

Inputs (checked in this order):
1. `/kaggle/input/**/storyboard.json` or inline `INLINE_STORYBOARD_B64` (injected by
   `prepare_kaggle_voice_job.py`).
2. `/kaggle/input/**/speech` (`jumbo-speechcpp-cuda75` dataset).
3. `/kaggle/input/**/Drama-35B-A3B-v3-*.gguf` (optional cached GGUF dataset; if
   absent, downloads `Drama-35B-A3B-v3-Q5_K.gguf` into `/tmp` or `/kaggle/tmp`,
   never `/kaggle/working`).
4. `/kaggle/input/**/narrator_female.voice.gguf` (optional locked voice file; if
   absent on first run, enrolls `"calm, expressive Indian female narrator voice"`
   once and saves `/kaggle/working/narrator_female.voice.gguf`).

Outputs under `/kaggle/working/`:
- `voice.wav` (stitched chapter voiceover, 16-bit mono 44.1 kHz)
- `beats/b_NNNN.wav` (individual trimmed, pause-tightened, 1.10x WSOLA beat WAVs)
- `timeline.json` (matches `manga-editor/scripts/schemas.py` `TimelineDoc`)
- `narrator_female.voice.gguf` (reusable female narrator voice prompt)
- `report.json` (per-beat durations, attempts, Whisper checks, retries & warnings)
"""

from __future__ import annotations

import asyncio
import base64
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import wave
import zlib
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------------------
# Environment & Configuration (Project_Jumbo Dual T4 defaults)
# ---------------------------------------------------------------------------

WORK_DIR = Path("/kaggle/working") if os.path.isdir("/kaggle/working") else Path("./voice_out")
BEATS_DIR = WORK_DIR / "beats"

WATCHDOG_MINUTES = int(os.environ.get("MANGA_WATCHDOG_MINUTES", "80"))
VOICE_DESIGN = os.environ.get(
    "MANGA_VOICE_DESIGN", "calm, expressive Indian female narrator voice"
)
VOICE_CALIBRATION_TEXT = os.environ.get(
    "MANGA_VOICE_CALIBRATION_TEXT",
    "नमस्ते, आज हम एक नई कहानी शुरू कर रहे हैं, जहाँ हर मोड़ पर कुछ बड़ा होने वाला है।",
)
BASE_SEED = int(os.environ.get("MANGA_VOICE_SEED", "7"))
BEAT_PAUSE_S = float(os.environ.get("MANGA_BEAT_PAUSE_S", "0.25"))
MIN_BEAT_SECONDS = 1.5
TEMPO_FACTOR = float(os.environ.get("MANGA_TEMPO", "1.10"))
_raw_max_beats = os.environ.get("MAX_BEATS", "").strip()
MAX_BEATS: int | None = int(_raw_max_beats) if _raw_max_beats and int(_raw_max_beats) > 0 else None

# Safe tunnel-free two-way dataset-polling hold configuration
HOLD_IDLE_SECONDS = int(os.environ.get("HOLD_IDLE_SECONDS", "0"))
POLL_INTERVAL_SECONDS = max(1, int(os.environ.get("POLL_INTERVAL_SECONDS", "30")))
QUEUE_DATASET_REF = os.environ.get("QUEUE_DATASET_REF", "").strip()
STATUS_DATASET_REF = os.environ.get("STATUS_DATASET_REF", "").strip()
TRANSPORT_DIR = os.environ.get("MANGA_TRANSPORT_DIR", "").strip()
DRY_SYNTH = os.environ.get("MANGA_DRY_SYNTH", "0").strip().lower() in ("1", "true", "yes")
KAGGLE_API = "https://api.kaggle.com/v1"

REPO = "sakasegawa/drama-3-GGUF"
REVISION = "9a01354d04ab6eb521bc9cdfc56ab6824c474af2"
FILES = {
    "q4_k": "Drama-35B-A3B-v3-Q4_K.gguf",
    "q5_k": "Drama-35B-A3B-v3-Q5_K.gguf",
    "q6_k": "Drama-35B-A3B-v3-Q6_K.gguf",
    "q8_0": "Drama-35B-A3B-v3-Q8_0.gguf",
}
DEFAULT_QUANT = os.environ.get("DRAMA3_QUANT", "q5_k")
GPU_MARGIN = 0.03

# Populated by prepare_kaggle_voice_job.py when running without an input dataset
INLINE_STORYBOARD_B64 = "__INLINE_STORYBOARD_B64__"
INLINE_STORYBOARDS_B64 = "__INLINE_STORYBOARDS_B64__"
INLINE_CATALOG_B64 = "__INLINE_CATALOG_B64__"

# Default fallback SFX/BGM catalog (overridden by INLINE_CATALOG_B64 or /kaggle/input/**/audio-catalog.json)
DEFAULT_CATALOG = {
    "bgm": [
        {
            "id": "hybrid_trap_s1003",
            "mood_tags": ["action", "tense", "triumphant", "shock", "default"],
            "path": "shared_assets/bgm/jumbo-brand-music/hybrid_trap_s1003.mp3",
            "filename": "hybrid_trap_s1003.mp3",
        }
    ],
    "sfx": [
        {"tag": "whoosh", "filename": "01_whoosh.wav", "path": "shared_assets/sfx/jumbo-sfx-library/01_whoosh.wav", "lead_s": 0.72, "gain_db": -6.0},
        {"tag": "punch", "filename": "02_punch.wav", "path": "shared_assets/sfx/jumbo-sfx-library/02_punch.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "impact", "filename": "03_impact.wav", "path": "shared_assets/sfx/jumbo-sfx-library/03_impact.wav", "lead_s": 0.0, "gain_db": 0.0},
        {"tag": "slash", "filename": "04_slash.wav", "path": "shared_assets/sfx/jumbo-sfx-library/04_slash.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "clash", "filename": "05_clash.wav", "path": "shared_assets/sfx/jumbo-sfx-library/05_clash.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "explosion", "filename": "06_explosion.wav", "path": "shared_assets/sfx/jumbo-sfx-library/06_explosion.wav", "lead_s": 0.0, "gain_db": 0.0},
        {"tag": "boom", "filename": "07_boom.wav", "path": "shared_assets/sfx/jumbo-sfx-library/07_boom.wav", "lead_s": 0.0, "gain_db": 0.0},
        {"tag": "riser", "filename": "08_riser.wav", "path": "shared_assets/sfx/jumbo-sfx-library/08_riser.wav", "lead_s": 1.82, "gain_db": -6.0},
        {"tag": "heartbeat", "filename": "09_heartbeat.wav", "path": "shared_assets/sfx/jumbo-sfx-library/09_heartbeat.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "shatter", "filename": "10_shatter.wav", "path": "shared_assets/sfx/jumbo-sfx-library/10_shatter.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "power", "filename": "11_power.wav", "path": "shared_assets/sfx/jumbo-sfx-library/11_power.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "system", "filename": "12_system.wav", "path": "shared_assets/sfx/jumbo-sfx-library/12_system.wav", "lead_s": 0.0, "gain_db": -6.0},
        {"tag": "footsteps", "filename": "13_footsteps.wav", "path": "shared_assets/sfx/jumbo-sfx-library/13_footsteps.wav", "lead_s": 0.0, "gain_db": -6.0},
        {"tag": "slam", "filename": "14_slam.wav", "path": "shared_assets/sfx/jumbo-sfx-library/14_slam.wav", "lead_s": 0.0, "gain_db": -3.0},
        {"tag": "comedic", "filename": "15_comedic.wav", "path": "shared_assets/sfx/jumbo-sfx-library/15_comedic.wav", "lead_s": 0.0, "gain_db": 0.0},
    ],
}

T0 = time.time()
REPORT: dict = {
    "schema_version": 1,
    "voice_design": VOICE_DESIGN,
    "steps": [],
    "warnings": [],
    "retry_count": 0,
    "plain_fallbacks": 0,
    "beats": [],
}


def save_report(work_dir: Path | None = None) -> None:
    target = work_dir or WORK_DIR
    target.mkdir(parents=True, exist_ok=True)
    (target / "report.json").write_text(
        json.dumps(REPORT, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def log_step(name: str, **info) -> None:
    entry = {"step": name, "t_s": round(time.time() - T0, 1), **info}
    REPORT["steps"].append(entry)
    print(f"[{entry['t_s']:7.1f}s] {name} {json.dumps(info, ensure_ascii=False)}", flush=True)
    save_report()


def start_watchdog() -> None:
    def _watch() -> None:
        while time.time() - T0 < WATCHDOG_MINUTES * 60:
            time.sleep(10)
        REPORT["warnings"].append(f"{WATCHDOG_MINUTES}-minute watchdog triggered at {WATCHDOG_MINUTES}m")
        log_step("watchdog_stop", reason="time_limit")
        os._exit(1)

    threading.Thread(target=_watch, daemon=True).start()


# ---------------------------------------------------------------------------
# Project_Jumbo wav.py + takes.py (reused verbatim where applicable)
# ---------------------------------------------------------------------------


def write_pcm(path: str | Path, pcm: np.ndarray, sample_rate: int) -> float:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sample_rate)
        f.writeframes(np.asarray(pcm, "<i2").tobytes())
    return len(pcm) / sample_rate


def read_pcm(path: str | Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as f:
        return np.frombuffer(f.readframes(f.getnframes()), "<i2"), f.getframerate()


CHARS_PER_SECOND = 9.0
SHORT, LONG = 0.4, 2.5
SLACK_S = 0.6
SILENT_DBFS = -45.0
TRIM_DBFS = -60.0
KEEP_S = 0.04
ONSET_PAD_S = 0.025
ATTEMPTS = 3
PLAIN_ATTEMPTS = 2
MAX_PAUSE_S = 3.5
PAUSE_DBFS = -45.0
_WINDOW_S = 0.05

PHRASE_PAUSE_S = 0.18
SENTENCE_PAUSE_S = 0.35
SENTENCE_BREAK_S = 0.6
TIGHT_DBFS = -40.0
_TIGHT_WINDOW_S = 0.01
_FADE_S = 0.018

_CUE_RE = re.compile(r"\[[^\]]*\]|<\|[^|]*\|>")
_LEADING_CUE_RE = re.compile(r"^\s*\[[^\]]*\]\s*")

# Calibrated Hinglish Whisper safety-net thresholds (derived from 406-beat Episode 1 scan)
RELAXED_MIN_HEARD = 0.86
RELAXED_MIN_HEARD_SHORT = 0.70
RELAXED_MAX_EXTRA = 0.085
RELAXED_MAX_EXTRA_SHORT = 0.15
MAX_DUP_RATIO = 1.35
_MIN_RUN = 3
HEAR_MARGIN_S = 0.5

_DEVA = {
    "क": "k", "ख": "k", "ग": "g", "घ": "g", "ङ": "n", "च": "c", "छ": "c", "ज": "j", "झ": "j", "ञ": "n",
    "ट": "t", "ठ": "t", "ड": "d", "ढ": "d", "ण": "n", "त": "t", "थ": "t", "द": "d", "ध": "d", "न": "n",
    "प": "p", "फ": "f", "ब": "b", "भ": "b", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "v", "श": "s",
    "ष": "s", "स": "s", "ह": "h", "ं": "n", "ँ": "n",
}
_NUKTA = {"क": "k", "ख": "k", "ग": "g", "ज": "j", "ड": "d", "ढ": "d", "फ": "f", "य": "y"}
_PRECOMPOSED = dict(zip("\u0958\u0959\u095a\u095b\u095c\u095d\u095e\u095f", "kkgjddfy"))
_LATIN = [
    ("ph", "f"), ("sh", "s"), ("ch", "c"), ("th", "t"), ("dh", "d"),
    ("kh", "k"), ("gh", "g"), ("bh", "b"), ("ck", "k"), ("q", "k"),
    ("x", "ks"), ("w", "v"), ("z", "j"), ("c", "k"),
]


def plain_text(text: str) -> str:
    text = _CUE_RE.sub("", text)
    text = re.sub(r"[\"“”‘’]|(?<![A-Za-z])'|'(?![A-Za-z])", "", text)
    text = re.sub(r"\s*(?:—|–|―|-{2,}|…|\.{2,})\s*", ", ", text)
    text = re.sub(r"\s*,(\s*,)+", ",", text)
    return re.sub(r"\s+", " ", re.sub(r",\s*([।?!])", r"\1", text)).strip(" ,")


def spoken_chars(text: str) -> int:
    return sum(1 for ch in _CUE_RE.sub("", text) if ch.isalnum() or "ऀ" <= ch <= "ॿ")


def expected_seconds(text: str) -> float:
    return spoken_chars(text) / CHARS_PER_SECOND


def dbfs(pcm: np.ndarray) -> float:
    if len(pcm) == 0:
        return -120.0
    rms = float(np.sqrt(np.mean((pcm.astype(np.float64) / 32768) ** 2)))
    return 20 * np.log10(max(rms, 1e-6))


def trim_silence(pcm: np.ndarray, rate: int) -> tuple[np.ndarray, int, int]:
    floor = 32768 * 10 ** (TRIM_DBFS / 20)
    loud = np.flatnonzero(np.abs(pcm.astype(np.int32)) > floor)
    if len(loud) == 0:
        return pcm, 0, 0
    onset_pad = int(round(ONSET_PAD_S * rate))
    keep = max(int(KEEP_S * rate), onset_pad)
    start, end = max(0, int(loud[0]) - keep), min(len(pcm), int(loud[-1]) + 1 + keep)
    sliced = pcm[start:end]
    # Preserve >=25ms pre-onset headroom even if raw TTS starts speaking immediately at sample 0
    if int(loud[0]) < onset_pad and len(sliced) > 0:
        need = onset_pad - int(loud[0])
        sliced = np.concatenate([np.zeros(need, dtype=pcm.dtype), sliced])
    return sliced, int(start), int(len(pcm) - end)


def longest_pause(pcm: np.ndarray, rate: int) -> float:
    win = max(1, int(_WINDOW_S * rate))
    n = len(pcm) // win
    if n == 0:
        return 0.0
    frames = pcm[: n * win].reshape(n, win).astype(np.float64) / 32768
    quiet = np.sqrt(np.mean(frames**2, axis=1)) < 10 ** (PAUSE_DBFS / 20)
    loud = np.flatnonzero(~quiet)
    if len(loud) < 2:
        return 0.0
    inner, longest, run = quiet[loud[0] : loud[-1] + 1], 0, 0
    for q in inner:
        run = run + 1 if q else 0
        longest = max(longest, run)
    return longest * win / rate


def take_problem(text: str, pcm: np.ndarray, rate: int, stop: str | None) -> str | None:
    if stop not in (None, "complete"):
        return f"stopped early ({stop})"
    if dbfs(pcm) < SILENT_DBFS:
        return "silent"
    seconds, want = len(pcm) / rate, expected_seconds(text)
    if seconds < SHORT * want - SLACK_S:
        return f"too short ({seconds:.1f}s for ~{want:.1f}s)"
    if seconds > LONG * want + SLACK_S:
        return f"too long ({seconds:.1f}s for ~{want:.1f}s)"
    if (pause := longest_pause(pcm, rate)) > MAX_PAUSE_S:
        return f"stalls ({pause:.1f}s mid-line)"
    return None


def distance_to_expected(text: str, pcm: np.ndarray, rate: int) -> float:
    return abs(np.log(max(len(pcm) / rate, 0.05) / max(expected_seconds(text), 0.05)))


def tighten_pauses(pcm: np.ndarray, rate: int) -> tuple[np.ndarray, float]:
    win = max(1, int(_TIGHT_WINDOW_S * rate))
    n = len(pcm) // win
    if n < 3:
        return pcm, 0.0
    frames = pcm[: n * win].reshape(n, win).astype(np.float64) / 32768
    quiet = np.sqrt(np.mean(frames**2, axis=1)) < 10 ** (TIGHT_DBFS / 20)
    loud = np.flatnonzero(~quiet)
    if len(loud) < 2:
        return pcm, 0.0
    cuts = []
    i, last = loud[0], loud[-1]
    while i <= last:
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j <= last and quiet[j]:
            j += 1
        length = (j - i) * win / rate
        cap = SENTENCE_PAUSE_S if length >= SENTENCE_BREAK_S else PHRASE_PAUSE_S
        if length > cap:
            keep = int(cap * rate / 2)
            cuts.append((i * win + keep, j * win - keep))
        i = j
    if not cuts:
        return pcm, 0.0
    fade = max(1, int(_FADE_S * rate))
    parts, start = [], 0
    for a, b in cuts:
        parts.append(pcm[start:a].astype(np.float64))
        start = b
    parts.append(pcm[start:].astype(np.float64))
    out = parts[0]
    ramp = np.linspace(0.0, 1.0, fade)
    for part in parts[1:]:
        f = min(fade, len(out), len(part))
        joined = out[-f:] * ramp[::-1][-f:] + part[:f] * ramp[:f] if f else np.empty(0)
        out = np.concatenate([out[: len(out) - f], joined, part[f:]])
    removed = (len(pcm) - len(out)) / rate
    return np.clip(np.round(out), -32768, 32767).astype("<i2"), round(removed, 3)


def apply_tempo(pcm: np.ndarray, rate: int, factor: float = TEMPO_FACTOR) -> np.ndarray:
    if abs(factor - 1.0) < 1e-6:
        return pcm
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for pitch-preserving atempo pacing")
    raw = subprocess.run(
        [
            ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(rate), "-ac", "1",
            "-i", "pipe:0", "-filter:a", f"atempo={factor}",
            "-f", "s16le", "-ar", str(rate), "-ac", "1", "pipe:1",
        ],
        input=np.asarray(pcm, "<i2").tobytes(),
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, "<i2").copy()


def skeleton(word: str) -> str:
    w = word.lower()
    for a, b in _LATIN:
        w = w.replace(a, b)
    out: list[str] = []
    for i, ch in enumerate(w):
        if ch in _PRECOMPOSED:
            out.append(_PRECOMPOSED[ch])
        elif ch in _DEVA:
            out.append(_NUKTA[ch] if ch in _NUKTA and w[i + 1 : i + 2] == "\u093c" else _DEVA[ch])
        elif "a" <= ch <= "z" and ch not in "aeiou":
            out.append(ch)
    return re.sub(r"(.)\1+", r"\1", "".join(out))


def spoken_words(text: str) -> list[str]:
    return [w for w in re.split(r"[^\w\u0900-\u097F]+", _CUE_RE.sub("", text)) if w]


def _norm_tok(word: str) -> str:
    return re.sub(r"[^\w\u0900-\u097F]+", "", word.lower())


def _select_densest_word_span(used: list[int], words: list[list], matched_chars_by_word: dict[int, int]) -> list[int]:
    """Keep the dominant dense word cluster(s) and drop stray island matches separated by wide gaps."""
    if len(used) <= 2:
        return used
    clusters: list[list[int]] = [[used[0]]]
    for idx in used[1:]:
        prev = clusters[-1][-1]
        word_gap = idx - prev - 1
        time_gap = float(words[idx][0]) - float(words[prev][1])
        if word_gap > 3 or time_gap > 1.2:
            clusters.append([idx])
        else:
            clusters[-1].append(idx)
    if len(clusters) == 1:
        return used

    weights = [sum(matched_chars_by_word.get(i, 1) for i in cl) for cl in clusters]
    best_pos = max(range(len(clusters)), key=lambda k: (weights[k], len(clusters[k])))
    best_weight = max(1, weights[best_pos])
    kept_idxs: list[int] = list(clusters[best_pos])
    # Expand across neighbors only when the neighbor is substantial (not a stray leaked-prefix island)
    for pos in range(best_pos - 1, -1, -1):
        if len(clusters[pos]) >= 2 and weights[pos] >= 0.30 * best_weight:
            kept_idxs = clusters[pos] + kept_idxs
        else:
            break
    for pos in range(best_pos + 1, len(clusters)):
        if len(clusters[pos]) >= 2 and weights[pos] >= 0.30 * best_weight:
            kept_idxs = kept_idxs + clusters[pos]
        else:
            break
    return kept_idxs


def hearing_match(text: str, words: list[list]) -> dict:
    want_words = spoken_words(text)
    want = "".join(skeleton(w) for w in want_words)
    pieces = [skeleton(str(w[2])) for w in words]
    owner = [i for i, piece in enumerate(pieces) for _ in piece]
    got = "".join(pieces)
    got_word_count = sum(1 for p in pieces if p)
    char_ratio = (len(got) / len(want)) if want else 0.0
    word_ratio = (got_word_count / len(want_words)) if len(want_words) >= 4 else 0.0
    dup_ratio = round(max(char_ratio, word_ratio), 3)
    dup_cap = MAX_DUP_RATIO if len(want_words) >= 3 else 1.50
    double_speech = bool(want and len(want) >= 10 and dup_ratio > dup_cap)
    if not want or not got:
        return {
            "heard": 0.0,
            "extra": 1.0 if got else 0.0,
            "start": None,
            "end": None,
            "dup_ratio": dup_ratio,
            "double_speech": double_speech,
        }
    runs = [b for b in SequenceMatcher(None, want, got, autojunk=False).get_matching_blocks() if b.size >= _MIN_RUN]
    matched_chars_by_word: dict[int, int] = {}
    for b in runs:
        for k in range(b.size):
            w_idx = owner[b.b + k]
            matched_chars_by_word[w_idx] = matched_chars_by_word.get(w_idx, 0) + 1
    used_all = sorted(matched_chars_by_word)
    if not used_all:
        return {
            "heard": 0.0,
            "extra": 1.0,
            "start": None,
            "end": None,
            "dup_ratio": dup_ratio,
            "double_speech": double_speech,
        }
    used = _select_densest_word_span(used_all, words, matched_chars_by_word)
    first, last = used[0], used[-1]
    inside = "".join(pieces[first : last + 1])
    matched_span = sum(matched_chars_by_word.get(i, 0) for i in range(first, last + 1))
    return {
        "heard": round(matched_span / len(want), 3),
        "extra": round(max(0.0, 1 - matched_span / max(len(inside), 1)), 3),
        "start": float(words[first][0]),
        "end": float(words[last][1]),
        "first_idx": first,
        "last_idx": last,
        "leading_unmatched": first,
        "dup_ratio": dup_ratio,
        "double_speech": double_speech,
    }


def detect_calibration_leak(
    text: str,
    words: list[list],
    cal_text: str = VOICE_CALIBRATION_TEXT,
) -> dict | None:
    """Detect VOICE_CALIBRATION_TEXT leaks via 3+ consecutive word match or strong fuzzy match."""
    if not words or not cal_text.strip():
        return None
    cal_words = spoken_words(cal_text)
    if len(cal_words) < 3:
        return None
    cal_norm = [_norm_tok(w) for w in cal_words]
    cal_skels = [skeleton(w) or _norm_tok(w) for w in cal_words]
    got_norm = [_norm_tok(str(w[2])) for w in words]
    got_skels = [skeleton(str(w[2])) or _norm_tok(str(w[2])) for w in words]

    target_norm = [_norm_tok(w) for w in spoken_words(text)]
    target_joined = " ".join(target_norm)
    target_skel = "".join(skeleton(w) for w in spoken_words(text))

    def _tok_match(g_idx: int, c_idx: int) -> bool:
        if not got_norm[g_idx] or not cal_norm[c_idx]:
            return False
        if got_norm[g_idx] == cal_norm[c_idx]:
            return True
        if len(cal_skels[c_idx]) >= 2 and got_skels[g_idx] == cal_skels[c_idx]:
            return True
        return SequenceMatcher(None, got_skels[g_idx], cal_skels[c_idx]).ratio() >= 0.85 and len(cal_skels[c_idx]) >= 2

    best_span: tuple[int, int, str] | None = None
    # 1. Any 3+ consecutive word match against VOICE_CALIBRATION_TEXT
    n_got, n_cal = len(words), len(cal_words)
    for j in range(n_got - 2):
        for i in range(n_cal - 2):
            k = 0
            while j + k < n_got and i + k < n_cal and _tok_match(j + k, i + k):
                k += 1
            if k >= 3:
                span_phrase = " ".join(got_norm[j : j + k]).strip()
                if span_phrase and span_phrase in target_joined:
                    continue
                if best_span is None or k > (best_span[1] - best_span[0] + 1):
                    best_span = (j, j + k - 1, f"3+ consecutive calibration words ({' '.join(str(words[x][2]).strip() for x in range(j, j + k))})")

    # 2. Strong fuzzy match on 4+ word windows (catches slightly mangled ASR of the greeting)
    if best_span is None and n_got >= 4:
        cal_full_skel = "".join(cal_skels)
        max_w = min(n_got, n_cal + 2)
        for j in range(0, min(n_got - 3, 6)):
            for wlen in range(min(max_w, n_got - j), 3, -1):
                win_skel = "".join(got_skels[j : j + wlen])
                if len(win_skel) < 10:
                    continue
                # Compare against best matching contiguous slice of calibration text
                best_ratio = SequenceMatcher(None, win_skel, cal_full_skel).ratio()
                for c_start in range(max(1, n_cal - wlen + 1)):
                    c_slice = "".join(cal_skels[c_start : min(n_cal, c_start + wlen)])
                    if len(c_slice) >= 8:
                        r = SequenceMatcher(None, win_skel, c_slice).ratio()
                        if r > best_ratio:
                            best_ratio = r
                t_ratio = SequenceMatcher(None, win_skel, target_skel).ratio() if target_skel else 0.0
                if best_ratio >= 0.72 and best_ratio > t_ratio + 0.10:
                    best_span = (j, j + wlen - 1, f"strong fuzzy calibration match (ratio={best_ratio:.2f})")
                    break
            if best_span is not None:
                break

    if best_span is None:
        return None

    l_start, l_end, desc = best_span
    post_words = words[l_end + 1 :]
    pre_match = hearing_match(text, words[:l_start]) if l_start > 0 else {"start": None, "heard": 0.0}
    post_match = hearing_match(text, post_words) if post_words else {"start": None, "heard": 0.0}
    full_match = hearing_match(text, words)

    tangled = (
        (pre_match["start"] is not None and pre_match["heard"] >= 0.15)
        or not post_words
        or post_match["start"] is None
        or post_match["heard"] < RELAXED_MIN_HEARD_SHORT
        or (full_match["heard"] - post_match["heard"] > 0.25)
    )
    return {
        "kind": "tangled" if tangled else "prefix",
        "leak_start_idx": l_start,
        "leak_end_idx": l_end,
        "leak_end_s": float(words[l_end][1]),
        "matched_phrase": " ".join(str(words[x][2]).strip() for x in range(l_start, l_end + 1)),
        "reason": f"calibration leak ({desc})",
    }


def resolve_calibration_leak(
    text: str,
    pcm: np.ndarray,
    rate: int,
    words: list[list],
    cal_text: str = VOICE_CALIBRATION_TEXT,
) -> tuple[np.ndarray, list[list], float, str | None]:
    """Slice strictly after a clean prefix calibration leak, or reject tangled takes."""
    leak = detect_calibration_leak(text, words, cal_text=cal_text)
    if leak is None:
        return pcm, words, 0.0, None
    if leak["kind"] == "tangled":
        return pcm, words, 0.0, f"{leak['reason']} tangled with beat text"

    leak_end_s = leak["leak_end_s"]
    min_sample = min(len(pcm), int(math.ceil(leak_end_s * rate)))
    hi_s = min(len(pcm) / rate, leak_end_s + 0.15)
    q_sample = _quietest(pcm, rate, leak_end_s, hi_s)
    slice_sample = min(len(pcm), max(min_sample, q_sample))
    if slice_sample >= len(pcm):
        return pcm, words, 0.0, f"{leak['reason']} left empty audio after slice"

    slice_s = slice_sample / rate
    out_pcm = pcm[slice_sample:].astype(np.float64)
    fade = min(len(out_pcm), max(1, int(_FADE_S * rate)))
    if fade:
        out_pcm[:fade] *= np.linspace(0.0, 1.0, fade)
    sliced_i16 = np.clip(np.round(out_pcm), -32768, 32767).astype("<i2")

    post_words = [
        [round(max(0.0, float(w[0]) - slice_s), 4), round(max(0.0, float(w[1]) - slice_s), 4), *w[2:]]
        for w in words[leak["leak_end_idx"] + 1 :]
    ]
    return sliced_i16, post_words, round(slice_s, 3), None


def trim_sanity_problem(text: str, kept_pcm: np.ndarray, rate: int, prefix_cut_s: float) -> str | None:
    """Reject takes with excessive trimmed prefix or abnormal kept duration vs. character count."""
    want = expected_seconds(text)
    if prefix_cut_s > max(2.8, 0.90 * want):
        return f"excessive trimmed prefix ({prefix_cut_s:.1f}s for ~{want:.1f}s)"
    if spoken_chars(text) >= 12 and want >= 1.5:
        kept_s = len(kept_pcm) / rate
        if kept_s < max(0.7, 0.45 * want - 0.35):
            return f"abnormal kept duration ({kept_s:.1f}s too short for ~{want:.1f}s)"
        if kept_s > max(2.5, 2.15 * want + 0.6):
            return f"abnormal kept duration ({kept_s:.1f}s too long for ~{want:.1f}s)"
    return None


def relaxed_heard_problem(text: str, match: dict) -> str | None:
    if match["start"] is None:
        return "whisper heard no speech matching line"
    is_short = len(spoken_words(text)) <= 5
    min_heard = RELAXED_MIN_HEARD_SHORT if is_short else RELAXED_MIN_HEARD
    max_extra = RELAXED_MAX_EXTRA_SHORT if is_short else RELAXED_MAX_EXTRA
    if match["heard"] < min_heard:
        return f"low Hinglish coverage ({match['heard']:.0%} < {min_heard:.0%})"
    if match["extra"] > max_extra:
        return f"hallucination/extra speech ({match['extra']:.0%} > {max_extra:.1%})"
    if match.get("double_speech"):
        return f"double-speech repeat ({match.get('dup_ratio', 0.0):.2f}x > {MAX_DUP_RATIO:.2f}x)"
    return None


def _quietest(pcm: np.ndarray, rate: int, lo: float, hi: float) -> int:
    win = max(1, int(_TIGHT_WINDOW_S * rate))
    a, b = max(0, int(lo * rate)), min(len(pcm), int(hi * rate))
    n = (b - a) // win
    if n < 1:
        return min(max(a, 0), len(pcm))
    frames = pcm[a : a + n * win].reshape(n, win).astype(np.float64)
    return a + int(np.argmin(np.mean(frames**2, axis=1))) * win + win // 2


def cut_to_line(
    pcm: np.ndarray,
    rate: int,
    match: dict,
    text: str | None = None,
    words: list[list] | None = None,
) -> tuple[np.ndarray, float]:
    if text is not None and words is not None:
        match = hearing_match(text, words)
    if match["start"] is None:
        return pcm, 0.0
    seconds = len(pcm) / rate
    if match["start"] > HEAR_MARGIN_S:
        start = _quietest(pcm, rate, match["start"] - HEAR_MARGIN_S, match["start"])
    elif match.get("leading_unmatched", 0) > 0 and match["start"] > 0.05:
        start = _quietest(pcm, rate, max(0.0, match["start"] - 0.12), match["start"])
    else:
        start = 0
    if start > 0:
        start = max(0, start - int(round(ONSET_PAD_S * rate)))
    end = _quietest(pcm, rate, match["end"], match["end"] + HEAR_MARGIN_S) if match["end"] < seconds - HEAR_MARGIN_S else len(pcm)
    if start == 0 and end == len(pcm):
        return pcm, 0.0
    out = pcm[start:end].astype(np.float64)
    fade = min(len(out), max(1, int(_FADE_S * rate)))
    if start:
        out[:fade] *= np.linspace(0.0, 1.0, fade)
    if end < len(pcm):
        out[-fade:] *= np.linspace(1.0, 0.0, fade)
    return np.clip(np.round(out), -32768, 32767).astype("<i2"), round((len(pcm) - (end - start)) / rate, 3)


# ---------------------------------------------------------------------------
# Drama3Runner (adapted cleanly from Project_Jumbo models/drama3.py)
# ---------------------------------------------------------------------------

EMOTION_CUES = {
    "calm": "calm",
    "tense": "tense",
    "action": "urgent, intense",
    "shock": "shocked",
    "sad": "sad",
    "comedic": "playful",
    "romantic": "soft, tender",
    "mysterious": "mysterious, low voice",
    "triumphant": "triumphant",
}
PACE_CUES = {"slow": "slowly", "fast": "quickly"}


def format_cue(emotion: str | None = None, tone: str | None = None, pace: str | None = None, design: str | None = None) -> str:
    parts = [design, EMOTION_CUES.get(emotion or ""), None if tone in (None, "", "neutral") else tone, PACE_CUES.get(pace or "")]
    words = [p.strip().strip("[]") for p in parts if p and p.strip()]
    return f"[{', '.join(dict.fromkeys(words))}] " if words else ""


def find_speech_binary(inputs: str = "/kaggle/input", local: str = "/tmp/jumbo-speechcpp") -> str:
    if os.environ.get("JUMBO_SPEECH_BIN"):
        return os.environ["JUMBO_SPEECH_BIN"]
    found = [p for p in sorted(glob.glob(f"{inputs}/**/speech", recursive=True)) if os.path.isfile(p)]
    if found:
        binary = Path(local) / "speech"
        if not binary.is_file():
            shutil.copytree(Path(found[0]).parent, local, dirs_exist_ok=True)
            binary.chmod(0o755)
        return str(binary)
    if shutil.which("speech"):
        return shutil.which("speech")  # type: ignore[return-value]
    raise RuntimeError("speech.cpp binary not found; attach jumbo-speechcpp-cuda75 dataset")


def resolve_local_gguf_weights(quant: str = DEFAULT_QUANT, inputs: str = "/kaggle/input") -> tuple[str, str] | None:
    if os.environ.get("JUMBO_WEIGHTS") and os.path.isfile(os.environ["JUMBO_WEIGHTS"]):
        return os.environ["JUMBO_WEIGHTS"], "env"
    target_name = FILES[quant]
    attached = [p for p in sorted(glob.glob(f"{inputs}/**/{target_name}", recursive=True)) if os.path.isfile(p)]
    if not attached:
        attached = [p for p in sorted(glob.glob(f"{inputs}/**/Drama-35B-A3B-v3-*.gguf", recursive=True)) if os.path.isfile(p)]
    if attached:
        return attached[0], "attached_dataset"
    return None


def has_local_drama3_gguf(quant: str = DEFAULT_QUANT, inputs: str = "/kaggle/input") -> bool:
    return resolve_local_gguf_weights(quant=quant, inputs=inputs) is not None


def resolve_gguf_weights(quant: str = DEFAULT_QUANT, inputs: str = "/kaggle/input") -> tuple[str, str]:
    local_hit = resolve_local_gguf_weights(quant=quant, inputs=inputs)
    if local_hit is not None:
        return local_hit

    target_name = FILES[quant]
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        from huggingface_hub import hf_hub_download

    # Download into /tmp (or /kaggle/tmp if /tmp lacks >=30 GB free), NEVER /kaggle/working
    tmp_free = shutil.disk_usage("/tmp").free if os.path.isdir("/tmp") else 0
    if tmp_free >= 30 * (1024**3) or not os.path.isdir("/kaggle/tmp"):
        cache_dir = "/tmp/drama3"
    else:
        cache_dir = "/kaggle/tmp/drama3"
    os.makedirs(cache_dir, exist_ok=True)
    path = hf_hub_download(REPO, target_name, revision=REVISION, local_dir=cache_dir)
    return path, f"downloaded:{cache_dir}"


def bootstrap_cuda12_libs(binary: str | None = None) -> str:
    """Resolve, install if needed, preload, and ldconfig CUDA 12 libs for speech.cpp & faster-whisper."""
    import ctypes
    import site

    def _scan_dirs() -> list[str]:
        candidates = [str(Path(binary).parent)] if binary else []
        roots: list[str] = []
        try:
            roots.extend(site.getsitepackages())
        except Exception:
            pass
        roots.extend(glob.glob("/usr/local/lib/python*/dist-packages"))
        roots.extend(glob.glob("/usr/local/lib/python*/site-packages"))
        for root in dict.fromkeys(roots):
            candidates.extend(sorted(glob.glob(f"{root}/nvidia/*/lib")))
        candidates.extend(sorted(glob.glob("/usr/local/cuda-12*/lib64")))
        candidates.extend(sorted(glob.glob("/usr/local/cuda*/lib64")))
        cur = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]
        out: list[str] = []
        for p in candidates + cur:
            if p and os.path.isdir(p) and p not in out:
                out.append(p)
        return out

    def _find_soname(dirs: list[str], name: str) -> str | None:
        for d in dirs:
            cand = Path(d) / name
            if cand.exists():
                return str(cand)
        return None

    dirs = _scan_dirs()
    needed = {
        "libcudart.so.12": "nvidia-cuda-runtime-cu12",
        "libcublasLt.so.12": "nvidia-cublas-cu12",
        "libcublas.so.12": "nvidia-cublas-cu12",
    }
    pkgs = sorted({pkg for so, pkg in needed.items() if _find_soname(dirs, so) is None})
    if binary:
        try:
            env = dict(os.environ, LD_LIBRARY_PATH=":".join(dirs))
            res = subprocess.run(["ldd", binary], capture_output=True, text=True, env=env)
            missing = [line.strip() for line in res.stdout.splitlines() if "not found" in line]
        except Exception:
            missing = []
        pkg_map = {
            "libcudart": "nvidia-cuda-runtime-cu12",
            "libcublas": "nvidia-cublas-cu12",
            "libcurand": "nvidia-curand-cu12",
            "libcusparse": "nvidia-cusparse-cu12",
            "libcufft": "nvidia-cufft-cu12",
        }
        pkgs = sorted(set(pkgs) | {pkg for m in missing for key, pkg in pkg_map.items() if key in m})

    if pkgs:
        log_step("install_cuda12_libs", packages=pkgs)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", *pkgs], check=True)
        dirs = _scan_dirs()

    # Symlink into /usr/local/lib + ldconfig and RTLD_GLOBAL preload so in-process dlopen (ctranslate2) succeeds
    rtld_global = getattr(ctypes, "RTLD_GLOBAL", 0)
    preloaded = []
    for d in dirs:
        if "/nvidia/" in d or "/cuda" in d:
            for so in sorted(Path(d).glob("*.so*")):
                target = Path("/usr/local/lib") / so.name
                if not target.exists():
                    try:
                        target.symlink_to(so)
                    except OSError:
                        pass
    if shutil.which("ldconfig"):
        subprocess.run(["ldconfig"], check=False, capture_output=True)
    for so in ("libcudart.so.12", "libcublasLt.so.12", "libcublas.so.12"):
        p = _find_soname(dirs, so)
        if p:
            try:
                ctypes.CDLL(p, mode=rtld_global)
                preloaded.append(so)
            except OSError:
                pass
    if binary is None and preloaded:
        log_step("cuda12_libs_ready", preloaded=preloaded)

    ld_path = ":".join(dirs)
    os.environ["LD_LIBRARY_PATH"] = ld_path
    return ld_path


class Drama3Runner:
    def __init__(self, quant: str = DEFAULT_QUANT) -> None:
        self.quant = quant
        self.lock = asyncio.Lock()
        self.voices: dict[str, str] = {}
        self.sample_rate = 44100
        self._ids = 0
        self.proc: asyncio.subprocess.Process | None = None
        self.binary = ""
        self.model = ""
        self.model_source = ""
        self._env: dict[str, str] | None = None

    async def start(self) -> None:
        if self.proc is not None:
            return
        self.binary = find_speech_binary()
        ld_path = bootstrap_cuda12_libs(self.binary)
        self.model, self.model_source = resolve_gguf_weights(self.quant)
        env = dict(os.environ, SPEECH_NO_UPDATE_CHECK="1")
        env["LD_LIBRARY_PATH"] = ld_path
        fraction = float(os.environ.get("JUMBO_GPU_MEMORY_FRACTION", "0.80"))
        env["SPEECH_GPU_MEMORY_FRACTION"] = os.environ.get("JUMBO_GPU_MEMORY_FRACTION", "0.80")
        env["SPEECH_GPU_FRACTION"] = f"{max(0.1, fraction - GPU_MARGIN):.2f}"
        cards = len([c for c in os.environ.get("CUDA_VISIBLE_DEVICES", "").split(",") if c.strip()])
        device = "CUDA0" if cards else "cpu"
        if cards > 1:
            env["SPEECH_DRAMA3_SECOND_DEVICE"] = "CUDA1"
        threads = os.environ.get("OMP_NUM_THREADS", "3")
        self._env = env
        self.proc = await asyncio.create_subprocess_exec(
            self.binary, "worker", self.model, "--device", device, "--threads", threads,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, env=env, limit=64 << 20,
        )
        ready = await self._read()
        if ready.get("type") != "ready":
            raise RuntimeError(f"speech.cpp worker failed to start: {ready}")
        self.sample_rate = int(ready.get("model", {}).get("sample_rate", self.sample_rate))

    async def _read(self) -> dict:
        assert self.proc and self.proc.stdout
        line = await self.proc.stdout.readline()
        if not line:
            raise RuntimeError("speech.cpp worker exited unexpectedly")
        return json.loads(line)

    async def _request(self, msg: dict) -> tuple[dict, list[bytes]]:
        assert self.proc and self.proc.stdin
        self._ids += 1
        msg["id"] = rid = f"r{self._ids}"
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()
        chunks: list[bytes] = []
        while True:
            out = await self._read()
            if out.get("id") is None and out.get("type") == "error":
                raise RuntimeError(f"speech.cpp refused {msg['type']}: {out.get('error')}")
            if out.get("id") != rid:
                continue
            kind = out.get("type")
            if kind == "chunk":
                chunks.append(base64.b64decode(out["pcm"]))
            elif kind in ("end", "error", "cancelled"):
                if kind != "end":
                    raise RuntimeError(f"speech.cpp {msg['type']}: {out.get('error') or kind}")
                return out, chunks

    async def _voice(self, path: str) -> str:
        if path not in self.voices:
            name = f"v{len(self.voices)}"
            await self._request({"type": "add_voice", "name": name, "path": path})
            self.voices[path] = name
        return self.voices[path]

    async def speak(self, text: str, out: str, voice: str | None = None, seed: int | None = None) -> dict:
        async with self.lock:
            await self.start()
            vname = await self._voice(voice) if voice else "none"
            msg: dict = {"type": "synthesize", "text": text, "voice": vname}
            if seed is not None:
                msg["seed"] = int(seed)
            end, chunks = await self._request(msg)
            seconds = write_pcm(out, np.frombuffer(b"".join(chunks), "<i2"), self.sample_rate)
            return {
                "duration": round(seconds, 4),
                "sample_rate": self.sample_rate,
                "stop": end.get("stop"),
                "seed": end.get("seed"),
            }

    async def enroll(self, ref_audio: str, ref_text: str, out: str) -> str:
        async with self.lock:
            await self.start()
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            proc = await asyncio.create_subprocess_exec(
                self.binary, "voice", self.model, ref_audio, "--transcript", ref_text, out,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=self._env,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode:
                raise RuntimeError("speech voice enroll failed: " + stdout.decode(errors="replace")[-800:])
            self.voices.pop(out, None)
            return out


# ---------------------------------------------------------------------------
# Input / Catalog Loaders & GPU / Whisper Setup
# ---------------------------------------------------------------------------


def _decode_inline_b64(val: str) -> dict:
    if val.startswith("z:"):
        raw = zlib.decompress(base64.b64decode(val[2:])).decode("utf-8")
    else:
        raw = base64.b64decode(val).decode("utf-8")
    return json.loads(raw)


def load_storyboards() -> list[dict]:
    """Load 1 or more ordered storyboards from mounted datasets, inline payload, or local workspace."""
    loaded: list[dict] = []
    seen_ids: set[str] = set()

    def _add(obj: dict) -> None:
        cid = str(obj.get("chapter_id") or "")
        if cid and cid in seen_ids:
            return
        if cid:
            seen_ids.add(cid)
        loaded.append(obj)

    for pat in ("/kaggle/input/**/storyboards/*.json", "./storyboards/*.json"):
        for match in sorted(glob.glob(pat, recursive=True)):
            if os.path.isfile(match):
                _add(json.loads(Path(match).read_text(encoding="utf-8-sig")))

    for match in sorted(glob.glob("/kaggle/input/**/storyboard.json", recursive=True)):
        if os.path.isfile(match):
            _add(json.loads(Path(match).read_text(encoding="utf-8-sig")))

    if not INLINE_STORYBOARDS_B64.startswith("__INLINE_"):
        items = _decode_inline_b64(INLINE_STORYBOARDS_B64)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    _add(item)

    if not INLINE_STORYBOARD_B64.startswith("__INLINE_"):
        _add(_decode_inline_b64(INLINE_STORYBOARD_B64))

    local = Path("storyboard.json")
    if local.is_file():
        _add(json.loads(local.read_text(encoding="utf-8-sig")))

    if not loaded:
        raise FileNotFoundError("No storyboard.json found in /kaggle/input/**, INLINE_STORYBOARDS_B64, or ./")
    return loaded


def load_storyboard() -> dict:
    return load_storyboards()[0]


def load_catalog() -> dict:
    files = sorted(glob.glob("/kaggle/input/**/audio-catalog.json", recursive=True))
    if files:
        return json.loads(Path(files[0]).read_text(encoding="utf-8-sig"))
    if not INLINE_CATALOG_B64.startswith("__INLINE_"):
        return _decode_inline_b64(INLINE_CATALOG_B64)
    return DEFAULT_CATALOG


def setup_gpu_env() -> int:
    try:
        out = subprocess.check_output(["nvidia-smi", "-L"], text=True).strip()
        gpus = [line for line in out.splitlines() if line.strip().startswith("GPU ")]
    except Exception:
        gpus = []
    if len(gpus) >= 2:
        os.environ["CUDA_VISIBLE_DEVICES"] = "0,1"
    elif len(gpus) == 1:
        os.environ["CUDA_VISIBLE_DEVICES"] = "0"
    os.environ["JUMBO_GPU_MEMORY_FRACTION"] = "0.80"
    os.environ["OMP_NUM_THREADS"] = "3"
    return len(gpus)


def _extract_tar_to(tar_path: str | Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "r") as tf:
        tf.extractall(dest_dir)
    return dest_dir


def _install_faster_whisper_from_cache(input_root: str | Path, work_root: str | Path) -> bool:
    """Install faster-whisper==1.1.1 offline from whisper_wheels.tar (or wheelhouse dir) when attached."""
    wheel_tars = sorted(glob.glob(f"{input_root}/**/whisper_wheels.tar", recursive=True))
    wheels_dir: Path | None = None
    if wheel_tars:
        try:
            wheels_dir = _extract_tar_to(wheel_tars[0], Path(work_root) / "whisper_wheels")
        except Exception as exc:
            REPORT["warnings"].append(f"whisper_wheels.tar extraction failed, falling back to PyPI: {exc}")
            wheels_dir = None
    if wheels_dir is None:
        wheel_dirs = sorted(glob.glob(f"{input_root}/**/whisper_wheels", recursive=True))
        for cand in wheel_dirs:
            if Path(cand).is_dir() and list(Path(cand).glob("*.whl")):
                wheels_dir = Path(cand)
                break
    if wheels_dir is not None and any(wheels_dir.rglob("*.whl")):
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--no-index", "--find-links", str(wheels_dir), "faster-whisper==1.1.1"],
                check=True,
            )
            return True
        except Exception as exc:
            REPORT["warnings"].append(f"Offline faster-whisper wheel install failed, falling back to PyPI: {exc}")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "faster-whisper==1.1.1"], check=True)
    return False


def _resolve_whisper_model_source(input_root: str | Path, work_root: str | Path) -> tuple[str, bool]:
    """Return (model_arg, local_files_only) preferring cached whisper_large_v3.tar or extracted dir."""
    tar_matches = sorted(glob.glob(f"{input_root}/**/whisper_large_v3.tar", recursive=True))
    if tar_matches:
        try:
            extract_dir = _extract_tar_to(tar_matches[0], Path(work_root) / "whisper_large_v3")
            if (extract_dir / "model.bin").is_file():
                return str(extract_dir), True
            nested = next(extract_dir.rglob("model.bin"), None)
            if nested is not None and nested.is_file():
                return str(nested.parent), True
        except Exception as exc:
            REPORT["warnings"].append(f"whisper_large_v3.tar extraction failed, falling back to online load: {exc}")

    for dir_match in sorted(glob.glob(f"{input_root}/**/whisper_large_v3", recursive=True)):
        cand = Path(dir_match)
        if cand.is_dir() and (cand / "model.bin").is_file():
            return str(cand), True

    return "large-v3", False


def load_whisper(gpu_count: int, input_root: str | Path = "/kaggle/input", work_root: str | Path = "/tmp"):
    t_load = time.time()
    bootstrap_cuda12_libs()
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        _install_faster_whisper_from_cache(input_root, work_root)
        from faster_whisper import WhisperModel

    model_source, local_only = _resolve_whisper_model_source(input_root, work_root)
    whisper_kwargs = {"local_files_only": True} if local_only else {}

    asr = None
    if gpu_count >= 1:
        dev_idx = 1 if gpu_count >= 2 else 0
        try:
            # Place Whisper on GPU 1 BEFORE Drama3Runner starts so speech.cpp accounts for its VRAM
            asr = WhisperModel(model_source, device="cuda", device_index=dev_idx, compute_type="int8_float16", **whisper_kwargs)
            whisper_words(asr, np.zeros(8000, dtype=np.int16), 16000)
        except Exception as exc:
            REPORT["warnings"].append(f"Whisper CUDA fallback to CPU int8: {exc}")
            asr = None

    if asr is None:
        asr = WhisperModel(model_source, device="cpu", compute_type="int8", **whisper_kwargs)

    REPORT["whisper_cache_hit"] = local_only
    REPORT["whisper_load_s"] = round(time.time() - t_load, 2)
    print(f"Whisper ready: whisper_cache_hit={local_only} whisper_load_s={REPORT['whisper_load_s']}", flush=True)
    return asr


def whisper_words(asr, pcm: np.ndarray, rate: int) -> list[list]:
    x = pcm.astype(np.float32) / 32768.0
    x = np.interp(np.arange(0, len(x), rate / 16000.0), np.arange(len(x)), x).astype(np.float32)
    segs, _ = asr.transcribe(
        x, language="hi", beam_size=5, word_timestamps=True,
        vad_filter=False, condition_on_previous_text=False,
    )
    return [[w.start, w.end, w.word, w.probability] for s in segs for w in (s.words or [])]


def build_sfx_lookup(catalog: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for entry in catalog.get("sfx", []):
        path = entry["path"]
        for key in (entry["tag"], entry["filename"], path, path.removeprefix("shared_assets/")):
            out[key] = entry
    return out


def pick_bgm_file(catalog: dict, mood: str) -> str:
    tag = mood.split("_", 1)[0]
    bgms = catalog.get("bgm", [])
    for b in bgms:
        if mood in b.get("mood_tags", []) or tag in b.get("mood_tags", []):
            return b["path"]
    return bgms[0]["path"] if bgms else "shared_assets/bgm/jumbo-brand-music/hybrid_trap_s1003.mp3"


# ---------------------------------------------------------------------------
# Voice Lock + Beat Synthesis Pipeline
# ---------------------------------------------------------------------------


async def ensure_female_voice(runner: Drama3Runner, asr, tmp_dir: Path) -> Path:
    dest = WORK_DIR / "narrator_female.voice.gguf"
    existing = sorted(glob.glob("/kaggle/input/**/narrator_female.voice.gguf", recursive=True))
    if existing:
        shutil.copy2(existing[0], dest)
        REPORT["voice_cache_hit"] = True
        log_step("voice_loaded", source=existing[0], cache_hit=True)
        return dest

    if dest.is_file():
        REPORT["voice_cache_hit"] = True
        log_step("voice_loaded", source=str(dest), cache_hit=True)
        return dest

    REPORT["voice_cache_hit"] = False

    best = None
    sample_prompt = f"[{VOICE_DESIGN}] {VOICE_CALIBRATION_TEXT}"
    for attempt in range(1, ATTEMPTS + 1):
        raw = tmp_dir / f"voice_enroll_{attempt}.wav"
        res = await runner.speak(sample_prompt, str(raw), voice=None, seed=BASE_SEED + attempt - 1)
        pcm, rate = read_pcm(raw)
        trimmed, _, _ = trim_silence(pcm, rate)
        w = whisper_words(asr, trimmed, rate)
        m = hearing_match(VOICE_CALIBRATION_TEXT, w)
        prob = take_problem(VOICE_CALIBRATION_TEXT, trimmed, rate, res.get("stop")) or relaxed_heard_problem(VOICE_CALIBRATION_TEXT, m)
        score = (prob is None, -distance_to_expected(VOICE_CALIBRATION_TEXT, trimmed, rate))
        if best is None or score > best["score"]:
            best = {"pcm": trimmed, "rate": rate, "problem": prob, "heard": m["heard"], "score": score}
        if prob is None:
            break

    ref_wav = tmp_dir / "voice_enroll_ref.wav"
    write_pcm(ref_wav, best["pcm"], best["rate"])
    await runner.enroll(str(ref_wav), VOICE_CALIBRATION_TEXT, str(dest))
    if best["problem"]:
        REPORT["warnings"].append(f"voice enrollment used fallback clip: {best['problem']}")
    log_step("voice_enrolled", path=str(dest), heard=best["heard"], problem=best["problem"])
    return dest


OUTRO_SIGNOFF_TEXT = "I am your dost aur host, signing off."


async def ensure_outro_signoff_wav(runner: Drama3Runner | None, voice_path: Path | None, tmp_dir: Path) -> Path:
    """Synthesize reusable female narrator outro sign-off WAV once if missing."""
    dest = WORK_DIR / "outro_signoff.wav"
    existing = sorted(glob.glob("/kaggle/input/**/outro_signoff.wav", recursive=True))
    if existing:
        shutil.copy2(existing[0], dest)
        log_step("outro_wav_loaded", source=existing[0])
        return dest
    if dest.is_file():
        return dest

    if DRY_SYNTH or runner is None or voice_path is None:
        rate = 24000
        t = np.linspace(0.0, 2.6, int(rate * 2.6), endpoint=False, dtype=np.float32)
        pcm = (0.12 * np.sin(2.0 * np.pi * 240.0 * t)).astype(np.float32)
        write_pcm(dest, pcm, rate)
        log_step("outro_wav_created", path=str(dest), dry_synth=True)
        return dest

    raw = tmp_dir / "outro_raw.wav"
    prompt = f"[warm, calm] {OUTRO_SIGNOFF_TEXT}"
    await runner.speak(prompt, str(raw), voice=str(voice_path), seed=BASE_SEED)
    pcm, rate = read_pcm(raw)
    trimmed, _, _ = trim_silence(pcm, rate)
    paced = apply_tempo(trimmed, rate)
    write_pcm(dest, paced, rate)
    log_step("outro_wav_created", path=str(dest), duration_s=round(len(paced) / rate, 3))
    return dest


def beat_spoken_prompt(beat: dict) -> tuple[str, str]:
    """Return (directed_text_with_single_cue, plain_fallback_text)."""
    raw = beat["narration"].strip()
    body = _LEADING_CUE_RE.sub("", raw).strip()
    if raw.startswith("[") and "]" in raw:
        directed = raw
    else:
        voice = beat.get("voice") or {}
        directed = format_cue(beat.get("emotion"), voice.get("tone"), voice.get("pace")) + raw
    return directed, plain_text(body or raw)


async def synthesize_beat(
    runner: Drama3Runner, asr, voice_path: Path, beat: dict, tmp_dir: Path
) -> tuple[np.ndarray, int, dict]:
    bid = beat["beat_id"]
    directed_text, plain_fallback = beat_spoken_prompt(beat)
    best: dict | None = None
    tried = 0

    for attempt in range(1, ATTEMPTS + PLAIN_ATTEMPTS + 1):
        tried = attempt
        is_plain = attempt > ATTEMPTS
        text_to_speak = plain_fallback if is_plain else directed_text
        seed = BASE_SEED + attempt - 1
        raw_path = tmp_dir / f"{bid}.{attempt}.raw.wav"

        res = await runner.speak(text_to_speak, str(raw_path), voice=str(voice_path), seed=seed)
        pcm, rate = read_pcm(raw_path)
        trimmed, head, tail = trim_silence(pcm, rate)

        words = whisper_words(asr, trimmed, rate)
        trimmed, words, cal_cut_s, prob_leak = resolve_calibration_leak(plain_fallback, trimmed, rate, words)
        if cal_cut_s > 0.0:
            trimmed, head_after_cal, _ = trim_silence(trimmed, rate)
            shift_s = head_after_cal / rate
            if shift_s > 0.0:
                words = [
                    [round(max(0.0, float(w[0]) - shift_s), 4), round(max(0.0, float(w[1]) - shift_s), 4), *w[2:]]
                    for w in words
                ]
        match = hearing_match(plain_fallback, words)
        cut_s = cal_cut_s
        line_cut_s = 0.0
        clip_dur = len(trimmed) / rate
        if match["start"] is not None and match["heard"] >= 0.45 and (
            match["start"] > 0.45 or match.get("leading_unmatched", 0) >= 2 or (clip_dur - match["end"]) > 1.0
        ):
            trimmed, line_cut_s = cut_to_line(trimmed, rate, match, text=plain_fallback, words=words)
            trimmed, _, _ = trim_silence(trimmed, rate)
            cut_s = round(cal_cut_s + line_cut_s, 3)

        prob_basic = take_problem(plain_fallback, trimmed, rate, res.get("stop"))
        prob_asr = relaxed_heard_problem(plain_fallback, match)
        prob_sanity = trim_sanity_problem(plain_fallback, trimmed, rate, cut_s)
        problem = prob_leak or prob_basic or prob_asr or prob_sanity
        score = (
            prob_leak is None,
            prob_basic is None,
            prob_asr is None,
            prob_sanity is None,
            match["heard"],
            -match["extra"],
            -abs(float(match.get("dup_ratio", 1.0)) - 1.0),
            -distance_to_expected(plain_fallback, trimmed, rate),
        )
        candidate = {
            "pcm": trimmed,
            "rate": rate,
            "seed": res.get("seed", seed),
            "plain": is_plain,
            "trimmed_s": round((head + tail) / rate, 3),
            "cut_s": cut_s,
            "heard": match["heard"],
            "extra": match["extra"],
            "asr": " ".join(str(x[2]).strip() for x in words),
            "problem": problem,
            "score": score,
        }
        if best is None or candidate["score"] > best["score"]:
            best = candidate
        if problem is None:
            break
        REPORT["retry_count"] += 1

    assert best is not None
    if best["plain"]:
        REPORT["plain_fallbacks"] += 1
    if best["problem"]:
        REPORT["warnings"].append(f"{bid}: kept best of {tried} attempts ({best['problem']})")

    tight_pcm, tightened_s = tighten_pauses(best["pcm"], best["rate"])
    paced_pcm = apply_tempo(tight_pcm, best["rate"], TEMPO_FACTOR)
    out_wav = BEATS_DIR / f"{bid}.wav"
    audio_dur = write_pcm(out_wav, paced_pcm, best["rate"])

    meta = {
        "beat_id": bid,
        "attempts": tried,
        "seed": best["seed"],
        "plain": best["plain"],
        "audio_duration_s": round(audio_dur, 4),
        "trimmed_s": best["trimmed_s"],
        "cut_s": best["cut_s"],
        "tightened_s": tightened_s,
        "heard": best["heard"],
        "extra": best["extra"],
        "asr": best["asr"],
        "problem": best["problem"],
    }
    return paced_pcm, best["rate"], meta


def stitch_beats_and_build_timeline(
    storyboard: dict,
    beat_pcms: list[tuple[dict, np.ndarray, int, dict]],
    catalog: dict,
    work_dir: Path,
    beat_pause_s: float = BEAT_PAUSE_S,
    min_beat_seconds: float = MIN_BEAT_SECONDS,
) -> tuple[dict, float, int]:
    """Stitch ordered beat PCMs with pauses/slot floors and build TimelineDoc JSON."""
    work_dir.mkdir(parents=True, exist_ok=True)
    beats_dir = work_dir / "beats"
    beats_dir.mkdir(parents=True, exist_ok=True)
    sfx_lookup = build_sfx_lookup(catalog)

    stitched_chunks: list[np.ndarray] = []
    timeline_beats: list[dict] = []
    bgm_segments: list[dict] = []
    cursor_samples = 0
    sample_rate = 44100

    for beat, paced_pcm, rate, meta in beat_pcms:
        sample_rate = rate
        audio_dur = len(paced_pcm) / rate
        beat_wav = beats_dir / f"{beat['beat_id']}.wav"
        if not beat_wav.is_file():
            write_pcm(beat_wav, paced_pcm, rate)

        pause_samples = int(round(beat_pause_s * rate))
        min_slot_samples = int(round(min_beat_seconds * rate))
        slot_samples = max(len(paced_pcm) + pause_samples, min_slot_samples)
        pad_samples = slot_samples - len(paced_pcm)

        stitched_chunks.append(paced_pcm)
        if pad_samples > 0:
            stitched_chunks.append(np.zeros(pad_samples, dtype="<i2"))

        start_ms = int(round(cursor_samples * 1000.0 / rate))
        end_ms = int(round((cursor_samples + slot_samples) * 1000.0 / rate))
        duration_s = round((end_ms - start_ms) / 1000.0, 4)
        cursor_samples += slot_samples

        sfx_triggers = []
        for sfx_item in beat.get("sfx", []):
            if isinstance(sfx_item, str):
                cue_ref, offset_s, gain_override = sfx_item, 0.0, None
            else:
                cue_ref = sfx_item["cue"]
                offset_s = float(sfx_item.get("offset_s", 0.0))
                gain_override = sfx_item.get("gain_db")
            entry = sfx_lookup[cue_ref]
            lead_s = float(entry.get("lead_s", 0.0))
            gain_db = float(entry.get("gain_db", 0.0) if gain_override is None else gain_override)
            trigger_ms = max(0, start_ms + int(round(offset_s * 1000.0)) - int(round(lead_s * 1000.0)))
            sfx_triggers.append({
                "cue": cue_ref,
                "file_path": entry["path"],
                "trigger_ms": trigger_ms,
                "lead_s": lead_s,
                "gain_db": gain_db,
            })

        timeline_beats.append({
            "beat_id": beat["beat_id"],
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_s": duration_s,
            "audio_clip_path": f"beats/{beat['beat_id']}.wav",
            "audio_duration_s": round(audio_dur, 4),
            "sfx_triggers": sfx_triggers,
        })

        mood = beat.get("bgm_mood", "action_hype")
        bgm_path = pick_bgm_file(catalog, mood)
        if bgm_segments and bgm_segments[-1]["mood"] == mood and bgm_segments[-1]["file_path"] == bgm_path:
            bgm_segments[-1]["end_ms"] = end_ms
        else:
            bgm_segments.append({"mood": mood, "file_path": bgm_path, "start_ms": start_ms, "end_ms": end_ms})

        meta.update(
            start_ms=start_ms,
            end_ms=end_ms,
            start_s=round(start_ms / 1000.0, 3),
            end_s=round(end_ms / 1000.0, 3),
            duration_s=duration_s,
        )

    full_pcm = np.concatenate(stitched_chunks) if stitched_chunks else np.zeros(0, dtype="<i2")
    total_s = write_pcm(work_dir / "voice.wav", full_pcm, sample_rate)
    total_duration_ms = int(round(len(full_pcm) * 1000.0 / sample_rate))
    if bgm_segments:
        bgm_segments[-1]["end_ms"] = max(bgm_segments[-1]["end_ms"], total_duration_ms)

    timeline_doc = {
        "schema_version": 1,
        "chapter_number": int(storyboard["chapter_number"]),
        "chapter_id": storyboard["chapter_id"],
        "fps": 30,
        "total_duration_ms": total_duration_ms,
        "bgm_segments": bgm_segments,
        "beats": timeline_beats,
    }
    (work_dir / "timeline.json").write_text(
        json.dumps(timeline_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return timeline_doc, total_s, sample_rate


def _utc_iso(ts: float | None = None) -> str:
    import datetime

    dt = datetime.datetime.fromtimestamp(ts if ts is not None else time.time(), tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_worker_kaggle_token(input_root: str | Path = "/kaggle/input") -> str | None:
    """Resolve Kaggle token: /kaggle/input/manga-editor-kaggle-auth -> any input token -> Secrets -> env."""
    root = Path(input_root)
    priority_file = root / "manga-editor-kaggle-auth" / "access_token"
    if priority_file.is_file():
        tok = priority_file.read_text(encoding="utf-8-sig").strip()
        if tok:
            return tok
    if root.is_dir():
        for pat in (f"{root}/**/access_token", f"{root}/**/kaggle_token"):
            for match in sorted(glob.glob(pat, recursive=True)):
                if os.path.isfile(match):
                    tok = Path(match).read_text(encoding="utf-8-sig").strip()
                    if tok:
                        return tok
    try:
        from kaggle_secrets import UserSecretsClient  # type: ignore

        secret = UserSecretsClient().get_secret("KAGGLE_API_TOKEN")
        if secret:
            return str(secret).strip()
    except Exception:
        pass
    if os.environ.get("KAGGLE_API_TOKEN"):
        return os.environ["KAGGLE_API_TOKEN"].strip()
    return None


class TwoWayExchange:
    """Tunnel-free queue reader & status/output publisher via Kaggle Datasets or local transport dir."""

    def __init__(self, queue_ref: str, status_ref: str, transport_dir: str = "", token: str | None = None) -> None:
        self.queue_ref = queue_ref
        self.status_ref = status_ref
        self.local_root = Path(transport_dir) if transport_dir else None
        self.token = token or (None if self.local_root else resolve_worker_kaggle_token())
        self.status_doc: dict = {
            "schema_version": 1,
            "session_state": "running",
            "event": "init",
            "active_chapter": None,
            "updated_at": _utc_iso(),
            "hold_idle_seconds": HOLD_IDLE_SECONDS,
            "hold_expires_at": None,
            "idle_seconds_left": 0.0,
            "chapters": {},
        }
        self._published_files: dict[str, Path] = {}
        self._seen_queue_version: int = 0

    def enabled(self) -> bool:
        return bool(self.local_root or (self.queue_ref and self.token) or (self.status_ref and self.token))

    def _kaggle_post(self, service: str, method: str, body: dict, raw_bytes: bool = False):
        import urllib.request

        req = urllib.request.Request(
            f"{KAGGLE_API}/{service}/{method}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = resp.read()
            return payload if raw_bytes else json.loads(payload.decode("utf-8") or "{}")

    def _download_kaggle_file(self, dataset_ref: str, file_name: str) -> bytes | None:
        import urllib.error

        owner, slug = dataset_ref.split("/", 1)
        try:
            return self._kaggle_post(
                "datasets.DatasetApiService",
                "DownloadDataset",
                {"ownerSlug": owner, "datasetSlug": slug, "fileName": file_name, "raw": True},
                raw_bytes=True,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 403, 404):
                return None
            raise

    def _upload_kaggle_status(self, file_map: dict[str, bytes]) -> None:
        import urllib.request

        if not (self.status_ref and self.token and "/" in self.status_ref):
            return
        owner, slug = self.status_ref.split("/", 1)
        tokens = []
        for fname, data in file_map.items():
            start = self._kaggle_post(
                "blobs.BlobApiService",
                "StartBlobUpload",
                {"type": "DATASET", "name": fname, "contentLength": len(data)},
            )
            req = urllib.request.Request(start["createUrl"], data=data, method="PUT")
            with urllib.request.urlopen(req, timeout=180) as resp:
                if resp.status not in (200, 201):
                    raise RuntimeError(f"Status blob PUT failed for {fname}: HTTP {resp.status}")
            tokens.append({"token": start["token"]})
        try:
            res = self._kaggle_post(
                "datasets.DatasetApiService",
                "CreateDatasetVersion",
                {
                    "ownerSlug": owner,
                    "datasetSlug": slug,
                    "body": {"versionNotes": f"status:{self.status_doc['event']}", "deleteOldVersions": True, "files": tokens},
                },
            )
        except Exception:
            res = self._kaggle_post(
                "datasets.DatasetApiService",
                "CreateDataset",
                {
                    "ownerSlug": owner,
                    "slug": slug,
                    "title": slug,
                    "licenseName": "CC0-1.0",
                    "isPrivate": True,
                    "files": tokens,
                },
            )
        if res.get("error"):
            REPORT["warnings"].append(f"status push warning: {res['error']}")

    def register_chapter_outputs(self, chapter_id: str, ch_dir: Path, voice_path: Path | None = None) -> None:
        # Option A: Kaggle status updates stay strictly lightweight (status.json + timeline.json + report.json);
        # heavy voice.wav & narrator_female.voice.gguf stay in /kaggle/working/outputs/ch_NNNN/ for Phase 5B.
        for src_name, dst_name in (
            ("timeline.json", f"{chapter_id}_timeline.json"),
            ("report.json", f"{chapter_id}_report.json"),
        ):
            p = ch_dir / src_name
            if p.is_file():
                self._published_files[dst_name] = p

    def publish_status(self, event: str, session_state: str, **fields) -> None:
        self.status_doc["event"] = event
        self.status_doc["session_state"] = session_state
        self.status_doc["updated_at"] = _utc_iso()
        for k, v in fields.items():
            self.status_doc[k] = v

        status_bytes = json.dumps(self.status_doc, ensure_ascii=False, indent=2).encode("utf-8")
        # Always write a local copy under WORK_DIR for log inspection & fallback
        (WORK_DIR / "status.json").write_bytes(status_bytes)

        if self.local_root is not None:
            st_dir = self.local_root / "status"
            st_dir.mkdir(parents=True, exist_ok=True)
            for fname, src in self._published_files.items():
                dst = st_dir / fname
                if src.is_file() and (not dst.is_file() or dst.stat().st_size != src.stat().st_size):
                    shutil.copy2(src, dst)
            tmp_st = st_dir / "status.json.tmp"
            tmp_st.write_bytes(status_bytes)
            for _ in range(8):
                try:
                    tmp_st.replace(st_dir / "status.json")
                    break
                except PermissionError:
                    time.sleep(0.05)
            else:
                (st_dir / "status.json").write_bytes(status_bytes)
            return

        if self.status_ref and self.token:
            file_map = {"status.json": status_bytes}
            # Include lightweight chapter JSON artifacts (never .wav or .gguf) alongside status snapshots
            for fname, src in self._published_files.items():
                if fname.endswith((".wav", ".gguf")):
                    continue
                if src.is_file():
                    file_map[fname] = src.read_bytes()
            try:
                self._upload_kaggle_status(file_map)
            except Exception as exc:
                REPORT["warnings"].append(f"publish_status({event}) failed: {exc}")

    def mark_picked_up(self, storyboard: dict, total_beats: int) -> None:
        ch_id = storyboard["chapter_id"]
        self.status_doc["chapters"][ch_id] = {
            "state": "running",
            "total_beats": total_beats,
            "picked_up_at": _utc_iso(),
        }
        self.publish_status("picked_up", "running", active_chapter=ch_id, hold_expires_at=None, idle_seconds_left=0.0)
        log_step("status_picked_up", chapter_id=ch_id, total_beats=total_beats)

    def mark_completed(self, chapter_id: str, duration_s: float, retries: int, plain_fallbacks: int, warnings_count: int, ch_dir: Path, voice_path: Path | None) -> None:
        prev = self.status_doc["chapters"].get(chapter_id, {})
        self.status_doc["chapters"][chapter_id] = {
            **prev,
            "state": "completed",
            "duration_s": round(duration_s, 3),
            "retries": int(retries),
            "plain_fallbacks": int(plain_fallbacks),
            "warnings": int(warnings_count),
            "voice_file": f"{chapter_id}_voice.wav",
            "timeline_file": f"{chapter_id}_timeline.json",
            "report_file": f"{chapter_id}_report.json",
            "completed_at": _utc_iso(),
        }
        self.register_chapter_outputs(chapter_id, ch_dir, voice_path)
        self.publish_status("completed", "running", active_chapter=chapter_id, last_completed=chapter_id)
        log_step("status_completed", chapter_id=chapter_id, duration_s=round(duration_s, 3), retries=retries)

    def poll_next_storyboard(self, rendered: set[str]) -> dict | None:
        """Return next unrendered storyboard dict from queue dataset or local transport dir."""
        if self.local_root is not None:
            q_dir = self.local_root / "queue"
            if not q_dir.is_dir():
                return None
            q_file = q_dir / "queue.json"
            if q_file.is_file():
                q_data = json.loads(q_file.read_text(encoding="utf-8-sig"))
                for item in q_data.get("chapters", []):
                    ch_id = item["chapter_id"]
                    if ch_id in rendered:
                        continue
                    sb_path = q_dir / item.get("storyboard_file", f"{ch_id}_storyboard.json")
                    if sb_path.is_file():
                        return json.loads(sb_path.read_text(encoding="utf-8-sig"))
            for p in sorted(q_dir.glob("*storyboard*.json")):
                sb = json.loads(p.read_text(encoding="utf-8-sig"))
                if sb.get("chapter_id") and sb["chapter_id"] not in rendered:
                    return sb
            return None

        if not (self.queue_ref and self.token and "/" in self.queue_ref):
            return None
        raw_q = self._download_kaggle_file(self.queue_ref, "queue.json")
        if raw_q:
            q_data = json.loads(raw_q.decode("utf-8-sig"))
            for item in q_data.get("chapters", []):
                ch_id = item["chapter_id"]
                if ch_id in rendered:
                    continue
                sb_name = item.get("storyboard_file", f"{ch_id}_storyboard.json")
                raw_sb = self._download_kaggle_file(self.queue_ref, sb_name)
                if raw_sb:
                    return json.loads(raw_sb.decode("utf-8-sig"))
        raw_single = self._download_kaggle_file(self.queue_ref, "storyboard.json")
        if raw_single:
            sb = json.loads(raw_single.decode("utf-8-sig"))
            if sb.get("chapter_id") and sb["chapter_id"] not in rendered:
                return sb
        return None


def _synthesize_dry_beat(beat: dict, beats_dir: Path) -> tuple[np.ndarray, int, dict]:
    """Fast CPU-only deterministic PCM generator when MANGA_DRY_SYNTH=1."""
    rate = 44100
    dur = max(1.6, min(2.4, expected_seconds(beat.get("narration", "")) * 0.35 + 1.5))
    t = np.arange(int(round(rate * dur)), dtype=np.float32) / rate
    pcm = (np.sin(2.0 * np.pi * 240.0 * t) * 4000.0).astype("<i2")
    write_pcm(beats_dir / f"{beat['beat_id']}.wav", pcm, rate)
    meta = {
        "beat_id": beat["beat_id"],
        "attempts": 1,
        "seed": BASE_SEED,
        "plain": False,
        "audio_duration_s": round(len(pcm) / rate, 4),
        "trimmed_s": 0.0,
        "cut_s": 0.0,
        "tightened_s": 0.0,
        "heard": 1.0,
        "extra": 0.0,
        "asr": "dry_synth",
        "problem": None,
    }
    return pcm, rate, meta


async def process_chapter(
    storyboard: dict,
    catalog: dict,
    runner: Drama3Runner | None,
    asr,
    voice_path: Path | None,
    tmp_dir: Path,
    exchange: TwoWayExchange,
    mirror_root: bool = False,
) -> Path:
    """Synthesize a single chapter, write outputs/<chapter_id>/, and emit picked_up/completed."""
    chapter_id = storyboard["chapter_id"]
    all_beats = storyboard["beats"]
    beats_to_run = all_beats[:MAX_BEATS] if MAX_BEATS else all_beats

    ch_dir = WORK_DIR / "outputs" / chapter_id
    ch_beats_dir = ch_dir / "beats"
    ch_beats_dir.mkdir(parents=True, exist_ok=True)

    REPORT["chapter_id"] = chapter_id
    REPORT["max_beats"] = MAX_BEATS
    REPORT["retry_count"] = 0
    REPORT["plain_fallbacks"] = 0
    REPORT["warnings"] = []
    REPORT["beats"] = []

    exchange.mark_picked_up(storyboard, len(beats_to_run))
    log_step(
        "chapter_start",
        chapter_id=chapter_id,
        beats=len(beats_to_run),
        total_storyboard_beats=len(all_beats),
        max_beats=MAX_BEATS,
    )

    beat_pcms: list[tuple[dict, np.ndarray, int, dict]] = []
    for idx, beat in enumerate(beats_to_run, start=1):
        if DRY_SYNTH or runner is None:
            paced_pcm, rate, meta = _synthesize_dry_beat(beat, ch_beats_dir)
        else:
            paced_pcm, rate, meta = await synthesize_beat(runner, asr, voice_path, beat, tmp_dir)
            src_bw = BEATS_DIR / f"{beat['beat_id']}.wav"
            if src_bw.is_file():
                shutil.copy2(src_bw, ch_beats_dir / f"{beat['beat_id']}.wav")
        beat_pcms.append((beat, paced_pcm, rate, meta))
        REPORT["beats"].append(meta)
        if idx % 5 == 0 or idx == len(beats_to_run):
            elapsed_s = sum(max(len(p) / r + BEAT_PAUSE_S, MIN_BEAT_SECONDS) for _, p, r, _ in beat_pcms)
            log_step("progress", chapter_id=chapter_id, done=idx, total=len(beats_to_run), elapsed_audio_s=round(elapsed_s, 2))
        else:
            save_report(ch_dir)

    timeline_doc, total_s, sample_rate = stitch_beats_and_build_timeline(
        storyboard, beat_pcms, catalog, ch_dir
    )
    REPORT["total_duration_s"] = round(total_s, 3)
    REPORT["beat_count"] = len(timeline_doc["beats"])
    REPORT["sample_rate"] = sample_rate
    save_report(ch_dir)

    if mirror_root:
        shutil.copy2(ch_dir / "voice.wav", WORK_DIR / "voice.wav")
        shutil.copy2(ch_dir / "timeline.json", WORK_DIR / "timeline.json")
        shutil.copy2(ch_dir / "report.json", WORK_DIR / "report.json")
        BEATS_DIR.mkdir(parents=True, exist_ok=True)
        for bw in ch_beats_dir.glob("*.wav"):
            if not (BEATS_DIR / bw.name).is_file():
                shutil.copy2(bw, BEATS_DIR / bw.name)

    exchange.mark_completed(
        chapter_id,
        total_s,
        REPORT["retry_count"],
        REPORT["plain_fallbacks"],
        len(REPORT["warnings"]),
        ch_dir,
        voice_path,
    )
    log_step(
        "chapter_done",
        chapter_id=chapter_id,
        total_duration_s=round(total_s, 2),
        beat_count=len(timeline_doc["beats"]),
        retry_count=REPORT["retry_count"],
        plain_fallbacks=REPORT["plain_fallbacks"],
        warnings=len(REPORT["warnings"]),
    )
    return ch_dir


async def run_pipeline() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    BEATS_DIR.mkdir(parents=True, exist_ok=True)
    start_watchdog()
    gpu_count = 0 if DRY_SYNTH else setup_gpu_env()
    storyboards = load_storyboards()
    storyboard = storyboards[0]
    catalog = load_catalog()
    exchange = TwoWayExchange(QUEUE_DATASET_REF, STATUS_DATASET_REF, TRANSPORT_DIR)
    log_step(
        "init",
        chapter_id=storyboard["chapter_id"],
        initial_chapters=[s["chapter_id"] for s in storyboards],
        gpus=gpu_count,
        dry_synth=DRY_SYNTH,
        hold_idle_seconds=HOLD_IDLE_SECONDS,
        poll_interval_seconds=POLL_INTERVAL_SECONDS,
        two_way_enabled=exchange.enabled(),
    )

    tmp_dir = Path("/tmp/manga_voice_work")
    tmp_dir.mkdir(parents=True, exist_ok=True)

    if DRY_SYNTH:
        asr, runner = None, None
        attached_ggufs = sorted(glob.glob("/kaggle/input/**/Drama-35B-A3B-v3-*.gguf", recursive=True))
        attached_voices = sorted(glob.glob("/kaggle/input/**/narrator_female.voice.gguf", recursive=True))
        attached_outros = sorted(glob.glob("/kaggle/input/**/outro_signoff.wav", recursive=True))
        attached_whisper = sorted(glob.glob("/kaggle/input/**/whisper_large_v3.tar", recursive=True)) or [
            p for p in sorted(glob.glob("/kaggle/input/**/whisper_large_v3", recursive=True)) if (Path(p) / "model.bin").is_file()
        ]
        REPORT["model_source"] = "attached_dataset" if attached_ggufs else "dry_synth"
        REPORT["cache_hit"] = bool(attached_ggufs)
        REPORT["voice_cache_hit"] = bool(attached_voices)
        REPORT["whisper_cache_hit"] = bool(attached_whisper)
        voice_path = WORK_DIR / "narrator_female.voice.gguf"
        if attached_voices:
            shutil.copy2(attached_voices[0], voice_path)
            log_step("voice_loaded", source=attached_voices[0], cache_hit=True, dry_synth=True)
        else:
            voice_path.write_bytes(b"DRY_VOICE_GGUF")
        if attached_outros:
            shutil.copy2(attached_outros[0], WORK_DIR / "outro_signoff.wav")
            log_step("outro_wav_loaded", source=attached_outros[0], cache_hit=True, dry_synth=True)
        log_step("drama3_ready", quant=DEFAULT_QUANT, model_source=REPORT["model_source"], cache_hit=REPORT["cache_hit"], voice_cache_hit=REPORT["voice_cache_hit"], whisper_cache_hit=REPORT["whisper_cache_hit"], dry_synth=True)
    else:
        if not has_local_drama3_gguf(DEFAULT_QUANT):
            try:
                import huggingface_hub  # noqa: F401
            except ImportError:
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=True)
        asr = load_whisper(gpu_count)
        log_step(
            "whisper_ready",
            model="large-v3",
            gpus=gpu_count,
            whisper_cache_hit=REPORT.get("whisper_cache_hit", False),
            whisper_load_s=REPORT.get("whisper_load_s", 0.0),
        )
        runner = Drama3Runner(quant=DEFAULT_QUANT)
        await runner.start()
        REPORT["model_source"] = runner.model_source
        REPORT["cache_hit"] = runner.model_source == "attached_dataset"
        voice_path = await ensure_female_voice(runner, asr, tmp_dir)
        log_step("drama3_ready", quant=DEFAULT_QUANT, model_source=runner.model_source, cache_hit=REPORT["cache_hit"], voice_cache_hit=REPORT.get("voice_cache_hit", False), whisper_cache_hit=REPORT.get("whisper_cache_hit", False), sample_rate=runner.sample_rate)

    exchange.status_doc["cache_hit"] = REPORT.get("cache_hit", False)
    exchange.status_doc["voice_cache_hit"] = REPORT.get("voice_cache_hit", False)
    exchange.status_doc["whisper_cache_hit"] = REPORT.get("whisper_cache_hit", False)

    await ensure_outro_signoff_wav(runner, voice_path, tmp_dir)
    rendered_chapters: set[str] = set()
    for ch_idx, cur_sb in enumerate(storyboards):
        await process_chapter(cur_sb, catalog, runner, asr, voice_path, tmp_dir, exchange, mirror_root=(ch_idx == 0))
        rendered_chapters.add(cur_sb["chapter_id"])

    # Safe tunnel-free two-way dataset-polling hold loop
    exit_reason = "batch_done" if len(storyboards) > 1 else "single_chapter_done"
    if HOLD_IDLE_SECONDS > 0 and (QUEUE_DATASET_REF or TRANSPORT_DIR):
        while True:
            remaining_watchdog = WATCHDOG_MINUTES * 60 - (time.time() - T0)
            if remaining_watchdog <= 60:
                exit_reason = "watchdog_approaching"
                break
            hold_start = time.time()
            hold_deadline = hold_start + min(HOLD_IDLE_SECONDS, max(0.0, remaining_watchdog - 30))
            exchange.publish_status(
                "idle_hold",
                "idle_hold",
                active_chapter=None,
                hold_expires_at=_utc_iso(hold_deadline),
                idle_seconds_left=round(hold_deadline - hold_start, 1),
            )
            log_step("idle_hold", hold_idle_seconds=HOLD_IDLE_SECONDS, poll_interval=POLL_INTERVAL_SECONDS)

            claimed: dict | None = None
            while time.time() < hold_deadline:
                try:
                    claimed = exchange.poll_next_storyboard(rendered_chapters)
                except Exception as exc:
                    REPORT["warnings"].append(f"queue poll error: {exc}")
                if claimed is not None:
                    break
                sleep_s = min(POLL_INTERVAL_SECONDS, max(0.2, hold_deadline - time.time()))
                if sleep_s > 0:
                    await asyncio.sleep(sleep_s)

            if claimed is None:
                exit_reason = "idle_timeout"
                break

            await process_chapter(claimed, catalog, runner, asr, voice_path, tmp_dir, exchange, mirror_root=False)
            rendered_chapters.add(claimed["chapter_id"])

    exchange.publish_status(
        "exited",
        "exited",
        active_chapter=None,
        hold_expires_at=None,
        idle_seconds_left=0.0,
        exit_reason=exit_reason,
    )
    log_step("done", exit_reason=exit_reason, chapters_rendered=sorted(rendered_chapters))


if __name__ == "__main__":
    asyncio.run(run_pipeline())
