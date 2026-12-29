param(
    [switch]$InstallLDPlayer,
    [string]$LDPlayerInstaller = "",
    [switch]$SkipPlatformTools,
    [switch]$SkipPythonDeps,
    [switch]$SkipAppium
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "== Gmail Android / LDPlayer local setup ==" -ForegroundColor Cyan

if ($InstallLDPlayer) {
    & (Join-Path $PSScriptRoot "install_ldplayer.ps1") -Installer $LDPlayerInstaller
}

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { throw "Python 3.10+ is required." }
$versionText = & $python.Source -c "import sys; print('.'.join(map(str, sys.version_info[:2])))"
$version = [version]$versionText
if ($version -lt [version]"3.10") { throw "Python 3.10+ is required; found $version" }

$venvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creating Python virtual environment..."
    & $python.Source -m venv .venv
}
if (-not $SkipPythonDeps) {
    & $venvPython -m pip install --upgrade pip
    & $venvPython -m pip install -r requirements.txt
}

$sdkRoot = Join-Path $Root ".runtime\android-sdk"
$adb = Join-Path $sdkRoot "platform-tools\adb.exe"
if (-not $SkipPlatformTools -and -not (Test-Path $adb)) {
    $downloadDir = Join-Path $Root ".runtime\downloads"
    $zip = Join-Path $downloadDir "platform-tools-latest-windows.zip"
    New-Item -ItemType Directory -Force -Path $downloadDir,$sdkRoot | Out-Null
    Write-Host "Downloading Android SDK Platform Tools from Google..."
    Invoke-WebRequest -Uri "https://dl.google.com/android/repository/platform-tools-latest-windows.zip" -OutFile $zip -UseBasicParsing
    Expand-Archive -LiteralPath $zip -DestinationPath $sdkRoot -Force
}

if (-not $SkipAppium) {
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $npm) { $npm = Get-Command npm -ErrorAction SilentlyContinue }
    if (-not $npm) { throw "Node.js 20+ with npm is required to install Appium." }
    Write-Host "Installing Appium 2.19.0..."
    & $npm.Source install --global appium@2.19.0
    $appium = Join-Path $env:APPDATA "npm\appium.cmd"
    if (-not (Test-Path $appium)) {
        $appiumCommand = Get-Command appium.cmd -ErrorAction SilentlyContinue
        if (-not $appiumCommand) { throw "Appium installation completed but appium.cmd was not found." }
        $appium = $appiumCommand.Source
    }
    # Appium writes progress messages to stderr even when the command succeeds.
    $previousErrorActionPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $drivers = & $appium driver list --installed 2>&1 | Out-String
    $driverListExitCode = $LASTEXITCODE
    $ErrorActionPreference = $previousErrorActionPreference
    if ($driverListExitCode -ne 0) {
        throw "Unable to list installed Appium drivers (exit code $driverListExitCode)."
    }
    if ($drivers -notmatch "uiautomator2") {
        $ErrorActionPreference = "Continue"
        & $appium driver install uiautomator2@4.2.9
        $driverInstallExitCode = $LASTEXITCODE
        $ErrorActionPreference = $previousErrorActionPreference
        if ($driverInstallExitCode -ne 0) {
            throw "Unable to install Appium UiAutomator2 driver (exit code $driverInstallExitCode)."
        }
    }
}

$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) {
    Copy-Item -LiteralPath (Join-Path $Root ".env.example") -Destination $envFile
}

if (Test-Path $adb) {
    $content = Get-Content -Raw -LiteralPath $envFile
    $escapedSdk = $sdkRoot.Replace("\", "/")
    $escapedAdb = $adb.Replace("\", "/")
    $content = $content -replace "(?m)^ADB_PATH=.*$", "ADB_PATH=$escapedAdb"
    $content = $content -replace "(?m)^ANDROID_HOME=.*$", "ANDROID_HOME=$escapedSdk"
    $content = $content -replace "(?m)^ANDROID_SDK_ROOT=.*$", "ANDROID_SDK_ROOT=$escapedSdk"
    Set-Content -LiteralPath $envFile -Value $content -Encoding UTF8
}

Write-Host "Setup complete." -ForegroundColor Green
Write-Host "1. Enable Open local connection under LDPlayer Settings > Other settings."
Write-Host "2. Install Gmail from Google Play in the target instance."
Write-Host "3. Run start.bat."
