#!/usr/bin/env bash
# Virtual Manager host setup
# Prepares an Ubuntu or Debian VPS so the bot can run and manage LXC containers.
#
# Usage:
#   sudo bash setup.sh
#
# Optional environment variables:
#   DISCORD_TOKEN   bot token (otherwise asked for, hidden)
#   OWNER_ID        your Discord user ID (otherwise asked)
#   BOT_DIR         install folder (default: ~/virtual-manager)
#   ENABLE_REMOTE=1 expose the LXD API on port 8443 so other nodes can join
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run this with sudo: sudo bash setup.sh"
  exit 1
fi

REAL_USER="${SUDO_USER:-root}"
REAL_HOME="$(getent passwd "$REAL_USER" | cut -d: -f6)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOT_DIR="${BOT_DIR:-$REAL_HOME/virtual-manager}"
ENABLE_REMOTE="${ENABLE_REMOTE:-0}"
export PATH="/snap/bin:$PATH"

log() { echo -e "\n==> $*"; }

log "Checking operating system"
. /etc/os-release
case "$ID" in
  ubuntu|debian) echo "Detected $PRETTY_NAME" ;;
  *) echo "Unsupported OS: $ID. Use Ubuntu or Debian."; exit 1 ;;
esac

log "Installing system packages"
apt-get update -y
apt-get install -y python3 python3-venv python3-pip git curl unzip iproute2 snapd

log "Installing LXD"
if ! snap list lxd >/dev/null 2>&1; then
  snap install lxd
fi
lxd waitready --timeout 180

if [[ -z "$(lxc storage list --format csv 2>/dev/null)" ]]; then
  log "Initialising LXD (first run)"
  lxd init --auto
else
  log "LXD already initialised, skipping lxd init"
fi

log "Giving $REAL_USER access to LXC"
usermod -aG lxd "$REAL_USER"

if [[ "$ENABLE_REMOTE" == "1" ]]; then
  log "Enabling remote LXD API on port 8443"
  lxc config set core.https_address :8443
  if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow 8443/tcp
  fi
  echo "Create a join token on this host with: lxc config trust add --name vm-node"
fi

log "Preparing bot folder at $BOT_DIR"
mkdir -p "$BOT_DIR"
if [[ -f "$SCRIPT_DIR/bot.py" && "$SCRIPT_DIR" != "$BOT_DIR" ]]; then
  cp -r "$SCRIPT_DIR"/. "$BOT_DIR"/
fi
mkdir -p "$BOT_DIR/emojis"
chown -R "$REAL_USER":"$REAL_USER" "$BOT_DIR"

log "Creating Python environment and installing requirements"
sudo -u "$REAL_USER" python3 -m venv "$BOT_DIR/.venv"
sudo -u "$REAL_USER" "$BOT_DIR/.venv/bin/pip" install -q -r "$BOT_DIR/requirements.txt"

ENV_FILE="$BOT_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  log "Writing $ENV_FILE"
  token="${DISCORD_TOKEN:-}"
  owner="${OWNER_ID:-}"
  if [[ -z "$token" ]]; then
    read -rsp "Discord bot token: " token
    echo
  fi
  if [[ -z "$owner" ]]; then
    read -rp "Your Discord user ID: " owner
  fi
  cat > "$ENV_FILE" << ENVEOF
DISCORD_TOKEN=$token
OWNER_ID=$owner
PREFIX=.
DB_PATH=$BOT_DIR/vm_data.json
EMOJI_DIR=$BOT_DIR/emojis
DEFAULT_IMAGE=ubuntu:24.04
ENVEOF
  chmod 600 "$ENV_FILE"
  chown "$REAL_USER":"$REAL_USER" "$ENV_FILE"
else
  log "Keeping existing $ENV_FILE"
fi

log "Installing systemd service vm-bot"
cat > /etc/systemd/system/vm-bot.service << SVCEOF
[Unit]
Description=Virtual Manager Discord bot
After=network-online.target snap.lxd.daemon.service
Wants=network-online.target

[Service]
User=$REAL_USER
WorkingDirectory=$BOT_DIR
EnvironmentFile=$BOT_DIR/.env
Environment=PATH=/snap/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$BOT_DIR/.venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SVCEOF
systemctl daemon-reload
systemctl enable vm-bot
systemctl restart vm-bot

log "Checking setup"
sleep 5
if systemctl is-active --quiet vm-bot; then
  echo "Bot service: running"
else
  echo "Bot service: NOT running. Check with: journalctl -u vm-bot -n 50"
fi
if sudo -u "$REAL_USER" sg lxd -c "/snap/bin/lxc list" >/dev/null 2>&1; then
  echo "LXC access for $REAL_USER: OK"
else
  echo "LXC access for $REAL_USER: failed. Log out and back in, then retry."
fi

log "Done"
echo "Watch the bot logs with: journalctl -u vm-bot -f"
echo "Edit settings in: $ENV_FILE (restart with: sudo systemctl restart vm-bot)"
