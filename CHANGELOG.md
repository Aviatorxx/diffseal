# Changelog

All notable changes to `diffseal` are documented in this file.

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
