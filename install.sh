#!/usr/bin/env bash
set -euo pipefail

REPO="${REPO:-https://github.com/Matros777/ai-agent-terminal.git}"
DIR="${DIR:-ai-agent-terminal}"
PORT="${PORT:-8020}"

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

if [ ! -d "$DIR" ]; then
  if command -v git >/dev/null 2>&1; then
    git clone "$REPO" "$DIR"
  else
    echo "git is required (or download the repository manually into ./$DIR)" >&2
    exit 1
  fi
fi

cd "$DIR"

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example - set LLM_API_KEY before first use."
fi

$COMPOSE up -d --build

echo
echo "AI Agent Terminal is starting: http://localhost:${PORT}"
echo "Open Settings (gear icon) to add your provider key and models."
