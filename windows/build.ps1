# Build AI-Agent-Terminal-Setup.exe and AAT-Bridge.exe (uses .NET Framework csc.exe, no extra tools)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) { throw "csc.exe not found: $csc" }

$out = Join-Path $root 'AI-Agent-Terminal-Setup.exe'
$argsList = @(
    '/nologo', '/target:exe', '/optimize+',
    "/out:$out",
    "/win32manifest:$PSScriptRoot\app.manifest",
    "/resource:$root\install.ps1,install.ps1",
    "/win32icon:$root\favicon.ico",
    "$PSScriptRoot\Setup.cs"
)
& $csc @argsList
if ($LASTEXITCODE -ne 0) { throw "csc failed with exit code $LASTEXITCODE" }
Write-Host "Built $out"

# CDP browser host bridge (tray-less hidden helper: visible Chrome/Edge window + CDP proxy)
$bridgeOut = Join-Path $root 'AAT-Bridge.exe'
$bridgeArgs = @(
    '/nologo', '/target:winexe', '/optimize+',
    "/out:$bridgeOut",
    "/win32icon:$root\favicon.ico",
    '/r:System.Management.dll',
    "$PSScriptRoot\Bridge.cs"
)
& $csc @bridgeArgs
if ($LASTEXITCODE -ne 0) { throw "csc bridge failed with exit code $LASTEXITCODE" }
Write-Host "Built $bridgeOut"
