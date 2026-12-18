#!/usr/bin/env python3
"""Shared Kaggle I/O helpers: strict slug normalization (S4) and resilient download utilities (S3)."""

from __future__ import annotations

import re


def normalize_kaggle_slug(raw: str, max_len: int = 50) -> str:
    """Normalize a string into a valid lowercase Kaggle slug (`[a-z0-9-]+`).

    Rules enforced:
    - Lowercases text
    - Converts underscores (`_`), whitespace, and any non-`[a-z0-9-]` chars to `-`
    - Collapses consecutive hyphens (`--`) into a single `-`
    - Strips leading/trailing `-`
    - Truncates to `max_len` (default 50) and strips any trailing `-` exposed by truncation
    - Falls back to `'job'` (truncated to `max_len`) if empty after cleaning
    """
    if max_len < 1:
        raise ValueError(f"max_len must be >= 1, got {max_len}")
    cleaned = re.sub(r"[^a-z0-9-]+", "-", (raw or "").lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip("-")
    if not cleaned:
        cleaned = "job"[:max_len]
    return cleaned


def normalize_kaggle_ref(ref: str, default_owner: str = "", max_len: int = 50) -> str:
    """Normalize a Kaggle `<owner>/<slug>` ref (preserving owner, normalizing slug part)."""
    raw = (ref or "").strip()
    if "/" in raw:
        owner, slug = raw.split("/", 1)
        owner = owner.strip()
        norm_slug = normalize_kaggle_slug(slug, max_len=max_len)
        return f"{owner}/{norm_slug}" if owner else norm_slug
    norm_slug = normalize_kaggle_slug(raw, max_len=max_len)
    owner = (default_owner or "").strip()
    return f"{owner}/{norm_slug}" if owner else norm_slug
