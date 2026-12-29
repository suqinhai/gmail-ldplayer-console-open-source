param(
    [string]$Address = "127.0.0.1",
    [int]$Port = 4723,
    [string]$LogFile = "logs\appium_server.log"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogFile) | Out-Null

$statusUrl = "http://${Address}:${Port}/status"
try {
    $status = Invoke-RestMethod -Uri $statusUrl -TimeoutSec 3
    Write-Host "Appium is already running: $($status.value.build.version)"
    exit 0
} catch {
}

$appiumPath = Join-Path $env:APPDATA "npm\appium.cmd"
if (-not (Test-Path $appiumPath)) {
    $appium = Get-Command appium.cmd -ErrorAction SilentlyContinue
    if (-not $appium) { throw "appium.cmd not found. Run scripts\setup_windows.ps1 first." }
    $appiumPath = $appium.Source
}

Write-Host "Starting Appium on $statusUrl"
$appiumProcess = Start-Process `
    -FilePath $appiumPath `
    -ArgumentList @("--address", $Address, "--port", "$Port", "--log", $LogFile, "--log-level", "info", "--log-no-colors") `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -PassThru

$deadline = (Get-Date).AddSeconds(90)
while ((Get-Date) -lt $deadline) {
    if ($appiumProcess.HasExited) {
        throw "Appium exited before becoming ready (exit code $($appiumProcess.ExitCode)). Check $LogFile"
    }
    try {
        $status = Invoke-RestMethod -Uri $statusUrl -TimeoutSec 3
        $status | ConvertTo-Json -Depth 10
        exit 0
    } catch {
        Start-Sleep -Seconds 2
    }
}

throw "Appium did not become ready within 90 seconds. Check $LogFile"
