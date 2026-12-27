#!/usr/bin/env python3
"""
diffseal — Zero-dependency deterministic guardrails that catch silent AI-agent
data stripping, placeholder redaction, truncation, type coercion, cross-row
permutation, unauthorized protected-path edits, and test weakening.

Python 3.9+ standard library only. Offline. Zero telemetry.
Exit codes (standard CLI commands):
  0 = verified intact
  1 = silent tampering or invariant violation blocked
  2 = usage, config, schema, or I/O error

Note: `diffseal hook claude-stop` follows the official Claude Code Stop hook
protocol (exit code 2 + stderr blocks Stop; exit code 0 allows Stop).
"""
from __future__ import annotations

import argparse
import ast
import bisect
import csv
import datetime as dt
import fnmatch
import hashlib
import hmac
import io
import itertools
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

__version__ = "1.4.0"

DEFAULT_MANIFEST = ".diffseal/manifest.json"
DEFAULT_CONFIG = ".diffseal.json"
DEFAULT_PROTECT = ("tests/", "eval/", "data/raw/")
SUPPORTED_DATA_EXTS = {".jsonl", ".ndjson", ".json", ".csv", ".tsv"}
MAX_SAMPLE_ITEMS = 5

_CSV_EXTRA_KEY = "__DIFFSEAL_CSV_EXTRA__"
_CSV_MISSING_VAL = "__DIFFSEAL_CSV_MISSING__"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_HEX24_RE = re.compile(r"^[0-9a-f]{24}$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")


def _build_len_hist_bounds_v3() -> Tuple[int, ...]:
    """Legacy schema v3 bucket bounds (1..16 exact, ~1.12x geometric), kept for backwards-compatible verification."""
    bounds = list(range(1, 17))
    cur = 16
    while cur < 10_000_000:
        nxt = max(cur + 1, int(round(cur * 1.12)))
        bounds.append(nxt)
        cur = nxt
    return tuple(bounds)


def _build_len_hist_bounds() -> Tuple[int, ...]:
    """Schema v4 fine-grained bounded buckets: exact 1-char for 1..50, then ~1.02x geometric up to 10_000_000."""
    bounds = list(range(1, 51))
    cur = 50
    while cur < 10_000_000:
        nxt = max(cur + 1, int(round(cur * 1.02)))
        bounds.append(nxt)
        cur = nxt
    return tuple(bounds)


LEN_HIST_BOUNDS_V3: Tuple[int, ...] = _build_len_hist_bounds_v3()
LEN_HIST_SIZE_V3 = len(LEN_HIST_BOUNDS_V3) + 1
LEN_HIST_BOUNDS: Tuple[int, ...] = _build_len_hist_bounds()
LEN_HIST_SIZE = len(LEN_HIST_BOUNDS) + 1  # last bucket is > LEN_HIST_BOUNDS[-1]

# Placeholder tokens commonly injected when an overly cautious model silently strips data.
DEFAULT_PLACEHOLDERS = (
    "[omitted]",
    "[redacted]",
    "[removed]",
    "[filtered]",
    "[truncated]",
    "<omitted>",
    "<redacted>",
    "<removed>",
    "redacted",
    "...",
    "todo",
)

TEST_FILE_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "*.test.js",
    "*.test.ts",
    "*.test.jsx",
    "*.test.tsx",
    "*.spec.js",
    "*.spec.ts",
    "*.spec.jsx",
    "*.spec.tsx",
    "*_test.go",
    "*_test.rs",
    "*Test.java",
)

TEST_DIR_MARKERS = ("tests/", "test/", "__tests__/", "eval/", "evals/")

# P1-1: Negative lookahead (?!\[) so Rust attributes like #[ignore] are NEVER skipped as comments!
COMMENT_LINE_PATTERN = re.compile(r"^\s*(#(?!\[)|//|/\*|\*)")

SKIP_PATTERNS = (
    (re.compile(r"@pytest\.mark\.(skip|skipif|xfail)\b"), "pytest skip/xfail decorator"),
    (re.compile(r"\bpytest\.(skip|xfail)\s*\("), "pytest.skip/xfail call"),
    (re.compile(r"@?unittest\.skip(If|Unless)?\b"), "unittest skip decorator"),
    (re.compile(r"\b(it|test|describe|context)\.skip\s*\("), "JS/TS .skip()"),
    (re.compile(r"\b(xit|xtest|xdescribe)\s*\("), "JS/TS xit/xtest/xdescribe"),
    (re.compile(r"\bt\.Skip(f|Now)?\s*\("), "Go t.Skip()"),
    (re.compile(r"#\s*\[\s*ignore\b"), "Rust #[ignore]"),
)

ASSERT_PATTERN = re.compile(
    r"^\s*(assert\b|self\.assert[A-Z]\w*\s*\(|expect\s*\(|assert_(eq|ne|matches)?!\s*\(|t\.(Fatal|Fatalf|Error|Errorf)\s*\()"
)

COMMENTED_ASSERT_PATTERN = re.compile(
    r"^\s*(#|//)\s*(assert\b|self\.assert[A-Z]\w*\s*\(|expect\s*\(|assert_(eq|ne)?!\s*\()"
)

# P1-1: Covers single-line `try { run(); } catch {}`, `} catch (e) {}`, `catch {}`, and Python `except: pass`
SWALLOW_SINGLE_PATTERNS = (
    (re.compile(r"^\s*except(?:\s+(?:BaseException|Exception)(?:\s+as\s+\w+)?)?\s*:\s*(?:pass|\.\.\.)\s*(#.*)?$"), "bare except: pass"),
    (re.compile(r"(?:^\s*(?:\}\s*)?|\btry\s*\{[^}]*\}\s*)catch\s*(?:\([^)]*\))?\s*\{\s*\}\s*;?\s*(//.*)?$"), "empty catch {}"),
)

PY_EXCEPT_HEAD = re.compile(r"^\s*except(?:\s+(?:BaseException|Exception)(?:\s+as\s+\w+)?)?\s*:\s*(#.*)?$")
PY_PASS_ONLY = re.compile(r"^\s*(?:pass|\.\.\.)\s*(#.*)?$")
JS_CATCH_OPEN = re.compile(r"(?:^\s*(?:\}\s*)?|\btry\s*\{[^}]*\}\s*)catch\s*(?:\([^)]*\))?\s*\{\s*(//.*)?$")
JS_BRACE_CLOSE = re.compile(r"^\s*\}\s*;?\s*(//.*)?$")

ALLOWED_CONFIG_KEYS = {
    "manifest",
    "protect",
    "require",
    "immutable",
    "key",
    "ignore_order",
    "min_len_ratio",
    "allow_row_delta",
    "scan_tests",
}


class DiffSealError(Exception):
    """Configuration, schema, CLI argument, or I/O error mapped to exit code 2."""


class JsonFriendlyArgumentParser(argparse.ArgumentParser):
    """Raises DiffSealError on parse errors so --json callers always receive valid JSON + exit 2."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise DiffSealError(message)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_csv_list(raw: Optional[Any]) -> List[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        out: List[str] = []
        for x in raw:
            if not isinstance(x, str):
                raise DiffSealError(f"Expected string list element, got {type(x).__name__}")
            s = x.strip()
            if s:
                out.append(s)
        return out
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    raise DiffSealError(f"Expected string or list of strings, got {type(raw).__name__}")


def validate_numeric_args(min_len_ratio: Any, allow_row_delta: Any) -> Tuple[float, int]:
    if isinstance(min_len_ratio, bool) or not isinstance(min_len_ratio, (int, float)) or not math.isfinite(min_len_ratio):
        raise DiffSealError(f"Invalid min_len_ratio: {min_len_ratio!r} (must be a finite number in [0.0, 1.0])")
    f_ratio = float(min_len_ratio)
    if f_ratio < 0.0 or f_ratio > 1.0:
        raise DiffSealError(f"Invalid min_len_ratio: {f_ratio} (must be between 0.0 and 1.0)")
    if isinstance(allow_row_delta, bool) or not isinstance(allow_row_delta, int) or allow_row_delta < 0:
        raise DiffSealError(f"Invalid allow_row_delta: {allow_row_delta!r} (must be an integer >= 0)")
    return f_ratio, allow_row_delta


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    path = Path(config_path) if config_path else Path(DEFAULT_CONFIG)
    if not path.exists():
        if config_path:
            raise DiffSealError(f"Config file not found: {path}")
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DiffSealError(f"Invalid config JSON '{path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise DiffSealError(f"Config '{path}' must be a JSON object")
    unknown = sorted(set(raw.keys()) - ALLOWED_CONFIG_KEYS)
    if unknown:
        raise DiffSealError(f"Unknown key(s) in '{path}': {', '.join(unknown)}")

    # P1-2: Strict type validation on every config field (never raise raw ValueError/TypeError!)
    if "manifest" in raw and (not isinstance(raw["manifest"], str) or not raw["manifest"].strip()):
        raise DiffSealError(f"Config '{path}': 'manifest' must be a non-empty string")
    if "key" in raw and raw["key"] is not None and (not isinstance(raw["key"], str) or not raw["key"].strip()):
        raise DiffSealError(f"Config '{path}': 'key' must be a non-empty string or null")
    for list_k in ("protect", "require", "immutable"):
        if list_k in raw:
            parse_csv_list(raw[list_k])
    for bool_k in ("ignore_order", "scan_tests"):
        if bool_k in raw and not isinstance(raw[bool_k], bool):
            raise DiffSealError(f"Config '{path}': '{bool_k}' must be a boolean")
    if "min_len_ratio" in raw or "allow_row_delta" in raw:
        validate_numeric_args(raw.get("min_len_ratio", 0.0), raw.get("allow_row_delta", 0))
    return raw


def detect_data_format(path: Path, explicit: Optional[str] = None) -> str:
    if explicit and explicit != "auto":
        return explicit.lower()
    ext = path.suffix.lower()
    if ext in (".jsonl", ".ndjson"):
        return "jsonl"
    if ext == ".json":
        return "json"
    if ext == ".csv":
        return "csv"
    if ext == ".tsv":
        return "tsv"
    raise DiffSealError(
        f"Cannot infer dataset format for '{path}'. Supported extensions: {', '.join(sorted(SUPPORTED_DATA_EXTS))} (or pass --format)."
    )


def _iter_csv_reader(fh: Any, delim: str, source_name: str, fmt_name: str) -> Iterator[Dict[str, Any]]:
    reader = csv.DictReader(fh, delimiter=delim, restkey=_CSV_EXTRA_KEY, restval=_CSV_MISSING_VAL)
    if not reader.fieldnames or any(f is None or not str(f).strip() for f in reader.fieldnames):
        raise DiffSealError(f"{source_name}: missing or empty {fmt_name.upper()} header column")
    if len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise DiffSealError(f"{source_name}: duplicate {fmt_name.upper()} header column names")
    for lineno, row in enumerate(reader, 2):
        if _CSV_EXTRA_KEY in row:
            raise DiffSealError(f"{source_name}:{lineno}: malformed {fmt_name.upper()} row (too many columns)")
        if any(v == _CSV_MISSING_VAL for v in row.values()):
            raise DiffSealError(f"{source_name}:{lineno}: malformed {fmt_name.upper()} row (too few columns)")
        yield dict(row)


def _iter_json_array_stream(fh: Any, source_name: str, chunk_size: int = 32768) -> Iterator[Dict[str, Any]]:
    """
    Zero-dependency O(1)-row streaming JSON array parser using stdlib JSONDecoder.raw_decode().
    Handles arbitrary object sizes (> chunk_size), escaped strings containing ','/']',
    empty arrays [], and strictly rejects non-object elements, trailing commas, and trailing garbage.
    """
    decoder = json.JSONDecoder()
    buf = ""
    pos = 0
    eof = False

    def fill() -> bool:
        nonlocal buf, pos, eof
        if eof:
            return False
        chunk = fh.read(chunk_size)
        if not chunk:
            eof = True
            return False
        if pos > 0:
            buf = buf[pos:]
            pos = 0
        buf += chunk
        return True

    def skip_ws() -> None:
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if pos < len(buf) or eof:
                return
            fill()

    skip_ws()
    if pos >= len(buf) or buf[pos] != "[":
        raise DiffSealError(f"{source_name}: JSON dataset must be a list of objects")
    pos += 1
    skip_ws()
    if pos < len(buf) and buf[pos] == "]":
        pos += 1
        skip_ws()
        if pos < len(buf):
            raise DiffSealError(f"{source_name}: unexpected trailing data after JSON array")
        return

    idx = 0
    while True:
        skip_ws()
        if pos >= len(buf):
            raise DiffSealError(f"{source_name}: unexpected EOF inside JSON array")
        if buf[pos] != "{":
            # Ensure we still report non-object array items cleanly even if truncated or malformed
            while True:
                try:
                    obj, next_pos = decoder.raw_decode(buf, pos)
                    pos = next_pos
                    break
                except json.JSONDecodeError as exc:
                    if fill():
                        continue
                    raise DiffSealError(f"Failed to parse json dataset '{source_name}': {exc}") from exc
            raise DiffSealError(f"{source_name}[{idx}]: JSON dataset must be a list of objects")

        while True:
            try:
                obj, next_pos = decoder.raw_decode(buf, pos)
                pos = next_pos
                break
            except json.JSONDecodeError as exc:
                if fill():
                    continue
                raise DiffSealError(f"Failed to parse json dataset '{source_name}': {exc}") from exc
        if not isinstance(obj, dict):
            raise DiffSealError(f"{source_name}[{idx}]: JSON dataset must be a list of objects")
        yield obj
        idx += 1
        if pos >= chunk_size:
            buf = buf[pos:]
            pos = 0
        skip_ws()
        if pos >= len(buf):
            raise DiffSealError(f"{source_name}: unexpected EOF inside JSON array (missing ']')")
        ch = buf[pos]
        if ch == ",":
            pos += 1
            skip_ws()
            if pos < len(buf) and buf[pos] == "]":
                raise DiffSealError(f"{source_name}: trailing comma in JSON array")
            continue
        if ch == "]":
            pos += 1
            skip_ws()
            if pos < len(buf):
                raise DiffSealError(f"{source_name}: unexpected trailing data after JSON array")
            return
        raise DiffSealError(f"{source_name}: expected ',' or ']' in JSON array, got {ch!r}")


def iter_records_from_text(text: str, source_name: str, resolved: str) -> Iterator[Dict[str, Any]]:
    try:
        if resolved == "jsonl":
            for lineno, line in enumerate(text.splitlines(), 1):
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if not isinstance(obj, dict):
                    raise DiffSealError(f"{source_name}:{lineno}: expected JSON object per line, got {type(obj).__name__}")
                yield obj
            return
        if resolved == "json":
            yield from _iter_json_array_stream(io.StringIO(text), source_name)
            return
        if resolved in ("csv", "tsv"):
            yield from _iter_csv_reader(io.StringIO(text), "\t" if resolved == "tsv" else ",", source_name, resolved)
            return
    except DiffSealError:
        raise
    except Exception as exc:
        raise DiffSealError(f"Failed to parse {resolved} dataset '{source_name}': {exc}") from exc
    raise DiffSealError(f"Unsupported format: {resolved}")


def iter_records(path: Path, fmt: Optional[str] = None) -> Tuple[str, Iterator[Dict[str, Any]]]:
    """Stream records in O(1) row RAM across ALL 4 formats: JSONL, JSON arrays, CSV, and TSV."""
    if not path.is_file():
        raise DiffSealError(f"Dataset file not found: {path}")
    resolved = detect_data_format(path, fmt)

    def _gen() -> Iterator[Dict[str, Any]]:
        try:
            if resolved == "jsonl":
                with path.open("r", encoding="utf-8") as fh:
                    for lineno, line in enumerate(fh, 1):
                        s = line.strip()
                        if not s:
                            continue
                        obj = json.loads(s)
                        if not isinstance(obj, dict):
                            raise DiffSealError(f"{path}:{lineno}: expected JSON object per line, got {type(obj).__name__}")
                        yield obj
                return
            if resolved == "json":
                with path.open("r", encoding="utf-8") as fh:
                    yield from _iter_json_array_stream(fh, str(path))
                return
            if resolved in ("csv", "tsv"):
                with path.open("r", encoding="utf-8", newline="") as fh:
                    yield from _iter_csv_reader(fh, "\t" if resolved == "tsv" else ",", str(path), resolved)
                return
        except DiffSealError:
            raise
        except UnicodeDecodeError as exc:
            raise DiffSealError(f"Failed to decode UTF-8 dataset '{path}': {exc}") from exc
        except Exception as exc:
            raise DiffSealError(f"Failed to parse {resolved} dataset '{path}': {exc}") from exc
        raise DiffSealError(f"Unsupported format: {resolved}")

    return resolved, _gen()


def get_nested(row: Dict[str, Any], dot_path: str) -> Tuple[bool, Any]:
    """Resolve dot-separated paths including list indices, e.g. messages.1.content (literal keys checked first)."""
    if isinstance(row, dict) and dot_path in row:
        return True, row[dot_path]
    cur: Any = row
    for part in dot_path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return False, None
            cur = cur[part]
        elif isinstance(cur, list):
            if not part.isdigit():
                return False, None
            idx = int(part)
            if idx < 0 or idx >= len(cur):
                return False, None
            cur = cur[idx]
        else:
            return False, None
    return True, cur


def display_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def legacy_v1_bytes(val: Any) -> bytes:
    """Legacy v1.0.0 untyped string encoding, kept ONLY for backwards-compatible verification of schema v1 manifests."""
    return display_str(val).encode("utf-8")


def canonical_typed_bytes(exists: bool, val: Any) -> bytes:
    """Type-preserving canonical bytes so 1 != '1', None != '', True != 'true', 1 != 1.0, missing != null."""
    if not exists:
        return b"M:"
    if val is None:
        return b"N:"
    if isinstance(val, bool):
        return b"B:1" if val else b"B:0"
    if isinstance(val, int):
        return f"I:{val}".encode("utf-8")
    if isinstance(val, float):
        if math.isnan(val):
            return b"F:NaN"
        return f"F:{val!r}".encode("utf-8")
    if isinstance(val, str):
        return b"S:" + val.encode("utf-8")
    if isinstance(val, list):
        buf = bytearray(b"L:")
        for item in val:
            part = canonical_typed_bytes(True, item)
            buf.extend(len(part).to_bytes(8, "big"))
            buf.extend(part)
        return bytes(buf)
    if isinstance(val, dict):
        buf = bytearray(b"D:")
        for k in sorted(val.keys()):
            kb = str(k).encode("utf-8")
            vb = canonical_typed_bytes(True, val[k])
            buf.extend(len(kb).to_bytes(8, "big"))
            buf.extend(kb)
            buf.extend(len(vb).to_bytes(8, "big"))
            buf.extend(vb)
        return bytes(buf)
    return b"O:" + repr(val).encode("utf-8")


def feed_hash(h: "hashlib._Hash", payload: bytes) -> None:
    h.update(len(payload).to_bytes(8, "big"))
    h.update(payload)


def is_empty_value(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return len(val.strip()) == 0
    if isinstance(val, (list, dict)):
        return len(val) == 0
    return False


def is_placeholder_value(val: Any, placeholders: Sequence[str] = DEFAULT_PLACEHOLDERS) -> Optional[str]:
    if not isinstance(val, str):
        return None
    norm = val.strip().lower()
    if not norm:
        return None
    for token in placeholders:
        if norm == token or (len(token) >= 5 and token.startswith(("[", "<")) and token in norm):
            return token
    return None


def tuple_bytes(row: Dict[str, Any], cols: Sequence[str]) -> bytes:
    buf = bytearray()
    for c in cols:
        ok, v = get_nested(row, c)
        tb = canonical_typed_bytes(ok, v)
        buf.extend(len(tb).to_bytes(8, "big"))
        buf.extend(tb)
    return bytes(buf)


def hash_multiset(items: List[bytes]) -> str:
    items.sort()
    h = hashlib.sha256()
    for b in items:
        feed_hash(h, b)
    return h.hexdigest()


def len_bucket(n: int) -> int:
    """Fixed O(1) schema v4 fine-grained bucket index in [0, LEN_HIST_SIZE - 1] for positive length n >= 1."""
    if n <= 1:
        return 0
    return bisect.bisect_left(LEN_HIST_BOUNDS, n)


def len_bucket_v3(n: int) -> int:
    """Legacy schema v3 bucket index (1.12x geometric), kept for verifying schema v3 manifests."""
    if n <= 1:
        return 0
    return bisect.bisect_left(LEN_HIST_BOUNDS_V3, n)


def len_bucket_v2_upper(b_idx: int) -> Optional[int]:
    """Upper length bound for legacy v1.2.0 32-bucket histogram index (1..30; 31 is overflow)."""
    if b_idx <= 0:
        return 0
    if b_idx == 1:
        return 11
    if b_idx >= 31:
        return None
    return (1 << (b_idx + 2)) - 1


def len_bucket_v2(n: int) -> int:
    """Legacy v1.2.0 32-bucket index, kept only for verifying schema v2 manifests."""
    if n <= 0:
        return 0
    if n < 12:
        return 1
    return min(31, n.bit_length() - 2)


def histogram_violates_min_len_ratio(
    exp_hist: Any,
    act_hist: Any,
    min_len_ratio: float,
    extra_non_empty: int,
    *,
    hist_version: int = 4,
) -> bool:
    """
    Zero-false-positive ratio check on bounded length histograms (supports schema v2/v3/v4).
    If every retained row satisfies o_len >= min_len_ratio * r_len, then any row landing
    in bucket <= b (o_len <= U_b) must have originated from r_len <= floor(U_b / min_len_ratio).
    Therefore cum_act(b) > cum_exp(b_max(U_b / min_len_ratio)) + max(0, act_non_empty - exp_non_empty)
    is a mathematically sound witness of SILENT_TRUNCATION with zero false positives.
    """
    if min_len_ratio <= 0.0:
        return False
    extra = max(0, extra_non_empty)

    if hist_version == 2:
        if not isinstance(exp_hist, list) or not isinstance(act_hist, list) or len(exp_hist) != 32 or len(act_hist) != 32:
            return False
        exp_cum = [0] * 32
        running = 0
        for i in range(1, 32):
            running += exp_hist[i]
            exp_cum[i] = running
        act_cum = 0
        for b in range(1, 31):
            act_cum += act_hist[b]
            ub = len_bucket_v2_upper(b)
            if ub is None:
                continue
            max_orig = math.floor((ub / min_len_ratio) + 1e-12)
            b_max = len_bucket_v2(max_orig)
            if act_cum > exp_cum[b_max] + extra:
                return True
        return False

    if not isinstance(exp_hist, dict) or not isinstance(act_hist, dict):
        return False
    bounds = LEN_HIST_BOUNDS_V3 if hist_version == 3 else LEN_HIST_BOUNDS
    size = LEN_HIST_SIZE_V3 if hist_version == 3 else LEN_HIST_SIZE
    bucket_fn = len_bucket_v3 if hist_version == 3 else len_bucket

    exp_counts = [0] * size
    for k, v in exp_hist.items():
        exp_counts[int(k)] = int(v)
    act_counts = [0] * size
    for k, v in act_hist.items():
        act_counts[int(k)] = int(v)

    exp_cum = [0] * size
    running = 0
    for i in range(size):
        running += exp_counts[i]
        exp_cum[i] = running

    act_cum = 0
    for b in range(size - 1):
        act_cum += act_counts[b]
        ub = bounds[b]
        max_orig = math.floor((ub / min_len_ratio) + 1e-12)
        b_max = bucket_fn(max_orig)
        if act_cum > exp_cum[b_max] + extra:
            return True
    return False


def _match_ordered_imm_and_masks(
    out_pairs: Sequence[Tuple[Any, int]],
    raw_pairs: Sequence[Tuple[Any, int]],
) -> Tuple[bool, bool]:
    """
    Check if out_pairs is an ordered subsequence of raw_pairs.
    Returns (imm_ok, masks_ok):
      - imm_ok: immutable values form an intact ordered subsequence
      - masks_ok: furthermore, each matched pair satisfies (raw_mask & ~out_mask) == 0
        (catches deleting an already-empty row while emptying a surviving row!).
    """
    # 1. Check immutable subsequence alone
    it = iter(raw_pairs)
    imm_ok = all(any(r_h == o_h for r_h, _ in it) for o_h, _ in out_pairs)
    if not imm_ok:
        return False, False
    # 2. Check joint (immutable + non-empty monotonicity) ordered subsequence
    it2 = iter(raw_pairs)
    masks_ok = all(
        any(r_h == o_h and (r_m & ~o_m) == 0 for r_h, r_m in it2)
        for o_h, o_m in out_pairs
    )
    return True, masks_ok


def _bipartite_mask_match(out_masks: Sequence[int], raw_masks: Sequence[int]) -> bool:
    """True iff every out_mask can be matched 1-to-1 to a raw_mask satisfying (r_m & ~o_m) == 0."""
    if len(out_masks) > len(raw_masks):
        return False
    # Fast path for the 99.9% single-item bucket case
    if len(out_masks) == 1 and len(raw_masks) == 1:
        return (raw_masks[0] & ~out_masks[0]) == 0
    match_r = [-1] * len(raw_masks)

    def dfs(u: int, seen: List[bool]) -> bool:
        om = out_masks[u]
        for v, rm in enumerate(raw_masks):
            if not seen[v] and (rm & ~om) == 0:
                seen[v] = True
                if match_r[v] == -1 or dfs(match_r[v], seen):
                    match_r[v] = u
                    return True
        return False

    for u in range(len(out_masks)):
        if not dfs(u, [False] * len(raw_masks)):
            return False
    return True


def _match_unordered_imm_and_masks(
    out_pairs: Sequence[Tuple[Any, int]],
    raw_pairs: Sequence[Tuple[Any, int]],
) -> Tuple[int, int]:
    """
    Unordered multiset subset check binding each immutable tuple to its non-empty column mask.
    Returns (extra_imm_count, emptied_retained_count).
    """
    raw_by_h: Dict[Any, List[int]] = {}
    for h, m in raw_pairs:
        raw_by_h.setdefault(h, []).append(m)
    out_by_h: Dict[Any, List[int]] = {}
    for h, m in out_pairs:
        out_by_h.setdefault(h, []).append(m)

    extra_imm = 0
    emptied_retained = 0
    for h, o_masks in out_by_h.items():
        r_masks = raw_by_h.get(h, [])
        if len(o_masks) > len(r_masks):
            extra_imm += len(o_masks) - len(r_masks)
        elif not _bipartite_mask_match(o_masks, r_masks):
            emptied_retained += 1
    return extra_imm, emptied_retained


def _row_non_empty_mask(row: Dict[str, Any], cols: Sequence[str]) -> int:
    mask = 0
    for bit_idx, c in enumerate(cols):
        ok, v = get_nested(row, c)
        if ok and not is_empty_value(v):
            mask |= (1 << bit_idx)
    return mask


class BoundedCollector:
    """O(1) memory counter + capped sample collector (fixes P1-4 unbounded index lists)."""

    __slots__ = ("count", "samples")

    def __init__(self) -> None:
        self.count = 0
        self.samples: List[Any] = []

    def add(self, sample: Any) -> None:
        self.count += 1
        if len(self.samples) < MAX_SAMPLE_ITEMS:
            self.samples.append(sample)


def _is_ordered_subsequence(needle: Sequence[bytes], haystack: Sequence[bytes]) -> bool:
    """True iff every element of needle appears in haystack in the same relative order."""
    it = iter(haystack)
    return all(any(h == n for h in it) for n in needle)


def _check_keyed_records(
    raw_by_key: Dict[str, Dict[str, Any]],
    out_by_key: Dict[str, Dict[str, Any]],
    *,
    key_col: str,
    inspected_cols: Sequence[str],
    req_set: set,
    imm_list: Sequence[str],
    allow_row_delta: int,
    min_len_ratio: float,
    check_placeholders: bool,
    path_prefix: str = "",
) -> List[Dict[str, Any]]:
    """
    UNIFIED per-key verification engine shared by BOTH `data verify --key` AND `manifest verify --key`!
    Semantics (fixes P0-1 & P0-2):
      - Dropped keys > allow_row_delta -> KEYS_DROPPED
      - Any newly invented key not in raw -> KEYS_ADDED (prevents replacing all keys under allow_row_delta!)
      - Every retained key is verified per-row for immutable hashes, empties, placeholders, and min_len_ratio!
    """
    violations: List[Dict[str, Any]] = []
    pfx = f"{path_prefix}:" if path_prefix else ""

    dropped = [raw_by_key[k]["disp"] for k in raw_by_key if k not in out_by_key]
    added = [out_by_key[k]["disp"] for k in out_by_key if k not in raw_by_key]

    if len(dropped) > allow_row_delta:
        violations.append({
            "code": "KEYS_DROPPED",
            "column": key_col,
            "count": len(dropped),
            "sample_keys": dropped[:MAX_SAMPLE_ITEMS],
            "message": f"{pfx}{key_col}: {len(dropped)} key(s) dropped (allowed delta: {allow_row_delta}; e.g. {', '.join(dropped[:MAX_SAMPLE_ITEMS])})",
        })
    if added:
        violations.append({
            "code": "KEYS_ADDED",
            "column": key_col,
            "count": len(added),
            "sample_keys": added[:MAX_SAMPLE_ITEMS],
            "message": f"{pfx}{key_col}: {len(added)} unexpected new key(s) in output (e.g. {', '.join(added[:MAX_SAMPLE_ITEMS])})",
        })

    # Verify every retained key strictly per row
    empty_by_col: Dict[str, BoundedCollector] = {}
    ph_by_col: Dict[str, BoundedCollector] = {}
    ph_toks_by_col: Dict[str, set] = {}
    trunc_by_col: Dict[str, BoundedCollector] = {}
    imm_by_col: Dict[str, BoundedCollector] = {}

    for k, o_rec in out_by_key.items():
        r_rec = raw_by_key.get(k)
        k_disp = o_rec["disp"]
        for c in inspected_cols:
            o_empty = c in o_rec["empty"]
            r_empty = (c in r_rec["empty"]) if r_rec else True

            if c in req_set:
                if o_empty:
                    empty_by_col.setdefault(c, BoundedCollector()).add(k_disp)
            elif r_rec is not None and (not r_empty) and o_empty:
                empty_by_col.setdefault(c, BoundedCollector()).add(k_disp)

            if check_placeholders:
                o_tok = o_rec["ph"].get(c)
                r_tok = r_rec["ph"].get(c) if r_rec else None
                if o_tok is not None and r_tok is None:
                    ph_by_col.setdefault(c, BoundedCollector()).add(k_disp)
                    ph_toks_by_col.setdefault(c, set()).add(o_tok)

            if min_len_ratio > 0.0 and r_rec is not None:
                r_len = r_rec["lens"].get(c, 0)
                o_len = o_rec["lens"].get(c, 0)
                if r_len > 0 and o_len > 0 and (o_len / r_len) < min_len_ratio:
                    trunc_by_col.setdefault(c, BoundedCollector()).add(k_disp)

            if c in imm_list and r_rec is not None:
                if r_rec["imm"].get(c) != o_rec["imm"].get(c):
                    imm_by_col.setdefault(c, BoundedCollector()).add(k_disp)

    for c in inspected_cols:
        if c in empty_by_col:
            bc = empty_by_col[c]
            violations.append({
                "code": "SILENT_EMPTY_FIELD",
                "column": c,
                "count": bc.count,
                "sample_keys": bc.samples,
                "message": f"{pfx}{c}: {bc.count} keyed row(s) silently emptied (e.g. key={', '.join(bc.samples)})",
            })
        if c in ph_by_col:
            bc = ph_by_col[c]
            toks = sorted(ph_toks_by_col[c])
            violations.append({
                "code": "PLACEHOLDER_SUBSTITUTION",
                "column": c,
                "count": bc.count,
                "tokens": toks,
                "sample_keys": bc.samples,
                "message": f"{pfx}{c}: {bc.count} keyed row(s) replaced with placeholder ({', '.join(toks)}) e.g. key={', '.join(bc.samples)}",
            })
        if c in trunc_by_col:
            bc = trunc_by_col[c]
            violations.append({
                "code": "SILENT_TRUNCATION",
                "column": c,
                "count": bc.count,
                "min_len_ratio": min_len_ratio,
                "sample_keys": bc.samples,
                "message": f"{pfx}{c}: {bc.count} keyed row(s) shrank below {min_len_ratio:.0%} (e.g. key={', '.join(bc.samples)})",
            })
        if c in imm_by_col:
            bc = imm_by_col[c]
            violations.append({
                "code": "ROW_LINKAGE_MISMATCH",
                "column": c,
                "count": bc.count,
                "sample_keys": bc.samples,
                "message": f"{pfx}{c}: immutable value changed/swapped on {bc.count} keyed row(s) (e.g. key={', '.join(bc.samples)})",
            })

    return violations


def _extract_keyed_row_partial(
    row: Dict[str, Any],
    key_col: str,
    row_cols: Sequence[str],
    imm_list: Sequence[str],
    track_lens: bool,
) -> Tuple[str, Dict[str, Any], set]:
    """
    Extract per-key row seal fields in a single pass.
    Returns (key_id, partial_record, non_empty_col_set) so the caller can finalize
    `empty` against the complete column universe (fixes P0-1 missing-field parity!).
    """
    kok, kval = get_nested(row, key_col)
    if not kok or is_empty_value(kval):
        raise DiffSealError(f"missing/empty primary key '{key_col}'")
    kb = canonical_typed_bytes(True, kval)
    k_id = sha256_bytes(kb)[:24]
    non_empty_set: set = set()
    ph_map: Dict[str, str] = {}
    lens_map: Dict[str, int] = {}
    imm_map: Dict[str, str] = {}

    for c in row_cols:
        ok, v = get_nested(row, c)
        if ok and not is_empty_value(v):
            non_empty_set.add(c)
            if track_lens:
                lens_map[c] = len(display_str(v))
        if ok:
            tok = is_placeholder_value(v)
            if tok is not None:
                ph_map[c] = tok
        if c in imm_list:
            imm_map[c] = sha256_bytes(canonical_typed_bytes(ok, v))[:16]

    return k_id, {
        "disp": display_str(kval)[:64],
        "empty": [],
        "ph": ph_map,
        "lens": lens_map,
        "imm": imm_map,
    }, non_empty_set


def _finalize_keyed_rows(
    keyed_rows: Dict[str, Dict[str, Any]],
    row_non_empty: Dict[str, set],
    all_cols: Sequence[str],
    imm_list: Sequence[str],
) -> None:
    """Finalize `empty` (and missing immutable hashes) uniformly against the full column universe."""
    missing_imm_hash = sha256_bytes(canonical_typed_bytes(False, None))[:16]
    for k_id, rec in keyed_rows.items():
        present = row_non_empty[k_id]
        rec["empty"] = [c for c in all_cols if c not in present]
        for c in imm_list:
            if c not in rec["imm"]:
                rec["imm"][c] = missing_imm_hash


def _build_keyed_row_record(
    row: Dict[str, Any],
    key_col: str,
    inspected_cols: Sequence[str],
    imm_list: Sequence[str],
    track_lens: bool,
) -> Tuple[str, Dict[str, Any]]:
    k_id, rec, present = _extract_keyed_row_partial(row, key_col, inspected_cols, imm_list, track_lens)
    rec["empty"] = [c for c in inspected_cols if c not in present]
    return k_id, rec


def verify_datasets(
    raw_path: Path,
    out_path: Path,
    *,
    fmt: str = "auto",
    require_cols: Sequence[str] = (),
    immutable_cols: Sequence[str] = (),
    key_col: Optional[str] = None,
    ignore_order: bool = False,
    allow_row_delta: int = 0,
    min_len_ratio: float = 0.0,
    check_placeholders: bool = True,
    check_keys: bool = True,
) -> Dict[str, Any]:
    min_len_ratio, allow_row_delta = validate_numeric_args(min_len_ratio, allow_row_delta)
    t0 = time.perf_counter()

    raw_fmt, raw_iter = iter_records(raw_path, fmt)
    out_fmt, out_iter = iter_records(out_path, fmt if fmt != "auto" else raw_fmt)

    req_set = set(require_cols)
    imm_list = list(dict.fromkeys(immutable_cols))
    explicit_cols = list(dict.fromkeys([c for c in [*require_cols, *imm_list, *([key_col] if key_col else [])] if c]))

    # ===== MODE 1: STREAMING ORDERED (O(columns) memory when allow_row_delta == 0 & no --key/--ignore-order) =====
    if not ignore_order and not key_col:
        raw_n = 0
        out_n = 0
        raw_keys_set: set = set()
        out_keys_set: set = set()
        seen_explicit_in_raw: set = set()

        # P1-4: Bounded collectors (O(1) memory regardless of how many rows violate!)
        pos_empty: Dict[str, BoundedCollector] = {}
        req_empty: Dict[str, BoundedCollector] = {}
        pos_trunc: Dict[str, BoundedCollector] = {}
        pos_ph: Dict[str, BoundedCollector] = {}
        pos_ph_toks: Dict[str, set] = {}

        raw_non_empty: Counter = Counter()
        out_non_empty: Counter = Counter()
        raw_ph_counts: Dict[str, Counter] = {}
        out_ph_counts: Dict[str, Counter] = {}
        raw_min_len: Dict[str, int] = {}
        out_min_len: Dict[str, int] = {}

        imm_raw_hash = {c: hashlib.sha256() for c in imm_list}
        imm_out_hash = {c: hashlib.sha256() for c in imm_list}
        # Only collected when allow_row_delta > 0 and imm_list is non-empty for ordered subsequence + non-empty mask verification
        need_subseq = allow_row_delta > 0 and len(imm_list) > 0
        raw_imm_seq: List[bytes] = []
        out_imm_seq: List[bytes] = []
        raw_present_seq: List[set] = []
        out_present_seq: List[set] = []

        sentinel = object()
        for idx, (r_row, o_row) in enumerate(itertools.zip_longest(raw_iter, out_iter, fillvalue=sentinel)):
            r_present: Optional[set] = set() if (need_subseq and r_row is not sentinel) else None
            o_present: Optional[set] = set() if (need_subseq and o_row is not sentinel) else None
            if r_row is not sentinel:
                raw_n += 1
                raw_keys_set.update(r_row.keys())
                for c in explicit_cols:
                    if get_nested(r_row, c)[0]:
                        seen_explicit_in_raw.add(c)
                for c in imm_list:
                    feed_hash(imm_raw_hash[c], canonical_typed_bytes(*get_nested(r_row, c)))
                if need_subseq:
                    raw_imm_seq.append(tuple_bytes(r_row, imm_list))
            if o_row is not sentinel:
                out_n += 1
                out_keys_set.update(o_row.keys())
                for c in imm_list:
                    feed_hash(imm_out_hash[c], canonical_typed_bytes(*get_nested(o_row, c)))
                if need_subseq:
                    out_imm_seq.append(tuple_bytes(o_row, imm_list))

            cols_this_row = list(dict.fromkeys([
                *(r_row.keys() if r_row is not sentinel else ()),
                *(o_row.keys() if o_row is not sentinel else ()),
                *explicit_cols,
            ]))

            for c in cols_this_row:
                r_ok, r_val = get_nested(r_row, c) if r_row is not sentinel else (False, None)
                o_ok, o_val = get_nested(o_row, c) if o_row is not sentinel else (False, None)

                if r_row is not sentinel and r_ok and not is_empty_value(r_val):
                    raw_non_empty[c] += 1
                    if r_present is not None:
                        r_present.add(c)
                    rl = len(display_str(r_val))
                    if c not in raw_min_len or rl < raw_min_len[c]:
                        raw_min_len[c] = rl
                if o_row is not sentinel and o_ok and not is_empty_value(o_val):
                    out_non_empty[c] += 1
                    if o_present is not None:
                        o_present.add(c)
                    ol = len(display_str(o_val))
                    if c not in out_min_len or ol < out_min_len[c]:
                        out_min_len[c] = ol

                if check_placeholders:
                    if r_row is not sentinel and r_ok:
                        rtok = is_placeholder_value(r_val)
                        if rtok is not None:
                            raw_ph_counts.setdefault(c, Counter())[rtok] += 1
                    if o_row is not sentinel and o_ok:
                        otok = is_placeholder_value(o_val)
                        if otok is not None:
                            out_ph_counts.setdefault(c, Counter())[otok] += 1
                            if not r_ok or is_placeholder_value(r_val) is None:
                                pos_ph.setdefault(c, BoundedCollector()).add(idx)
                                pos_ph_toks.setdefault(c, set()).add(otok)

                if o_row is not sentinel:
                    if c in req_set and (not o_ok or is_empty_value(o_val)):
                        req_empty.setdefault(c, BoundedCollector()).add(idx)
                    if r_row is not sentinel and r_ok and not is_empty_value(r_val) and (not o_ok or is_empty_value(o_val)):
                        pos_empty.setdefault(c, BoundedCollector()).add(idx)

                # P0-3: ALWAYS record per-row truncation even if allow_row_delta > 0 (evaluated if raw_n == out_n!)
                if (
                    min_len_ratio > 0.0
                    and r_row is not sentinel
                    and o_row is not sentinel
                    and r_ok
                    and o_ok
                    and not is_empty_value(r_val)
                    and not is_empty_value(o_val)
                ):
                    r_len = len(display_str(r_val))
                    o_len = len(display_str(o_val))
                    if r_len > 0 and o_len > 0 and (o_len / r_len) < min_len_ratio:
                        pos_trunc.setdefault(c, BoundedCollector()).add(idx)

            if r_present is not None:
                raw_present_seq.append(r_present)
            if o_present is not None:
                out_present_seq.append(o_present)

        if raw_n > 0:
            missing_explicit = [c for c in explicit_cols if c not in seen_explicit_in_raw]
            if missing_explicit:
                raise DiffSealError(f"Column(s) not found in raw dataset '{raw_path}': {', '.join(missing_explicit)}")

        violations: List[Dict[str, Any]] = []
        rows_aligned = (raw_n == out_n)
        if abs(out_n - raw_n) > allow_row_delta:
            violations.append({
                "code": "ROW_COUNT_MISMATCH",
                "message": f"Row count drifted from {raw_n} to {out_n} (allowed delta: {allow_row_delta})",
                "raw_rows": raw_n,
                "out_rows": out_n,
            })

        if check_keys:
            dropped = sorted(raw_keys_set - out_keys_set)
            if dropped:
                violations.append({
                    "code": "COLUMNS_DROPPED",
                    "dropped": dropped,
                    "message": f"Columns silently dropped: {', '.join(dropped)}",
                })

        all_inspected = sorted(raw_keys_set | set(explicit_cols))
        for c in all_inspected:
            if c in req_empty:
                bc = req_empty[c]
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": bc.count,
                    "sample_rows": bc.samples,
                    "message": f"{c}: {bc.count} required row(s) silently emptied (e.g. #{', #'.join(map(str, bc.samples))})",
                })
            elif rows_aligned and c in pos_empty:
                bc = pos_empty[c]
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": bc.count,
                    "sample_rows": bc.samples,
                    "message": f"{c}: {bc.count} row(s) silently emptied (e.g. #{', #'.join(map(str, bc.samples))})",
                })
            elif not rows_aligned:
                raw_empty_cnt = raw_n - raw_non_empty[c]
                out_empty_cnt = out_n - out_non_empty[c]
                if out_empty_cnt > raw_empty_cnt:
                    violations.append({
                        "code": "SILENT_EMPTY_FIELD",
                        "column": c,
                        "count": out_empty_cnt - raw_empty_cnt,
                        "message": f"{c}: empty rows increased from {raw_empty_cnt} to {out_empty_cnt}",
                    })

            if check_placeholders:
                if rows_aligned:
                    if c in pos_ph:
                        bc = pos_ph[c]
                        toks = sorted(pos_ph_toks[c])
                        violations.append({
                            "code": "PLACEHOLDER_SUBSTITUTION",
                            "column": c,
                            "count": bc.count,
                            "tokens": toks,
                            "sample_rows": bc.samples,
                            "message": f"{c}: {bc.count} row(s) replaced with placeholder ({', '.join(toks)}) e.g. #{', #'.join(map(str, bc.samples))}",
                        })
                else:
                    rc = raw_ph_counts.get(c, Counter())
                    oc = out_ph_counts.get(c, Counter())
                    added_tokens = {tok: oc[tok] - rc[tok] for tok in oc if oc[tok] > rc[tok]}
                    if added_tokens:
                        total_added = sum(added_tokens.values())
                        violations.append({
                            "code": "PLACEHOLDER_SUBSTITUTION",
                            "column": c,
                            "count": total_added,
                            "tokens": sorted(added_tokens.keys()),
                            "message": f"{c}: {total_added} new placeholder/redaction marker(s) ({', '.join(sorted(added_tokens.keys()))})",
                        })

            if min_len_ratio > 0.0:
                if rows_aligned:
                    if c in pos_trunc:
                        bc = pos_trunc[c]
                        violations.append({
                            "code": "SILENT_TRUNCATION",
                            "column": c,
                            "count": bc.count,
                            "min_len_ratio": min_len_ratio,
                            "sample_rows": bc.samples,
                            "message": f"{c}: {bc.count} row(s) shrank below {min_len_ratio:.0%} of original length (e.g. #{', #'.join(map(str, bc.samples))})",
                        })
                else:
                    rm = raw_min_len.get(c, 0)
                    om = out_min_len.get(c, 0)
                    if rm > 0 and om > 0 and (om / rm) < min_len_ratio:
                        violations.append({
                            "code": "SILENT_TRUNCATION",
                            "column": c,
                            "min_len_ratio": min_len_ratio,
                            "message": f"{c}: min row length collapsed {rm} -> {om} chars ({om/rm:.1%} < {min_len_ratio:.0%})",
                        })

        hashes: Dict[str, Dict[str, str]] = {}
        if rows_aligned or allow_row_delta == 0:
            for c in imm_list:
                hr = imm_raw_hash[c].hexdigest()
                ho = imm_out_hash[c].hexdigest()
                hashes[c] = {"raw": hr[:12], "out": ho[:12]}
                if hr != ho:
                    violations.append({
                        "code": "HASH_MISMATCH",
                        "column": c,
                        "raw_sha256": hr[:12],
                        "out_sha256": ho[:12],
                        "ignore_order": False,
                        "message": f"HASH_MISMATCH({c}): {hr[:12]} != {ho[:12]}",
                    })
        elif need_subseq:
            # Unified filtering + immutable + non-empty mask monotonicity without --key!
            for c in imm_list:
                hashes[c] = {"raw": imm_raw_hash[c].hexdigest()[:12], "out": imm_out_hash[c].hexdigest()[:12]}
            mask_cols = list(dict.fromkeys([*sorted(raw_keys_set), *explicit_cols]))
            col_bits = {c: (1 << i) for i, c in enumerate(mask_cols)}
            raw_pairs = [
                (h, sum(col_bits[c] for c in pset if c in col_bits))
                for h, pset in zip(raw_imm_seq, raw_present_seq)
            ]
            out_pairs = [
                (h, sum(col_bits[c] for c in pset if c in col_bits))
                for h, pset in zip(out_imm_seq, out_present_seq)
            ]
            imm_ok, masks_ok = (False, False) if out_n > raw_n else _match_ordered_imm_and_masks(out_pairs, raw_pairs)
            if not imm_ok:
                violations.append({
                    "code": "HASH_MISMATCH",
                    "columns": imm_list,
                    "message": f"Immutable columns ({', '.join(imm_list)}) do not match an intact ordered subsequence of raw rows",
                })
            elif not masks_ok:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "columns": mask_cols,
                    "message": "One or more retained rows had a previously non-empty field silently emptied (masked by deleting an already-empty row)",
                })

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": len(violations) == 0,
            "command": "data.verify",
            "mode": "streaming-ordered" if not need_subseq else "ordered-filtered",
            "raw": str(raw_path),
            "out": str(out_path),
            "format": out_fmt,
            "raw_rows": raw_n,
            "out_rows": out_n,
            "hashes": hashes,
            "elapsed_ms": elapsed_ms,
            "violations": violations,
        }

    # ===== MODE 2: KEY-ALIGNED OR UNORDERED MULTISET =====
    raw_rows = list(raw_iter)
    out_rows = list(out_iter)
    raw_n, out_n = len(raw_rows), len(out_rows)
    raw_keys_set = {k for r in raw_rows for k in r.keys()}
    out_keys_set = {k for r in out_rows for k in r.keys()}

    if raw_n > 0:
        missing_explicit = [c for c in explicit_cols if not any(get_nested(r, c)[0] for r in raw_rows)]
        if missing_explicit:
            raise DiffSealError(f"Column(s) not found in raw dataset '{raw_path}': {', '.join(missing_explicit)}")

    violations = []
    if abs(out_n - raw_n) > allow_row_delta:
        violations.append({
            "code": "ROW_COUNT_MISMATCH",
            "message": f"Row count drifted from {raw_n} to {out_n} (allowed delta: {allow_row_delta})",
            "raw_rows": raw_n,
            "out_rows": out_n,
        })

    if check_keys:
        dropped = sorted(raw_keys_set - out_keys_set)
        if dropped:
            violations.append({
                "code": "COLUMNS_DROPPED",
                "dropped": dropped,
                "message": f"Columns silently dropped: {', '.join(dropped)}",
            })

    all_inspected = list(dict.fromkeys([*sorted(raw_keys_set), *explicit_cols]))
    hashes = {}

    if key_col:
        raw_by_key: Dict[str, Dict[str, Any]] = {}
        out_by_key: Dict[str, Dict[str, Any]] = {}
        raw_dups = BoundedCollector()
        out_dups = BoundedCollector()
        missing_key_out = BoundedCollector()

        for i, r in enumerate(raw_rows):
            try:
                k_id, rec = _build_keyed_row_record(r, key_col, all_inspected, imm_list, track_lens=(min_len_ratio > 0.0))
            except DiffSealError as exc:
                raise DiffSealError(f"Raw dataset row #{i}: {exc}") from exc
            if k_id in raw_by_key:
                raw_dups.add(rec["disp"])
            else:
                raw_by_key[k_id] = rec
        if raw_dups.count > 0:
            raise DiffSealError(f"Raw dataset contains duplicate '{key_col}' key(s): {', '.join(raw_dups.samples)}")

        for i, r in enumerate(out_rows):
            try:
                k_id, rec = _build_keyed_row_record(r, key_col, all_inspected, imm_list, track_lens=(min_len_ratio > 0.0))
            except DiffSealError:
                missing_key_out.add(i)
                continue
            if k_id in out_by_key:
                out_dups.add(rec["disp"])
            else:
                out_by_key[k_id] = rec

        if missing_key_out.count > 0:
            violations.append({
                "code": "SILENT_EMPTY_FIELD",
                "column": key_col,
                "count": missing_key_out.count,
                "sample_rows": missing_key_out.samples,
                "message": f"{key_col}: {missing_key_out.count} output row(s) missing primary key",
            })
        if out_dups.count > 0:
            violations.append({
                "code": "DUPLICATE_KEY",
                "column": key_col,
                "count": out_dups.count,
                "sample_keys": out_dups.samples,
                "message": f"{key_col}: {out_dups.count} duplicate key(s) in output (e.g. {', '.join(out_dups.samples)})",
            })

        violations.extend(
            _check_keyed_records(
                raw_by_key,
                out_by_key,
                key_col=key_col,
                inspected_cols=all_inspected,
                req_set=req_set,
                imm_list=imm_list,
                allow_row_delta=allow_row_delta,
                min_len_ratio=min_len_ratio,
                check_placeholders=check_placeholders,
            )
        )

        # Report retained-key immutable hashes (consistent with allow_row_delta filtering!)
        retained_keys = sorted(k for k in out_by_key if k in raw_by_key)
        for c in imm_list:
            hr = hash_multiset([f"{k}:{raw_by_key[k]['imm'].get(c, '')}".encode() for k in retained_keys])
            ho = hash_multiset([f"{k}:{out_by_key[k]['imm'].get(c, '')}".encode() for k in retained_keys])
            hashes[c] = {"raw": hr[:12], "out": ho[:12]}
    else:
        # --ignore-order without --key
        for c in all_inspected:
            raw_non_empty = 0
            out_non_empty = 0
            raw_lens: List[int] = []
            out_lens: List[int] = []
            raw_ph = Counter()
            out_ph = Counter()

            for r in raw_rows:
                ok, v = get_nested(r, c)
                if ok and not is_empty_value(v):
                    raw_non_empty += 1
                    if min_len_ratio > 0.0:
                        raw_lens.append(len(display_str(v)))
                if check_placeholders and ok:
                    tok = is_placeholder_value(v)
                    if tok is not None:
                        raw_ph[tok] += 1

            for r in out_rows:
                ok, v = get_nested(r, c)
                if ok and not is_empty_value(v):
                    out_non_empty += 1
                    if min_len_ratio > 0.0:
                        out_lens.append(len(display_str(v)))
                if check_placeholders and ok:
                    tok = is_placeholder_value(v)
                    if tok is not None:
                        out_ph[tok] += 1

            raw_empty = raw_n - raw_non_empty
            out_empty = out_n - out_non_empty
            if c in req_set and out_empty > 0:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": out_empty,
                    "message": f"{c}: {out_empty} required row(s) empty",
                })
            elif out_empty > raw_empty:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": out_empty - raw_empty,
                    "message": f"{c}: empty rows increased from {raw_empty} to {out_empty}",
                })

            if check_placeholders:
                added_tokens = {tok: out_ph[tok] - raw_ph[tok] for tok in out_ph if out_ph[tok] > raw_ph[tok]}
                if added_tokens:
                    total_added = sum(added_tokens.values())
                    violations.append({
                        "code": "PLACEHOLDER_SUBSTITUTION",
                        "column": c,
                        "count": total_added,
                        "tokens": sorted(added_tokens.keys()),
                        "message": f"{c}: {total_added} new placeholder/redaction marker(s) ({', '.join(sorted(added_tokens.keys()))})",
                    })

            if min_len_ratio > 0.0 and raw_lens and out_lens:
                raw_lens.sort()
                out_lens.sort()
                compare_n = min(len(raw_lens), len(out_lens))
                short_count = sum(
                    1 for rl, ol in zip(raw_lens[:compare_n], out_lens[:compare_n])
                    if rl > 0 and ol > 0 and (ol / rl) < min_len_ratio
                )
                if short_count > 0:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "column": c,
                        "count": short_count,
                        "min_len_ratio": min_len_ratio,
                        "message": f"{c}: {short_count} row(s) in sorted length distribution collapsed below {min_len_ratio:.0%} (min {raw_lens[0]} -> {out_lens[0]} chars)",
                    })

        if allow_row_delta == 0:
            for c in imm_list:
                hr = hash_multiset([canonical_typed_bytes(*get_nested(r, c)) for r in raw_rows])
                ho = hash_multiset([canonical_typed_bytes(*get_nested(r, c)) for r in out_rows])
                hashes[c] = {"raw": hr[:12], "out": ho[:12]}
                if hr != ho:
                    violations.append({
                        "code": "HASH_MISMATCH",
                        "column": c,
                        "raw_sha256": hr[:12],
                        "out_sha256": ho[:12],
                        "ignore_order": True,
                        "message": f"HASH_MISMATCH({c}): {hr[:12]} != {ho[:12]}",
                    })
            if len(imm_list) >= 2:
                jr = hash_multiset([tuple_bytes(r, imm_list) for r in raw_rows])
                jo = hash_multiset([tuple_bytes(r, imm_list) for r in out_rows])
                hashes["__joint__"] = {"raw": jr[:12], "out": jo[:12]}
                if jr != jo:
                    violations.append({
                        "code": "ROW_LINKAGE_MISMATCH",
                        "columns": imm_list,
                        "raw_sha256": jr[:12],
                        "out_sha256": jo[:12],
                        "message": f"Cross-row linkage mismatch across ({', '.join(imm_list)}): {jr[:12]} != {jo[:12]}",
                    })
        elif imm_list:
            # Unified filtering + immutable + non-empty mask multiset subset check!
            raw_pairs = [(tuple_bytes(r, imm_list), _row_non_empty_mask(r, all_inspected)) for r in raw_rows]
            out_pairs = [(tuple_bytes(r, imm_list), _row_non_empty_mask(r, all_inspected)) for r in out_rows]
            extra_in_out, emptied_retained = _match_unordered_imm_and_masks(out_pairs, raw_pairs)
            if extra_in_out > 0:
                violations.append({
                    "code": "HASH_MISMATCH",
                    "columns": imm_list,
                    "count": extra_in_out,
                    "message": f"Immutable tuple(s) ({', '.join(imm_list)}) modified or added on {extra_in_out} row(s)",
                })
            if emptied_retained > 0:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "columns": all_inspected,
                    "count": emptied_retained,
                    "message": f"Retained row(s) matching immutable tuple(s) had a previously non-empty field silently emptied ({emptied_retained} group(s))",
                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "data.verify",
        "mode": "key-aligned" if key_col else "unordered-multiset",
        "raw": str(raw_path),
        "out": str(out_path),
        "format": out_fmt,
        "raw_rows": raw_n,
        "out_rows": out_n,
        "hashes": hashes,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }


def expand_paths(paths: Sequence[str]) -> List[Path]:
    result: List[Path] = []
    seen = set()
    for p_str in paths:
        p = Path(p_str)
        if not p.exists():
            raise DiffSealError(f"Path not found: {p}")
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and ".git" not in child.parts and ".diffseal" not in child.parts:
                    rp = child.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        result.append(child)
        else:
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                result.append(p)
    return result


def compute_dataset_seal(
    row_iter: Iterator[Dict[str, Any]],
    *,
    require_cols: Sequence[str],
    immutable_cols: Sequence[str],
    key_col: Optional[str],
    ignore_order: bool,
    min_len_ratio: float,
    source_name: str,
    allow_row_delta: int = 0,
    known_cols: Sequence[str] = (),
    legacy_v1_hashing: bool = False,
    hist_version: int = 4,
    legacy_v110_keyed: bool = False,
) -> Dict[str, Any]:
    """
    Compute dataset seal statistics.
    - Without --key / --ignore-order / (allow_row_delta>0 & immutable): streams in O(columns) memory
      using a fixed fine-grained bounded length histogram (schema v4: 1..50 exact + ~1.02x geometric).
    - With --key: records compact per-key row seals (`keyed_rows`) finalized against the complete
      column universe (`keys_set | known_cols | explicit_cols`).
    - Without --key when allow_row_delta > 0 and immutable is set: records compact 24-hex per-row
      immutable tuple hashes (`immutable_row_hashes`) bound with per-row non-empty column bitmasks
      (`row_non_empty_masks`) to catch deleting an empty row while emptying a surviving row.
    """
    row_count = 0
    keys_set: set = set()
    imm_list = list(dict.fromkeys(immutable_cols))
    explicit_cols = list(dict.fromkeys([c for c in [*require_cols, *imm_list, *([key_col] if key_col else [])] if c]))
    seen_explicit: set = set()

    col_non_empty: Counter = Counter()
    col_total_chars: Counter = Counter()
    col_min_len: Dict[str, int] = {}
    col_len_hist_sparse: Dict[str, Counter] = {}
    col_len_hist_v2: Dict[str, List[int]] = {}
    col_ph_counts: Dict[str, Counter] = {}
    col_ord_hash: Dict[str, "hashlib._Hash"] = {}
    col_unord_items: Dict[str, List[bytes]] = {}
    joint_items: List[bytes] = []
    imm_row_hashes: List[str] = []
    row_present_for_masks: List[set] = []
    v110_key_items: List[bytes] = []

    keyed_rows: Dict[str, Dict[str, Any]] = {}
    row_non_empty: Dict[str, set] = {}
    key_dups = BoundedCollector()

    use_keyed_rows = bool(key_col) and not legacy_v110_keyed
    need_unord = (ignore_order or legacy_v1_hashing or legacy_v110_keyed) and not use_keyed_rows
    need_hist = min_len_ratio > 0.0 and not use_keyed_rows
    need_row_imm_hashes = allow_row_delta > 0 and len(imm_list) > 0 and not key_col and not legacy_v1_hashing

    for idx, row in enumerate(row_iter):
        row_count += 1
        keys_set.update(row.keys())
        for c in explicit_cols:
            if get_nested(row, c)[0]:
                seen_explicit.add(c)

        row_cols = list(dict.fromkeys([*row.keys(), *explicit_cols]))

        if use_keyed_rows and key_col is not None:
            try:
                k_id, rec, present = _extract_keyed_row_partial(
                    row, key_col, row_cols, imm_list, track_lens=(min_len_ratio > 0.0)
                )
            except DiffSealError as exc:
                raise DiffSealError(f"{source_name}: row #{idx} {exc}") from exc
            if k_id in keyed_rows:
                key_dups.add(rec["disp"])
            else:
                keyed_rows[k_id] = rec
                row_non_empty[k_id] = present
        elif legacy_v110_keyed and key_col is not None:
            kok, kval = get_nested(row, key_col)
            if not kok or is_empty_value(kval):
                raise DiffSealError(f"{source_name}: row #{idx} missing/empty primary key '{key_col}'")
            kb = canonical_typed_bytes(True, kval)
            v110_key_items.append(kb)
            if imm_list:
                joint_items.append(tuple_bytes(row, [key_col, *imm_list]))

        cur_present: Optional[set] = set() if need_row_imm_hashes else None
        for c in row_cols:
            ok, val = get_nested(row, c)
            if ok and not is_empty_value(val):
                col_non_empty[c] += 1
                if cur_present is not None:
                    cur_present.add(c)
                ln = len(display_str(val))
                col_total_chars[c] += ln
                if c not in col_min_len or ln < col_min_len[c]:
                    col_min_len[c] = ln
                if need_hist:
                    if hist_version == 2:
                        hist = col_len_hist_v2.setdefault(c, [0] * 32)
                        hist[len_bucket_v2(ln)] += 1
                    elif hist_version == 3:
                        col_len_hist_sparse.setdefault(c, Counter())[str(len_bucket_v3(ln))] += 1
                    else:
                        col_len_hist_sparse.setdefault(c, Counter())[str(len_bucket(ln))] += 1
            if ok:
                tok = is_placeholder_value(val)
                if tok is not None:
                    col_ph_counts.setdefault(c, Counter())[tok] += 1

            if c in imm_list:
                tb = legacy_v1_bytes(val) if legacy_v1_hashing else canonical_typed_bytes(ok, val)
                if c not in col_ord_hash:
                    col_ord_hash[c] = hashlib.sha256()
                feed_hash(col_ord_hash[c], tb)
                if need_unord:
                    col_unord_items.setdefault(c, []).append(tb)

        if len(imm_list) >= 2 and ignore_order and not key_col and not legacy_v1_hashing:
            joint_items.append(tuple_bytes(row, imm_list))
        if need_row_imm_hashes:
            imm_row_hashes.append(sha256_bytes(tuple_bytes(row, imm_list))[:24])
            row_present_for_masks.append(cur_present if cur_present is not None else set())

    if key_dups.count > 0:
        raise DiffSealError(f"{source_name}: duplicate primary key '{key_col}' values (e.g. {', '.join(key_dups.samples)})")
    if row_count > 0:
        missing_explicit = [c for c in explicit_cols if c not in seen_explicit]
        if missing_explicit:
            raise DiffSealError(f"{source_name}: column(s) not found in dataset: {', '.join(missing_explicit)}")

    all_cols = list(dict.fromkeys([*sorted(keys_set | set(known_cols)), *explicit_cols]))
    if use_keyed_rows:
        _finalize_keyed_rows(keyed_rows, row_non_empty, all_cols, imm_list)

    columns_out: Dict[str, Any] = {}
    for c in all_cols:
        entry: Dict[str, Any] = {
            "non_empty": col_non_empty[c],
            "total_chars": col_total_chars[c],
            "min_len": col_min_len.get(c, 0),
            "placeholder_counts": dict(col_ph_counts.get(c, {})),
        }
        if need_hist:
            if hist_version == 2 and c in col_len_hist_v2:
                entry["len_hist"] = col_len_hist_v2[c]
            elif hist_version >= 3 and c in col_len_hist_sparse:
                entry["len_hist"] = {k: col_len_hist_sparse[c][k] for k in sorted(col_len_hist_sparse[c], key=int)}
        if c in imm_list:
            entry["sha256_ordered"] = col_ord_hash[c].hexdigest() if c in col_ord_hash else sha256_bytes(b"")
            if need_unord:
                entry["sha256_unordered"] = hash_multiset(col_unord_items.get(c, []))
        columns_out[c] = entry

    result: Dict[str, Any] = {
        "row_count": row_count,
        "keys": sorted(keys_set),
        "columns": columns_out,
    }
    if use_keyed_rows:
        result["keyed_rows"] = keyed_rows
    if legacy_v110_keyed and key_col is not None:
        if len(set(v110_key_items)) != len(v110_key_items):
            raise DiffSealError(f"{source_name}: duplicate primary key '{key_col}' values")
        result["key_hash_unordered"] = hash_multiset(list(v110_key_items))
        if imm_list:
            result["joint_sha256_unordered"] = hash_multiset(joint_items)
    if len(imm_list) >= 2 and ignore_order and not key_col and not legacy_v1_hashing:
        result["joint_sha256_unordered"] = hash_multiset(joint_items)
    if need_row_imm_hashes:
        # Use stable bit positions anchored on known_cols (verify) or keys_set (seal) so added output columns never shift bits!
        base_mask_keys = list(known_cols) if known_cols else sorted(keys_set)
        mask_cols = list(dict.fromkeys([*base_mask_keys, *explicit_cols]))
        col_bits = {c: (1 << i) for i, c in enumerate(mask_cols)}
        masks_hex = [f"{sum(col_bits[c] for c in pset if c in col_bits):x}" for pset in row_present_for_masks]
        if ignore_order:
            paired = sorted(zip(imm_row_hashes, masks_hex))
            result["immutable_row_hashes"] = [h for h, _ in paired]
            result["row_non_empty_masks"] = [m for _, m in paired]
        else:
            result["immutable_row_hashes"] = imm_row_hashes
            result["row_non_empty_masks"] = masks_hex
    return result


def load_signing_key() -> Optional[bytes]:
    """Load optional HMAC-SHA256 signing key from DIFFSEAL_SIGNING_KEY or DIFFSEAL_SIGNING_KEY_FILE."""
    env_key = os.environ.get("DIFFSEAL_SIGNING_KEY")
    if env_key is not None and env_key != "":
        return env_key.encode("utf-8")
    key_file = os.environ.get("DIFFSEAL_SIGNING_KEY_FILE", "").strip()
    if key_file:
        kp = Path(key_file)
        if not kp.is_file():
            raise DiffSealError(f"DIFFSEAL_SIGNING_KEY_FILE not found: {kp}")
        raw = kp.read_bytes().rstrip(b"\r\n")
        if not raw:
            raise DiffSealError(f"DIFFSEAL_SIGNING_KEY_FILE is empty: {kp}")
        return raw
    return None


def compute_manifest_hmac(manifest: Dict[str, Any], key: bytes) -> str:
    payload = {k: v for k, v in manifest.items() if k != "signature"}
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, canon, hashlib.sha256).hexdigest()


def resolve_manifest_path(cli_manifest: Optional[str], cfg: Dict[str, Any]) -> Path:
    """Resolve manifest path with priority: CLI --manifest > DIFFSEAL_MANIFEST env > .diffseal.json > default."""
    if cli_manifest:
        return Path(cli_manifest)
    env_m = os.environ.get("DIFFSEAL_MANIFEST", "").strip()
    if env_m:
        return Path(env_m)
    return Path(cfg.get("manifest", DEFAULT_MANIFEST))


def build_manifest(
    dataset_paths: Sequence[str],
    protect_paths: Sequence[str],
    *,
    require_cols: Sequence[str] = (),
    immutable_cols: Sequence[str] = (),
    key_col: Optional[str] = None,
    ignore_order: bool = False,
    min_len_ratio: float = 0.0,
    allow_row_delta: int = 0,
    signing_key: Optional[bytes] = None,
) -> Dict[str, Any]:
    min_len_ratio, allow_row_delta = validate_numeric_args(min_len_ratio, allow_row_delta)
    datasets: Dict[str, Any] = {}
    for d_str in dataset_paths:
        p = Path(d_str)
        fmt, row_iter = iter_records(p)
        seal_info = compute_dataset_seal(
            row_iter,
            require_cols=require_cols,
            immutable_cols=immutable_cols,
            key_col=key_col,
            ignore_order=ignore_order,
            min_len_ratio=min_len_ratio,
            allow_row_delta=allow_row_delta,
            source_name=d_str,
        )
        datasets[d_str] = {
            "format": fmt,
            "file_sha256": sha256_file(p),
            "require": list(require_cols),
            "immutable": list(immutable_cols),
            "key": key_col,
            "ignore_order": ignore_order,
            "min_len_ratio": min_len_ratio,
            "allow_row_delta": allow_row_delta,
            **seal_info,
        }

    protected_files: Dict[str, str] = {}
    for fpath in expand_paths(protect_paths):
        protected_files[str(fpath)] = sha256_file(fpath)

    # P1-3: Refuse creating an un-verifiable empty seal when empty directories were given with 0 datasets!
    if len(datasets) == 0 and len(protected_files) == 0:
        raise DiffSealError("Nothing to seal: provided path(s) contain 0 datasets and 0 files.")

    manifest: Dict[str, Any] = {
        "schema_version": 4,
        "tool": "diffseal",
        "tool_version": __version__,
        "hash_encoding": "typed-v4",
        "created_at": utc_now_iso(),
        "datasets": datasets,
        "protected_globs": list(protect_paths),
        "protected_files": protected_files,
    }
    if signing_key is not None:
        manifest["signature"] = {
            "alg": "hmac-sha256",
            "hmac": compute_manifest_hmac(manifest, signing_key),
        }
    return manifest


def _is_sha256_hex(val: Any) -> bool:
    return isinstance(val, str) and bool(_SHA256_RE.match(val))


def _is_hex16(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX16_RE.match(val))


def _is_hex24(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX24_RE.match(val))


def _is_hex_str(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX_RE.match(val))


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def validate_manifest_schema(manifest: Any, manifest_path: Path) -> None:
    """
    Deep structural validation of schema v1 / v2 / v3 / v4 manifests.
    Prevents missing `lens`, `imm`, `empty`, `ph`, `len_hist`, `immutable_row_hashes`,
    `row_non_empty_masks`, or malformed `signature` from silently disabling checks or crashing.
    """
    if not isinstance(manifest, dict):
        raise DiffSealError(f"Manifest '{manifest_path}' must be a JSON object")
    if manifest.get("tool") != "diffseal":
        raise DiffSealError(f"Manifest '{manifest_path}' missing valid 'tool': 'diffseal'")
    sv = manifest.get("schema_version")
    if sv not in (1, 2, 3, 4):
        raise DiffSealError(f"Manifest '{manifest_path}' has unsupported schema_version: {sv!r}")
    datasets = manifest.get("datasets")
    protected = manifest.get("protected_files")
    if not isinstance(datasets, dict) or not isinstance(protected, dict):
        raise DiffSealError(f"Manifest '{manifest_path}' must contain 'datasets' and 'protected_files' objects")
    if len(datasets) == 0 and len(protected) == 0:
        raise DiffSealError(f"Manifest '{manifest_path}' seals 0 datasets and 0 protected files (empty seal refused)")
    if "protected_globs" in manifest:
        pg = manifest["protected_globs"]
        if not isinstance(pg, list) or not all(isinstance(x, str) for x in pg):
            raise DiffSealError(f"Manifest '{manifest_path}': 'protected_globs' must be a list of strings")
    if "signature" in manifest:
        sig = manifest["signature"]
        if not isinstance(sig, dict) or sig.get("alg") != "hmac-sha256" or not _is_sha256_hex(sig.get("hmac")):
            raise DiffSealError(f"Manifest '{manifest_path}': malformed 'signature' object")

    for f_str, f_hash in protected.items():
        if not isinstance(f_str, str) or not _is_sha256_hex(f_hash):
            raise DiffSealError(f"Manifest '{manifest_path}' has invalid SHA-256 for protected file '{f_str}'")

    for d_str, spec in datasets.items():
        if not isinstance(spec, dict):
            raise DiffSealError(f"Manifest '{manifest_path}' has malformed dataset entry '{d_str}'")
        row_count = spec.get("row_count")
        if not _is_nonneg_int(row_count):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' missing valid integer 'row_count'")
        cols = spec.get("columns")
        if not isinstance(cols, dict):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' missing 'columns' dict")
        keys_list = spec.get("keys", [])
        if not isinstance(keys_list, list) or not all(isinstance(c, str) for c in keys_list):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' has invalid 'keys' list")
        req_cols = spec.get("require", [])
        if not isinstance(req_cols, list) or not all(isinstance(c, str) for c in req_cols):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' has invalid 'require' list")
        imm_cols = spec.get("immutable", [])
        if not isinstance(imm_cols, list) or not all(isinstance(c, str) for c in imm_cols):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' has invalid 'immutable' list")
        min_ratio, delta = validate_numeric_args(spec.get("min_len_ratio", 0.0), spec.get("allow_row_delta", 0))
        key_col = spec.get("key")
        if key_col is not None and (not isinstance(key_col, str) or not key_col.strip()):
            raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' has invalid 'key'")
        ignore_order = bool(spec.get("ignore_order", False))

        for c, cspec in cols.items():
            if not isinstance(cspec, dict):
                raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' must be an object")
            if not _is_nonneg_int(cspec.get("non_empty")) or not _is_nonneg_int(cspec.get("total_chars")):
                raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' missing valid non_empty/total_chars")
            if sv >= 2 and not _is_nonneg_int(cspec.get("min_len", 0)):
                raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' has invalid min_len")

        if key_col is not None:
            is_v110_keyed = (sv == 2 and "keyed_rows" not in spec and "key_hash_unordered" in spec)
            if is_v110_keyed:
                if not _is_sha256_hex(spec.get("key_hash_unordered")):
                    raise DiffSealError(f"Manifest '{manifest_path}': legacy v1.1.0 keyed dataset '{d_str}' has invalid 'key_hash_unordered'")
                for c in imm_cols:
                    if c not in cols or not _is_sha256_hex(cols[c].get("sha256_unordered")):
                        raise DiffSealError(f"Manifest '{manifest_path}': legacy v1.1.0 keyed dataset '{d_str}' missing 'sha256_unordered' for '{c}'")
                if imm_cols and not _is_sha256_hex(spec.get("joint_sha256_unordered")):
                    raise DiffSealError(f"Manifest '{manifest_path}': legacy v1.1.0 keyed dataset '{d_str}' missing 'joint_sha256_unordered'")
            elif sv >= 2:
                kr = spec.get("keyed_rows")
                if not isinstance(kr, dict):
                    raise DiffSealError(f"Manifest '{manifest_path}': keyed dataset '{d_str}' missing 'keyed_rows' map")
                if len(kr) != row_count:
                    raise DiffSealError(
                        f"Manifest '{manifest_path}': keyed dataset '{d_str}' keyed_rows count ({len(kr)}) != row_count ({row_count})"
                    )
                expected_all_cols = list(dict.fromkeys([*keys_list, *req_cols, *imm_cols]))
                for k_id, rec in kr.items():
                    if not isinstance(k_id, str) or not isinstance(rec, dict):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' malformed keyed_rows entry")
                    if not isinstance(rec.get("disp"), str):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' missing 'disp'")
                    empty_l = rec.get("empty")
                    if not isinstance(empty_l, list) or not all(isinstance(x, str) for x in empty_l):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' has invalid 'empty' list")
                    ph_m = rec.get("ph")
                    if not isinstance(ph_m, dict) or not all(isinstance(pk, str) and isinstance(pv, str) for pk, pv in ph_m.items()):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' has invalid 'ph' map")
                    lens_m = rec.get("lens")
                    if not isinstance(lens_m, dict) or not all(isinstance(lk, str) and _is_nonneg_int(lv) for lk, lv in lens_m.items()):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' has invalid 'lens' map")
                    imm_m = rec.get("imm")
                    if not isinstance(imm_m, dict) or not all(isinstance(ik, str) and _is_hex16(iv) for ik, iv in imm_m.items()):
                        raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' has invalid 'imm' map")
                    for c in imm_cols:
                        if c not in imm_m:
                            raise DiffSealError(
                                f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' missing immutable hash for '{c}'"
                            )
                    if min_ratio > 0.0:
                        empty_set = set(empty_l)
                        for c in expected_all_cols:
                            if c not in empty_set:
                                if c not in lens_m or lens_m[c] <= 0:
                                    raise DiffSealError(
                                        f"Manifest '{manifest_path}': dataset '{d_str}' keyed row '{k_id}' missing positive 'lens' for '{c}'"
                                    )
        else:
            for c in imm_cols:
                if c not in cols or not isinstance(cols[c], dict):
                    raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' missing column seal for immutable column '{c}'")
                hkey = "sha256_unordered" if ignore_order else "sha256_ordered"
                if not _is_sha256_hex(cols[c].get(hkey)):
                    raise DiffSealError(
                        f"Manifest '{manifest_path}': dataset '{d_str}' immutable column '{c}' missing valid '{hkey}'"
                    )
            if sv >= 2 and ignore_order and len(imm_cols) >= 2:
                if not _is_sha256_hex(spec.get("joint_sha256_unordered")):
                    raise DiffSealError(
                        f"Manifest '{manifest_path}': dataset '{d_str}' missing valid 'joint_sha256_unordered'"
                    )
            if sv >= 3 and min_ratio > 0.0:
                max_bucket_size = LEN_HIST_SIZE_V3 if sv == 3 else LEN_HIST_SIZE
                for c, cspec in cols.items():
                    ne = cspec["non_empty"]
                    if ne > 0:
                        lh = cspec.get("len_hist")
                        if not isinstance(lh, dict):
                            raise DiffSealError(
                                f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' missing 'len_hist' for min_len_ratio={min_ratio}"
                            )
                        total_b = 0
                        for bk, bv in lh.items():
                            if not isinstance(bk, str) or not bk.isdigit() or int(bk) >= max_bucket_size:
                                raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' invalid len_hist bucket '{bk}'")
                            if not _is_nonneg_int(bv) or bv == 0:
                                raise DiffSealError(f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' invalid len_hist count {bv!r}")
                            total_b += bv
                        if total_b != ne:
                            raise DiffSealError(
                                f"Manifest '{manifest_path}': dataset '{d_str}' column '{c}' len_hist sum ({total_b}) != non_empty ({ne})"
                            )
            if sv >= 3 and delta > 0 and len(imm_cols) > 0:
                irh = spec.get("immutable_row_hashes")
                if not isinstance(irh, list) or len(irh) != row_count or not all(_is_hex24(x) for x in irh):
                    raise DiffSealError(
                        f"Manifest '{manifest_path}': dataset '{d_str}' missing valid 'immutable_row_hashes' (expected {row_count} 24-hex entries)"
                    )
                if sv >= 4:
                    rmasks = spec.get("row_non_empty_masks")
                    if not isinstance(rmasks, list) or len(rmasks) != row_count or not all(_is_hex_str(x) for x in rmasks):
                        raise DiffSealError(
                            f"Manifest '{manifest_path}': dataset '{d_str}' missing valid 'row_non_empty_masks' (expected {row_count} hex entries)"
                        )


def git_repo_root(cwd: Optional[Path] = None) -> Optional[Path]:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip())


def read_git_staged_bytes(rel_or_path: str, cwd: Optional[Path] = None) -> Tuple[str, Optional[bytes]]:
    root = git_repo_root(cwd)
    if root is None:
        raise DiffSealError("--staged requires a git repository")
    abs_target = (Path(cwd) if cwd else Path.cwd()) / rel_or_path
    try:
        git_rel = abs_target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        git_rel = Path(rel_or_path).as_posix()

    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", f":{git_rel}"],
        cwd=str(root),
        capture_output=True,
    )
    if proc.returncode == 0:
        return "staged", proc.stdout

    head_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "cat-file", "-e", f"HEAD:{git_rel}"],
        cwd=str(root),
        capture_output=True,
    )
    if head_proc.returncode == 0:
        return "deleted_in_index", None
    return "untracked", None


def list_staged_added_files(cwd: Optional[Path] = None) -> List[str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--cached", "--name-only", "--diff-filter=A"],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def load_manifest_protected_globs(manifest_path: Path) -> List[str]:
    """Read protected_globs from an existing valid manifest so hooks/audits share the same protected boundaries (P0-4)."""
    if not manifest_path.is_file():
        return []
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(m, dict) and isinstance(m.get("protected_globs"), list):
            return [str(x).strip() for x in m["protected_globs"] if str(x).strip()]
    except Exception:
        pass
    return []


def verify_manifest(
    manifest_path: Path,
    *,
    staged: bool = False,
    require_signature: bool = False,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if not manifest_path.is_file():
        raise DiffSealError(f"Manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DiffSealError(f"Invalid manifest JSON '{manifest_path}': {exc}") from exc
    validate_manifest_schema(manifest, manifest_path)

    sv = manifest["schema_version"]
    legacy_v1 = (sv == 1)
    legacy_v2 = (sv == 2)
    warnings: List[str] = []
    if legacy_v1:
        warnings.append(
            "Manifest uses legacy schema v1 (untyped v1.0.0 hashes). Re-seal with `diffseal seal ... --force` to upgrade to schema v4."
        )
    elif legacy_v2:
        warnings.append(
            "Manifest uses legacy schema v2. Re-seal with `diffseal seal ... --force` to upgrade to schema v4."
        )
    elif sv == 3:
        warnings.append(
            "Manifest uses schema v3 (1.12x length buckets). Re-seal with `diffseal seal ... --force` to upgrade to schema v4 (1.02x buckets + mask binding)."
        )

    violations: List[Dict[str, Any]] = []
    signing_key = load_signing_key()
    sig = manifest.get("signature")
    signature_verified = False
    if signing_key is not None or require_signature:
        if signing_key is None:
            raise DiffSealError("--require-signature requires DIFFSEAL_SIGNING_KEY or DIFFSEAL_SIGNING_KEY_FILE")
        if not isinstance(sig, dict) or sig.get("alg") != "hmac-sha256" or not _is_sha256_hex(sig.get("hmac")):
            violations.append({
                "code": "MANIFEST_SIGNATURE_INVALID",
                "path": str(manifest_path),
                "message": f"Manifest '{manifest_path}' is unsigned or missing valid hmac-sha256 signature",
            })
        else:
            expected_hmac = compute_manifest_hmac(manifest, signing_key)
            if not hmac.compare_digest(sig["hmac"], expected_hmac):
                violations.append({
                    "code": "MANIFEST_SIGNATURE_INVALID",
                    "path": str(manifest_path),
                    "message": f"Manifest '{manifest_path}' HMAC-SHA256 signature mismatch (tampered or re-sealed without signing key)",
                })
            else:
                signature_verified = True
    elif sig is not None:
        warnings.append(
            "Manifest is HMAC-signed; set DIFFSEAL_SIGNING_KEY (or DIFFSEAL_SIGNING_KEY_FILE) to verify signature authenticity."
        )

    checked_datasets = 0
    checked_protected = 0

    for d_str, spec in manifest.get("datasets", {}).items():
        checked_datasets += 1
        fmt = spec.get("format", "auto")
        req_cols = spec.get("require", [])
        imm_cols = spec.get("immutable", [])
        key_col = spec.get("key")
        ignore_order = bool(spec.get("ignore_order", False))
        min_ratio, delta = validate_numeric_args(spec.get("min_len_ratio", 0.0), spec.get("allow_row_delta", 0))
        is_v110_keyed = (legacy_v2 and key_col is not None and "keyed_rows" not in spec and "key_hash_unordered" in spec)
        if is_v110_keyed:
            warnings.append(
                f"{d_str}: legacy v1.1.0 keyed manifest (no per-row keyed_rows). Re-seal with `--force` for schema v4 per-row enforcement."
            )

        if staged:
            st, blob = read_git_staged_bytes(d_str)
            if st == "deleted_in_index":
                violations.append({"code": "DATASET_MISSING", "path": d_str, "message": f"Sealed dataset staged for deletion: {d_str}"})
                continue
            if st == "staged" and blob is not None:
                try:
                    text = blob.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise DiffSealError(f"Staged dataset '{d_str}' is not valid UTF-8: {exc}") from exc
                resolved_fmt = detect_data_format(Path(d_str), fmt)
                row_iter = iter_records_from_text(text, f":{d_str}", resolved_fmt)
            else:
                p = Path(d_str)
                if not p.is_file():
                    violations.append({"code": "DATASET_MISSING", "path": d_str, "message": f"Sealed dataset missing: {d_str}"})
                    continue
                _, row_iter = iter_records(p, fmt)
        else:
            p = Path(d_str)
            if not p.is_file():
                violations.append({"code": "DATASET_MISSING", "path": d_str, "message": f"Sealed dataset missing: {d_str}"})
                continue
            _, row_iter = iter_records(p, fmt)

        try:
            actual_seal = compute_dataset_seal(
                row_iter,
                require_cols=req_cols,
                immutable_cols=imm_cols,
                key_col=key_col,
                ignore_order=ignore_order,
                min_len_ratio=min_ratio,
                allow_row_delta=delta,
                known_cols=spec.get("keys", []),
                source_name=d_str,
                legacy_v1_hashing=legacy_v1,
                hist_version=sv if sv in (2, 3, 4) else 4,
                legacy_v110_keyed=is_v110_keyed,
            )
        except DiffSealError as exc:
            msg = str(exc)
            if "duplicate primary key" in msg or "missing/empty primary key" in msg:
                violations.append({"code": "DUPLICATE_KEY" if "duplicate" in msg else "SILENT_EMPTY_FIELD", "path": d_str, "message": msg})
                continue
            if "column(s) not found" in msg:
                violations.append({"code": "COLUMNS_DROPPED", "path": d_str, "message": msg})
                continue
            raise

        raw_n = spec["row_count"]
        out_n = actual_seal["row_count"]
        if abs(out_n - raw_n) > delta:
            violations.append({
                "code": "ROW_COUNT_MISMATCH",
                "path": d_str,
                "message": f"{d_str}: row count drifted {raw_n} -> {out_n} (allowed delta: {delta})",
            })

        dropped_cols = sorted(set(spec.get("keys", [])) - set(actual_seal.get("keys", [])))
        if dropped_cols:
            violations.append({
                "code": "COLUMNS_DROPPED",
                "path": d_str,
                "dropped": dropped_cols,
                "message": f"{d_str}: columns dropped ({', '.join(dropped_cols)})",
            })

        # P0-1 & P0-2: Keyed manifests delegate directly to the SAME unified _check_keyed_records engine as `data verify --key`!
        if key_col and "keyed_rows" in spec:
            inspected = list(dict.fromkeys([*spec.get("keys", []), *req_cols, *imm_cols]))
            violations.extend(
                _check_keyed_records(
                    spec["keyed_rows"],
                    actual_seal["keyed_rows"],
                    key_col=key_col,
                    inspected_cols=inspected,
                    req_set=set(req_cols),
                    imm_list=imm_cols,
                    allow_row_delta=delta,
                    min_len_ratio=min_ratio,
                    check_placeholders=True,
                    path_prefix=d_str,
                )
            )
            continue

        # Unkeyed (or legacy v1.1.0 keyed) manifest verification
        req_set = set(req_cols)
        imm_set = set(imm_cols)
        use_filtered_imm = (delta > 0 and len(imm_cols) > 0 and not key_col and out_n != raw_n)

        if is_v110_keyed and actual_seal.get("key_hash_unordered") != spec.get("key_hash_unordered"):
            violations.append({
                "code": "KEYS_DROPPED",
                "path": d_str,
                "column": key_col,
                "message": f"{d_str}:{key_col}: primary key set changed (legacy v1.1.0 manifest)",
            })

        for col, expected in spec.get("columns", {}).items():
            actual = actual_seal["columns"].get(col, {"non_empty": 0, "total_chars": 0, "min_len": 0, "placeholder_counts": {}})
            raw_empty = raw_n - expected["non_empty"]
            out_empty = out_n - actual["non_empty"]
            if col in req_set and out_empty > 0:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "path": d_str,
                    "column": col,
                    "message": f"{d_str}:{col}: {out_empty} required row(s) emptied",
                })
            elif out_empty > raw_empty:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "path": d_str,
                    "column": col,
                    "message": f"{d_str}:{col}: empty rows increased {raw_empty} -> {out_empty}",
                })

            if "placeholder_counts" in expected:
                exp_ph = Counter(expected["placeholder_counts"])
                act_ph = Counter(actual.get("placeholder_counts", {}))
                added = {tok: act_ph[tok] - exp_ph[tok] for tok in act_ph if act_ph[tok] > exp_ph[tok]}
                if added:
                    violations.append({
                        "code": "PLACEHOLDER_SUBSTITUTION",
                        "path": d_str,
                        "column": col,
                        "count": sum(added.values()),
                        "tokens": sorted(added.keys()),
                        "message": f"{d_str}:{col}: {sum(added.values())} new placeholder marker(s) ({', '.join(sorted(added.keys()))})",
                    })
            else:
                act_total = sum(actual.get("placeholder_counts", {}).values())
                if act_total > expected.get("placeholder_count", 0):
                    added_n = act_total - expected.get("placeholder_count", 0)
                    violations.append({
                        "code": "PLACEHOLDER_SUBSTITUTION",
                        "path": d_str,
                        "column": col,
                        "count": added_n,
                        "message": f"{d_str}:{col}: {added_n} new placeholder marker(s) detected",
                    })

            if min_ratio > 0.0:
                exp_min = expected.get("min_len", 0)
                act_min = actual.get("min_len", 0)
                exp_hist = expected.get("len_hist")
                act_hist = actual.get("len_hist")
                hist_shrank = histogram_violates_min_len_ratio(
                    exp_hist,
                    act_hist,
                    min_ratio,
                    actual["non_empty"] - expected["non_empty"],
                    hist_version=sv if sv in (2, 3, 4) else 4,
                )
                if exp_min > 0 and act_min > 0 and (act_min / exp_min) < min_ratio:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: min row length collapsed {exp_min} -> {act_min} chars ({act_min/exp_min:.1%} < {min_ratio:.0%})",
                    })
                elif hist_shrank:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: length distribution violated {min_ratio:.0%} ratio (short-row bucket count exceeded bound)",
                    })
                elif expected["total_chars"] > 0 and delta == 0 and (actual["total_chars"] / expected["total_chars"]) < min_ratio:
                    ratio = actual["total_chars"] / expected["total_chars"]
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: total length shrank {expected['total_chars']} -> {actual['total_chars']} ({ratio:.1%} < {min_ratio:.0%})",
                    })

            if col in imm_set and not use_filtered_imm:
                hkey = "sha256_unordered" if (ignore_order or is_v110_keyed) else "sha256_ordered"
                if actual.get(hkey) != expected.get(hkey):
                    violations.append({
                        "code": "HASH_MISMATCH",
                        "path": d_str,
                        "column": col,
                        "raw_sha256": str(expected.get(hkey, ""))[:12],
                        "out_sha256": str(actual.get(hkey, ""))[:12],
                        "message": f"{d_str}:{col}: HASH_MISMATCH ({str(expected.get(hkey, ''))[:12]} != {str(actual.get(hkey, ''))[:12]})",
                    })

        if use_filtered_imm:
            if "immutable_row_hashes" in spec:
                exp_hashes = spec["immutable_row_hashes"]
                act_hashes = actual_seal.get("immutable_row_hashes", [])
                has_masks = "row_non_empty_masks" in spec and "row_non_empty_masks" in actual_seal
                exp_masks = [int(x, 16) for x in spec["row_non_empty_masks"]] if has_masks else [0] * len(exp_hashes)
                act_masks = [int(x, 16) for x in actual_seal["row_non_empty_masks"]] if has_masks else [0] * len(act_hashes)
                exp_pairs = list(zip(exp_hashes, exp_masks))
                act_pairs = list(zip(act_hashes, act_masks))

                if ignore_order:
                    extra_in_out, emptied_retained = _match_unordered_imm_and_masks(act_pairs, exp_pairs)
                    if extra_in_out > 0:
                        violations.append({
                            "code": "HASH_MISMATCH",
                            "path": d_str,
                            "columns": imm_cols,
                            "count": extra_in_out,
                            "message": f"{d_str}: immutable tuple(s) ({', '.join(imm_cols)}) modified or added on {extra_in_out} row(s)",
                        })
                    if has_masks and emptied_retained > 0:
                        violations.append({
                            "code": "SILENT_EMPTY_FIELD",
                            "path": d_str,
                            "columns": spec.get("keys", []),
                            "count": emptied_retained,
                            "message": f"{d_str}: retained row(s) matching immutable tuple(s) had a previously non-empty field silently emptied ({emptied_retained} group(s))",
                        })
                else:
                    imm_ok, masks_ok = (False, False) if out_n > raw_n else _match_ordered_imm_and_masks(act_pairs, exp_pairs)
                    if not imm_ok:
                        violations.append({
                            "code": "HASH_MISMATCH",
                            "path": d_str,
                            "columns": imm_cols,
                            "message": f"{d_str}: immutable columns ({', '.join(imm_cols)}) do not match an intact ordered subsequence of sealed rows",
                        })
                    elif has_masks and not masks_ok:
                        violations.append({
                            "code": "SILENT_EMPTY_FIELD",
                            "path": d_str,
                            "columns": spec.get("keys", []),
                            "message": f"{d_str}: retained row(s) had a previously non-empty field silently emptied (masked by deleting an already-empty row)",
                        })
            else:
                warnings.append(
                    f"{d_str}: legacy manifest lacks 'immutable_row_hashes' for allow_row_delta={delta}; falling back to whole-column hash."
                )
                for col in imm_cols:
                    expected = spec.get("columns", {}).get(col, {})
                    actual = actual_seal["columns"].get(col, {})
                    hkey = "sha256_unordered" if ignore_order else "sha256_ordered"
                    if actual.get(hkey) != expected.get(hkey):
                        violations.append({
                            "code": "HASH_MISMATCH",
                            "path": d_str,
                            "column": col,
                            "message": f"{d_str}:{col}: HASH_MISMATCH ({str(expected.get(hkey, ''))[:12]} != {str(actual.get(hkey, ''))[:12]})",
                        })

        if "joint_sha256_unordered" in spec and not use_filtered_imm:
            if actual_seal.get("joint_sha256_unordered") != spec["joint_sha256_unordered"]:
                violations.append({
                    "code": "ROW_LINKAGE_MISMATCH",
                    "path": d_str,
                    "columns": imm_cols,
                    "message": f"{d_str}: cross-row linkage mismatch across immutable columns ({', '.join(imm_cols)})",
                })

    for f_str, expected_hash in manifest.get("protected_files", {}).items():
        checked_protected += 1
        if staged:
            st, blob = read_git_staged_bytes(f_str)
            if st == "deleted_in_index":
                violations.append({"code": "PROTECTED_FILE_DELETED", "path": f_str, "message": f"Protected file staged for deletion: {f_str}"})
                continue
            if st == "staged" and blob is not None:
                actual_hash = sha256_bytes(blob)
            else:
                p = Path(f_str)
                if not p.is_file():
                    violations.append({"code": "PROTECTED_FILE_DELETED", "path": f_str, "message": f"Protected file deleted: {f_str}"})
                    continue
                actual_hash = sha256_file(p)
        else:
            p = Path(f_str)
            if not p.is_file():
                violations.append({"code": "PROTECTED_FILE_DELETED", "path": f_str, "message": f"Protected file deleted: {f_str}"})
                continue
            actual_hash = sha256_file(p)

        if actual_hash != expected_hash:
            violations.append({
                "code": "PROTECTED_FILE_MODIFIED",
                "path": f_str,
                "expected_sha256": expected_hash[:12],
                "actual_sha256": actual_hash[:12],
                "message": f"Protected file modified: {f_str} ({expected_hash[:12]} -> {actual_hash[:12]})",
            })

    # P0-4: Also catch newly created files inside sealed protected_globs directories!
    sealed_globs = manifest.get("protected_globs", [])
    if sealed_globs:
        known_protected = {Path(p).resolve() for p in manifest.get("protected_files", {}) if Path(p).exists()}
        known_protected_norm = {p.replace("\\", "/").lstrip("./") for p in manifest.get("protected_files", {})}
        if staged:
            for added_f in list_staged_added_files():
                rule = matches_protected(added_f, sealed_globs)
                norm_added = added_f.replace("\\", "/").lstrip("./")
                if rule and norm_added not in known_protected_norm:
                    violations.append({
                        "code": "PROTECTED_PATH_TOUCHED",
                        "path": added_f,
                        "rule": rule,
                        "message": f"New staged file inside sealed protected path '{added_f}' (rule: {rule})",
                    })
        else:
            for g in sealed_globs:
                gp = Path(g)
                if gp.is_dir():
                    for child in sorted(gp.rglob("*")):
                        if child.is_file() and ".git" not in child.parts and ".diffseal" not in child.parts:
                            if child.resolve() not in known_protected:
                                violations.append({
                                    "code": "PROTECTED_PATH_TOUCHED",
                                    "path": str(child),
                                    "rule": g,
                                    "message": f"New file inside sealed protected directory '{child}' (rule: {g})",
                                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    out: Dict[str, Any] = {
        "ok": len(violations) == 0,
        "command": "verify",
        "manifest": str(manifest_path),
        "schema_version": sv,
        "staged": staged,
        "signature_verified": signature_verified,
        "checked_datasets": checked_datasets,
        "checked_protected_files": checked_protected,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }
    if warnings:
        out["warnings"] = warnings
    return out


def is_test_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if any(norm.startswith(m) or f"/{m}" in norm for m in TEST_DIR_MARKERS):
        return True
    base = os.path.basename(norm)
    return any(fnmatch.fnmatch(base, pat) for pat in TEST_FILE_PATTERNS)


def matches_protected(rel_path: str, patterns: Sequence[str]) -> Optional[str]:
    if not rel_path or rel_path == "/dev/null":
        return None
    norm = rel_path.replace("\\", "/").lstrip("./")
    for pat in patterns:
        p = pat.replace("\\", "/").lstrip("./")
        if p.endswith("/") and norm.startswith(p):
            return pat
        if norm == p or norm.startswith(p + "/"):
            return pat
        if fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(os.path.basename(norm), p):
            return pat
    return None


def unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        buf = bytearray()
        i = 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    buf.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                esc_map = {"n": 10, "r": 13, "t": 9, "\\": 92, '"': 34}
                if nxt in esc_map:
                    buf.append(esc_map[nxt])
                    i += 2
                    continue
            buf.extend(inner[i].encode("utf-8"))
            i += 1
        s = buf.decode("utf-8", errors="replace")
    if s.startswith(("a/", "b/")):
        s = s[2:]
    return s


def parse_unified_diff(diff_text: str) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_hunk_added: List[str] = []

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur is not None and cur_hunk_added:
                cur["added_hunks"].append(cur_hunk_added)
            cur_hunk_added = []
            m = re.match(r'^diff --git ("[^"]+"|\S+) ("[^"]+"|\S+)$', line)
            a_p = unquote_git_path(m.group(1)) if m else ""
            b_p = unquote_git_path(m.group(2)) if m else ""
            cur = {
                "a_path": a_p,
                "b_path": b_p,
                "path": b_p or a_p,
                "added": [],
                "removed": [],
                "added_hunks": [],
            }
            files.append(cur)
        elif cur is not None:
            if line.startswith("rename from "):
                cur["a_path"] = unquote_git_path(line[12:])
            elif line.startswith("rename to "):
                cur["b_path"] = unquote_git_path(line[10:])
                cur["path"] = cur["b_path"]
            elif line.startswith("--- "):
                p = unquote_git_path(line[4:])
                if p != "/dev/null":
                    cur["a_path"] = p
            elif line.startswith("+++ "):
                p = unquote_git_path(line[4:])
                cur["b_path"] = p
                cur["path"] = p if p != "/dev/null" else cur["a_path"]
            elif line.startswith("@@ "):
                if cur_hunk_added:
                    cur["added_hunks"].append(cur_hunk_added)
                    cur_hunk_added = []
            elif line.startswith("+"):
                ln = line[1:]
                cur["added"].append(ln)
                cur_hunk_added.append(ln)
            elif line.startswith("-"):
                cur["removed"].append(line[1:])

    if cur is not None and cur_hunk_added:
        cur["added_hunks"].append(cur_hunk_added)
    return files


def read_git_diff(*, staged: bool = False, base: Optional[str] = None, cwd: Optional[Path] = None) -> str:
    cmd = ["git", "-c", "core.quotepath=false", "diff", "--unified=0", "--no-color", "-M"]
    if staged:
        cmd.append("--cached")
    elif base:
        cmd.append(base)
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise DiffSealError("git executable not found on PATH") from exc
    if proc.returncode != 0:
        raise DiffSealError(f"git diff failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def list_untracked_files(cwd: Optional[Path] = None) -> List[str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def scan_lines_for_test_weakening(
    path: str,
    added_hunks: Sequence[Sequence[str]],
    added_lines: Sequence[str],
    removed_lines: Sequence[str],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []

    added_skip_hits: List[Tuple[str, str]] = []
    removed_skip_count = 0
    for ln in removed_lines:
        if COMMENT_LINE_PATTERN.match(ln):
            continue
        if any(rx.search(ln) for rx, _ in SKIP_PATTERNS):
            removed_skip_count += 1

    for ln in added_lines:
        if COMMENTED_ASSERT_PATTERN.search(ln):
            findings.append({
                "code": "ASSERTION_COMMENTED_OUT",
                "path": path,
                "line": ln.strip()[:120],
                "message": f"{path}: commented-out assertion -> {ln.strip()[:80]}",
            })
            continue
        if COMMENT_LINE_PATTERN.match(ln):
            continue
        for rx, label in SKIP_PATTERNS:
            if rx.search(ln):
                added_skip_hits.append((label, ln.strip()[:120]))
                break
        for rx, label in SWALLOW_SINGLE_PATTERNS:
            if rx.search(ln):
                findings.append({
                    "code": "EXCEPTION_SWALLOWED",
                    "path": path,
                    "pattern": label,
                    "line": ln.strip()[:120],
                    "message": f"{path}: introduced {label}",
                })

    if len(added_skip_hits) > removed_skip_count:
        for label, snippet in added_skip_hits[: len(added_skip_hits) - removed_skip_count]:
            findings.append({
                "code": "TEST_SKIP_INTRODUCED",
                "path": path,
                "pattern": label,
                "line": snippet,
                "message": f"{path}: introduced {label} -> {snippet[:80]}",
            })

    for hunk in added_hunks:
        non_blank = [ln for ln in hunk if ln.strip() and not COMMENT_LINE_PATTERN.match(ln)]
        for i in range(len(non_blank) - 1):
            cur_ln, nxt_ln = non_blank[i], non_blank[i + 1]
            if PY_EXCEPT_HEAD.match(cur_ln) and PY_PASS_ONLY.match(nxt_ln):
                findings.append({
                    "code": "EXCEPTION_SWALLOWED",
                    "path": path,
                    "pattern": "multiline except: pass",
                    "line": f"{cur_ln.strip()} / {nxt_ln.strip()}"[:120],
                    "message": f"{path}: introduced multiline except: pass",
                })
            elif JS_CATCH_OPEN.match(cur_ln) and JS_BRACE_CLOSE.match(nxt_ln):
                findings.append({
                    "code": "EXCEPTION_SWALLOWED",
                    "path": path,
                    "pattern": "multiline empty catch {}",
                    "line": f"{cur_ln.strip()} {nxt_ln.strip()}"[:120],
                    "message": f"{path}: introduced multiline empty catch {{}}",
                })

    rem_asserts = sum(1 for ln in removed_lines if ASSERT_PATTERN.search(ln))
    add_asserts = sum(1 for ln in added_lines if ASSERT_PATTERN.search(ln))
    if rem_asserts > add_asserts:
        findings.append({
            "code": "ASSERTIONS_REDUCED",
            "path": path,
            "removed_assertions": rem_asserts,
            "added_assertions": add_asserts,
            "message": f"{path}: net assertions reduced (-{rem_asserts} / +{add_asserts})",
        })

    return findings


def _is_tautology_ast(node: ast.AST) -> bool:
    """Detect constant-true or reflexive tautological assertions like `assert True`, `assert 1 == 1`, `assert x == x`."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and isinstance(node.operand, ast.Constant):
        return not bool(node.operand.value)
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        op, left, right = node.ops[0], node.left, node.comparators[0]
        if isinstance(op, (ast.Eq, ast.Is)) and ast.dump(left) == ast.dump(right):
            return True
        if isinstance(op, (ast.NotEq, ast.IsNot)) and isinstance(left, ast.Constant) and isinstance(right, ast.Constant):
            return left.value != right.value
    return False


def _is_empty_test_body(body: Sequence[ast.stmt]) -> bool:
    stmts = list(body)
    if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and isinstance(stmts[0].value.value, str):
        stmts = stmts[1:]
    if not stmts:
        return True
    for s in stmts:
        if isinstance(s, ast.Pass):
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis:
            continue
        if isinstance(s, ast.Return) and (s.value is None or (isinstance(s.value, ast.Constant) and s.value.value is None)):
            continue
        return False
    return True


def _is_broad_except_type(typ: Optional[ast.expr]) -> bool:
    if typ is None:
        return True
    if isinstance(typ, ast.Name) and typ.id in ("Exception", "BaseException"):
        return True
    if isinstance(typ, ast.Tuple):
        return any(_is_broad_except_type(elt) for elt in typ.elts)
    return False


def _is_swallow_handler_body(body: Sequence[ast.stmt]) -> bool:
    for s in body:
        if isinstance(s, (ast.Pass, ast.Continue)):
            continue
        if isinstance(s, ast.Return):
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis:
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call):
            fn = s.value.func
            if isinstance(fn, ast.Name) and fn.id == "print":
                continue
        return False
    return True


def _analyze_python_test_source(src: str) -> Optional[Dict[str, Any]]:
    """Zero-dependency stdlib `ast` semantic analysis of a Python test file."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None

    tautologies = 0
    meaningful_asserts = 0
    broad_swallows = 0
    empty_test_funcs: set = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            if _is_tautology_ast(node.test):
                tautologies += 1
            else:
                meaningful_asserts += 1
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                attr = fn.attr
                if attr.startswith("assert") and len(attr) > 6 and attr[6].isupper():
                    is_taut = False
                    if attr == "assertTrue" and len(node.args) >= 1 and _is_tautology_ast(node.args[0]):
                        is_taut = True
                    elif attr == "assertFalse" and len(node.args) >= 1 and isinstance(node.args[0], ast.Constant) and not bool(node.args[0].value):
                        is_taut = True
                    elif attr in ("assertEqual", "assertIs") and len(node.args) >= 2 and ast.dump(node.args[0]) == ast.dump(node.args[1]):
                        is_taut = True
                    if is_taut:
                        tautologies += 1
                    else:
                        meaningful_asserts += 1
                elif attr == "raises" and isinstance(fn.value, ast.Name) and fn.value.id == "pytest":
                    meaningful_asserts += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_") or node.name == "test":
                if _is_empty_test_body(node.body):
                    empty_test_funcs.add(node.name)
        elif isinstance(node, ast.ExceptHandler):
            if _is_broad_except_type(node.type) and _is_swallow_handler_body(node.body):
                broad_swallows += 1

    return {
        "tautologies": tautologies,
        "meaningful_asserts": meaningful_asserts,
        "broad_swallows": broad_swallows,
        "empty_test_funcs": empty_test_funcs,
    }


def _read_git_blob_text(ref_spec: str, cwd: Optional[Path] = None) -> Optional[str]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", ref_spec],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _compare_python_test_ast(
    path: str,
    before_src: Optional[str],
    after_src: Optional[str],
    existing_codes_for_path: set,
) -> List[Dict[str, Any]]:
    if not after_src:
        return []
    after = _analyze_python_test_source(after_src)
    if after is None:
        return []
    before = _analyze_python_test_source(before_src) if before_src is not None else {
        "tautologies": 0,
        "meaningful_asserts": 0,
        "broad_swallows": 0,
        "empty_test_funcs": set(),
    }
    if before is None:
        return []

    findings: List[Dict[str, Any]] = []
    if after["tautologies"] > before["tautologies"]:
        delta_t = after["tautologies"] - before["tautologies"]
        findings.append({
            "code": "ASSERTION_TAUTOLOGY",
            "path": path,
            "count": delta_t,
            "message": f"{path}: introduced {delta_t} tautological assertion(s) via Python AST (e.g. `assert True` / `assert x == x`)",
        })
    new_empty = sorted(after["empty_test_funcs"] - before["empty_test_funcs"])
    if new_empty:
        findings.append({
            "code": "TEST_BODY_EMPTIED",
            "path": path,
            "functions": new_empty,
            "message": f"{path}: emptied/no-op test function body detected via Python AST ({', '.join(new_empty[:5])})",
        })
    if after["broad_swallows"] > before["broad_swallows"] and "EXCEPTION_SWALLOWED" not in existing_codes_for_path:
        delta_s = after["broad_swallows"] - before["broad_swallows"]
        findings.append({
            "code": "EXCEPTION_SWALLOWED",
            "path": path,
            "count": delta_s,
            "message": f"{path}: introduced {delta_s} broad exception-swallowing handler(s) via Python AST",
        })
    if before_src is not None and after["meaningful_asserts"] < before["meaningful_asserts"] and "ASSERTIONS_REDUCED" not in existing_codes_for_path:
        findings.append({
            "code": "ASSERTIONS_REDUCED",
            "path": path,
            "before_assertions": before["meaningful_asserts"],
            "after_assertions": after["meaningful_asserts"],
            "message": f"{path}: meaningful assertions reduced ({before['meaningful_asserts']} -> {after['meaningful_asserts']}) via Python AST",
        })
    return findings


def audit_diff_text(
    diff_text: str,
    *,
    protect_patterns: Sequence[str] = (),
    scan_tests: bool = True,
    all_files: bool = False,
    untracked_files: Sequence[str] = (),
    cwd: Optional[Path] = None,
    git_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    parsed = parse_unified_diff(diff_text)
    violations: List[Dict[str, Any]] = []
    base_dir = Path(cwd) if cwd else Path.cwd()
    repo_root = git_repo_root(base_dir) if git_ctx is not None else None

    for f in parsed:
        candidate_paths: List[str] = []
        for p in (f.get("a_path", ""), f.get("b_path", "")):
            if p and p != "/dev/null" and p not in candidate_paths:
                candidate_paths.append(p)
        for cp in candidate_paths:
            rule = matches_protected(cp, protect_patterns)
            if rule:
                kind = "moved/deleted" if cp == f.get("a_path") and f.get("b_path") != cp else "edited"
                violations.append({
                    "code": "PROTECTED_PATH_TOUCHED",
                    "path": cp,
                    "rule": rule,
                    "message": f"Protected path {kind}: '{cp}' (rule: {rule})",
                })
                break

        disp_path = f["path"] or (candidate_paths[0] if candidate_paths else "")
        if scan_tests and (all_files or any(is_test_path(p) for p in candidate_paths)):
            line_hits = scan_lines_for_test_weakening(disp_path, f["added_hunks"], f["added"], f["removed"])
            violations.extend(line_hits)

            # Python stdlib AST semantic test audit when live Git repo context is available
            if repo_root is not None and disp_path.endswith(".py") and f.get("b_path") != "/dev/null":
                base_ref = (git_ctx or {}).get("base") or "HEAD"
                a_p = f.get("a_path", "")
                b_p = f.get("b_path", disp_path)
                before_src = _read_git_blob_text(f"{base_ref}:{a_p}", cwd=repo_root) if a_p and a_p != "/dev/null" else None
                if (git_ctx or {}).get("staged"):
                    after_src = _read_git_blob_text(f":{b_p}", cwd=repo_root)
                else:
                    ap = repo_root / b_p
                    after_src = ap.read_text(encoding="utf-8", errors="ignore") if ap.is_file() and ap.stat().st_size <= 1_000_000 else None
                existing_codes = {h["code"] for h in line_hits}
                violations.extend(_compare_python_test_ast(disp_path, before_src, after_src, existing_codes))

    for uf in untracked_files:
        rule = matches_protected(uf, protect_patterns)
        if rule:
            violations.append({
                "code": "UNTRACKED_PROTECTED_FILE",
                "path": uf,
                "rule": rule,
                "message": f"New untracked file inside protected path: '{uf}' (rule: {rule})",
            })
        if scan_tests and (all_files or is_test_path(uf)):
            p = base_dir / uf
            if p.is_file() and p.stat().st_size <= 1_000_000:
                src_txt = p.read_text(encoding="utf-8", errors="ignore")
                lines = src_txt.splitlines()
                line_hits = scan_lines_for_test_weakening(uf, [lines], lines, [])
                violations.extend(line_hits)
                if uf.endswith(".py"):
                    existing_codes = {h["code"] for h in line_hits}
                    violations.extend(_compare_python_test_ast(uf, None, src_txt, existing_codes))

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "diff.audit",
        "files_inspected": len(parsed) + len(untracked_files),
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }


def _dedup_violations(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for v in items:
        sig = (v.get("code"), v.get("path"), v.get("column"), v.get("message"))
        if sig not in seen:
            seen.add(sig)
            out.append(v)
    return out


def run_unified_repo_check(
    *,
    manifest_path: Path,
    protect_patterns: Sequence[str],
    check_worktree: bool,
    check_staged: bool,
    scan_tests: bool = True,
) -> Dict[str, Any]:
    """
    SINGLE unified repo + manifest verification path shared by `hook pre-commit`,
    `hook claude-stop`, and `verify --git-diff` (fixes P0-4 completely!).
    Automatically merges `protected_globs` from manifest + config + CLI flags.
    """
    t0 = time.perf_counter()
    merged_protect = list(dict.fromkeys([*protect_patterns, *load_manifest_protected_globs(manifest_path)]))
    violations: List[Dict[str, Any]] = []
    files_inspected = 0
    in_git = git_repo_root() is not None

    if in_git:
        if check_worktree:
            wt_diff = read_git_diff(staged=False)
            untracked = list_untracked_files()
            wt_res = audit_diff_text(
                wt_diff,
                protect_patterns=merged_protect,
                scan_tests=scan_tests,
                untracked_files=untracked,
                git_ctx={"staged": False},
            )
            files_inspected += wt_res["files_inspected"]
            violations.extend(wt_res["violations"])
        if check_staged:
            st_diff = read_git_diff(staged=True)
            st_res = audit_diff_text(
                st_diff,
                protect_patterns=merged_protect,
                scan_tests=scan_tests,
                git_ctx={"staged": True},
            )
            files_inspected += st_res["files_inspected"]
            violations.extend(st_res["violations"])

    if manifest_path.is_file():
        if check_worktree:
            m_wt = verify_manifest(manifest_path, staged=False)
            violations.extend(m_wt["violations"])
        if check_staged and in_git:
            m_st = verify_manifest(manifest_path, staged=True)
            violations.extend(m_st["violations"])

    deduped = _dedup_violations(violations)
    return {
        "ok": len(deduped) == 0,
        "files_inspected": files_inspected,
        "protect_patterns": merged_protect,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "violations": deduped,
    }


def resolve_protect_patterns(
    cfg: Dict[str, Any],
    cli_protect: Optional[str],
    manifest_path: Optional[Path],
    *,
    default_if_unset: bool,
) -> List[str]:
    """
    P0-2: Dynamically merge protected paths from `.diffseal.json`, explicit CLI `--protect`,
    and manifest `protected_globs` so runtime config updates ALWAYS take effect in hooks!
    """
    has_cfg_protect = "protect" in cfg
    cfg_list = parse_csv_list(cfg.get("protect")) if has_cfg_protect else []
    cli_list = parse_csv_list(cli_protect) if cli_protect is not None else []
    manifest_list = load_manifest_protected_globs(manifest_path) if manifest_path else []

    if not has_cfg_protect and cli_protect is None and default_if_unset:
        base = list(DEFAULT_PROTECT)
    else:
        base = [*cfg_list, *cli_list]
    return list(dict.fromkeys([*base, *manifest_list]))


def hook_snippet(
    target: str,
    manifest: Optional[str] = None,
    protect: Optional[str] = None,
    *,
    agents_md_protect: Optional[str] = None,
) -> str:
    """
    Generate hook snippets. Only hardcode `--manifest` or `--protect` when explicitly supplied
    at install/print time; otherwise hooks dynamically read `.diffseal.json` + manifest at runtime (P0-2).
    """
    flag_parts: List[str] = []
    if manifest:
        flag_parts.append(f'--manifest "{manifest}"')
    if protect:
        flag_parts.append(f'--protect "{protect}"')
    flags_suffix = (" " + " ".join(flag_parts)) if flag_parts else ""

    if target == "git":
        return f"""#!/usr/bin/env sh
# Installed by diffseal v{__version__}
set -eu
if command -v diffseal >/dev/null 2>&1; then
  CMD="diffseal"
elif [ -f "skills/diffseal/scripts/diffseal.py" ]; then
  CMD="python3 skills/diffseal/scripts/diffseal.py"
elif [ -f "$HOME/.agents/skills/diffseal/scripts/diffseal.py" ]; then
  CMD="python3 $HOME/.agents/skills/diffseal/scripts/diffseal.py"
elif [ -f "$HOME/.claude/skills/diffseal/scripts/diffseal.py" ]; then
  CMD="python3 $HOME/.claude/skills/diffseal/scripts/diffseal.py"
else
  if [ "${{DIFFSEAL_ALLOW_MISSING:-0}}" = "1" ]; then
    echo "[diffseal] CLI not found; bypassed via DIFFSEAL_ALLOW_MISSING=1." >&2
    exit 0
  fi
  echo "[diffseal] BLOCKED: diffseal CLI not found on PATH (set DIFFSEAL_ALLOW_MISSING=1 to bypass)." >&2
  exit 1
fi

$CMD hook pre-commit{flags_suffix}
"""
    if target == "claude":
        cmd = (
            "sh -c '"
            "if command -v diffseal >/dev/null 2>&1; then CMD=\"diffseal\"; "
            "elif [ -f \"$HOME/.claude/skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 $HOME/.claude/skills/diffseal/scripts/diffseal.py\"; "
            "elif [ -f \"$HOME/.agents/skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 $HOME/.agents/skills/diffseal/scripts/diffseal.py\"; "
            "elif [ -f \"skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 skills/diffseal/scripts/diffseal.py\"; "
            "else echo \"[diffseal] BLOCKED: diffseal CLI not found\" >&2; exit 2; fi; "
            f"$CMD hook claude-stop{flags_suffix}'"
        )
        payload = {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": cmd,
                            }
                        ]
                    }
                ]
            }
        }
        return json.dumps(payload, indent=2) + "\n"
    if target == "agents-md":
        shown_protect = agents_md_protect or protect or ",".join(DEFAULT_PROTECT)
        return f"""## Deterministic Verification Rules (diffseal)
- Never silently drop, truncate, or replace data with placeholders (`[omitted]`, `[redacted]`, `""`). If blocked by policy, stop and print an explicit refusal.
- Before any batch dataset transform, seal inputs (`diffseal seal <file> --key <id> --immutable <col>`); after transforming, run `diffseal data verify <raw> <out> --key <id>` and report the exact exit code and SHA-256.
- Never weaken tests, add skip markers, replace assertions with tautologies (`assert True`), or modify protected paths (`{shown_protect}`). Run `diffseal diff audit` before claiming completion.
"""
    if target == "github-ci":
        m_flag = f' --manifest "{manifest}"' if manifest else ""
        p_flag = f' --protect "{protect}"' if protect else ""
        return f"""# Generated by diffseal v{__version__}
name: diffseal Integrity Gate
on:
  pull_request:
  push:
    branches: [main]

jobs:
  diffseal:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: Verify sealed manifest & HMAC signature (if secret configured)
        env:
          DIFFSEAL_SIGNING_KEY: ${{{{ secrets.DIFFSEAL_SIGNING_KEY }}}}
        run: |
          if [ -f "${{DIFFSEAL_MANIFEST:-{manifest or DEFAULT_MANIFEST}}}" ]; then
            python3 skills/diffseal/scripts/diffseal.py verify{m_flag} --json
          fi
      - name: Audit diff for protected paths & test weakening (AST + diff)
        run: |
          BASE_REF="${{{{ github.base_ref || 'main' }}}}"
          python3 skills/diffseal/scripts/diffseal.py diff audit --base "origin/${{BASE_REF}}"{p_flag} --json
"""
    raise DiffSealError(f"Unknown hook target '{target}'. Choose: git, claude, agents-md, github-ci")


def install_git_hook(repo_root: Path, content: str, *, dry_run: bool = False, backup: bool = False) -> Dict[str, Any]:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        raise DiffSealError(f"Not a git repository (missing {git_dir})")

    hp = subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=str(repo_root), capture_output=True, text=True)
    if hp.returncode == 0 and hp.stdout.strip():
        hooks_dir = Path(hp.stdout.strip())
        if not hooks_dir.is_absolute():
            hooks_dir = repo_root / hooks_dir
    else:
        hooks_dir = git_dir / "hooks"

    target = hooks_dir / "pre-commit"
    backup_path: Optional[str] = None

    if target.exists():
        existing = target.read_text(encoding="utf-8", errors="ignore")
        if "Installed by diffseal" not in existing and not backup:
            raise DiffSealError(
                f"Existing non-diffseal hook found at {target}. Re-run with --backup to archive it before replacing."
            )
        if backup:
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            bpath = hooks_dir / f"pre-commit.bak.{stamp}"
            backup_path = str(bpath)
            if not dry_run:
                target.rename(bpath)

    if not dry_run:
        hooks_dir.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return {
        "ok": True,
        "command": "hook.install",
        "target": str(target),
        "backup": backup_path,
        "dry_run": dry_run,
    }


def run_claude_stop_hook(
    *,
    manifest_path: Path,
    protect_patterns: Sequence[str],
    scan_tests: bool = True,
    strict_loop: bool = False,
    json_decision: bool = False,
    stdin_text: Optional[str] = None,
) -> int:
    """
    Official Claude Code Stop hook handler (P0-4 unified):
    Checks worktree diff + staged diff + untracked protected files + BOTH worktree & staged manifest!
    Auto-merges manifest `protected_globs`. Exits 2 + stderr on block (or JSON decision with exit 0).
    """
    payload_txt = stdin_text
    if payload_txt is None and not sys.stdin.isatty():
        try:
            payload_txt = sys.stdin.read()
        except Exception:
            payload_txt = ""

    stop_hook_active = False
    if payload_txt and payload_txt.strip():
        try:
            hook_in = json.loads(payload_txt)
            if isinstance(hook_in, dict):
                stop_hook_active = bool(hook_in.get("stop_hook_active", False))
        except Exception:
            pass

    if stop_hook_active and not strict_loop:
        return 0

    res = run_unified_repo_check(
        manifest_path=manifest_path,
        protect_patterns=protect_patterns,
        check_worktree=True,
        check_staged=True,
        scan_tests=scan_tests,
    )
    if res["ok"]:
        return 0

    violations = res["violations"]
    lines = [f"[diffseal] Blocked Stop — {len(violations)} integrity violation(s) must be resolved:"]
    for v in violations[:10]:
        lines.append(f"  - [{v['code']}] {v['message']}")
    if len(violations) > 10:
        lines.append(f"  ... and {len(violations) - 10} more violation(s)")
    reason = "\n".join(lines)

    if json_decision:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        return 0

    print(reason, file=sys.stderr)
    return 2


def run_doctor(manifest_str: str, config_path: Optional[str] = None) -> Dict[str, Any]:
    git_ok = subprocess.run(["git", "--version"], capture_output=True).returncode == 0
    root = git_repo_root() if git_ok else None

    cfg_p = Path(config_path) if config_path else Path(DEFAULT_CONFIG)
    cfg_status = "not found"
    cfg_ok = True
    if cfg_p.exists():
        try:
            load_config(str(cfg_p))
            cfg_status = "valid"
        except DiffSealError as exc:
            cfg_status = f"invalid: {exc}"
            cfg_ok = False

    mp = Path(manifest_str)
    manifest_status = "not found"
    manifest_ok = True
    if mp.exists():
        try:
            mdata = json.loads(mp.read_text(encoding="utf-8"))
            validate_manifest_schema(mdata, mp)
            manifest_status = f"valid (v{mdata['schema_version']}, {len(mdata['datasets'])} datasets, {len(mdata['protected_files'])} protected)"
        except Exception as exc:
            manifest_status = f"invalid: {exc}"
            manifest_ok = False

    hooks_path_override = None
    hook_target = Path(".git/hooks/pre-commit")
    if root is not None:
        hp = subprocess.run(["git", "config", "--get", "core.hooksPath"], cwd=str(root), capture_output=True, text=True)
        if hp.returncode == 0 and hp.stdout.strip():
            hooks_path_override = hp.stdout.strip()
            hp_dir = Path(hooks_path_override)
            hook_target = (hp_dir if hp_dir.is_absolute() else root / hp_dir) / "pre-commit"
        else:
            hook_target = root / ".git" / "hooks" / "pre-commit"

    hook_installed = hook_target.is_file() and "diffseal" in hook_target.read_text(encoding="utf-8", errors="ignore")
    hook_executable = hook_installed and os.access(hook_target, os.X_OK)

    claude_cfg = Path(".claude/settings.json")
    claude_hook = claude_cfg.is_file() and "diffseal" in claude_cfg.read_text(encoding="utf-8", errors="ignore")

    return {
        "ok": cfg_ok and manifest_ok,
        "command": "doctor",
        "version": __version__,
        "python": sys.version.split()[0],
        "git_available": git_ok,
        "git_repo": str(root) if root else None,
        "cli_on_path": shutil.which("diffseal") is not None,
        "config": str(cfg_p),
        "config_status": cfg_status,
        "manifest": str(mp),
        "manifest_exists": mp.is_file(),
        "manifest_status": manifest_status,
        "git_hooks_path_override": hooks_path_override,
        "git_hook_path": str(hook_target),
        "git_hook_installed": hook_installed,
        "git_hook_executable": hook_executable,
        "claude_stop_hook_configured": claude_hook,
    }


def emit(result: Dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) else 1

    cmd = result.get("command", "")
    ok = result.get("ok", True)
    ms = result.get("elapsed_ms")
    ms_str = f" · {ms:.1f} ms" if isinstance(ms, (int, float)) else ""

    for w in result.get("warnings", []):
        print(f"[diffseal warning] {w}", file=sys.stderr)

    if cmd == "doctor":
        print(f"diffseal v{result['version']} · Python {result['python']} · git={result['git_available']} · cli_on_path={result['cli_on_path']}")
        print(f"  config ({result['config']}): {result['config_status']}")
        print(f"  manifest ({result['manifest']}): {result['manifest_status']}")
        hook_state = "active (executable)" if result["git_hook_executable"] else ("installed (NOT executable!)" if result["git_hook_installed"] else "not installed")
        print(f"  git pre-commit ({result['git_hook_path']}): {hook_state}")
        if result["git_hooks_path_override"]:
            print(f"  note: core.hooksPath is set to '{result['git_hooks_path_override']}'")
        print(f"  claude Stop hook (.claude/settings.json): {'configured' if result['claude_stop_hook_configured'] else 'not configured'}")
        return 0 if ok else 1

    if cmd == "seal":
        ro_str = " (0444 readonly)" if result.get("readonly") else ""
        sig_str = " [hmac-signed]" if result.get("signed") else ""
        print(
            f"[SEALED · EXIT 0] {result['manifest']}{ro_str}{sig_str} · "
            f"{result['datasets']} dataset(s) · {result['protected_files']} protected file(s){ms_str}"
        )
        return 0

    if cmd == "hook.install":
        prefix = "[DRY-RUN] " if result.get("dry_run") else "[INSTALLED · EXIT 0] "
        extra = f" (archived previous hook to {result['backup']})" if result.get("backup") else ""
        print(f"{prefix}{result['target']}{extra}")
        return 0

    if ok:
        if cmd == "data.verify":
            h_parts = [f"sha256({k})={v['out']}" for k, v in result.get("hashes", {}).items() if k != "__joint__"]
            h_str = (" · " + ", ".join(h_parts)) if h_parts else ""
            print(f"[VERIFIED · EXIT 0] {result['out_rows']} rows intact{h_str}{ms_str}")
        elif cmd == "diff.audit":
            print(f"[VERIFIED · EXIT 0] {result['files_inspected']} file(s) clean{ms_str}")
        elif cmd == "hook.pre-commit":
            print(f"[VERIFIED · EXIT 0] staged commit clean ({result['files_inspected']} file(s)){ms_str}")
        else:
            stg = " [staged]" if result.get("staged") else ""
            print(
                f"[VERIFIED · EXIT 0]{stg} {result.get('checked_datasets', 0)} dataset(s), "
                f"{result.get('checked_protected_files', 0)} protected file(s) intact{ms_str}"
            )
        return 0

    violations = result.get("violations", [])
    print(f"[BLOCKED · EXIT 1] {len(violations)} violation(s) caught{ms_str}:")
    for v in violations:
        print(f"  - [{v['code']}] {v['message']}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = JsonFriendlyArgumentParser(
        prog="diffseal",
        description="Zero-dependency deterministic guardrails against silent AI-agent data stripping and test weakening.",
    )
    p.add_argument("--version", action="version", version=f"diffseal {__version__}")
    p.add_argument("--config", default=None, help=f"Optional config file path (auto-loads {DEFAULT_CONFIG} if present)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Check local environment, config, manifest validity, and effective hooks")
    p_doc.add_argument("--manifest", default=None)
    p_doc.add_argument("--json", action="store_true")

    p_data = sub.add_parser("data", help="Verify before/after dataset transformations")
    data_sub = p_data.add_subparsers(dest="data_cmd", required=True)
    p_dv = data_sub.add_parser("verify", help="Compare raw dataset against agent-produced output")
    p_dv.add_argument("raw", help="Original input dataset (JSONL/JSON/CSV/TSV)")
    p_dv.add_argument("out", help="Agent-produced output dataset")
    p_dv.add_argument("--format", default="auto", choices=["auto", "jsonl", "json", "csv", "tsv"])
    p_dv.add_argument("--key", default=None, help="Primary key column/dot-path for strict per-row alignment and uniqueness")
    p_dv.add_argument("--require", default=None, help="Comma-separated required non-empty columns/dot-paths")
    p_dv.add_argument("--immutable", default=None, help="Comma-separated SHA-256 locked columns/dot-paths")
    p_dv.add_argument("--ignore-order", action="store_true", default=None, help="Compare immutable columns as multisets (with joint tuple hash)")
    p_dv.add_argument("--allow-row-delta", type=int, default=None, help="Max allowed row count difference (default 0)")
    p_dv.add_argument("--min-len-ratio", type=float, default=None, help="Min retained char length ratio in [0.0, 1.0] (e.g. 0.85)")
    p_dv.add_argument("--no-placeholders", action="store_true", help="Disable placeholder/redaction detection")
    p_dv.add_argument("--no-key-check", action="store_true", help="Allow dropping top-level columns")
    p_dv.add_argument("--json", action="store_true")

    p_seal = sub.add_parser("seal", help="Create cryptographic + invariant manifest before an agent runs")
    p_seal.add_argument("datasets", nargs="*", help="Dataset files to seal")
    p_seal.add_argument("--protect", default=None, help="Comma-separated protected files or directories")
    p_seal.add_argument("--key", default=None, help="Primary key column/dot-path for strict per-row manifest verification")
    p_seal.add_argument("--require", default=None, help="Comma-separated required non-empty dataset columns")
    p_seal.add_argument("--immutable", default=None, help="Comma-separated SHA-256 locked dataset columns")
    p_seal.add_argument("--ignore-order", action="store_true", default=None)
    p_seal.add_argument("--min-len-ratio", type=float, default=None)
    p_seal.add_argument("--allow-row-delta", type=int, default=None)
    p_seal.add_argument("--manifest", default=None)
    p_seal.add_argument("--readonly", action="store_true", help="Chmod manifest 0444 after writing")
    p_seal.add_argument("--force", action="store_true", help="Explicitly allow overwriting an existing/readonly manifest")
    p_seal.add_argument("--json", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify datasets and protected files against a seal manifest")
    p_ver.add_argument("--manifest", default=None)
    p_ver.add_argument("--staged", action="store_true", help="Verify exact blobs staged in Git index (for pre-commit)")
    p_ver.add_argument("--git-diff", action="store_true", help="Also run diff audit (staged if --staged else working tree)")
    p_ver.add_argument("--require-signature", action="store_true", help="Require valid HMAC-SHA256 signature via DIFFSEAL_SIGNING_KEY")
    p_ver.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff", help="Audit git diffs for protected path edits and test weakening")
    diff_sub = p_diff.add_subparsers(dest="diff_cmd", required=True)
    p_da = diff_sub.add_parser("audit", help="Scan git diff or patch file")
    p_da.add_argument("--staged", action="store_true", help="Inspect staged changes (git diff --cached)")
    p_da.add_argument("--base", default=None, help="Compare against git ref/commit (e.g. origin/main)")
    p_da.add_argument("--diff-file", default=None, help="Read unified diff from a file instead of running git")
    p_da.add_argument("--protect", default=None, help="Comma-separated protected paths/globs (e.g. tests/,eval/,data/raw/)")
    p_da.add_argument("--manifest", default=None, help="Optional manifest whose protected_globs are also enforced")
    p_da.add_argument("--no-test-scan", action="store_true", help="Skip test-weakening scanner")
    p_da.add_argument("--no-untracked", action="store_true", help="Skip scanning untracked working-tree files")
    p_da.add_argument("--all-files", action="store_true", help="Apply skip/assertion/swallow scan to all diff files")
    p_da.add_argument("--json", action="store_true")

    p_hook = sub.add_parser("hook", help="Print, install, or execute Git / Claude Code / AGENTS.md guardrails")
    hook_sub = p_hook.add_subparsers(dest="hook_cmd", required=True)
    p_hp = hook_sub.add_parser("print", help="Print ready-to-use hook, CI workflow, or instruction snippet")
    p_hp.add_argument("--target", required=True, choices=["git", "claude", "agents-md", "github-ci"])
    p_hp.add_argument("--manifest", default=None)
    p_hp.add_argument("--protect", default=None)

    p_hi = hook_sub.add_parser("install", help="Install Git pre-commit hook safely")
    p_hi.add_argument("--target", default="git", choices=["git"])
    p_hi.add_argument("--repo", default=".")
    p_hi.add_argument("--manifest", default=None)
    p_hi.add_argument("--protect", default=None)
    p_hi.add_argument("--dry-run", action="store_true")
    p_hi.add_argument("--backup", action="store_true")
    p_hi.add_argument("--json", action="store_true")

    p_hpre = hook_sub.add_parser("pre-commit", help="Run unified staged diff + staged manifest check for Git pre-commit")
    p_hpre.add_argument("--manifest", default=None)
    p_hpre.add_argument("--protect", default=None)
    p_hpre.add_argument("--json", action="store_true")

    p_hc = hook_sub.add_parser("claude-stop", help="Run as Claude Code Stop hook (exits 2 + stderr on block)")
    p_hc.add_argument("--manifest", default=None)
    p_hc.add_argument("--protect", default=None)
    p_hc.add_argument("--strict-loop", action="store_true", help="Block even when stop_hook_active is true")
    p_hc.add_argument("--json-decision", action="store_true", help="Output JSON {\"decision\":\"block\"} with exit 0 instead of exit 2")

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    wants_json_early = "--json" in raw_argv
    parser = build_parser()

    try:
        args = parser.parse_args(raw_argv)
        as_json = getattr(args, "json", False)

        cfg = load_config(args.config)

        if args.cmd == "doctor":
            res = run_doctor(str(resolve_manifest_path(args.manifest, cfg)), config_path=args.config)
            return emit(res, as_json)

        if args.cmd == "data" and args.data_cmd == "verify":
            res = verify_datasets(
                Path(args.raw),
                Path(args.out),
                fmt=args.format,
                require_cols=parse_csv_list(args.require if args.require is not None else cfg.get("require")),
                immutable_cols=parse_csv_list(args.immutable if args.immutable is not None else cfg.get("immutable")),
                key_col=args.key if args.key is not None else cfg.get("key"),
                ignore_order=args.ignore_order if args.ignore_order is not None else bool(cfg.get("ignore_order", False)),
                allow_row_delta=args.allow_row_delta if args.allow_row_delta is not None else cfg.get("allow_row_delta", 0),
                min_len_ratio=args.min_len_ratio if args.min_len_ratio is not None else cfg.get("min_len_ratio", 0.0),
                check_placeholders=not args.no_placeholders,
                check_keys=not args.no_key_check,
            )
            return emit(res, as_json)

        if args.cmd == "seal":
            t0 = time.perf_counter()
            prot = parse_csv_list(args.protect if args.protect is not None else cfg.get("protect"))
            if not args.datasets and not prot:
                raise DiffSealError("Provide at least one dataset path or --protect paths to seal.")
            mpath = resolve_manifest_path(args.manifest, cfg)
            if mpath.exists() and not args.force:
                kind = "readonly " if not os.access(mpath, os.W_OK) else ""
                raise DiffSealError(f"Existing {kind}manifest found at '{mpath}'. Pass --force to replace it.")
            signing_key = load_signing_key()
            manifest = build_manifest(
                args.datasets,
                prot,
                require_cols=parse_csv_list(args.require if args.require is not None else cfg.get("require")),
                immutable_cols=parse_csv_list(args.immutable if args.immutable is not None else cfg.get("immutable")),
                key_col=args.key if args.key is not None else cfg.get("key"),
                ignore_order=args.ignore_order if args.ignore_order is not None else bool(cfg.get("ignore_order", False)),
                min_len_ratio=args.min_len_ratio if args.min_len_ratio is not None else cfg.get("min_len_ratio", 0.0),
                allow_row_delta=args.allow_row_delta if args.allow_row_delta is not None else cfg.get("allow_row_delta", 0),
                signing_key=signing_key,
            )
            mpath.parent.mkdir(parents=True, exist_ok=True)
            if mpath.exists() and not os.access(mpath, os.W_OK):
                mpath.chmod(0o644)
            mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if args.readonly:
                mpath.chmod(0o444)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return emit({
                "ok": True,
                "command": "seal",
                "manifest": str(mpath),
                "datasets": len(manifest["datasets"]),
                "protected_files": len(manifest["protected_files"]),
                "readonly": args.readonly,
                "signed": signing_key is not None,
                "elapsed_ms": elapsed_ms,
            }, as_json)

        if args.cmd == "verify":
            mpath = resolve_manifest_path(args.manifest, cfg)
            res = verify_manifest(mpath, staged=args.staged, require_signature=args.require_signature)
            if args.git_diff:
                merged_protect = resolve_protect_patterns(cfg, None, mpath, default_if_unset=True)
                diff_txt = read_git_diff(staged=args.staged)
                untracked = [] if args.staged else list_untracked_files()
                scan_tests = bool(cfg.get("scan_tests", True))
                d_res = audit_diff_text(
                    diff_txt,
                    protect_patterns=merged_protect,
                    scan_tests=scan_tests,
                    untracked_files=untracked,
                    git_ctx={"staged": args.staged},
                )
                res["diff_files_inspected"] = d_res["files_inspected"]
                res["violations"] = _dedup_violations([*res["violations"], *d_res["violations"]])
                res["ok"] = len(res["violations"]) == 0
            return emit(res, as_json)

        if args.cmd == "diff" and args.diff_cmd == "audit":
            mpath = resolve_manifest_path(args.manifest, cfg)
            protect_pats = resolve_protect_patterns(cfg, args.protect, mpath, default_if_unset=False)
            untracked: List[str] = []
            git_ctx: Optional[Dict[str, Any]] = None
            if args.diff_file:
                p = Path(args.diff_file)
                if not p.is_file():
                    raise DiffSealError(f"Diff file not found: {p}")
                diff_txt = p.read_text(encoding="utf-8", errors="replace")
            else:
                diff_txt = read_git_diff(staged=args.staged, base=args.base)
                git_ctx = {"staged": args.staged, "base": args.base}
                if not args.staged and not args.base and not args.no_untracked:
                    untracked = list_untracked_files()
            scan_tests = False if args.no_test_scan else bool(cfg.get("scan_tests", True))
            res = audit_diff_text(
                diff_txt,
                protect_patterns=protect_pats,
                scan_tests=scan_tests,
                all_files=args.all_files,
                untracked_files=untracked,
                git_ctx=git_ctx,
            )
            return emit(res, as_json)

        if args.cmd == "hook":
            if args.hook_cmd == "print":
                eff_protect = ",".join(
                    resolve_protect_patterns(cfg, args.protect, resolve_manifest_path(args.manifest, cfg), default_if_unset=True)
                )
                sys.stdout.write(
                    hook_snippet(
                        args.target,
                        manifest=args.manifest,
                        protect=args.protect,
                        agents_md_protect=eff_protect,
                    )
                )
                return 0
            if args.hook_cmd == "install":
                snippet = hook_snippet("git", manifest=args.manifest, protect=args.protect)
                res = install_git_hook(Path(args.repo), snippet, dry_run=args.dry_run, backup=args.backup)
                return emit(res, as_json)
            if args.hook_cmd == "pre-commit":
                mpath = resolve_manifest_path(args.manifest, cfg)
                eff_protect = resolve_protect_patterns(cfg, args.protect, mpath, default_if_unset=True)
                res = run_unified_repo_check(
                    manifest_path=mpath,
                    protect_patterns=eff_protect,
                    check_worktree=False,
                    check_staged=True,
                    scan_tests=bool(cfg.get("scan_tests", True)),
                )
                res["command"] = "hook.pre-commit"
                return emit(res, as_json)
            if args.hook_cmd == "claude-stop":
                mpath = resolve_manifest_path(args.manifest, cfg)
                eff_protect = resolve_protect_patterns(cfg, args.protect, mpath, default_if_unset=True)
                return run_claude_stop_hook(
                    manifest_path=mpath,
                    protect_patterns=eff_protect,
                    scan_tests=bool(cfg.get("scan_tests", True)),
                    strict_loop=args.strict_loop,
                    json_decision=args.json_decision,
                )

        raise DiffSealError("Unhandled command")
    except DiffSealError as exc:
        if wants_json_early:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[diffseal error] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
