# Development Test Assets

This directory contains engineering-only inputs used to simulate an APL
station when production access is unavailable.

- `videos/test1.mp4`: one retained copy of the duplicated `test1.mp4` input.
- `videos/source.mp4`: a second, different local test input.

These files are not Golden Samples, inspection evidence, or production
deployment content. Browser video testing keeps the selected video on the PC
and sends only the selected frame to `Capture & Inspect`.

## Recursive raw-image Excel report

From the repository root:

```bash
python -m pip install -r requirements.txt
python scripts/image_match_batch.py
# Optional overrides:
python scripts/image_match_batch.py --input test_assets --config config/apl_workflow.json --excel test_output/image_match_report.xlsx
```

Defaults are repository-relative even when launched from another directory;
explicit relative arguments use the current working directory. The script scans
all subfolders for supported images whose names end in `_raw` (before the
extension). It skips overlays, annotated results, ordinary frame images, videos,
and JSON files. Inputs and existing labels/reports are unchanged.

The workbook contains `Summary` and `Images` sheets. `runtime_result` is parsed
from the filename, while `detect_result` is a fresh independent still-image
evaluation using the selected workflow and golden samples. UTC timestamps retain
milliseconds. No runtime comparison or accuracy metrics are calculated.

`match_score` is the target score in snapshot mode. `ng_gap` is the smallest
target-minus-reject margin, including negative values. `score_margin` and
`gap_margin` subtract the configured threshold and minimum gap respectively.
In legacy mode, score/gap follow the matcher's winning-class semantics. Dynamic
columns expose every configured class score/angle and snapshot reject margin.
Blank cells indicate unavailable diagnostics, not zero. Auto-capture consecutive
hits are not simulated and images are never resized.

Unreadable/wrong-size images remain in the report as `ERROR` rows; malformed
runtime filenames are evaluated with a metadata warning and blank metadata.
Exit codes: `0` = report saved without image errors (including legitimate
`NOT_MATCHED` detections), `1` = report saved with image errors, `2` = startup,
configuration, output error, or no raw inputs. A successful run atomically
replaces the requested workbook; close it in Excel before rerunning.
