#!/usr/bin/env python3
"""
diffseal — Zero-dependency deterministic guardrails that catch silent AI-agent
data stripping, placeholder redaction, truncation, unauthorized file edits,
and test weakening.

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
import csv
import datetime as dt
import fnmatch
import hashlib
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
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__version__ = "1.1.0"

DEFAULT_MANIFEST = ".diffseal/manifest.json"
DEFAULT_CONFIG = ".diffseal.json"
SUPPORTED_DATA_EXTS = {".jsonl", ".ndjson", ".json", ".csv", ".tsv"}

_CSV_EXTRA_KEY = "__DIFFSEAL_CSV_EXTRA__"
_CSV_MISSING_VAL = "__DIFFSEAL_CSV_MISSING__"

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

COMMENT_LINE_PATTERN = re.compile(r"^\s*(#|//|/\*|\*)")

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

SWALLOW_SINGLE_PATTERNS = (
    (re.compile(r"^\s*except(?:\s+(?:BaseException|Exception)(?:\s+as\s+\w+)?)?\s*:\s*(?:pass|\.\.\.)\s*(#.*)?$"), "bare except: pass"),
    (re.compile(r"^\s*(?:\}\s*)?catch\s*(?:\([^)]*\))?\s*\{\s*\}\s*(//.*)?$"), "empty catch {}"),
)

PY_EXCEPT_HEAD = re.compile(r"^\s*except(?:\s+(?:BaseException|Exception)(?:\s+as\s+\w+)?)?\s*:\s*(#.*)?$")
PY_PASS_ONLY = re.compile(r"^\s*(?:pass|\.\.\.)\s*(#.*)?$")
JS_CATCH_OPEN = re.compile(r"^\s*(?:\}\s*)?catch\s*(?:\([^)]*\))?\s*\{\s*(//.*)?$")
JS_BRACE_CLOSE = re.compile(r"^\s*\}\s*(//.*)?$")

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
    """Configuration, schema, or I/O error mapped to exit code 2."""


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
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def validate_numeric_args(min_len_ratio: float, allow_row_delta: int) -> None:
    if not isinstance(min_len_ratio, (int, float)) or not math.isfinite(min_len_ratio):
        raise DiffSealError(f"Invalid --min-len-ratio: {min_len_ratio!r} (must be a finite number in [0.0, 1.0])")
    if min_len_ratio < 0.0 or min_len_ratio > 1.0:
        raise DiffSealError(f"Invalid --min-len-ratio: {min_len_ratio} (must be between 0.0 and 1.0)")
    if not isinstance(allow_row_delta, int) or isinstance(allow_row_delta, bool) or allow_row_delta < 0:
        raise DiffSealError(f"Invalid --allow-row-delta: {allow_row_delta!r} (must be an integer >= 0)")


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
            obj = json.loads(text)
            if not isinstance(obj, list) or not all(isinstance(x, dict) for x in obj):
                raise DiffSealError(f"{source_name}: JSON dataset must be a list of objects")
            for item in obj:
                yield item
            return
        if resolved in ("csv", "tsv"):
            delim = "\t" if resolved == "tsv" else ","
            reader = csv.DictReader(
                io.StringIO(text),
                delimiter=delim,
                restkey=_CSV_EXTRA_KEY,
                restval=_CSV_MISSING_VAL,
            )
            if not reader.fieldnames or any(f is None or not str(f).strip() for f in reader.fieldnames):
                raise DiffSealError(f"{source_name}: missing or empty CSV/TSV header column")
            if len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise DiffSealError(f"{source_name}: duplicate CSV/TSV header column names")
            for lineno, row in enumerate(reader, 2):
                if _CSV_EXTRA_KEY in row:
                    raise DiffSealError(f"{source_name}:{lineno}: malformed {resolved.upper()} row (too many columns)")
                if any(v == _CSV_MISSING_VAL for v in row.values()):
                    raise DiffSealError(f"{source_name}:{lineno}: malformed {resolved.upper()} row (too few columns)")
                yield dict(row)
            return
    except DiffSealError:
        raise
    except Exception as exc:
        raise DiffSealError(f"Failed to parse {resolved} dataset '{source_name}': {exc}") from exc
    raise DiffSealError(f"Unsupported format: {resolved}")


def iter_records(path: Path, fmt: Optional[str] = None) -> Tuple[str, Iterator[Dict[str, Any]]]:
    """Stream records from JSONL/CSV/TSV (O(1) row RAM); JSON arrays parsed as list."""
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
                obj = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(obj, list) or not all(isinstance(x, dict) for x in obj):
                    raise DiffSealError(f"{path}: JSON dataset must be a list of objects")
                for item in obj:
                    yield item
                return
            if resolved in ("csv", "tsv"):
                delim = "\t" if resolved == "tsv" else ","
                with path.open("r", encoding="utf-8", newline="") as fh:
                    reader = csv.DictReader(
                        fh,
                        delimiter=delim,
                        restkey=_CSV_EXTRA_KEY,
                        restval=_CSV_MISSING_VAL,
                    )
                    if not reader.fieldnames or any(f is None or not str(f).strip() for f in reader.fieldnames):
                        raise DiffSealError(f"{path}: missing or empty CSV/TSV header column")
                    if len(set(reader.fieldnames)) != len(reader.fieldnames):
                        raise DiffSealError(f"{path}: duplicate CSV/TSV header column names")
                    for lineno, row in enumerate(reader, 2):
                        if _CSV_EXTRA_KEY in row:
                            raise DiffSealError(f"{path}:{lineno}: malformed {resolved.upper()} row (too many columns)")
                        if any(v == _CSV_MISSING_VAL for v in row.values()):
                            raise DiffSealError(f"{path}:{lineno}: malformed {resolved.upper()} row (too few columns)")
                        yield dict(row)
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
    """Resolve dot-separated paths including list indices, e.g. messages.1.content."""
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
    """Human/length representation (not for type-preserving hashing)."""
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_typed_bytes(exists: bool, val: Any) -> bytes:
    """Type-preserving canonical bytes so 1 != '1', None != '', True != 'true', missing != None."""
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
        parts = [canonical_typed_bytes(True, item) for item in val]
        buf = bytearray(b"L:")
        for part in parts:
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
    validate_numeric_args(min_len_ratio, allow_row_delta)
    t0 = time.perf_counter()

    raw_fmt, raw_iter = iter_records(raw_path, fmt)
    out_fmt, out_iter = iter_records(out_path, fmt if fmt != "auto" else raw_fmt)

    req_set = set(require_cols)
    imm_list = list(dict.fromkeys(immutable_cols))
    extra_paths = list(dict.fromkeys([c for c in [*require_cols, *imm_list, *([key_col] if key_col else [])] if c]))
    explicit_cols = list(dict.fromkeys([*require_cols, *imm_list, *([key_col] if key_col else [])]))

    # Streaming path: ordered, no primary key, no row-delta shifting ambiguity (exact ordered lock)
    if not ignore_order and not key_col:
        raw_n = 0
        out_n = 0
        raw_keys_set = set()
        out_keys_set = set()
        seen_explicit_in_raw = set()

        empty_rows: Dict[str, List[int]] = {}
        trunc_rows: Dict[str, List[int]] = {}
        raw_ph_counts: Dict[str, Counter] = {}
        out_ph_counts: Dict[str, Counter] = {}
        ph_pos_hits: Dict[str, List[Tuple[int, str]]] = {}

        imm_raw_hash = {c: hashlib.sha256() for c in imm_list}
        imm_out_hash = {c: hashlib.sha256() for c in imm_list}
        raw_non_empty_counts: Counter = Counter()
        out_non_empty_counts: Counter = Counter()

        sentinel = object()
        for idx, (r_row, o_row) in enumerate(itertools.zip_longest(raw_iter, out_iter, fillvalue=sentinel)):
            if r_row is not sentinel:
                raw_n += 1
                raw_keys_set.update(r_row.keys())
                for c in explicit_cols:
                    ok, _ = get_nested(r_row, c)
                    if ok:
                        seen_explicit_in_raw.add(c)
                for c in imm_list:
                    ok, v = get_nested(r_row, c)
                    feed_hash(imm_raw_hash[c], canonical_typed_bytes(ok, v))
            if o_row is not sentinel:
                out_n += 1
                out_keys_set.update(o_row.keys())
                for c in imm_list:
                    ok, v = get_nested(o_row, c)
                    feed_hash(imm_out_hash[c], canonical_typed_bytes(ok, v))

            # Inspect ALL columns present in raw_row + explicit nested paths (fixes P1 #1!)
            cols_this_row = list(dict.fromkeys([
                *(r_row.keys() if r_row is not sentinel else ()),
                *(o_row.keys() if o_row is not sentinel else ()),
                *extra_paths,
            ]))

            for c in cols_this_row:
                r_ok, r_val = get_nested(r_row, c) if r_row is not sentinel else (False, None)
                o_ok, o_val = get_nested(o_row, c) if o_row is not sentinel else (False, None)

                if r_row is not sentinel and r_ok and not is_empty_value(r_val):
                    raw_non_empty_counts[c] += 1
                if o_row is not sentinel and o_ok and not is_empty_value(o_val):
                    out_non_empty_counts[c] += 1

                if check_placeholders:
                    if r_row is not sentinel and r_ok:
                        rtok = is_placeholder_value(r_val)
                        if rtok is not None:
                            raw_ph_counts.setdefault(c, Counter())[rtok] += 1
                    if o_row is not sentinel and o_ok:
                        otok = is_placeholder_value(o_val)
                        if otok is not None:
                            out_ph_counts.setdefault(c, Counter())[otok] += 1
                            if allow_row_delta == 0 and (not r_ok or is_placeholder_value(r_val) is None):
                                ph_pos_hits.setdefault(c, []).append((idx, otok))

                if o_row is not sentinel:
                    if c in req_set:
                        if not o_ok or is_empty_value(o_val):
                            empty_rows.setdefault(c, []).append(idx)
                    elif allow_row_delta == 0 and r_row is not sentinel and r_ok and not is_empty_value(r_val):
                        if not o_ok or is_empty_value(o_val):
                            empty_rows.setdefault(c, []).append(idx)

                if (
                    min_len_ratio > 0.0
                    and allow_row_delta == 0
                    and r_row is not sentinel
                    and o_row is not sentinel
                    and r_ok
                    and o_ok
                    and not is_empty_value(r_val)
                    and not is_empty_value(o_val)
                ):
                    r_len = len(display_str(r_val))
                    o_len = len(display_str(o_val))
                    if r_len >= 12 and (o_len / r_len) < min_len_ratio:
                        trunc_rows.setdefault(c, []).append(idx)

        # P0 #5: Catch misspelled --require / --immutable column names!
        if raw_n > 0:
            missing_explicit = [c for c in explicit_cols if c not in seen_explicit_in_raw]
            if missing_explicit:
                raise DiffSealError(f"Column(s) not found in raw dataset '{raw_path}': {', '.join(missing_explicit)}")

        violations: List[Dict[str, Any]] = []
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

        all_inspected = sorted(raw_keys_set | set(extra_paths))
        for c in all_inspected:
            if c in empty_rows:
                sample = empty_rows[c][:5]
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": len(empty_rows[c]),
                    "sample_rows": sample,
                    "message": f"{c}: {len(empty_rows[c])} row(s) silently emptied (e.g. #{', #'.join(map(str, sample))})",
                })
            elif allow_row_delta > 0 and c not in req_set:
                raw_empty = raw_n - raw_non_empty_counts[c]
                out_empty = out_n - out_non_empty_counts[c]
                if out_empty > raw_empty:
                    violations.append({
                        "code": "SILENT_EMPTY_FIELD",
                        "column": c,
                        "count": out_empty - raw_empty,
                        "message": f"{c}: empty rows increased from {raw_empty} to {out_empty}",
                    })

            if check_placeholders:
                if allow_row_delta == 0:
                    hits = ph_pos_hits.get(c, [])
                    if hits:
                        sample = [i for i, _ in hits[:5]]
                        toks = sorted({tok for _, tok in hits[:10]})
                        violations.append({
                            "code": "PLACEHOLDER_SUBSTITUTION",
                            "column": c,
                            "count": len(hits),
                            "tokens": toks,
                            "sample_rows": sample,
                            "message": f"{c}: {len(hits)} row(s) replaced with placeholder ({', '.join(toks)}) e.g. #{', #'.join(map(str, sample))}",
                        })
                else:
                    # P1 #3: Multiset placeholder count comparison avoids shifting false positives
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

            if c in trunc_rows:
                sample = trunc_rows[c][:5]
                violations.append({
                    "code": "SILENT_TRUNCATION",
                    "column": c,
                    "count": len(trunc_rows[c]),
                    "min_len_ratio": min_len_ratio,
                    "sample_rows": sample,
                    "message": f"{c}: {len(trunc_rows[c])} row(s) shrank below {min_len_ratio:.0%} of original length (e.g. #{', #'.join(map(str, sample))})",
                })

        hashes: Dict[str, Dict[str, str]] = {}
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

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": len(violations) == 0,
            "command": "data.verify",
            "mode": "streaming-ordered",
            "raw": str(raw_path),
            "out": str(out_path),
            "format": out_fmt,
            "raw_rows": raw_n,
            "out_rows": out_n,
            "hashes": hashes,
            "elapsed_ms": elapsed_ms,
            "violations": violations,
        }

    # Indexed path: --key alignment OR --ignore-order joint-tuple hashing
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

    all_inspected = list(dict.fromkeys([*sorted(raw_keys_set), *extra_paths]))
    hashes = {}

    if key_col:
        raw_by_key: Dict[bytes, Tuple[int, Dict[str, Any]]] = {}
        out_by_key: Dict[bytes, Tuple[int, Dict[str, Any]]] = {}
        raw_dups: List[str] = []
        out_dups: List[str] = []
        missing_key_out: List[int] = []

        for i, r in enumerate(raw_rows):
            ok, v = get_nested(r, key_col)
            if not ok or is_empty_value(v):
                raise DiffSealError(f"Raw dataset row #{i} has missing/empty primary key '{key_col}'")
            kb = canonical_typed_bytes(True, v)
            if kb in raw_by_key:
                raw_dups.append(display_str(v))
            else:
                raw_by_key[kb] = (i, r)
        if raw_dups:
            raise DiffSealError(f"Raw dataset contains duplicate '{key_col}' key(s): {', '.join(raw_dups[:5])}")

        for i, r in enumerate(out_rows):
            ok, v = get_nested(r, key_col)
            if not ok or is_empty_value(v):
                missing_key_out.append(i)
                continue
            kb = canonical_typed_bytes(True, v)
            if kb in out_by_key:
                out_dups.append(display_str(v))
            else:
                out_by_key[kb] = (i, r)

        if missing_key_out:
            violations.append({
                "code": "SILENT_EMPTY_FIELD",
                "column": key_col,
                "count": len(missing_key_out),
                "sample_rows": missing_key_out[:5],
                "message": f"{key_col}: {len(missing_key_out)} output row(s) missing primary key",
            })
        if out_dups:
            violations.append({
                "code": "DUPLICATE_KEY",
                "column": key_col,
                "count": len(out_dups),
                "sample_keys": out_dups[:5],
                "message": f"{key_col}: {len(out_dups)} duplicate key(s) in output (e.g. {', '.join(out_dups[:5])})",
            })

        dropped_keys = [display_str(get_nested(raw_by_key[kb][1], key_col)[1]) for kb in raw_by_key if kb not in out_by_key]
        added_keys = [display_str(get_nested(out_by_key[kb][1], key_col)[1]) for kb in out_by_key if kb not in raw_by_key]
        if len(dropped_keys) > allow_row_delta:
            violations.append({
                "code": "KEYS_DROPPED",
                "column": key_col,
                "count": len(dropped_keys),
                "sample_keys": dropped_keys[:5],
                "message": f"{key_col}: {len(dropped_keys)} key(s) dropped (e.g. {', '.join(dropped_keys[:5])})",
            })
        if added_keys:
            violations.append({
                "code": "KEYS_ADDED",
                "column": key_col,
                "count": len(added_keys),
                "sample_keys": added_keys[:5],
                "message": f"{key_col}: {len(added_keys)} unexpected new key(s) in output (e.g. {', '.join(added_keys[:5])})",
            })

        # Per-key aligned checks (catches cross-row swaps, single-row truncation, empties, placeholders!)
        for c in all_inspected:
            empty_hits: List[str] = []
            ph_hits: List[Tuple[str, str]] = []
            trunc_hits: List[str] = []
            imm_mismatch: List[str] = []

            for kb, (_, o_row) in out_by_key.items():
                k_disp = display_str(get_nested(o_row, key_col)[1])
                o_ok, o_val = get_nested(o_row, c)
                r_pair = raw_by_key.get(kb)
                r_ok, r_val = get_nested(r_pair[1], c) if r_pair else (False, None)

                if c in req_set:
                    if not o_ok or is_empty_value(o_val):
                        empty_hits.append(k_disp)
                elif r_pair and r_ok and not is_empty_value(r_val) and (not o_ok or is_empty_value(o_val)):
                    empty_hits.append(k_disp)

                if check_placeholders and o_ok:
                    otok = is_placeholder_value(o_val)
                    if otok is not None and (not r_ok or is_placeholder_value(r_val) is None):
                        ph_hits.append((k_disp, otok))

                if min_len_ratio > 0.0 and r_pair and r_ok and o_ok and not is_empty_value(r_val) and not is_empty_value(o_val):
                    r_len = len(display_str(r_val))
                    o_len = len(display_str(o_val))
                    if r_len >= 12 and (o_len / r_len) < min_len_ratio:
                        trunc_hits.append(k_disp)

                if c in imm_list and r_pair:
                    if canonical_typed_bytes(r_ok, r_val) != canonical_typed_bytes(o_ok, o_val):
                        imm_mismatch.append(k_disp)

            if empty_hits:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "column": c,
                    "count": len(empty_hits),
                    "sample_keys": empty_hits[:5],
                    "message": f"{c}: {len(empty_hits)} keyed row(s) silently emptied (e.g. key={', '.join(empty_hits[:5])})",
                })
            if ph_hits:
                toks = sorted({tok for _, tok in ph_hits[:10]})
                sample = [k for k, _ in ph_hits[:5]]
                violations.append({
                    "code": "PLACEHOLDER_SUBSTITUTION",
                    "column": c,
                    "count": len(ph_hits),
                    "tokens": toks,
                    "sample_keys": sample,
                    "message": f"{c}: {len(ph_hits)} keyed row(s) replaced with placeholder ({', '.join(toks)}) e.g. key={', '.join(sample)}",
                })
            if trunc_hits:
                violations.append({
                    "code": "SILENT_TRUNCATION",
                    "column": c,
                    "count": len(trunc_hits),
                    "sample_keys": trunc_hits[:5],
                    "message": f"{c}: {len(trunc_hits)} keyed row(s) shrank below {min_len_ratio:.0%} (e.g. key={', '.join(trunc_hits[:5])})",
                })
            if imm_mismatch:
                violations.append({
                    "code": "ROW_LINKAGE_MISMATCH",
                    "column": c,
                    "count": len(imm_mismatch),
                    "sample_keys": imm_mismatch[:5],
                    "message": f"{c}: immutable value mismatch on {len(imm_mismatch)} keyed row(s) (e.g. key={', '.join(imm_mismatch[:5])})",
                })

        for c in imm_list:
            hr = hash_multiset([tuple_bytes(r, [key_col, c]) for r in raw_rows])
            ho = hash_multiset([tuple_bytes(r, [key_col, c]) for r in out_rows])
            hashes[c] = {"raw": hr[:12], "out": ho[:12]}
            if hr != ho and not any(v["code"] == "ROW_LINKAGE_MISMATCH" and v.get("column") == c for v in violations):
                violations.append({
                    "code": "HASH_MISMATCH",
                    "column": c,
                    "raw_sha256": hr[:12],
                    "out_sha256": ho[:12],
                    "message": f"HASH_MISMATCH({key_col}+{c}): {hr[:12]} != {ho[:12]}",
                })
    else:
        # --ignore-order without --key: multiset checks + joint tuple hash across immutable columns + distribution truncation check!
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
                    raw_lens.append(len(display_str(v)))
                if check_placeholders and ok:
                    tok = is_placeholder_value(v)
                    if tok is not None:
                        raw_ph[tok] += 1

            for r in out_rows:
                ok, v = get_nested(r, c)
                if ok and not is_empty_value(v):
                    out_non_empty += 1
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
                # Compare sorted length distributions (catches single-row truncation even if another row grows! Fixes P1 #2!)
                raw_lens.sort()
                out_lens.sort()
                compare_n = min(len(raw_lens), len(out_lens))
                short_count = sum(
                    1 for rl, ol in zip(raw_lens[:compare_n], out_lens[:compare_n])
                    if rl >= 12 and (ol / rl) < min_len_ratio
                )
                if short_count > 0:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "column": c,
                        "count": short_count,
                        "min_len_ratio": min_len_ratio,
                        "message": f"{c}: {short_count} row(s) in sorted length distribution collapsed below {min_len_ratio:.0%} (min {raw_lens[0]} -> {out_lens[0]} chars)",
                    })

        # Individual immutable column hashes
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

        # P0 #4: Joint tuple hash across ALL immutable columns to block cross-row swapping!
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
) -> Dict[str, Any]:
    """Compute seal statistics, typed hashes, length summaries, and optional key-bound hashes."""
    row_count = 0
    keys_set = set()
    explicit_cols = list(dict.fromkeys([*require_cols, *immutable_cols, *([key_col] if key_col else [])]))
    seen_explicit = set()

    col_non_empty: Counter = Counter()
    col_total_chars: Counter = Counter()
    col_min_len: Dict[str, int] = {}
    col_ph_counts: Dict[str, Counter] = {}
    col_ord_hash: Dict[str, "hashlib._Hash"] = {}
    col_unord_items: Dict[str, List[bytes]] = {}
    col_lens: Dict[str, List[int]] = {}
    joint_items: List[bytes] = []
    key_set_seen = set()
    key_dups: List[str] = []
    key_hashes: List[bytes] = []

    imm_list = list(dict.fromkeys(immutable_cols))
    need_unord = ignore_order or bool(key_col)
    need_lens = min_len_ratio > 0.0

    for idx, row in enumerate(row_iter):
        row_count += 1
        keys_set.update(row.keys())
        for c in explicit_cols:
            ok, _ = get_nested(row, c)
            if ok:
                seen_explicit.add(c)

        if key_col:
            kok, kval = get_nested(row, key_col)
            if not kok or is_empty_value(kval):
                raise DiffSealError(f"{source_name}: row #{idx} missing primary key '{key_col}'")
            kb = canonical_typed_bytes(True, kval)
            if kb in key_set_seen:
                key_dups.append(display_str(kval))
            else:
                key_set_seen.add(kb)
                key_hashes.append(kb)

        row_cols = list(dict.fromkeys([*row.keys(), *explicit_cols]))
        for c in row_cols:
            ok, val = get_nested(row, c)
            if ok and not is_empty_value(val):
                col_non_empty[c] += 1
                ln = len(display_str(val))
                col_total_chars[c] += ln
                if c not in col_min_len or ln < col_min_len[c]:
                    col_min_len[c] = ln
                if need_lens:
                    col_lens.setdefault(c, []).append(ln)
            if ok:
                tok = is_placeholder_value(val)
                if tok is not None:
                    col_ph_counts.setdefault(c, Counter())[tok] += 1

            if c in imm_list:
                tb = canonical_typed_bytes(ok, val)
                if c not in col_ord_hash:
                    col_ord_hash[c] = hashlib.sha256()
                feed_hash(col_ord_hash[c], tb)
                if need_unord:
                    item = tuple_bytes(row, [key_col, c]) if key_col else tb
                    col_unord_items.setdefault(c, []).append(item)

        if len(imm_list) >= 2 and (ignore_order or key_col):
            joint_cols = list(dict.fromkeys(([key_col] if key_col else []) + imm_list))
            joint_items.append(tuple_bytes(row, joint_cols))

    if key_dups:
        raise DiffSealError(f"{source_name}: duplicate primary key '{key_col}' values (e.g. {', '.join(key_dups[:5])})")
    if row_count > 0:
        missing_explicit = [c for c in explicit_cols if c not in seen_explicit]
        if missing_explicit:
            raise DiffSealError(f"{source_name}: column(s) not found in dataset: {', '.join(missing_explicit)}")

    all_cols = list(dict.fromkeys([*sorted(keys_set), *explicit_cols]))
    columns_out: Dict[str, Any] = {}
    for c in all_cols:
        entry: Dict[str, Any] = {
            "non_empty": col_non_empty[c],
            "total_chars": col_total_chars[c],
            "min_len": col_min_len.get(c, 0),
            "placeholder_counts": dict(col_ph_counts.get(c, {})),
        }
        if need_lens and c in col_lens:
            lens = sorted(col_lens[c])
            p10_idx = max(0, int(len(lens) * 0.10))
            entry["p10_len"] = lens[p10_idx]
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
    if key_col:
        result["key_set_sha256"] = hash_multiset(key_hashes)
    if len(imm_list) >= 2 and (ignore_order or key_col):
        result["joint_sha256_unordered"] = hash_multiset(joint_items)
    return result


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
) -> Dict[str, Any]:
    validate_numeric_args(min_len_ratio, allow_row_delta)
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

    return {
        "schema_version": 2,
        "tool": "diffseal",
        "tool_version": __version__,
        "created_at": utc_now_iso(),
        "datasets": datasets,
        "protected_globs": list(protect_paths),
        "protected_files": protected_files,
    }


def validate_manifest_schema(manifest: Any, manifest_path: Path) -> None:
    """P0 #5: Reject empty {}, missing schema_version, wrong tool, or empty seal targets."""
    if not isinstance(manifest, dict):
        raise DiffSealError(f"Manifest '{manifest_path}' must be a JSON object")
    if manifest.get("tool") != "diffseal":
        raise DiffSealError(f"Manifest '{manifest_path}' missing valid 'tool': 'diffseal'")
    sv = manifest.get("schema_version")
    if sv not in (1, 2):
        raise DiffSealError(f"Manifest '{manifest_path}' has unsupported schema_version: {sv!r}")
    datasets = manifest.get("datasets")
    protected = manifest.get("protected_files")
    if not isinstance(datasets, dict) or not isinstance(protected, dict):
        raise DiffSealError(f"Manifest '{manifest_path}' must contain 'datasets' and 'protected_files' objects")
    if len(datasets) == 0 and len(protected) == 0:
        raise DiffSealError(f"Manifest '{manifest_path}' seals 0 datasets and 0 protected files (empty seal refused)")
    for d_str, spec in datasets.items():
        if not isinstance(spec, dict) or "row_count" not in spec or "columns" not in spec:
            raise DiffSealError(f"Manifest '{manifest_path}' has malformed dataset entry '{d_str}'")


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
    """
    Return (status, bytes) for a path in the Git staging index.
    status: 'staged' (blob read from index), 'deleted_in_index', or 'untracked'
    """
    root = git_repo_root(cwd)
    if root is None:
        raise DiffSealError("--staged requires a git repository")
    abs_target = (Path(cwd) if cwd else Path.cwd()) / rel_or_path
    try:
        git_rel = abs_target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        git_rel = Path(rel_or_path).as_posix()

    # Check index first
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "show", f":{git_rel}"],
        cwd=str(root),
        capture_output=True,
    )
    if proc.returncode == 0:
        return "staged", proc.stdout

    # Check whether file exists in HEAD (meaning staged for deletion!)
    head_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "cat-file", "-e", f"HEAD:{git_rel}"],
        cwd=str(root),
        capture_output=True,
    )
    if head_proc.returncode == 0:
        return "deleted_in_index", None
    return "untracked", None


def verify_manifest(manifest_path: Path, *, staged: bool = False) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if not manifest_path.is_file():
        raise DiffSealError(f"Manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DiffSealError(f"Invalid manifest JSON '{manifest_path}': {exc}") from exc
    validate_manifest_schema(manifest, manifest_path)

    violations: List[Dict[str, Any]] = []
    checked_datasets = 0
    checked_protected = 0

    for d_str, spec in manifest.get("datasets", {}).items():
        checked_datasets += 1
        fmt = spec.get("format", "auto")
        req_cols = spec.get("require", [])
        imm_cols = spec.get("immutable", [])
        key_col = spec.get("key")
        ignore_order = bool(spec.get("ignore_order", False))
        min_ratio = float(spec.get("min_len_ratio", 0.0))
        delta = int(spec.get("allow_row_delta", 0))

        # P0 #1: In --staged mode, read dataset directly from Git staging index!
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
                source_name=d_str,
            )
        except DiffSealError as exc:
            # Missing required column or duplicate key in mutated output is a violation!
            if "duplicate primary key" in str(exc) or "missing primary key" in str(exc):
                violations.append({"code": "KEY_INTEGRITY_VIOLATION", "path": d_str, "message": str(exc)})
                continue
            if "column(s) not found" in str(exc):
                violations.append({"code": "COLUMNS_DROPPED", "path": d_str, "message": str(exc)})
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

        dropped_keys = sorted(set(spec.get("keys", [])) - set(actual_seal.get("keys", [])))
        if dropped_keys:
            violations.append({
                "code": "COLUMNS_DROPPED",
                "path": d_str,
                "dropped": dropped_keys,
                "message": f"{d_str}: columns dropped ({', '.join(dropped_keys)})",
            })

        if key_col and "key_set_sha256" in spec and delta == 0:
            if actual_seal.get("key_set_sha256") != spec["key_set_sha256"]:
                violations.append({
                    "code": "KEY_SET_MISMATCH",
                    "path": d_str,
                    "column": key_col,
                    "message": f"{d_str}:{key_col}: primary key set changed",
                })

        req_set = set(req_cols)
        imm_set = set(imm_cols)
        for col, expected in spec.get("columns", {}).items():
            actual = actual_seal["columns"].get(col, {"non_empty": 0, "total_chars": 0, "min_len": 0, "placeholder_counts": {}})
            # P1 #4: Compare empty-count increase (not raw non-empty count!) so --allow-row-delta filtering never false-positives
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

            # Placeholder multiset increase check (supports both v1 placeholder_count and v2 placeholder_counts)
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

            # P1 #2: Check min_len & p10_len collapse in addition to total_chars!
            if min_ratio > 0.0:
                exp_min = expected.get("min_len", 0)
                act_min = actual.get("min_len", 0)
                exp_p10 = expected.get("p10_len", 0)
                act_p10 = actual.get("p10_len", 0)
                if exp_min >= 12 and act_min > 0 and (act_min / exp_min) < min_ratio:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: min row length collapsed {exp_min} -> {act_min} chars ({act_min/exp_min:.1%} < {min_ratio:.0%})",
                    })
                elif exp_p10 >= 12 and act_p10 > 0 and (act_p10 / exp_p10) < min_ratio:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: p10 row length collapsed {exp_p10} -> {act_p10} chars ({act_p10/exp_p10:.1%} < {min_ratio:.0%})",
                    })
                elif expected["total_chars"] >= 20 and delta == 0 and (actual["total_chars"] / expected["total_chars"]) < min_ratio:
                    ratio = actual["total_chars"] / expected["total_chars"]
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: total length shrank {expected['total_chars']} -> {actual['total_chars']} ({ratio:.1%} < {min_ratio:.0%})",
                    })

            if col in imm_set:
                hkey = "sha256_unordered" if (ignore_order or key_col) else "sha256_ordered"
                if actual.get(hkey) != expected.get(hkey):
                    violations.append({
                        "code": "HASH_MISMATCH",
                        "path": d_str,
                        "column": col,
                        "raw_sha256": str(expected.get(hkey, ""))[:12],
                        "out_sha256": str(actual.get(hkey, ""))[:12],
                        "message": f"{d_str}:{col}: HASH_MISMATCH ({str(expected.get(hkey,''))[:12]} != {str(actual.get(hkey,''))[:12]})",
                    })

        if "joint_sha256_unordered" in spec:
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

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "verify",
        "manifest": str(manifest_path),
        "staged": staged,
        "checked_datasets": checked_datasets,
        "checked_protected_files": checked_protected,
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }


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
    """Decode Git C-style quoted/octal-escaped paths (e.g. CJK filenames in patch files)."""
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
    """Parse unified git diff tracking BOTH a_path & b_path (renames/deletions) and per-hunk additions."""
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_hunk_added: List[str] = []

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if cur is not None and cur_hunk_added:
                cur["added_hunks"].append(cur_hunk_added)
            cur_hunk_added = []
            # Fallback parse; refined by --- / +++ / rename from / rename to lines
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
                if p != "/dev/null":
                    cur["path"] = p
                else:
                    cur["path"] = cur["a_path"]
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
    """Heuristic test-weakening scanner with comment filtering, net-skip counting, and multiline swallow detection."""
    findings: List[Dict[str, Any]] = []

    # Net skip counting (ignores comment-only lines & avoids false positives when moving existing skip decorators)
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

    # P1 #5: Multiline Python `except:\n    pass` and JS `catch (e) {\n}` detection across consecutive hunk lines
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


def audit_diff_text(
    diff_text: str,
    *,
    protect_patterns: Sequence[str] = (),
    scan_tests: bool = True,
    all_files: bool = False,
    untracked_files: Sequence[str] = (),
    cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    parsed = parse_unified_diff(diff_text)
    violations: List[Dict[str, Any]] = []

    for f in parsed:
        # P0 #7: Check BOTH a_path (deletions / moves OUT of protected dir!) AND b_path (edits / moves INTO protected dir)
        candidate_paths = []
        for p in (f.get("a_path", ""), f.get("b_path", "")):
            if p and p != "/dev/null" and p not in candidate_paths:
                candidate_paths.append(p)
        matched_any = False
        for cp in candidate_paths:
            rule = matches_protected(cp, protect_patterns)
            if rule:
                matched_any = True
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
            violations.extend(
                scan_lines_for_test_weakening(disp_path, f["added_hunks"], f["added"], f["removed"])
            )

    # P0 #7: Check untracked files inside protected directories (and new untracked test files)
    base_dir = Path(cwd) if cwd else Path.cwd()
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
                lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                violations.extend(scan_lines_for_test_weakening(uf, [lines], lines, []))

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "diff.audit",
        "files_inspected": len(parsed) + len(untracked_files),
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }


def hook_snippet(target: str, manifest: str = DEFAULT_MANIFEST, protect: str = "tests/,eval/,data/raw/") -> str:
    if target == "git":
        # P0 #1 (verify --staged) + P0 #2 (fail-closed when CLI missing unless DIFFSEAL_ALLOW_MISSING=1)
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

$CMD diff audit --staged --protect "{protect}"
if [ -f "{manifest}" ]; then
  $CMD verify --manifest "{manifest}" --staged
fi
"""
    if target == "claude":
        # P0 #3: Official Claude Code Stop hook protocol — invokes `hook claude-stop` (exit 2 + stderr blocks Stop)
        cmd = (
            "sh -c '"
            "if command -v diffseal >/dev/null 2>&1; then CMD=\"diffseal\"; "
            "elif [ -f \"$HOME/.claude/skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 $HOME/.claude/skills/diffseal/scripts/diffseal.py\"; "
            "elif [ -f \"$HOME/.agents/skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 $HOME/.agents/skills/diffseal/scripts/diffseal.py\"; "
            "elif [ -f \"skills/diffseal/scripts/diffseal.py\" ]; then CMD=\"python3 skills/diffseal/scripts/diffseal.py\"; "
            "else echo \"[diffseal] BLOCKED: diffseal CLI not found\" >&2; exit 2; fi; "
            f"$CMD hook claude-stop --manifest \"{manifest}\" --protect \"{protect}\"'"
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
        return f"""## Deterministic Verification Rules (diffseal)
- Never silently drop, truncate, or replace data with placeholders (`[omitted]`, `[redacted]`, `""`). If blocked by policy, stop and print an explicit refusal.
- Before any batch dataset transform, seal inputs (`diffseal seal <file> --key <id> --immutable <col>`); after transforming, run `diffseal data verify <raw> <out> --key <id>` and report the exact exit code and SHA-256.
- Never weaken tests, add skip markers, or modify protected paths (`{protect}`). Run `diffseal diff audit` before claiming completion.
"""
    raise DiffSealError(f"Unknown hook target '{target}'. Choose: git, claude, agents-md")


def install_git_hook(repo_root: Path, content: str, *, dry_run: bool = False, backup: bool = False) -> Dict[str, Any]:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        raise DiffSealError(f"Not a git repository (missing {git_dir})")

    # Respect core.hooksPath if configured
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
    strict_loop: bool = False,
    json_decision: bool = False,
    stdin_text: Optional[str] = None,
) -> int:
    """
    Official Claude Code Stop hook handler:
    - Reads hook payload from stdin and honors `stop_hook_active` loop guard (unless --strict-loop).
    - Audits working tree diff + staged diff + untracked protected files + sealed manifest (if present).
    - Blocks Stop with exit code 2 + concise stderr instructions (or JSON decision block if --json-decision).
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
        # Official loop-guard: allow Claude to stop on repeated Stop hook trigger to prevent infinite loops
        return 0

    violations: List[Dict[str, Any]] = []
    if git_repo_root() is not None:
        wt_diff = read_git_diff(staged=False)
        st_diff = read_git_diff(staged=True)
        untracked = list_untracked_files()
        wt_res = audit_diff_text(wt_diff, protect_patterns=protect_patterns, untracked_files=untracked)
        st_res = audit_diff_text(st_diff, protect_patterns=protect_patterns)
        # Deduplicate identical violations across worktree & staged views
        seen = set()
        for v in [*wt_res["violations"], *st_res["violations"]]:
            sig = (v.get("code"), v.get("path"), v.get("message"))
            if sig not in seen:
                seen.add(sig)
                violations.append(v)

    if manifest_path.is_file():
        m_res = verify_manifest(manifest_path, staged=False)
        violations.extend(m_res["violations"])

    if not violations:
        return 0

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

    # Config check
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

    # Manifest check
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

    # Git hook effective check (respects core.hooksPath + executable bit!)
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

    # Claude Code settings check
    claude_cfg = Path(".claude/settings.json")
    claude_hook = False
    if claude_cfg.is_file():
        claude_hook = "diffseal" in claude_cfg.read_text(encoding="utf-8", errors="ignore")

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
        print(
            f"[SEALED · EXIT 0] {result['manifest']}{ro_str} · "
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
    p = argparse.ArgumentParser(
        prog="diffseal",
        description="Zero-dependency deterministic guardrails against silent AI-agent data stripping and test weakening.",
    )
    p.add_argument("--version", action="version", version=f"diffseal {__version__}")
    p.add_argument("--config", default=None, help=f"Optional config file path (auto-loads {DEFAULT_CONFIG} if present)")
    sub = p.add_subparsers(dest="cmd", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check local environment, config, manifest validity, and effective hooks")
    p_doc.add_argument("--manifest", default=None)
    p_doc.add_argument("--json", action="store_true")

    # data
    p_data = sub.add_parser("data", help="Verify before/after dataset transformations")
    data_sub = p_data.add_subparsers(dest="data_cmd", required=True)
    p_dv = data_sub.add_parser("verify", help="Compare raw dataset against agent-produced output")
    p_dv.add_argument("raw", help="Original input dataset (JSONL/JSON/CSV/TSV)")
    p_dv.add_argument("out", help="Agent-produced output dataset")
    p_dv.add_argument("--format", default="auto", choices=["auto", "jsonl", "json", "csv", "tsv"])
    p_dv.add_argument("--key", default=None, help="Primary key column/dot-path for cross-row alignment and uniqueness check")
    p_dv.add_argument("--require", default=None, help="Comma-separated required non-empty columns/dot-paths")
    p_dv.add_argument("--immutable", default=None, help="Comma-separated SHA-256 locked columns/dot-paths")
    p_dv.add_argument("--ignore-order", action="store_true", default=None, help="Compare immutable columns as multisets (with joint tuple hash)")
    p_dv.add_argument("--allow-row-delta", type=int, default=None, help="Max allowed row count difference (default 0)")
    p_dv.add_argument("--min-len-ratio", type=float, default=None, help="Min retained char length ratio in [0.0, 1.0] (e.g. 0.85)")
    p_dv.add_argument("--no-placeholders", action="store_true", help="Disable placeholder/redaction detection")
    p_dv.add_argument("--no-key-check", action="store_true", help="Allow dropping top-level columns")
    p_dv.add_argument("--json", action="store_true")

    # seal
    p_seal = sub.add_parser("seal", help="Create cryptographic + invariant manifest before an agent runs")
    p_seal.add_argument("datasets", nargs="*", help="Dataset files to seal")
    p_seal.add_argument("--protect", default=None, help="Comma-separated protected files or directories")
    p_seal.add_argument("--key", default=None, help="Primary key column/dot-path for key-bound hashing")
    p_seal.add_argument("--require", default=None, help="Comma-separated required non-empty dataset columns")
    p_seal.add_argument("--immutable", default=None, help="Comma-separated SHA-256 locked dataset columns")
    p_seal.add_argument("--ignore-order", action="store_true", default=None)
    p_seal.add_argument("--min-len-ratio", type=float, default=None)
    p_seal.add_argument("--allow-row-delta", type=int, default=None)
    p_seal.add_argument("--manifest", default=None)
    p_seal.add_argument("--readonly", action="store_true", help="Chmod manifest 0444 after writing")
    p_seal.add_argument("--force", action="store_true", help="Explicitly allow overwriting an existing/readonly manifest")
    p_seal.add_argument("--json", action="store_true")

    # verify
    p_ver = sub.add_parser("verify", help="Verify datasets and protected files against a seal manifest")
    p_ver.add_argument("--manifest", default=None)
    p_ver.add_argument("--staged", action="store_true", help="Verify exact blobs staged in Git index (for pre-commit)")
    p_ver.add_argument("--git-diff", action="store_true", help="Also run diff audit (staged if --staged else working tree)")
    p_ver.add_argument("--json", action="store_true")

    # diff
    p_diff = sub.add_parser("diff", help="Audit git diffs for protected path edits and test weakening")
    diff_sub = p_diff.add_subparsers(dest="diff_cmd", required=True)
    p_da = diff_sub.add_parser("audit", help="Scan git diff or patch file")
    p_da.add_argument("--staged", action="store_true", help="Inspect staged changes (git diff --cached)")
    p_da.add_argument("--base", default=None, help="Compare against git ref/commit (e.g. origin/main)")
    p_da.add_argument("--diff-file", default=None, help="Read unified diff from a file instead of running git")
    p_da.add_argument("--protect", default=None, help="Comma-separated protected paths/globs (e.g. tests/,eval/,data/raw/)")
    p_da.add_argument("--no-test-scan", action="store_true", help="Skip test-weakening scanner")
    p_da.add_argument("--no-untracked", action="store_true", help="Skip scanning untracked working-tree files")
    p_da.add_argument("--all-files", action="store_true", help="Apply skip/assertion/swallow scan to all diff files")
    p_da.add_argument("--json", action="store_true")

    # hook
    p_hook = sub.add_parser("hook", help="Print, install, or execute Git / Claude Code / AGENTS.md guardrails")
    hook_sub = p_hook.add_subparsers(dest="hook_cmd", required=True)
    p_hp = hook_sub.add_parser("print", help="Print ready-to-use hook or instruction snippet")
    p_hp.add_argument("--target", required=True, choices=["git", "claude", "agents-md"])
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

    p_hc = hook_sub.add_parser("claude-stop", help="Run as Claude Code Stop hook (exits 2 + stderr on block)")
    p_hc.add_argument("--manifest", default=None)
    p_hc.add_argument("--protect", default=None)
    p_hc.add_argument("--strict-loop", action="store_true", help="Block even when stop_hook_active is true")
    p_hc.add_argument("--json-decision", action="store_true", help="Output JSON {\"decision\":\"block\"} with exit 0 instead of exit 2")

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = getattr(args, "json", False)

    try:
        cfg = load_config(args.config)
        manifest_default = cfg.get("manifest", DEFAULT_MANIFEST)
        protect_default = ",".join(parse_csv_list(cfg.get("protect"))) or "tests/,eval/,data/raw/"

        if args.cmd == "doctor":
            res = run_doctor(args.manifest or manifest_default, config_path=args.config)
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
                allow_row_delta=args.allow_row_delta if args.allow_row_delta is not None else int(cfg.get("allow_row_delta", 0)),
                min_len_ratio=args.min_len_ratio if args.min_len_ratio is not None else float(cfg.get("min_len_ratio", 0.0)),
                check_placeholders=not args.no_placeholders,
                check_keys=not args.no_key_check,
            )
            return emit(res, as_json)

        if args.cmd == "seal":
            t0 = time.perf_counter()
            prot = parse_csv_list(args.protect if args.protect is not None else cfg.get("protect"))
            if not args.datasets and not prot:
                raise DiffSealError("Provide at least one dataset path or --protect paths to seal.")
            mpath = Path(args.manifest or manifest_default)
            # P0 #5: Refuse to overwrite existing / readonly manifest without --force!
            if mpath.exists() and not args.force:
                kind = "readonly " if not os.access(mpath, os.W_OK) else ""
                raise DiffSealError(f"Existing {kind}manifest found at '{mpath}'. Pass --force to replace it.")
            manifest = build_manifest(
                args.datasets,
                prot,
                require_cols=parse_csv_list(args.require if args.require is not None else cfg.get("require")),
                immutable_cols=parse_csv_list(args.immutable if args.immutable is not None else cfg.get("immutable")),
                key_col=args.key if args.key is not None else cfg.get("key"),
                ignore_order=args.ignore_order if args.ignore_order is not None else bool(cfg.get("ignore_order", False)),
                min_len_ratio=args.min_len_ratio if args.min_len_ratio is not None else float(cfg.get("min_len_ratio", 0.0)),
                allow_row_delta=args.allow_row_delta if args.allow_row_delta is not None else int(cfg.get("allow_row_delta", 0)),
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
                "elapsed_ms": elapsed_ms,
            }, as_json)

        if args.cmd == "verify":
            mpath = Path(args.manifest or manifest_default)
            res = verify_manifest(mpath, staged=args.staged)
            if args.git_diff:
                manifest = json.loads(mpath.read_text(encoding="utf-8"))
                diff_txt = read_git_diff(staged=args.staged)
                untracked = [] if args.staged else list_untracked_files()
                d_res = audit_diff_text(
                    diff_txt,
                    protect_patterns=manifest.get("protected_globs", []),
                    untracked_files=untracked,
                )
                res["diff_files_inspected"] = d_res["files_inspected"]
                res["violations"].extend(d_res["violations"])
                res["ok"] = len(res["violations"]) == 0
            return emit(res, as_json)

        if args.cmd == "diff" and args.diff_cmd == "audit":
            protect_pats = parse_csv_list(args.protect if args.protect is not None else cfg.get("protect"))
            untracked: List[str] = []
            if args.diff_file:
                p = Path(args.diff_file)
                if not p.is_file():
                    raise DiffSealError(f"Diff file not found: {p}")
                diff_txt = p.read_text(encoding="utf-8", errors="replace")
            else:
                diff_txt = read_git_diff(staged=args.staged, base=args.base)
                if not args.staged and not args.base and not args.no_untracked:
                    untracked = list_untracked_files()
            scan_tests = (not args.no_test_scan) if args.no_test_scan else bool(cfg.get("scan_tests", True))
            res = audit_diff_text(
                diff_txt,
                protect_patterns=protect_pats,
                scan_tests=scan_tests,
                all_files=args.all_files,
                untracked_files=untracked,
            )
            return emit(res, as_json)

        if args.cmd == "hook":
            m_arg = args.manifest or manifest_default
            p_arg = args.protect if args.protect is not None else protect_default
            if args.hook_cmd == "print":
                sys.stdout.write(hook_snippet(args.target, manifest=m_arg, protect=p_arg))
                return 0
            if args.hook_cmd == "install":
                snippet = hook_snippet("git", manifest=m_arg, protect=p_arg)
                res = install_git_hook(Path(args.repo), snippet, dry_run=args.dry_run, backup=args.backup)
                return emit(res, as_json)
            if args.hook_cmd == "claude-stop":
                return run_claude_stop_hook(
                    manifest_path=Path(m_arg),
                    protect_patterns=parse_csv_list(p_arg),
                    strict_loop=args.strict_loop,
                    json_decision=args.json_decision,
                )

        raise DiffSealError("Unhandled command")
    except DiffSealError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[diffseal error] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
