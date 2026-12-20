#!/usr/bin/env bash
set -euo pipefail

# Idempotent installer for the standalone broadcast-subtitles Agent Skill.
# Defaults to symlink install into Antigravity (~/.gemini/config/skills/).
# Pass --copy when installing onto environments or shared folders where symlinks are undesirable.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_NAME="broadcast-subtitles"
SKILL_SRC="${REPO_ROOT}/skills/${SKILL_NAME}"

INSTALL_ANTIGRAVITY=0
INSTALL_CODEX=0
INSTALL_CLAUDE=0
USE_COPY=0
CUSTOM_DIRS=()

usage() {
  cat <<'EOF'
Usage: ./install_skills.sh [options]

Options:
  --antigravity       Install to ~/.gemini/config/skills (default if no target flag given)
  --codex             Install to ~/.agents/skills
  --claude            Install to ~/.claude/skills
  --dir <path>        Install to a custom skills directory (repeatable)
  --copy              Copy the self-contained skill directory instead of creating a symlink
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --antigravity) INSTALL_ANTIGRAVITY=1; shift ;;
    --codex)       INSTALL_CODEX=1; shift ;;
    --claude)      INSTALL_CLAUDE=1; shift ;;
    --copy)        USE_COPY=1; shift ;;
    --dir)
      [[ $# -ge 2 ]] || { echo "ERROR: --dir requires a path" >&2; exit 1; }
      CUSTOM_DIRS+=("$2"); shift 2 ;;
    -h|--help)     usage; exit 0 ;;
    *)             echo "ERROR: unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

if [[ $INSTALL_ANTIGRAVITY -eq 0 && $INSTALL_CODEX -eq 0 && $INSTALL_CLAUDE -eq 0 && ${#CUSTOM_DIRS[@]} -eq 0 ]]; then
  INSTALL_ANTIGRAVITY=1
fi

if [[ ! -f "${SKILL_SRC}/SKILL.md" ]]; then
  echo "ERROR: missing skill source ${SKILL_SRC}/SKILL.md" >&2
  exit 1
fi

TARGET_DIRS=()
[[ $INSTALL_ANTIGRAVITY -eq 1 ]] && TARGET_DIRS+=("${HOME}/.gemini/config/skills")
[[ $INSTALL_CODEX -eq 1 ]]       && TARGET_DIRS+=("${HOME}/.agents/skills")
[[ $INSTALL_CLAUDE -eq 1 ]]      && TARGET_DIRS+=("${HOME}/.claude/skills")
if [[ ${#CUSTOM_DIRS[@]} -gt 0 ]]; then
  for d in "${CUSTOM_DIRS[@]}"; do
    TARGET_DIRS+=("$d")
  done
fi

for target_dir in "${TARGET_DIRS[@]}"; do
  mkdir -p "$target_dir"
  dst="${target_dir}/${SKILL_NAME}"
  echo "Installing ${SKILL_NAME} into: ${target_dir}"

  if [[ $USE_COPY -eq 1 ]]; then
    if [[ -L "$dst" ]]; then
      rm "$dst"
    elif [[ -e "$dst" ]]; then
      echo "ERROR: refusing to overwrite existing path in --copy mode: ${dst}" >&2
      exit 1
    fi
    cp -R "$SKILL_SRC" "$dst"
    find "$dst" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
    echo "  [copied]  ${SKILL_NAME} -> ${dst}"
  else
    if [[ -L "$dst" ]]; then
      current="$(readlink "$dst")"
      if [[ "$current" == "$SKILL_SRC" ]]; then
        echo "  [ok]      ${SKILL_NAME} -> ${SKILL_SRC}"
        continue
      fi
      rm "$dst"
    elif [[ -e "$dst" ]]; then
      echo "ERROR: refusing to overwrite non-symlink path: ${dst}" >&2
      exit 1
    fi
    ln -s "$SKILL_SRC" "$dst"
    echo "  [linked]  ${SKILL_NAME} -> ${SKILL_SRC}"
  fi
done

echo "Done."
