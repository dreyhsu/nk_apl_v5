"""Recursive raw-image Excel reports retain production matcher diagnostics."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from openpyxl import load_workbook

from apl_matching import APLMatcher
from scripts.image_match_batch import collect_images, main, parse_metadata, write_report


class BatchReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.output = self.root / "reports" / "report.xlsx"
        self.config_path = self.root / "workflow.json"
        self.states = ["50_COVER_CLOSED_CARD_PRESENT", "50_COVER_CLOSED", "CUSTOM_REJECT"]
        self.config = {"inspection_mode": "single_snapshot_cover_card", "template_root": "templates",
                       "reference_size": [64, 64], "search_roi": [0, 0, 48, 48],
                       "target_state": self.states[0], "snapshot_reject_states": self.states[1:],
                       "threshold": 0.8, "min_gap": 0.05, "template_angles_deg": [-1, 0, 1]}
        self.config_path.write_text(json.dumps(self.config))
        rng = np.random.default_rng(112)
        self.frames = []
        for state in self.states:
            folder = self.root / "templates" / state
            folder.mkdir(parents=True)
            sample = rng.integers(0, 256, (16, 16), dtype=np.uint8)
            cv2.imwrite(str(folder / "sample.png"), sample)
            frame = np.zeros((64, 64, 3), dtype=np.uint8)
            frame[5:21, 7:23] = cv2.cvtColor(sample, cv2.COLOR_GRAY2BGR)
            self.frames.append(frame)

    def add_image(self, folder="a", result="OK", state=0, attempt="f634af24b125"):
        path = self.inputs / folder / (
            f"20261013T012310944Z_K2V520S1PI7B36A246C_{result}_ea8820e81c7d_{attempt}_raw.png")
        path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(path), self.frames[state])
        return path

    def run_batch(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(["--input", str(self.inputs), "--config", str(self.config_path),
                         "--excel", str(self.output), *extra])

    def read_rows(self):
        workbook = load_workbook(self.output)
        self.addCleanup(workbook.close)
        sheet = workbook["Images"]
        headers = [cell.value for cell in sheet[1]]
        return workbook, [dict(zip(headers, values)) for values in sheet.iter_rows(min_row=2, values_only=True)]

    def test_runtime_metadata_and_underscore_results(self):
        for result in ("OK", "NOT_MATCHED", "TIMEOUT_PASS"):
            path = self.add_image(result=result)
            metadata = parse_metadata(path)
            self.assertEqual(metadata["runtime_result"], result)
            self.assertEqual(metadata["datetime_utc"].isoformat(), "2026-10-13T01:23:10.944000")
            self.assertEqual(metadata["sn"], "K2V520S1PI7B36A246C")
            self.assertEqual(metadata["attempt_id"], "f634af24b125")
        renamed = path.with_name(path.name.replace("K2V520S1PI7B36A246C", "SN_WITH_UNDERSCORES"))
        self.assertEqual(parse_metadata(renamed)["sn"], "SN_WITH_UNDERSCORES")
        for name in ("unknown_raw.png", path.name.replace("20261013", "20261399")):
            self.assertIn("metadata_warning", parse_metadata(Path(name)))

    def test_recursive_report_matches_direct_evaluation_and_preserves_inputs(self):
        paths = [self.add_image("z", state=1), self.add_image("a/巢狀", state=0),
                 self.add_image("a", result="NOT_MATCHED", state=2)]
        # Same filename in different folders must retain separate rows.
        for path in paths:
            path.with_name(path.stem + "_overlay.png").write_bytes(path.read_bytes())
            path.with_name(path.stem.removesuffix("_raw") + "_result.png").write_bytes(path.read_bytes())
        (self.inputs / "movie.mp4").write_bytes(b"not an image")
        (self.inputs / "image_match_labels.json").write_text('{"example": true}')
        (self.inputs / "image_match_results.json").write_text('["existing"]')
        before = {p: p.read_bytes() for p in self.inputs.rglob("*") if p.is_file()}
        images, skipped = collect_images(self.inputs)
        self.assertEqual(images, sorted(paths, key=lambda p: p.relative_to(self.inputs).as_posix()))
        self.assertEqual(skipped["non-raw image"], 6)
        self.assertEqual(self.run_batch(), 0)
        self.assertEqual(before, {p: p.read_bytes() for p in self.inputs.rglob("*") if p.is_file()})
        workbook, rows = self.read_rows()
        self.assertEqual(workbook.sheetnames, ["Summary", "Images"])
        self.assertEqual(len(rows), 3)
        matcher = APLMatcher(self.config, self.config_path)
        for path, row in zip(images, rows):
            frame = cv2.imread(str(path))
            result = matcher.evaluate_snapshot(frame)
            if result['accepted']:
                x, y, w, h = result['box']
                gray = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
                expected_quality = (gray.mean(), gray.std(), cv2.Laplacian(gray, cv2.CV_64F).var())
                for key, value in zip(('brightness', 'contrast', 'sharpness'), expected_quality):
                    self.assertIsInstance(row[key], (int, float))
                    self.assertAlmostEqual(row[key], value)
            else:
                self.assertTrue(all(row[key] is None for key in ('brightness', 'contrast', 'sharpness')))
            self.assertEqual(row["relative_path"], path.relative_to(self.inputs).as_posix())
            self.assertEqual(row["detect_result"], "PASS" if result["accepted"] else "NOT_MATCHED")
            self.assertAlmostEqual(row["match_score"], result["score"])
            self.assertAlmostEqual(row["ng_gap"], result["gap"])
            self.assertAlmostEqual(row["gap_margin"], result["gap"] - matcher.min_gap)
            for state in self.states:
                self.assertAlmostEqual(row[f"score:{state}"], result["class_scores"][state])
                self.assertEqual(row[f"angle_deg:{state}"], result["class_angles_deg"][state])
            for state in self.states[1:]:
                self.assertAlmostEqual(row[f"reject_margin:{state}"], result["reject_margins"][state])
        self.assertTrue(any(row["ng_gap"] < 0 for row in rows))
        overall = next(row for row in workbook["Summary"].iter_rows(values_only=True) if row[0] == "ALL")
        self.assertEqual(overall[1:5], (3, 1, 2, 0))
        self.assertEqual(workbook["Images"].freeze_panes, "D2")
        self.assertTrue(workbook["Images"].auto_filter.ref)
        self.assertTrue(workbook["Images"].conditional_formatting)

    def test_errors_and_missing_metadata_keep_rows_and_blank_diagnostics(self):
        path = self.add_image()
        (self.inputs / "broken_raw.jpg").write_bytes(b"broken")
        cv2.imwrite(str(self.inputs / "small_raw.png"), np.zeros((8, 8, 3), np.uint8))
        cv2.imwrite(str(self.inputs / "=formula_raw.png"), self.frames[0])
        self.assertEqual(self.run_batch(), 1)
        workbook, rows = self.read_rows()
        self.assertEqual(len(rows), 4)
        errors = [row for row in rows if row["detect_result"] == "ERROR"]
        self.assertEqual(len(errors), 2)
        for row in errors:
            self.assertTrue(row["error"])
            self.assertIsNone(row["match_score"])
            self.assertIsNone(row["ng_gap"])
        unidentified = next(row for row in rows if row["filename"] == "=formula_raw.png")
        self.assertTrue(unidentified["metadata_warning"])
        self.assertIsNone(unidentified["datetime_utc"])
        self.assertEqual(unidentified["detect_result"], "PASS")
        self.assertTrue(path.exists())
        self.assertFalse(any(cell.data_type == "f" for row in workbook["Images"] for cell in row))

    def test_startup_failures_do_not_replace_existing_report(self):
        self.output.parent.mkdir()
        self.output.write_bytes(b"existing report")
        for extra in ([], ["--input", str(self.root / "missing")]):
            with self.assertRaises(SystemExit) as raised:
                self.run_batch(*extra)
            self.assertEqual(raised.exception.code, 2)
        self.add_image()
        self.config["snapshot_reject_states"] = ["MISSING"]
        self.config_path.write_text(json.dumps(self.config))
        with self.assertRaises(SystemExit) as raised:
            self.run_batch()
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.output.read_bytes(), b"existing report")

    def test_atomic_save_failure_preserves_existing_workbook(self):
        self.output.parent.mkdir()
        self.output.write_bytes(b"previous workbook")
        matcher = APLMatcher(self.config, self.config_path)
        rows = [{"folder": ".", "detect_result": "ERROR", "error": "example"}]
        with patch("scripts.image_match_batch.os.replace", side_effect=PermissionError("file open")):
            with self.assertRaises(PermissionError):
                write_report(self.output, rows, {}, matcher, self.config_path, self.inputs)
        self.assertEqual(self.output.read_bytes(), b"previous workbook")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_legacy_evaluation_and_dynamic_columns(self):
        self.config.update(inspection_mode="legacy_workflow", steps=self.states[:1],
                           ng_states=self.states[1:2], removal_state=self.states[2])
        self.config_path.write_text(json.dumps(self.config))
        path = self.add_image()
        self.assertEqual(self.run_batch(), 0)
        _, rows = self.read_rows()
        result = APLMatcher(self.config, self.config_path).evaluate(cv2.imread(str(path)))
        self.assertAlmostEqual(rows[0]["ng_gap"], result["gap"])
        self.assertAlmostEqual(rows[0]["match_score"], result["score"])
        self.assertFalse(any(key.startswith("reject_margin:") for key in rows[0]))


if __name__ == "__main__":
    unittest.main()
