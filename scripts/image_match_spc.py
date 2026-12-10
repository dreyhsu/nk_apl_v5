#!/usr/bin/env python3
"""Plot the latest 500 batch-report records with persistent Individuals limits.

The first run creates the JSON baseline; later runs only read it. Inputs are
never modified. See docs/IMAGE_MATCH_BATCH_COLUMNS_ZH.md for the full guide.
"""

import argparse
from datetime import datetime, timezone
import json
import math
from numbers import Real
from pathlib import Path
import statistics
import sys
from zipfile import BadZipFile


ROOT = Path(__file__).resolve().parents[1]
METRICS = ('match_score', 'ng_gap', 'brightness', 'contrast', 'sharpness')
PASS_ONLY_METRICS = ('match_score', 'ng_gap')
LIMITS = ('usl', 'ucl', 'cl', 'lcl', 'lsl')
WINDOW = 500


def finite_number(value):
    """Accept real numeric cells, excluding booleans, strings and NaN/Inf."""
    if isinstance(value, Real) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def utc_datetime(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # The batch report stores naive Excel dates explicitly in UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def metric_values(rows, metric):
    """Keep the common record positions, excluding non-PASS score observations."""
    return [None if metric in PASS_ONLY_METRICS and row.get('detect_result') != 'PASS'
            else finite_number(row[metric]) for row in rows]


def excluded_count(rows, metric):
    return sum(row.get('detect_result') != 'PASS' for row in rows) if metric in PASS_ONLY_METRICS else 0


def read_window(path):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if 'Images' not in workbook.sheetnames:
            raise ValueError('Excel must contain an Images worksheet')
        iterator = workbook['Images'].iter_rows(values_only=True)
        headers = next(iterator, ())
        required = ('datetime_utc', 'detect_result', 'threshold', 'min_gap', *METRICS)
        missing = [name for name in required if name not in headers]
        if missing:
            raise ValueError('Missing columns: ' + ', '.join(missing)
                             + '. Regenerate the report with the current image_match_batch.py.')
        if len(set(headers)) != len(headers):
            raise ValueError('Images contains duplicate column names')
        rows, skipped = [], 0
        for index, cells in enumerate(iterator, start=2):
            if all(value is None for value in cells):
                continue
            row = dict(zip(headers, cells))
            stamp = utc_datetime(row['datetime_utc'])
            if stamp is None:
                skipped += 1
                continue
            row.update(datetime_utc=stamp, excel_row=index)
            rows.append(row)
        # Python's stable sort preserves original row order on equal timestamps.
        rows.sort(key=lambda row: row['datetime_utc'])
        if not rows:
            raise ValueError('No records with a valid datetime_utc')
        return rows[-WINDOW:], skipped
    finally:
        workbook.close()


def control_limits(values):
    values = [number for value in values if (number := finite_number(value)) is not None]
    result = dict(ucl=None, cl=None, lcl=None)
    if values:
        result['cl'] = statistics.mean(values)
    if len(values) >= 2:
        mr_mean = statistics.mean(abs(b - a) for a, b in zip(values, values[1:]))
        sigma = mr_mean / 1.128
        result.update(ucl=result['cl'] + 3 * sigma, lcl=result['cl'] - 3 * sigma)
    return result


def initialize_config(rows, source):
    specs = {}
    for column in ('threshold', 'min_gap'):
        values = {number for row in rows if row.get('detect_result') == 'PASS'
                  and (number := finite_number(row[column])) is not None}
        if len(values) > 1:
            raise ValueError(f'Mixed {column} values in the selected records; split reports by matching configuration')
        specs[column] = next(iter(values), None)
    metrics = {}
    for metric in METRICS:
        values = metric_values(rows, metric)
        metrics[metric] = dict(usl=None, **control_limits(values),
                               lsl=specs['threshold'] if metric == 'match_score' else
                               specs['min_gap'] if metric == 'ng_gap' else None,
                               baseline_valid_count=sum(v is not None for v in values),
                               sample_filter='detect_result == PASS' if metric in PASS_ONLY_METRICS else 'all records')
    config = {
        'version': 1,
        'baseline': {
            'source': str(source.resolve()),
            'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'start_utc': rows[0]['datetime_utc'].isoformat(),
            'end_utc': rows[-1]['datetime_utc'].isoformat(),
            'record_count': len(rows),
            'window_size': WINDOW,
            'method': 'individuals_moving_range',
            'sigma_multiplier': 3,
            'd2': 1.128,
            'missing_values': 'skip for calculation; moving ranges use successive valid observations',
        },
        'metrics': metrics,
    }
    validate_config(config)
    return config


def validate_config(config):
    if not isinstance(config, dict) or config.get('version') != 1:
        raise ValueError('SPC config must be an object with version: 1')
    metrics = config.get('metrics')
    if not isinstance(metrics, dict):
        raise ValueError('SPC config must contain a metrics object')
    for metric in METRICS:
        item = metrics.get(metric)
        if not isinstance(item, dict):
            raise ValueError(f'Missing metric configuration: {metric}')
        for limit in LIMITS:
            if limit not in item or (item[limit] is not None and finite_number(item[limit]) is None):
                raise ValueError(f'{metric}.{limit} must be a finite number or null')
        # Check all defined pairs, including configurations with a missing CL.
        for names in (('lcl', 'cl', 'ucl'), ('lsl', 'usl')):
            defined = [item[name] for name in names if item[name] is not None]
            if defined != sorted(defined):
                raise ValueError(f'{metric}: limits must satisfy ' + ' <= '.join(names))


def load_or_create_config(path, rows, source):
    if path.exists():
        config = json.loads(path.read_text(encoding='utf-8'))
        validate_config(config)
        return config, False
    config = initialize_config(rows, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation protects a configuration created concurrently.
    with path.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + '\n')
    return config, True


def outside_limits(value, lower, upper):
    return ((lower is not None and value < lower)
            or (upper is not None and value > upper))


def setup_plotting():
    import matplotlib

    matplotlib.use('Agg')
    from matplotlib import font_manager, pyplot as plt

    # Use Chinese labels when a CJK font is installed; portable fallback is English.
    fonts = {font.name for font in font_manager.fontManager.ttflist}
    for name in ('Noto Sans CJK TC', 'Microsoft JhengHei', 'PingFang TC', 'Heiti TC', 'Arial Unicode MS'):
        if name in fonts:
            plt.rcParams['font.family'] = name
            unset, empty = '未設定', '無有效數值'
            break
    else:
        unset, empty = 'not set', 'No valid values'
    plt.rcParams['axes.unicode_minus'] = False
    return plt, unset, empty


def draw_chart(ax, rows, metric, limits, unset, empty):
    from matplotlib.lines import Line2D

    x = list(range(1, len(rows) + 1))
    values = metric_values(rows, metric)
    valid = [(index, value) for index, value in zip(x, values) if value is not None]
    ax.plot(x, [float('nan') if value is None else value for value in values],
            color='#2463a5', linewidth=0.9, marker='.', markersize=3, label='Observed')
    styles = {
        'usl': ('#b45309', '--'), 'ucl': ('#c62828', '-.'),
        'cl': ('#218739', '-'), 'lcl': ('#c62828', '-.'), 'lsl': ('#b45309', '--'),
    }
    handles, labels = ax.get_legend_handles_labels()
    for name in LIMITS:
        value = limits[name]
        color, style = styles[name]
        if value is None:
            handle = Line2D([], [], color='#777777', linestyle=':')
            label = f'{name.upper()} = {unset}'
        else:
            handle = ax.axhline(value, color=color, linestyle=style, linewidth=1.2)
            label = f'{name.upper()} = {value:.6g}'
        handles.append(handle)
        labels.append(label)
    for lower, upper, marker, color, label in (
            ('lcl', 'ucl', 'o', '#c62828', 'Outside control limits'),
            ('lsl', 'usl', '^', '#d97706', 'Outside specification')):
        points = [(index, value) for index, value in valid
                  if outside_limits(value, limits[lower], limits[upper])]
        if points:
            artist = ax.scatter([p[0] for p in points], [p[1] for p in points],
                                marker=marker, s=40 if marker == 'o' else 70,
                                facecolors='none', edgecolors=color, linewidths=1.2, zorder=4)
            handles.append(artist)
            labels.append(f'{label} ({len(points)})')
    if not valid:
        ax.text(0.5, 0.5, empty, transform=ax.transAxes, ha='center', va='center')
    excluded = excluded_count(rows, metric)
    suffix = f', excluded non-PASS={excluded}' if metric in PASS_ONLY_METRICS else ''
    ax.set_title(f'{metric} | records={len(rows)}, valid={len(valid)}, missing={len(rows) - len(valid) - excluded}{suffix}',
                 loc='left', fontsize=10)
    ticks = sorted({round(i * (len(rows) - 1) / min(5, len(rows) - 1))
                    for i in range(min(6, len(rows)))}) if len(rows) > 1 else [0]
    ax.set_xticks([i + 1 for i in ticks])
    ax.set_xticklabels([f'{i + 1}\n{rows[i]["datetime_utc"]:%m-%d %H:%M:%S}' for i in ticks], fontsize=8)
    ax.set_xlim(0.5, len(rows) + 0.5)
    if metric == 'match_score':
        ax.set_ylim(-1, 1)
    ax.set_xlabel('Record / UTC')
    ax.set_ylabel(metric)
    ax.grid(True, alpha=0.2)
    ax.legend(handles, labels, loc='upper left', bbox_to_anchor=(1.01, 1), fontsize=8)


def render_charts(rows, config, output):
    plt, unset, empty = setup_plotting()
    output.mkdir(parents=True, exist_ok=True)
    span = f'{rows[0]["datetime_utc"]:%Y-%m-%d %H:%M:%S} to {rows[-1]["datetime_utc"]:%Y-%m-%d %H:%M:%S} UTC'
    paths = []
    for metric in METRICS:
        fig, ax = plt.subplots(figsize=(14, 4.8), layout='constrained')
        try:
            draw_chart(ax, rows, metric, config['metrics'][metric], unset, empty)
            fig.suptitle('SPC Individuals | ' + span, fontsize=11)
            path = output / f'{metric}.png'
            fig.savefig(path, dpi=150)
            paths.append(path)
        finally:
            plt.close(fig)
    fig, axes = plt.subplots(5, 1, figsize=(16, 21), layout='constrained')
    try:
        for ax, metric in zip(axes, METRICS):
            draw_chart(ax, rows, metric, config['metrics'][metric], unset, empty)
        fig.suptitle('SPC Individuals overview | ' + span, fontsize=12)
        path = output / 'overview.png'
        fig.savefig(path, dpi=150)
        paths.append(path)
    finally:
        plt.close(fig)
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT / 'test_output' / 'image_match_report.xlsx')
    parser.add_argument('--config', type=Path, default=ROOT / 'config' / 'image_match_spc.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'test_output' / 'image_match_spc')
    args = parser.parse_args(argv)
    source, config_path, output = args.input.resolve(), args.config.resolve(), args.output.resolve()
    try:
        import matplotlib  # noqa: F401
        import openpyxl  # noqa: F401
    except ImportError as exc:
        parser.error(f'Missing dependency: {exc}. Install with python -m pip install -r {ROOT / "requirements.txt"}')
    try:
        if source.suffix.lower() != '.xlsx' or not source.is_file():
            raise ValueError('--input must be an existing .xlsx file')
        if config_path.suffix.lower() != '.json':
            raise ValueError('--config must have a .json extension')
        if config_path == source or output in (source, config_path):
            raise ValueError('Input, configuration and output directory must use different paths')
        rows, skipped = read_window(source)
        if skipped:
            print(f'Warning: skipped {skipped} records with missing/invalid datetime_utc', file=sys.stderr)
        config, created = load_or_create_config(config_path, rows, source)
        print(f'{"Created" if created else "Loaded (unchanged)"} baseline: {config_path}')
        print(f'Selected {len(rows)} records, {rows[0]["datetime_utc"].isoformat()} to {rows[-1]["datetime_utc"].isoformat()}')
        for metric in METRICS:
            count = sum(value is not None for value in metric_values(rows, metric))
            excluded = excluded_count(rows, metric)
            suffix = f', excluded non-PASS={excluded}' if metric in PASS_ONLY_METRICS else ''
            print(f'{metric}: valid={count}, missing={len(rows) - count - excluded}{suffix}')
            if count < 2:
                print(f'Warning: {metric} has fewer than two valid observations', file=sys.stderr)
        for path in render_charts(rows, config, output):
            print(f'Wrote {path}')
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, BadZipFile) as exc:
        parser.error(str(exc))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
