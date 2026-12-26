#!/bin/bash
# setup-cp1500.sh - vult watches its own CP1500 over USB and shuts down on low battery. Run on vult, in Fedora:
#   sudo host/x570/setup-cp1500.sh          set up in DRY RUN: low battery is only logged
#   sudo host/x570/setup-cp1500.sh --live   same, but low battery really shuts vult down
#   sudo host/x570/setup-cp1500.sh --off    stop watching
# Needs /etc/ups/{nut,ups,upsd}.conf in place first (sudo homelab-install apply). This script writes the two files
# that hold a password (upsd.users, upsmon.conf); the password is random, local to vult, and never committed.
# No POWERDOWNFLAG on purpose: with one, shutdown would also switch off the CP1500's outlets (pve's PSU, desk).
set -euo pipefail
E=${NUT_ETC:-/etc/ups}; USB=${USB_DIR:-/sys/bus/usb/devices}
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
case "${1:-}" in
  --live) mode=LIVE; cmd="/sbin/shutdown -h +0" ;;
  --off)  systemctl disable --now ups-textfile.timer nut-monitor nut-server nut-driver@cp1500 || true
          rm -f /var/lib/node_exporter/textfile/ups-cp1500.prom; echo "off"; exit 0 ;;
  "")     mode="DRY RUN"; cmd="/usr/bin/logger -t cp1500-ups DRY-RUN-would-shut-down-vult" ;;
  *)      sed -n '2,5p' "$0"; exit 2 ;;
esac
rpm -q nut >/dev/null 2>&1 || dnf install -y nut
if ! { grep -q '^MODE=standalone' "$E/nut.conf" && grep -q '^\[cp1500\]' "$E/ups.conf" && grep -q '^MAXAGE' "$E/upsd.conf"; }; then
  echo "config not installed: run  sudo homelab-install apply  first"; exit 1
fi

found=0
for d in "$USB"/*; do
  [ "$(cat "$d/product" 2>/dev/null)" = CP1500PFCLCDa ] && { found=1; echo "CP1500 on USB port $(basename "$d")"; }
done
[ "$found" = 1 ] || { echo "no CP1500 on vult's USB: check the cable"; exit 1; }

pw=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
install -m 640 -o root -g nut /dev/stdin "$E/upsd.users" <<CONF
# written by host/x570/setup-cp1500.sh
[upsmon]
	password = $pw
	upsmon primary
CONF
install -m 640 -o root -g nut /dev/stdin "$E/upsmon.conf" <<CONF
# written by host/x570/setup-cp1500.sh ($mode)
MONITOR cp1500@localhost 1 upsmon $pw primary
MINSUPPLIES 1
SHUTDOWNCMD "$cmd"
POLLFREQ 5
POLLFREQALERT 5
HOSTSYNC 15
# longer than upsd's MAXAGE, so one USB hiccup while on battery doesn't count as a dead UPS
DEADTIME 60
FINALDELAY 5
CONF

udevadm control --reload && udevadm trigger --subsystem-match=usb && udevadm settle   # nut's USB permission rules
systemctl daemon-reload
systemctl stop nut-monitor nut-server nut-driver@cp1500 2>/dev/null || true
systemctl enable nut.target nut-driver.target 2>/dev/null || true     # so it all starts at boot
systemctl enable --now nut-driver@cp1500
systemctl enable --now nut-server
s=""
for _ in $(seq 20); do s=$(upsc cp1500@localhost ups.status 2>/dev/null) && [ -n "$s" ] && break; sleep 3; done
if [ -z "$s" ]; then
  echo "the CP1500 isn't answering; monitor NOT started. Driver log:"
  journalctl -u nut-driver@cp1500 -n 25 --no-pager; exit 1
fi
systemctl enable --now nut-monitor; sleep 6
systemctl enable --now ups-textfile.timer || echo "no metrics: ups-textfile.timer not installed"
echo "mode: $mode"
systemctl is-active nut-driver@cp1500 nut-server nut-monitor | paste -sd' ' || true
for k in ups.status battery.charge battery.charge.low battery.runtime ups.load driver.version; do
  echo "$k: $(upsc cp1500@localhost "$k" 2>/dev/null)"
done
journalctl -u nut-monitor --since -30s --no-pager | grep -iE "fail|denied|error|unavailable" || echo "monitor log clean"
