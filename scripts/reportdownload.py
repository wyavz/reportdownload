"""CLI helper for the `reportdownload` skill.

Downloads and verifies PDF test reports extracted from the Zhejiang Water
Conservancy Quality Testing Service Platform (jsgl.slt.zj.gov.cn).

Uses Python 3 standard library only; execute with `uv run`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

if os.name == "nt":
  import msvcrt
else:
  import fcntl


LOCK_FILE_PATH = Path(tempfile.gettempdir()) / "reportdownload_ratelimit.lock"
STATE_FILE_PATH = Path(tempfile.gettempdir()) / "reportdownload_ratelimit.state"
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
PDF_MAGIC = b"%PDF-"
MIN_PDF_BYTES = 1000
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class RateLimitError(Exception):
  """Raised when the remote server repeatedly responds with HTTP 429."""


class CrossProcessRateLimiter:
  """Cross-process rate limiter using a lock file and time.monotonic()."""

  def __init__(self, requests_per_second: float) -> None:
    if requests_per_second <= 0:
      raise ValueError("--rate-limit must be > 0")
    self.requests_per_second = requests_per_second
    self.min_interval = 1.0 / requests_per_second
    self._last_mono = 0.0

  def _acquire_lock(self, lock_fh: Any) -> None:
    if os.name == "nt":
      lock_fh.seek(0)
      while True:
        try:
          msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
          return
        except OSError:
          time.sleep(0.02)
    else:
      fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

  def _release_lock(self, lock_fh: Any) -> None:
    if os.name == "nt":
      lock_fh.seek(0)
      try:
        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
      except OSError:
        pass
    else:
      fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

  def wait(self) -> None:
    """Blocks until the next request slot is permitted across processes."""
    LOCK_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE_PATH, "a+b") as lock_fh:
      lock_fh.seek(0, os.SEEK_END)
      if lock_fh.tell() == 0:
        lock_fh.write(b"0")
        lock_fh.flush()
      self._acquire_lock(lock_fh)
      try:
        # In-process monotonic spacing
        now_mono = time.monotonic()
        wait_in_proc = self.min_interval - (now_mono - self._last_mono)

        # Cross-process spacing persisted via perf/wall delta check
        wait_cross = 0.0
        now_epoch = time.time()
        if STATE_FILE_PATH.exists():
          try:
            prev_epoch = float(STATE_FILE_PATH.read_text(encoding="utf-8").strip())
            # Guard against clock jumps backwards
            if 0 <= (now_epoch - prev_epoch) < self.min_interval:
              wait_cross = self.min_interval - (now_epoch - prev_epoch)
          except (ValueError, OSError):
            pass

        sleep_sec = max(wait_in_proc, wait_cross, 0.0)
        if sleep_sec > 0:
          time.sleep(sleep_sec)

        self._last_mono = time.monotonic()
        try:
          STATE_FILE_PATH.write_text(f"{time.time():.6f}", encoding="utf-8")
        except OSError:
          pass
      finally:
        self._release_lock(lock_fh)


def sanitize_filename(report_sn: str) -> str:
  cleaned = INVALID_FILENAME_CHARS.sub("_", report_sn.strip())
  if not cleaned:
    raise ValueError(f"Empty report_sn after sanitization: {report_sn!r}")
  return f"{cleaned}.pdf"


def load_manifest(input_path: Path) -> dict[str, Any]:
  """Loads manifest JSON from either pure JSON or chrome-devtools fenced output."""
  raw = input_path.read_text(encoding="utf-8-sig").strip()
  if not raw:
    raise ValueError(f"Input file is empty: {input_path}")

  try:
    data = json.loads(raw)
  except json.JSONDecodeError:
    match = re.search(r"```json\s*(\{.*\})\s*```", raw, flags=re.DOTALL)
    if not match:
      raise ValueError(
          f"Could not parse JSON or fenced ```json block from {input_path}"
      )
    data = json.loads(match.group(1))

  if not isinstance(data, dict) or "results" not in data:
    raise ValueError(f"Manifest missing 'results' array: {input_path}")
  return data


def download_single_pdf(
    url: str,
    dest_path: Path,
    limiter: CrossProcessRateLimiter,
    retries: int,
    timeout: int = 120,
) -> int:
  """Downloads one PDF with rate limiting, retries, and %PDF- verification."""
  last_err: Exception | None = None
  for attempt in range(retries):
    limiter.wait()
    req = urllib_request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
      with urllib_request.urlopen(req, timeout=timeout) as resp:
        payload = resp.read()
      if len(payload) < MIN_PDF_BYTES or not payload.startswith(PDF_MAGIC):
        preview = payload[:64].decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Invalid PDF content from {url} "
            f"(bytes={len(payload)}, header={preview!r})"
        )
      # Always overwrite target file atomically via temporary file in dest dir
      tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
      tmp_path.write_bytes(payload)
      os.replace(tmp_path, dest_path)
      return len(payload)
    except urllib_error.HTTPError as e:
      if e.code == 429:
        wait_s = 2**attempt
        print(
            f"[429] Rate limited for {url}; retrying in {wait_s}s "
            f"(attempt {attempt + 1}/{retries})...",
            file=sys.stderr,
        )
        if attempt == retries - 1:
          raise RateLimitError(
              f"HTTP 429 Too Many Requests from {url}. "
              f"Rate limit ({limiter.requests_per_second} req/s) exceeded "
              f"after {retries} retries."
          ) from e
        time.sleep(wait_s)
        continue
      if e.code >= 500:
        wait_s = 2**attempt
        print(
            f"[{e.code}] Server error for {url}; retrying in {wait_s}s "
            f"(attempt {attempt + 1}/{retries})...",
            file=sys.stderr,
        )
        if attempt == retries - 1:
          raise RuntimeError(
              f"HTTP {e.code} server error from {url} after {retries} retries."
          ) from e
        time.sleep(wait_s)
        continue
      # Non-retriable 4xx error — include response body for diagnostics
      try:
        body = e.read().decode("utf-8", errors="replace")[:1000]
      except OSError:
        body = str(e.reason)
      raise RuntimeError(f"HTTP {e.code} from {url}: {body}") from e
    except (urllib_error.URLError, TimeoutError, OSError, RuntimeError) as e:
      last_err = e
      wait_s = 2**attempt
      print(
          f"[retry {attempt + 1}/{retries}] {url}: {e}",
          file=sys.stderr,
      )
      if attempt == retries - 1:
        raise RuntimeError(
            f"Failed downloading {url} after {retries} attempts: {last_err}"
        ) from e
      time.sleep(wait_s)

  raise RuntimeError(f"Failed downloading {url}: {last_err}")


def write_json_output(data: dict[str, Any], output_path: Path) -> None:
  output_path.parent.mkdir(parents=True, exist_ok=True)
  with open(output_path, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2, ensure_ascii=False)


def cmd_download(args: argparse.Namespace) -> int:
  manifest = load_manifest(Path(args.input))
  dest_dir = Path(args.dest_dir)
  dest_dir.mkdir(parents=True, exist_ok=True)
  limiter = CrossProcessRateLimiter(args.rate_limit)

  items = manifest.get("results", [])
  succeeded: list[dict[str, Any]] = []
  failed: list[dict[str, Any]] = []
  total_bytes = 0

  for idx, item in enumerate(items, start=1):
    report_sn = str(item.get("report_sn", "")).strip()
    signed_url = item.get("signed_url")
    if not report_sn:
      failed.append({"index": idx, "report_sn": "", "error": "Missing report_sn"})
      continue
    if not signed_url:
      failed.append({
          "report_sn": report_sn,
          "error": item.get("error") or "Missing signed_url in manifest",
      })
      continue

    filename = sanitize_filename(report_sn)
    dest_path = dest_dir / filename
    try:
      size = download_single_pdf(
          url=signed_url,
          dest_path=dest_path,
          limiter=limiter,
          retries=args.retries,
      )
      total_bytes += size
      succeeded.append({
          "report_sn": report_sn,
          "file": str(dest_path),
          "bytes": size,
          "status_name": item.get("status_name", ""),
      })
    except (RateLimitError, RuntimeError, ValueError) as e:
      failed.append({
          "report_sn": report_sn,
          "url": signed_url,
          "error": str(e),
      })

    if idx % 10 == 0 or idx == len(items):
      print(
          f"Progress: {idx}/{len(items)} "
          f"(succeeded={len(succeeded)}, failed={len(failed)})",
          file=sys.stderr,
      )

  result = {
      "dest_dir": str(dest_dir),
      "rate_limit_rps": args.rate_limit,
      "retries": args.retries,
      "total_targets": len(items),
      "succeeded_count": len(succeeded),
      "failed_count": len(failed),
      "total_bytes": total_bytes,
      "total_mb": round(total_bytes / (1024 * 1024), 2),
      "skipped_count": len(manifest.get("skipped", [])),
      "skipped": manifest.get("skipped", []),
      "non_issued": [
          {
              "report_sn": s["report_sn"],
              "status_name": s["status_name"],
          }
          for s in succeeded
          if s.get("status_name") and s["status_name"] != "已签发"
      ],
      "failed": failed,
      "succeeded": succeeded,
  }
  out_path = Path(args.output)
  write_json_output(result, out_path)
  print(
      f"Download finished: {len(succeeded)}/{len(items)} succeeded, "
      f"{len(failed)} failed ({result['total_mb']} MB). "
      f"Details written to: {out_path}"
  )
  return 0 if not failed else 1


def cmd_verify(args: argparse.Namespace) -> int:
  manifest = load_manifest(Path(args.input))
  dest_dir = Path(args.dest_dir)
  items = manifest.get("results", [])
  skipped = manifest.get("skipped", [])

  verified: list[dict[str, Any]] = []
  missing: list[str] = []
  corrupt: list[dict[str, Any]] = []
  total_bytes = 0

  for item in items:
    report_sn = str(item.get("report_sn", "")).strip()
    if not report_sn:
      continue
    dest_path = dest_dir / sanitize_filename(report_sn)
    if not dest_path.exists():
      missing.append(report_sn)
      continue
    size = dest_path.stat().st_size
    with open(dest_path, "rb") as f:
      hdr = f.read(5)
    if hdr != PDF_MAGIC or size < MIN_PDF_BYTES:
      corrupt.append({
          "report_sn": report_sn,
          "file": str(dest_path),
          "bytes": size,
          "header": hdr.decode("ascii", errors="replace"),
      })
      continue
    total_bytes += size
    verified.append({
        "report_sn": report_sn,
        "file": str(dest_path),
        "bytes": size,
        "status_name": item.get("status_name", ""),
    })

  skipped_present = [
      s["report_sn"]
      for s in skipped
      if s.get("report_sn")
      and (dest_dir / sanitize_filename(str(s["report_sn"]))).exists()
  ]

  min_file = min(verified, key=lambda x: x["bytes"]) if verified else None
  max_file = max(verified, key=lambda x: x["bytes"]) if verified else None
  sorted_names = sorted(v["report_sn"] for v in verified)

  skipped_by_reason: dict[str, list[str]] = {}
  for s in skipped:
    reason = s.get("reason") or s.get("task_status_name") or "skipped"
    skipped_by_reason.setdefault(reason, []).append(s.get("report_sn", ""))

  non_issued = [
      {"report_sn": v["report_sn"], "status_name": v["status_name"]}
      for v in verified
      if v.get("status_name") and v["status_name"] != "已签发"
  ]

  all_pdfs_in_dir = (
      len(list(dest_dir.glob("*.pdf"))) if dest_dir.exists() else 0
  )

  report = {
      "dest_dir": str(dest_dir),
      "total_rows_on_page": manifest.get("totalRows"),
      "expected_count": len(items),
      "verified_count": len(verified),
      "missing_count": len(missing),
      "corrupt_count": len(corrupt),
      "total_bytes": total_bytes,
      "total_mb": round(total_bytes / (1024 * 1024), 2),
      "min_file": min_file,
      "max_file": max_file,
      "first_report_sn": sorted_names[0] if sorted_names else None,
      "last_report_sn": sorted_names[-1] if sorted_names else None,
      "skipped_count": len(skipped),
      "skipped_by_reason": skipped_by_reason,
      "skipped_present_in_dir": skipped_present,
      "non_issued_count": len(non_issued),
      "non_issued": non_issued,
      "missing": missing,
      "corrupt": corrupt,
      "total_pdfs_in_dir": all_pdfs_in_dir,
      "ok": len(missing) == 0 and len(corrupt) == 0,
  }
  out_path = Path(args.output)
  write_json_output(report, out_path)
  print(
      f"Verification {'PASSED' if report['ok'] else 'FAILED'}: "
      f"{len(verified)}/{len(items)} valid PDFs ({report['total_mb']} MB), "
      f"missing={len(missing)}, corrupt={len(corrupt)}, "
      f"skipped={len(skipped)}. Details written to: {out_path}"
  )
  return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      prog="reportdownload",
      description=(
          "Download and verify PDF reports from the Zhejiang Water Conservancy "
          "Quality Testing Service Platform."
      ),
  )
  sub = parser.add_subparsers(dest="command", required=True)

  p_dl = sub.add_parser(
      "download",
      help="Batch-download PDFs from a resolved manifest JSON (overwrites existing files).",
  )
  p_dl.add_argument(
      "--input",
      required=True,
      help="Path to manifest JSON or chrome-devtools fenced JSON output file.",
  )
  p_dl.add_argument(
      "--dest-dir",
      required=True,
      help="Target directory to save <report_sn>.pdf files.",
  )
  p_dl.add_argument(
      "--rate-limit",
      type=float,
      required=True,
      help="Maximum download requests per second (e.g., 1.0 or 2.0).",
  )
  p_dl.add_argument(
      "--retries",
      type=int,
      required=True,
      help="Maximum retry attempts per file on transient errors (e.g., 3).",
  )
  p_dl.add_argument(
      "--output",
      required=True,
      help="Output JSON file path for detailed download results.",
  )

  p_vf = sub.add_parser(
      "verify",
      help="Verify downloaded PDFs in --dest-dir against the manifest.",
  )
  p_vf.add_argument(
      "--input",
      required=True,
      help="Path to manifest JSON or chrome-devtools fenced JSON output file.",
  )
  p_vf.add_argument(
      "--dest-dir",
      required=True,
      help="Target directory containing downloaded PDF files.",
  )
  p_vf.add_argument(
      "--output",
      required=True,
      help="Output JSON file path for verification results.",
  )

  return parser


def main() -> None:
  parser = build_parser()
  args = parser.parse_args()
  try:
    if args.command == "download":
      rc = cmd_download(args)
    elif args.command == "verify":
      rc = cmd_verify(args)
    else:
      print(f"Unknown command: {args.command}", file=sys.stderr)
      rc = 1
  except Exception as e:
    print(f"Error: {e}", file=sys.stderr)
    sys.exit(1)
  sys.exit(rc)


if __name__ == "__main__":
  main()
