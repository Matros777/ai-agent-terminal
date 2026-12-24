# AI Agent Terminal - install ONLY the CDP browser host bridge (Windows, AAT-Bridge.exe).
# Downloads AAT-Bridge.exe from the latest release, puts it in %LOCALAPPDATA%\ai-agent-terminal\bridge,
# enables autostart at sign-in (HKCU Run) and starts it.
# Usage: irm https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/bridge/install-bridge.ps1 | iex
$ErrorActionPreference = 'Stop'

$dir = Join-Path $env:LOCALAPPDATA 'ai-agent-terminal\bridge'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$exe = Join-Path $dir 'AAT-Bridge.exe'
$tmp = Join-Path $dir 'AAT-Bridge.download.exe'

try { Get-Process -Name 'AAT-Bridge' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue } catch {}
Start-Sleep -Milliseconds 500

[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$url = 'https://github.com/Matros777/ai-agent-terminal/releases/latest/download/AAT-Bridge.exe'
try {
    Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing
} catch {
    Write-Host 'Could not download AAT-Bridge.exe (check the network and try again).' -ForegroundColor Yellow
    return
}
if (Test-Path $exe) { try { Remove-Item -Force $exe } catch {} }
Move-Item -Force $tmp $exe

$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
try { Set-ItemProperty -Path $key -Name 'AAT-Bridge' -Value ('"' + $exe + '"') } catch {}

try { Start-Process -FilePath $exe } catch {}

$ok = $false
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 300
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:9222/_aat/ping' -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch {}
}
if ($ok) {
    Write-Host 'AAT Bridge is running on 127.0.0.1:9222 and starts at sign-in.' -ForegroundColor Green
} else {
    Write-Host 'AAT Bridge is installed; it will start at the next sign-in if it is not responding now.' -ForegroundColor Yellow
}
Write-Host 'Now open Settings -> General -> CDP browser in AI Agent Terminal and press Turn on.'
