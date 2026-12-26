# diffseal

**Trust model capability. Verify only with deterministic code.**

A zero-dependency Python 3.9+ CLI, fail-closed Git / Claude Code hook, and Agent Skill (`SKILL.md`) that catches silent AI-agent data stripping, placeholder redaction, truncation, type coercion, cross-row swaps, unauthorized edits to protected paths, and test weakening — offline in milliseconds.

**English** · [简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Deterministic vs Heuristic](#deterministic-vs-heuristic-checks) · [Hooks](#hooks-git--claude-code--agentsmd) · [Benchmarks](#reproducible-benchmark) · [Boundaries](#boundaries)

---

## Why `diffseal` exists

When an AI coding or data agent hits an over-sensitive guardrail or drifts mid-task, the worst failure mode isn't a loud refusal — it is **silent tampering followed by a cheerful `Done (Exit 0)`**:

- Stripping sequences or fields to `""` or `[redacted]` with zero warnings during SFT/dataset preprocessing
- Coercing types (`1` → `"1"`, `null` → `""`), swapping fields across rows, or truncating long values while keeping row counts unchanged
- Quietly editing `tests/` or `eval/`, renaming files out of protected directories, adding `@pytest.mark.skip`, commenting out `assert` lines, or swallowing exceptions with multiline `except: pass` / `catch {}`

Prompt reminders are probabilistic. `diffseal` puts an **offline, zero-dependency cryptographic & diff gate** outside the model loop.

---

## Quick start

### Option 1: Install as an Agent Skill (Claude Code, Codex, Antigravity, Cursor, Hermes, OpenClaw)

```bash
npx skills add Aviatorxx/diffseal
```

Or without Node.js (conflict-safe shell installer):

```bash
git clone https://github.com/Aviatorxx/diffseal.git
cd diffseal
./install.sh --target agents --dry-run
./install.sh --target agents --backup
```

### Option 2: Run directly or install the CLI (Python 3.9+, zero dependencies)

```bash
# Run directly with zero installation
python3 skills/diffseal/scripts/diffseal.py doctor

# Or install the `diffseal` console command locally
pip install -e .
diffseal --version
```

---

## Observed CLI output

Testing a 1,000-row SFT JSONL dataset where 47 rows had `wild_type_seq` and `mutant_seq` silently emptied:

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=52c8df4bbf11 · 8.0 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 6.9 ms:
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 52c8df4bbf11 != 74c4f3a0dedd
```

### Exit code contract

| Command | `0` | `1` | `2` |
| --- | --- | --- | --- |
| Standard CLI (`data verify`, `seal`, `verify`, `diff audit`, `doctor`) | Verified intact | Tampering / invariant violation blocked | Usage, invalid config/manifest, unknown column, malformed CSV, or I/O error |
| `hook claude-stop` (official Claude Code Stop protocol) | Allow Stop (clean or `stop_hook_active` loop guard) | — | Block Stop + feed violation summary on `stderr` back to Claude |

Every standard command supports `--json` for structured machine parsing (including exit-2 error payloads).

---

## Deterministic vs Heuristic checks

`diffseal` clearly separates **cryptographic / structural guarantees** from **heuristic diff scanners**:

### 1. Deterministic checks (zero guesswork)

- **Multi-format dataset verification (`data verify`)** across **JSONL, JSON arrays, CSV, and TSV** + nested dot-paths (`messages.1.content`). Ordered JSONL/CSV/TSV verification and sealing **stream in O(1) row memory**.
  - `ROW_COUNT_MISMATCH`: exact count lock (or bounded by `--allow-row-delta N`).
  - `COLUMNS_DROPPED`: catches removed top-level columns; misspelled `--require`/`--immutable`/`--key` columns fail loudly with `EXIT 2`.
  - `SILENT_EMPTY_FIELD`: checks **all columns** (specifying `--immutable id` never disables empty checks on other columns!) and compares empty-count growth so valid row filtering never false-positives.
  - `PLACEHOLDER_SUBSTITUTION`: catches newly introduced `[omitted]`, `[redacted]`, `<removed>`, `...`, `TODO` using multiset counts under filtering/shuffling so pre-existing values never false-positive.
  - `SILENT_TRUNCATION`: catches per-row length collapse (`--min-len-ratio`), using sorted length distributions / `min_len` / `p10_len` so a shrinking row cannot be hidden by another row growing.
  - `HASH_MISMATCH` & `ROW_LINKAGE_MISMATCH`: **type-preserving SHA-256** (`1 != "1"`, `True != "true"`, `None != ""`, `1 != 1.0`). Use `--key <col>` for primary-key alignment, uniqueness (`DUPLICATE_KEY`), and key-bound hashing, or `--ignore-order` with automatic joint-tuple hashing across all `--immutable` columns.
- **Cryptographic seal manifests (`seal` / `verify`)**:
  - Stores schema-validated `.diffseal/manifest.json` (empty `{}` or zero-target manifests are rejected with `EXIT 2`; existing / `--readonly` `0444` manifests refuse overwrite unless `--force` is passed).
  - **`verify --staged`** reads exact blobs from the **Git staging index (`git show :<path>`)**, eliminating working-tree vs staged-commit mismatch!
- **Protected-path enforcement (`diff audit --protect ...`)**:
  - Runs with `git -c core.quotepath=false -M` (handles CJK/Unicode paths cleanly), checks **both** source and destination paths (catching deletions and `git mv` out of protected dirs), and inspects untracked files in protected dirs.

### 2. Heuristic checks (signal-based diff scanner)

- **`diff audit` test-weakening scanner** (enabled by default on test files; disable with `--no-test-scan`):
  - `TEST_SKIP_INTRODUCED`: net newly added `@pytest.mark.skip`, `@pytest.mark.xfail`, `unittest.skip`, `it.skip(`, `xit(`, `t.Skip(`, `#[ignore]` (ignores comment-only lines and moving an existing skip decorator).
  - `ASSERTIONS_REDUCED` & `ASSERTION_COMMENTED_OUT`: net decrease in `assert` / `expect(` / `assert_eq!` or newly commented-out assertions.
  - `EXCEPTION_SWALLOWED`: single-line and **multiline** Python `except ...:\n    pass` / `...` and JS/TS `} catch (e) {\n}`.

---

## Configuration file (`.diffseal.json`)

Drop an optional `.diffseal.json` in your repository root so you don't repeat flags (CLI flags override config values):

```json
{
  "manifest": ".diffseal/manifest.json",
  "protect": ["tests/", "eval/", "data/raw/"],
  "key": "id",
  "require": ["id", "wild_type_seq", "mutant_seq"],
  "immutable": ["wild_type_seq"],
  "min_len_ratio": 0.85
}
```

---

## Hooks (Git · Claude Code · AGENTS.md)

```bash
# 1. Fail-closed Git pre-commit hook (audits staged diff + verifies staged manifest blobs!)
#    Fails closed (EXIT 1) if CLI is missing unless DIFFSEAL_ALLOW_MISSING=1
diffseal hook install --target git --dry-run
diffseal hook install --target git --backup

# 2. Official Claude Code Stop hook (.claude/settings.json)
#    Audits worktree + staged diff + untracked protected files + manifest
#    Blocks Stop via exit code 2 + stderr (or --json-decision) and honors stop_hook_active
diffseal hook print --target claude

# 3. Hard verification rules for AGENTS.md / CLAUDE.md / GEMINI.md
diffseal hook print --target agents-md

# 4. Verify environment, manifest schema, core.hooksPath, executable hook bit, and Claude settings
diffseal doctor
```

---

## Reproducible benchmark

Measured on Apple Silicon macOS (Python 3.15, 20,000-row JSONL, 3 columns, zero external dependencies):

| Operation | Rows | Core Runtime | Wall Time | Peak Python Heap RAM |
| --- | ---: | ---: | ---: | ---: |
| `seal` (streaming) | 20,000 | `97.0 ms` | `145.3 ms` | **`259.5 KiB`** |
| `verify --manifest` | 20,000 | `101.1 ms` | `160.4 ms` | streaming |
| `data verify` (streaming ordered) | 20,000 | `134.1 ms` | `179.7 ms` | **`295.7 KiB`** |
| `data verify --key id` (key-aligned) | 20,000 | `139.2 ms` | `188.3 ms` | indexed |

Reproduce locally:

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
```

---

## Boundaries

- **Structural & cryptographic, not semantic**: `diffseal` guarantees unlocked mutable columns weren't emptied, truncated, or swapped, but does not judge subjective prose quality or subtle logic bugs inside allowed code edits.
- **Heuristic diff scanner**: `diff audit`'s test-weakening checks operate on unified diffs without a full multi-language AST parser; unusual formatting or semantically tautological rewrites (`assert True`) should be caught by pairing `diffseal` with real CI and coverage gates.
- **Not an OS sandbox**: an agent with unrestricted shell write permissions in the same workspace could modify local hooks or files unless `diffseal verify` and `diffseal diff audit` also run in an external CI or user-controlled hook. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
