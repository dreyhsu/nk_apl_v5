"""Alignment tolerances, scan integration, and original-crop quality diagnostics."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np

from apl_station import APLStation
from edge_runtime import EdgeRuntime
from image_quality import measure_match_quality
from mold_alignment import MoldAlignment
from tests.test_snapshot_inspection import SnapshotMatcher, Transport


CONFIG = {'enabled': True, 'template': 'missing.png', 'reference_xy': [100., 100.],
          'reference_rotation_deg': 0., 'max_shift_x_px': 20.,
          'max_shift_y_px': 20., 'max_rotation_deg': 2.}


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.checker = MoldAlignment(CONFIG, Path('/tmp/workflow.json'))
        self.detector = self.checker.detector = Mock()
        self.frame = np.zeros((200, 300, 3), np.uint8)

    def check(self, xy=(100., 100.), rotation=0.):
        self.detector.detect.return_value = {
            'found': True, 'reason': 'accepted', 'xy': list(xy), 'rotation_deg': rotation}
        return self.checker.check(self.frame, [300, 200])

    def test_signed_displacement_and_boundary_acceptance(self):
        for xy, angle in [((100, 100), 0), ((120, 80), 2), ((80, 120), -2)]:
            with self.subTest(xy=xy, angle=angle):
                result = self.check(xy, angle)
                self.assertEqual(result['outcome'], 'aligned')
                self.assertEqual(result['shift_x_px'], xy[0] - 100)
                self.assertEqual(result['shift_y_px'], xy[1] - 100)
        for xy, angle in [((120.01, 100), 0), ((100, 79.99), 0), ((100, 100), -2.01)]:
            self.assertEqual(self.check(xy, angle)['reason'], 'outside_limits')

    def test_rotation_wraparound(self):
        self.checker.config['reference_rotation_deg'] = 179.
        result = self.check(rotation=-179.)
        self.assertEqual(result['rotation_delta_deg'], 2.)
        self.assertEqual(result['outcome'], 'aligned')

    def test_unavailable_or_failed_detection_is_bilingual_warning(self):
        for frame, size in [(None, [300, 200]), (self.frame, [10, 10])]:
            result = self.checker.check(frame, size)
            self.assertEqual(result['outcome'], 'warning')
            self.assertIn('無法確認模具位置', result['message_zh_tw'])
            self.assertIn('Unable to verify', result['message_en'])
        self.detector.detect.return_value = {'found': False, 'reason': 'weak_consensus'}
        self.assertEqual(self.checker.check(self.frame, [300, 200])['reason'], 'weak_consensus')
        self.checker.detector = None
        self.assertEqual(self.checker.check(self.frame, [300, 200])['outcome'], 'warning')


class QualityTests(unittest.TestCase):
    def test_uniform_and_edge_crop_ignore_outside_pixels(self):
        frame = np.full((10, 10, 3), 90, np.uint8)
        self.assertEqual(measure_match_quality(frame, [2, 2, 6, 6]),
                         {'box': [2, 2, 6, 6], 'brightness': 90., 'contrast': 0., 'sharpness': 0.})
        crop = np.array([[0, 255, 0], [255, 0, 255], [0, 255, 0]], np.uint8)
        frame[2:5, 2:5] = crop[:, :, None]
        result = measure_match_quality(frame, [2, 2, 3, 3])
        self.assertAlmostEqual(result['brightness'], 255 * 4 / 9)
        self.assertAlmostEqual(result['contrast'], np.sqrt(((crop.astype(float) - 255 * 4 / 9)**2).mean()))
        # With reflected borders the alternating grid's Laplacian is +/-1020.
        self.assertAlmostEqual(result['sharpness'], np.var(np.where(crop == 0, 1020., -1020.)))
        frame[:2] = 255
        self.assertEqual(result, measure_match_quality(frame, [2, 2, 3, 3]))

    def test_out_of_bounds_crop_is_rejected(self):
        with self.assertRaises(ValueError):
            measure_match_quality(np.zeros((5, 5, 3), np.uint8), [4, 4, 2, 2])


class StationAlignmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        path = root / 'workflow.json'
        path.write_text(json.dumps({
            'inspection_mode': 'single_snapshot_cover_card', 'template_root': 'templates',
            'reference_size': [4, 4], 'mold_alignment': CONFIG,
            'sn_prefix': 'K2V5', 'mcio_sn_prefix': 'APL', 'dmz': {'mode': 'http'}}))
        self.transport = Transport()
        self.provider = Mock(return_value=(np.zeros((4, 4, 3), np.uint8), lambda: True))
        self.station = APLStation(path, root / 'data', transport=self.transport,
                                  matcher=SnapshotMatcher(), alignment_frame_provider=self.provider)
        self.addCleanup(self.station.close)
        self.station.set_operator('OP-1')

    def test_browser_and_scanner_trigger_once_and_keep_normal_scan_flow(self):
        for source in ('web', 'scanner'):
            with self.subTest(source=source):
                self.provider.reset_mock()
                self.assertFalse(self.station.scan('WRONG', source=source)['success'])
                self.provider.assert_not_called()
                reply = self.station.scan('K2V5-1', source=source)
                self.assertTrue(reply['success'])
                self.assertEqual(reply['station']['state'], 'WAITING_MCIO_SN')
                check = reply['station']['mold_alignment']
                self.assertEqual(check['outcome'], 'warning')
                self.station.scan('K2V5-1', source=source)
                self.station.scan('APL-1', source=source)
                self.provider.assert_called_once()
                self.assertTrue(self.station.status()['can_capture'])
                detail = self.station.history_detail(self.station.cycle_id)
                self.assertEqual(detail['detail']['mold_alignment'], check)
                events = self.station.db.execute("SELECT COUNT(*) FROM events WHERE event='MOLD_ALIGNMENT_CHECKED' AND cycle_id=?", (self.station.cycle_id,)).fetchone()[0]
                self.assertEqual(events, 1)
                self.station.terminate(self.station.cycle_id)
                self.assertIsNone(self.station.status()['mold_alignment'])

    def test_sfis_retry_does_not_recheck(self):
        self.transport.fail = True
        self.assertFalse(self.station.scan('K2V5-1')['success'])
        self.transport.fail = False
        self.assertTrue(self.station.scan('K2V5-1')['success'])
        self.provider.assert_called_once()

    def test_detector_and_provider_run_without_station_lock(self):
        def provider():
            self.assertFalse(self.station.lock._is_owned())
            return None, lambda: True
        self.station.alignment_frame_provider = provider
        original = self.station.mold_checker.check
        def check(*args):
            self.assertFalse(self.station.lock._is_owned())
            return original(*args)
        self.station.mold_checker.check = check
        self.assertTrue(self.station.scan('K2V5-1')['success'])

    def test_camera_or_cycle_changes_discard_result(self):
        self.provider.return_value = (None, lambda: False)
        self.station.scan('K2V5-1')
        self.assertIsNone(self.station.mold_alignment)
        self.station.terminate(self.station.cycle_id)
        self.provider.return_value = (None, lambda: True)
        original = self.station.mold_checker.check
        def reset_during_check(*args):
            self.station.terminate(self.station.cycle_id)
            return original(*args)
        self.station.mold_checker.check = reset_during_check
        self.station.scan('K2V5-2')
        self.assertIsNone(self.station.mold_alignment)

    def test_pass_quality_is_saved_before_annotation_and_not_on_timeout(self):
        self.station.scan('K2V5-1')
        self.station.scan('APL-1')
        frame = np.ones((4, 4, 3), np.uint8)
        frame[1:3, 1:3] = 70
        self.station.matcher.draw = lambda image, state: np.zeros_like(image)
        result = self.station.inspect_snapshot(frame)
        self.assertTrue(result['success'])
        attempt = self.station.history_detail(self.station.cycle_id)['attempts'][0]
        self.assertEqual((attempt['brightness'], attempt['contrast'], attempt['sharpness']), (70., 0., 0.))
        self.assertEqual(attempt['matching']['image_quality']['box'], [1, 1, 2, 2])
        evidence = json.loads(self.station.evidence.resolve(attempt['json_path']).read_text())
        self.assertEqual(evidence['matching']['image_quality'], attempt['matching']['image_quality'])
        self.station.terminate(self.station.cycle_id)
        self.station.scan('K2V5-2')
        self.station.scan('APL-2')
        self.assertTrue(self.station.inspect_snapshot(np.zeros_like(frame), timeout_pass=True)['success'])
        attempt = self.station.history_detail(self.station.cycle_id)['attempts'][0]
        self.assertEqual(attempt['visual_result'], 'TIMEOUT_PASS')
        self.assertTrue(all(attempt[key] is None for key in ('brightness', 'contrast', 'sharpness')))


class RuntimeFrameTests(unittest.TestCase):
    def runtime(self):
        runtime = EdgeRuntime.__new__(EdgeRuntime)
        runtime.lock = threading.RLock()
        runtime.stop_event = threading.Event()
        runtime._stopping = runtime._release_failed = False
        runtime._camera_generation = 1
        runtime.backend = object()
        runtime.latest_raw = np.ones((4, 4, 3), np.uint8)
        runtime.last_frame_monotonic = time.monotonic()
        return runtime

    def test_fresh_copy_stale_frame_and_camera_generation_guard(self):
        runtime = self.runtime()
        frame, current = runtime.alignment_frame()
        frame[:] = 0
        self.assertTrue(runtime.latest_raw.all())
        self.assertTrue(current())
        runtime._camera_generation += 1
        self.assertFalse(current())
        runtime.last_frame_monotonic = time.monotonic() - 4
        frame, current = runtime.alignment_frame()
        self.assertIsNone(frame)
        self.assertTrue(current())

    def test_stopped_camera_still_returns_an_unavailable_warning_context(self):
        runtime = self.runtime()
        runtime.stop_event.set()
        frame, current = runtime.alignment_frame()
        self.assertIsNone(frame)
        self.assertTrue(current())
