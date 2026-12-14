<#
.SYNOPSIS
    Displays Edge Server health, running status, cache stats, and recent access logs.
.PARAMETER Watch
    Continuously watch and refresh the status and access logs every 2 seconds.
#>
[CmdletBinding()]
param(
    [switch]$Watch
)

$ScriptDir = $PSScriptRoot
$CacheDir  = Join-Path $ScriptDir "cache"
$LogFile   = Join-Path $ScriptDir "logs\access.log"
$ConfFile  = Join-Path $ScriptDir "conf\nginx.conf"

function Show-Status {
    Write-Host "========================================" -ForegroundColor Cyan
    Write-Host "  EdgeStream AI - Edge Server Status    " -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan

    # 1. Process status
    $processes = Get-Process nginx -ErrorAction SilentlyContinue
    if ($processes) {
        Write-Host "Process:      RUNNING (PIDs: $($processes.Id -join ', '))" -ForegroundColor Green
    } else {
        Write-Host "Process:      STOPPED" -ForegroundColor Red
    }

    # 2. Configured Origin
    if (Test-Path $ConfFile) {
        $conf = Get-Content $ConfFile -Raw
        if ($conf -match 'upstream\s+origin\s*\{\s*server\s+([^;]+);') {
            Write-Host "Upstream:     $($matches[1].Trim())" -ForegroundColor White
        }
    }

    # 3. Health check
    if ($processes) {
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1/edge-health" -TimeoutSec 2 -ErrorAction Stop
            Write-Host "Health check: OK ($($health | ConvertTo-Json -Compress))" -ForegroundColor Green
        } catch {
            Write-Host "Health check: FAILED ($($_.Exception.Message))" -ForegroundColor Red
        }
    }

    # 4. Cache statistics
    if (Test-Path $CacheDir) {
        $cachedFiles = Get-ChildItem -Path $CacheDir -Recurse -File -ErrorAction SilentlyContinue
        $fileCount = ($cachedFiles | Measure-Object).Count
        if ($fileCount -gt 0) {
            $totalBytes = ($cachedFiles | Measure-Object -Property Length -Sum).Sum
            $sizeMB = [math]::Round($totalBytes / 1MB, 2)
            Write-Host "Disk Cache:   $fileCount files ($sizeMB MB)" -ForegroundColor Yellow
        } else {
            Write-Host "Disk Cache:   Empty (0 files)" -ForegroundColor Gray
        }
    } else {
        Write-Host "Disk Cache:   Not initialized" -ForegroundColor Gray
    }

    # 5. Recent access logs
    Write-Host ""
    Write-Host "--- Recent Access Logs (Last 12) ---" -ForegroundColor Cyan
    if (Test-Path $LogFile) {
        $logs = Get-Content $LogFile -Tail 12
        if ($logs) {
            foreach ($line in $logs) {
                if ($line -match '"HIT"') {
                    Write-Host $line -ForegroundColor Green
                } elseif ($line -match '"MISS"') {
                    Write-Host $line -ForegroundColor Yellow
                } else {
                    Write-Host $line -ForegroundColor Gray
                }
            }
        } else {
            Write-Host "(Log file is empty)" -ForegroundColor Gray
        }
    } else {
        Write-Host "(No access log found)" -ForegroundColor Gray
    }
    Write-Host ""
}

if ($Watch) {
    Write-Host "Press Ctrl+C to stop watching..." -ForegroundColor DarkYellow
    while ($true) {
        Clear-Host
        Write-Host "[Live Mode - Refreshing every 2s] Press Ctrl+C to exit" -ForegroundColor DarkCyan
        Show-Status
        Start-Sleep -Seconds 2
    }
} else {
    Show-Status
}
