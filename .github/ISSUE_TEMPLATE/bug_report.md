---
name: Bug report
about: Report a false negative, false positive, cross-entrypoint mismatch, or crash
title: "[Bug] "
labels: bug
---

## Summary
Describe the bug and whether it is a **false negative** (tampering slipped through), **false positive** (valid edit blocked), **entrypoint mismatch** (e.g., `data verify` vs `verify --manifest` vs `git commit` vs `claude-stop`), or **crash/exit-code violation**.

## Minimal reproduction
```bash
# Exact command(s) and tiny input fixture (JSONL/JSON/CSV/TSV or git diff)
```

## Expected vs Actual output
- **Expected exit code & violation code**:
- **Actual exit code & output**:

## Environment
- `diffseal --version`:
- `python3 --version`:
- OS:
