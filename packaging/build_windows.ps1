# Builds dist\BeatSync\BeatSync.exe and dist\BeatSync-windows-x64.zip. Run from the project root:
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
$ErrorActionPreference = "Stop"
python -m venv .build-venv
.\.build-venv\Scripts\python -m pip install --upgrade pip
.\.build-venv\Scripts\python -m pip install -r requirements.txt pyinstaller
.\.build-venv\Scripts\python -m PyInstaller --noconfirm --clean packaging\beat-sync.spec
Compress-Archive -Path dist\BeatSync -DestinationPath dist\BeatSync-windows-x64.zip -Force
Write-Host "Done: dist\BeatSync\BeatSync.exe"
