#!/usr/bin/env bash
# Set up this Raspberry Pi to run ZeroWriter at boot.
#
#   sudo deploy/install.sh               install packages and the boot service
#   sudo deploy/install.sh --no-desktop  also boot to the console instead of the
#                                        desktop (frees ~half the RAM on a Pi Zero
#                                        and stops keystrokes reaching the desktop)
#
# Safe to run again after pulling changes.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0 $*" >&2
  exit 1
fi

NO_DESKTOP=0
for arg in "$@"; do
  case "$arg" in
    --no-desktop) NO_DESKTOP=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="$REPO/e-Paper/RaspberryPi_JetsonNano/python/examples"
OWNER="$(stat -c %U "$REPO")"
VENV="$REPO/venv"

echo "== Installing system packages"
apt-get update -qq
apt-get install -y -qq python3-venv python3-pil python3-numpy python3-spidev \
  python3-rpi-lgpio python3-evdev python3-qrcode python3-dbus python3-gi

echo "== Enabling SPI (for the e-paper display)"
raspi-config nonint do_spi 0

echo "== Python environment in $VENV"
# --system-site-packages: use the apt packages above; pip only adds the rest
sudo -u "$OWNER" python3 -m venv --system-site-packages "$VENV"
sudo -u "$OWNER" "$VENV/bin/pip" install -q yagmail

echo "== Boot service"
cat > /etc/systemd/system/zerowriter.service <<EOF
[Unit]
Description=ZeroWriter e-paper typewriter
After=bluetooth.target

[Service]
WorkingDirectory=$APP
ExecStart=$VENV/bin/python main.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable zerowriter

if [[ $NO_DESKTOP -eq 1 ]]; then
  echo "== Booting to the console instead of the desktop"
  systemctl set-default multi-user.target
fi

echo
echo "Done. Start it now with:  sudo systemctl restart zerowriter"
echo "Logs:                     journalctl -u zerowriter -f"
[[ $NO_DESKTOP -eq 1 ]] && echo "Reboot to leave the desktop: sudo reboot"
exit 0
