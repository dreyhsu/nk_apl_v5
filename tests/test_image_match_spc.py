"""Window selection, Individuals limits and persistent offline SPC reports."""

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from scripts.image_match_spc import (
    LIMITS, METRICS, control_limits, draw_chart, finite_number, initialize_config,
    load_or_create_config, main, outside_limits, read_window, setup_plotting,
    utc_datetime, validate_config,
)


class SPCReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source.xlsx'
        self.config_path = self.root / 'limits.json'
        self.output = self.root / 'charts'
        self.start = datetime(2026, 11, 5)

    def row(self, index, **changes):
        row = dict(datetime_utc=self.start + timedelta(seconds=index),
                   threshold=0.77, min_gap=0.05, detect_result='PASS',
                   match_score=0.9, ng_gap=0.12, brightness=110., contrast=69., sharpness=2200.)
        row.update(changes)
        return row

    def workbook(self, rows, omit=()):
        book = Workbook()
        sheet = book.active
        sheet.title = 'Images'
        headers = [key for key in self.row(0) if key not in omit]
        sheet.append(headers)
        for row in rows:
            sheet.append([row.get(key) for key in headers])
        book.save(self.source)
        book.close()

    def test_individuals_formula_uses_successive_valid_values(self):
        result = control_limits([10., None, 'bad', True, float('nan'), 12., 14.])
        self.assertEqual(result['cl'], 12.)
        self.assertAlmostEqual(result['ucl'], 12 + 3 * 2 / 1.128)
        self.assertAlmostEqual(result['lcl'], 12 - 3 * 2 / 1.128)
        self.assertEqual(control_limits([]), dict(cl=None, ucl=None, lcl=None))
        self.assertEqual(control_limits([7]), dict(cl=7., ucl=None, lcl=None))
        self.assertEqual(control_limits([7, 7, 7]), dict(cl=7., ucl=7., lcl=7.))
        for value in (True, False, '1.5', float('inf'), float('nan'), None):
            self.assertIsNone(finite_number(value))

    def test_common_latest_window_and_stable_time_order(self):
        rows = [self.row(i, brightness=None if i >= 5 else 110.) for i in range(505)]
        rows.extend([self.row(504, match_score=0.91, brightness=None),
                     self.row(504, match_score=0.92, brightness=None),
                     self.row(0, datetime_utc=None), self.row(0, datetime_utc='invalid')])
        # Reverse chronological groups, while preserving the original equal-time order.
        rows = sorted(rows[:-2], key=lambda row: row['datetime_utc'], reverse=True) + rows[-2:]
        self.workbook(rows)
        selected, skipped = read_window(self.source)
        self.assertEqual(skipped, 2)
        self.assertEqual(len(selected), 500)
        self.assertEqual(selected[0]['datetime_utc'].second, 7)
        self.assertEqual([r['match_score'] for r in selected[-3:]], [0.9, 0.91, 0.92])
        self.assertTrue(all(r['brightness'] is None for r in selected))
        self.assertEqual(selected, sorted(selected, key=lambda r: r['datetime_utc']))

    def test_exact_window_and_utc_strings(self):
        self.workbook([self.row(i) for i in range(500)])
        self.assertEqual(len(read_window(self.source)[0]), 500)
        self.assertEqual(utc_datetime('2026-11-05T08:00:00+08:00'),
                         self.start.replace(tzinfo=timezone.utc))
        self.assertEqual(utc_datetime('2026-11-05T00:00:00Z'),
                         self.start.replace(tzinfo=timezone.utc))
        self.assertIsNone(utc_datetime(123))

    def test_missing_columns_and_invalid_dates(self):
        self.workbook([self.row(0)], omit=('sharpness',))
        with self.assertRaisesRegex(ValueError, 'Missing columns: sharpness'):
            read_window(self.source)
        self.workbook([self.row(0, datetime_utc='bad')])
        with self.assertRaisesRegex(ValueError, 'No records'):
            read_window(self.source)

    def test_initialization_specs_and_insufficient_data(self):
        self.workbook([self.row(0, brightness=None, contrast=70.),
                       self.row(1, brightness=None, contrast=None)])
        rows, _ = read_window(self.source)
        config = initialize_config(rows, self.source)
        metrics = config['metrics']
        self.assertEqual(metrics['match_score']['lsl'], 0.77)
        self.assertEqual(metrics['ng_gap']['lsl'], 0.05)
        self.assertIsNone(metrics['sharpness']['lsl'])
        self.assertTrue(all(item['usl'] is None for item in metrics.values()))
        self.assertIsNone(metrics['brightness']['cl'])
        self.assertEqual(metrics['contrast']['cl'], 70.)
        self.assertIsNone(metrics['contrast']['ucl'])
        self.assertEqual(config['baseline']['record_count'], 2)
        for column in ('threshold', 'min_gap'):
            changed = [dict(row) for row in rows]
            changed[-1][column] = 0.4
            with self.assertRaisesRegex(ValueError, 'Mixed ' + column):
                initialize_config(changed, self.source)

    def test_existing_config_is_never_recalculated_or_rewritten(self):
        self.workbook([self.row(0), self.row(1)])
        rows, _ = read_window(self.source)
        config, created = load_or_create_config(self.config_path, rows, self.source)
        self.assertTrue(created)
        config['metrics']['match_score'].update(lcl=0.7, cl=0.8, ucl=0.9)
        self.config_path.write_text(json.dumps(config, indent=4) + '\n')
        before = self.config_path.read_bytes()
        rows[0]['threshold'] = 0.3  # Existing baselines ignore new initialization inputs.
        loaded, created = load_or_create_config(self.config_path, rows, self.source)
        self.assertFalse(created)
        self.assertEqual(loaded, config)
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_validation_and_boundary_flags(self):
        self.workbook([self.row(0)])
        config = initialize_config(read_window(self.source)[0], self.source)
        for value in (True, '0.8', float('nan'), float('inf')):
            bad = json.loads(json.dumps(config))
            bad['metrics']['match_score']['usl'] = value
            with self.assertRaisesRegex(ValueError, 'finite number'):
                validate_config(bad)
        for lower, upper in (('lsl', 'usl'), ('lcl', 'ucl'), ('lcl', 'cl'), ('cl', 'ucl')):
            bad = json.loads(json.dumps(config))
            bad['metrics']['match_score'].update(dict.fromkeys(LIMITS))
            bad['metrics']['match_score'].update({lower: 2., upper: 1.})
            with self.assertRaisesRegex(ValueError, 'limits must satisfy'):
                validate_config(bad)
        self.assertFalse(outside_limits(1., 1., 2.))
        self.assertFalse(outside_limits(2., 1., 2.))
        self.assertTrue(outside_limits(0.9, 1., None))
        self.assertTrue(outside_limits(2.1, None, 2.))

    def test_plot_preserves_gaps_and_separate_outlier_markers(self):
        self.workbook([self.row(0, match_score=0.6), self.row(1, match_score=None),
                       self.row(2, match_score=0.8)])
        rows, _ = read_window(self.source)
        plt, unset, empty = setup_plotting()
        fig, ax = plt.subplots()
        try:
            draw_chart(ax, rows, 'match_score', dict(usl=None, ucl=0.9, cl=0.8, lcl=0.7, lsl=0.77),
                       unset, empty)
            self.assertEqual(list(ax.lines[0].get_xdata()), [1, 2, 3])
            self.assertTrue(__import__('math').isnan(ax.lines[0].get_ydata()[1]))
            self.assertEqual(len(ax.collections), 2)
            self.assertIn('USL = ' + unset, [text.get_text() for text in ax.get_legend().get_texts()])
        finally:
            plt.close(fig)

    def test_cli_generates_six_pngs_and_preserves_sources(self):
        self.workbook([self.row(0, sharpness=None), self.row(1, sharpness=None),
                       self.row(2, datetime_utc=None)])
        before = self.source.read_bytes()
        args = ['--input', str(self.source), '--config', str(self.config_path), '--output', str(self.output)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(args), 0)
        self.assertIn('skipped 1', err.getvalue())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual({p.name for p in self.output.iterdir()},
                         {f'{metric}.png' for metric in METRICS} | {'overview.png'})
        for path in self.output.iterdir():
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
        config_before = self.config_path.read_bytes()
        with patch('scripts.image_match_spc.render_charts', return_value=[]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)
        self.assertEqual(self.config_path.read_bytes(), config_before)

    def test_cli_rejects_invalid_inputs_without_creating_config(self):
        args = ['--input', str(self.source), '--config', str(self.config_path), '--output', str(self.output)]
        for contents in (None, b'not an excel archive'):
            if contents is not None:
                self.source.write_bytes(contents)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                main(args)
            self.assertEqual(raised.exception.code, 2)
            self.assertFalse(self.config_path.exists())
            self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
