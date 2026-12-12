---
name: reportdownload
description: >-
  Batch-downloads PDF test reports from an already-open Chrome tab of the
  Zhejiang Water Conservancy Quality Testing Service Platform
  (浙江省水利工程质量检测服务应用, jsgl.slt.zj.gov.cn). Use when the user opens a
  report list page in Chrome and asks to download report PDFs, save reports by
  report number, or run the reportdownload workflow.
---

# Report Download (`reportdownload`)

## Overview

Batch-downloads signed PDF test reports (`报告文件`, i.e., `report_file_url`) from
the currently open **报告流转** table on **浙江省水利工程质量检测服务应用**
(`https://jsgl.slt.zj.gov.cn/zjsl/company`), saves each file as
`<report_sn>.pdf` in the user-specified directory (always re-downloading and
overwriting existing files of the same name), verifies PDF integrity (`%PDF-`
header and file size), and prints a structured summary of downloaded, skipped,
non-issued, and failed reports.

## Dependencies

- **`chrome-devtools`**: Connects to the user's open Chrome session, locates the
  `jsgl.slt.zj.gov.cn` page via `list_pages`, and runs `evaluate_script` inside
  the authenticated session to read the Vue table data and exchange internal OSS
  paths for temporary signed HTTPS PDF URLs.
- **`uv`**: Executes the Python CLI helper (`scripts/reportdownload.py`) via
  `uv run` with zero third-party dependencies.

## Quick Start

1. Confirm the target save folder (ask the user if not explicitly provided).
2. Use `chrome-devtools` `list_pages` + `evaluate_script` (with the function in
   [references/browser_extract.js](./references/browser_extract.js)) to inspect
   the table and resolve signed PDF URLs.
3. Run the CLI helper to download and verify:

```powershell
uv run D:\gemini\skills\reportdownload\scripts\reportdownload.py download `
  --input "<manifest_or_eval_output_path>" `
  --dest-dir "<target_folder>" `
  --rate-limit 2.0 `
  --retries 3 `
  --output "<scratch_dir>\download_result.json"

uv run D:\gemini\skills\reportdownload\scripts\reportdownload.py verify `
  --input "<manifest_or_eval_output_path>" `
  --dest-dir "<target_folder>" `
  --output "<scratch_dir>\verify_result.json"
```

## Workflow

### 1. Confirm Destination Directory
- **Never guess the destination folder.** If the user did not specify an output
  directory in their prompt, stop and ask for the target folder path before
  downloading anything.

### 2. Locate the Open Chrome Tab
- Follow the `chrome-devtools` skill: call `list_pages` and find the tab whose
  URL contains `jsgl.slt.zj.gov.cn/zjsl/company`.
- If no matching tab is open, inform the user to open Chrome and navigate to the
  **报告流转** list page, then stop.

### 3. Extract Rows and Resolve Signed PDF URLs
- Read [references/browser_extract.js](./references/browser_extract.js) and run
  its async function via `chrome-devtools` `evaluate_script` on the target
  `pageId` (`waitForStableDom: false`, **omit `filePath`** so MCP workspace
  restrictions do not reject the call).
- Default filtering rules:
  - Skip rows where `task_status_name` is **`已作废`** or **`待接收`**.
  - Skip rows with an empty `report_file_url` (reason: `无PDF文件`).
  - Keep all remaining rows (including non-`已签发` rows such as `正在编辑` or
    `待审核` that have a PDF) and record them in `nonIssued` so they are
    highlighted in the final summary.
- **Pagination check**: Inspect `isTruncated` (`tableTotal > totalRows`). If
  `isTruncated` is `true`, **pause and warn the user** that the current page
  only loaded `totalRows` of `tableTotal` records, and ask them to increase the
  page size (e.g., to `200 条/页`) or confirm downloading only the current page.
- Note the manifest file path (if the `evaluate_script` response is large, the
  tool automatically saves it to `.system_generated/steps/<N>/output.txt`, which
  `reportdownload.py` parses directly; if returned inline, write the JSON to a
  scratch file first).

### 4. Batch-Download PDFs (Overwrite Mode)
- Run `scripts/reportdownload.py download` via `uv run` with explicit
  `--input`, `--dest-dir`, `--rate-limit`, `--retries`, and `--output`.
- Behavior:
  - Creates `--dest-dir` if it does not exist.
  - **Always re-downloads and overwrites** any existing `<report_sn>.pdf`.
  - Retries transient errors (`HTTP 429`, `5xx`, network/timeout errors, or
    invalid `%PDF-` header) up to `--retries` times with exponential backoff.
  - If an item still fails after retries, continues downloading all remaining
    reports and records the failure details in `--output`.

### 5. Verify Downloaded Files
- Run `scripts/reportdownload.py verify` via `uv run` to validate:
  - Every expected `<report_sn>.pdf` exists in `--dest-dir`, starts with
    `%PDF-`, and is at least `1000` bytes.
  - None of the skipped items were written as newly downloaded targets.
  - Computes total file count, total MB, min/max file sizes, skipped breakdown,
    non-`已签发` list, and any missing/corrupt files.

### 6. Present Final Summary
Report concisely to the user with a clickable `file://` link to the destination
folder:
- Total rows on page and report number range (`first` ～ `last`).
- Downloaded count, total size (MB), and verification status.
- Skipped items grouped by reason (`已作废`, `待接收`, `无PDF文件`).
- Highlight any downloaded reports whose `status_name` is not `已签发` (e.g.,
  `正在编辑`, `待审核`) so the user can review them.
- **Highlight any failed downloads** with their report numbers and error details
  if `failed_count > 0`.

## Utility Scripts

Script path: [scripts/reportdownload.py](./scripts/reportdownload.py) (run with
`uv run`, stdlib-only Python 3).

### `download`
Downloads all resolved PDFs in `--input` into `--dest-dir`, overwriting existing
files, and writes the full execution report to `--output`.

Required arguments:
- `--input`: Path to manifest JSON file (or `chrome-devtools` output text file
  containing a fenced ` ```json ... ``` ` block).
- `--dest-dir`: Target directory for `<report_sn>.pdf` files.
- `--rate-limit`: Maximum requests per second (e.g., `1.0` or `2.0`).
- `--retries`: Maximum retry attempts per file on transient errors (e.g., `3`).
- `--output`: Output JSON report file path.

### `verify`
Verifies every downloaded PDF in `--dest-dir` against `--input` and writes a
structured verification report to `--output`.

Required arguments:
- `--input`: Path to the same manifest JSON / eval output file.
- `--dest-dir`: Directory containing the downloaded PDFs.
- `--output`: Output JSON verification report file path.

## Rate Limiting

No official API rate-limit documentation is published for
`jsgl.slt.zj.gov.cn/zjsl/company/standingbook/reportfiletrans/` or its signed
OSS/file endpoints:

- **Browser URL resolution** (`references/browser_extract.js`): Throttled with
  `performance.now()` to at most `2` requests/second (`minIntervalMs = 500`) and
  exponential backoff retries on transient failures.
- **Local PDF downloads** (`scripts/reportdownload.py`): Enforced via
  `time.monotonic()` and a cross-process file lock (`msvcrt` on Windows /
  `fcntl` on POSIX) so concurrent runs share the limit. Recommended default is
  `--rate-limit 1.0` (up to `2.0` for small batches). HTTP `429` triggers
  exponential backoff and raises `RateLimitError` if retries are exhausted.

## Common Mistakes

1. **Passing `filePath` to `chrome-devtools` `evaluate_script` outside workspace
   roots**: `chrome-devtools` MCP rejects `filePath` writes outside configured
   workspace directories. Always omit `filePath`; large inline results are
   automatically saved to `.system_generated/steps/<N>/output.txt`, which
   `reportdownload.py` reads directly.
2. **Missing paginated rows**: The Vue table only holds the currently displayed
   page (`vm.$data.data`). Always check `isTruncated` (`tableTotal > totalRows`)
   before downloading so you do not silently miss pages 2+.
3. **Downloading `origin_report_file_url` instead of `report_file_url`**:
   `origin_report_file_url` is the unsigned/original draft (`未签章文件`), while
   `report_file_url` is the signed official PDF (`报告文件`) shown by default
   when clicking a report link. Always use `report_file_url`.
4. **Expired signed URLs**: Signed `alioss` URLs expire in ~1 hour
   (`Expires` query parameter). Run `download` immediately after extracting URLs
   from Chrome; if you see HTTP `403`, re-run `browser_extract.js` to refresh
   signatures.
