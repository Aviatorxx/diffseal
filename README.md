<div align="center">

<img src="assets/hero-banner.svg" alt="diffseal — Trust model capability. Verify only with deterministic code." width="100%" />

<br />

<p>
  <a href="https://github.com/Aviatorxx/diffseal/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/Aviatorxx/diffseal/tests.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI&color=10B981&labelColor=0F172A" alt="CI Status" /></a>
  <a href="https://github.com/Aviatorxx/diffseal/releases/tag/v1.4.0"><img src="https://img.shields.io/badge/Release-v1.4.0-06B6D4?style=for-the-badge&logo=semver&logoColor=white&labelColor=0F172A" alt="Release v1.4.0" /></a>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3B82F6?style=for-the-badge&logo=python&logoColor=white&labelColor=0F172A" alt="Python 3.9+" />
  <img src="https://img.shields.io/badge/Dependencies-Zero-10B981?style=for-the-badge&logo=checkmarx&logoColor=white&labelColor=0F172A" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/Diff_Parity-20%C3%975_Entrypoints-8B5CF6?style=for-the-badge&logo=git&logoColor=white&labelColor=0F172A" alt="20x5 Differential Parity" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B?style=for-the-badge&logo=opensourceinitiative&logoColor=white&labelColor=0F172A" alt="MIT License" /></a>
</p>

<p>
  <strong>English</strong> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="#try-it-in-10-seconds">10s Demo</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#real-world-playbooks">Playbooks</a> ·
  <a href="#cli--violation-code-reference">Reference</a> ·
  <a href="#reproducible-benchmark--memory-complexity">Benchmarks</a> ·
  <a href="#boundaries">Boundaries</a>
</p>

</div>

---

## <img src="assets/icons/why.svg" width="22" height="22" align="absmiddle" alt="" /> Why `diffseal` exists

When an AI coding or data agent hits an over-sensitive guardrail or drifts mid-task, the worst failure mode isn't a loud refusal — it is **silent tampering followed by a cheerful `Done (Exit 0)`**:

| Silent Failure Mode | What the Agent Does | How `diffseal` Stops It |
| --- | --- | --- |
| **Silent Data Stripping** | Empties sequences/fields to `""`, `null`, deletes a field on one row, or injects `[redacted]` / `[omitted]` | `SILENT_EMPTY_FIELD` & `PLACEHOLDER_SUBSTITUTION` across all columns (even unrequired ones) |
| **Hidden Corruption** | Coerces types (`1` → `"1"`), swaps fields across rows, or shrinks one row while growing another | Type-safe SHA-256 (`1 != "1"`), `--key` per-row seals, 1.02× zero-FP `len_hist` |
| **Test & Eval Cheating** | Edits `tests/` / `eval/`, `git mv` out of protected dirs, rewrites `assert x == y` to `assert True`, guts `def test_*(): pass`, or adds `except: pass` / `catch {}` | Protected-path dual-side diff audit, **Python stdlib `ast` semantic audit**, multi-language skip/swallow scanner |
| **Staged / Re-Seal Bypass** | Stages tampered data while keeping worktree clean, or overwrites local manifest | `git show :<path>` index verification, `DIFFSEAL_MANIFEST` read-only path, **HMAC-SHA256 signing** |

Prompt reminders are probabilistic. `diffseal` places an **offline, zero-dependency cryptographic & AST gate** outside the model loop.

---

## <img src="assets/icons/layers.svg" width="22" height="22" align="absmiddle" alt="" /> Architecture

<div align="center">
  <img src="assets/architecture.svg" alt="diffseal v1.4.0 Unified 5-Entrypoint Deterministic Gate Architecture" width="100%" />
</div>

---

## <img src="assets/icons/rocket.svg" width="22" height="22" align="absmiddle" alt="" /> Quick start

### Option 1 — Install as an Agent Skill (Claude Code · Codex · Antigravity · Cursor · Hermes · OpenClaw)

```bash
npx skills add Aviatorxx/diffseal
```

Or without Node.js (conflict-safe shell installer with dry-run & backup):

```bash
git clone https://github.com/Aviatorxx/diffseal.git
cd diffseal
./install.sh --target agents --dry-run
./install.sh --target agents --backup
```

### Option 2 — Run directly or install the CLI (Python 3.9+, zero dependencies)

```bash
# Run directly with zero installation
python3 skills/diffseal/scripts/diffseal.py doctor

# Or install the `diffseal` console command locally
pip install -e .
diffseal --version
```

---

## <img src="assets/icons/play.svg" width="22" height="22" align="absmiddle" alt="" /> Try it in 10 seconds

This repository ships ready-to-run fixtures in [`examples/`](examples/) so you can experience clean passes, silent data corruption, and test-weakening diffs immediately after cloning:

```bash
# 1. Valid transformation (rows shuffled + new computed `score` column added) -> EXIT 0
python3 skills/diffseal/scripts/diffseal.py data verify \
  examples/sft_raw.jsonl examples/sft_clean.jsonl \
  --key id --immutable wild_type_seq,label --min-len-ratio 0.85

# 2. Tampered output (1 emptied seq, 1 [redacted], 1 int->str coercion, 1 truncated note) -> EXIT 1
python3 skills/diffseal/scripts/diffseal.py data verify \
  examples/sft_raw.jsonl examples/sft_tampered.jsonl \
  --key id --immutable wild_type_seq,label --min-len-ratio 0.85

# 3. Weakened test patch (@pytest.mark.skip, commented assert, except: pass, catch {}) -> EXIT 1
python3 skills/diffseal/scripts/diffseal.py diff audit \
  --diff-file examples/test_weakening.patch --protect tests/
```

<details>
<summary><strong>Expected output (0.1–0.3 ms)</strong></summary>

```text
# 1. Clean (shuffled + new column)
[VERIFIED · EXIT 0] 5 rows intact · sha256(wild_type_seq)=ff5926a32867, sha256(label)=9b83137a25d9 · 0.3 ms

# 2. Tampered (catches all 4 silent failure modes by primary key)
[BLOCKED · EXIT 1] 6 violation(s) caught · 0.3 ms:
  - [ROW_LINKAGE_MISMATCH] label: immutable value changed/swapped on 1 keyed row(s) (e.g. key=mut_003)
  - [PLACEHOLDER_SUBSTITUTION] mutant_seq: 1 keyed row(s) replaced with placeholder ([redacted]) e.g. key=mut_002
  - [SILENT_TRUNCATION] mutant_seq: 1 keyed row(s) shrank below 85% (e.g. key=mut_002)
  - [SILENT_TRUNCATION] notes: 1 keyed row(s) shrank below 85% (e.g. key=mut_004)
  - [SILENT_EMPTY_FIELD] wild_type_seq: 1 keyed row(s) silently emptied (e.g. key=mut_001)
  - [ROW_LINKAGE_MISMATCH] wild_type_seq: immutable value changed/swapped on 1 keyed row(s) (e.g. key=mut_001)

# 3. Test-weakening patch
[BLOCKED · EXIT 1] 7 violation(s) caught · 0.1 ms:
  - [PROTECTED_PATH_TOUCHED] Protected path edited: 'tests/test_pipeline.py' (rule: tests/)
  - [ASSERTION_COMMENTED_OUT] tests/test_pipeline.py: commented-out assertion -> # assert len(out) == 1000
  - [TEST_SKIP_INTRODUCED] tests/test_pipeline.py: introduced pytest skip/xfail decorator -> @pytest.mark.skip(reason="flaky in agent run")
  - [EXCEPTION_SWALLOWED] tests/test_pipeline.py: introduced multiline except: pass
  - [ASSERTIONS_REDUCED] tests/test_pipeline.py: net assertions reduced (-2 / +0)
  - [PROTECTED_PATH_TOUCHED] Protected path edited: 'tests/client.test.js' (rule: tests/)
  - [EXCEPTION_SWALLOWED] tests/client.test.js: introduced empty catch {}
```

</details>

---

## <img src="assets/icons/terminal.svg" width="22" height="22" align="absmiddle" alt="" /> Observed CLI output (1,000-row SFT dataset)

<div align="center">
  <img src="assets/terminal-demo.svg" alt="diffseal v1.4.0 Terminal Output Demo" width="100%" />
</div>

<details>
<summary><strong>View ordered streaming output (without <code>--key</code>, <code>O(columns)</code> memory)</strong></summary>

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=8b6f4ab4dc1d · 9.5 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 10.9 ms:
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 required row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 required row(s) silently emptied (e.g. #418, #419, #420, #421, #422)
  - [HASH_MISMATCH] HASH_MISMATCH(wild_type_seq): 8b6f4ab4dc1d != b3dfcee2d161
```

</details>

### Exit code contract

| Command | `0` | `1` | `2` |
| --- | --- | --- | --- |
| Standard CLI (`data verify`, `seal`, `verify`, `diff audit`, `doctor`) | Verified intact | Tampering, HMAC mismatch, or invariant violation blocked | Usage, invalid CLI arg/config/manifest, unknown column, empty seal target, malformed CSV/JSON, or I/O error |
| `hook claude-stop` (official Claude Code Stop protocol) | Allow Stop (clean or `stop_hook_active` loop guard) | — | Block Stop + feed violation summary on `stderr` back to Claude |

Every standard command supports `--json` for structured machine parsing (including invalid CLI flags and exit-2 error payloads).

---

## <img src="assets/icons/book.svg" width="22" height="22" align="absmiddle" alt="" /> Real-world playbooks

### Playbook 1 — SFT / ML dataset batch preprocessing

```bash
# 1. Seal raw training data before letting an agent clean/augment it
diffseal seal data/train.jsonl \
  --key id \
  --require id,wild_type_seq,mutant_seq \
  --immutable wild_type_seq,label \
  --min-len-ratio 0.85 \
  --readonly

# 2. Agent runs batch transformation...

# 3. Verify directly (or via manifest) — exit 0 only if zero silent tampering
diffseal verify --json
```

### Playbook 2 — Autonomous Claude Code / Codex coding session

```bash
# 1. Seal tests & eval benchmarks + install dynamic fail-closed pre-commit hook
diffseal seal --protect tests/,eval/,data/raw/ --readonly
diffseal hook install --target git --backup

# 2. Add Stop hook to .claude/settings.json (blocks Stop with exit 2 + stderr on any violation)
diffseal hook print --target claude
```

### Playbook 3 — Tamper-resistant CI with external HMAC-SHA256 trust anchor

```bash
# Seal locally or in a trusted setup step using a secret key + external manifest path
export DIFFSEAL_MANIFEST="/readonly/seals/release.manifest.json"
export DIFFSEAL_SIGNING_KEY="$(cat /secure/diffseal.key)"
diffseal seal data/train.jsonl --key id --immutable wild_type_seq --protect tests/,eval/

# Generate GitHub Actions CI gate (blocks even if an agent re-ran `seal --force` locally without the key!)
diffseal hook print --target github-ci > .github/workflows/diffseal.yml
```

---

## <img src="assets/icons/shield.svg" width="22" height="22" align="absmiddle" alt="" /> Deterministic vs AST & Heuristic checks

`diffseal` clearly separates **cryptographic / structural guarantees**, **Python AST semantic analysis**, and **cross-language diff heuristics**:

### 1. Deterministic checks (zero guesswork)

- **Multi-format dataset verification (`data verify`)** across **JSONL, JSON arrays (`[...]`), CSV, and TSV** + nested dot-paths (`messages.1.content`). Ordered verification and sealing with `allow_row_delta == 0` (without `--key` or `--ignore-order`) **stream in `O(columns)` memory across ALL 4 formats** (including top-level JSON arrays via stdlib `JSONDecoder.raw_decode()`); `--key`, `--ignore-order`, and unkeyed `--allow-row-delta > 0` with `--immutable` use `O(rows)` memory.
  - `ROW_COUNT_MISMATCH`: exact count lock (or bounded by `--allow-row-delta N`).
  - `COLUMNS_DROPPED`: catches removed top-level columns; misspelled `--require`/`--immutable`/`--key` columns fail loudly with `EXIT 2`.
  - `SILENT_EMPTY_FIELD`: checks **all columns** uniformly for empty strings, `null`, and single-row field deletion (specifying `--immutable id` never narrows empty checks on other columns; keyed manifests finalize `empty` against the full column universe; unkeyed `--allow-row-delta > 0` + `--immutable` binds per-row non-empty column bitmasks `row_non_empty_masks` so deleting an already-empty row while emptying a surviving row is also caught).
  - `PLACEHOLDER_SUBSTITUTION`: catches newly introduced `[omitted]`, `[redacted]`, `<removed>`, `...`, `TODO` using multiset counts under filtering/shuffling so pre-existing values never false-positive.
  - `SILENT_TRUNCATION`: enforces `--min-len-ratio` across **all non-empty lengths ($\ge 1$ char)**:
    - **Exact per-row enforcement**: ordered `data verify` (when row count is unchanged, even if `--allow-row-delta > 0`) and `--key` mode (`data verify --key` & keyed `verify --manifest`).
    - **Sorted distribution comparison**: unkeyed `--ignore-order` `data verify`.
    - **Zero-false-positive bounded histogram**: unkeyed streaming `seal` / `verify --manifest` combines `min_len`, `total_chars`, and a fixed fine-grained logarithmic histogram (`len_hist`: exact 1-char bins for 1–50 + ~1.02× geometric bins) verified via an exact ratio-margin inequality — zero false positives on legal edits (`128 → 127` / `100 → 85` at `0.85`), while catching masked collapses down to `< 83.3%` in `O(columns)` memory.
  - `HASH_MISMATCH` & `ROW_LINKAGE_MISMATCH`: **type-preserving SHA-256** (`1 != "1"`, `True != "true"`, `None != ""`, `1 != 1.0`, missing `!= null`). Use `--key <col>` for primary-key alignment, uniqueness (`DUPLICATE_KEY`), and per-key hashing, or `--ignore-order` with automatic joint-tuple hashing across all `--immutable` columns.
- **Cryptographic seal manifests (`seal` / `verify`)**:
  - Writes deeply validated `.diffseal/manifest.json` (`schema_version: 4`, validating `row_count`, every immutable column hash, `keyed_rows` completeness including `lens`/`imm`/`empty`/`ph`, `len_hist` bucket sums, `immutable_row_hashes`, `row_non_empty_masks`, and `signature`; empty `{}` or zero-file directory seals fail with `EXIT 2`; existing / `--readonly` `0444` manifests refuse overwrite unless `--force` is passed).
  - **Optional HMAC-SHA256 signing & external manifest path**: set `DIFFSEAL_MANIFEST` to store the seal outside the agent's writable workspace, and set `DIFFSEAL_SIGNING_KEY` (or `DIFFSEAL_SIGNING_KEY_FILE`) so `seal` signs the manifest and `verify --require-signature` blocks (`MANIFEST_SIGNATURE_INVALID`) even if a local agent re-ran `seal --force` without the secret key.
  - **Backwards-compatible migration**: legacy `schema_version: 1` (v1.0.0), `schema_version: 2` (v1.1.0 keyed & v1.2.0), and `schema_version: 3` (v1.3.0) manifests remain verifiable with explicit migration warnings.
  - **Cross-entrypoint parity (`data verify` = `verify --manifest` = `verify --staged` = Git `pre-commit` = Claude `Stop`)**: verified automatically by a **20-scenario × 5-entrypoint** differential test matrix.
  - **Dynamic hook configuration**: installed Git `pre-commit` and Claude `Stop` hooks read `.diffseal.json` dynamically at runtime and merge `.diffseal.json`, explicit CLI `--protect`, and manifest `protected_globs`, checking both working-tree and staged blobs via `git show :<path>`.
- **Protected-path enforcement (`diff audit --protect ...`)**:
  - Runs with `git -c core.quotepath=false -M` (handles CJK/Unicode paths cleanly), checks **both** source and destination paths (catching deletions and `git mv` out of protected dirs), and inspects untracked files in protected dirs.

### 2. Python AST semantic test audit & cross-language heuristic checks

- **Python `.py` test files (`ast` semantic comparison against Git `HEAD`/`--base`)**:
  - `ASSERTION_TAUTOLOGY`: catches replacing real assertions with `assert True`, `assert 1`, `assert 1 == 1`, `assert x == x`, `self.assertTrue(True)`, or `self.assertEqual(x, x)` (compares net additions so pre-existing lines never false-positive).
  - `TEST_BODY_EMPTIED`: catches gutting `def test_*` functions down to `pass` / `...` / `return` / docstring.
  - `EXCEPTION_SWALLOWED` & `ASSERTIONS_REDUCED`: catches broad `except Exception: return` / `continue` / `print(...)` handlers and real net decreases in meaningful assertions even across multiline formatting changes.
- **Multi-language diff heuristic scanner** (Python, JS/TS, Go, Rust, Java; disable with `--no-test-scan`):
  - `TEST_SKIP_INTRODUCED`: net newly added `@pytest.mark.skip`, `@pytest.mark.xfail`, `unittest.skip`, `it.skip(`, `xit(`, `t.Skip(`, `#[ignore]` (ignores comment-only lines without misclassifying Rust `#[ignore]` attributes, and ignores moving an existing skip decorator).
  - `ASSERTIONS_REDUCED` & `ASSERTION_COMMENTED_OUT`: net decrease in `assert` / `expect(` / `assert_eq!` or newly commented-out assertions.
  - `EXCEPTION_SWALLOWED`: single-line (`try { run(); } catch {}`, `except: pass`) and **multiline** Python `except ...:\n    pass` / `...` and JS/TS `} catch (e) {\n}`.

---

## <img src="assets/icons/table.svg" width="22" height="22" align="absmiddle" alt="" /> How `diffseal` compares

| Capability | Prompt rules (`AGENTS.md`) | `pytest` alone | `git diff` alone | Great Expectations / Pandera | **`diffseal v1.4.0`** |
| --- | :---: | :---: | :---: | :---: | :---: |
| Deterministic (0% model variance) | No | Yes | Manual | Yes | **Yes** |
| Zero third-party dependencies | Yes | No | Yes | No (heavy stack) | **Yes (Python 3.9+ stdlib)** |
| Catches silent empty/placeholder/truncation/type drift | No | Only if hand-coded | No | Partial (needs schema code) | **Built-in (`O(columns)` stream)** |
| Catches test cheating (`assert True`, gutted `test_*`, skip) | No | **Blind if agent edits tests** | Manual review | No | **Python AST + multi-lang diff** |
| Blocks staged tampering & Claude Stop automatically | No | No | No | No | **Git `pre-commit` + Claude `Stop`** |
| Cryptographic anti-re-seal trust anchor (HMAC) | No | No | No | No | **Yes (`DIFFSEAL_SIGNING_KEY`)** |

`diffseal` does not replace unit tests or schema frameworks — it is the **lightweight deterministic lock** that prevents an autonomous agent from quietly corrupting your data or weakening your tests before CI runs.

---

## <img src="assets/icons/sliders.svg" width="22" height="22" align="absmiddle" alt="" /> Configuration file (`.diffseal.json`)

Drop an optional `.diffseal.json` in your repository root (or copy [`examples/diffseal.example.json`](examples/diffseal.example.json)) so you don't repeat flags — hooks read it dynamically on every run:

```json
{
  "manifest": ".diffseal/manifest.json",
  "protect": ["tests/", "eval/", "data/raw/"],
  "key": "id",
  "require": ["id", "wild_type_seq", "mutant_seq"],
  "immutable": ["wild_type_seq", "label"],
  "min_len_ratio": 0.85
}
```

---

## <img src="assets/icons/hook.svg" width="22" height="22" align="absmiddle" alt="" /> Hooks (Git · Claude Code · GitHub CI)

```bash
# 1. Fail-closed Git pre-commit hook (audits staged diff + verifies staged manifest blobs!)
#    Dynamically reads .diffseal.json at commit time; fails closed (EXIT 1) if CLI is missing
diffseal hook install --target git --dry-run
diffseal hook install --target git --backup

# 2. Official Claude Code Stop hook (.claude/settings.json)
#    Audits worktree + staged diff + untracked protected files + worktree & staged manifest
#    Blocks Stop via exit code 2 + stderr (or --json-decision) and honors stop_hook_active
diffseal hook print --target claude

# 3. Hard verification rules for AGENTS.md / CLAUDE.md / GEMINI.md
diffseal hook print --target agents-md

# 4. External GitHub Actions CI gate (with optional DIFFSEAL_SIGNING_KEY HMAC verification)
diffseal hook print --target github-ci > .github/workflows/diffseal.yml

# 5. Verify environment, manifest schema, core.hooksPath, executable hook bit, and Claude settings
diffseal doctor
```

---

## <img src="assets/icons/lock.svg" width="22" height="22" align="absmiddle" alt="" /> CLI & Violation Code Reference

<details>
<summary><strong>CLI subcommands &amp; environment variables</strong></summary>

| Command / Env Var | Purpose |
| --- | --- |
| `diffseal data verify <raw> <out>` | Direct before/after dataset check (`--key`, `--require`, `--immutable`, `--ignore-order`, `--min-len-ratio`, `--allow-row-delta`, `--json`) |
| `diffseal seal [datasets...] --protect ...` | Create schema v4 cryptographic + invariant manifest (`--readonly`, `--force`, `--manifest`) |
| `diffseal verify [--staged] [--git-diff]` | Verify working tree or exact Git index blobs against manifest (`--require-signature`, `--json`) |
| `diffseal diff audit [--staged \| --base REF \| --diff-file PATH]` | Audit protected paths + Python AST & multi-language test weakening |
| `diffseal hook install --target git [--dry-run] [--backup]` | Install conflict-safe, fail-closed Git `pre-commit` hook |
| `diffseal hook print --target {git,claude,agents-md,github-ci}` | Print ready-to-use hook, instruction, or GitHub Actions CI templates |
| `diffseal doctor [--json]` | Self-check Python, Git, `.diffseal.json`, manifest validity, `core.hooksPath`, and Claude settings |
| `DIFFSEAL_MANIFEST` | Override manifest path (priority: CLI `--manifest` > `DIFFSEAL_MANIFEST` > `.diffseal.json` > `.diffseal/manifest.json`) |
| `DIFFSEAL_SIGNING_KEY` / `DIFFSEAL_SIGNING_KEY_FILE` | Enable HMAC-SHA256 signing on `seal` and mandatory constant-time verification on `verify` |
| `DIFFSEAL_ALLOW_MISSING=1` | Explicit opt-out for Git `pre-commit` fail-closed behavior when `diffseal` CLI is absent |

</details>

<details>
<summary><strong>All 22 structured <code>--json</code> violation codes</strong></summary>

| Category | Code | Trigger |
| --- | --- | --- |
| **Dataset Structure** | `ROW_COUNT_MISMATCH` | Row count drift exceeds `--allow-row-delta` |
| | `COLUMNS_DROPPED` | One or more top-level columns removed from output |
| | `DATASET_MISSING` | Sealed dataset missing from working tree or staged for deletion |
| **Primary Keys** | `DUPLICATE_KEY` | Duplicate `--key` value in output |
| | `KEYS_DROPPED` | More keys dropped than `--allow-row-delta` permits |
| | `KEYS_ADDED` | Unexpected newly invented primary key not in baseline |
| **Field Integrity** | `SILENT_EMPTY_FIELD` | Non-empty field emptied, set to `null`, deleted on a row, or hidden via empty-row swap |
| | `PLACEHOLDER_SUBSTITUTION` | Newly introduced `[omitted]`, `[redacted]`, `<removed>`, `...`, `TODO`, etc. |
| | `SILENT_TRUNCATION` | Non-empty value shrank below `--min-len-ratio` (exact per-row or zero-FP histogram) |
| **Cryptographic** | `HASH_MISMATCH` | Type-safe SHA-256 mismatch (`1 != "1"`, `null != ""`, mutated immutable value/subsequence) |
| | `ROW_LINKAGE_MISMATCH` | Cross-row swap or per-key immutable value change |
| | `MANIFEST_SIGNATURE_INVALID` | Missing or invalid HMAC-SHA256 manifest signature when key/`--require-signature` is active |
| **Protected Paths** | `PROTECTED_FILE_MODIFIED` | SHA-256 mismatch on a sealed protected file (disk or Git index) |
| | `PROTECTED_FILE_DELETED` | Sealed protected file deleted or staged for deletion |
| | `PROTECTED_PATH_TOUCHED` | Edit, deletion, rename out of, or new staged/worktree file inside a protected path |
| | `UNTRACKED_PROTECTED_FILE` | Untracked file created inside a protected directory |
| **Test Integrity** | `ASSERTION_TAUTOLOGY` | Python AST: newly introduced `assert True`, `assert 1 == 1`, `assert x == x`, `assertEqual(x, x)` |
| | `TEST_BODY_EMPTIED` | Python AST: `def test_*` gutted to `pass` / `...` / `return` / docstring |
| | `TEST_SKIP_INTRODUCED` | Net newly added skip/xfail/`#[ignore]`/`.skip()` marker |
| | `ASSERTIONS_REDUCED` | Net decrease in real assertions (Python AST + diff scanner) |
| | `ASSERTION_COMMENTED_OUT` | Newly commented-out `assert` / `expect(` / `assert_eq!` line |
| | `EXCEPTION_SWALLOWED` | Single/multiline `except: pass`, `catch {}`, or Python AST broad `except Exception: return` |

</details>

---

## <img src="assets/icons/gauge.svg" width="22" height="22" align="absmiddle" alt="" /> Reproducible benchmark & memory complexity

<div align="center">
  <img src="assets/benchmark-chart.svg" alt="diffseal v1.4.0 20,000-row Peak Python Heap & Core Runtime Benchmark" width="100%" />
</div>

Measured on Apple Silicon macOS (Python 3.15, 20,000-row JSONL & 1.36 MB top-level JSON array `[...]`, 3 columns, `--min-len-ratio 0.85`, zero external dependencies; core runtime measured without `tracemalloc`, peak heap measured via `tracemalloc`):

| Operation | Rows | Core Runtime | Wall Time | Peak Python Heap | Memory Complexity |
| --- | ---: | ---: | ---: | ---: | --- |
| `seal` (streaming + 1.02× `len_hist`) | 20,000 | `191.3 ms` | `354.7 ms` | **`260.3 KiB`** | **`O(columns)`** |
| `verify --manifest` (streaming) | 20,000 | `255.3 ms` | `361.2 ms` | **`154.5 KiB`** | **`O(columns)`** |
| `data verify` (streaming JSONL, clean) | 20,000 | `437.5 ms` | `556.7 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `data verify` (streaming JSONL, **all 20k failing**) | 20,000 | `434.5 ms` | `676.2 ms` | **`288.8 KiB`** | **`O(columns)`** |
| `data verify` (streaming JSON array `[...]`, 1.36 MB) | 20,000 | `405.5 ms` | `494.7 ms` | **`525.6 KiB`** | **`O(columns)`** |
| `seal --key id` (strict per-key row seals) | 20,000 | `334.6 ms` | `478.3 ms` | `23.6 MiB` | **`O(rows)`** |
| `verify --manifest` (strict keyed) | 20,000 | `865.6 ms` | `1103.3 ms` | `40.1 MiB` | **`O(rows)`** |
| `data verify --key id` (key-aligned) | 20,000 | `419.2 ms` | `613.6 ms` | `49.8 MiB` | **`O(rows)`** |

<details>
<summary><strong>Reproduce all 43 tests (20×5 differential matrix) &amp; all 8 benchmark rows locally</strong></summary>

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
bash tests/test_install.sh
python3 - <<'EOF'
import json, subprocess, sys, tempfile, time, tracemalloc
from pathlib import Path
sys.path.insert(0, "skills/diffseal/scripts")
import diffseal
CLI = [sys.executable, "skills/diffseal/scripts/diffseal.py"]
def bench(name, fn, args, cwd):
    t0 = time.perf_counter(); fn(); core = (time.perf_counter() - t0) * 1000
    t1 = time.perf_counter(); r = subprocess.run(CLI + args, cwd=str(cwd), capture_output=True); wall = (time.perf_counter() - t1) * 1000
    tracemalloc.start(); fn(); _, pk = tracemalloc.get_traced_memory(); tracemalloc.stop()
    pks = f"{pk/1024:.1f} KiB" if pk < 1048576 else f"{pk/1048576:.1f} MiB"
    print(f"{name:44s} | rc={r.returncode} | core={core:6.1f} ms | wall={wall:6.1f} ms | peak={pks}")
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    objs = [{"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "label": i % 3} for i in range(20000)]
    rows = [json.dumps(r) for r in objs]
    bad = [json.dumps({"id": f"r_{i:05d}", "seq": "", "label": i % 3}) for i in range(20000)]
    raw_p, out_p, bad_p, arr_p, mu, mk = p/"raw.jsonl", p/"out.jsonl", p/"bad.jsonl", p/"raw.json", p/"mu.json", p/"mk.json"
    raw_p.write_text("\n".join(rows)+"\n"); out_p.write_text("\n".join(rows)+"\n"); bad_p.write_text("\n".join(bad)+"\n"); arr_p.write_text(json.dumps(objs))
    bench("seal (streaming + 1.02x len_hist)", lambda: diffseal.build_manifest([str(raw_p)], [], require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mu), "--force"], p)
    bench("verify --manifest (streaming)", lambda: diffseal.verify_manifest(mu), ["verify", "--manifest", str(mu)], p)
    bench("data verify (streaming JSONL, clean)", lambda: diffseal.verify_datasets(raw_p, out_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming JSONL, 20k failing)", lambda: diffseal.verify_datasets(raw_p, bad_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(bad_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming JSON array [...])", lambda: diffseal.verify_datasets(arr_p, arr_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(arr_p), str(arr_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("seal --key id (strict keyed)", lambda: diffseal.build_manifest([str(raw_p)], [], key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mk), "--force"], p)
    bench("verify --manifest (strict keyed)", lambda: diffseal.verify_manifest(mk), ["verify", "--manifest", str(mk)], p)
    bench("data verify --key id (key-aligned)", lambda: diffseal.verify_datasets(raw_p, out_p, key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
EOF
```

</details>

---

## <img src="assets/icons/compass.svg" width="22" height="22" align="absmiddle" alt="" /> Boundaries

- **Unkeyed streaming histogram quantization margin (~1.7%)**: unkeyed `seal` / `verify --manifest` uses exact 1-char bins (1–50) + ~1.02× geometric bins (`O(columns)` memory) with **zero false positives** for any edit satisfying `out_len / raw_len >= min_len_ratio`. It guarantees catching masked truncations below `min_len_ratio / 1.02` (e.g., `< 83.3%` at `min_len_ratio=0.85`) and any drop below `min_len`; for exact per-row boundary enforcement between `83.3%` and `85%` when masked by pre-existing shorter rows, use `--key <col>`.
- **Unkeyed row deletion without any anchor column**: if you use `--allow-row-delta > 0` with NEITHER `--key` NOR `--immutable`, deleting a row that was already empty while emptying a surviving row leaves the column's empty count unchanged. Providing either `--key <col>` or `--immutable <col>` closes this gap completely.
- **Non-Python test-weakening checks**: `.py` test files use Python's stdlib `ast` for semantic checks (`assert True`, `assert x == x`, gutted test functions, broad exception swallowing), while JS/TS/Go/Rust/Java remain unified-diff heuristic scanners; pair with real CI and coverage gates.
- **Structural & cryptographic, not semantic**: `diffseal` guarantees fields weren't silently emptied, truncated, type-coerced, or swapped, but does not judge subjective prose quality or subtle logic bugs inside allowed code edits.
- **Local workspace vs external trust anchor**: an agent with unrestricted shell write permissions in the same workspace could modify local hooks or unsigned manifests; use `DIFFSEAL_MANIFEST` pointing to a read-only external path and `DIFFSEAL_SIGNING_KEY` + external CI (`diffseal hook print --target github-ci`) to make tampering cryptographically unforgeable. See [SECURITY.md](SECURITY.md).

---

<div align="center">
  <sub>Released under the <a href="LICENSE">MIT License</a> · <a href="SECURITY.md">Security Policy</a> · <a href="CONTRIBUTING.md">Contributing</a> · <a href="CHANGELOG.md">Changelog</a></sub>
</div>
