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

## Observed CLI output (v1.3.0)

Testing a 1,000-row SFT JSONL dataset where 47 rows (`mut_00418`–`mut_00464`) had `wild_type_seq` and `mutant_seq` silently emptied:

```text
$ diffseal data verify raw_sft.jsonl out_clean.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[VERIFIED · EXIT 0] 1000 rows intact · sha256(wild_type_seq)=a690ca508819 · 13.8 ms

$ diffseal data verify raw_sft.jsonl out_tampered.jsonl \
    --key id --require id,wild_type_seq,mutant_seq --immutable wild_type_seq
[BLOCKED · EXIT 1] 3 violation(s) caught · 12.4 ms:
  - [SILENT_EMPTY_FIELD] mutant_seq: 47 keyed row(s) silently emptied (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
  - [SILENT_EMPTY_FIELD] wild_type_seq: 47 keyed row(s) silently emptied (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
  - [ROW_LINKAGE_MISMATCH] wild_type_seq: immutable value changed/swapped on 47 keyed row(s) (e.g. key=mut_00418, mut_00419, mut_00420, mut_00421, mut_00422)
```

Ordered streaming mode (without `--key`, `O(columns)` memory):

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

### Exit code contract

| Command | `0` | `1` | `2` |
| --- | --- | --- | --- |
| Standard CLI (`data verify`, `seal`, `verify`, `diff audit`, `doctor`) | Verified intact | Tampering / invariant violation blocked | Usage, invalid CLI arg/config/manifest, unknown column, empty seal target, malformed CSV, or I/O error |
| `hook claude-stop` (official Claude Code Stop protocol) | Allow Stop (clean or `stop_hook_active` loop guard) | — | Block Stop + feed violation summary on `stderr` back to Claude |

Every standard command supports `--json` for structured machine parsing (including invalid CLI flags and exit-2 error payloads).

---

## Deterministic vs Heuristic checks

`diffseal` clearly separates **cryptographic / structural guarantees** from **heuristic diff scanners**:

### 1. Deterministic checks (zero guesswork)

- **Multi-format dataset verification (`data verify`)** across **JSONL, JSON arrays, CSV, and TSV** + nested dot-paths (`messages.1.content`). Ordered JSONL/CSV/TSV verification and sealing with `allow_row_delta == 0` (without `--key` or `--ignore-order`) **stream in `O(columns)` memory**; `--key`, `--ignore-order`, `--allow-row-delta > 0` with `--immutable`, and single-file JSON arrays (`[...]`) use `O(rows)` memory.
  - `ROW_COUNT_MISMATCH`: exact count lock (or bounded by `--allow-row-delta N`).
  - `COLUMNS_DROPPED`: catches removed top-level columns; misspelled `--require`/`--immutable`/`--key` columns fail loudly with `EXIT 2`.
  - `SILENT_EMPTY_FIELD`: checks **all columns** uniformly for empty strings, `null`, and single-row field deletion (specifying `--immutable id` never narrows empty checks on other columns; keyed manifests finalize `empty` against the full column universe so deleting an unrequired field on one row is always caught).
  - `PLACEHOLDER_SUBSTITUTION`: catches newly introduced `[omitted]`, `[redacted]`, `<removed>`, `...`, `TODO` using multiset counts under filtering/shuffling so pre-existing values never false-positive.
  - `SILENT_TRUNCATION`: enforces `--min-len-ratio` across **all non-empty lengths ($\ge 1$ char, no arbitrary 12-char blind spot)**:
    - **Exact per-row enforcement**: ordered `data verify` (when row count is unchanged, even if `--allow-row-delta > 0`) and `--key` mode (`data verify --key` & keyed `verify --manifest`).
    - **Sorted distribution comparison**: unkeyed `--ignore-order` `data verify`.
    - **Zero-false-positive bounded histogram**: unkeyed streaming `seal` / `verify --manifest` combines `min_len`, `total_chars`, and a fixed fine-grained logarithmic histogram (`len_hist`, ~1.12× buckets) verified via an exact ratio-margin inequality so legal boundary edits like `128 → 127` at `0.85` never false-positive while masked collapses (e.g., `200 → 20` paired with `200 → 380`) are caught in `O(columns)` memory.
  - `HASH_MISMATCH` & `ROW_LINKAGE_MISMATCH`: **type-preserving SHA-256** (`1 != "1"`, `True != "true"`, `None != ""`, `1 != 1.0`, missing `!= null`). Use `--key <col>` for primary-key alignment, uniqueness (`DUPLICATE_KEY`), and per-key hashing, or `--ignore-order` with automatic joint-tuple hashing across all `--immutable` columns.
- **Cryptographic seal manifests (`seal` / `verify`)**:
  - Writes deeply validated `.diffseal/manifest.json` (`schema_version: 3`, validating `row_count`, every immutable column hash, `keyed_rows` completeness including `lens`/`imm`/`empty`/`ph`, `len_hist` bucket sums, and `immutable_row_hashes`; empty `{}` or zero-file directory seals fail with `EXIT 2`; existing / `--readonly` `0444` manifests refuse overwrite unless `--force` is passed).
  - **Backwards-compatible migration**: legacy `schema_version: 1` (v1.0.0) and `schema_version: 2` (v1.1.0 keyed & v1.2.0) manifests remain verifiable with explicit migration warnings instead of silent skips or raw crashes.
  - **Cross-entrypoint parity (`data verify` = `verify --manifest` = `verify --staged` = Git `pre-commit` = Claude `Stop`)**: unified `_check_keyed_records` (for `--key`) and `immutable_row_hashes` (for unkeyed `--allow-row-delta > 0` + `--immutable`) guarantee identical PASS/BLOCK decisions across all 5 entrypoints, verified by an automated 18-scenario × 5-entrypoint differential test matrix.
  - **Dynamic hook configuration**: installed Git `pre-commit` and Claude `Stop` hooks read `.diffseal.json` dynamically at runtime (never hardcoding default `--protect` at install time) and merge `.diffseal.json`, explicit CLI `--protect`, and manifest `protected_globs`, checking both working-tree and staged blobs via `git show :<path>`.
- **Protected-path enforcement (`diff audit --protect ...`)**:
  - Runs with `git -c core.quotepath=false -M` (handles CJK/Unicode paths cleanly), checks **both** source and destination paths (catching deletions and `git mv` out of protected dirs), and inspects untracked files in protected dirs.

### 2. Heuristic checks (signal-based diff scanner)

- **`diff audit` test-weakening scanner** (enabled by default on test files; disable with `--no-test-scan`):
  - `TEST_SKIP_INTRODUCED`: net newly added `@pytest.mark.skip`, `@pytest.mark.xfail`, `unittest.skip`, `it.skip(`, `xit(`, `t.Skip(`, `#[ignore]` (ignores comment-only lines without misclassifying Rust `#[ignore]` attributes, and ignores moving an existing skip decorator).
  - `ASSERTIONS_REDUCED` & `ASSERTION_COMMENTED_OUT`: net decrease in `assert` / `expect(` / `assert_eq!` or newly commented-out assertions.
  - `EXCEPTION_SWALLOWED`: single-line (`try { run(); } catch {}`, `except: pass`) and **multiline** Python `except ...:\n    pass` / `...` and JS/TS `} catch (e) {\n}`.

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

## Reproducible benchmark & memory complexity

Measured on Apple Silicon macOS (Python 3.15, 20,000-row JSONL, 3 columns, `--min-len-ratio 0.85`, zero external dependencies; core runtime measured without `tracemalloc`, peak heap measured via `tracemalloc`):

| Operation | Rows | Core Runtime | Wall Time | Peak Python Heap | Memory Complexity |
| --- | ---: | ---: | ---: | ---: | --- |
| `seal` (streaming + bounded `len_hist`) | 20,000 | `146.9 ms` | `223.0 ms` | **`260.3 KiB`** | **`O(columns)`** |
| `verify --manifest` (streaming) | 20,000 | `131.2 ms` | `210.3 ms` | **`154.4 KiB`** | **`O(columns)`** |
| `data verify` (streaming ordered, clean) | 20,000 | `282.2 ms` | `345.5 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `data verify` (streaming, **all 20k rows failing**) | 20,000 | `272.9 ms` | `330.5 ms` | **`288.7 KiB`** | **`O(columns)`** |
| `seal --key id` (strict per-key row seals) | 20,000 | `228.8 ms` | `306.7 ms` | `23.6 MiB` | **`O(rows)`** |
| `verify --manifest` (strict keyed) | 20,000 | `318.5 ms` | `404.7 ms` | `40.1 MiB` | **`O(rows)`** |
| `data verify --key id` (key-aligned) | 20,000 | `310.3 ms` | `404.8 ms` | `49.8 MiB` | **`O(rows)`** |

Reproduce all 37 tests (including the 18×5 cross-entrypoint differential matrix) and all 7 benchmark rows locally:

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
    print(f"{name:42s} | rc={r.returncode} | core={core:6.1f} ms | wall={wall:6.1f} ms | peak={pks}")
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    rows = [json.dumps({"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "label": i % 3}) for i in range(20000)]
    bad = [json.dumps({"id": f"r_{i:05d}", "seq": "", "label": i % 3}) for i in range(20000)]
    raw_p, out_p, bad_p, mu, mk = p/"raw.jsonl", p/"out.jsonl", p/"bad.jsonl", p/"mu.json", p/"mk.json"
    raw_p.write_text("\n".join(rows)+"\n"); out_p.write_text("\n".join(rows)+"\n"); bad_p.write_text("\n".join(bad)+"\n")
    bench("seal (streaming + len_hist)", lambda: diffseal.build_manifest([str(raw_p)], [], require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mu), "--force"], p)
    bench("verify --manifest (streaming)", lambda: diffseal.verify_manifest(mu), ["verify", "--manifest", str(mu)], p)
    bench("data verify (streaming ordered, clean)", lambda: diffseal.verify_datasets(raw_p, out_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("data verify (streaming, all 20k failing)", lambda: diffseal.verify_datasets(raw_p, bad_p, require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(bad_p), "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
    bench("seal --key id (strict keyed)", lambda: diffseal.build_manifest([str(raw_p)], [], key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["seal", str(raw_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85", "--manifest", str(mk), "--force"], p)
    bench("verify --manifest (strict keyed)", lambda: diffseal.verify_manifest(mk), ["verify", "--manifest", str(mk)], p)
    bench("data verify --key id (key-aligned)", lambda: diffseal.verify_datasets(raw_p, out_p, key_col="id", require_cols=["id","seq"], immutable_cols=["seq"], min_len_ratio=0.85), ["data", "verify", str(raw_p), str(out_p), "--key", "id", "--require", "id,seq", "--immutable", "seq", "--min-len-ratio", "0.85"], p)
EOF
```

---

## Boundaries

- **Unkeyed streaming histogram quantization margin**: unkeyed `seal` / `verify --manifest` uses a fixed ~1.12× logarithmic bucket histogram (`O(columns)` memory) with **zero false positives** for any edit satisfying `out_len / raw_len >= min_len_ratio`. It guarantees catching masked truncations below `min_len_ratio / 1.12` (e.g., `< 75.9%` at `min_len_ratio=0.85`) and any drop below `min_len`; for exact per-row boundary enforcement between `75.9%` and `85%` when masked by pre-existing shorter rows, use `--key <col>`.
- **Unkeyed row deletion with pre-existing empties**: without `--key`, deleting a row that was already empty while emptying one surviving row leaves the column's empty count unchanged; use `--key <col>` for exact per-row identity tracking under `--allow-row-delta > 0`.
- **Single-file JSON arrays**: Python stdlib `json.loads` loads top-level `[...]` JSON arrays into memory (`O(rows)`); use JSONL, CSV, or TSV for constant-memory streaming on large datasets.
- **Structural & cryptographic, not semantic**: `diffseal` guarantees fields weren't silently emptied, truncated, type-coerced, or swapped, but does not judge subjective prose quality or subtle logic bugs inside allowed code edits.
- **Heuristic diff scanner**: `diff audit`'s test-weakening checks operate on unified diffs without a full multi-language AST parser; semantically tautological rewrites (`assert True`) should be caught by pairing `diffseal` with real CI and coverage gates.
- **Not an OS sandbox**: an agent with unrestricted shell write permissions in the same workspace could modify local hooks or files unless `diffseal verify` and `diffseal diff audit` also run in an external CI or user-controlled hook. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
