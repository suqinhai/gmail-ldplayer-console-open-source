param(
    [string]$Installer = "",
    [string]$DownloadUrl = "https://res.ldrescdn.com/download/LDPlayer14.exe",
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Find-LDConsole {
    $paths = @(
        $env:LDPLAYER_CONSOLE,
        "D:\LDPlayer\LDPlayer14\ldconsole.exe",
        "D:\LDPlayer\LDPlayer14\dnconsole.exe",
        "D:\LDPlayer\LDPlayer9\ldconsole.exe",
        "D:\LDPlayer\LDPlayer9\dnconsole.exe",
        "C:\LDPlayer\LDPlayer14\ldconsole.exe",
        "C:\LDPlayer\LDPlayer9\ldconsole.exe",
        "C:\LDPlayer\LDPlayer9\dnconsole.exe",
        "C:\Program Files\LDPlayer\LDPlayer14\ldconsole.exe",
        "C:\Program Files\LDPlayer\LDPlayer9\ldconsole.exe",
        "C:\Program Files\ldplayer9box\ldconsole.exe"
    )
    return $paths | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
}

$existing = Find-LDConsole
if ($existing) {
    Write-Host "LDPlayer already installed: $existing" -ForegroundColor Green
    exit 0
}

if (-not $Installer) {
    $downloadDir = Join-Path $Root ".runtime\downloads"
    New-Item -ItemType Directory -Force -Path $downloadDir | Out-Null
    $Installer = Join-Path $downloadDir "LDPlayer14.exe"
    if (-not (Test-Path -LiteralPath $Installer)) {
        Write-Host "Downloading LDPlayer from the official CDN..."
        Invoke-WebRequest -Uri $DownloadUrl -OutFile $Installer -UseBasicParsing
    }
}

if (-not (Test-Path -LiteralPath $Installer)) {
    throw "LDPlayer installer not found: $Installer"
}

$signature = Get-AuthenticodeSignature -LiteralPath $Installer
if ($signature.Status -ne "Valid") {
    throw "LDPlayer installer signature is not valid: $($signature.Status)"
}

Write-Host "Launching signed LDPlayer installer: $Installer"
$process = Start-Process -FilePath $Installer -Wait -PassThru
Write-Host "Installer exit code: $($process.ExitCode)"

$console = Find-LDConsole
if (-not $console) {
    Write-Warning "Installation finished, but ldconsole.exe was not found in a standard path. Set LDPLAYER_CONSOLE in .env."
    exit 0
}

Write-Host "LDPlayer console: $console" -ForegroundColor Green
if (-not $NoLaunch) {
    & $console launch --index 0
    Write-Host "In LDPlayer Settings > Other settings, set ADB debugging to Open local connection, save, and restart."
}
