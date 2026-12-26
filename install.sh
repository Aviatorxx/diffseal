#!/usr/bin/env bash
set -euo pipefail

# Universal zero-Node installer for the diffseal Agent Skill.
# Works across Claude Code, Codex, Hermes, Grok, Antigravity, Cursor, OpenClaw,
# and the shared ~/.agents/skills registry.

SKILL_NAME="diffseal"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="${REPO_DIR}/skills/${SKILL_NAME}"

MODE="symlink"
DRY_RUN=0
UNINSTALL=0
TARGETS=""
BACKUP=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Install the `diffseal` skill into local AI agent skill directories.

Options:
  --target LIST   Comma-separated targets:
                  agents,claude,codex,hermes,grok,antigravity,cursor,openclaw
  --copy          Copy files instead of creating symlinks
  --backup        Archive any conflicting installation before replacing it
  --uninstall     Remove matching symlinks or archive managed copies
  --dry-run       Show planned actions without modifying files
  -h, --help      Show this help message

Examples:
  ./install.sh                              # Auto-detect installed agents
  ./install.sh --target claude,codex        # Install to specific agents
  ./install.sh --copy --target agents       # Copy into ~/.agents/skills
  ./install.sh --uninstall --target agents  # Cleanly uninstall
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target)
      if [[ ! "${2:-}" =~ ^[a-z]+(,[a-z]+)*$ ]]; then
        echo "Expected a comma-separated target list." >&2
        exit 2
      fi
      TARGETS="$2"
      shift 2
      ;;
    --backup) BACKUP=1; shift ;;
    --copy) MODE="copy"; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

if [[ ! -f "${SKILL_SRC}/SKILL.md" ]]; then
  echo "Error: skill source not found at ${SKILL_SRC}/SKILL.md" >&2
  exit 1
fi

target_dir_for() {
  case "$1" in
    agents)      echo "${HOME}/.agents/skills" ;;
    claude)      echo "${HOME}/.claude/skills" ;;
    codex)       echo "${HOME}/.codex/skills" ;;
    hermes)      echo "${HOME}/.hermes/skills" ;;
    grok)        echo "${HOME}/.grok/skills" ;;
    antigravity) echo "${HOME}/.gemini/config/skills" ;;
    cursor)      echo "${HOME}/.cursor/skills" ;;
    openclaw)    echo "${HOME}/.openclaw/skills" ;;
    *) echo "Error: unknown target '$1'" >&2; exit 1 ;;
  esac
}

parent_dir_for() {
  case "$1" in
    agents)      echo "${HOME}/.agents" ;;
    claude)      echo "${HOME}/.claude" ;;
    codex)       echo "${HOME}/.codex" ;;
    hermes)      echo "${HOME}/.hermes" ;;
    grok)        echo "${HOME}/.grok" ;;
    antigravity) echo "${HOME}/.gemini/config" ;;
    cursor)      echo "${HOME}/.cursor" ;;
    openclaw)    echo "${HOME}/.openclaw" ;;
  esac
}

SELECTED=()
if [[ -n "${TARGETS}" ]]; then
  IFS=',' read -r -a SELECTED <<< "${TARGETS}"
else
  for name in agents claude codex hermes grok antigravity cursor openclaw; do
    pdir="$(parent_dir_for "${name}")"
    if [[ -d "${pdir}" ]]; then
      SELECTED+=("${name}")
    fi
  done
  if [[ ${#SELECTED[@]} -eq 0 ]]; then
    SELECTED=("agents")
  fi
fi

run_cmd() {
  if [[ ${DRY_RUN} -eq 1 ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

backup_existing() {
  local dest="$1"
  local stamp
  stamp="$(date +%Y%m%d-%H%M%S)"
  local bak="${dest}.bak.${stamp}"
  while [[ -e "${bak}" || -L "${bak}" ]]; do
    bak="${bak}-1"
  done
  echo "Archiving existing installation: ${dest} -> ${bak}"
  run_cmd mv "${dest}" "${bak}"
}

for target in "${SELECTED[@]}"; do
  base_dir="$(target_dir_for "${target}")"
  dest="${base_dir}/${SKILL_NAME}"

  if [[ ${UNINSTALL} -eq 1 ]]; then
    if [[ -L "${dest}" ]]; then
      link_target="$(readlink "${dest}")"
      if [[ "${link_target}" == "${SKILL_SRC}" ]]; then
        echo "Removing symlink (${target}): ${dest}"
        run_cmd rm "${dest}"
      else
        echo "Skipping unrelated symlink (${target}): ${dest} -> ${link_target}"
      fi
    elif [[ -d "${dest}" && -f "${dest}/scripts/diffseal.py" ]]; then
      backup_existing "${dest}"
    else
      echo "Nothing to uninstall for ${target}: ${dest}"
    fi
    continue
  fi

  run_cmd mkdir -p "${base_dir}"

  if [[ -L "${dest}" ]]; then
    link_target="$(readlink "${dest}")"
    if [[ "${link_target}" == "${SKILL_SRC}" && "${MODE}" == "symlink" ]]; then
      echo "Already linked (${target}): ${dest}"
      continue
    fi
    if [[ ${BACKUP} -eq 1 ]]; then
      backup_existing "${dest}"
    else
      echo "Conflict (${target}): ${dest} already exists. Pass --backup to archive and replace it." >&2
      exit 1
    fi
  elif [[ -e "${dest}" ]]; then
    if [[ ${BACKUP} -eq 1 ]]; then
      backup_existing "${dest}"
    else
      echo "Conflict (${target}): ${dest} already exists. Pass --backup to archive and replace it." >&2
      exit 1
    fi
  fi

  if [[ "${MODE}" == "symlink" ]]; then
    echo "Linking (${target}): ${dest} -> ${SKILL_SRC}"
    run_cmd ln -s "${SKILL_SRC}" "${dest}"
  else
    echo "Copying (${target}): ${SKILL_SRC} -> ${dest}"
    run_cmd cp -R "${SKILL_SRC}" "${dest}"
    run_cmd chmod +x "${dest}/scripts/diffseal.py"
  fi
done
