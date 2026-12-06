# PyInstaller spec. Build from the project root:  pyinstaller packaging/beat-sync.spec
# Produces dist/BeatSync/ (a folder: faster to start and less likely to trip antivirus than --onefile).
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH).parent
datas, hiddenimports = [], []

if sys.platform == "win32":
    datas += collect_data_files("soundcard")                  # soundcard reads its .h files at import time
    hiddenimports += ["soundcard.mediafoundation", "_cffi_backend"]

if (root / "gifs").is_dir():                                  # optional: ship starter GIFs, copied to the user's data folder on first run
    datas.append((str(root / "gifs"), "gifs"))

icon = root / "packaging" / "icon.ico"                        # optional

# Modules the app never imports. PySide6 and Pillow are huge, and PyInstaller pulls in their optional parts.
excludes = ["tkinter", "unittest", "pydoc",
            "PySide6.QtNetwork", "PySide6.QtSvg", "PySide6.QtPdf",
            "PIL._avif", "PIL._webp", "PIL._imagingcms", "PIL._imagingft", "PIL._imagingtk", "yaml"]

a = Analysis([str(root / "main.py")], pathex=[str(root)], datas=datas, hiddenimports=hiddenimports, excludes=excludes)

# Qt files the app never uses. Matched against the path inside the bundle. Biggest wins:
# translations, the software-OpenGL fallback (Windows), the GTK theme and its libraries (Linux), Wayland and Qt-network bits.
# Linux always runs through xcb (see compat.configure_qt_platform).
DROP = (
    "Qt/translations", "/translations/",
    "opengl32sw", "d3dcompiler", "Qt6Pdf", "Qt6Svg", "Qt6Network",
    "imageformats/libqsvg", "imageformats/qsvg", "imageformats/libqtiff", "imageformats/qtiff", "imageformats/libqwebp",
    "imageformats/qwebp", "imageformats/libqicns", "imageformats/qicns", "imageformats/libqtga", "imageformats/qtga",
    "imageformats/libqwbmp", "imageformats/qwbmp", "imageformats/qpdf", "imageformats/libqpdf",
    "plugins/iconengines", "plugins/tls", "plugins/networkinformation", "plugins/generic",
    "plugins/egldeviceintegrations", "plugins/platformthemes/libqgtk3",
    "platforms/libqeglfs", "platforms/libqlinuxfb", "platforms/libqminimal", "platforms/libqvkkhrdisplay", "platforms/libqvnc",
    "platforms/libqwayland", "wayland-", "libQt6Wayland", "libwayland-",
    "platforms/qdirect2d", "platforms/qminimal",
    "libgtk-3", "libgdk-3", "libgdk_pixbuf", "libatk", "libatspi", "libcairo", "libpango", "libepoxy", "libfribidi",
    "libthai", "libdatrie",
    # Font stack: must come from the host. A bundled copy older than the host's /etc/fonts config fails to parse it and crashes.
    "libfontconfig.so", "libfreetype.so", "libharfbuzz.so", "libexpat.so",
    # Same reasoning for the C++ runtime and the graphics stack: the user's system versions are newer than the build machine's.
    "libstdc++.so", "libgcc_s.so", "libGL.so", "libGLX.so", "libEGL.so", "libdrm.so", "libgbm.so",
    # X11/XCB core, D-Bus and GLib: Qt talks to the user's display server and session bus through these, and the AppImage
    # community exclude list leaves them to the host as well. (The libxcb-* helper libraries, e.g. libxcb-cursor, stay bundled.)
    # Keyboard layouts (libxkbcommon): the bundled build aborted on the first key press on a newer distro. Always use the host's.
    "libxkbcommon.so", "libxkbcommon-x11.so",
    "libX11.so", "libX11-xcb.so", "libxcb.so", "libdbus-1.so",
    "libglib-2.0.so", "libgio-2.0.so", "libgobject-2.0.so", "libgmodule-2.0.so", "libgthread-2.0.so",
    "libsystemd.so", "libselinux.so", "libmount.so", "libblkid.so", "libgcrypt.so", "libgpg-error.so",
)
a.binaries = [b for b in a.binaries if not any(pattern in b[0] for pattern in DROP)]
a.datas = [d for d in a.datas if not any(pattern in d[0] for pattern in DROP)]

pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="BeatSync", console=False,
          icon=str(icon) if icon.exists() and sys.platform == "win32" else None)
coll = COLLECT(exe, a.binaries, a.datas, name="BeatSync")
