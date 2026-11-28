#!/usr/bin/env bash
# clipshelf uninstaller — https://github.com/sudipnext/clipshelf
#
# Remove clipshelf (one line):
#   curl -fsSL https://raw.githubusercontent.com/sudipnext/clipshelf/main/uninstall.sh | bash
#
# Options (when piping, pass them after `bash -s --`):
#   --purge    also delete your clipboard history and settings
#   --yes      don't ask for confirmation
#   --help     show this help
#
# What gets removed: the background watcher, the Super+V shortcut (GNOME's own
# Super+V binding is restored), the autostart entry, the app launcher and
# ~/.local/bin/clipshelf. Your history is kept unless you pass --purge.

set -euo pipefail

REPO="sudipnext/clipshelf"
PURGE=0
ASSUME_YES=0
BIN="${HOME}/.local/bin/clipshelf"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/clipshelf"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/clipshelf"
AUTOSTART="${HOME}/.config/autostart/clipshelf.desktop"
LAUNCHER="${HOME}/.local/share/applications/clipshelf.desktop"

if [ -t 1 ]; then
  B=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; BLU=$'\033[34m'; RST=$'\033[0m'
else
  B=""; DIM=""; RED=""; GRN=""; YLW=""; BLU=""; RST=""
fi
info() { printf '%s==>%s %s\n' "${BLU}${B}" "${RST}" "$*"; }
ok()   { printf ' %s✓%s %s\n' "${GRN}" "${RST}" "$*"; }
warn() { printf ' %s!%s %s\n' "${YLW}${B}" "${RST}" "$*" >&2; }
die()  { printf '%serror:%s %s\n' "${RED}${B}" "${RST}" "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --purge)   PURGE=1 ;;
    -y|--yes)  ASSUME_YES=1 ;;
    -h|--help) sed -n '2,16p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; exit 0 ;;
    *)         die "unknown option: $1 (try --help)" ;;
  esac
  shift
done

ask() {
  [ "$ASSUME_YES" -eq 1 ] && return 0
  if [ -r /dev/tty ]; then
    printf '%s?%s %s [y/N] ' "${BLU}${B}" "${RST}" "$1" > /dev/tty
    local reply=""
    read -r reply < /dev/tty || true
    case "$reply" in y|Y|yes|YES) return 0 ;; esac
  fi
  return 1
}

fetch() {
  if command -v curl >/dev/null 2>&1; then curl -fsSL --retry 2 "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then wget -q "$1" -O "$2"
  else return 1; fi
}

printf '\n%s  clipshelf%s %s— uninstaller%s\n\n' "${B}" "${RST}" "${DIM}" "${RST}"
command -v python3 >/dev/null 2>&1 || die "python3 not found."

if [ "$PURGE" -eq 1 ]; then
  ask "Remove clipshelf AND permanently delete your clipboard history and settings?" || die "cancelled."
fi

# Prefer the installed copy; if it's gone, fetch one so leftovers (shortcut,
# autostart) still get cleaned up properly.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
RUNNER="$BIN"
if [ ! -f "$RUNNER" ]; then
  warn "$BIN not found — fetching clipshelf to clean up any leftovers"
  RUNNER="$TMP/clipshelf.py"
  fetch "https://raw.githubusercontent.com/${REPO}/main/clipshelf.py" "$RUNNER" \
    || die "couldn't download clipshelf to finish the cleanup."
fi

info "Removing clipshelf"
python3 "$RUNNER" uninstall >/dev/null
ok "Stopped the background watcher"
ok "Removed the Super+V shortcut (GNOME's notification shortcut restored)"
for f in "$AUTOSTART" "$LAUNCHER" "$BIN" "${HOME}/.local/share/icons/hicolor/scalable/apps/clipshelf.svg"; do rm -f "$f"; done
ok "Removed autostart entry, app launcher and $BIN"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$DATA_DIR" "$CONF_DIR"
  ok "Deleted history and settings"
else
  printf '\n  Your history is still in %s%s%s.\n' "${B}" "$DATA_DIR" "${RST}"
  printf '  Delete it with: %scurl -fsSL https://raw.githubusercontent.com/%s/main/uninstall.sh | bash -s -- --purge%s\n' \
    "${DIM}" "$REPO" "${RST}"
fi
printf '\n%s%s✓ clipshelf has been uninstalled.%s\n\n' "${GRN}" "${B}" "${RST}"
