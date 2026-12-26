---
name: diffseal
description: Zero-dependency deterministic guardrails that seal datasets and protected files before an AI agent runs, then verify outputs and git diffs to catch silent data stripping, placeholder substitution, truncation, unauthorized path edits, and test weakening. Use before and after batch dataset transforms (JSONL, JSON, CSV, TSV), SFT/eval preprocessing, or autonomous coding-agent sessions when you want cryptographic and diff-level proof instead of trusting a verbal "Done".
---

# diffseal

Deterministic verification layer for AI-agent workflows. Pure Python 3.9+ standard library, offline, zero telemetry, zero LLM calls.

## Core contract

1. **Never treat a verbal "Done" as verification.** Run `scripts/diffseal.py` and report the exact exit code (`0` = intact, `1` = blocked, `2` = error), row counts, and SHA-256 prefixes.
2. **Never silently drop, truncate, or replace values with placeholders** (`""`, `[omitted]`, `[redacted]`, `<removed>`, `...`). If a policy or safety check blocks processing, stop immediately and report an explicit refusal.
3. **Separate execution from verification.** Seal inputs before transforming (`seal`), or verify raw vs output directly (`data verify`), and audit diffs (`diff audit`) before claiming completion.

## Locate the CLI

```bash
CLI="<skill-dir>/scripts/diffseal.py"
python3 "$CLI" doctor
```

If installed via `pip` / `uv`, `diffseal` is also available directly on `PATH`.

## Workflows

### 1. Direct before/after dataset check (no manifest needed)

Use after any batch transform on JSONL, JSON arrays, CSV, or TSV (supports nested dot-paths such as `messages.1.content`):

```bash
python3 "$CLI" data verify raw.jsonl out.jsonl \
  --require id,wild_type_seq,mutant_seq \
  --immutable wild_type_seq \
  --min-len-ratio 0.85 \
  --json
```

Useful flags:
- `--ignore-order` when shuffling or re-sorting rows is expected (switches immutable SHA-256 to a sorted multiset hash).
- `--allow-row-delta N` when intentional filtering is bounded by `N` rows.
- `--no-placeholders` only if placeholder tokens are intentionally introduced.

### 2. Seal before work, verify after work

Before an agent touches datasets or a repository:

```bash
python3 "$CLI" seal data/train.jsonl \
  --require id,prompt,response \
  --immutable id \
  --protect tests/,eval/,data/raw/ \
  --readonly
```

After the agent finishes:

```bash
python3 "$CLI" verify --git-diff --json
```

### 3. Audit git diffs for silent test weakening or protected edits

```bash
python3 "$CLI" diff audit --protect "tests/,eval/,data/raw/,.github/workflows/" --json
```

Catches:
- Unauthorized edits to protected directories/files
- Newly introduced skip/ignore markers (`@pytest.mark.skip`, `it.skip(`, `t.Skip(`, `#[ignore]`)
- Net reduction in assertions (`assert`, `expect(`, `assert_eq!`)
- Commented-out assertions and empty exception swallowing (`except: pass`, `catch {}`)

### 4. Wire up persistent hooks

```bash
python3 "$CLI" hook print --target claude     # .claude/settings.json Stop hook
python3 "$CLI" hook print --target agents-md  # AGENTS.md / CLAUDE.md rules
python3 "$CLI" hook install --target git --dry-run
```

## Boundaries

`diffseal` verifies structural invariants, cryptographic hashes, protected file boundaries, and diff-level test-weakening signals. It does **not** judge subjective semantic quality inside unlocked mutable columns. Always pair it with your domain test suite.
