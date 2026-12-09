"""Immutable evidence storage for operator-triggered APL inspections."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from station_schema import migrate_history


class InspectionStore:
    def __init__(self, root: Path, db):
        self.root = Path(root).resolve()
        self.db = db
        self.root.mkdir(parents=True, exist_ok=True)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS attempts (
                attempt_id TEXT PRIMARY KEY,
                cycle_id TEXT NOT NULL,
                sn TEXT NOT NULL,
                captured_at REAL NOT NULL,
                visual_result TEXT NOT NULL,
                source_mode TEXT NOT NULL,
                source_json TEXT NOT NULL,
                matching_json TEXT NOT NULL,
                raw_path TEXT NOT NULL,
                result_path TEXT NOT NULL,
                json_path TEXT NOT NULL
            )
        """)
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_attempts_cycle ON attempts(cycle_id, captured_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_attempts_sn ON attempts(sn, captured_at)")
        self.db.commit()
        migrate_history(self.db)

    @staticmethod
    def _safe_sn(sn: str) -> str:
        value = re.sub(r'[^A-Za-z0-9._-]+', '_', str(sn)).strip('._-')
        return (value or 'SN')[:80]

    @staticmethod
    def _encode_jpeg(frame, quality: int = 92) -> bytes:
        import cv2

        ok, data = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
        if not ok:
            raise RuntimeError('Inspection image could not be encoded')
        return data.tobytes()

    @staticmethod
    def _write_atomic(path: Path, data: bytes) -> None:
        temporary = path.with_name(path.name + '.tmp')
        try:
            with temporary.open('wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def prepare_attempt(self, *, cycle_id, sn, visual_result, raw_frame, result_frame,
                        matching, mcio_sn='', source=None, quality=92, attempt_id, captured_at, judged_at=None):
        judged_at = time.time() if judged_at is None else judged_at
        stamp = datetime.fromtimestamp(captured_at, timezone.utc)
        folder = self.root / stamp.strftime('%Y-%m-%d')
        folder.mkdir(parents=True, exist_ok=True)
        stem = f"{stamp.strftime('%Y%m%dT%H%M%S')}{stamp.microsecond // 1000:03d}Z_{self._safe_sn(sn)}_{visual_result}_{cycle_id[:12]}_{attempt_id}"
        raw_path = folder / f'{stem}_raw.jpg'
        result_path = folder / f'{stem}_result.jpg'
        json_path = folder / f'{stem}.json'
        source = dict(source or {})
        attempt_no = self.db.execute(
            'SELECT COALESCE(MAX(attempt_no), 0)+1 FROM attempts WHERE cycle_id=?',
            (cycle_id,)).fetchone()[0]
        capture_trigger = 'AUTO' if source.get('auto_capture') else 'MANUAL'
        judge_pass = {'OK': 1, 'TIMEOUT_PASS': 1, 'NOT_MATCHED': 0}[visual_result]
        payload = {
            'schema_version': 2,
            'attempt_id': attempt_id,
            'cycle_id': cycle_id,
            'sn': sn,
            'mcio_sn': mcio_sn,
            'attempt_no': attempt_no,
            'judged_at_epoch': judged_at,
            'judge_pass': judge_pass,
            'capture_trigger': capture_trigger,
            'captured_at_utc': stamp.isoformat().replace('+00:00', 'Z'),
            'captured_at_epoch': captured_at,
            'visual_result': visual_result,
            'source': source,
            'matching': matching,
            'raw_image': str(raw_path.relative_to(self.root)).replace('\\', '/'),
            'result_image': str(result_path.relative_to(self.root)).replace('\\', '/'),
        }
        written = []
        try:
            self._write_atomic(raw_path, self._encode_jpeg(raw_frame, quality))
            written.append(raw_path)
            self._write_atomic(result_path, self._encode_jpeg(result_frame, quality))
            written.append(result_path)
            self._write_atomic(json_path, json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8'))
            written.append(json_path)
            if os.name == 'posix':
                for directory in (folder, self.root):
                    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
        except Exception:
            for path in written:
                path.unlink(missing_ok=True)
            raise
        return payload

    def insert_attempt(self, attempt):
        source = attempt['source']
        quality = attempt['matching'].get('image_quality') or {}
        json_path = attempt['raw_image'].removesuffix('_raw.jpg') + '.json'
        self.db.execute(
            """INSERT INTO attempts
               (attempt_id, cycle_id, sn, captured_at, visual_result, source_mode,
                source_json, matching_json, raw_path, result_path, json_path,
                attempt_no, judged_at, judge_pass, capture_trigger,
                brightness, contrast, sharpness)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (attempt['attempt_id'], attempt['cycle_id'], attempt['sn'], attempt['captured_at_epoch'],
             attempt['visual_result'], str(source.get('mode') or 'camera'), json.dumps(source, ensure_ascii=False),
             json.dumps(attempt['matching'], ensure_ascii=False), attempt['raw_image'], attempt['result_image'], json_path,
             attempt['attempt_no'], attempt['judged_at_epoch'], attempt['judge_pass'], attempt['capture_trigger'],
             quality.get('brightness'), quality.get('contrast'), quality.get('sharpness')),
        )

    def discard_uncommitted(self, attempt_id, captured_at):
        """Only remove files belonging to a journaled, uncommitted attempt."""
        if not re.fullmatch('[0-9a-f]{32}', attempt_id):
            return
        if self.db.execute("SELECT 1 FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone():
            return
        folder = self.root / datetime.fromtimestamp(captured_at, timezone.utc).strftime('%Y-%m-%d')
        for suffix in ('_raw.jpg', '_result.jpg', '.json'):
            for pattern in (suffix, suffix + '.tmp'):
                for path in folder.glob(f'*_{attempt_id}{pattern}'):
                    path.unlink(missing_ok=True)

    def save_attempt(self, **values):
        attempt_id, captured_at = uuid.uuid4().hex, time.time()
        attempt = self.prepare_attempt(**values, attempt_id=attempt_id, captured_at=captured_at)
        try:
            with self.db:
                self.insert_attempt(attempt)
        except Exception:
            self.discard_uncommitted(attempt_id, captured_at)
            raise
        return attempt

    def list_cycles(self, *, sn='', visual_result='', limit=100, offset=0):
        clauses, values = [], []
        if sn:
            clauses.append('sn LIKE ?')
            values.append('%' + str(sn) + '%')
        if visual_result:
            clauses.append('visual_result = ?')
            values.append(str(visual_result))
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        sql = f"""
            SELECT *, cycle_status AS state FROM cycle_history
            {where} ORDER BY updated_at DESC, cycle_id DESC LIMIT ? OFFSET ?
        """
        rows = self.db.execute(sql, values + [max(1, min(int(limit), 500)), max(0, int(offset))]).fetchall()
        return [dict(row) for row in rows]

    def cycle_detail(self, cycle_id: str):
        cycle = self.db.execute('SELECT * FROM cycles WHERE cycle_id=?', (cycle_id,)).fetchone()
        if cycle is None:
            return None
        attempts = self.db.execute(
            'SELECT * FROM attempts WHERE cycle_id=? ORDER BY attempt_no', (cycle_id,)
        ).fetchall()
        result = dict(cycle)
        result['detail'] = json.loads(result.pop('detail_json') or '{}')
        result['attempts'] = []
        for row in attempts:
            item = dict(row)
            item['source'] = json.loads(item.pop('source_json') or '{}')
            item['matching'] = json.loads(item.pop('matching_json') or '{}')
            result['attempts'].append(item)
        return result

    def resolve(self, relative_path: str) -> Path:
        candidate = (self.root / str(relative_path)).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise ValueError('Evidence path is outside the inspection store')
        return candidate
