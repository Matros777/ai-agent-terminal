#!/bin/sh
# AI Agent Terminal - install ONLY the CDP browser host bridge (Linux / WSL).
# Downloads aat_bridge.py, installs a user systemd service (aat-bridge.service) and starts it.
# Usage: curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/bridge/install-bridge.sh | sh
set -e
RAW="https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/bridge/aat_bridge.py"
BDIR="$HOME/.local/share/ai-agent-terminal/bridge"

mkdir -p "$BDIR"
if [ -f "./bridge/aat_bridge.py" ]; then
  cp "./bridge/aat_bridge.py" "$BDIR/aat_bridge.py"
else
  curl -fsSL "$RAW" -o "$BDIR/aat_bridge.py" 2>/dev/null || {
    echo "Could not download aat_bridge.py (check the network)" >&2
    exit 1
  }
fi
chmod +x "$BDIR/aat_bridge.py"
echo "CDP browser bridge installed: $BDIR/aat_bridge.py"

# legacy manual CDP setup (chrome-cdp.service / cdp-proxy.py) occupied port 9222 - stop it
if command -v systemctl >/dev/null 2>&1 && systemctl --user list-unit-files 2>/dev/null | grep -q '^chrome-cdp.service'; then
  systemctl --user disable --now chrome-cdp.service >/dev/null 2>&1 || true
fi
if command -v pkill >/dev/null 2>&1; then
  pkill -f 'cdp-proxy.py' >/dev/null 2>&1 || true
fi

if command -v systemctl >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/aat-bridge.service" <<EOF
[Unit]
Description=AI Agent Terminal - CDP browser bridge
After=default.target

[Service]
ExecStart=/usr/bin/env python3 $BDIR/aat_bridge.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload >/dev/null 2>&1 || true
  systemctl --user enable aat-bridge.service >/dev/null 2>&1 || true
  if systemctl --user restart aat-bridge.service >/dev/null 2>&1; then
    echo "aat-bridge.service started (user systemd, starts at sign-in)"
    echo "Now open Settings -> General -> CDP browser in AI Agent Terminal and press Turn on."
    exit 0
  fi
  echo "Could not start aat-bridge.service. Start it manually: systemctl --user enable --now aat-bridge" >&2
  exit 1
fi

nohup python3 "$BDIR/aat_bridge.py" >/dev/null 2>&1 &
echo "aat_bridge started in background (no systemd found). Restart it after reboot: python3 $BDIR/aat_bridge.py"
echo "Now open Settings -> General -> CDP browser in AI Agent Terminal and press Turn on."
