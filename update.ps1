$ErrorActionPreference = 'Stop'

Set-Location $PSScriptRoot

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host 'Docker Desktop is required: https://www.docker.com/products/docker-desktop/' -ForegroundColor Yellow
    exit 1
}

try { docker compose version | Out-Null } catch {
    Write-Host 'Docker Compose is required (comes with Docker Desktop).' -ForegroundColor Yellow
    exit 1
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host 'git is required: https://git-scm.com/download/win' -ForegroundColor Yellow
    exit 1
}

git pull
docker compose up -d --build

Write-Host ''
Write-Host 'AI Agent Terminal updated: http://localhost:8020 (refresh the page: Ctrl+F5)' -ForegroundColor Green
