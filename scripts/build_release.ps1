param([string]$Output = "")

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

if (-not $Output) {
    $Output = Join-Path $Root "dist\gmail-ldplayer-console.zip"
}
$destination = [System.IO.Path]::GetFullPath($Output)
$destinationDir = Split-Path -Parent $destination
New-Item -ItemType Directory -Force -Path $destinationDir | Out-Null
if (Test-Path -LiteralPath $destination) {
    Remove-Item -LiteralPath $destination -Force
}

$rootFiles = @(
    ".env.example",
    ".gitignore",
    "README.md",
    "UPSTREAM.md",
    "install.bat",
    "start.bat",
    "requirements.txt",
    "__init__.py",
    "appium_api.py",
    "config.py",
    "console_store.py",
    "console_server.py",
    "task_status.py",
    "coordinator.py",
    "environment_manager.py",
    "gmail_register_local.py",
    "ldplayer.py",
    "proxy_bridge.py",
    "proxy_switch.py",
    "sms_provider.py"
)

$buildRoot = [System.IO.Path]::GetFullPath((Join-Path $Root ".runtime\build"))
$stage = [System.IO.Path]::GetFullPath((Join-Path $buildRoot "gmail-ldplayer-console"))
if (-not $stage.StartsWith($buildRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Invalid staging path: $stage"
}
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $stage | Out-Null

foreach ($item in $rootFiles) {
    Copy-Item -LiteralPath (Join-Path $Root $item) -Destination $stage
}
foreach ($directory in @("scripts", "static", "tests")) {
    Copy-Item -LiteralPath (Join-Path $Root $directory) -Destination $stage -Recurse
}
Get-ChildItem -LiteralPath $stage -Directory -Filter "__pycache__" -Recurse | ForEach-Object {
    $cachePath = [System.IO.Path]::GetFullPath($_.FullName)
    if (-not $cachePath.StartsWith($stage, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove path outside staging: $cachePath"
    }
    Remove-Item -LiteralPath $cachePath -Recurse -Force
}

Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $destination -CompressionLevel Optimal
Write-Host "Built: $destination" -ForegroundColor Green
