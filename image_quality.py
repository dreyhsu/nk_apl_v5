"""Diagnostics from an unmodified, accepted camera-image match crop."""


def measure_match_quality(frame, box):
    import cv2

    if box is None or len(box) != 4:
        raise ValueError('An accepted match must have a crop box')
    x, y, w, h = map(int, box)
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > frame.shape[1] or y + h > frame.shape[0]:
        raise ValueError('Match crop is outside the camera frame')
    gray = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
    return {'box': [x, y, w, h], 'brightness': float(gray.mean()),
            'contrast': float(gray.std()),
            'sharpness': float(cv2.Laplacian(gray, cv2.CV_64F).var())}
