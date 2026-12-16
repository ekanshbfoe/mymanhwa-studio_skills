#!/usr/bin/env python3
"""Pydantic v2 data contracts and validators for the manga-editor pipeline.

Matches Phase 1 rules in:
- resources/visual-style-guide.md
- resources/narration-rules.md
- resources/audio-sfx-guide.md
- resources/audio-catalog.json
"""

from __future__ import annotations

import json
import math
import re
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RESOURCES_DIR = Path(__file__).resolve().parent.parent / "resources"
AUDIO_CATALOG_PATH = RESOURCES_DIR / "audio-catalog.json"

# --- Phase 1 Visual Style Constants (from visual-style-guide.md) ---
CANVAS_WIDTH = 1920
CANVAS_HEIGHT = 1080
CANVAS_FPS = 30
OVERSCAN = 0.03
MAX_UPSCALE = 2.0
HOLD_PUSH_PER_SECOND = 0.03
MIN_BEAT_SECONDS = 1.5
POST_PADDING_SECONDS = 0.12
MAX_TRANSITION_SECONDS = 0.30
MIN_PANEL_WEIGHT = 0.05

IMPACT_CAPS = {
    "shake_intensity": 10.0,
    "shake_frequency": 12.0,
    "jitter_intensity": 14.0,
    "jitter_decay": 0.35,
    "tilt_angle": 5.0,
    "punch": 1.10,
}

# --- Phase 1 Hinglish & Drama 3 Constants (from narration-rules.md) ---
ROMANIZED_HINDI = frozenset(
    {
        "hai", "hain", "tha", "thi", "thay", "ka", "ki", "ke", "ko", "ne", "se",
        "mein", "aur", "nahi", "nahin", "kya", "kyun", "kyon", "toh", "bhi",
        "yeh", "ye", "woh", "wo", "ek", "lekin", "sirf", "abhi", "kuch", "raha",
        "rahi", "rahe", "hoga", "hogi", "gaya", "gayi", "uska", "uski", "uske",
        "apna", "apni", "mera", "meri", "tera", "teri",
    }
)
_CUE_RE = re.compile(r"\[[^\]]*\]|<\|[^|]*\|>")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


@lru_cache(maxsize=1)
def load_audio_catalog() -> dict[str, Any]:
    """Load the Phase 1 real audio catalog JSON."""
    return json.loads(AUDIO_CATALOG_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _sfx_lookup() -> dict[str, dict[str, Any]]:
    """Map tag, filename, and relative paths to each real SFX entry."""
    catalog = load_audio_catalog()
    lookup: dict[str, dict[str, Any]] = {}
    for entry in catalog.get("sfx", []):
        path = entry["path"]
        short_path = path.removeprefix("shared_assets/")
        for key in (entry["tag"], entry["filename"], path, short_path):
            lookup[key] = entry
    return lookup


@lru_cache(maxsize=1)
def _valid_bgm_moods() -> frozenset[str]:
    """Return allowed BGM mood identifiers from audio-catalog.json and audio-sfx-guide.md."""
    catalog = load_audio_catalog()
    moods = {
        "action_hype",
        "tense_trap",
        "calm_ambient",
        "sad_emotional",
        "mysterious_dark",
        "comedic_light",
        "default",
    }
    for bgm in catalog.get("bgm", []):
        moods.add(bgm["id"])
        moods.add(bgm["filename"])
        moods.update(bgm.get("mood_tags", []))
    for missing in catalog.get("missing_bgm_moods", []):
        moods.add(missing)
    return frozenset(moods)


def resolve_sfx_entry(cue_ref: str) -> dict[str, Any]:
    """Resolve an SFX tag, filename, or catalog path to its real audio-catalog.json entry."""
    entry = _sfx_lookup().get(cue_ref)
    if entry is None:
        valid_tags = sorted({e["tag"] for e in load_audio_catalog().get("sfx", [])})
        valid_files = sorted({e["filename"] for e in load_audio_catalog().get("sfx", [])})
        raise ValueError(
            f"Unknown or disallowed SFX cue {cue_ref!r}. "
            f"Valid tags: {valid_tags}; valid files: {valid_files}"
        )
    return entry


def narration_problem(text: str) -> str | None:
    """Return why `text` violates the Devanagari + Latin Mixed Hinglish rule, or None if valid."""
    cleaned = _CUE_RE.sub(" ", text)
    words = [w for w in cleaned.split() if _DEVANAGARI_RE.search(w) or _LATIN_RE.search(w)]
    if not words:
        return "narration must contain spoken Devanagari or Mixed Hinglish words"
    devanagari = sum(1 for w in words if _DEVANAGARI_RE.search(w))
    romanized: list[str] = []
    for w in words:
        if not _DEVANAGARI_RE.search(w):
            bare = re.sub(r"[^a-z]", "", w.lower())
            if bare in ROMANIZED_HINDI:
                romanized.append(bare)
    if romanized:
        bad = ", ".join(dict.fromkeys(romanized))
        return f"narration contains Romanized Hindi ({bad}); write Hindi words in Devanagari"
    if devanagari == 0 or devanagari * 2 < len(words):
        return (
            "narration must be Devanagari or Mixed Hinglish with at least 50% Devanagari words "
            "(English loanwords and character names may remain in Latin)"
        )
    return None


class Emotion(str, Enum):
    calm = "calm"
    tense = "tense"
    action = "action"
    shock = "shock"
    sad = "sad"
    comedic = "comedic"
    romantic = "romantic"
    mysterious = "mysterious"
    triumphant = "triumphant"


class Pace(str, Enum):
    slow = "slow"
    normal = "normal"
    fast = "fast"


class AmbientEffect(str, Enum):
    dust = "dust"
    smoke = "smoke"
    city_bokeh = "city_bokeh"
    rain = "rain"
    none = "none"


class TransitionName(str, Enum):
    cut = "cut"
    fade = "fade"
    slide = "slide"
    wipe = "wipe"


class Direction(str, Enum):
    left = "left"
    right = "right"
    up = "up"
    down = "down"


# ============================================================================
# 1. PanelsManifest (panels.json)
# ============================================================================


class PanelItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    panel_id: str = Field(..., min_length=1, pattern=r"^p_\d{4}$")
    order: int = Field(..., ge=1)
    chunk_or_page: Union[int, str]
    bbox: tuple[int, int, int, int] = Field(
        ...,
        description="Normalized [y_min, x_min, y_max, x_max] in 0..1000",
    )
    image_path: str = Field(..., min_length=1, description="Relative path to cropped raw panel PNG (panels/p_NNNN.png)")
    source_size: tuple[int, int] | None = None
    ocr_text: str = ""
    gutter_text_before: list[str] = Field(default_factory=list)
    gutter_text_after: list[str] = Field(default_factory=list)

    @field_validator("bbox")
    @classmethod
    def check_bbox(cls, v: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        y_min, x_min, y_max, x_max = v
        for coord in v:
            if not (0 <= coord <= 1000):
                raise ValueError(f"bbox coordinates must be in 0..1000, got {v}")
        if y_min >= y_max or x_min >= x_max:
            raise ValueError(f"bbox must satisfy y_min < y_max and x_min < x_max, got {v}")
        return v

    @field_validator("source_size")
    @classmethod
    def check_source_size(cls, v: tuple[int, int] | None) -> tuple[int, int] | None:
        if v is not None and (v[0] <= 0 or v[1] <= 0):
            raise ValueError(f"source_size dimensions must be positive, got {v}")
        return v


PanelEntry = PanelItem


class PanelsManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    series_slug: str = Field(default="", max_length=120)
    chapter_number: int = Field(..., ge=0)
    chapter_id: str = Field(..., pattern=r"^ch_\d{4}$")
    title: str = Field(default="", max_length=200)
    layout: Literal["strip", "page", "mixed"] = "strip"
    source_pdf: str = ""
    dropped_pages: list[int] = Field(default_factory=list)
    panels: list[PanelItem] = Field(..., min_length=1)

    @field_validator("dropped_pages")
    @classmethod
    def check_dropped_pages(cls, v: list[int]) -> list[int]:
        if any(p < 1 for p in v):
            raise ValueError("dropped_pages entries must be >= 1")
        if len(set(v)) != len(v):
            raise ValueError("dropped_pages must not contain duplicates")
        return v

    @model_validator(mode="after")
    def check_unique_panels_and_order(self) -> "PanelsManifest":
        seen_ids: set[str] = set()
        seen_orders: set[int] = set()
        prev_order = 0
        for p in self.panels:
            if p.panel_id in seen_ids:
                raise ValueError(f"duplicate panel_id {p.panel_id}")
            if p.order in seen_orders:
                raise ValueError(f"duplicate panel order {p.order}")
            if p.order < prev_order:
                raise ValueError(f"panels must be sorted by reading order (got {p.order} after {prev_order})")
            seen_ids.add(p.panel_id)
            seen_orders.add(p.order)
            prev_order = p.order
        return self


# ============================================================================
# 2. StoryboardDoc (storyboard.json)
# ============================================================================


class VoiceDirection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speaker: str = Field(default="narrator", pattern=r"^[a-z][a-z0-9_]{0,39}$")
    tone: str = Field(default="neutral", min_length=1, max_length=40)
    pace: Pace = Pace.normal
    intensity: float = Field(default=0.5, ge=0.0, le=1.0)


class HoldParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HoldPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["hold"] = "hold"
    params: HoldParams = Field(default_factory=HoldParams)


class ZoomParams(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: float = Field(default=1.0, alias="from", ge=0.5, le=3.0)
    to: float = Field(default=1.15, ge=0.5, le=3.0)
    focus: tuple[float, float] | None = None

    @field_validator("focus")
    @classmethod
    def check_focus(cls, v: tuple[float, float] | None) -> tuple[float, float] | None:
        if v is not None and not (0.0 <= v[0] <= 1.0 and 0.0 <= v[1] <= 1.0):
            raise ValueError(f"zoom focus coordinates must be in 0..1, got {v}")
        return v


class ZoomPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["zoom"] = "zoom"
    params: ZoomParams = Field(default_factory=ZoomParams)


class PanParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Direction = Direction.right
    distance: float = Field(default=0.08, ge=0.0, le=0.5)


class PanPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["pan"] = "pan"
    params: PanParams = Field(default_factory=PanParams)


class ShakeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intensity: float = Field(default=10.0, ge=0.0, le=IMPACT_CAPS["shake_intensity"])
    frequency: float = Field(default=12.0, ge=1.0, le=IMPACT_CAPS["shake_frequency"])


class ShakePreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["shake"] = "shake"
    params: ShakeParams = Field(default_factory=ShakeParams)


class ActionTiltParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    angle: float = Field(
        default=5.0,
        ge=-IMPACT_CAPS["tilt_angle"],
        le=IMPACT_CAPS["tilt_angle"],
    )
    punch: float = Field(default=1.10, ge=1.0, le=IMPACT_CAPS["punch"])


class ActionTiltPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["action_tilt"] = "action_tilt"
    params: ActionTiltParams = Field(default_factory=ActionTiltParams)


class KineticJitterParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intensity: float = Field(default=14.0, ge=0.0, le=IMPACT_CAPS["jitter_intensity"])
    decay: float = Field(default=0.35, ge=0.0, le=IMPACT_CAPS["jitter_decay"])


class KineticJitterPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["kinetic_jitter"] = "kinetic_jitter"
    params: KineticJitterParams = Field(default_factory=KineticJitterParams)


class PanoramicFadeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Direction = Direction.right
    fade: float = Field(default=0.2, ge=0.0, le=0.5)


class PanoramicFadePreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["panoramic_fade"] = "panoramic_fade"
    params: PanoramicFadeParams = Field(default_factory=PanoramicFadeParams)


class HudPopupParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(..., min_length=1, max_length=120)
    position: Literal["top", "center", "bottom"] = "top"
    accent: str = "#3ad6ff"

    @field_validator("accent")
    @classmethod
    def check_hex(cls, v: str) -> str:
        if not _HEX_COLOR_RE.match(v):
            raise ValueError(f"accent must be a #RRGGBB hex color, got {v!r}")
        return v


class HudPopupPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["hud_popup"] = "hud_popup"
    params: HudPopupParams


class SplitScreenParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    orientation: Literal["vertical", "horizontal"] = "vertical"
    stagger: float = Field(default=0.25, ge=0.0, le=2.0)


class SplitScreenPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["split_screen"] = "split_screen"
    params: SplitScreenParams = Field(default_factory=SplitScreenParams)


class FloatingPanelsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tilt: float = Field(default=4.0, ge=0.0, le=12.0)
    drift: float = Field(default=6.0, ge=0.0, le=15.0)
    period: float = Field(default=10.0, ge=3.0, le=30.0)


class FloatingPanelsPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["floating_panels"] = "floating_panels"
    params: FloatingPanelsParams = Field(default_factory=FloatingPanelsParams)


class HorizontalSlicesParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drift: float = Field(default=0.05, ge=0.0, le=0.2)
    lead: Literal["left", "right"] = "left"


class HorizontalSlicesPreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Literal["horizontal_slices"] = "horizontal_slices"
    params: HorizontalSlicesParams = Field(default_factory=HorizontalSlicesParams)


PresetSpec = Annotated[
    Union[
        HoldPreset,
        ZoomPreset,
        PanPreset,
        ShakePreset,
        ActionTiltPreset,
        KineticJitterPreset,
        PanoramicFadePreset,
        HudPopupPreset,
        SplitScreenPreset,
        FloatingPanelsPreset,
        HorizontalSlicesPreset,
    ],
    Field(discriminator="name"),
]

MULTI_PANEL_PRESETS = frozenset({"split_screen", "floating_panels", "horizontal_slices"})


class TransitionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: TransitionName = TransitionName.cut
    duration: float = Field(default=0.0, ge=0.0, le=MAX_TRANSITION_SECONDS)

    @model_validator(mode="after")
    def check_cut_duration(self) -> "TransitionSpec":
        if self.name == TransitionName.cut and self.duration > 0.0:
            raise ValueError("cut transition must have duration 0.0")
        return self


class SfxCueSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue: str = Field(..., min_length=1)
    offset_s: float = Field(default=0.0, ge=-5.0, le=30.0)
    gain_db: float | None = Field(default=None, ge=-24.0, le=6.0)

    @model_validator(mode="before")
    @classmethod
    def coerce_string(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"cue": data}
        return data

    @field_validator("cue")
    @classmethod
    def check_real_sfx(cls, v: str) -> str:
        resolve_sfx_entry(v)
        return v


def normalize_panel_weights(
    panel_weights: list[float] | None,
    panel_count: int,
    min_weight: float = MIN_PANEL_WEIGHT,
) -> list[float] | None:
    """Validate and normalize positive `panel_weights` to sum 1.0 (rejecting tiny sliver weights)."""
    if panel_weights is None:
        return None
    if len(panel_weights) != panel_count:
        raise ValueError(
            f"panel_weights length ({len(panel_weights)}) must match panel_ids length ({panel_count})"
        )
    cleaned: list[float] = []
    for i, val in enumerate(panel_weights):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"panel_weights[{i}] must be a positive number, got {val!r}")
        fval = float(val)
        if not math.isfinite(fval) or fval <= 0.0:
            raise ValueError(f"panel_weights[{i}] must be finite and > 0, got {val!r}")
        cleaned.append(fval)

    total = sum(cleaned)
    norm = [w / total for w in cleaned]
    if panel_count >= 2:
        smallest = min(norm)
        if smallest + 1e-9 < min_weight:
            raise ValueError(
                f"panel_weights normalized weight {smallest:.4f} is below minimum {min_weight:.2f} "
                "(ultra-tiny sliver weights are not allowed)"
            )
    rounded = [round(w, 6) for w in norm]
    if rounded:
        max_idx = max(range(len(rounded)), key=lambda k: rounded[k])
        diff = round(1.0 - sum(rounded), 6)
        rounded[max_idx] = round(rounded[max_idx] + diff, 6)
    return rounded


class StoryboardBeat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    beat_id: str = Field(..., pattern=r"^[bl]_\d{4}$")
    panel_ids: list[str] = Field(..., min_length=1, max_length=3)
    panel_weights: list[float] | None = None
    narration: str = Field(..., min_length=1, max_length=2500)
    emotion: Emotion
    voice: VoiceDirection = Field(default_factory=VoiceDirection)
    preset: PresetSpec
    transition_in: TransitionSpec = Field(default_factory=TransitionSpec)
    bgm_mood: str = "action_hype"
    sfx: list[SfxCueSpec] = Field(default_factory=list)

    @field_validator("panel_ids")
    @classmethod
    def check_panel_id_format(cls, v: list[str]) -> list[str]:
        for pid in v:
            if not re.match(r"^p_\d{4}$", pid):
                raise ValueError(f"invalid panel_id {pid!r}; expected p_NNNN")
        if len(set(v)) != len(v):
            raise ValueError(f"duplicate panel_ids in beat: {v}")
        return v

    @field_validator("narration")
    @classmethod
    def check_hinglish(cls, v: str) -> str:
        err = narration_problem(v)
        if err:
            raise ValueError(err)
        return v

    @field_validator("bgm_mood")
    @classmethod
    def check_bgm_mood(cls, v: str) -> str:
        valid = _valid_bgm_moods()
        if v not in valid:
            raise ValueError(f"invalid bgm_mood {v!r}; valid options: {sorted(valid)}")
        return v

    @model_validator(mode="after")
    def check_panel_count_matches_preset(self) -> "StoryboardBeat":
        is_multi = self.preset.name in MULTI_PANEL_PRESETS
        count = len(self.panel_ids)
        if is_multi and count < 2:
            raise ValueError(f"multi-panel preset {self.preset.name!r} requires 2-3 panels, got {count}")
        if self.panel_weights is not None:
            self.panel_weights = normalize_panel_weights(self.panel_weights, count)
        return self


class StoryboardDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    chapter_number: int = Field(..., ge=0)
    chapter_id: str = Field(..., pattern=r"^ch_\d{4}$")
    title: str = Field(default="", max_length=200)
    ambient_effect: AmbientEffect = AmbientEffect.dust
    beats: list[StoryboardBeat] = Field(..., min_length=1)

    @model_validator(mode="after")
    def check_unique_beats(self) -> "StoryboardDoc":
        seen: set[str] = set()
        seen_panels: set[str] = set()
        prev_idx = 0
        for b in self.beats:
            if b.beat_id in seen:
                raise ValueError(f"duplicate beat_id {b.beat_id}")
            seen.add(b.beat_id)
            for pid in b.panel_ids:
                if pid in seen_panels:
                    raise ValueError(f"duplicate panel_id {pid!r} across beats (first seen before {b.beat_id})")
                seen_panels.add(pid)
                idx = int(pid.split("_")[1])
                if idx <= prev_idx:
                    raise ValueError(
                        f"non-monotonic panel order at {b.beat_id}: {pid} after p_{prev_idx:04d}"
                    )
                prev_idx = idx
        return self


# ============================================================================
# 3. TimelineDoc (timeline.json)
# ============================================================================


class SfxTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cue: str = Field(..., min_length=1)
    file_path: str = Field(..., min_length=1)
    trigger_ms: int = Field(..., ge=0)
    lead_s: float = Field(default=0.0, ge=0.0)
    gain_db: float = Field(default=0.0, ge=-24.0, le=6.0)

    @model_validator(mode="after")
    def check_matches_catalog(self) -> "SfxTrigger":
        entry = resolve_sfx_entry(self.cue)
        expected_path = entry["path"]
        if self.file_path not in (expected_path, expected_path.removeprefix("shared_assets/")):
            raise ValueError(
                f"SFX trigger file_path {self.file_path!r} does not match catalog path {expected_path!r}"
            )
        expected_lead = float(entry.get("lead_s", 0.0))
        if abs(self.lead_s - expected_lead) > 0.05:
            raise ValueError(
                f"SFX trigger lead_s ({self.lead_s}) does not match catalog lead_s ({expected_lead}) for {entry['tag']}"
            )
        return self


class TimelineBgmSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mood: str
    file_path: str = Field(..., min_length=1)
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)

    @field_validator("mood")
    @classmethod
    def check_mood(cls, v: str) -> str:
        if v not in _valid_bgm_moods():
            raise ValueError(f"invalid BGM segment mood {v!r}")
        return v

    @model_validator(mode="after")
    def check_range(self) -> "TimelineBgmSegment":
        if self.end_ms <= self.start_ms:
            raise ValueError("BGM segment end_ms must exceed start_ms")
        return self


class TimelineBeat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    beat_id: str = Field(..., pattern=r"^[bl]_\d{4}$")
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)
    duration_s: float = Field(..., ge=MIN_BEAT_SECONDS)
    audio_clip_path: str = Field(..., min_length=1)
    audio_duration_s: float | None = Field(default=None, gt=0.0)
    sfx_triggers: list[SfxTrigger] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_timing_invariants(self) -> "TimelineBeat":
        if self.end_ms <= self.start_ms:
            raise ValueError(f"beat {self.beat_id}: end_ms must be greater than start_ms")
        span_s = (self.end_ms - self.start_ms) / 1000.0
        if abs(span_s - self.duration_s) > 0.05:
            raise ValueError(
                f"beat {self.beat_id}: duration_s ({self.duration_s}) disagrees with end_ms - start_ms ({span_s:.3f}s)"
            )
        if self.audio_duration_s is not None and self.duration_s + 1e-6 < self.audio_duration_s:
            raise ValueError(
                f"beat {self.beat_id}: duration_s ({self.duration_s}) is shorter than audio_duration_s ({self.audio_duration_s})"
            )
        return self


class TimelineDoc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    chapter_number: int = Field(..., ge=0)
    chapter_id: str = Field(..., pattern=r"^ch_\d{4}$")
    fps: int = Field(default=CANVAS_FPS, ge=12, le=60)
    total_duration_ms: int = Field(..., ge=int(MIN_BEAT_SECONDS * 1000))
    bgm_segments: list[TimelineBgmSegment] = Field(default_factory=list)
    beats: list[TimelineBeat] = Field(..., min_length=1)

    @model_validator(mode="after")
    def check_timeline_sequence(self) -> "TimelineDoc":
        seen: set[str] = set()
        prev_start = -1
        max_end = 0
        for b in self.beats:
            if b.beat_id in seen:
                raise ValueError(f"duplicate beat_id {b.beat_id}")
            if b.start_ms < prev_start:
                raise ValueError(f"beats must be ordered by start_ms (got {b.beat_id} at {b.start_ms} < {prev_start})")
            seen.add(b.beat_id)
            prev_start = b.start_ms
            max_end = max(max_end, b.end_ms)
        if self.total_duration_ms < max_end:
            raise ValueError(
                f"total_duration_ms ({self.total_duration_ms}) is less than last beat end_ms ({max_end})"
            )
        return self


# ============================================================================
# 4. MemoryDelta (memory_delta.json)
# ============================================================================


class CharacterEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_name: str = Field(..., min_length=1, max_length=120)
    hindi_spelling: str = Field(..., min_length=1, max_length=120)
    aliases: list[str] = Field(default_factory=list)
    role: str = Field(default="", max_length=200)
    status: str = Field(default="active", min_length=1, max_length=60)
    notes: str = Field(default="", max_length=1000)


class CharacterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_name: str = Field(..., min_length=1, max_length=120)
    hindi_spelling: str | None = Field(default=None, min_length=1, max_length=120)
    add_aliases: list[str] = Field(default_factory=list)
    role: str | None = Field(default=None, max_length=200)
    status: str | None = Field(default=None, min_length=1, max_length=60)
    notes_append: str | None = Field(default=None, max_length=1000)


class EntityMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_name: str = Field(..., min_length=1, max_length=120)
    target_name: str = Field(..., min_length=1, max_length=120)
    reason: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def check_not_self_merge(self) -> "EntityMerge":
        if self.source_name.strip().lower() == self.target_name.strip().lower():
            raise ValueError(f"cannot merge entity {self.source_name!r} into itself")
        return self


class TermEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(..., min_length=1, max_length=120)
    hindi_spelling: str = Field(default="", max_length=120)
    category: str = Field(default="lore", max_length=60)
    definition: str = Field(..., min_length=1, max_length=500)


class ArcCompression(BaseModel):
    model_config = ConfigDict(extra="forbid")

    arc_id: str = Field(..., pattern=r"^arc_\d{2,4}$")
    arc_title: str = Field(..., min_length=1, max_length=150)
    from_chapter: int = Field(..., ge=0)
    to_chapter: int = Field(..., ge=0)
    recap_summary: str = Field(..., min_length=1, max_length=2000)

    @model_validator(mode="after")
    def check_chapter_range(self) -> "ArcCompression":
        if self.to_chapter < self.from_chapter:
            raise ValueError(f"arc_compression to_chapter ({self.to_chapter}) < from_chapter ({self.from_chapter})")
        return self


class MemoryDelta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    chapter_number: int = Field(..., ge=0)
    chapter_title: str = Field(default="", max_length=200)
    add_characters: list[CharacterEntry] = Field(default_factory=list)
    update_characters: list[CharacterUpdate] = Field(default_factory=list)
    merge_entities: list[EntityMerge] = Field(default_factory=list)
    new_terms: list[TermEntry] = Field(default_factory=list)
    summary_bullets: list[str] = Field(..., min_length=3, max_length=5)
    ending_cliffhanger: str = Field(..., min_length=1, max_length=500)
    arc_compression: ArcCompression | None = None

    @field_validator("summary_bullets")
    @classmethod
    def check_non_empty_bullets(cls, v: list[str]) -> list[str]:
        cleaned = [b.strip() for b in v]
        if any(not b for b in cleaned):
            raise ValueError("summary_bullets must not contain empty strings")
        return cleaned


class ThumbnailTheme(BaseModel):
    model_config = ConfigDict(extra="forbid")

    primary: str = Field(..., pattern=r"^#[0-9a-fA-F]{6}$")
    accent: str = Field(..., pattern=r"^#[0-9a-fA-F]{6}$")
    glow: str = Field(..., pattern=r"^#[0-9a-fA-F]{6}$")


class ThumbnailMasterInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    spec_path: str = Field(..., min_length=1, max_length=400)
    easter_egg: str = Field(..., min_length=1, max_length=40)
    last_episode: int = Field(default=1, ge=1)
    render_engine: str = Field(default="chromium", min_length=1, max_length=40)


class SeriesBible(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: Literal[1] = 1
    series_slug: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=1, max_length=200)
    created_at: str = Field(..., min_length=1)
    updated_at: str = Field(..., min_length=1)
    characters: dict[str, dict[str, Any]] = Field(default_factory=dict)
    merged_aliases: dict[str, str] = Field(default_factory=dict)
    terms: dict[str, dict[str, Any]] = Field(default_factory=dict)
    arcs: list[dict[str, Any]] = Field(default_factory=list)
    thumbnail_theme: ThumbnailTheme | None = None
    thumbnail_master: ThumbnailMasterInfo | None = None
    episodes: dict[str, dict[str, Any]] = Field(default_factory=dict)


STAGE_MODELS: dict[str, type[BaseModel]] = {
    "panels": PanelsManifest,
    "storyboard": StoryboardDoc,
    "timeline": TimelineDoc,
    "memory_delta": MemoryDelta,
    "series_bible": SeriesBible,
}
