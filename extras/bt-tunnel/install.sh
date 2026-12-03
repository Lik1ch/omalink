#!/usr/bin/env bash
# Installs the OmaLink Bluetooth tunnel as a systemd user service.
#   ./extras/bt-tunnel/install.sh            install / update and start
#   ./extras/bt-tunnel/install.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")"
DEST="$HOME/.local/share/omalink-bt-tunnel"
UNIT="$HOME/.config/systemd/user/omalink-bt-tunnel.service"

if [[ "${1:-}" == "--uninstall" ]]; then
  systemctl --user disable --now omalink-bt-tunnel.service 2>/dev/null || true
  rm -f "$UNIT"; rm -rf "$DEST"
  systemctl --user daemon-reload
  echo "OmaLink Bluetooth tunnel removed."
  exit 0
fi

echo "==> Packages: bluez, python-gobject"
sudo pacman -S --needed --noconfirm bluez bluez-utils python-gobject
sudo systemctl enable --now bluetooth

if command -v ufw >/dev/null && sudo ufw status | grep -q "Status: active"; then
  echo "==> Firewall: allow the bridge port from Wi-Fi Direct links (192.168.49.0/24)"
  sudo ufw allow proto tcp from 192.168.49.0/24 to any port 7842 comment 'OmaLink Wi-Fi Direct' >/dev/null
fi

echo "==> Installing tunnel"
install -Dm644 omalink_bt_tunnel.py "$DEST/omalink_bt_tunnel.py"
install -Dm644 omalink-bt-tunnel.service "$UNIT"
systemctl --user daemon-reload
systemctl --user enable omalink-bt-tunnel.service
systemctl --user restart omalink-bt-tunnel.service   # pick up the new code even if it was running
sleep 1
systemctl --user --no-pager --lines=5 status omalink-bt-tunnel.service || true

cat <<'MSG'

Done. One-time phone setup:
  1. Pair the phone with this laptop in Bluetooth settings (bluetoothctl / Omarchy menu).
  2. OmaLink app → Settings → Bluetooth fallback → pick this laptop.
The app uses Wi-Fi when it can reach the bridge and switches to Bluetooth when it can't.
MSG
