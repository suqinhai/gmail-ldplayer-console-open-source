$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (Test-Path .env) {
    Get-Content .env | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $name,$value = $line.Split("=",2)
            if ($name) { Set-Item -Path "Env:$($name.Trim())" -Value $value.Trim().Trim('"').Trim("'") }
        }
    }
}

$python = ".\.venv\Scripts\python.exe"
Write-Host "== Python ==" -ForegroundColor Cyan
& $python --version
& $python -c "import appium, selenium, requests; print('dependencies: OK')"

Write-Host "`n== LDPlayer ==" -ForegroundColor Cyan
& $python -c "import ldplayer; print('console:', ldplayer.find_console(False) or 'NOT FOUND'); print('adb:', ldplayer.adb_path()); [print(x.to_dict()) for x in ldplayer.list_instances()]"

Write-Host "`n== Appium ==" -ForegroundColor Cyan
try { Invoke-RestMethod -Uri "http://127.0.0.1:4723/status" -TimeoutSec 4 | ConvertTo-Json -Depth 5 } catch { Write-Warning "Appium is not running." }

Write-Host "`n== Proxy / SMS ==" -ForegroundColor Cyan
& $python -c "import os; from proxy_bridge import configured_proxy_url; from sms_provider import SMS_PROVIDER, configured; print('proxy:', 'configured' if configured_proxy_url() else 'NOT SET'); print('sms_provider:', SMS_PROVIDER); print('sms_configured:', configured())"

Write-Host "`n== ADB devices ==" -ForegroundColor Cyan
if ($env:ADB_PATH) { & $env:ADB_PATH devices } else { adb devices }
