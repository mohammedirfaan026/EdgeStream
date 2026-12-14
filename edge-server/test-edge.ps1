<#
.SYNOPSIS
    Tests Edge Server connectivity, health, and cache functionality.
.PARAMETER VideoId
    Optional: A processed video ID to test HLS segment caching.
#>
[CmdletBinding()]
param(
    [string]$VideoId
)

$ScriptDir = $PSScriptRoot
$ConfFile  = Join-Path $ScriptDir "conf\nginx.conf"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "   EdgeStream AI - Edge Server Test     " -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# 1. Test local health check
Write-Host "[1/3] Testing Edge Server local health check..." -ForegroundColor Yellow
try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1/edge-health" -TimeoutSec 3 -ErrorAction Stop
    Write-Host "  -> Health response: $($health | ConvertTo-Json -Compress)" -ForegroundColor Green
} catch {
    Write-Host "  -> FAILED: Could not reach http://127.0.0.1/edge-health. Is Edge Server running?" -ForegroundColor Red
    return
}

# 2. Test Origin connectivity
$originTarget = "192.168.1.10:8000"
if (Test-Path $ConfFile) {
    $conf = Get-Content $ConfFile -Raw
    if ($conf -match 'upstream\s+origin\s*\{\s*server\s+([^;]+);') {
        $originTarget = $matches[1].Trim()
    }
}

Write-Host ""
Write-Host "[2/3] Testing connectivity to Main Origin Server ($originTarget)..." -ForegroundColor Yellow
$hostPart = ($originTarget -split ":")[0]
$portPart = if ($originTarget -match ":(\d+)") { [int]$matches[1] } else { 8000 }

$tcpTest = Test-NetConnection -ComputerName $hostPart -Port $portPart -WarningAction SilentlyContinue
if ($tcpTest.TcpTestSucceeded) {
    Write-Host "  -> SUCCESS: Connected to Main Server at $originTarget!" -ForegroundColor Green
} else {
    Write-Host "  -> WARNING: Could not connect to $originTarget on port $portPart." -ForegroundColor DarkYellow
    Write-Host "     Ensure the Main Server (origin-server) is running and firewall allows port $portPart." -ForegroundColor Gray
}

# 3. Test caching if VideoId is provided
Write-Host ""
Write-Host "[3/3] Cache HIT/MISS verification..." -ForegroundColor Yellow
if ($VideoId) {
    $segmentUrl = "http://127.0.0.1/hls/$VideoId/seg_00001_360p.ts"
    Write-Host "  Request 1 (Cold Cache - expecting MISS): $segmentUrl" -ForegroundColor Gray
    $head1 = curl.exe -s -I $segmentUrl | Select-String "X-Cache-Status"
    Write-Host "  -> $head1" -ForegroundColor Yellow

    Write-Host "  Request 2 (Warm Cache - expecting HIT): $segmentUrl" -ForegroundColor Gray
    $head2 = curl.exe -s -I $segmentUrl | Select-String "X-Cache-Status"
    Write-Host "  -> $head2" -ForegroundColor Green
} else {
    Write-Host "  To test segment caching, provide a valid video ID:" -ForegroundColor Gray
    Write-Host "  Example: .\test-edge.ps1 -VideoId <YOUR_VIDEO_ID>" -ForegroundColor Gray
}

Write-Host ""
Write-Host "Test complete." -ForegroundColor Cyan
