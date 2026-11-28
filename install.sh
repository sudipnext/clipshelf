#!/usr/bin/env bash
# clipshelf installer — https://github.com/sudipnext/clipshelf
#
# Install or upgrade (one line):
#   curl -fsSL https://raw.githubusercontent.com/sudipnext/clipshelf/main/install.sh | bash
#
# Options (when piping, pass them after `bash -s --`):
#   --version vX.Y.Z   install a specific release instead of the latest
#   --yes              install missing system packages without asking
#   --uninstall        remove clipshelf (your history is kept)
#   --dry-run          check the system and download, but don't install
#   --help             show this help
#
# Environment:
#   CLIPSHELF_VERSION    same as --version
#   CLIPSHELF_SOURCE     install from a local clipshelf.py instead of downloading

set -euo pipefail

REPO="sudipnext/clipshelf"
VERSION="${CLIPSHELF_VERSION:-latest}"
ASSUME_YES=0
DRY_RUN=0
ACTION="install"
BIN="${HOME}/.local/bin/clipshelf"

# ── output helpers ────────────────────────────────────────────────────────────
if [ -t 1 ]; then
  B=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'; YLW=$'\033[33m'; BLU=$'\033[34m'; RST=$'\033[0m'
else
  B=""; DIM=""; RED=""; GRN=""; YLW=""; BLU=""; RST=""
fi
info() { printf '%s==>%s %s\n' "${BLU}${B}" "${RST}" "$*"; }
ok()   { printf ' %s✓%s %s\n' "${GRN}" "${RST}" "$*"; }
warn() { printf ' %s!%s %s\n' "${YLW}${B}" "${RST}" "$*" >&2; }
die()  { printf '%serror:%s %s\n' "${RED}${B}" "${RST}" "$*" >&2; exit 1; }

usage() { sed -n '2,17p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; }

# ── arguments ─────────────────────────────────────────────────────────────────
while [ $# -gt 0 ]; do
  case "$1" in
    --version)   [ $# -ge 2 ] || die "--version needs a value, e.g. v1.0.0"; VERSION="$2"; shift ;;
    --version=*) VERSION="${1#*=}" ;;
    -y|--yes)    ASSUME_YES=1 ;;
    --uninstall) ACTION="uninstall" ;;
    --dry-run)   DRY_RUN=1 ;;
    -h|--help)   usage; exit 0 ;;
    *)           die "unknown option: $1 (try --help)" ;;
  esac
  shift
done
case "$VERSION" in latest|v*) ;; *) VERSION="v${VERSION}" ;; esac

[ "$(uname -s)" = "Linux" ] || die "clipshelf is for Linux desktops only."
[ "$(id -u)" -ne 0 ] || die "run this as your normal user, not root (sudo is used only if packages are missing)."

printf '\n%s  clipshelf%s %s— clipboard history for Linux%s\n\n' "${B}" "${RST}" "${DIM}" "${RST}"

# ── uninstall ─────────────────────────────────────────────────────────────────
if [ "$ACTION" = "uninstall" ]; then
  # delegate to the dedicated uninstaller
  UN="$(mktemp)"; trap 'rm -f "$UN"' EXIT
  if command -v curl >/dev/null 2>&1; then curl -fsSL "https://raw.githubusercontent.com/${REPO}/main/uninstall.sh" -o "$UN"
  else wget -q "https://raw.githubusercontent.com/${REPO}/main/uninstall.sh" -O "$UN"; fi
  exec bash "$UN" $([ "$ASSUME_YES" -eq 1 ] && echo --yes)
fi

# ── helpers ───────────────────────────────────────────────────────────────────
ask() {  # ask "question" -> 0 for yes
  [ "$ASSUME_YES" -eq 1 ] && return 0
  if [ -r /dev/tty ]; then
    printf '%s?%s %s [Y/n] ' "${BLU}${B}" "${RST}" "$1" > /dev/tty
    local reply=""
    read -r reply < /dev/tty || true
    case "$reply" in ""|y|Y|yes|YES) return 0 ;; esac
  fi
  return 1
}

fetch() {  # fetch URL DEST
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 2 "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -q "$1" -O "$2"
  else
    die "need curl or wget to download clipshelf."
  fi
}

have_python()  { command -v python3 >/dev/null 2>&1; }
have_gtk()     { python3 - >/dev/null 2>&1 <<'PY'
import gi
gi.require_version("Gtk", "3.0"); gi.require_version("Gdk", "3.0"); gi.require_version("GdkX11", "3.0")
from gi.repository import GLib, Gio, GdkPixbuf  # noqa: F401
PY
}
have_xlibs()   { python3 -c 'import ctypes; ctypes.CDLL("libX11.so.6"); ctypes.CDLL("libXtst.so.6")' >/dev/null 2>&1; }

detect_packages() {  # sets PM_NAME, PM_CMD, PKGS
  if command -v apt-get >/dev/null 2>&1; then
    PM_NAME="apt";    PM_CMD="apt-get install -y";             PKGS="python3 python3-gi gir1.2-gtk-3.0 libxtst6"
  elif command -v dnf >/dev/null 2>&1; then
    PM_NAME="dnf";    PM_CMD="dnf install -y";                 PKGS="python3 python3-gobject gtk3 libXtst"
  elif command -v yum >/dev/null 2>&1; then
    PM_NAME="yum";    PM_CMD="yum install -y";                 PKGS="python3 python3-gobject gtk3 libXtst"
  elif command -v pacman >/dev/null 2>&1; then
    PM_NAME="pacman"; PM_CMD="pacman -S --needed --noconfirm"; PKGS="python python-gobject gtk3 libxtst"
  elif command -v zypper >/dev/null 2>&1; then
    PM_NAME="zypper"; PM_CMD="zypper --non-interactive install"; PKGS="python3 python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0 libXtst6"
  elif command -v xbps-install >/dev/null 2>&1; then
    PM_NAME="xbps";   PM_CMD="xbps-install -y";                PKGS="python3 python3-gobject gtk+3 libXtst"
  elif command -v apk >/dev/null 2>&1; then
    PM_NAME="apk";    PM_CMD="apk add";                        PKGS="python3 py3-gobject3 gtk+3.0 libxtst"
  elif command -v eopkg >/dev/null 2>&1; then
    PM_NAME="eopkg";  PM_CMD="eopkg install -y";               PKGS="python3 python3-gobject libgtk-3 libxtst"
  else
    PM_NAME=""; PM_CMD=""; PKGS=""
  fi
}

# ── 1. system check ───────────────────────────────────────────────────────────
info "Checking your system"
DISTRO="$( (. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-$ID}") || uname -sr)"
ok "System: ${DISTRO}"

SESSION="${XDG_SESSION_TYPE:-}"
[ -n "$SESSION" ] || { [ -n "${WAYLAND_DISPLAY:-}" ] && SESSION="wayland"; } || true
[ -n "$SESSION" ] || { [ -n "${DISPLAY:-}" ] && SESSION="x11"; } || true
case "$SESSION" in
  x11)     ok "Display session: X11" ;;
  wayland) warn "You are on a Wayland session. Wayland only lets the focused app read the clipboard,"
           warn "so history capture and auto-paste won't work reliably. Pick \"... on Xorg\" at the login screen." ;;
  *)       warn "No graphical session detected (over SSH?). clipshelf will start at your next desktop login." ;;
esac
DESKTOP="${XDG_CURRENT_DESKTOP:-unknown}"
ok "Desktop: ${DESKTOP}"

missing=()
have_python || missing+=("Python 3")
if have_python; then
  have_gtk   || missing+=("GTK 3 for Python (PyGObject)")
  have_xlibs || missing+=("libXtst")
fi

if [ ${#missing[@]} -eq 0 ]; then
  ok "Python 3, GTK 3 and Xlib are present — nothing extra to install"
else
  warn "Missing: ${missing[*]}"
  detect_packages
  [ -n "$PM_NAME" ] || die "couldn't detect your package manager. Install Python 3, PyGObject (GTK 3) and libXtst, then re-run."
  SUDO=""
  command -v sudo >/dev/null 2>&1 && SUDO="sudo" || { command -v doas >/dev/null 2>&1 && SUDO="doas"; } || true
  [ -n "$SUDO" ] || die "need root to install: ${PM_CMD} ${PKGS}"
  CMD="${SUDO} ${PM_CMD} ${PKGS}"
  if [ "$DRY_RUN" -eq 1 ]; then
    warn "dry run: would run: ${CMD}"
  elif ask "Install them now with: ${CMD}"; then
    [ "$PM_NAME" = "apt" ] && $SUDO apt-get update -qq || true
    $CMD
    have_python && have_gtk && have_xlibs || die "dependencies still missing after install — please install them manually."
    ok "Dependencies installed"
  else
    die "cancelled. Install them yourself with: ${CMD}"
  fi
fi

# ── 2. download ───────────────────────────────────────────────────────────────
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
SRC="$TMP/clipshelf.py"

if [ -n "${CLIPSHELF_SOURCE:-}" ]; then
  info "Using local file ${CLIPSHELF_SOURCE}"
  cp "$CLIPSHELF_SOURCE" "$SRC"
else
  if [ "$VERSION" = "latest" ]; then
    URL="https://github.com/${REPO}/releases/latest/download/clipshelf.py"
  else
    URL="https://github.com/${REPO}/releases/download/${VERSION}/clipshelf.py"
  fi
  info "Downloading clipshelf (${VERSION})"
  if ! fetch "$URL" "$SRC" 2>/dev/null; then
    [ "$VERSION" = "latest" ] || die "release ${VERSION} not found at ${URL}"
    warn "no release asset found, falling back to the main branch"
    fetch "https://raw.githubusercontent.com/${REPO}/main/clipshelf.py" "$SRC" || die "download failed — check your internet connection."
  fi
fi

head -n 1 "$SRC" | grep -q python3 && grep -q '^APP = "clipshelf"' "$SRC" \
  || die "the downloaded file doesn't look like clipshelf — aborting."
python3 -m py_compile "$SRC" 2>/dev/null || die "the downloaded file is corrupted (does not compile)."
NEW_VER="$(python3 "$SRC" --version 2>/dev/null | awk '{print $2}')"
ok "Got clipshelf ${NEW_VER:-?}"

if [ -x "$BIN" ]; then
  OLD_VER="$(python3 "$BIN" --version 2>/dev/null | awk '{print $2}' || true)"
  ok "Upgrading from ${OLD_VER:-an older version} (history and settings are kept)"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  info "Dry run finished — nothing was installed."
  exit 0
fi

# ── 3. install ────────────────────────────────────────────────────────────────
info "Installing"
python3 "$SRC" install

printf '\n%s%s✓ clipshelf is ready.%s\n' "${GRN}" "${B}" "${RST}"
case "$DESKTOP" in
  *GNOME*|*gnome*|*Unity*|*Budgie*|*Pantheon*)
    printf '  Press %sSuper+V%s to open your clipboard history.\n' "${B}" "${RST}" ;;
  *)
    printf '  Bind a shortcut to %s%s show%s in your desktop'"'"'s keyboard settings\n' "${B}" "$BIN" "${RST}"
    printf '  (or open "Clipboard History" from your app menu).\n' ;;
esac
printf '  Uninstall any time with: %scurl -fsSL https://raw.githubusercontent.com/%s/main/uninstall.sh | bash%s\n\n' \
  "${DIM}" "$REPO" "${RST}"
