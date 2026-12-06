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

a = Analysis([str(root / "main.py")], pathex=[str(root)], datas=datas, hiddenimports=hiddenimports,
             excludes=["tkinter", "unittest", "pydoc"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="BeatSync", console=False,
          icon=str(icon) if icon.exists() and sys.platform == "win32" else None)
coll = COLLECT(exe, a.binaries, a.datas, name="BeatSync")
