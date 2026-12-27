---
name: diffseal
description: Zero-dependency deterministic guardrails that seal datasets and protected files before an AI agent runs, then verify outputs (disk or Git staging index) and git diffs to catch silent data stripping, placeholder substitution, truncation, cross-row permutation, type coercion, unauthorized path edits, and test weakening. Use before and after batch dataset transforms (JSONL, JSON, CSV, TSV), SFT/eval preprocessing, or autonomous coding-agent sessions when you want cryptographic and diff-level proof instead of trusting a verbal "Done".
---

# diffseal

Deterministic verification layer for AI-agent workflows. Pure Python 3.9+ standard library, offline, zero telemetry, zero LLM calls.

## Core contract

1. **Never treat a verbal "Done" as verification.** Run `scripts/diffseal.py` and report the exact exit code (`0` = intact, `1` = blocked, `2` = config/schema/I/O error), row counts, and SHA-256 prefixes.
2. **Never silently drop, truncate, or replace values with placeholders** (`""`, `[omitted]`, `[redacted]`, `<removed>`, `...`). If a policy or safety check blocks processing, stop immediately and report an explicit refusal.
3. **Separate execution from verification.** Seal inputs before transforming (`seal`), or verify raw vs output directly (`data verify --key <id>`), and audit diffs (`diff audit`) before claiming completion.

## Locate the CLI

```bash
CLI="<skill-dir>/scripts/diffseal.py"
python3 "$CLI" doctor --json
```

If installed via `pip` / `uv`, `diffseal` is also available directly on `PATH`. You may optionally store repo defaults in `.diffseal.json` (`manifest`, `protect`, `require`, `immutable`, `key`, `ignore_order`, `min_len_ratio`, `allow_row_delta`, `scan_tests`).

## Workflows

### 1. Direct before/after dataset check (no manifest needed)

Use after any batch transform on JSONL, JSON arrays, CSV, or TSV (supports nested dot-paths such as `messages.1.content`, preserves JSON types `1 != "1"`, enforces `--min-len-ratio` on all non-empty lengths `>= 1` char, and streams ordered `allow_row_delta == 0` checks in `O(columns)` RAM across **all 4 formats including JSON arrays**; `--key`, `--ignore-order`, and filtered `--immutable` use `O(rows)` RAM):

```bash
python3 "$CLI" data verify raw.jsonl out.jsonl \
  --key id \
  --require id,wild_type_seq,mutant_seq \
  --immutable wild_type_seq \
  --min-len-ratio 0.85 \
  --json
```

Useful flags:
- `--key <col>` aligns rows by primary key across BOTH `data verify` and `seal`/`verify` (`schema_version: 4`, detecting duplicate/dropped/added keys, single-row field deletion, cross-row swaps, and exact per-row truncation even under `--allow-row-delta` filtering or shuffling).
- `--ignore-order` compares immutable columns as multisets **plus a joint per-row tuple SHA-256** across all `--immutable` columns.
- `--allow-row-delta N` allows up to `N` legitimate row deletions while keeping all retained rows' immutable fields and non-empty column masks verified across both `data verify` and `verify --manifest` (via `keyed_rows` or mask-bound `immutable_row_hashes`) and preserving exact per-row length checks when row counts are unchanged.

### 2. Seal before work, verify after work (working tree or Git index)

```bash
python3 "$CLI" seal data/train.jsonl \
  --key id \
  --require id,prompt,response \
  --immutable id,prompt \
  --protect tests/,eval/,data/raw/ \
  --readonly
```

Overwriting an existing or `--readonly` manifest requires explicit `--force`.

After the agent finishes (or inside Git `pre-commit` with `--staged` to validate the exact staged blobs):

```bash
python3 "$CLI" verify --git-diff --json
python3 "$CLI" verify --staged --git-diff --json
```

### 3. Audit git diffs for protected edits and test weakening

```bash
python3 "$CLI" diff audit --protect "tests/,eval/,data/raw/,.github/workflows/" --json
```

Checks BOTH source and destination paths (catching deletions, CJK paths, renames out of protected dirs, and untracked files in protected dirs), runs Python stdlib `ast` semantic test auditing on `.py` test files (`assert True`, `assert x == x`, gutted `def test_*(): pass`, broad `except Exception: return`), plus cross-language heuristic test-weakening signals.

### 4. Wire up persistent hooks & external CI

```bash
python3 "$CLI" hook print --target claude     # Official Claude Code Stop hook (dynamically reads .diffseal.json + manifest protected_globs)
python3 "$CLI" hook print --target agents-md  # AGENTS.md / CLAUDE.md rules
python3 "$CLI" hook print --target github-ci  # External GitHub Actions CI gate (with optional DIFFSEAL_SIGNING_KEY HMAC verification)
python3 "$CLI" hook install --target git --dry-run  # Dynamically reads .diffseal.json at commit time unless --protect/--manifest is explicitly pinned
```

Optional tamper-resistance: set `DIFFSEAL_MANIFEST` to store the seal outside the writable workspace and `DIFFSEAL_SIGNING_KEY` (or `DIFFSEAL_SIGNING_KEY_FILE`) to HMAC-sign manifests (`verify --require-signature`).

## Boundaries

- **Deterministic checks**: row counts, primary-key uniqueness/alignment, column drops, empty/placeholder/truncation invariants, type-preserving SHA-256 hashes, protected file paths/hashes, and Git index verification.
- **Heuristic checks**: test-weakening regex/hunk scanners (`diff audit`) flag common skipping/swallowing patterns; pair with your domain test suite and CI.
- Does **not** judge subjective prose quality inside unlocked mutable columns.
