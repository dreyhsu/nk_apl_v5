"""Known-transform and rejection checks for the standalone mold locator."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from scripts.mold_orb import MoldORB, ROOT, main, read_image, write_image


class MoldORBTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = read_image(ROOT / "templates/mold/01.png")

    def transformed_frame(self):
        # Ground truth includes rotation, scale, translation and perspective.
        H = np.array([[1.08, -0.08, 175], [0.07, 1.08, 125],
                      [0.00012, -0.00008, 1]], np.float64)
        frame = cv2.warpPerspective(self.template, H, (700, 500),
                                    borderValue=(70, 70, 70))
        return frame, H

    def test_recovers_known_transform_in_original_frame_coordinates(self):
        frame, H = self.transformed_frame()
        # Simulate a small exposure change in the camera frame.
        frame = cv2.convertScaleAbs(frame, alpha=0.9, beta=8)
        locator = MoldORB(self.template)
        result = locator.detect(frame)
        self.assertTrue(result["found"], result)
        expected = cv2.perspectiveTransform(locator.target.reshape(1, 1, 2), H)[0, 0]
        np.testing.assert_allclose(result["xy"], expected, atol=3)
        self.assertGreaterEqual(result["inliers"], 8)
        self.assertGreaterEqual(result["alignment_error_px"], 0)
        self.assertLessEqual(result["alignment_error_px"], 3)
        self.assertEqual(result["alignment_error_px"], result["reprojection_rmse_px"])
        # Ground truth orientation from two points along the local template X axis.
        local_axis = np.float32([locator.target - [10, 0], locator.target + [10, 0]])
        mapped = cv2.perspectiveTransform(local_axis.reshape(-1, 1, 2), H)[:, 0]
        direction = mapped[1] - mapped[0]
        expected_angle = np.degrees(np.arctan2(direction[1], direction[0]))
        self.assertAlmostEqual(result["rotation_deg"], expected_angle, delta=1)

    def test_rotation_sign_and_translation_invariance(self):
        locator = MoldORB(self.template)
        for angle in (-15, 0, 15):
            with self.subTest(clockwise_degrees=angle):
                theta = np.radians(angle)
                H = np.array([[np.cos(theta), -np.sin(theta), 220],
                              [np.sin(theta), np.cos(theta), 160],
                              [0, 0, 1]], np.float64)
                frame = cv2.warpPerspective(self.template, H, (700, 500),
                                            borderValue=(70, 70, 70))
                result = locator.detect(frame)
                self.assertTrue(result["found"], result)
                self.assertAlmostEqual(result["rotation_deg"], angle, delta=1)

    def test_custom_target_point_is_projected(self):
        frame, H = self.transformed_frame()
        target = np.float32([85, 95])
        result = MoldORB(self.template, target_point=target).detect(frame)
        self.assertTrue(result["found"], result)
        expected = cv2.perspectiveTransform(target.reshape(1, 1, 2), H)[0, 0]
        np.testing.assert_allclose(result["xy"], expected, atol=3)

    def test_absent_target_does_not_publish_coordinates(self):
        locator = MoldORB(self.template)
        frames = [np.zeros((500, 700, 3), np.uint8),
                  np.random.default_rng(42).integers(0, 256, (500, 700, 3), dtype=np.uint8)]
        for frame in frames:
            with self.subTest(textured=bool(frame.any())):
                result = locator.detect(frame)
                self.assertFalse(result["found"], result)
                self.assertIsNone(result["xy"])
                self.assertIsNone(result["corners"])
                self.assertIsNone(result["rotation_deg"])
                self.assertIsNone(result["alignment_error_px"])

    def test_blank_reference_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Not enough ORB features"):
            MoldORB(np.zeros_like(self.template))

    def test_cli_writes_overlay_features_and_json_for_match_and_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frame, _ = self.transformed_frame()
            for name, image, expected in (("found", frame, 0),
                                          ("absent", np.zeros_like(frame), 1)):
                with self.subTest(name=name), contextlib.redirect_stdout(io.StringIO()):
                    source = root / f"{name}.png"
                    output = root / "results" / f"{name}.jpg"
                    write_image(source, image)
                    self.assertEqual(main(["--frame", str(source), "--output", str(output)]), expected)
                    overlay = read_image(output)
                    self.assertEqual(overlay.shape, image.shape)
                    self.assertTrue(output.with_name(f"{name}_features.jpg").is_file())
                    result = json.loads(output.with_suffix(".json").read_text())
                    self.assertEqual(result["found"], expected == 0)
                    if result["found"]:
                        self.assertIsInstance(result["rotation_deg"], float)
                        self.assertIsInstance(result["alignment_error_px"], float)

    def test_cli_refuses_to_overwrite_input(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["--frame", str(ROOT / "templates/mold/01.png"),
                  "--output", str(ROOT / "templates/mold/01.png")])
        self.assertEqual(caught.exception.code, 2)

    def test_folder_variants_are_measured_and_subfolders_are_excluded_on_rerun(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            frame, _ = self.transformed_frame()
            # Same stem, different extensions must produce separate outputs.
            for name in ("camera.png", "camera.jpg"):
                write_image(folder / name, frame)
            nested = folder / "nested"
            nested.mkdir()
            write_image(nested / "ignored.png", frame)
            output = folder / "output"
            output.mkdir()
            write_image(output / "previous.png", frame)
            (folder / "notes.txt").write_text("not an image")
            argv = ["--folder", str(folder), "--seed", "42",
                    "--rotation-range", "4", "--shift-range", "10"]
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(argv)
            self.assertIn(code, (0, 1))
            report = json.loads((output / "results.json").read_text())
            self.assertEqual(report["summary"]["input_images"], 2)
            self.assertEqual(report["summary"]["overlays"], 18)
            self.assertEqual(len(list(output.glob("*_overlay.jpg"))), 18)
            self.assertEqual(report["errors"], [])
            for name in ("camera.png", "camera.jpg"):
                results = [r for r in report["results"] if Path(r["frame"]).name == name]
                self.assertEqual([r["augmentation"]["index"] for r in results], list(range(9)))
                original = results[0]
                self.assertTrue(original["found"])
                for result in results[1:]:
                    augmentation = result["augmentation"]
                    self.assertLessEqual(abs(augmentation["rotation_deg"]), 4)
                    self.assertLessEqual(abs(augmentation["shift_x_px"]), 10)
                    self.assertLessEqual(abs(augmentation["shift_y_px"]), 10)
                    # Independent comparison: detected pose follows applied motion.
                    self.assertTrue(result["found"], result)
                    expected_xy = np.array(augmentation["matrix_2x3"]) @ np.r_[original["xy"], 1]
                    np.testing.assert_allclose(result["xy"], expected_xy, atol=3)
                    self.assertAlmostEqual(result["rotation_deg"],
                                           original["rotation_deg"] + augmentation["rotation_deg"],
                                           delta=1)
                    self.assertEqual(read_image(result["overlay"]).shape, frame.shape)
            # Repeating a run must not recursively process the 18 generated overlays.
            with contextlib.redirect_stdout(io.StringIO()):
                main(argv)
            repeated = json.loads((output / "results.json").read_text())
            self.assertEqual(repeated["summary"]["input_images"], 2)
            self.assertEqual(repeated["summary"]["overlays"], 18)
            self.assertEqual([r["augmentation"] for r in report["results"]],
                             [r["augmentation"] for r in repeated["results"]])

    def test_folder_continues_after_unreadable_image(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "bad.png").write_bytes(b"not a valid image")
            write_image(folder / "blank.png", np.zeros((500, 700, 3), np.uint8))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--frame", str(folder), "--seed", "3"]), 2)
            report = json.loads((folder / "output/results.json").read_text())
            self.assertEqual(report["summary"], dict(input_images=2, overlays=9, found=0,
                                                     not_found=9, errors=1))
            self.assertTrue(report["errors"][0]["frame"].endswith("bad.png"))

    def test_folder_requires_images_and_valid_augmentation_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            for flags in ([], ["--rotation-range", "nan"], ["--shift-range", "-1"],
                          ["--seed", "-1"], ["--output", "anything.jpg"]):
                with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        main(["--folder", directory, *flags])
                    self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
