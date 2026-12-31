param(
    [string]$ReleaseNotes = ""
)

$ErrorActionPreference = "Stop"

$HubDir = Split-Path $PSScriptRoot -Parent
Set-Location $HubDir

$AppVersion = (& .\.venv\Scripts\python.exe -c "from core.version import APP_VERSION; print(APP_VERSION)").Trim()
if (-not $AppVersion) {
    throw "Failed to read APP_VERSION from core/version.py"
}

Write-Host "[1/3] Building CloudIndexHub.exe (v$AppVersion) via PyInstaller..." -ForegroundColor Cyan
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean packaging\CloudIndexHub.spec

$isccCandidates = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$iscc = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) {
    throw "ISCC.exe (Inno Setup 6) not found. Install via: winget install JRSoftware.InnoSetup"
}

Write-Host "[2/3] Compiling Windows Setup installer (v$AppVersion) via Inno Setup..." -ForegroundColor Cyan
& $iscc "/DMyAppVersion=$AppVersion" "packaging\CloudIndexHub.iss"

Write-Host "[3/3] Generating release/latest.json with SHA-256..." -ForegroundColor Cyan
if ($ReleaseNotes) {
    .\.venv\Scripts\python.exe packaging\generate_manifest.py --notes $ReleaseNotes
} else {
    .\.venv\Scripts\python.exe packaging\generate_manifest.py
}

Write-Host "[DONE] Release artifacts generated in: $(Join-Path $HubDir 'release')" -ForegroundColor Green
Get-ChildItem (Join-Path $HubDir "release")
