"""Advisory camera alignment against a fixed normal mold pose."""

import math
import threading


class MoldAlignment:
    def __init__(self, config, config_path):
        self.config = dict(config or {})
        self.config_path = config_path
        self.enabled = self.config.get('enabled', False) is True
        self.detector = None
        self.lock = threading.Lock()

    def check(self, frame, reference_size):
        cfg = self.config
        result = {'outcome': 'warning', 'reason': 'unavailable', 'xy': None,
                  'rotation_deg': None, 'shift_x_px': None, 'shift_y_px': None,
                  'rotation_delta_deg': None,
                  'limits': {key: cfg.get(key) for key in
                             ('max_shift_x_px', 'max_shift_y_px', 'max_rotation_deg')}}
        try:
            if frame is None:
                raise ValueError('No fresh camera frame is available')
            if (frame.shape[1], frame.shape[0]) != tuple(reference_size):
                raise ValueError('Camera resolution differs from the reference')
            reference = cfg['reference_xy']
            values = [*reference, cfg['reference_rotation_deg'], *result['limits'].values()]
            if len(reference) != 2 or not all(math.isfinite(float(v)) for v in values):
                raise ValueError('Invalid mold alignment configuration')
            if any(float(v) < 0 for v in result['limits'].values()):
                raise ValueError('Mold alignment limits must be nonnegative')
            with self.lock:
                if self.detector is None:
                    from scripts.mold_orb import MoldORB, read_image
                    path = (self.config_path.parent / cfg['template']).resolve()
                    self.detector = MoldORB(read_image(path))
                detected = self.detector.detect(frame)
            result['reason'] = detected['reason']
            if detected['found']:
                x, y = detected['xy']
                rotation = detected['rotation_deg']
                dx, dy = x - reference[0], y - reference[1]
                delta = (rotation - cfg['reference_rotation_deg'] + 180) % 360 - 180
                if not all(math.isfinite(v) for v in (x, y, rotation, dx, dy, delta)):
                    raise ValueError('Nonfinite mold pose')
                exceeded = (abs(dx) > cfg['max_shift_x_px'] or abs(dy) > cfg['max_shift_y_px']
                            or abs(delta) > cfg['max_rotation_deg'])
                result.update(xy=[x, y], rotation_deg=rotation, shift_x_px=dx,
                              shift_y_px=dy, rotation_delta_deg=delta,
                              outcome='warning' if exceeded else 'aligned',
                              reason='outside_limits' if exceeded else 'accepted')
        except Exception as exc:
            result.update(reason='unavailable', detail=str(exc))
        if result['reason'] == 'outside_limits':
            zh = '模具位置偏移或旋轉超過允許範圍。請調整攝影機，使模具對準畫面中的黃色框。'
            en = 'Mold shift or rotation exceeds the allowed limits. Adjust the camera to align the mold within the yellow box.'
        elif result['outcome'] == 'warning':
            zh = '無法確認模具位置。請檢查攝影機，並使模具對準畫面中的黃色框。'
            en = 'Unable to verify mold alignment. Check the camera and align the mold within the yellow box.'
        else:
            zh, en = '模具位置正常。', 'Mold alignment is within the allowed limits.'
        result.update(message_zh_tw=zh, message_en=en)
        return result
