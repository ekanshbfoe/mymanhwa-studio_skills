#!/usr/bin/env python3
"""Apply contact-sheet curation drops, transfer gutter text to surviving panels, renumber, and validate."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_log import emit_cli_result  # noqa: E402
from schemas import PanelsManifest  # noqa: E402


def _parse_curation(curation_data: Any) -> dict[str, dict[str, str | None]]:
    """Normalize curation JSON into {panel_id: {'reason': str, 'transfer_text_to': str | None}}."""
    if isinstance(curation_data, dict):
        items = curation_data.get("drops", curation_data.get("drop", []))
    elif isinstance(curation_data, list):
        items = curation_data
    else:
        raise ValueError("Unsupported curation JSON format")

    drops: dict[str, dict[str, str | None]] = {}
    for entry in items:
        if isinstance(entry, str):
            drops[entry] = {"reason": "curated drop", "transfer_text_to": None}
        elif isinstance(entry, dict) and entry.get("panel_id"):
            drops[str(entry["panel_id"])] = {
                "reason": str(entry.get("reason", "curated drop")),
                "transfer_text_to": entry.get("transfer_text_to"),
            }
    return drops


def apply_curation(work_dir: Path, curation_path: Path) -> dict[str, Any]:
    """Drop flagged panels, transfer gutter_text_before/after cleanly, renumber p_0001..p_NNNN, and validate."""
    panels_path = work_dir / "panels.json"
    if not panels_path.is_file():
        raise FileNotFoundError(f"panels.json not found in {work_dir}")
    if not curation_path.is_file():
        raise FileNotFoundError(f"curation JSON not found: {curation_path}")

    manifest = json.loads(panels_path.read_text(encoding="utf-8-sig"))
    PanelsManifest.model_validate(manifest)

    panels: list[dict[str, Any]] = manifest["panels"]
    drops = _parse_curation(json.loads(curation_path.read_text(encoding="utf-8-sig")))

    surviving_indices = [i for i, p in enumerate(panels) if p["panel_id"] not in drops]
    if not surviving_indices:
        raise ValueError("Curation cannot drop every panel in panels.json")

    id_to_idx = {p["panel_id"]: i for i, p in enumerate(panels)}
    transfers: list[dict[str, Any]] = []

    for idx, p in enumerate(panels):
        pid = p["panel_id"]
        if pid not in drops:
            continue
        before_texts = list(p.get("gutter_text_before", []))
        after_texts = list(p.get("gutter_text_after", []))
        if not before_texts and not after_texts:
            continue

        explicit_target = drops[pid].get("transfer_text_to")
        target_idx: int | None = None
        if explicit_target and explicit_target in id_to_idx and explicit_target not in drops:
            target_idx = id_to_idx[explicit_target]

        next_surviving = next((s for s in surviving_indices if s > idx), None)
        prev_surviving = next((s for s in reversed(surviving_indices) if s < idx), None)

        if before_texts:
            dest_idx = target_idx if target_idx is not None else (next_surviving if next_surviving is not None else prev_surviving)
            assert dest_idx is not None
            dest = panels[dest_idx]
            if dest_idx > idx:
                dest["gutter_text_before"] = before_texts + list(dest.get("gutter_text_before", []))
            else:
                dest["gutter_text_after"] = list(dest.get("gutter_text_after", [])) + before_texts
            transfers.append({"from": pid, "to": dest["panel_id"], "field": "before", "count": len(before_texts)})

        if after_texts:
            dest_idx = target_idx if target_idx is not None else (prev_surviving if prev_surviving is not None else next_surviving)
            assert dest_idx is not None
            dest = panels[dest_idx]
            if dest_idx < idx:
                dest["gutter_text_after"] = list(dest.get("gutter_text_after", [])) + after_texts
            else:
                dest["gutter_text_before"] = after_texts + list(dest.get("gutter_text_before", []))
            transfers.append({"from": pid, "to": dest["panel_id"], "field": "after", "count": len(after_texts)})

    # Keep only surviving panels and renumber files safely via temp staging
    kept = [panels[i] for i in surviving_indices]
    dropped_ids = [p["panel_id"] for p in panels if p["panel_id"] in drops]

    panels_dir = work_dir / "panels"
    tmp_dir = work_dir / "_renumber_tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        for new_order, p in enumerate(kept, start=1):
            old_img = work_dir / p["image_path"]
            new_pid = f"p_{new_order:04d}"
            shutil.copy2(old_img, tmp_dir / f"{new_pid}.png")
            p["panel_id"] = new_pid
            p["order"] = new_order
            p["image_path"] = f"panels/{new_pid}.png"

        for old_file in panels_dir.glob("p_*.png"):
            old_file.unlink()
        for staged in tmp_dir.glob("p_*.png"):
            shutil.move(str(staged), str(panels_dir / staged.name))
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)

    manifest["panels"] = kept
    PanelsManifest.model_validate(manifest)
    panels_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    report = {
        "original_count": len(panels),
        "dropped_count": len(dropped_ids),
        "final_count": len(kept),
        "dropped": [{"panel_id": pid, **drops[pid]} for pid in dropped_ids],
        "text_transfers": transfers,
    }
    (work_dir / "curation_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    val = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_DIR / "validate_stage.py"),
            "--stage",
            "panels",
            "--file",
            str(panels_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if val.returncode != 0:
        raise RuntimeError(f"validate_stage.py failed after curation: {val.stderr or val.stdout}")

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apply_curation.py",
        description="Apply contact-sheet drops, transfer gutter text cleanly, renumber panels, and validate panels.json.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory containing panels.json.")
    parser.add_argument("--curation", required=True, type=Path, help="JSON file listing dropped panel_ids and optional transfer targets.")
    parser.add_argument("--verbose", action="store_true", help="Print full JSON report to stdout instead of compact summary.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = apply_curation(args.work_dir, args.curation)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    summary = [
        (
            f"OK: Applied curation ({report['original_count']} -> {report['final_count']} panels, "
            f"dropped={report['dropped_count']}, text_transfers={len(report['text_transfers'])})"
        )
    ]
    emit_cli_result(args.work_dir, "apply_curation", report, summary, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
