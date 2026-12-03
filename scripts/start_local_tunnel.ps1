<#
.SYNOPSIS
    Start local universal-reader HTTP server + Cloudflare Quick Tunnel for Grok Bot.
#>
$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$CfExe = Join-Path $ProjectRoot "bin\cloudflared.exe"
$LogFile = Join-Path $ProjectRoot "tmp_cloudflared.log"

if (-not (Test-Path $CfExe)) {
    throw "Missing $CfExe"
}

Write-Host "=== 0. Starting browser bridge (127.0.0.1:8765) ===" -ForegroundColor Cyan
$bridgeProc = Start-Process -FilePath $VenvPython `
    -ArgumentList "-m", "universal_reader.bridge.server" `
    -WorkingDirectory $ProjectRoot `
    -WindowStyle Hidden `
    -PassThru
Start-Sleep -Seconds 2
if ($bridgeProc.HasExited) {
    Write-Host "[WARN] Browser bridge failed to start (check BRIDGE_TOKEN in .env). Douyin/Xiaohongshu may not work." -ForegroundColor Yellow
}

Write-Host "=== 1. Starting local universal-reader HTTP server (127.0.0.1:8000) ===" -ForegroundColor Cyan
$mcpProc = Start-Process -FilePath $VenvPython `
    -ArgumentList "-m", "universal_reader.server", "--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8000" `
    -WorkingDirectory $ProjectRoot `
    -WindowStyle Hidden `
    -PassThru

Start-Sleep -Seconds 2
if ($mcpProc.HasExited) {
    throw "Failed to start universal-reader HTTP server on port 8000."
}

Write-Host "=== 2. Starting Cloudflare Quick Tunnel ===" -ForegroundColor Cyan
if (Test-Path $LogFile) { Remove-Item $LogFile -Force }
$cfProc = Start-Process -FilePath $CfExe `
    -ArgumentList "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8000" `
    -RedirectStandardError $LogFile `
    -WindowStyle Hidden `
    -PassThru

$tunnelUrl = ""
for ($i = 0; $i -lt 25; $i++) {
    Start-Sleep -Seconds 1
    if (Test-Path $LogFile) {
        $content = Get-Content $LogFile -Raw -ErrorAction SilentlyContinue
        if ($content -match '(https://[a-zA-Z0-9-]+\.trycloudflare\.com)') {
            $tunnelUrl = $Matches[1]
            break
        }
    }
}

if (-not $tunnelUrl) {
    Stop-Process -Id $mcpProc.Id -Force -ErrorAction SilentlyContinue
    Stop-Process -Id $cfProc.Id -Force -ErrorAction SilentlyContinue
    throw "Failed to obtain trycloudflare.com URL."
}

Write-Host ""
Write-Host "[OK] Local tunnel is ready!" -ForegroundColor Green
Write-Host "Grok Bot MCP URL: $tunnelUrl/mcp" -ForegroundColor Yellow
Write-Host "Authorization: Bearer <see MCP_AUTH_TOKEN in .env>" -ForegroundColor Yellow
Write-Host "MCP PID: $($mcpProc.Id) | Cloudflared PID: $($cfProc.Id) | Bridge PID: $($bridgeProc.Id)"
# Keep script alive while processes run
Wait-Process -Id $mcpProc.Id, $cfProc.Id
