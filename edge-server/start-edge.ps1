<#
.SYNOPSIS
    Starts the EdgeStream Nginx Edge Server on Windows.
.PARAMETER OriginIp
    The IP or IP:Port of the Main (Origin) Server (e.g. "10.1.5.12:8000" or "192.168.1.10:8000").
#>
[CmdletBinding()]
param(
    [string]$OriginIp
)

$ErrorActionPreference = "Continue"
$ScriptDir = $PSScriptRoot
$ConfFile  = Join-Path $ScriptDir "conf\nginx.conf"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "   EdgeStream AI - Edge Server (Start)  " -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# 1. Locate nginx.exe
$nginxExe = "nginx.exe"
try {
    $null = Get-Command $nginxExe -ErrorAction Stop
} catch {
    $potentialPath = "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\nginxinc.nginx_Microsoft.Winget.Source_8wekyb3d8bbwe\nginx-1.31.8\nginx.exe"
    if (Test-Path $potentialPath) {
        $nginxExe = $potentialPath
    } else {
        Write-Error "nginx.exe was not found in PATH or WinGet directory. Please run 'winget install nginxinc.nginx'."
        return
    }
}

# 2. Update Origin IP if provided
if ($OriginIp) {
    if (-not ($OriginIp -match ":")) {
        $OriginIp = "$OriginIp`:8000"
    }
    # Remove http:// or https:// if provided
    $cleanOrigin = $OriginIp -replace "^https?://", ""
    Write-Host "[*] Updating upstream origin to $cleanOrigin in conf/nginx.conf..." -ForegroundColor Yellow
    $confContent = [System.IO.File]::ReadAllText($ConfFile)
    $newConf = $confContent -replace "(?m)(upstream\s+origin\s*\{\s*server\s+)[^;]+(;)", "`${1}$cleanOrigin`${2}"
    [System.IO.File]::WriteAllText($ConfFile, $newConf, [System.Text.UTF8Encoding]::new($false))
    Write-Host "[+] Origin server configured: $cleanOrigin" -ForegroundColor Green
}

# Show configured Origin
$currentConf = Get-Content $ConfFile -Raw
if ($currentConf -match 'upstream\s+origin\s*\{\s*server\s+([^;]+);') {
    $configuredOrigin = $matches[1].Trim()
} else {
    $configuredOrigin = "Unknown"
}

# 3. Check if Nginx is already running
$existingNginx = Get-Process nginx -ErrorAction SilentlyContinue
if ($existingNginx) {
    Write-Host "[!] Nginx is already running (PID: $($existingNginx.Id -join ', '))." -ForegroundColor Yellow
    Write-Host "[*] Reloading configuration..." -ForegroundColor Yellow
    & $nginxExe -p "$ScriptDir" -s reload
    Start-Sleep -Seconds 1
} else {
    # 4. Validate configuration syntax
    Write-Host "[*] Validating Nginx configuration..." -ForegroundColor Gray
    $testOutput = & $nginxExe -p "$ScriptDir" -t 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Nginx config test failed:`n$testOutput"
        return
    }

    # 5. Start Nginx process
    Write-Host "[*] Starting Nginx on port 80..." -ForegroundColor Gray
    Start-Process -FilePath $nginxExe -ArgumentList "-p `"$ScriptDir`"" -WorkingDirectory $ScriptDir -WindowStyle Hidden
    Start-Sleep -Seconds 2
}

# 6. Verify health
try {
    $res = Invoke-RestMethod -Uri "http://127.0.0.1/edge-health" -TimeoutSec 3 -ErrorAction Stop
    Write-Host "[+] Edge Server is HEALTHY: $($res | ConvertTo-Json -Compress)" -ForegroundColor Green
} catch {
    Write-Host "[!] Health check did not respond immediately: $_" -ForegroundColor Red
}

# 7. Detect local LAN IP
$adapters = Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.InterfaceAlias -notlike "*Loopback*" -and
    $_.IPAddress -notlike "169.254*" -and
    $_.IPAddress -notlike "127.*"
}

# Prioritize Wi-Fi or Ethernet
$primaryAdapter = $adapters | Where-Object { $_.InterfaceAlias -match "Wi-Fi|Ethernet" } | Select-Object -First 1
if (-not $primaryAdapter) {
    $primaryAdapter = $adapters | Select-Object -First 1
}
$myLanIp = $primaryAdapter.IPAddress

Write-Host ""
Write-Host "--------------------------------------------------------" -ForegroundColor Cyan
Write-Host " Edge Server is READY and listening on Port 80" -ForegroundColor Green
Write-Host "--------------------------------------------------------" -ForegroundColor Cyan
Write-Host " Your Edge Server IP:   http://$myLanIp  ($($primaryAdapter.InterfaceAlias))" -ForegroundColor White
if ($adapters.Count -gt 1) {
    foreach ($ad in $adapters) {
        if ($ad.IPAddress -ne $myLanIp) {
            Write-Host "   Alternative IP:      http://$($ad.IPAddress)  ($($ad.InterfaceAlias))" -ForegroundColor Gray
        }
    }
}
Write-Host " Main (Origin) Target:  http://$configuredOrigin" -ForegroundColor White
Write-Host " Health Check URL:      http://$myLanIp/edge-health" -ForegroundColor White
Write-Host ""
Write-Host " Share with Main Server / Frontend:" -ForegroundColor Yellow
Write-Host "   -> Tell the Main Server host that Edge Server IP is: $myLanIp" -ForegroundColor Yellow
Write-Host "--------------------------------------------------------" -ForegroundColor Cyan
Write-Host " Useful commands:" -ForegroundColor Gray
Write-Host "   .\status-edge.ps1      - View server status & recent cache hits" -ForegroundColor Gray
Write-Host "   .\stop-edge.ps1        - Stop the Edge Server" -ForegroundColor Gray
Write-Host "   .\clear-cache.ps1      - Empty disk cache" -ForegroundColor Gray
Write-Host ""
