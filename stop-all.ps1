$ErrorActionPreference = "SilentlyContinue"

$HubDir = $PSScriptRoot
$PidFile = Join-Path $HubDir "data\.service_pids.json"

function Stop-ByVerifiedPid {
    param(
        [int]$TargetPid,
        [string[]]$AllowedNames,
        [string]$Label
    )
    if ($TargetPid -le 0) { return $false }
    $proc = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return $false }
    if ($AllowedNames -contains $proc.ProcessName.ToLower()) {
        Stop-Process -Id $TargetPid -Force -ErrorAction SilentlyContinue
        Write-Host "[STOPPED] $Label (PID: $TargetPid)" -ForegroundColor Yellow
        return $true
    }
    return $false
}

function Stop-ByPort {
    param(
        [int]$Port,
        [string[]]$AllowedNames,
        [string]$Label
    )
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $null = Stop-ByVerifiedPid -TargetPid $c.OwningProcess -AllowedNames $AllowedNames -Label $Label
    }
}

$stoppedOpenList = $false
$stoppedHub = $false

if (Test-Path $PidFile) {
    try {
        $saved = Get-Content $PidFile -Raw | ConvertFrom-Json
        if ($saved.openlist_pid) {
            $stoppedOpenList = Stop-ByVerifiedPid -TargetPid ([int]$saved.openlist_pid) -AllowedNames @("openlist") -Label "OpenList"
        }
        if ($saved.hub_pid) {
            $stoppedHub = Stop-ByVerifiedPid -TargetPid ([int]$saved.hub_pid) -AllowedNames @("uvicorn", "python", "python3") -Label "Cloud Index Hub"
        }
    } catch {
        # ignore malformed pid file
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

if (-not $stoppedOpenList) {
    Stop-ByPort -Port 5244 -AllowedNames @("openlist") -Label "OpenList"
}
if (-not $stoppedHub) {
    Stop-ByPort -Port 8000 -AllowedNames @("uvicorn", "python", "python3") -Label "Cloud Index Hub"
}

Write-Host "[DONE] OpenList (5244) and Cloud Index Hub (8000) stopped." -ForegroundColor Green
