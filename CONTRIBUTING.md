# Contributing to `diffseal`

Thank you for helping make AI-agent verification deterministic and trustworthy.

## Core design invariants (non-negotiable)

1. **Zero third-party runtime dependencies** — Python 3.9+ standard library only in `skills/diffseal/scripts/diffseal.py`.
2. **Cross-entrypoint parity** — `data verify`, `verify --manifest`, `verify --staged`, Git `pre-commit`, and Claude Code `Stop` must agree on identical policies and mutations.
3. **Never weaken tests or hide errors** — invalid configs, unknown columns, malformed CSV/JSON, and incomplete manifests must fail loudly with `EXIT 2` and valid `--json` payloads.
4. **Honest complexity & boundaries** — preserve `O(columns)` streaming memory for ordered non-filtered JSONL/JSON/CSV/TSV verification and sealing, and document exact mathematical trade-offs in both `README.md` and `README.zh-CN.md`.

## Development workflow

```bash
git clone https://github.com/Aviatorxx/diffseal.git
cd diffseal

# Run the full unit, integration, and 20x5 differential test suite
python3 -m unittest discover -s tests -p "test_*.py" -v

# Run conflict-safe installer smoke tests
bash tests/test_install.sh

# Sanity-check CLI self-diagnostics
python3 skills/diffseal/scripts/diffseal.py doctor --json
```

## Pull request checklist

- [ ] All unit, Git integration, and 20×5 differential tests pass on Python 3.9+
- [ ] New behavior includes regression tests (and differential coverage when touching verification semantics)
- [ ] Any manifest schema change preserves backwards-compatible verification + migration warnings for older schemas
- [ ] `README.md`, `README.zh-CN.md`, `CHANGELOG.md`, and `skills/diffseal/SKILL.md` stay synchronized
- [ ] Any SVG assets in `assets/` pass strict XML validation (`xml.etree.ElementTree.fromstring`)
