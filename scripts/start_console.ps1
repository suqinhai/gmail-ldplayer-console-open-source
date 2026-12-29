param([int]$Port = 8796, [switch]$NoOpen)

$ErrorActionPreference = "Stop"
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

if ($env:ANDROID_HOME) { $env:PATH = "$env:ANDROID_HOME\platform-tools;$env:PATH" }
$python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Virtual environment not found. Run install.bat first." }

& (Join-Path $PSScriptRoot "start_appium.ps1")
$argsList = @("console_server.py", "--port", "$Port")
if ($NoOpen) { $argsList += "--no-open" }
& $python @argsList
