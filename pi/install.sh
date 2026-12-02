#!/bin/sh
# Install the call-/store-on-boot service. Run on the Pi from this folder:
#   sudo sh install.sh            (asks for the API key)
#   sudo sh install.sh < keyfile  (reads the key from the first line of stdin)
# Optional: BEEP_URL=https://other.host sudo -E sh install.sh
set -e
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
command -v curl >/dev/null || apt-get install -y curl
cd "$(dirname "$0")"

URL="${BEEP_URL:-https://8063.proxy.tanjim.org}"
[ -t 0 ] && printf "API key: " && stty -echo
read -r KEY
[ -t 0 ] && stty echo && echo
[ -n "$KEY" ] || { echo "no API key given" >&2; exit 1; }

# The key lives in a root-only curl config so it never shows up in `ps`.
umask 077
printf 'url = "%s/store"\nheader = "X-API-Key: %s"\n' "$URL" "$KEY" > /etc/beep-on-boot.curlrc
install -m 755 beep-on-boot.sh /usr/local/bin/beep-on-boot
install -m 644 beep-on-boot.service /etc/systemd/system/beep-on-boot.service
systemctl daemon-reload
systemctl enable beep-on-boot.service
echo "Installed. It runs on every boot; to fire it now: sudo systemctl start beep-on-boot"
