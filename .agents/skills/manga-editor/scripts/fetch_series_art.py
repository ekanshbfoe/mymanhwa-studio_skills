#!/usr/bin/env python3
"""3-Tier Series Artwork Fetcher for Phase 7 Master Thumbnails (Zero AI image generation).

Tier 0 (Override): Manual asset at <series_dir>/thumbnail_master/assets/right_peak.{png,jpg,jpeg,webp}
Tier 1 (Primary):  Free AniList GraphQL API (extraLarge cover/banner) + optional Fandom Wiki lookup
Tier 2 (Fallback): Keyless web image search ("<Series Name> manhwa official cover art", >= 800px wide,
                   filtering scanlation banners/watermarks; saves top candidates for inspection)
Tier 3 (Local):    Highest-impact climax/power-up panel from Chapter 1 panels/
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import shutil
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BANNED_URL_TOKENS = (
    "watermark",
    "shutterstock",
    "gettyimages",
    "alamy",
    "dreamstime",
    "istockphoto",
    "discord",
    "patreon",
    "ko-fi",
    "kofi",
    "recruitment",
    "promo",
    "banner-ad",
    "scanlation",
)


def _tokenize(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1}


def _title_match_score(target: str, candidates: list[str]) -> float:
    t_tokens = _tokenize(target)
    if not t_tokens:
        return 0.0
    best = 0.0
    for cand in candidates:
        if not cand:
            continue
        c_tokens = _tokenize(cand)
        if not c_tokens:
            continue
        overlap = len(t_tokens & c_tokens)
        score = overlap / max(len(t_tokens), 1)
        if cand.strip().lower() == target.strip().lower():
            score = 1.0
        best = max(best, score)
    return round(best, 3)


def _http_get(url: str, timeout: int = 15, headers: dict[str, str] | None = None) -> bytes:
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_post_json(url: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _validate_image_bytes(raw: bytes, min_width: int, min_height: int = 360) -> tuple[bool, Image.Image | None, str]:
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception as exc:
        return False, None, f"decode error: {exc}"
    w, h = im.size
    if w < min_width or h < min_height:
        return False, None, f"too small ({w}x{h} < {min_width}x{min_height})"
    ratio = w / max(h, 1)
    if ratio < 0.35 or ratio > 2.8:
        return False, None, f"extreme aspect ratio ({w}x{h}, ratio={ratio:.2f})"
    rgb = im.convert("RGB")
    arr = np.asarray(rgb, dtype=np.uint8)
    # Reject mostly blank/solid images
    if float(arr.std()) < 14.0:
        return False, None, f"low visual variance (std={arr.std():.1f})"
    return True, rgb, "ok"


def _download_valid_image(url: str, min_width: int, min_height: int = 360) -> tuple[Image.Image | None, str]:
    lower = url.lower()
    if any(tok in lower for tok in BANNED_URL_TOKENS):
        return None, "blocked domain/token in URL"
    try:
        raw = _http_get(url, timeout=18)
    except Exception as exc:
        return None, f"download error: {exc}"
    ok, im, reason = _validate_image_bytes(raw, min_width=min_width, min_height=min_height)
    return (im if ok else None), reason


def search_anilist(titles: list[str]) -> list[dict[str, Any]]:
    """Query AniList GraphQL API for official manga/manhwa cover and banner art."""
    query = (
        "query ($search: String) { "
        "Page(perPage: 6) { "
        "media(search: $search, type: MANGA) { "
        "id siteUrl title { romaji english native } synonyms "
        "coverImage { extraLarge large color } bannerImage "
        "} } }"
    )
    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for title in titles:
        try:
            data = _http_post_json(
                "https://graphql.anilist.co",
                {"query": query, "variables": {"search": title}},
            )
        except Exception:
            continue
        media_list = data.get("data", {}).get("media") if isinstance(data.get("data"), dict) else None
        if media_list is None:
            media_list = data.get("data", {}).get("Page", {}).get("media", [])
        for m in media_list or []:
            t_obj = m.get("title") or {}
            cand_titles = [
                t_obj.get("english") or "",
                t_obj.get("romaji") or "",
                t_obj.get("native") or "",
                *(m.get("synonyms") or []),
            ]
            match_score = _title_match_score(title, cand_titles)
            if match_score < 0.5:
                continue
            cov = m.get("coverImage") or {}
            for kind, url in (
                ("cover_extraLarge", cov.get("extraLarge")),
                ("cover_large", cov.get("large")),
                ("banner", m.get("bannerImage")),
            ):
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    results.append(
                        {
                            "tier": "tier1_anilist",
                            "source": "anilist",
                            "kind": kind,
                            "url": url,
                            "match_score": match_score,
                            "matched_title": t_obj.get("english") or t_obj.get("romaji") or "",
                            "theme_color": cov.get("color"),
                            "page_url": m.get("siteUrl"),
                        }
                    )
    results.sort(key=lambda r: (r["match_score"], 1 if "extraLarge" in r["kind"] else 0), reverse=True)
    return results


def search_fandom(titles: list[str]) -> list[dict[str, Any]]:
    """Optional Fandom Wiki lookup for high-res character/cover key art."""
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for title in titles[:2]:
        try:
            q = urllib.parse.urlencode({"query": title, "limit": 3})
            raw = _http_get(f"https://www.fandom.com/api/v1/Search/CrossWiki?{q}", timeout=12)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            continue
        for item in data.get("items", []):
            wiki_url = item.get("url") or ""
            parsed = urllib.parse.urlparse(wiki_url)
            if not parsed.netloc.endswith("fandom.com"):
                continue
            wiki_base = f"{parsed.scheme}://{parsed.netloc}"
            api_url = f"{wiki_base}/api.php?action=query&list=allimages&ailimit=8&aisort=timestamp&aidir=descending&format=json"
            try:
                api_raw = _http_get(api_url, timeout=12)
                imgs = json.loads(api_raw.decode("utf-8", errors="replace")).get("query", {}).get("allimages", [])
            except Exception:
                continue
            for img in imgs:
                url = img.get("url")
                w = int(img.get("width") or 0)
                if url and w >= 600 and url not in seen:
                    seen.add(url)
                    results.append(
                        {
                            "tier": "tier1_fandom",
                            "source": "fandom",
                            "kind": "wiki_image",
                            "url": url,
                            "match_score": 0.6,
                            "matched_title": item.get("title") or title,
                            "theme_color": None,
                            "page_url": wiki_url,
                        }
                    )
    return results


def search_web_cover_art(titles: list[str]) -> list[dict[str, Any]]:
    """Tier 2 Fallback: search official cover art >= 800px wide via Bing Images / MangaDex."""
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 2A: Bing Images HTML metadata ("<Series Name> manhwa official cover art")
    for title in titles[:2]:
        query_str = f"{title} manhwa official cover art"
        params = urllib.parse.urlencode({"q": query_str, "qft": "+filterui:imagesize-large"})
        search_url = f"https://www.bing.com/images/search?{params}"
        try:
            page = _http_get(search_url, timeout=15).decode("utf-8", errors="replace")
        except Exception:
            page = ""
        for match in re.finditer(r'm="(\{[^"]*?murl[^"]*?\})"', page):
            try:
                meta = json.loads(html.unescape(match.group(1)))
            except Exception:
                continue
            murl = meta.get("murl")
            if not murl or murl in seen:
                continue
            if any(tok in murl.lower() for tok in BANNED_URL_TOKENS):
                continue
            seen.add(murl)
            candidates.append(
                {
                    "tier": "tier2_web_search",
                    "source": "bing_images",
                    "kind": "official_cover_candidate",
                    "url": murl,
                    "match_score": _title_match_score(title, [meta.get("t") or "", title]),
                    "matched_title": meta.get("t") or title,
                    "theme_color": None,
                    "page_url": meta.get("purl"),
                }
            )
            if len(candidates) >= 12:
                break

    # 2B: MangaDex public cover art API (high-res official covers, zero watermarks)
    for title in titles[:2]:
        try:
            q = urllib.parse.urlencode({"title": title, "limit": 5, "includes[]": "cover_art"})
            raw = _http_get(f"https://api.mangadex.org/manga?{q}", timeout=15)
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            continue
        for manga in data.get("data", []):
            attrs = manga.get("attributes") or {}
            title_dict = attrs.get("title") or {}
            alt_dicts = attrs.get("altTitles") or []
            cand_titles = list(title_dict.values()) + [v for d in alt_dicts for v in d.values()]
            score = _title_match_score(title, cand_titles)
            if score < 0.5:
                continue
            cover_file = None
            for rel in manga.get("relationships", []):
                if rel.get("type") == "cover_art":
                    cover_file = (rel.get("attributes") or {}).get("fileName")
            if cover_file:
                url = f"https://uploads.mangadex.org/covers/{manga['id']}/{cover_file}"
                if url not in seen:
                    seen.add(url)
                    candidates.append(
                        {
                            "tier": "tier2_web_search",
                            "source": "mangadex_cover",
                            "kind": "official_cover_art",
                            "url": url,
                            "match_score": score,
                            "matched_title": next(iter(title_dict.values()), title),
                            "theme_color": None,
                            "page_url": f"https://mangadex.org/title/{manga['id']}",
                        }
                    )

    candidates.sort(key=lambda r: (1 if r["source"] == "mangadex_cover" else 0, r["match_score"]), reverse=True)
    return candidates


def select_local_climax_panel(panels_dir: Path, exclude_names: set[str] | None = None) -> Path | None:
    """Tier 3 Fallback: pick the most visually dynamic climax/power-up panel from Chapter 1."""
    if not panels_dir.is_dir():
        return None
    exclude = exclude_names or set()
    pngs = sorted(p for p in panels_dir.glob("*.png") if p.name not in exclude)
    if not pngs:
        return None
    # Focus on latter 65% of Chapter 1 so climax/awakening panels beat opening exposition
    start_idx = min(len(pngs) - 1, max(1, int(len(pngs) * 0.35)))
    pool = pngs[start_idx:]
    best_path: Path | None = None
    best_score = -1.0
    for p in pool:
        try:
            with Image.open(p) as im:
                rgb = im.convert("RGB")
                thumb = rgb.resize((128, 128), Image.Resampling.BILINEAR)
                arr = np.asarray(thumb, dtype=np.float32)
                # Score vibrant color saturation + contrast variance
                mx = arr.max(axis=2)
                mn = arr.min(axis=2)
                sat = float(((mx - mn) / np.maximum(mx, 1.0)).mean())
                contrast = float(arr.std() / 128.0)
                score = contrast * 0.6 + sat * 0.9
                if score > best_score:
                    best_score = score
                    best_path = p
        except Exception:
            continue
    return best_path


def fetch_series_art(
    title: str,
    out_dir: Path,
    series_dir: Path | None = None,
    panels_dir: Path | None = None,
    alt_titles: list[str] | None = None,
    min_width: int = 800,
    ignore_manual: bool = False,
    exclude_panel_names: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve peak/endgame Right-side artwork using manual override + 3 fallback tiers."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cand_dir = out_dir / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)
    titles = [title, *(alt_titles or [])]

    # Manual override check
    if series_dir and not ignore_manual:
        assets_dir = series_dir / "thumbnail_master" / "assets"
        for ext in ("png", "jpg", "jpeg", "webp"):
            manual = assets_dir / f"right_peak.{ext}"
            if manual.is_file():
                im = Image.open(manual).convert("RGB")
                dest = out_dir / "right_peak.png"
                im.save(dest, format="PNG")
                report = {
                    "schema_version": 1,
                    "title": title,
                    "selected_tier": "manual_override",
                    "source": "manual_override",
                    "selected_path": str(dest),
                    "width": im.width,
                    "height": im.height,
                    "theme_color": None,
                    "candidates": [{"tier": "manual_override", "path": str(manual), "width": im.width, "height": im.height}],
                }
                (out_dir / "art_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                return report

    tried: list[dict[str, Any]] = []
    saved_candidates: list[dict[str, Any]] = []

    # Tier 1: AniList GraphQL + Fandom Wiki
    tier1_hits = search_anilist(titles) + search_fandom(titles)
    for idx, hit in enumerate(tier1_hits[:8]):
        # AniList extraLarge covers are official portrait covers (~460-650px wide) cleanly fitting the 640px right split
        req_w = 420 if hit["source"] == "anilist" and hit["kind"] != "banner" else min_width
        im, reason = _download_valid_image(hit["url"], min_width=req_w)
        entry = {**hit, "validation": reason}
        if im is not None:
            cand_path = cand_dir / f"t1_{idx+1}_{hit['source']}.png"
            im.save(cand_path, format="PNG")
            entry["local_path"] = str(cand_path)
            entry["width"], entry["height"] = im.size
            saved_candidates.append(entry)
            break
        tried.append(entry)

    # Tier 2: Web Image Search >= min_width (if Tier 1 failed or was skipped)
    if not saved_candidates:
        tier2_hits = search_web_cover_art(titles)
        for idx, hit in enumerate(tier2_hits[:10]):
            im, reason = _download_valid_image(hit["url"], min_width=min_width)
            entry = {**hit, "validation": reason}
            if im is not None:
                cand_path = cand_dir / f"t2_{len(saved_candidates)+1}_{hit['source']}.png"
                im.save(cand_path, format="PNG")
                entry["local_path"] = str(cand_path)
                entry["width"], entry["height"] = im.size
                saved_candidates.append(entry)
                if len(saved_candidates) >= 3:
                    break
            else:
                tried.append(entry)

    if saved_candidates:
        chosen = saved_candidates[0]
        dest = out_dir / "right_peak.png"
        shutil.copyfile(chosen["local_path"], dest)
        report = {
            "schema_version": 1,
            "title": title,
            "selected_tier": chosen["tier"],
            "source": chosen["source"],
            "source_url": chosen["url"],
            "matched_title": chosen.get("matched_title"),
            "theme_color": chosen.get("theme_color"),
            "selected_path": str(dest),
            "width": chosen["width"],
            "height": chosen["height"],
            "candidates": saved_candidates,
            "rejected_count": len(tried),
        }
        (out_dir / "art_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    # Tier 3: Local Chapter 1 Climax Panel Fallback
    if panels_dir is not None:
        local_panel = select_local_climax_panel(panels_dir, exclude_names=exclude_panel_names)
        if local_panel is not None:
            im = Image.open(local_panel).convert("RGB")
            dest = out_dir / "right_peak.png"
            im.save(dest, format="PNG")
            report = {
                "schema_version": 1,
                "title": title,
                "selected_tier": "tier3_local_panel",
                "source": "local_climax_panel",
                "source_panel": local_panel.name,
                "selected_path": str(dest),
                "width": im.width,
                "height": im.height,
                "theme_color": None,
                "candidates": [{"tier": "tier3_local_panel", "local_path": str(local_panel), "width": im.width, "height": im.height}],
                "rejected_count": len(tried),
            }
            (out_dir / "art_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            return report

    raise RuntimeError(f"Unable to fetch Right-side peak art for {title!r} across Tiers 1-3.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fetch_series_art.py",
        description="3-Tier official cover / peak artwork fetcher for manhwa series thumbnails.",
    )
    p.add_argument("--title", required=True, help="Official series title.")
    p.add_argument("--alt-titles", nargs="*", default=[], help="Optional alternate/English/Romaji titles.")
    p.add_argument("--series-dir", type=Path, default=None, help="Series memory folder (checks manual right_peak override).")
    p.add_argument("--panels-dir", type=Path, default=None, help="Chapter 1 panels/ folder for Tier 3 local fallback.")
    p.add_argument("--out-dir", type=Path, required=True, help="Output directory for right_peak.png and art_report.json.")
    p.add_argument("--min-width", type=int, default=800, help="Minimum image width for Tier 2 web candidates (default: 800).")
    p.add_argument("--ignore-manual", action="store_true", help="Ignore manual right_peak override even if present.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = fetch_series_art(
        title=args.title,
        out_dir=args.out_dir,
        series_dir=args.series_dir,
        panels_dir=args.panels_dir,
        alt_titles=args.alt_titles,
        min_width=args.min_width,
        ignore_manual=args.ignore_manual,
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
