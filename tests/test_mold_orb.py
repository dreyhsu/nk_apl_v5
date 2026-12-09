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


if __name__ == "__main__":
    unittest.main()
