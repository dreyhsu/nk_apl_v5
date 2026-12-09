#!/usr/bin/env python3
"""Locate a mold template in a still camera frame with ORB + RANSAC.

Example (run from the repository root)::

    python scripts/mold_orb.py --frame camera_frame.jpg --output test_output/mold.jpg
    python scripts/mold_orb.py --folder camera_images --seed 42

Folder mode reads only image files directly inside the input folder (no
recursion). It detects each original and eight independently rotated/shifted
copies, saving nine overlays per source under <folder>/output/, plus reference
features and results.json. Each copy is generated from the unannotated source
at its original resolution, with black fill outside the transformed image.
Default random ranges are +/-10 degrees clockwise and +/-50 pixels per axis.
Use --rotation-range, --shift-range and --seed to control augmentation.

Outputs the annotated frame, a *_features.jpg view of reference ORB keypoints,
and a *.json result. Coordinates are pixels in the original input frame, with
X right and Y down. The target defaults to the center of the TEMPLATE CROP,
not the center of the entire mold. Override with --target-point X Y (template
coordinates). No production workflow or camera configuration is changed.

Rotation is the mapped template X-axis direction at the target point, in
degrees relative to the template (positive clockwise in image coordinates).
Under perspective this is a local image angle, not a 3D camera rotation.
Alignment error is RANSAC-inlier reprojection RMSE in original-frame pixels;
it measures feature fit, not displacement from the normal mold position.

For later camera integration, construct MoldORB once and reuse detect(frame).
"""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


def read_image(path):
    image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Cannot decode image: {path}")
    return image


def write_image(path, image):
    path = Path(path)
    ok, data = cv2.imencode(path.suffix, image)
    if not ok:
        raise ValueError(f"Cannot encode image: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.tobytes())


class MoldORB:
    """Cache reference descriptors; each detection operates on a fresh BGR frame.

    Inlier ratio and reprojection error are diagnostics, not probabilities.
    Defaults are starting values to validate against real production frames.
    """

    def __init__(self, template, *, target_point=None, nfeatures=4000,
                 ratio=0.75, min_inliers=8, min_inlier_ratio=0.5,
                 ransac_px=3.0):
        if template is None or template.ndim != 3 or template.shape[2] != 3:
            raise ValueError("Template must be a BGR image")
        if nfeatures < 1 or not 0 < ratio < 1 or min_inliers < 4:
            raise ValueError("Require nfeatures > 0, 0 < ratio < 1, min_inliers >= 4")
        if not 0 < min_inlier_ratio <= 1 or not np.isfinite(ransac_px) or ransac_px <= 0:
            raise ValueError("Require 0 < min_inlier_ratio <= 1 and ransac_px > 0")
        self.template = template.copy()
        h, w = template.shape[:2]
        self.target = np.array(target_point if target_point is not None
                               else [(w - 1) / 2, (h - 1) / 2], np.float32)
        if self.target.shape != (2,) or not np.isfinite(self.target).all():
            raise ValueError("Target point must contain two finite coordinates")
        # The supplied crop is small: keep features near its screw-lined edges.
        self.orb = cv2.ORB_create(nfeatures=nfeatures, edgeThreshold=12,
                                  patchSize=31, fastThreshold=10)
        gray = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
        self.keypoints, self.descriptors = self.orb.detectAndCompute(gray, None)
        if self.descriptors is None or len(self.keypoints) < min_inliers:
            raise ValueError("Not enough ORB features in template; use a larger/textured crop")
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        self.ratio = ratio
        self.min_inliers = min_inliers
        self.min_inlier_ratio = min_inlier_ratio
        self.ransac_px = ransac_px

    def reference_features(self):
        return cv2.drawKeypoints(self.template, self.keypoints, None,
                                color=(0, 255, 0),
                                flags=cv2.DRAW_MATCHES_FLAGS_DRAW_RICH_KEYPOINTS)

    def detect(self, frame):
        if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
            raise ValueError("Frame must be a BGR image")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        keypoints, descriptors = self.orb.detectAndCompute(gray, None)
        result = dict(found=False, reason="not_enough_features", xy=None, corners=None,
                      reference_target_xy=self.target.tolist(),
                      template_keypoints=len(self.keypoints), frame_keypoints=len(keypoints),
                      good_matches=0, inliers=0, inlier_ratio=0.0,
                      rotation_deg=None, alignment_error_px=None,
                      reprojection_rmse_px=None, homography=None)
        if descriptors is None or len(keypoints) < 2:
            return result

        pairs = self.matcher.knnMatch(self.descriptors, descriptors, k=2)
        good = [pair[0] for pair in pairs if len(pair) == 2
                and pair[0].distance < self.ratio * pair[1].distance]
        # Several reference descriptors must not vote for the same frame point.
        unique = {}
        for match in sorted(good, key=lambda item: item.distance):
            unique.setdefault(match.trainIdx, match)
        good = list(unique.values())
        result.update(reason="not_enough_matches", good_matches=len(good))
        if len(good) < self.min_inliers:
            return result

        src = np.float32([self.keypoints[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        dst = np.float32([keypoints[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
        H, mask = cv2.findHomography(src, dst, cv2.RANSAC, self.ransac_px)
        result["reason"] = "homography_failed"
        if H is None or mask is None or not np.isfinite(H).all():
            return result
        keep = mask.ravel().astype(bool)
        count = int(keep.sum())
        fraction = count / len(good)
        result.update(reason="weak_consensus", inliers=count, inlier_ratio=fraction)
        if count < self.min_inliers or fraction < self.min_inlier_ratio:
            return result

        th, tw = self.template.shape[:2]
        support_area = cv2.contourArea(cv2.convexHull(src[keep]))
        result["reason"] = "clustered_matches"
        if support_area < 0.03 * tw * th:
            return result

        projected = cv2.perspectiveTransform(src[keep], H)
        rmse = float(np.sqrt(np.mean(np.sum((projected - dst[keep]) ** 2, axis=2))))
        result.update(reason="high_reprojection_error",
                      reprojection_rmse_px=rmse if np.isfinite(rmse) else None,
                      alignment_error_px=rmse if np.isfinite(rmse) else None)
        if not np.isfinite(rmse) or rmse > self.ransac_px:
            return result

        boundary = np.float32([[0, 0], [tw - 1, 0], [tw - 1, th - 1], [0, th - 1]])
        points = np.vstack([boundary, self.target]).reshape(-1, 1, 2)
        # Reject projections crossing the homography's horizon.
        denominator = np.c_[points[:, 0], np.ones(len(points))] @ H[2]
        result["reason"] = "invalid_geometry"
        if not (np.all(denominator > 1e-8) or np.all(denominator < -1e-8)):
            return result
        mapped = cv2.perspectiveTransform(points, H)[:, 0]
        if not np.isfinite(mapped).all():
            return result
        corners, center = mapped[:4], mapped[4]
        fh, fw = frame.shape[:2]
        area = cv2.contourArea(corners, oriented=True)
        sides = np.linalg.norm(corners - np.roll(corners, 1, axis=0), axis=1)
        if (not cv2.isContourConvex(corners) or not 64 <= area <= fw * fh
                or sides.min() < 8 or not (0 <= center[0] < fw and 0 <= center[1] < fh)
                or (corners < [-fw, -fh]).any() or (corners > [2 * fw, 2 * fh]).any()):
            return result
        # The homography Jacobian's first column is the mapped local X axis.
        # Evaluate at the target because perspective can change angle by location.
        q = H @ np.r_[self.target.astype(np.float64), 1.0]
        tangent = (H[:2, 0] - (q[:2] / q[2]) * H[2, 0]) / q[2]
        if not np.isfinite(tangent).all() or np.linalg.norm(tangent) < 1e-10:
            return result
        rotation = float(np.degrees(np.arctan2(tangent[1], tangent[0])))
        result.update(found=True, reason="accepted", xy=center.tolist(),
                      rotation_deg=rotation,
                      corners=corners.tolist(), homography=H.tolist())
        return result


def draw_overlay(frame, result):
    overlay = frame.copy()
    color = (0, 230, 0) if result["found"] else (0, 80, 255)
    if result["found"]:
        corners = np.rint(result["corners"]).astype(np.int32)
        cv2.polylines(overlay, [corners], True, color, 2, cv2.LINE_AA)
        x, y = result["xy"]
        point = (int(round(x)), int(round(y)))
        cv2.drawMarker(overlay, point, color, cv2.MARKER_CROSS, 26, 2)
        cv2.circle(overlay, point, 6, color, 2, cv2.LINE_AA)
        radians = np.radians(result["rotation_deg"])
        end = (int(round(x + 45 * np.cos(radians))),
               int(round(y + 45 * np.sin(radians))))
        cv2.arrowedLine(overlay, point, end, (0, 220, 255), 2,
                        cv2.LINE_AA, tipLength=0.25)
        label = f"X={x:.1f} Y={y:.1f} px"
        location = (max(8, min(point[0] + 12, frame.shape[1] - 260)),
                    max(22, point[1] - 14))
        cv2.putText(overlay, label, location, cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(overlay, label, location, cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, color, 2, cv2.LINE_AA)
        status = f"FOUND  X={x:.1f} Y={y:.1f} px"
    else:
        status = "NOT FOUND: " + result["reason"]
    details = (f"matches={result['good_matches']}  inliers={result['inliers']} "
               f"({result['inlier_ratio']:.0%})")
    measurements = []
    if result["rotation_deg"] is not None:
        measurements.append(f"Rotation={result['rotation_deg']:+.2f} deg (+CW)")
    if result["alignment_error_px"] is not None:
        measurements.append(f"Alignment RMSE={result['alignment_error_px']:.2f} px")
    lines = [status, details]
    if measurements:
        lines.append("  ".join(measurements))
    augmentation = result.get("augmentation")
    if augmentation is not None:
        lines.append(f"Applied: rotation={augmentation['rotation_deg']:+.2f} deg  "
                     f"shift X={augmentation['shift_x_px']:+.1f} "
                     f"Y={augmentation['shift_y_px']:+.1f} px")
    for index, text in enumerate(lines):
        origin = (12, 28 + 28 * index)
        cv2.putText(overlay, text, origin, cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(overlay, text, origin, cv2.FONT_HERSHEY_SIMPLEX,
                    0.65, color, 1, cv2.LINE_AA)
    return overlay


def random_variants(frame, rng, rotation_range=10.0, shift_range=50.0):
    """Yield eight independent transformations; positive angles are clockwise."""
    h, w = frame.shape[:2]
    for index in range(1, 9):
        angle = float(rng.uniform(-rotation_range, rotation_range))
        dx, dy = rng.uniform(-shift_range, shift_range, size=2).tolist()
        # OpenCV's positive rotation is counterclockwise; our output uses +CW.
        matrix = cv2.getRotationMatrix2D(((w - 1) / 2, (h - 1) / 2), -angle, 1.0)
        matrix[:, 2] += [dx, dy]
        transformed = cv2.warpAffine(frame, matrix, (w, h), flags=cv2.INTER_LINEAR,
                                     borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))
        yield transformed, dict(index=index, rotation_deg=angle,
                                shift_x_px=dx, shift_y_px=dy, matrix_2x3=matrix.tolist())


def process_folder(folder, detector, template_path, *, rotation_range=10.0,
                   shift_range=50.0, seed=None):
    """Snapshot top-level inputs before writing any outputs; never read output/."""
    folder = Path(folder).resolve()
    images = sorted(path for path in folder.iterdir()
                    if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES)
    if not images:
        raise ValueError(f"No supported images directly inside {folder}")
    output = folder / "output"
    if output.is_symlink():
        raise ValueError("The output/ directory must not be a symbolic link")
    output.mkdir(exist_ok=True)
    feature_path = output / "reference_features.jpg"
    report_path = output / "results.json"
    # Preserve inputs even if --template points into an existing output folder.
    destinations = [feature_path, report_path]
    for path in images:
        destinations.extend(output / f"{path.name}_{tag}_overlay.jpg"
                            for tag in ["original"] + [f"variant_{i:02d}" for i in range(1, 9)])
    protected = {template_path.resolve(), *(path.resolve() for path in images)}
    if any(path.resolve() in protected for path in destinations):
        raise ValueError("Output paths must not overwrite template or input images")
    write_image(feature_path, detector.reference_features())
    report = dict(input_folder=str(folder), template=str(template_path.resolve()),
                  seed=seed, variants_per_image=8, rotation_range_deg=rotation_range,
                  shift_range_px=shift_range,
                  coordinate_system="each output frame pixels; origin top-left; X right; Y down",
                  results=[], errors=[])
    rng = np.random.default_rng(seed)
    for path in images:
        try:
            frame = read_image(path)
            original = dict(index=0, rotation_deg=0.0, shift_x_px=0.0, shift_y_px=0.0,
                            matrix_2x3=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]])
            def frames():
                yield frame, original
                yield from random_variants(frame, rng, rotation_range, shift_range)
            for image, augmentation in frames():
                index = augmentation["index"]
                tag = "original" if index == 0 else f"variant_{index:02d}"
                destination = output / f"{path.name}_{tag}_overlay.jpg"
                result = detector.detect(image)
                result.update(frame=str(path), overlay=str(destination), augmentation=augmentation)
                write_image(destination, draw_overlay(image, result))
                report["results"].append(result)
                status = "FOUND" if result["found"] else f"NOT FOUND ({result['reason']})"
                print(f"{path.name} {tag}: {status}")
        except (OSError, ValueError, cv2.error) as exc:
            report["errors"].append(dict(frame=str(path), error=str(exc)))
            print(f"{path.name}: ERROR {exc}")
    report["summary"] = dict(input_images=len(images), overlays=len(report["results"]),
                               found=sum(r["found"] for r in report["results"]),
                               not_found=sum(not r["found"] for r in report["results"]),
                               errors=len(report["errors"]))
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Summary: {report['summary']}\nOutput folder: {output}\nResults: {report_path}")
    return 2 if report["errors"] else 1 if report["summary"]["not_found"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--frame", "--image", type=Path, help="Input camera image or folder")
    inputs.add_argument("--folder", type=Path, help="Input folder; process top-level images only")
    parser.add_argument("--template", type=Path, default=ROOT / "templates/mold/01.png")
    parser.add_argument("--output", type=Path, help="Single-image output .jpg or .png overlay")
    parser.add_argument("--rotation-range", type=float, default=10.0,
                        help="Folder mode: maximum absolute random rotation in degrees (default: 10)")
    parser.add_argument("--shift-range", type=float, default=50.0,
                        help="Folder mode: maximum absolute random X/Y shift in pixels (default: 50)")
    parser.add_argument("--seed", type=int, help="Folder mode: nonnegative seed for repeatable variants")
    parser.add_argument("--target-point", type=float, nargs=2, metavar=("X", "Y"),
                        help="Target in template coordinates (default: crop center)")
    parser.add_argument("--nfeatures", type=int, default=4000)
    parser.add_argument("--ratio", type=float, default=0.75, help="Descriptor ratio-test threshold")
    parser.add_argument("--min-inliers", type=int, default=8)
    parser.add_argument("--min-inlier-ratio", type=float, default=0.5)
    parser.add_argument("--ransac-px", type=float, default=3.0)
    args = parser.parse_args(argv)
    if (not np.isfinite(args.rotation_range) or not 0 <= args.rotation_range <= 180
            or not np.isfinite(args.shift_range) or args.shift_range < 0):
        parser.error("Require 0 <= --rotation-range <= 180 and finite --shift-range >= 0")
    if args.seed is not None and args.seed < 0:
        parser.error("--seed must be nonnegative")
    folder = args.folder if args.folder is not None else args.frame if args.frame.is_dir() else None
    if folder is not None:
        if not folder.is_dir():
            parser.error(f"Input folder does not exist: {folder}")
        if args.output is not None:
            parser.error("Folder mode writes to <input folder>/output/; omit --output")
    # Load and extract reference features once for both modes.
    try:
        detector = MoldORB(read_image(args.template), target_point=args.target_point,
                           nfeatures=args.nfeatures, ratio=args.ratio,
                           min_inliers=args.min_inliers, min_inlier_ratio=args.min_inlier_ratio,
                           ransac_px=args.ransac_px)
        if folder is not None:
            return process_folder(folder, detector, args.template,
                                  rotation_range=args.rotation_range, shift_range=args.shift_range,
                                  seed=args.seed)
    except (OSError, ValueError, cv2.error) as exc:
        parser.exit(2, f"Error: {exc}\n")
    output = args.output or ROOT / "test_output" / f"{args.frame.stem}_mold_orb.jpg"
    features_path = output.with_name(output.stem + "_features.jpg")
    json_path = output.with_suffix(".json")
    if output.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        parser.error("--output must have a .jpg, .jpeg, or .png extension")
    destinations = [output.resolve(), features_path.resolve(), json_path.resolve()]
    if (len(set(destinations)) != len(destinations)
            or set(destinations) & {args.frame.resolve(), args.template.resolve()}):
        parser.error("Output paths must be distinct and must not overwrite input images")
    try:
        frame = read_image(args.frame)
        result = detector.detect(frame)
        result.update(template=str(args.template.resolve()), frame=str(args.frame.resolve()),
                      coordinate_system="original frame pixels; origin top-left; X right; Y down")
        write_image(output, draw_overlay(frame, result))
        write_image(features_path, detector.reference_features())
        json_path.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, ValueError, cv2.error) as exc:
        parser.exit(2, f"Error: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    print(f"Overlay: {output}\nReference features: {features_path}\nResult: {json_path}")
    return 0 if result["found"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
