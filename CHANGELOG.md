# Changelog

All notable changes to `diffseal` are documented in this file.

## [1.0.0] - 2026-12-26

### Added
- Zero-dependency Python 3.9+ CLI (`skills/diffseal/scripts/diffseal.py`) with deterministic exit codes (`0` verified, `1` violation blocked, `2` usage/config error) and `--json` output.
- **Multi-format dataset verification** (`data verify`): supports JSONL, JSON arrays, CSV, and TSV plus nested dot-paths (`messages.1.content`). Detects row-count drift, dropped columns, silent empty fields, newly introduced placeholder/redaction markers (`[omitted]`, `[redacted]`, `<removed>`, etc.), length-collapse truncation (`--min-len-ratio`), and immutable-column SHA-256 mismatches (ordered or `--ignore-order`).
- **Cryptographic seal manifests** (`seal` / `verify`): seals datasets and protected directories/files into `.diffseal/manifest.json` (with optional `--readonly` `0444` lock).
- **Git diff silent-tampering audit** (`diff audit`): blocks unauthorized edits to protected paths and detects test weakening (`@pytest.mark.skip`, `it.skip(`, `t.Skip(`, `#[ignore]`, net assertion reduction, commented-out assertions, and bare `except: pass` / `catch {}`).
- **Hook & instruction helpers** (`hook print` / `hook install`): ready-to-use Git `pre-commit`, Claude Code `Stop` hook JSON, and `AGENTS.md` rule templates.
- **Agent Skill bundle** (`skills/diffseal/SKILL.md`), conflict-safe `install.sh`, `pyproject.toml`, full `unittest` suite, and GitHub Actions CI.
