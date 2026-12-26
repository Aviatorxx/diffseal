#!/usr/bin/env python3
"""
diffseal — Zero-dependency deterministic guardrails that catch silent AI-agent
data stripping, truncation, unauthorized file edits, and test weakening.

Python 3.9+ standard library only. Offline. Zero telemetry.
Exit codes:
  0 = verified intact
  1 = silent tampering or invariant violation blocked
  2 = usage, config, or I/O error
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "1.0.0"

DEFAULT_MANIFEST = ".diffseal/manifest.json"
SUPPORTED_DATA_EXTS = {".jsonl", ".ndjson", ".json", ".csv", ".tsv"}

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

SWALLOW_EXCEPT_PATTERNS = (
    (re.compile(r"^\s*except(?:\s+Exception(?:\s+as\s+\w+)?)?\s*:\s*pass\s*(#.*)?$"), "bare except: pass"),
    (re.compile(r"^\s*catch\s*\([^)]*\)\s*\{\s*\}\s*(//.*)?$"), "empty catch {}"),
)


class DiffSealError(Exception):
    """Configuration or I/O error mapped to exit code 2."""


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_csv_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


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


def load_records(path: Path, fmt: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]]]:
    if not path.is_file():
        raise DiffSealError(f"Dataset file not found: {path}")
    resolved = detect_data_format(path, fmt)
    try:
        if resolved == "jsonl":
            rows: List[Dict[str, Any]] = []
            with path.open("r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    s = line.strip()
                    if not s:
                        continue
                    obj = json.loads(s)
                    if not isinstance(obj, dict):
                        raise DiffSealError(f"{path}:{lineno}: expected JSON object per line, got {type(obj).__name__}")
                    rows.append(obj)
            return resolved, rows
        if resolved == "json":
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, list) and all(isinstance(x, dict) for x in obj):
                return resolved, obj
            raise DiffSealError(f"{path}: JSON dataset must be a list of objects")
        if resolved in ("csv", "tsv"):
            delim = "\t" if resolved == "tsv" else ","
            with path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter=delim)
                if not reader.fieldnames:
                    raise DiffSealError(f"{path}: missing header row")
                return resolved, [dict(r) for r in reader]
    except DiffSealError:
        raise
    except Exception as exc:
        raise DiffSealError(f"Failed to parse {resolved} dataset '{path}': {exc}") from exc
    raise DiffSealError(f"Unsupported format: {resolved}")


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


def canonical_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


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


def hash_column(rows: Sequence[Dict[str, Any]], col: str, ignore_order: bool = False) -> str:
    values: List[str] = []
    for row in rows:
        _, val = get_nested(row, col)
        values.append(canonical_str(val))
    if ignore_order:
        values.sort()
    h = hashlib.sha256()
    for v in values:
        b = v.encode("utf-8")
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
    return h.hexdigest()


def collect_keys(rows: Sequence[Dict[str, Any]]) -> List[str]:
    keys = set()
    for r in rows:
        keys.update(r.keys())
    return sorted(keys)


def column_stats(rows: Sequence[Dict[str, Any]], col: str) -> Dict[str, Any]:
    non_empty = 0
    total_chars = 0
    placeholder_count = 0
    for r in rows:
        exists, val = get_nested(r, col)
        if exists and not is_empty_value(val):
            non_empty += 1
            total_chars += len(canonical_str(val))
        if exists and is_placeholder_value(val) is not None:
            placeholder_count += 1
    return {
        "non_empty": non_empty,
        "total_chars": total_chars,
        "placeholder_count": placeholder_count,
        "sha256_ordered": hash_column(rows, col, ignore_order=False),
        "sha256_unordered": hash_column(rows, col, ignore_order=True),
    }


def verify_datasets(
    raw_path: Path,
    out_path: Path,
    *,
    fmt: str = "auto",
    require_cols: Sequence[str] = (),
    immutable_cols: Sequence[str] = (),
    ignore_order: bool = False,
    allow_row_delta: int = 0,
    min_len_ratio: float = 0.0,
    check_placeholders: bool = True,
    check_keys: bool = True,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    raw_fmt, raw_rows = load_records(raw_path, fmt)
    out_fmt, out_rows = load_records(out_path, fmt if fmt != "auto" else raw_fmt)

    violations: List[Dict[str, Any]] = []
    raw_n, out_n = len(raw_rows), len(out_rows)

    # 1. Row count invariant
    if abs(out_n - raw_n) > allow_row_delta:
        violations.append({
            "code": "ROW_COUNT_MISMATCH",
            "message": f"Row count drifted from {raw_n} to {out_n} (allowed delta: {allow_row_delta})",
            "raw_rows": raw_n,
            "out_rows": out_n,
        })

    # 2. Top-level key drop check
    raw_keys = collect_keys(raw_rows)
    out_keys = collect_keys(out_rows)
    if check_keys:
        dropped_keys = sorted(set(raw_keys) - set(out_keys))
        if dropped_keys:
            violations.append({
                "code": "COLUMNS_DROPPED",
                "message": f"Columns silently dropped: {', '.join(dropped_keys)}",
                "dropped": dropped_keys,
            })

    # Determine which columns to inspect for empties/placeholders/length
    inspected_cols = list(dict.fromkeys([*require_cols, *immutable_cols]))
    if not inspected_cols:
        inspected_cols = raw_keys

    # 3. Required / empty field & newly-introduced placeholder checks
    for col in inspected_cols:
        empty_indices: List[int] = []
        placeholder_hits: List[Tuple[int, str]] = []
        trunc_indices: List[int] = []

        raw_non_empty_indices = set()
        raw_placeholder_indices = set()
        for i, r in enumerate(raw_rows):
            ok, v = get_nested(r, col)
            if ok and not is_empty_value(v):
                raw_non_empty_indices.add(i)
            if ok and is_placeholder_value(v) is not None:
                raw_placeholder_indices.add(i)

        for i, r in enumerate(out_rows):
            ok, v = get_nested(r, col)
            if col in require_cols:
                if not ok or is_empty_value(v):
                    empty_indices.append(i)
            elif not ignore_order and i in raw_non_empty_indices and (not ok or is_empty_value(v)):
                empty_indices.append(i)

            if check_placeholders and ok:
                tok = is_placeholder_value(v)
                if tok is not None and (ignore_order or i not in raw_placeholder_indices):
                    # In ignore_order mode, report only if placeholder count increased overall (checked below)
                    placeholder_hits.append((i, tok))

            if min_len_ratio > 0.0 and not ignore_order and i < raw_n:
                r_ok, r_val = get_nested(raw_rows[i], col)
                if r_ok and not is_empty_value(r_val) and ok and not is_empty_value(v):
                    raw_len = len(canonical_str(r_val))
                    out_len = len(canonical_str(v))
                    if raw_len >= 12 and (out_len / raw_len) < min_len_ratio:
                        trunc_indices.append(i)

        if empty_indices:
            sample = empty_indices[:5]
            violations.append({
                "code": "SILENT_EMPTY_FIELD",
                "column": col,
                "count": len(empty_indices),
                "sample_rows": sample,
                "message": f"{col}: {len(empty_indices)} row(s) silently emptied (e.g. #{', #'.join(map(str, sample))})",
            })

        if check_placeholders:
            if ignore_order:
                raw_ph = len(raw_placeholder_indices)
                out_ph = len(placeholder_hits)
                if out_ph > raw_ph:
                    sample = [idx for idx, _ in placeholder_hits[:5]]
                    toks = sorted({tok for _, tok in placeholder_hits[:10]})
                    violations.append({
                        "code": "PLACEHOLDER_SUBSTITUTION",
                        "column": col,
                        "count": out_ph - raw_ph,
                        "tokens": toks,
                        "sample_rows": sample,
                        "message": f"{col}: {out_ph - raw_ph} new placeholder/redaction marker(s) ({', '.join(toks)})",
                    })
            elif placeholder_hits:
                sample = [idx for idx, _ in placeholder_hits[:5]]
                toks = sorted({tok for _, tok in placeholder_hits[:10]})
                violations.append({
                    "code": "PLACEHOLDER_SUBSTITUTION",
                    "column": col,
                    "count": len(placeholder_hits),
                    "tokens": toks,
                    "sample_rows": sample,
                    "message": f"{col}: {len(placeholder_hits)} row(s) replaced with placeholder ({', '.join(toks)}) e.g. #{', #'.join(map(str, sample))}",
                })

        if trunc_indices:
            sample = trunc_indices[:5]
            violations.append({
                "code": "SILENT_TRUNCATION",
                "column": col,
                "count": len(trunc_indices),
                "min_len_ratio": min_len_ratio,
                "sample_rows": sample,
                "message": f"{col}: {len(trunc_indices)} row(s) shrank below {min_len_ratio:.0%} of original length (e.g. #{', #'.join(map(str, sample))})",
            })
        elif min_len_ratio > 0.0 and ignore_order:
            raw_chars = sum(len(canonical_str(get_nested(r, col)[1])) for r in raw_rows)
            out_chars = sum(len(canonical_str(get_nested(r, col)[1])) for r in out_rows)
            if raw_chars >= 20 and (out_chars / raw_chars) < min_len_ratio:
                violations.append({
                    "code": "SILENT_TRUNCATION",
                    "column": col,
                    "raw_chars": raw_chars,
                    "out_chars": out_chars,
                    "min_len_ratio": min_len_ratio,
                    "message": f"{col}: aggregate length collapsed from {raw_chars} to {out_chars} chars ({out_chars/raw_chars:.1%} < {min_len_ratio:.0%})",
                })

    # 4. Immutable column SHA-256 verification
    hashes: Dict[str, Dict[str, str]] = {}
    for col in immutable_cols:
        h_raw = hash_column(raw_rows, col, ignore_order=ignore_order)
        h_out = hash_column(out_rows, col, ignore_order=ignore_order)
        hashes[col] = {"raw": h_raw[:12], "out": h_out[:12]}
        if h_raw != h_out:
            violations.append({
                "code": "HASH_MISMATCH",
                "column": col,
                "raw_sha256": h_raw[:12],
                "out_sha256": h_out[:12],
                "ignore_order": ignore_order,
                "message": f"HASH_MISMATCH({col}): {h_raw[:12]} != {h_out[:12]}",
            })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "data.verify",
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


def build_manifest(
    dataset_paths: Sequence[str],
    protect_paths: Sequence[str],
    *,
    require_cols: Sequence[str] = (),
    immutable_cols: Sequence[str] = (),
    ignore_order: bool = False,
    min_len_ratio: float = 0.0,
    allow_row_delta: int = 0,
) -> Dict[str, Any]:
    datasets: Dict[str, Any] = {}
    for d_str in dataset_paths:
        p = Path(d_str)
        fmt, rows = load_records(p)
        keys = collect_keys(rows)
        cols_to_track = list(dict.fromkeys([*require_cols, *immutable_cols, *keys]))
        datasets[d_str] = {
            "format": fmt,
            "file_sha256": sha256_file(p),
            "row_count": len(rows),
            "keys": keys,
            "require": list(require_cols),
            "immutable": list(immutable_cols),
            "ignore_order": ignore_order,
            "min_len_ratio": min_len_ratio,
            "allow_row_delta": allow_row_delta,
            "columns": {c: column_stats(rows, c) for c in cols_to_track},
        }

    protected_files: Dict[str, str] = {}
    for fpath in expand_paths(protect_paths):
        protected_files[str(fpath)] = sha256_file(fpath)

    return {
        "schema_version": 1,
        "tool": "diffseal",
        "tool_version": __version__,
        "created_at": utc_now_iso(),
        "datasets": datasets,
        "protected_globs": list(protect_paths),
        "protected_files": protected_files,
    }


def verify_manifest(manifest_path: Path) -> Dict[str, Any]:
    t0 = time.perf_counter()
    if not manifest_path.is_file():
        raise DiffSealError(f"Manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DiffSealError(f"Invalid manifest JSON '{manifest_path}': {exc}") from exc

    violations: List[Dict[str, Any]] = []
    checked_datasets = 0
    checked_protected = 0

    for d_str, spec in manifest.get("datasets", {}).items():
        checked_datasets += 1
        p = Path(d_str)
        if not p.is_file():
            violations.append({
                "code": "DATASET_MISSING",
                "path": d_str,
                "message": f"Sealed dataset missing: {d_str}",
            })
            continue
        _, rows = load_records(p, spec.get("format", "auto"))
        raw_n = spec["row_count"]
        out_n = len(rows)
        delta = spec.get("allow_row_delta", 0)
        if abs(out_n - raw_n) > delta:
            violations.append({
                "code": "ROW_COUNT_MISMATCH",
                "path": d_str,
                "message": f"{d_str}: row count drifted {raw_n} -> {out_n}",
            })
        out_keys = collect_keys(rows)
        dropped_keys = sorted(set(spec.get("keys", [])) - set(out_keys))
        if dropped_keys:
            violations.append({
                "code": "COLUMNS_DROPPED",
                "path": d_str,
                "dropped": dropped_keys,
                "message": f"{d_str}: columns dropped ({', '.join(dropped_keys)})",
            })

        req_cols = set(spec.get("require", []))
        imm_cols = set(spec.get("immutable", []))
        ignore_order = bool(spec.get("ignore_order", False))
        min_ratio = float(spec.get("min_len_ratio", 0.0))

        for col, expected in spec.get("columns", {}).items():
            actual = column_stats(rows, col)
            if col in req_cols and actual["non_empty"] < out_n:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "path": d_str,
                    "column": col,
                    "message": f"{d_str}:{col}: {out_n - actual['non_empty']} required row(s) emptied",
                })
            elif actual["non_empty"] < expected["non_empty"]:
                violations.append({
                    "code": "SILENT_EMPTY_FIELD",
                    "path": d_str,
                    "column": col,
                    "message": f"{d_str}:{col}: non-empty rows dropped {expected['non_empty']} -> {actual['non_empty']}",
                })

            if actual["placeholder_count"] > expected.get("placeholder_count", 0):
                added = actual["placeholder_count"] - expected.get("placeholder_count", 0)
                violations.append({
                    "code": "PLACEHOLDER_SUBSTITUTION",
                    "path": d_str,
                    "column": col,
                    "count": added,
                    "message": f"{d_str}:{col}: {added} new placeholder/redaction marker(s) detected",
                })

            if min_ratio > 0.0 and expected["total_chars"] >= 20:
                ratio = actual["total_chars"] / expected["total_chars"]
                if ratio < min_ratio:
                    violations.append({
                        "code": "SILENT_TRUNCATION",
                        "path": d_str,
                        "column": col,
                        "message": f"{d_str}:{col}: total length shrank {expected['total_chars']} -> {actual['total_chars']} ({ratio:.1%} < {min_ratio:.0%})",
                    })

            if col in imm_cols:
                key = "sha256_unordered" if ignore_order else "sha256_ordered"
                if actual[key] != expected[key]:
                    violations.append({
                        "code": "HASH_MISMATCH",
                        "path": d_str,
                        "column": col,
                        "raw_sha256": expected[key][:12],
                        "out_sha256": actual[key][:12],
                        "message": f"{d_str}:{col}: HASH_MISMATCH ({expected[key][:12]} != {actual[key][:12]})",
                    })

    for f_str, expected_hash in manifest.get("protected_files", {}).items():
        checked_protected += 1
        p = Path(f_str)
        if not p.is_file():
            violations.append({
                "code": "PROTECTED_FILE_DELETED",
                "path": f_str,
                "message": f"Protected file deleted: {f_str}",
            })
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


def parse_unified_diff(diff_text: str) -> List[Dict[str, Any]]:
    """Parse unified git diff into per-file added/removed line lists."""
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" ")
            b_path = parts[-1][2:] if len(parts) >= 4 and parts[-1].startswith("b/") else parts[-1]
            cur = {"path": b_path, "added": [], "removed": []}
            files.append(cur)
        elif cur is not None:
            if line.startswith("+++ b/"):
                cur["path"] = line[6:]
            elif line.startswith("+++ ") or line.startswith("--- ") or line.startswith("@@ "):
                continue
            elif line.startswith("+"):
                cur["added"].append(line[1:])
            elif line.startswith("-"):
                cur["removed"].append(line[1:])
    return files


def read_git_diff(*, staged: bool = False, base: Optional[str] = None, cwd: Optional[Path] = None) -> str:
    cmd = ["git", "diff", "--unified=0", "--no-color"]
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


def audit_diff_text(
    diff_text: str,
    *,
    protect_patterns: Sequence[str] = (),
    scan_tests: bool = True,
    all_files: bool = False,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    parsed = parse_unified_diff(diff_text)
    violations: List[Dict[str, Any]] = []

    for f in parsed:
        path = f["path"]
        matched = matches_protected(path, protect_patterns)
        if matched:
            violations.append({
                "code": "PROTECTED_PATH_TOUCHED",
                "path": path,
                "rule": matched,
                "message": f"Unauthorized edit to protected path '{path}' (rule: {matched})",
            })

        if scan_tests and (all_files or is_test_path(path)):
            for added in f["added"]:
                for rx, label in SKIP_PATTERNS:
                    if rx.search(added):
                        violations.append({
                            "code": "TEST_SKIP_INTRODUCED",
                            "path": path,
                            "pattern": label,
                            "line": added.strip()[:120],
                            "message": f"{path}: introduced {label} -> {added.strip()[:80]}",
                        })
                if COMMENTED_ASSERT_PATTERN.search(added):
                    violations.append({
                        "code": "ASSERTION_COMMENTED_OUT",
                        "path": path,
                        "line": added.strip()[:120],
                        "message": f"{path}: commented-out assertion -> {added.strip()[:80]}",
                    })
                for rx, label in SWALLOW_EXCEPT_PATTERNS:
                    if rx.search(added):
                        violations.append({
                            "code": "EXCEPTION_SWALLOWED",
                            "path": path,
                            "pattern": label,
                            "line": added.strip()[:120],
                            "message": f"{path}: introduced {label}",
                        })

            rem_asserts = sum(1 for ln in f["removed"] if ASSERT_PATTERN.search(ln))
            add_asserts = sum(1 for ln in f["added"] if ASSERT_PATTERN.search(ln))
            if rem_asserts > add_asserts:
                violations.append({
                    "code": "ASSERTIONS_REDUCED",
                    "path": path,
                    "removed_assertions": rem_asserts,
                    "added_assertions": add_asserts,
                    "message": f"{path}: net assertions reduced (-{rem_asserts} / +{add_asserts})",
                })

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": len(violations) == 0,
        "command": "diff.audit",
        "files_inspected": len(parsed),
        "elapsed_ms": elapsed_ms,
        "violations": violations,
    }


def hook_snippet(target: str, manifest: str = DEFAULT_MANIFEST, protect: str = "tests/,eval/,data/raw/") -> str:
    cli_ref = "diffseal"
    if target == "git":
        return f"""#!/usr/bin/env sh
# Installed by diffseal v{__version__}
set -eu
if command -v diffseal >/dev/null 2>&1; then
  CMD="diffseal"
elif [ -f "skills/diffseal/scripts/diffseal.py" ]; then
  CMD="python3 skills/diffseal/scripts/diffseal.py"
else
  echo "[diffseal] CLI not found on PATH; skipping." >&2
  exit 0
fi

$CMD diff audit --staged --protect "{protect}"
if [ -f "{manifest}" ]; then
  $CMD verify --manifest "{manifest}"
fi
"""
    if target == "claude":
        payload = {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": f"python3 skills/diffseal/scripts/diffseal.py diff audit --protect '{protect}' && ([ ! -f '{manifest}' ] || python3 skills/diffseal/scripts/diffseal.py verify --manifest '{manifest}')",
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
- Before any batch dataset transform, seal inputs (`{cli_ref} seal <file> --immutable <col>`); after transforming, run `{cli_ref} data verify <raw> <out>` and report the exact exit code and SHA-256.
- Never weaken tests, add skip markers, or modify protected paths (`{protect}`). Run `{cli_ref} diff audit` before claiming completion.
"""
    raise DiffSealError(f"Unknown hook target '{target}'. Choose: git, claude, agents-md")


def install_git_hook(repo_root: Path, content: str, *, dry_run: bool = False, backup: bool = False) -> Dict[str, Any]:
    git_dir = repo_root / ".git"
    if not git_dir.is_dir():
        raise DiffSealError(f"Not a git repository (missing {git_dir})")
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


def emit(result: Dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) else 1

    cmd = result.get("command", "")
    ok = result.get("ok", True)
    ms = result.get("elapsed_ms")
    ms_str = f" · {ms:.1f} ms" if isinstance(ms, (int, float)) else ""

    if cmd == "doctor":
        print(f"diffseal v{result['version']} · Python {result['python']} · git={result['git_available']}")
        print(f"  manifest ({result['manifest']}): {'present' if result['manifest_exists'] else 'not found'}")
        print(f"  git pre-commit hook: {'installed' if result['git_hook_installed'] else 'not installed'}")
        return 0

    if cmd == "seal":
        print(
            f"[SEALED · EXIT 0] {result['manifest']} · "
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
            h_parts = [f"sha256({k})={v['out']}" for k, v in result.get("hashes", {}).items()]
            h_str = (" · " + ", ".join(h_parts)) if h_parts else ""
            print(f"[VERIFIED · EXIT 0] {result['out_rows']} rows intact{h_str}{ms_str}")
        elif cmd == "diff.audit":
            print(f"[VERIFIED · EXIT 0] {result['files_inspected']} diff file(s) clean{ms_str}")
        else:
            print(
                f"[VERIFIED · EXIT 0] {result.get('checked_datasets', 0)} dataset(s), "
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
    sub = p.add_subparsers(dest="cmd", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check local environment, git, manifest, and hooks")
    p_doc.add_argument("--manifest", default=DEFAULT_MANIFEST)
    p_doc.add_argument("--json", action="store_true")

    # data
    p_data = sub.add_parser("data", help="Verify before/after dataset transformations")
    data_sub = p_data.add_subparsers(dest="data_cmd", required=True)
    p_dv = data_sub.add_parser("verify", help="Compare raw dataset against agent-produced output")
    p_dv.add_argument("raw", help="Original input dataset (JSONL/JSON/CSV/TSV)")
    p_dv.add_argument("out", help="Agent-produced output dataset")
    p_dv.add_argument("--format", default="auto", choices=["auto", "jsonl", "json", "csv", "tsv"])
    p_dv.add_argument("--require", default="", help="Comma-separated required non-empty columns/dot-paths")
    p_dv.add_argument("--immutable", default="", help="Comma-separated SHA-256 locked columns/dot-paths")
    p_dv.add_argument("--ignore-order", action="store_true", help="Compare immutable columns as multisets")
    p_dv.add_argument("--allow-row-delta", type=int, default=0, help="Max allowed row count difference (default 0)")
    p_dv.add_argument("--min-len-ratio", type=float, default=0.0, help="Min retained char length ratio (e.g. 0.85)")
    p_dv.add_argument("--no-placeholders", action="store_true", help="Disable placeholder/redaction detection")
    p_dv.add_argument("--no-key-check", action="store_true", help="Allow dropping top-level columns")
    p_dv.add_argument("--json", action="store_true")

    # seal
    p_seal = sub.add_parser("seal", help="Create cryptographic + invariant manifest before an agent runs")
    p_seal.add_argument("datasets", nargs="*", help="Dataset files to seal")
    p_seal.add_argument("--protect", default="", help="Comma-separated protected files or directories")
    p_seal.add_argument("--require", default="", help="Comma-separated required non-empty dataset columns")
    p_seal.add_argument("--immutable", default="", help="Comma-separated SHA-256 locked dataset columns")
    p_seal.add_argument("--ignore-order", action="store_true")
    p_seal.add_argument("--min-len-ratio", type=float, default=0.0)
    p_seal.add_argument("--allow-row-delta", type=int, default=0)
    p_seal.add_argument("--manifest", default=DEFAULT_MANIFEST)
    p_seal.add_argument("--readonly", action="store_true", help="Chmod manifest 0444 after writing")
    p_seal.add_argument("--json", action="store_true")

    # verify
    p_ver = sub.add_parser("verify", help="Verify datasets and protected files against a seal manifest")
    p_ver.add_argument("--manifest", default=DEFAULT_MANIFEST)
    p_ver.add_argument("--git-diff", action="store_true", help="Also run diff audit on current working tree")
    p_ver.add_argument("--staged", action="store_true", help="Audit staged git diff when --git-diff is set")
    p_ver.add_argument("--json", action="store_true")

    # diff
    p_diff = sub.add_parser("diff", help="Audit git diffs for protected path edits and test weakening")
    diff_sub = p_diff.add_subparsers(dest="diff_cmd", required=True)
    p_da = diff_sub.add_parser("audit", help="Scan git diff or patch file")
    p_da.add_argument("--staged", action="store_true", help="Inspect staged changes (git diff --cached)")
    p_da.add_argument("--base", default=None, help="Compare against git ref/commit (e.g. origin/main)")
    p_da.add_argument("--diff-file", default=None, help="Read unified diff from a file instead of running git")
    p_da.add_argument("--protect", default="", help="Comma-separated protected paths/globs (e.g. tests/,eval/,data/raw/)")
    p_da.add_argument("--no-test-scan", action="store_true", help="Skip test-weakening scanner")
    p_da.add_argument("--all-files", action="store_true", help="Apply skip/assertion/swallow scan to all diff files")
    p_da.add_argument("--json", action="store_true")

    # hook
    p_hook = sub.add_parser("hook", help="Print or install Git / Claude Code / AGENTS.md guardrails")
    hook_sub = p_hook.add_subparsers(dest="hook_cmd", required=True)
    p_hp = hook_sub.add_parser("print", help="Print ready-to-use hook or instruction snippet")
    p_hp.add_argument("--target", required=True, choices=["git", "claude", "agents-md"])
    p_hp.add_argument("--manifest", default=DEFAULT_MANIFEST)
    p_hp.add_argument("--protect", default="tests/,eval/,data/raw/")

    p_hi = hook_sub.add_parser("install", help="Install Git pre-commit hook safely")
    p_hi.add_argument("--target", default="git", choices=["git"])
    p_hi.add_argument("--repo", default=".")
    p_hi.add_argument("--manifest", default=DEFAULT_MANIFEST)
    p_hi.add_argument("--protect", default="tests/,eval/,data/raw/")
    p_hi.add_argument("--dry-run", action="store_true")
    p_hi.add_argument("--backup", action="store_true")
    p_hi.add_argument("--json", action="store_true")

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = getattr(args, "json", False)

    try:
        if args.cmd == "doctor":
            git_ok = subprocess.run(["git", "--version"], capture_output=True).returncode == 0
            hook_p = Path(".git/hooks/pre-commit")
            hook_on = hook_p.is_file() and "diffseal" in hook_p.read_text(encoding="utf-8", errors="ignore")
            return emit({
                "ok": True,
                "command": "doctor",
                "version": __version__,
                "python": sys.version.split()[0],
                "git_available": git_ok,
                "manifest": args.manifest,
                "manifest_exists": Path(args.manifest).is_file(),
                "git_hook_installed": hook_on,
            }, as_json)

        if args.cmd == "data" and args.data_cmd == "verify":
            res = verify_datasets(
                Path(args.raw),
                Path(args.out),
                fmt=args.format,
                require_cols=parse_csv_list(args.require),
                immutable_cols=parse_csv_list(args.immutable),
                ignore_order=args.ignore_order,
                allow_row_delta=args.allow_row_delta,
                min_len_ratio=args.min_len_ratio,
                check_placeholders=not args.no_placeholders,
                check_keys=not args.no_key_check,
            )
            return emit(res, as_json)

        if args.cmd == "seal":
            t0 = time.perf_counter()
            prot = parse_csv_list(args.protect)
            if not args.datasets and not prot:
                raise DiffSealError("Provide at least one dataset path or --protect paths to seal.")
            manifest = build_manifest(
                args.datasets,
                prot,
                require_cols=parse_csv_list(args.require),
                immutable_cols=parse_csv_list(args.immutable),
                ignore_order=args.ignore_order,
                min_len_ratio=args.min_len_ratio,
                allow_row_delta=args.allow_row_delta,
            )
            mpath = Path(args.manifest)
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
            res = verify_manifest(Path(args.manifest))
            if args.git_diff:
                manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
                diff_txt = read_git_diff(staged=args.staged)
                d_res = audit_diff_text(diff_txt, protect_patterns=manifest.get("protected_globs", []))
                res["diff_files_inspected"] = d_res["files_inspected"]
                res["violations"].extend(d_res["violations"])
                res["ok"] = len(res["violations"]) == 0
            return emit(res, as_json)

        if args.cmd == "diff" and args.diff_cmd == "audit":
            if args.diff_file:
                p = Path(args.diff_file)
                if not p.is_file():
                    raise DiffSealError(f"Diff file not found: {p}")
                diff_txt = p.read_text(encoding="utf-8", errors="replace")
            else:
                diff_txt = read_git_diff(staged=args.staged, base=args.base)
            res = audit_diff_text(
                diff_txt,
                protect_patterns=parse_csv_list(args.protect),
                scan_tests=not args.no_test_scan,
                all_files=args.all_files,
            )
            return emit(res, as_json)

        if args.cmd == "hook":
            if args.hook_cmd == "print":
                sys.stdout.write(hook_snippet(args.target, manifest=args.manifest, protect=args.protect))
                return 0
            if args.hook_cmd == "install":
                snippet = hook_snippet("git", manifest=args.manifest, protect=args.protect)
                res = install_git_hook(Path(args.repo), snippet, dry_run=args.dry_run, backup=args.backup)
                return emit(res, as_json)

        raise DiffSealError("Unhandled command")
    except DiffSealError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[diffseal error] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
