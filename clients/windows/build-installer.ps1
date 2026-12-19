# Builds the Meeting Recorder installer: dist\MeetingRecorder-Setup-<version>.exe
#   1. publishes the app self-contained (no .NET needed on the target PC) as one exe
#   2. compiles installer\MeetingRecorder.iss with Inno Setup 6
# Usage (PowerShell, in this folder):  .\build-installer.ps1
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$proj = Join-Path $here 'MeetingRecorder\MeetingRecorder.csproj'
$version = ([xml](Get-Content $proj)).Project.PropertyGroup.Version | Where-Object { $_ } | Select-Object -First 1

$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
          "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
          "$env:ProgramFiles\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 not found — install it: winget install JRSoftware.InnoSetup' }

Write-Host "publishing Meeting Recorder $version (self-contained)…"
$app = Join-Path $here 'dist\app'
if (Test-Path $app) { Remove-Item -Recurse -Force $app }
dotnet publish $proj -c Release -r win-x64 --self-contained true `
    -p:PublishSingleFile=true -p:EnableCompressionInSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true `
    -p:DebugType=none -o $app | Select-Object -Last 1
if ($LASTEXITCODE -ne 0) { throw 'dotnet publish failed' }

Write-Host 'building the installer…'
& $iscc /Q "/DAppVersion=$version" (Join-Path $here 'installer\MeetingRecorder.iss')
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed' }
$setup = Join-Path $here "dist\MeetingRecorder-Setup-$version.exe"
Write-Host ("done: {0} ({1:N1} MB)" -f $setup, ((Get-Item $setup).Length / 1MB))
