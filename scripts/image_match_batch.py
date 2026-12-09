#!/usr/bin/env python3
"""Recursively inspect *_raw images and write an Excel diagnostic report.

Install dependencies with: python -m pip install -r requirements.txt
Run from any directory: python /path/to/scripts/image_match_batch.py
Inputs, labels, and existing JSON reports are never modified.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apl_matching import UNKNOWN, APLMatcher  # noqa: E402
from snapshot_diagnostics import winner_diagnostic  # noqa: E402
from image_quality import measure_match_quality  # noqa: E402

SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
# Parse IDs from the right: SN and station results may contain underscores.
RUNTIME_NAME = re.compile(
    r"^(?P<stamp>\d{8}T\d{9}Z)_(?P<sn>.+)_(?P<runtime_result>TIMEOUT_PASS|NOT_MATCHED|OK)"
    r"_(?P<cycle_id>[0-9a-fA-F]{12})_(?P<attempt_id>[0-9a-fA-F]+)_raw$"
)
BASE_COLUMNS = [
    "datetime_utc", "sn", "runtime_result", "folder", "filename", "relative_path",
    "cycle_id", "attempt_id", "detect_result", "raw_state", "reason", "match_score",
    "ng_gap", "threshold", "min_gap", "score_margin", "gap_margin", "winning_state",
    "winning_score", "winning_gap", "diagnostic_code", "failed_reject_states",
    "mcio_card_present", "cover_closed", "card_margin", "cover_margin", "template",
    "angle_deg", "brightness", "contrast", "sharpness",
    "image_width", "image_height", "evaluation_ms", "metadata_warning", "error",
]


def collect_images(root):
    files = sorted((p for p in root.rglob("*") if p.is_file()),
                   key=lambda p: p.relative_to(root).as_posix())
    images, skipped = [], Counter()
    for path in files:
        if path.suffix.lower() not in SUFFIXES:
            skipped["unsupported/non-image"] += 1
        elif not path.stem.lower().endswith("_raw"):
            skipped["non-raw image"] += 1
        else:
            images.append(path)
    return images, skipped


def parse_metadata(path):
    match = RUNTIME_NAME.fullmatch(path.stem)
    if match is None:
        return {"metadata_warning": "Filename does not follow the runtime naming convention"}
    values = match.groupdict()
    try:
        # Excel has no timezone-aware datetime type; the column explicitly denotes UTC.
        stamp = datetime.strptime(values.pop("stamp"), "%Y%m%dT%H%M%S%fZ")
    except ValueError as exc:
        return {"metadata_warning": f"Invalid runtime timestamp: {exc}"}
    return {"datetime_utc": stamp, **values}


def inspect_image(path, root, matcher):
    import cv2
    import numpy as np

    row = {"folder": path.parent.relative_to(root).as_posix(), "filename": path.name,
           "relative_path": path.relative_to(root).as_posix(),
           "threshold": matcher.threshold, "min_gap": matcher.min_gap,
           **parse_metadata(path)}
    try:
        frame = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None or not frame.size:
            raise ValueError("not a decodable image")
        height, width = frame.shape[:2]
        row.update(image_width=width, image_height=height)
        if (width, height) != matcher.size:
            raise ValueError(f"image is {width}x{height}; must be {matcher.size[0]}x{matcher.size[1]} "
                             "to match golden samples (no auto-scaling)")
        started = time.perf_counter()
        snapshot = matcher.inspection_mode == "single_snapshot_cover_card"
        result = matcher.evaluate_snapshot(frame) if snapshot else matcher.evaluate(frame)
        passed = bool(result['accepted']) if snapshot else result['raw'] != UNKNOWN
        quality = measure_match_quality(frame, result.get('box')) if passed else {}
        row["evaluation_ms"] = (time.perf_counter() - started) * 1000
    except (OSError, ValueError, cv2.error) as exc:
        row.update(detect_result="ERROR", error=str(exc))
        return row

    passed = bool(result["accepted"]) if snapshot else result["raw"] != UNKNOWN
    diagnostic = winner_diagnostic(result["class_scores"], matcher.threshold, matcher.min_gap)
    row.update(detect_result="PASS" if passed else "NOT_MATCHED", raw_state=result["raw"],
               reason=result["reason"], match_score=result["score"], ng_gap=result["gap"],
               score_margin=result["score"] - matcher.threshold,
               gap_margin=result["gap"] - matcher.min_gap,
               failed_reject_states=", ".join(result.get("failed_reject_states", [])),
               template=result.get("template"), angle_deg=result.get("angle_deg"), **diagnostic)
    row.update(result.get("conditions", {}))
    row.update({key: quality.get(key) for key in ('brightness', 'contrast', 'sharpness')})
    for state, score in result["class_scores"].items():
        row[f"score:{state}"] = score
        row[f"angle_deg:{state}"] = result.get("class_angles_deg", {}).get(state)
    for state, margin in result.get("reject_margins", {}).items():
        row[f"reject_margin:{state}"] = margin
    return row


def aggregate(rows):
    counts = Counter(row["detect_result"] for row in rows)
    scores = [row["match_score"] for row in rows if row.get("match_score") is not None]
    gaps = [row["ng_gap"] for row in rows if row.get("ng_gap") is not None]
    return [len(rows), counts["PASS"], counts["NOT_MATCHED"], counts["ERROR"],
            min(scores) if scores else None, sum(scores) / len(scores) if scores else None,
            min(gaps) if gaps else None, sum(gaps) / len(gaps) if gaps else None]


def _append_text_safe(sheet, values):
    """Keep filename/config text literal, including strings starting with '='."""
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def write_report(output, rows, skipped, matcher, config_path, input_root):
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Summary"
    images = workbook.create_sheet("Images")
    columns = BASE_COLUMNS + [name for state in matcher.samples
                              for name in (f"score:{state}", f"angle_deg:{state}")]
    if matcher.inspection_mode == "single_snapshot_cover_card":
        columns += [f"reject_margin:{state}" for state in matcher.snapshot_reject_states]
    if len(rows) > 1_048_575:
        raise ValueError("Too many images for one Excel worksheet")
    _append_text_safe(images, columns)
    for row in rows:
        _append_text_safe(images, [row.get(name) for name in columns])
    images.freeze_panes = "D2"
    images.auto_filter.ref = images.dimensions
    images.sheet_view.zoomScale = 85
    for index, name in enumerate(columns, 1):
        letter = get_column_letter(index)
        images.column_dimensions[letter].width = (
            38 if name in {"error", "metadata_warning", "relative_path", "filename", "failed_reject_states"}
            else 27 if name.startswith(("score:", "angle_deg:", "reject_margin:")) else 24)
        for cells in images.iter_rows(min_row=2, min_col=index, max_col=index):
            cell = cells[0]
            if name == "datetime_utc":
                cell.number_format = 'yyyy-mm-dd hh:mm:ss.000"Z"'
            elif isinstance(cell.value, float):
                cell.number_format = "0.000000" if name != "evaluation_ms" else "0.000"
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    for cells in images.iter_rows(min_row=2):
        lines = max((1 + len(str(cell.value or "")) // max(1, int(
            images.column_dimensions[cell.column_letter].width) - 2) for cell in cells), default=1)
        images.row_dimensions[cells[0].row].height = max(30, 15 * lines)
    red = PatternFill("solid", fgColor="FCE4D6")
    for name in ["score_margin", "gap_margin", "card_margin", "cover_margin", "ng_gap"] + [
            key for key in columns if key.startswith("reject_margin:")]:
        letter = get_column_letter(columns.index(name) + 1)
        images.conditional_formatting.add(f"{letter}2:{letter}{len(rows) + 1}",
                                         CellIsRule(operator="lessThan", formula=["0"], fill=red))
    result_letter = get_column_letter(columns.index("detect_result") + 1)
    for state in ("NOT_MATCHED", "ERROR"):
        images.conditional_formatting.add(f"{result_letter}2:{result_letter}{len(rows) + 1}",
                                         CellIsRule(operator="equal", formula=[f'"{state}"'], fill=red))

    summary_rows = [
        ["Recursive raw image matching report"],
        ["Generated at UTC", datetime.now(timezone.utc).isoformat(timespec="milliseconds")],
        ["Input root", str(input_root)], ["Configuration", str(config_path.resolve())],
        ["Inspection mode", matcher.inspection_mode], ["Score threshold", matcher.threshold],
        ["Minimum gap", matcher.min_gap], ["Reference size", " x ".join(map(str, matcher.size))],
        ["Search ROI (x, y, w, h)", ", ".join(map(str, matcher.roi))],
        ["Template angles (degrees)", ", ".join(map(str, matcher.template_angles_deg))],
        ["Evaluation", "Independent still images; consecutive-hit counting is not simulated."],
        ["NG gap", "Snapshot: minimum target-minus-reject score. Legacy: top-minus-runner-up score (matcher gap)."],
        ["Results", "runtime_result is filename metadata; detect_result is the fresh evaluation. No accuracy metrics."],
        ["Margins", "score_margin = match_score - threshold; gap_margin = ng_gap - min_gap."],
        ["Timestamps", "Filename Z is UTC; Excel datetime cells are displayed in UTC with milliseconds."],
        ["Missing values", "Blank diagnostics mean unavailable, including failed image evaluations."],
        ["Quality crop", "Accepted match box from the unannotated original BGR frame; PASS only."],
        ["Brightness", "Mean OpenCV grayscale intensity (0–255)."],
        ["Contrast", "Population standard deviation of grayscale intensity."],
        ["Sharpness", "Variance of cv2.Laplacian(gray, cv2.CV_64F), default kernel and border."],
        [],
        ["Folder", "Images", "PASS", "NOT_MATCHED", "ERROR", "Min score", "Mean score", "Min NG gap", "Mean NG gap"],
        ["ALL", *aggregate(rows)],
    ]
    folders = {}
    for row in rows:
        folders.setdefault(row["folder"], []).append(row)
    summary_rows += [[folder, *aggregate(group)] for folder, group in sorted(folders.items())]
    summary_rows += [[], ["Failure reason", "Count"]]
    reasons = Counter(row["reason"] for row in rows if row["detect_result"] == "NOT_MATCHED")
    summary_rows += [[reason, count] for reason, count in sorted(reasons.items())]
    summary_rows += [[], ["Skipped file category", "Count"],
                     ["Total skipped", sum(skipped.values())]]
    summary_rows += [[reason, count] for reason, count in sorted(skipped.items())]
    summary_rows += [["Metadata warnings", sum(bool(row.get("metadata_warning")) for row in rows)],
                     [], ["Template state", "Folder", "Sample count"]]
    summary_rows += [[state, str(matcher.sample_folders[state]), len(samples)]
                     for state, samples in matcher.samples.items()]
    for values in summary_rows:
        _append_text_safe(summary, values)
    summary.freeze_panes = "B2"
    summary.column_dimensions["A"].width = 44
    summary.column_dimensions["B"].width = 68
    for letter in "CDEFGHI":
        summary.column_dimensions[letter].width = 20
    for row in summary:
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if isinstance(cell.value, float):
                cell.number_format = "0.000000"
        # Allow full provenance paths and explanatory notes to wrap visibly.
        longest = max((len(str(cell.value or "")) for cell in row), default=0)
        summary.row_dimensions[row[0].row].height = max(30, 15 * (1 + longest // 60))
    header_names = {"Folder", "Failure reason", "Skipped file category", "Template state"}
    for sheet in (summary, images):
        headers = [1] if sheet is images else [1] + [
            row[0].row for row in summary if row[0].value in header_names]
        for index in headers:
            for cell in sheet[index]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="24476A")
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            sheet.row_dimensions[index].height = 44

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".xlsx", delete=False) as stream:
            temporary = Path(stream.name)
        workbook.save(temporary)
        os.replace(temporary, output)
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "test_assets", help="Root to scan recursively")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "apl_workflow.json")
    parser.add_argument("--excel", type=Path, default=ROOT / "test_output" / "image_match_report.xlsx")
    args = parser.parse_args(argv)
    root, output = args.input.resolve(), args.excel.resolve()
    if not root.is_dir():
        parser.error(f"Input must be a directory: {root}")
    if output.suffix.lower() != ".xlsx":
        parser.error("--excel must have an .xlsx extension")
    try:
        import cv2
        import openpyxl  # noqa: F401
    except ImportError as exc:
        parser.error(f"Missing dependency: {exc}. Install with python -m pip install -r {ROOT / 'requirements.txt'}")
    try:
        images, skipped = collect_images(root)
        if not images:
            parser.error(f"No supported *_raw images found in {root}")
        if output == args.config.resolve():
            parser.error("Excel output and workflow config must use different paths")
        config = json.loads(args.config.read_bytes())
        if not isinstance(config, dict):
            raise ValueError("Workflow configuration must be a JSON object")
        matcher = APLMatcher(config, str(args.config))
    except (OSError, ValueError, KeyError, TypeError, cv2.error) as exc:
        parser.error(f"Cannot initialize batch: {exc}")
    print(f"Evaluating {len(images)} raw images; skipped {sum(skipped.values())} files")
    rows = []
    for index, path in enumerate(images, 1):
        row = inspect_image(path, root, matcher)
        rows.append(row)
        detail = row.get("error") or f"score={row['match_score']:.6f} gap={row['ng_gap']:.6f}"
        print(f"[{index}/{len(images)}] {row['relative_path']}: {row['detect_result']} {detail}", flush=True)
    try:
        write_report(output, rows, skipped, matcher, args.config, root)
    except (OSError, ValueError) as exc:
        parser.error(f"Cannot save Excel report {output}: {exc}")
    counts = Counter(row["detect_result"] for row in rows)
    print(f"Wrote {output}: PASS={counts['PASS']}, NOT_MATCHED={counts['NOT_MATCHED']}, ERROR={counts['ERROR']}")
    return 1 if counts["ERROR"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
