# AI Agent Terminal - Windows installer
# Works from AI-Agent-Terminal-Setup.exe and from: irm .../install.ps1 | iex
# ASCII only (Windows PowerShell 5.1 safe).

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

$IsExeRun  = ($env:AAT_SETUP_EXE -eq '1')
$InstallDir = Join-Path $env:USERPROFILE 'ai-agent-terminal'
$RepoUrl    = 'https://github.com/Matros777/ai-agent-terminal.git'
$ZipUrl     = 'https://codeload.github.com/Matros777/ai-agent-terminal/zip/refs/heads/main'
$AppUrl     = 'http://localhost:8020'
$DockerExe  = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
$DockerBin  = Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin'
$DockerPage = 'https://www.docker.com/products/docker-desktop/'

function Say-Step($m) { Write-Host ''; Write-Host "==> $m" -ForegroundColor Cyan }
function Say-Ok($m)   { Write-Host "    $m" -ForegroundColor Green }
function Say-Warn($m) { Write-Host "    $m" -ForegroundColor Yellow }

function Test-Admin {
    try {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        return ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch { return $false }
}

function Refresh-Path {
    try {
        $m = [Environment]::GetEnvironmentVariable('Path', 'Machine')
        $u = [Environment]::GetEnvironmentVariable('Path', 'User')
        $env:Path = "$m;$u"
    } catch {}
    if (Test-Path $DockerBin) { $env:Path = "$DockerBin;$env:Path" }
}

function Find-Docker {
    Refresh-Path
    $c = Get-Command docker -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $cand = Join-Path $DockerBin 'docker.exe'
    if (Test-Path $cand) { return $cand }
    return $null
}

function Ensure-DockerDesktop {
    Say-Step 'Checking Docker Desktop'
    $docker = Find-Docker
    if ($docker) {
        Say-Ok "Docker CLI found: $docker"
        return $docker
    }

    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        Say-Ok 'Docker Desktop is not installed. Installing via winget (this can take a few minutes)...'
        $wgCmd = 'winget install --exact --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements --silent --disable-interactivity'
        if (Test-Admin) {
            $wgArgs = @('install', '--exact', '--id', 'Docker.DockerDesktop',
                        '--accept-package-agreements', '--accept-source-agreements',
                        '--silent', '--disable-interactivity')
            & winget @wgArgs
            $wcode = $LASTEXITCODE
        } else {
            Say-Ok 'Administrator rights are needed for Docker Desktop - confirm the Windows prompt...'
            try {
                $argStr = '-NoProfile -ExecutionPolicy Bypass -Command "' + $wgCmd + '"'
                $p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -PassThru -Wait -ArgumentList $argStr
                $wcode = $p.ExitCode
            } catch {
                $wcode = -1
            }
        }
        if ($wcode -ne 0) { Say-Warn "winget exited with code $wcode" }
        Refresh-Path
        $docker = Find-Docker
        if ($docker) {
            Say-Ok 'Docker Desktop installed.'
            return $docker
        }
    } else {
        Say-Warn 'winget is not available on this PC.'
    }

    Say-Warn 'Docker Desktop could not be installed automatically.'
    Say-Warn "Install it manually from $DockerPage , then run this setup again."
    try { Start-Process explorer.exe $DockerPage } catch { try { Start-Process $DockerPage } catch {} }
    throw 'Docker Desktop is required'
}

function Start-DockerEngine($docker) {
    Say-Step 'Starting Docker engine'
    & $docker info *> $null
    if ($LASTEXITCODE -eq 0) {
        Say-Ok 'Docker engine is already running.'
        return
    }
    if (Test-Path $DockerExe) {
        Say-Ok 'Launching Docker Desktop...'
        Say-Warn 'If Docker asks you to sign in, click "Skip" / "Continue without signing in".'
        try { Start-Process -FilePath $DockerExe } catch {}
    } else {
        Say-Warn 'Docker Desktop executable not found; trying to use Docker in WSL.'
    }

    $deadline = (Get-Date).AddSeconds(420)
    $lastNote = Get-Date
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 5
        & $docker info *> $null
        if ($LASTEXITCODE -eq 0) {
            Say-Ok 'Docker engine is ready.'
            return
        }
        if (((Get-Date) - $lastNote).TotalSeconds -ge 30) {
            Write-Host '    still waiting for Docker engine...'
            $lastNote = Get-Date
        }
    }
    Say-Warn 'Docker engine did not start within 7 minutes.'
    Say-Warn 'Open Docker Desktop, wait until it says "Engine running", then run this setup again.'
    Say-Warn 'On a fresh PC with Docker Desktop disabled, enable WSL2 / virtualization and reboot.'
    throw 'Docker engine is not ready'
}

function Install-ProjectFromZip {
    Write-Host '    Downloading repository ZIP...'
    $tmp = Join-Path $env:TEMP ('aat_' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        $zip = Join-Path $tmp 'main.zip'
        Invoke-WebRequest -Uri $ZipUrl -OutFile $zip -UseBasicParsing
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        $src = Join-Path $tmp 'ai-agent-terminal-main'
        if (-not (Test-Path (Join-Path $src 'docker-compose.yml'))) { throw 'Downloaded archive is incomplete' }
        if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir | Out-Null }
        # Overlay project files only: existing .env, data/, workspace/, generated/ are kept untouched
        Copy-Item -Path (Join-Path $src '*') -Destination $InstallDir -Recurse -Force
        Write-Host '    Existing .env and user files were kept.'
    } finally {
        Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Install-Project {
    Say-Step "Installing project files into $InstallDir"
    $git = Get-Command git -ErrorAction SilentlyContinue
    $hasGitDir = Test-Path (Join-Path $InstallDir '.git')
    $dirExists = Test-Path $InstallDir
    $dirEmpty = $true
    if ($dirExists) {
        $items = Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue
        if ($items) { $dirEmpty = $false }
    }

    if ($dirExists -and $hasGitDir -and $git) {
        Write-Host '    Updating existing checkout (git pull, existing .env is kept)...'
        & git -C $InstallDir pull --ff-only
        if ($LASTEXITCODE -ne 0) {
            Say-Warn 'git pull --ff-only failed (local changes?) - trying a normal git pull'
            & git -C $InstallDir pull
            if ($LASTEXITCODE -ne 0) { Say-Warn 'git pull failed - using the files that are already in the folder' }
        }
    } elseif ($git -and (-not $dirExists -or $dirEmpty)) {
        Write-Host '    Cloning repository...'
        & git clone --depth 1 $RepoUrl $InstallDir
        if ($LASTEXITCODE -ne 0) { throw 'git clone failed' }
    } else {
        if ($dirExists) {
            Say-Warn "Folder $InstallDir already exists without .git - updating files from ZIP (no deletion)"
        }
        Install-ProjectFromZip
    }

    if (-not (Test-Path (Join-Path $InstallDir 'docker-compose.yml'))) {
        throw "Install failed: docker-compose.yml not found in $InstallDir"
    }
    Say-Ok "Project files ready: $InstallDir"
}

function Ensure-EnvFile {
    $envFile = Join-Path $InstallDir '.env'
    $envExample = Join-Path $InstallDir '.env.example'
    $needCreate = $true
    if (Test-Path $envFile) {
        $len = 0
        try { $len = (Get-Item -LiteralPath $envFile).Length } catch {}
        if ($len -gt 0) { $needCreate = $false }
    }
    if ($needCreate) {
        if (-not (Test-Path $envExample)) { throw '.env.example not found in the project folder' }
        Copy-Item -LiteralPath $envExample -Destination $envFile -Force
        Say-Ok ".env created from .env.example: $envFile"
        Say-Ok 'Open the UI and add your provider key in Settings -> Providers (or edit .env).'
    } else {
        Say-Ok ".env already exists - keeping existing file: $envFile"
    }
}

function Start-Container($docker) {
    Say-Step 'Building and starting the container (first run can take a few minutes)'
    Push-Location $InstallDir
    try {
        & $docker compose up -d --build 2>&1 | ForEach-Object { Write-Host "    $_" }
        if ($LASTEXITCODE -ne 0) { throw 'docker compose up failed' }
    } finally {
        Pop-Location
    }
    Say-Ok 'Container started.'
}

function Wait-App {
    Say-Step "Waiting for AI Agent Terminal at $AppUrl"
    for ($i = 0; $i -lt 60; $i++) {
        try {
            $r = Invoke-WebRequest -Uri "$AppUrl/auth/state" -UseBasicParsing -TimeoutSec 3
            if ($r.StatusCode -eq 200) { Say-Ok 'The UI is responding.'; return $true }
        } catch {}
        Start-Sleep -Seconds 3
    }
    Say-Warn 'The UI did not respond yet - the container may still be starting.'
    return $false
}

function Create-Launcher {
    $startBat = Join-Path $InstallDir 'start-ai-agent-terminal.bat'
    $bat = "@echo off`r`ncd /d `"%~dp0`"`r`ndocker compose up -d`r`nstart `"`" `"$AppUrl`"`r`n"
    Set-Content -Path $startBat -Value $bat -Encoding ASCII

    try {
        $desktop = [Environment]::GetFolderPath('Desktop')
        $lnk = Join-Path $desktop 'AI Agent Terminal.lnk'
        $ws = New-Object -ComObject WScript.Shell
        $sc = $ws.CreateShortcut($lnk)
        $sc.TargetPath = $startBat
        $sc.WorkingDirectory = $InstallDir
        $icon = Join-Path $InstallDir 'favicon.ico'
        if (Test-Path $icon) { $sc.IconLocation = $icon }
        $sc.Description = 'AI Agent Terminal - local AI agent'
        $sc.Save()
        Say-Ok "Desktop shortcut created: $lnk"
    } catch {
        Say-Warn "Could not create desktop shortcut: $($_.Exception.Message)"
    }
}

function Open-Browser {
    try { Start-Process explorer.exe $AppUrl } catch { try { Start-Process $AppUrl } catch {} }
}

function Test-BridgeAlive {
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:9222/_aat/ping' -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Stop-Bridge {
    try { Get-Process -Name 'AAT-Bridge' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue } catch {}
    Start-Sleep -Milliseconds 400
}

function Install-Bridge {
    Say-Step 'Installing CDP browser bridge (visible Chrome/Edge window on this PC)'
    $dir = Join-Path $env:LOCALAPPDATA 'ai-agent-terminal\bridge'
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    $exe = Join-Path $dir 'AAT-Bridge.exe'
    $tmp = Join-Path $dir 'AAT-Bridge.download.exe'
    $url = 'https://github.com/Matros777/ai-agent-terminal/releases/latest/download/AAT-Bridge.exe'
    $have = Test-Path $exe
    $fresh = $false
    for ($i = 0; $i -lt 3 -and -not $fresh; $i++) {
        try {
            if (Test-Path $tmp) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
            Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing -TimeoutSec 60
            if ((Test-Path $tmp) -and ((Get-Item $tmp).Length -gt 4096)) { $fresh = $true }
        } catch {
            Start-Sleep -Seconds 5
        }
    }
    if ($fresh) {
        Stop-Bridge
        try {
            Move-Item -Path $tmp -Destination $exe -Force
        } catch {
            Say-Warn "Could not update AAT-Bridge.exe: $($_.Exception.Message)"
        }
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
    if (-not $have -and -not (Test-Path $exe)) {
        Say-Warn 'Could not download AAT-Bridge.exe (the release may still be building).'
        Say-Warn 'The CDP browser button will show "bridge is not reachable" until the bridge is installed.'
        return
    }
    try {
        $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        New-Item -Path $key -Force | Out-Null
        Set-ItemProperty -Path $key -Name 'AAT-Bridge' -Value ('"' + $exe + '"')
    } catch { Say-Warn "Could not set autostart: $($_.Exception.Message)" }
    if (-not (Test-BridgeAlive)) {
        try { Start-Process -FilePath $exe -WindowStyle Hidden } catch { Say-Warn "Could not start the bridge: $($_.Exception.Message)" }
        for ($i = 0; $i -lt 10; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-BridgeAlive) { break }
        }
    }
    if (Test-BridgeAlive) {
        Say-Ok 'Bridge is running on 127.0.0.1:9222 and starts at sign-in.'
        Say-Ok 'Browser button: Settings -> General -> CDP browser.'
    } else {
        Say-Warn 'Bridge was installed but is not responding yet (it will start at the next sign-in).'
    }
}

function Main {
    Write-Host 'AI Agent Terminal - Windows setup' -ForegroundColor White
    $docker = Ensure-DockerDesktop
    Start-DockerEngine $docker
    Install-Project
    Ensure-EnvFile
    Install-Bridge
    Start-Container $docker
    $ready = Wait-App
    Create-Launcher
    Open-Browser

    Write-Host ''
    Write-Host '============================================================' -ForegroundColor Green
    Write-Host ' AI Agent Terminal is installed and running' -ForegroundColor Green
    Write-Host " Open:  $AppUrl" -ForegroundColor Green
    Write-Host " Files: $InstallDir" -ForegroundColor Green
    Write-Host ' Desktop shortcut: AI Agent Terminal' -ForegroundColor Green
    Write-Host ' Update later: run update.ps1 in the project folder' -ForegroundColor Green
    Write-Host ' Add your model provider key in Settings -> Providers' -ForegroundColor Green
    Write-Host '============================================================' -ForegroundColor Green
    if (-not $ready) { Write-Host 'Note: the UI may need a few more seconds to start.' -ForegroundColor Yellow }
}

try {
    Main
    if ($IsExeRun) { exit 0 }
} catch {
    Write-Host ''
    Write-Host ("ERROR: " + $_.Exception.Message) -ForegroundColor Red
    if ($IsExeRun) { exit 1 }
    return
}
