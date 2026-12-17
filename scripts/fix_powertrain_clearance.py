#!/usr/bin/env python3
"""
Automatically detects and fixes powertrain-level ground clearance mismatches
in auto-advisor-db batches/*.json files.

When a combined model entry (e.g. Venza XU80 + Crown Signia, Kicks I + II,
Austral + Koleos II) has body_metrics.clearance_mm set for one variant while
another powertrain's own text explicitly states a different clearance_mm,
this script writes explicit "clearance_mm" into that powertrain object.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
from pathlib import Path
from typing import Any

POWERTRAIN_CLEARANCE_REGEX = re.compile(
    r"(?:клиренс\S*\s+(?:составляет\s+|около\s+|до\s+|увеличен\s+до\s+|всего\s+)?|"
    r"дорожн\S+\s+просвет\S*\s+(?:составляет\s+|около\s+)?|"
    r"здесь\s+(?:легков\S+\s+)?)(\d{3})\s*мм",
    re.IGNORECASE,
)

CLEARANCE_NOTE_RANGE_REGEX = re.compile(r"(\d{3})\s*мм", re.IGNORECASE)

MIN_CLEARANCE_MM = 110
MAX_CLEARANCE_MM = 320
MIN_DIFF_MM = 3


def extract_powertrain_clearance_mm(base_clearance: int, pt: dict[str, Any]) -> int | None:
    wif = pt.get("who_is_it_for") or {}
    primary_texts = [
        wif.get("not_for") or "",
        wif.get("ideal_for") or "",
        pt.get("wingman_verdict") or "",
    ]
    secondary_texts = list(pt.get("powertrain_cons") or []) + list(pt.get("powertrain_pros") or [])

    for texts in (primary_texts, secondary_texts):
        for text in texts:
            if not isinstance(text, str):
                continue
            for match in POWERTRAIN_CLEARANCE_REGEX.finditer(text):
                value = int(match.group(1))
                if MIN_CLEARANCE_MM <= value <= MAX_CLEARANCE_MM and abs(value - base_clearance) >= MIN_DIFF_MM:
                    return value
    return None


def find_clearance_note_discrepancies(car: dict[str, Any]) -> list[int]:
    bm = car.get("body_metrics") or {}
    base_clearance = bm.get("clearance_mm")
    note = bm.get("clearance_note") or ""
    if not isinstance(base_clearance, int) or not isinstance(note, str):
        return []

    found = []
    for match in CLEARANCE_NOTE_RANGE_REGEX.finditer(note):
        val = int(match.group(1))
        if MIN_CLEARANCE_MM <= val <= MAX_CLEARANCE_MM and abs(val - base_clearance) >= 15:
            if val not in found:
                found.append(val)
    return found


def process_cars_list(cars: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    fixes: list[str] = []
    warnings: list[str] = []

    for car in cars:
        if not isinstance(car, dict):
            continue
        car_id = car.get("id", "<unknown>")
        bm = car.get("body_metrics") or {}
        base_clearance = bm.get("clearance_mm")
        if not isinstance(base_clearance, int):
            continue

        powertrains = car.get("powertrains") or []
        any_pt_fixed_or_explicit = False
        for pt in powertrains:
            if not isinstance(pt, dict):
                continue
            pt_id = pt.get("powertrain_id", "<unknown>")
            explicit_bm = pt.get("body_metrics") or {}
            if pt.get("clearance_mm") is not None or explicit_bm.get("clearance_mm") is not None:
                any_pt_fixed_or_explicit = True
                continue

            extracted = extract_powertrain_clearance_mm(base_clearance, pt)
            if extracted is not None:
                pt["clearance_mm"] = extracted
                any_pt_fixed_or_explicit = True
                fixes.append(f"{car_id} / {pt_id}: {base_clearance} мм -> {extracted} мм")

        if not any_pt_fixed_or_explicit and len(powertrains) > 1 and os.environ.get("AUDIT_CLEARANCE_NOTES") == "true":
            note_diffs = find_clearance_note_discrepancies(car)
            if note_diffs:
                warnings.append(
                    f"{car_id}: body_metrics.clearance_mm={base_clearance}, "
                    f"но в clearance_note упомянуты {note_diffs} мм (стоит проверить вручную)"
                )

    return fixes, warnings


def process_file(path: str, dry_run: bool = False) -> tuple[list[str], list[str], bool]:
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)

    if isinstance(data, list):
        cars = data
    elif isinstance(data, dict):
        cars = data.get("cars", [])
    else:
        return [], [], False

    if not isinstance(cars, list):
        return [], [], False

    fixes, warnings = process_cars_list(cars)
    changed = len(fixes) > 0

    if changed and not dry_run:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")

    return fixes, warnings, changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Fix per-powertrain clearance_mm in batches/*.json")
    parser.add_argument("--root", default=os.environ.get("DB_REPO_ROOT", "."), help="Path to auto-advisor-db root")
    parser.add_argument("--dry-run", action="store_true", help="Report changes without modifying files")
    args = parser.parse_args()

    batches_pattern = str(Path(args.root) / "batches" / "*.json")
    batch_files = sorted(glob.glob(batches_pattern))
    if not batch_files:
        print(f"No batch files found matching {batches_pattern}")
        return 1

    all_fixes: list[str] = []
    all_warnings: list[str] = []
    modified_files: list[str] = []

    for path in batch_files:
        fixes, warnings, changed = process_file(path, dry_run=args.dry_run)
        all_fixes.extend(f"[{os.path.basename(path)}] {item}" for item in fixes)
        all_warnings.extend(f"[{os.path.basename(path)}] {item}" for item in warnings)
        if changed:
            modified_files.append(path)

    print(f"Scanned {len(batch_files)} batch files.")
    if all_fixes:
        print(f"Fixed {len(all_fixes)} powertrain clearance(s):")
        for line in all_fixes:
            print(f"  - {line}")
    else:
        print("No powertrain clearance mismatches found.")

    if all_warnings:
        print(f"Warnings ({len(all_warnings)}) for manual review:")
        for line in all_warnings:
            print(f"  ! {line}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as sf:
            sf.write("## Powertrain Clearance Audit\n\n")
            sf.write(f"- Scanned files: **{len(batch_files)}**\n")
            sf.write(f"- Fixed powertrains: **{len(all_fixes)}**\n")
            if all_fixes:
                sf.write("\n### Applied fixes\n")
                for line in all_fixes:
                    sf.write(f"- {line}\n")
            if all_warnings:
                sf.write("\n### Warnings (manual review)\n")
                for line in all_warnings:
                    sf.write(f"- {line}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
