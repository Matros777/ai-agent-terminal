#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required: https://docs.docker.com/get-docker/" >&2
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
else
  echo "Docker Compose is required" >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "git is required to pull updates" >&2
  exit 1
fi

git pull
$COMPOSE up -d --build

echo
echo "AI Agent Terminal updated: http://localhost:8020 (refresh the page: Ctrl+F5)"
