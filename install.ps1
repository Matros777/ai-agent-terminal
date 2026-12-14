$ErrorActionPreference = 'Stop'

$repo = 'https://github.com/Matros777/ai-agent-terminal.git'
$dir  = 'ai-agent-terminal'
$port = 8020

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host 'Docker Desktop is required: https://www.docker.com/products/docker-desktop/' -ForegroundColor Yellow
    exit 1
}

try { docker compose version | Out-Null } catch {
    Write-Host 'Docker Compose is required (comes with Docker Desktop).' -ForegroundColor Yellow
    exit 1
}

if (-not (Test-Path $dir)) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Host 'git is required: https://git-scm.com/download/win' -ForegroundColor Yellow
        exit 1
    }
    git clone $repo $dir
}

Set-Location $dir

if (-not (Test-Path '.env')) {
    Copy-Item '.env.example' '.env'
    Write-Host 'Created .env - set LLM_API_KEY before first use.' -ForegroundColor Yellow
}

docker compose up -d --build

Write-Host ''
Write-Host "AI Agent Terminal is starting: http://localhost:$port" -ForegroundColor Green
Write-Host 'Open Settings (gear icon) to add your provider key and models.'
