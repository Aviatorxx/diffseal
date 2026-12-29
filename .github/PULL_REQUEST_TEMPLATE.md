## Summary
- What does this PR change and why?

## Verification
- [ ] `python3 -m unittest discover -s tests -p "test_*.py" -v` passes locally
- [ ] `bash tests/test_install.sh` passes locally
- [ ] Zero third-party dependencies added; Python 3.9+ compatible
- [ ] Cross-entrypoint parity (`data verify` / `verify` / `--staged` / `pre-commit` / `claude-stop`) preserved
- [ ] Bilingual docs (`README.md` / `README.zh-CN.md`) updated if user-facing behavior changed
