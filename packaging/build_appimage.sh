#!/usr/bin/env bash
# Builds dist/BeatSync-<version>-x86_64.AppImage. Run from anywhere:  bash packaging/build_appimage.sh
# Build on an OLD distro (the CI uses Ubuntu 22.04): the AppImage only runs on systems with the same glibc or newer.
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION=$(python3 -c "from compat import APP_VERSION; print(APP_VERSION)")
OUT="dist/BeatSync-${VERSION}-x86_64.AppImage"
APPDIR=build/AppDir

python3 -m PyInstaller --noconfirm --clean packaging/beat-sync.spec

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib"
cp -r dist/BeatSync "$APPDIR/usr/lib/beat-sync"
# Qt's xcb plugin needs libxcb-cursor, which many distros do not install by default: ship it.
CURSOR=$(ldconfig -p | awk '/libxcb-cursor\.so\.0 /{print $NF; exit}')
if [ -n "$CURSOR" ]; then
    cp -L "$CURSOR" "$APPDIR/usr/lib/beat-sync/_internal/"
else
    echo "WARNING: libxcb-cursor.so.0 not found; install libxcb-cursor0 (Debian/Ubuntu) before building" >&2
fi
cp packaging/beat-sync.desktop "$APPDIR/beat-sync.desktop"
cp packaging/beat-sync.png "$APPDIR/beat-sync.png"
cat > "$APPDIR/AppRun" <<'RUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib/beat-sync/BeatSync" "$@"
RUN
chmod +x "$APPDIR/AppRun"

TOOL=build/appimagetool
if [ ! -x "$TOOL" ]; then
    curl -fL -o "$TOOL" https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage
    chmod +x "$TOOL"
fi
mkdir -p dist
ARCH=x86_64 "$TOOL" --appimage-extract-and-run --comp zstd -n "$APPDIR" "$OUT"
echo "Done: $OUT"
