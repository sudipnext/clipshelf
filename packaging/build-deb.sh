#!/usr/bin/env bash
# Build an architecture-independent .deb for Debian, Ubuntu, Mint, Pop!_OS, elementary, ...
#   bash packaging/build-deb.sh [output-dir]      (default: dist/)
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="$(python3 clipshelf.py --version | awk '{print $2}')"
OUT="${1:-dist}"
mkdir -p "$OUT"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PKG="$WORK/clipshelf_${VERSION}_all"

install -Dm755 clipshelf.py                 "$PKG/usr/bin/clipshelf"
install -Dm644 packaging/clipshelf.desktop  "$PKG/usr/share/applications/clipshelf.desktop"
python3 clipshelf.py icon > "$WORK/clipshelf.svg"
install -Dm644 "$WORK/clipshelf.svg"       "$PKG/usr/share/icons/hicolor/scalable/apps/clipshelf.svg"
install -Dm644 README.md                    "$PKG/usr/share/doc/clipshelf/README.md"

cat > "$PKG/usr/share/doc/clipshelf/copyright" <<COPY
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: clipshelf
Source: https://github.com/sudipnext/clipshelf

Files: *
Copyright: 2026 sudipnext
License: MIT
COPY
sed 's/^$/./; s/^/ /' LICENSE >> "$PKG/usr/share/doc/clipshelf/copyright"

printf 'clipshelf (%s) stable; urgency=medium\n\n  * Release %s. See https://github.com/sudipnext/clipshelf/releases\n\n -- sudipnext <84361080+sudipnext@users.noreply.github.com>  %s\n' \
  "$VERSION" "$VERSION" "$(date -R)" | gzip -9n > "$PKG/usr/share/doc/clipshelf/changelog.gz"

chmod 644 "$PKG/usr/share/doc/clipshelf/copyright" "$PKG/usr/share/doc/clipshelf/changelog.gz"
mkdir -p "$PKG/DEBIAN"
cat > "$PKG/DEBIAN/control" <<CTRL
Package: clipshelf
Version: $VERSION
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.8), python3-gi, gir1.2-gtk-3.0, libxtst6
Installed-Size: $(du -sk "$PKG/usr" | cut -f1)
Maintainer: sudipnext <84361080+sudipnext@users.noreply.github.com>
Homepage: https://github.com/sudipnext/clipshelf
Description: clipboard history with a Super+V picker
 clipshelf remembers everything you copy - text, links, code and images -
 and brings it back with a Windows-style Super+V popup. Search as you type,
 pin favourites, add your own snippets, and press Enter to paste straight
 into the app you were using.
 .
 After installing, run "clipshelf install" once as your normal user to start
 it at login and bind the Super+V shortcut.
CTRL

cat > "$PKG/DEBIAN/postinst" <<'POST'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database -q /usr/share/applications || true
  command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
  echo ""
  echo "  clipshelf is installed. Run this once as your normal user (not root):"
  echo "      clipshelf install"
  echo "  to start it at login and bind Super+V."
  echo ""
fi
exit 0
POST
chmod 755 "$PKG/DEBIAN/postinst"

dpkg-deb --root-owner-group -Zxz --build "$PKG" "$OUT/clipshelf_${VERSION}_all.deb" >/dev/null
echo "$OUT/clipshelf_${VERSION}_all.deb"
