# diffseal

**Trust model capability. Verify only with deterministic code.**

A zero-dependency Python 3.9+ CLI, Git/Claude Code hook, and Agent Skill (`SKILL.md`) that catches silent AI-agent data stripping, placeholder redaction, length truncation, unauthorized edits to protected paths, and test weakening — offline in milliseconds.

**English** · [简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [What it catches](#what-it-catches) · [Hooks](#hooks-git--claude-code--agentsmd) · [Boundaries](#boundaries)

---

## Why `diffseal` exists

When an AI coding or data agent hits an over-sensitive guardrail or drifts mid-task, the worst failure mode isn't a loud refusal — it is **silent tampering followed by a cheerful `Done (Exit 0)`**:

- Stripping full sequences or fields to `""` or `[redacted]` with zero warnings during SFT/dataset preprocessing
- Truncating long records without altering row counts
- Quietly editing `tests/` or `eval/`, adding `@pytest.mark.skip`, commenting out `assert` lines, or swallowing exceptions to make a run look green

Prompt reminders ("please don't drop data or skip tests") are probabilistic. `diffseal` puts a **deterministic, zero-dependency cryptographic & diff gate** outside the model loop.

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
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=52c8df4bbf11 · 8.0 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 6.9 ms:
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 52c8df4bbf11 != 74c4f3a0dedd
```

Every command also supports `--json` for structured machine consumption and strict exit codes:
- `0` — verified intact
- `1` — silent tampering or invariant violation blocked
- `2` — usage, config, or I/O error

---

## What it catches

### 1. Direct before/after dataset check (`data verify`)

Supports **JSONL, JSON arrays, CSV, and TSV** plus nested dot-paths (e.g. `messages.1.content`):

```bash
diffseal data verify raw.jsonl out.jsonl \
  --require id,messages.1.content \
  --immutable id \
  --min-len-ratio 0.85 \
  --ignore-order \
  --json
```

| Check | Violation Code | What it blocks |
| --- | --- | --- |
| Row count | `ROW_COUNT_MISMATCH` | Unexpected row drops or duplications (`--allow-row-delta N` to bound filtering) |
| Schema columns | `COLUMNS_DROPPED` | Silently removed top-level keys/columns |
| Empty fields | `SILENT_EMPTY_FIELD` | Newly emptied or `null` values in required/populated columns |
| Placeholder redaction | `PLACEHOLDER_SUBSTITUTION` | Newly introduced `[omitted]`, `[redacted]`, `<removed>`, `...`, `TODO` (existing ones in raw data won't false-positive) |
| Length collapse | `SILENT_TRUNCATION` | Non-empty values shrinking below `--min-len-ratio` |
| Cryptographic lock | `HASH_MISMATCH` | Any byte change in `--immutable` columns (ordered or `--ignore-order` multiset SHA-256) |

### 2. Seal before work, verify after work (`seal` / `verify`)

```bash
# Before handing a task to an agent
diffseal seal data/sft.jsonl \
  --require id,prompt,response \
  --immutable id \
  --protect tests/,eval/,data/raw/ \
  --readonly

# After the agent finishes
diffseal verify --git-diff
```

Stores SHA-256 digests, column stats, and protected file hashes in `.diffseal/manifest.json` (`0444` with `--readonly`).

### 3. Git diff & test-weakening audit (`diff audit`)

```bash
diffseal diff audit --staged --protect "tests/,eval/,data/raw/,.github/workflows/"
```

Catches:
- `PROTECTED_PATH_TOUCHED` — unauthorized edits to locked directories/globs
- `TEST_SKIP_INTRODUCED` — newly added `@pytest.mark.skip`, `@pytest.mark.xfail`, `unittest.skip`, `it.skip(`, `xit(`, `t.Skip(`, `#[ignore]`
- `ASSERTIONS_REDUCED` — net decrease in `assert` / `expect(` / `assert_eq!` lines inside test files
- `ASSERTION_COMMENTED_OUT` — newly commented-out assertions
- `EXCEPTION_SWALLOWED` — newly introduced bare `except: pass` or empty `catch {}`

---

## Hooks (Git · Claude Code · AGENTS.md)

```bash
# Install conflict-safe Git pre-commit hook (preview first)
diffseal hook install --target git --dry-run
diffseal hook install --target git --backup

# Print ready-to-paste Claude Code Stop hook (.claude/settings.json)
diffseal hook print --target claude

# Print 3 hard verification rules for AGENTS.md / CLAUDE.md / GEMINI.md
diffseal hook print --target agents-md
```

---

## Running tests

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
```

---

## Boundaries

- `diffseal` checks deterministic structural invariants, SHA-256 hashes, protected file paths, and diff-level test-weakening patterns. It does **not** evaluate subjective prose or semantic correctness inside unlocked mutable columns.
- Because an agent with full shell privileges in the same workspace could theoretically `chmod +w` local files, run `diffseal verify` and `diffseal diff audit` in an external check step (CI, git pre-commit, or user-controlled hook) for strongest assurance. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
