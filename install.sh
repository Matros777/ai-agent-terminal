#!/usr/bin/env bash
# AI Agent Terminal - Linux installer
# Usage: install.sh [--install-docker]
set -euo pipefail

REPO="${REPO:-https://github.com/Matros777/ai-agent-terminal.git}"
DIR="${DIR:-ai-agent-terminal}"
PORT="${PORT:-8020}"
INSTALL_DOCKER="${INSTALL_DOCKER:-0}"

for arg in "$@"; do
  case "$arg" in
    --install-docker|--with-docker) INSTALL_DOCKER=1 ;;
    -h|--help)
      cat <<EOF
AI Agent Terminal - Linux installer

Usage: install.sh [--install-docker]

Options:
  --install-docker   Install Docker Engine + Compose plugin automatically
                     (Ubuntu / Debian; asks for sudo if needed)
  -h, --help         Show this help

Environment overrides: REPO, DIR, PORT, INSTALL_DOCKER=1

Examples:
  curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash -s -- --install-docker
EOF
      exit 0
      ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
have_sudo() { [ "$(id -u)" -eq 0 ] || command -v sudo >/dev/null 2>&1; }

detect_distro() {
  local id="" like=""
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    id="${ID:-}"
    like="${ID_LIKE:-}"
  fi
  case " ${id} ${like} " in
    *ubuntu*|*debian*) echo "debian" ;;
    *) echo "other" ;;
  esac
}

install_docker_debian() {
  if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
  fi
  local id="${ID:-ubuntu}"
  local codename="${VERSION_CODENAME:-}"
  [ -n "$codename" ] || die "Cannot detect distro codename from /etc/os-release"
  have_sudo || die "sudo is required to install Docker. Run as root or install sudo."
  say "Installing Docker Engine + Compose plugin (${id} ${codename})..."
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl gnupg
  $SUDO install -m 0755 -d /etc/apt/keyrings
  $SUDO curl -fsSL "https://download.docker.com/linux/${id}/gpg" -o /etc/apt/keyrings/docker.asc
  $SUDO chmod a+r /etc/apt/keyrings/docker.asc
  local arch
  arch="$(dpkg --print-architecture)"
  printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/%s %s stable\n' \
    "$arch" "$id" "$codename" | $SUDO tee /etc/apt/sources.list.d/docker.list >/dev/null
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y \
    docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  $SUDO systemctl enable --now docker 2>/dev/null || true
  if [ -n "${USER:-}" ] && ! id -nG "$USER" 2>/dev/null | grep -qw docker; then
    $SUDO usermod -aG docker "$USER" 2>/dev/null || true
    say "Added $USER to the docker group: log out and back in (or run 'newgrp docker') for it to apply."
  fi
}

if ! command -v docker >/dev/null 2>&1; then
  say "Docker is not installed."
  if [ "$INSTALL_DOCKER" = "1" ] && [ "$(detect_distro)" = "debian" ]; then
    install_docker_debian
  else
    say ""
    say "Ubuntu / Debian - let this installer install Docker Engine + Compose plugin:"
    say "  curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash -s -- --install-docker"
    say ""
    say "Or install Docker manually:"
    say "  Ubuntu: https://docs.docker.com/engine/install/ubuntu/"
    say "  Debian: https://docs.docker.com/engine/install/debian/"
    say "  Then add yourself to the docker group: sudo usermod -aG docker \$USER  (and re-login)"
    say ""
    say "After Docker is installed, run this installer again."
    exit 1
  fi
fi

compose_cmd() {
  if docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE=(docker-compose)
  else
    COMPOSE=()
  fi
}

COMPOSE=()
compose_cmd
if [ "${#COMPOSE[@]}" -eq 0 ]; then
  say "Docker Compose plugin is not installed (docker compose not found)."
  if [ "$(detect_distro)" = "debian" ] && command -v apt-get >/dev/null 2>&1 && have_sudo; then
    say "Installing docker-compose-plugin via apt-get..."
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get update
    if ! $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-plugin; then
      say "docker-compose-plugin failed; trying docker-compose..."
      $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose || true
    fi
    compose_cmd
  fi
  if [ "${#COMPOSE[@]}" -eq 0 ]; then
    say ""
    say "Install Docker Compose manually:"
    say "  Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y docker-compose-plugin"
    say "  Other: https://docs.docker.com/compose/install/linux/"
    exit 1
  fi
fi

if ! docker info >/dev/null 2>&1; then
  if [ "$(id -u)" -ne 0 ] && have_sudo && $SUDO docker info >/dev/null 2>&1; then
    say "Docker is running, but your user has no access to it yet."
    say "Run: sudo usermod -aG docker \$USER   then log out and back in (or: newgrp docker),"
    say "and run this installer again."
    exit 1
  fi
  say "Docker daemon is not running."
  say "Start it: sudo systemctl enable --now docker   (or start Docker Desktop / check 'systemctl status docker')"
  exit 1
fi

if [ -d "$DIR" ]; then
  if [ -d "$DIR/.git" ] && command -v git >/dev/null 2>&1; then
    say "Updating existing checkout in $DIR (git pull; existing .env is kept)..."
    git -C "$DIR" pull --ff-only || git -C "$DIR" pull || say "Warning: git pull failed - using the files already in $DIR"
  elif [ -n "$(ls -A "$DIR" 2>/dev/null || true)" ]; then
    say "Directory $DIR already exists without .git - using existing files (nothing is deleted)."
  fi
else
  if command -v git >/dev/null 2>&1; then
    say "Cloning $REPO into $DIR..."
    git clone --depth 1 "$REPO" "$DIR"
  else
    die "git is required to clone the repository (or download the archive manually into ./$DIR)"
  fi
fi

cd "$DIR"

if [ ! -s .env ]; then
  [ -f .env.example ] || die ".env.example not found in $(pwd)"
  cp .env.example .env
  say "Created .env from .env.example: $(pwd)/.env"
else
  say ".env already exists - keeping existing file: $(pwd)/.env"
fi

say "Building and starting the container (first run can take a few minutes)..."
"${COMPOSE[@]}" up -d --build

install_bridge() {
  local src="bridge/aat_bridge.py"
  if [ ! -f "$src" ]; then
    say "Warning: $src not found - CDP browser bridge was not installed"
    return 0
  fi
  # legacy manual CDP setup (chrome-cdp.service / cdp-proxy.py) occupied port 9222 - stop it
  if command -v systemctl >/dev/null 2>&1 && systemctl --user list-unit-files 2>/dev/null | grep -q '^chrome-cdp.service'; then
    systemctl --user disable --now chrome-cdp.service >/dev/null 2>&1 || true
  fi
  if command -v pkill >/dev/null 2>&1; then
    pkill -f 'cdp-proxy.py' >/dev/null 2>&1 || true
  fi
  local bdir="$HOME/.local/share/ai-agent-terminal/bridge"
  mkdir -p "$bdir"
  cp "$src" "$bdir/aat_bridge.py"
  chmod +x "$bdir/aat_bridge.py"
  say "CDP browser bridge installed: $bdir/aat_bridge.py"
  if command -v systemctl >/dev/null 2>&1; then
    mkdir -p "$HOME/.config/systemd/user"
    cat > "$HOME/.config/systemd/user/aat-bridge.service" <<EOF
[Unit]
Description=AI Agent Terminal - CDP browser bridge
After=default.target

[Service]
ExecStart=/usr/bin/env python3 $bdir/aat_bridge.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    systemctl --user enable aat-bridge.service >/dev/null 2>&1 || true
    if systemctl --user restart aat-bridge.service >/dev/null 2>&1; then
      say "CDP browser bridge service started (aat-bridge.service, user systemd)"
    else
      say "Warning: could not start aat-bridge.service; start it manually: systemctl --user enable --now aat-bridge"
    fi
  else
    nohup python3 "$bdir/aat_bridge.py" >/dev/null 2>&1 &
    say "CDP browser bridge started in background: python3 $bdir/aat_bridge.py"
  fi
}

install_bridge

say ""
say "AI Agent Terminal is starting: http://localhost:${PORT}"
say "Open Settings (gear icon) to add your provider key and models."
say "CDP browser (visible Chrome window on this PC): Settings -> General -> CDP browser."
