param(
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$HubDir = $PSScriptRoot
$OpenListDir = Join-Path (Split-Path $HubDir -Parent) "openlist"
$OpenListExe = Join-Path $OpenListDir "openlist.exe"
$UvicornExe = Join-Path $HubDir ".venv\Scripts\uvicorn.exe"
$DataDir = Join-Path $HubDir "data"
$PidFile = Join-Path $DataDir ".service_pids.json"

function Test-LocalPort {
    param(
        [string]$HostName = "127.0.0.1",
        [int]$Port
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($HostName, $Port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(300, $false)) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Wait-LocalPort {
    param(
        [int]$Port,
        [int]$TimeoutSeconds = 15
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-LocalPort -Port $Port) {
            return $true
        }
        Start-Sleep -Milliseconds 300
    }
    return $false
}

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

$pids = @{}
if (Test-Path $PidFile) {
    try {
        $existing = Get-Content $PidFile -Raw | ConvertFrom-Json
        if ($existing.openlist_pid) { $pids["openlist_pid"] = [int]$existing.openlist_pid }
        if ($existing.hub_pid) { $pids["hub_pid"] = [int]$existing.hub_pid }
    } catch {
        $pids = @{}
    }
}

# 1. Start OpenList (127.0.0.1:5244)
if (Test-LocalPort -Port 5244) {
    Write-Host "[OK] OpenList is already running on http://127.0.0.1:5244" -ForegroundColor Green
} else {
    if (-not (Test-Path $OpenListExe)) {
        Write-Host "[WARN] openlist.exe not found at: $OpenListExe" -ForegroundColor Yellow
    } else {
        Write-Host "[START] Launching OpenList (127.0.0.1:5244)..." -ForegroundColor Cyan
        $pOpenList = Start-Process -FilePath $OpenListExe `
            -ArgumentList "server" `
            -WorkingDirectory $OpenListDir `
            -WindowStyle Minimized `
            -PassThru
        $pids["openlist_pid"] = $pOpenList.Id
        if (Wait-LocalPort -Port 5244 -TimeoutSeconds 15) {
            Write-Host "[OK] OpenList ready on http://127.0.0.1:5244 (PID: $($pOpenList.Id))" -ForegroundColor Green
        } else {
            Write-Host "[WARN] OpenList did not respond on port 5244 within 15s." -ForegroundColor Yellow
        }
    }
}

# 2. Start Cloud Index Hub (127.0.0.1:8000)
if (Test-LocalPort -Port 8000) {
    Write-Host "[OK] Cloud Index Hub is already running on http://127.0.0.1:8000" -ForegroundColor Green
} else {
    if (-not (Test-Path $UvicornExe)) {
        Write-Host "[ERROR] uvicorn.exe not found at: $UvicornExe" -ForegroundColor Red
        Write-Host "Please create .venv and run: pip install -r requirements.txt" -ForegroundColor Red
        exit 1
    }
    Write-Host "[START] Launching Cloud Index Hub (127.0.0.1:8000)..." -ForegroundColor Cyan
    $pHub = Start-Process -FilePath $UvicornExe `
        -ArgumentList "server:app --host 127.0.0.1 --port 8000 --workers 1" `
        -WorkingDirectory $HubDir `
        -WindowStyle Minimized `
        -PassThru
    $pids["hub_pid"] = $pHub.Id
    if (Wait-LocalPort -Port 8000 -TimeoutSeconds 15) {
        Write-Host "[OK] Cloud Index Hub ready on http://127.0.0.1:8000 (PID: $($pHub.Id))" -ForegroundColor Green
    } else {
        Write-Host "[WARN] Cloud Index Hub did not respond on port 8000 within 15s." -ForegroundColor Yellow
    }
}

# Persist PIDs for stop-all.ps1
$pids | ConvertTo-Json | Set-Content -Path $PidFile -Encoding UTF8

# 3. Open browser
if (-not $NoBrowser) {
    Write-Host "[OPEN] Opening http://127.0.0.1:8000 in default browser..." -ForegroundColor Cyan
    Start-Process "http://127.0.0.1:8000"
}

Write-Host "All services started. Double-click stop-all.bat anytime to stop both services." -ForegroundColor Green
