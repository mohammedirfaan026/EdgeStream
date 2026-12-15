# EdgeStream AI - Origin Server Startup Script (Windows PowerShell)
# Run this from the origin-server\ directory:
#   cd D:\Edgestream\origin-server
#   .\run.ps1

param(
    [switch]$NoBrowser,
    [string]$AdminUrl = ""
)

Write-Host "EdgeStream AI - Origin Server" -ForegroundColor Cyan
Write-Host "=============================" -ForegroundColor Cyan

# Activate virtual environment
if (Test-Path ".\.venv\Scripts\Activate.ps1") {
    .\.venv\Scripts\Activate.ps1
} else {
    Write-Host "ERROR: Virtual environment not found." -ForegroundColor Red
    Write-Host "Run: python -m venv .venv; .\.venv\Scripts\Activate.ps1; pip install -r requirements.txt"
    exit 1
}

# Verify FFmpeg is available
if (Test-Path "C:\ffmpeg\bin\ffmpeg.exe") {
    $env:FFMPEG_BIN = "C:\ffmpeg\bin\ffmpeg.exe"
    $env:FFPROBE_BIN = "C:\ffmpeg\bin\ffprobe.exe"
}
if (-not $env:FFMPEG_BIN) { $env:FFMPEG_BIN = "ffmpeg" }

try {
    $null = & $env:FFMPEG_BIN -version 2>&1
    Write-Host "FFmpeg: OK" -ForegroundColor Green
} catch {
    Write-Host "ERROR: FFmpeg not found on PATH." -ForegroundColor Red
    Write-Host "Download from: https://www.gyan.dev/ffmpeg/builds/"
    Write-Host "Extract to C:\ffmpeg\ and add C:\ffmpeg\bin to system PATH."
    exit 1
}

# Copy viewer frontend into static directory so FastAPI serves it
$viewerSrc = "..\viewer-frontend"
$viewerDst = ".\static\viewer"
if (Test-Path $viewerSrc) {
    Write-Host "Copying viewer frontend -> $viewerDst" -ForegroundColor Yellow
    if (-not (Test-Path $viewerDst)) {
        New-Item -ItemType Directory -Path $viewerDst | Out-Null
    }
    Copy-Item -Path "$viewerSrc\*" -Destination $viewerDst -Recurse -Force
}

# Resolve Admin URL (CLI arg > .env ADMIN_UI_URL > Vercel Admin UI)
if (-not $AdminUrl -and (Test-Path ".\.env")) {
    $line = Get-Content ".\.env" | Where-Object { $_ -match "^ADMIN_UI_URL=" } | Select-Object -First 1
    if ($line) {
        $AdminUrl = ($line -replace "^ADMIN_UI_URL=", "").Trim()
    }
}
if (-not $AdminUrl) {
    $AdminUrl = "https://edgestream-admin.vercel.app/"
}

Write-Host ""
Write-Host "Starting origin server on port 8000..." -ForegroundColor Green
Write-Host "Vercel Admin : $AdminUrl"
Write-Host "Local Admin  : http://localhost:8000/static/admin.html"
Write-Host "API docs     : http://localhost:8000/api/docs"
Write-Host "Press Ctrl+C to stop."
Write-Host ""

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($url)
        for ($i = 0; $i -lt 30; $i++) {
            try {
                $r = Invoke-WebRequest -Uri "http://127.0.0.1:8000/health" -UseBasicParsing -TimeoutSec 2
                if ($r.StatusCode -eq 200) {
                    Start-Process $url
                    break
                }
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
    } -ArgumentList $AdminUrl | Out-Null
}

# Start the FastAPI server
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
