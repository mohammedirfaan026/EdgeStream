<#
.SYNOPSIS
    Clears the cached HLS segments and files from the edge server cache.
#>
[CmdletBinding()]
param()

$ScriptDir = $PSScriptRoot
$CacheDir  = Join-Path $ScriptDir "cache"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  EdgeStream AI - Clear Edge Cache      " -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

if (-not (Test-Path $CacheDir)) {
    Write-Host "[i] Cache directory does not exist yet." -ForegroundColor Yellow
    return
}

$files = Get-ChildItem -Path $CacheDir -Recurse -File -ErrorAction SilentlyContinue
$count = ($files | Measure-Object).Count

if ($count -eq 0) {
    Write-Host "[i] Cache is already empty." -ForegroundColor Yellow
    return
}

Write-Host "[*] Removing $count cached file(s)..." -ForegroundColor Gray

# Stop nginx briefly if needed to avoid locked files
$wasRunning = $false
$processes = Get-Process nginx -ErrorAction SilentlyContinue
if ($processes) {
    $wasRunning = $true
    & "$ScriptDir\stop-edge.ps1"
}

Remove-Item -Path "$CacheDir\*" -Recurse -Force -ErrorAction SilentlyContinue

Write-Host "[+] Edge cache cleared successfully." -ForegroundColor Green

if ($wasRunning) {
    Write-Host "[*] Restarting edge server..." -ForegroundColor Gray
    & "$ScriptDir\start-edge.ps1"
}
