#!/usr/bin/env python3
"""Merge per-subagent @panel-cutter JSON part files into stage outputs cleanly."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

MODE_PATTERNS: dict[str, str] = {
    "promo": "promo_part_*.json",
    "detect": "detect_part_*.json",
    "curate": "curate_part_*.json",
}


def _natural_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _load_part_files(parts_dir: Path, pattern: str) -> list[tuple[Path, Any]]:
    if not parts_dir.is_dir():
        raise FileNotFoundError(f"Parts directory not found: {parts_dir}")
    paths = sorted(parts_dir.glob(pattern), key=lambda p: _natural_key(p.name))
    if not paths:
        raise FileNotFoundError(f"No part files matching {pattern!r} found in {parts_dir}")

    # Guard against numeric gaps in numbered sequences (e.g. part_1, part_3 missing part_2)
    numbered: list[int] = []
    for p in paths:
        m = re.search(r"_(\d+)\.json$", p.name)
        if m:
            numbered.append(int(m.group(1)))
    if len(numbered) == len(paths) and len(numbered) > 1:
        expected = list(range(numbered[0], numbered[0] + len(numbered)))
        if numbered != expected:
            missing_nums = sorted(set(expected) - set(numbered))
            raise FileNotFoundError(
                f"Missing part index(es) {missing_nums} in {parts_dir} (found {numbered})"
            )

    loaded: list[tuple[Path, Any]] = []
    for p in paths:
        try:
            raw_text = p.read_text(encoding="utf-8-sig")
            if not raw_text.strip():
                raise ValueError("empty JSON file")
            parsed = json.loads(raw_text)
        except Exception as exc:
            raise ValueError(f"Malformed JSON in part file {p}: {exc}") from exc
        loaded.append((p, parsed))
    return loaded


def _panel_box_key(box: Any) -> tuple[int, ...]:
    if isinstance(box, dict) and "bbox" in box:
        coords = box["bbox"]
    else:
        coords = box
    if not isinstance(coords, (list, tuple)) or len(coords) != 4:
        raise ValueError(f"Invalid panel bounding box {box!r}; expected [y_min, x_min, y_max, x_max]")
    return tuple(int(round(float(v))) for v in coords)


def _gutter_key(item: Any) -> tuple[int | None, str]:
    if not isinstance(item, dict) or "text" not in item:
        raise ValueError(f"Invalid gutter_texts entry {item!r}; expected dict with 'text'")
    if item.get("y_center") is not None:
        y = int(round(float(item["y_center"])))
    elif item.get("y") is not None:
        y = int(round(float(item["y"])))
    elif isinstance(item.get("bbox"), (list, tuple)) and len(item["bbox"]) == 4:
        y = int(round((float(item["bbox"][0]) + float(item["bbox"][2])) / 2.0))
    else:
        raise ValueError(f"Gutter text entry lacks y_center/y/bbox: {item!r}")
    return y, str(item["text"]).strip()


def _merge_promo(parts: list[tuple[Path, Any]]) -> tuple[dict[str, Any], str]:
    dropped_set: set[int] = set()
    reasons: dict[int, str] = {}
    for p, data in parts:
        if not isinstance(data, dict) or not isinstance(data.get("dropped_pages"), list):
            raise ValueError(f"Invalid promo part {p}: expected object with 'dropped_pages' list")
        raw_reasons = data.get("reasons") or {}
        if not isinstance(raw_reasons, dict):
            raise ValueError(f"Invalid promo part {p}: 'reasons' must be an object")
        for page_val in data["dropped_pages"]:
            pnum = int(page_val)
            if pnum < 1:
                raise ValueError(f"Invalid page number {pnum} in {p}")
            dropped_set.add(pnum)
            r_txt = str(raw_reasons.get(str(pnum), raw_reasons.get(pnum, ""))).strip()
            if r_txt and pnum not in reasons:
                reasons[pnum] = r_txt
        for k, v in raw_reasons.items():
            try:
                pnum = int(k)
            except (TypeError, ValueError):
                continue
            r_txt = str(v).strip()
            if pnum in dropped_set and r_txt and pnum not in reasons:
                reasons[pnum] = r_txt

    sorted_pages = sorted(dropped_set)
    merged = {
        "dropped_pages": sorted_pages,
        "reasons": {str(pnum): reasons.get(pnum, "dropped non-story page") for pnum in sorted_pages},
    }
    detail = f"dropped_pages={len(sorted_pages)} {sorted_pages}"
    return merged, detail


def _merge_detect(parts: list[tuple[Path, Any]]) -> tuple[dict[str, Any], str]:
    by_chunk: dict[str, dict[str, Any]] = {}
    seen_boxes: dict[str, set[tuple[int, ...]]] = {}
    seen_gutters: dict[str, set[tuple[int | None, str]]] = {}

    for p, data in parts:
        if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
            raise ValueError(f"Invalid detect part {p}: expected object with 'chunks' list")
        for entry in data["chunks"]:
            if not isinstance(entry, dict) or not entry.get("chunk_id"):
                raise ValueError(f"Invalid chunk object in {p}: missing 'chunk_id'")
            cid = str(entry["chunk_id"])
            rec = by_chunk.setdefault(cid, {"chunk_id": cid, "panels": [], "gutter_texts": []})
            box_set = seen_boxes.setdefault(cid, set())
            gut_set = seen_gutters.setdefault(cid, set())

            raw_panels = entry.get("panels", entry.get("boxes", []))
            if not isinstance(raw_panels, list):
                raise ValueError(f"Invalid 'panels' list for {cid} in {p}")
            for box in raw_panels:
                bkey = _panel_box_key(box)
                if bkey not in box_set:
                    box_set.add(bkey)
                    rec["panels"].append(box)

            raw_gutters = entry.get("gutter_texts", [])
            if not isinstance(raw_gutters, list):
                raise ValueError(f"Invalid 'gutter_texts' list for {cid} in {p}")
            for g in raw_gutters:
                gkey = _gutter_key(g)
                if not gkey[1]:
                    continue
                if gkey not in gut_set:
                    gut_set.add(gkey)
                    rec["gutter_texts"].append(g)

    ordered_chunks = [by_chunk[cid] for cid in sorted(by_chunk.keys(), key=_natural_key)]
    total_panels = sum(len(c["panels"]) for c in ordered_chunks)
    total_gutters = sum(len(c["gutter_texts"]) for c in ordered_chunks)
    merged = {"chunks": ordered_chunks}
    detail = f"chunks={len(ordered_chunks)}, panels={total_panels}, gutter_texts={total_gutters}"
    return merged, detail


def _merge_curate(parts: list[tuple[Path, Any]]) -> tuple[dict[str, Any], str]:
    drops_by_id: dict[str, dict[str, Any]] = {}
    recuts_by_id: dict[str, dict[str, Any]] = {}
    keeps_set: set[str] = set()
    splits_by_id: dict[str, dict[str, Any]] = {}

    for p, data in parts:
        if not isinstance(data, dict):
            raise ValueError(f"Invalid curate part {p}: expected JSON object")
        raw_drops = data.get("drops", data.get("drop", []))
        if raw_drops is None:
            raw_drops = []
        if not isinstance(raw_drops, list):
            raise ValueError(f"Invalid curate part {p}: 'drops' must be a list")

        for item in raw_drops:
            if isinstance(item, str):
                pid = item.strip()
                if not pid:
                    continue
                drops_by_id.setdefault(pid, {"panel_id": pid, "reason": "curated drop", "transfer_text_to": None})
            elif isinstance(item, dict) and item.get("panel_id"):
                pid = str(item["panel_id"]).strip()
                reason = str(item.get("reason", "curated drop")).strip() or "curated drop"
                tx = item.get("transfer_text_to")
                tx_str = str(tx).strip() if tx else None
                prev = drops_by_id.get(pid)
                if prev is None:
                    drops_by_id[pid] = {"panel_id": pid, "reason": reason, "transfer_text_to": tx_str}
                else:
                    if prev["reason"] == "curated drop" and reason != "curated drop":
                        prev["reason"] = reason
                    if prev["transfer_text_to"] is None and tx_str is not None:
                        prev["transfer_text_to"] = tx_str
            else:
                raise ValueError(f"Invalid drop entry {item!r} in {p}")

        for rc in data.get("recuts", []) or []:
            if isinstance(rc, str):
                rpid = rc.strip()
                if rpid:
                    recuts_by_id.setdefault(rpid, {"panel_id": rpid, "reason": "flagged for recut"})
            elif isinstance(rc, dict) and rc.get("panel_id"):
                rpid = str(rc["panel_id"]).strip()
                rreason = str(rc.get("reason", "flagged for recut")).strip() or "flagged for recut"
                prev_r = recuts_by_id.get(rpid)
                if prev_r is None:
                    recuts_by_id[rpid] = {"panel_id": rpid, "reason": rreason}
                elif prev_r["reason"] == "flagged for recut" and rreason != "flagged for recut":
                    prev_r["reason"] = rreason
            else:
                raise ValueError(f"Invalid recut entry {rc!r} in {p}")

        for kid in data.get("keeps", []) or []:
            if str(kid).strip():
                keeps_set.add(str(kid).strip())

        for sp in data.get("splits", []) or []:
            if isinstance(sp, dict) and sp.get("panel_id"):
                spid = str(sp["panel_id"]).strip()
                splits_by_id.setdefault(spid, sp)
            else:
                raise ValueError(f"Invalid split entry {sp!r} in {p}")

    # Drop decisions win if a panel appeared in both keeps/recuts and drops
    keeps_sorted = sorted((k for k in keeps_set if k not in drops_by_id), key=_natural_key)
    drops_sorted = [drops_by_id[pid] for pid in sorted(drops_by_id.keys(), key=_natural_key)]
    recuts_sorted = [
        recuts_by_id[pid]
        for pid in sorted((k for k in recuts_by_id if k not in drops_by_id), key=_natural_key)
    ]
    splits_sorted = [splits_by_id[pid] for pid in sorted(splits_by_id.keys(), key=_natural_key)]

    merged: dict[str, Any] = {"drops": drops_sorted}
    if recuts_sorted:
        merged["recuts"] = recuts_sorted
    if keeps_sorted:
        merged["keeps"] = keeps_sorted
    if splits_sorted:
        merged["splits"] = splits_sorted
    detail = (
        f"drops={len(drops_sorted)}, recuts={len(recuts_sorted)}, "
        f"keeps={len(keeps_sorted)}, splits={len(splits_sorted)}"
    )
    return merged, detail


def merge_parts(mode: str, parts_dir: Path, out_path: Path, cleanup: bool = False) -> dict[str, Any]:
    """Merge `<mode>_part_*.json` files in `parts_dir` into `out_path`."""
    if mode not in MODE_PATTERNS:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {sorted(MODE_PATTERNS)}")
    parts = _load_part_files(parts_dir, MODE_PATTERNS[mode])
    if mode == "promo":
        merged, detail = _merge_promo(parts)
    elif mode == "detect":
        merged, detail = _merge_detect(parts)
    else:
        merged, detail = _merge_curate(parts)

    _atomic_write_json(out_path, merged)
    if cleanup:
        for p, _ in parts:
            p.unlink(missing_ok=True)
    return {
        "mode": mode,
        "parts_count": len(parts),
        "out_path": str(out_path),
        "detail": detail,
        "merged": merged,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge_panel_parts.py",
        description="Merge per-subagent @panel-cutter JSON part files into stage artifacts.",
    )
    parser.add_argument("--mode", required=True, choices=sorted(MODE_PATTERNS), help="Part file mode to merge.")
    parser.add_argument("--parts-dir", required=True, type=Path, help="Directory holding *_part_*.json files.")
    parser.add_argument("--out", required=True, type=Path, help="Output merged JSON path.")
    parser.add_argument("--cleanup", action="store_true", help="Delete merged part files after atomic write.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = merge_parts(args.mode, args.parts_dir, args.out, cleanup=args.cleanup)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK: Merged {res['parts_count']} '{res['mode']}' part(s) -> {res['out_path']}\n"
        f"STATS: {res['detail']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
