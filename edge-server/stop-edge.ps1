<#
.SYNOPSIS
    Stops the EdgeStream Nginx Edge Server on Windows.
#>
[CmdletBinding()]
param()

$ScriptDir = $PSScriptRoot

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "   EdgeStream AI - Edge Server (Stop)   " -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

$nginxExe = "nginx.exe"
try {
    $null = Get-Command $nginxExe -ErrorAction Stop
} catch {
    $potentialPath = "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\nginxinc.nginx_Microsoft.Winget.Source_8wekyb3d8bbwe\nginx-1.31.8\nginx.exe"
    if (Test-Path $potentialPath) {
        $nginxExe = $potentialPath
    }
}

$running = Get-Process nginx -ErrorAction SilentlyContinue
if (-not $running) {
    Write-Host "[i] Nginx is not currently running." -ForegroundColor Yellow
    return
}

Write-Host "[*] Stopping Nginx gracefully..." -ForegroundColor Gray
& $nginxExe -p "$ScriptDir" -s stop 2>$null
Start-Sleep -Seconds 1

# If still running, force stop
$stillRunning = Get-Process nginx -ErrorAction SilentlyContinue
if ($stillRunning) {
    Write-Host "[!] Forcing remaining Nginx process(es) to terminate..." -ForegroundColor Yellow
    Stop-Process -Name nginx -Force -ErrorAction SilentlyContinue
}

Write-Host "[+] Edge Server stopped successfully." -ForegroundColor Green
