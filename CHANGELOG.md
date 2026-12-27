# Changelog

All notable changes to `diffseal` are documented in this file.

## [1.2.0] - 2026-12-27

### Fixed (P0 Reliability & Cross-Entrypoint Unification)
- **Strict per-row manifest truncation & keyed seals**: `seal --key <col>` now records compact `keyed_rows` seals shared with `data verify --key` via one unified `_check_keyed_records` engine, catching exact per-row truncation even when short rows and compensatory growth hide `min_len`/`p10_len`/`total_chars`; unkeyed manifests also enforce a bounded 32-bucket log2 length histogram.
- **Unified `--key` + `--allow-row-delta` + `--immutable` semantics**: replacing all keys under `--allow-row-delta > 0` is blocked (`KEYS_DROPPED` + `KEYS_ADDED`), legitimate row deletion within delta passes without false `HASH_MISMATCH`, and mutating any retained row is caught across both `data verify` and `manifest verify` (and via ordered subsequence / multiset subset checks when unkeyed).
- **Ordered per-row length checks under `--allow-row-delta > 0`**: `data verify` no longer disables per-row truncation, empty, or placeholder checks when `raw_rows == out_rows`.
- **Unified Git `pre-commit`, Claude `Stop`, and `verify --staged` protection**: added `run_unified_repo_check` and `hook pre-commit`; custom sealed `protected_globs` directories are auto-merged across all entrypoints (blocking newly staged or untracked files inside custom sealed directories), and `hook claude-stop` now verifies BOTH working-tree and staged manifests.
- **Deep manifest schema validation & legacy v1 compatibility**: missing immutable column hashes, invalid SHA-256 hex, or missing `keyed_rows` fail with `EXIT 2`; legacy `schema_version: 1` manifests from v1.0.0 verify cleanly using v1 untyped hashing with an explicit deprecation/migration warning instead of false-positiving on unmodified files.

### Fixed (P1 Edge Cases & Bounded Memory)
- Fixed `COMMENT_LINE_PATTERN` negative lookahead `(?!\[)` so Rust `#[ignore]` attributes are no longer skipped as `#` comments; expanded JS/TS catch pattern to catch single-line `try { run(); } catch {}`.
- Strict `.diffseal.json` field type validation plus `JsonFriendlyArgumentParser` so invalid config values or invalid CLI arguments with `--json` always return `EXIT 2` and valid JSON error payloads.
- Reject sealing empty directories with 0 datasets (`EXIT 2`) at `seal` time instead of emitting an un-verifiable manifest.
- Replaced unbounded violation row lists and `seal --min-len-ratio` length arrays with `BoundedCollector` (capped at 5 sample rows) and a fixed 32-bucket histogram (289 KiB peak heap on 20,000 all-failing rows; 261 KiB on 20,000-row streaming `seal`).
- Updated bilingual READMEs with freshly observed v1.2.0 CLI outputs, exact complexity table (`O(columns)` vs `O(rows)`), and reproducible 20k benchmark command.

## [1.1.0] - 2026-12-26

### Fixed (P0 Reliability)
- **Staged Git index verification (`verify --staged`)**: Git `pre-commit` now verifies the exact dataset and protected-file blobs staged in the Git index (`git show :<path>`), closing the split-brain gap where tampered staged data could be committed if the working tree looked clean.
- **Fail-closed Git hook**: `pre-commit` now blocks (`exit 1`) by default when the `diffseal` CLI is missing instead of silently skipping with `exit 0` (opt-out requires explicit `DIFFSEAL_ALLOW_MISSING=1`).
- **Official Claude Code `Stop` hook protocol (`hook claude-stop`)**: blocks via exit code `2` + `stderr` feedback (or `--json-decision` JSON block payload), checks working tree + staged diff + untracked protected files + manifest, resolves installed skill/CLI paths portably, and honors `stop_hook_active` to prevent infinite loops.
- **Cross-row linkage & primary-key alignment**: added `--key <col>` (uniqueness, duplicate/drop/add detection, per-key alignment) plus automatic joint-tuple unordered SHA-256 across all `--immutable` columns under `--ignore-order`.
- **Strict manifest, column, and overwrite guards**: empty `{}` or zero-target manifests fail with `EXIT 2`; misspelled `--require`/`--immutable`/`--key` columns fail loudly with `EXIT 2`; `seal` refuses to overwrite existing or `--readonly` (`0444`) manifests without `--force`.
- **Type-preserving canonical hashing**: distinguishes JSON `1` vs `"1"`, `True` vs `"true"`, `None` vs `""`, `1` vs `1.0`, and missing vs `null`.
- **Git path auditing**: passes `-c core.quotepath=false -M` (and decodes quoted octal patch paths) for CJK/Unicode filenames, checks both `a_path` and `b_path` to catch deletions and moves out of protected directories, and scans untracked files in protected directories.

### Fixed (P1 Detection & False Positives)
- Specifying `--immutable` no longer narrows empty/placeholder/truncation scanning on other dataset columns.
- Single-row truncation can no longer be hidden by another row growing in `--ignore-order`, `--key`, or manifest modes (checks sorted length distribution, `min_len`, and `p10_len`).
- Placeholder checks under `--allow-row-delta > 0` use multiset counts to avoid positional-shift false positives after legitimate row filtering.
- Manifest verification under `--allow-row-delta > 0` compares empty-row increases instead of raw non-empty totals, eliminating false `SILENT_EMPTY_FIELD` alerts on valid filtering.
- Test-weakening scanner now catches multiline Python `except ...:\n    pass`/`...` and multiline JS/TS `} catch (e) {\n}`, ignores comment-only lines for skip regexes, and counts net skip additions so refactoring existing skipped tests does not false-positive.
- Ragged/malformed CSV/TSV rows, `NaN`/out-of-range `--min-len-ratio`, and negative `--allow-row-delta` now consistently fail with `EXIT 2` and valid `--json` error objects.

### Added
- Streaming O(1) row-memory execution for ordered JSONL/CSV/TSV `data verify` and `seal` (~260–296 KiB peak Python heap on 20,000 rows).
- Optional `.diffseal.json` configuration file support (`--config`).
- Enhanced `doctor` self-check validating config, manifest schema, `core.hooksPath`, executable hook bit, and `.claude/settings.json`.
- Expanded 20-suite regression and real `git commit` integration test suite.

## [1.0.0] - 2026-12-26

### Added
- Initial zero-dependency Python 3.9+ CLI, Git/Claude hook printer, `SKILL.md` bundle, conflict-safe `install.sh`, unit tests, and GitHub Actions CI.
