#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_HOME="$(mktemp -d)"
trap 'rm -rf "${TMP_HOME}"' EXIT

export HOME="${TMP_HOME}"

# 1. Dry-run should not create target directory
bash "${REPO_DIR}/install.sh" --target agents --dry-run
if [[ -e "${HOME}/.agents/skills/diffseal" ]]; then
  echo "FAIL: dry-run created target" >&2
  exit 1
fi

# 2. Symlink install and CLI execution
bash "${REPO_DIR}/install.sh" --target agents
test -L "${HOME}/.agents/skills/diffseal"
python3 "${HOME}/.agents/skills/diffseal/scripts/diffseal.py" --version | grep -q "diffseal 1.2.0"

# 3. Conflict refusal when replacing symlink with --copy without --backup
if bash "${REPO_DIR}/install.sh" --target agents --copy 2>/dev/null; then
  echo "FAIL: install.sh overwrote existing link without --backup" >&2
  exit 1
fi

# 4. Replace cleanly with --backup --copy
bash "${REPO_DIR}/install.sh" --target agents --copy --backup
test -d "${HOME}/.agents/skills/diffseal"
test ! -L "${HOME}/.agents/skills/diffseal"
ls "${HOME}/.agents/skills"/diffseal.bak.* >/dev/null

# 5. Uninstall archives managed copy
bash "${REPO_DIR}/install.sh" --target agents --uninstall
test ! -e "${HOME}/.agents/skills/diffseal"

echo "PASS: install.sh smoke tests succeeded"
