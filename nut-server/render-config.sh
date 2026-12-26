#!/bin/bash
# render-config.sh - write the NAS nut-server's config from .env (run on the NAS, from the checkout).
#
#   sudo nut-server/render-config.sh          write nut-server/local/{ups.conf,upsd.conf,upsd.users,upsmon.conf}
#   sudo nut-server/render-config.sh --print  show what would be written, passwords masked; write nothing
#
# Why: the pinned instantlinux/nut-upsd image builds its config from env vars for ONE UPS only. For more
# than one it copies files from /etc/nut/local/ instead. Those files hold passwords, so they're rendered
# here from .env (gitignored, mode 600) and never committed. docker-compose.nas.yml mounts
# nut-server/local at /etc/nut/local and clears the image's /etc/nut/.setup marker on every start
# while local/ups.conf exists, so a restart always picks up a fresh render.
#
# UPSes (both CyberPower USB HID with the same vendor/product ID 0764:0501, so each is pinned by serial or product name):
#   ${NUT_UPS_NAME}  SL700U: NAS, M920q, T430, switches. Its LOWBATT/FSD/SHUTDOWN powers the NAS off.
#   cp1500           CP1500PFCLCD: vult and larger loads. Added only once NUT_CP1500_SERIAL is set, because
#                    a configured UPS that isn't plugged in stops upsdrvctl, and the container with it.
# Read a serial (on the NAS, UPS plugged in):
#   lsusb -v -d 0764: 2>/dev/null | grep -i iserial
#   sudo docker exec nut-server nut-scanner -U        # works even if UGOS has no lsusb
# If a unit reports no serial (the SL700U doesn't), leave the serial empty and set NUT_<UPS>_PRODUCT to the
# "product" value nut-scanner prints (SL700U: ST Series). NUT treats it as a regex that must match the whole
# name, case-insensitively. NUT_<UPS>_BUSPORT is the last resort: it changes if the cable moves.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

print=0; [ "${1:-}" = --print ] && print=1
[ -f .env ] || { echo "no .env in $PWD" >&2; exit 1; }

env_get() {   # value of KEY from .env, without sourcing it (values may hold shell metacharacters)
  local v
  v=$(grep -E "^$1=" .env | tail -n1 | cut -d= -f2-) || true
  v=${v%$'\r'}; v=${v#\"}; v=${v%\"}; v=${v#\'}; v=${v%\'}
  printf '%s' "$v"
}
need() {
  local v; v=$(env_get "$1")
  if [ -z "$v" ] || [ "$v" = CHANGE_ME ]; then echo "error: $1 is not set in .env" >&2; exit 1; fi
  case "$v" in *'"'*|*\\*) echo "error: $1 must not contain \" or \\ (NUT config quoting)" >&2; exit 1;; esac
  printf '%s' "$v"
}
opt() {
  local v; v=$(env_get "$1"); [ "$v" = CHANGE_ME ] && v=""
  case "$v" in *'"'*|*\\*) echo "error: $1 must not contain \" or \\" >&2; exit 1;; esac
  printf '%s' "$v"
}
pin() {   # serial = / product = / busport = line for one UPS: pin NAME SERIAL PRODUCT BUSPORT (first one set wins)
  if [ -n "$2" ]; then printf '\tserial = "%s"\n' "$2"
  elif [ -n "$3" ]; then printf '\tproduct = "%s"\n' "$3"
  elif [ -n "$4" ]; then printf '\tbusport = "%s"\n' "$4"
  else echo "error: set $1_SERIAL, $1_PRODUCT or $1_BUSPORT in .env: two CyberPower units share one USB ID" >&2; exit 1
  fi
}

ups1=$(need NUT_UPS_NAME)
mon_user=$(need NUT_MON_USER); mon_pass=$(need NUT_MON_PASSWORD)
cp_serial=$(opt NUT_CP1500_SERIAL); cp_busport=$(opt NUT_CP1500_BUSPORT)
cp_product=$(opt NUT_CP1500_PRODUCT)
cp=0; [ -n "$cp_serial$cp_product$cp_busport" ] && cp=1
sl_serial=$(opt NUT_SL700_SERIAL); sl_busport=$(opt NUT_SL700_BUSPORT)
sl_product=$(opt NUT_SL700_PRODUCT)
# The SL700U powers the NAS, M920q and T430: never render a section that could stop its driver.
# Alone on the bus it needs no pin (port = auto finds it, as today); next to the CP1500 it must be pinned,
# so with cp1500 configured and no SL700U pin, stop before writing anything.
if [ -n "$sl_serial$sl_product$sl_busport" ]; then
  sl_pin=$(pin NUT_SL700 "$sl_serial" "$sl_product" "$sl_busport")
elif [ "$cp" = 1 ]; then
  echo "error: NUT_CP1500_* is set but NUT_SL700_SERIAL / _PRODUCT / _BUSPORT are all empty/CHANGE_ME: with two" \
       "identical-ID UPSes the SL700U must be pinned. Nothing written." >&2
  exit 1
else
  sl_pin=""
fi
if [ "$cp" = 1 ]; then
  cp_pin=$(pin NUT_CP1500 "$cp_serial" "$cp_product" "$cp_busport")
  # Same product pattern on both = either driver could grab either UPS.
  if [ -z "$cp_serial$sl_serial" ] && [ -n "$cp_product" ] && [ "${cp_product,,}" = "${sl_product,,}" ]; then
    echo "error: NUT_SL700_PRODUCT and NUT_CP1500_PRODUCT are the same: the two UPSes can't be told apart. Nothing written." >&2
    exit 1
  fi
  # Low battery for cp1500 (vult's shutdown trigger): the CyberPower's own LB comes late, so the driver
  # ignores it and raises LB itself below this charge (%) or runtime (s). "none" for both = the UPS's own LB.
  cp_charge_low=$(opt NUT_CP1500_CHARGE_LOW); cp_charge_low=${cp_charge_low:-40}
  cp_runtime_low=$(opt NUT_CP1500_RUNTIME_LOW); cp_runtime_low=${cp_runtime_low:-300}
  cp_lb=""
  if [ "$cp_charge_low" != none ] || [ "$cp_runtime_low" != none ]; then
    cp_lb=$'\tignorelb'
    for kv in "battery.charge.low:$cp_charge_low" "battery.runtime.low:$cp_runtime_low"; do
      v=${kv#*:}
      [ "$v" = none ] && continue
      [[ "$v" =~ ^[0-9]+$ ]] || { echo "error: NUT_CP1500 ${kv%%:*} value '$v' must be a whole number or none" >&2; exit 1; }
      cp_lb+=$'\n\toverride.'"${kv%%:*} = $v"
    done
  fi
  # The CP1500 (0764:0601) stops answering at the default 2 s poll and its data goes stale within minutes
  # (Dec 25 2026: 145 s after start). Slower polling is the usual fix; plain pollonly made it worse.
  cp_poll=$(opt NUT_CP1500_POLLINTERVAL); cp_poll=${cp_poll:-15}
  cp_pollfreq=$(opt NUT_CP1500_POLLFREQ); cp_pollfreq=${cp_pollfreq:-60}
  for v in "$cp_poll" "$cp_pollfreq"; do
    [[ "$v" =~ ^[1-9][0-9]*$ ]] || { echo "error: NUT_CP1500_POLLINTERVAL / _POLLFREQ must be whole seconds, got '$v'" >&2; exit 1; }
  done
  vult_user=$(need NUT_VULT_USER); vult_pass=$(need NUT_VULT_PASSWORD)
fi

ups_conf() {
  cat <<EOF
# Rendered by nut-server/render-config.sh from .env - edit .env / the script, not this file.
[$ups1]
	driver = usbhid-ups
	port = auto
	vendorid = 0764
	desc = "CyberPower SL700U (NAS, M920q, T430, switches)"
EOF
  [ -n "$sl_pin" ] && printf '%s\n' "$sl_pin"
  [ "$cp" = 1 ] && cat <<EOF

[cp1500]
	driver = usbhid-ups
	port = auto
	vendorid = 0764
	desc = "CyberPower CP1500PFCLCD (vult, larger loads)"
	pollinterval = $cp_poll
	pollfreq = $cp_pollfreq
$cp_pin
EOF
  [ -n "${cp_lb:-}" ] && printf '%s\n' "$cp_lb"
  return 0
}

upsd_conf() {
  cat <<'EOF'
# Rendered by nut-server/render-config.sh. Listens on all container interfaces; compose publishes 3493
# on the NAS LAN address only (192.168.0.172), so NUT stays LAN-only.
LISTEN 0.0.0.0 3493
EOF
}

upsd_users() {
  cat <<EOF
# Rendered by nut-server/render-config.sh from .env.
# NAS upsmon (primary), plus the M920q / T430 secondaries and nut-exporter, which log in with the same account.
[$mon_user]
	password = "$mon_pass"
	upsmon primary
EOF
  [ "$cp" = 1 ] && cat <<EOF

# vult (deus-vult): NUT client of cp1500 only (host/x570/upsmon.conf.example).
[$vult_user]
	password = "$vult_pass"
	upsmon secondary
EOF
  return 0
}

upsmon_conf() {
  cat <<EOF
# Rendered by nut-server/render-config.sh from .env. Same settings as the image's stock upsmon.conf, plus:
#  - ${ups1} powers this box (power value 1); cp1500 is monitored only (power value 0), so its events
#    are logged but never count toward the NAS shutting down.
#    It's "secondary" so that when the SL700U runs out, upsmon doesn't also set FSD on cp1500 (upsmon sets
#    FSD on every UPS it is primary for), which would shut vult down with a healthy CP1500.
#  - NOTIFYCMD + EXEC flags: notify.sh writes the host flag for homelab-ups-watch (SL700U events only).
MONITOR ${ups1}@localhost 1 ${mon_user} "${mon_pass}" primary
EOF
  [ "$cp" = 1 ] && echo "MONITOR cp1500@localhost 0 ${mon_user} \"${mon_pass}\" secondary"
  cat <<'EOF'
MINSUPPLIES 1
SHUTDOWNCMD "/sbin/shutdown -h +0"
POLLFREQ 5
POLLFREQALERT 5
HOSTSYNC 15
DEADTIME 15
POWERDOWNFLAG "/etc/killpower"
OFFDURATION 30
RBWARNTIME 43200
NOCOMMWARNTIME 300
FINALDELAY 5
RUN_AS_USER nut
NOTIFYCMD /usr/local/bin/notify.sh
NOTIFYFLAG ONLINE   SYSLOG+EXEC
NOTIFYFLAG ONBATT   SYSLOG+EXEC
NOTIFYFLAG LOWBATT  SYSLOG+EXEC
NOTIFYFLAG FSD      SYSLOG+EXEC
NOTIFYFLAG SHUTDOWN SYSLOG+EXEC
NOTIFYFLAG COMMBAD  SYSLOG+EXEC
NOTIFYFLAG COMMOK   SYSLOG+EXEC
NOTIFYFLAG NOCOMM   SYSLOG+EXEC
EOF
}

mask() { sed -E 's/(password = ")[^"]*/\1********/; s/^(MONITOR [^ ]+ [01] [^ ]+ )"[^"]*"/\1"********"/'; }

if [ "$print" = 1 ]; then
  for f in ups.conf upsd.conf upsd.users upsmon.conf; do
    echo "===== local/$f"; "${f//./_}" | mask
  done
  [ "$cp" = 1 ] || echo "(cp1500 left out: no NUT_CP1500_SERIAL / _PRODUCT / _BUSPORT set)"
  exit 0
fi

[ "$(id -u)" = 0 ] || { echo "run with sudo (the rendered files hold passwords and are root-only)" >&2; exit 2; }
# All-or-nothing: render every file into a temp dir first, then swap them in. Prints "unchanged" or
# "changed" (deploy.sh restarts nut-server on "changed", since a bind-mounted file change alone doesn't).
umask 077
mkdir -p nut-server/local
chmod 700 nut-server/local
tmp=$(mktemp -d nut-server/.render.XXXXXX); trap 'rm -rf "$tmp"' EXIT
for f in ups.conf upsd.conf upsd.users upsmon.conf; do
  "${f//./_}" > "$tmp/$f"
  [ -s "$tmp/$f" ] || { echo "error: rendered $f is empty; nothing written" >&2; exit 1; }
done
changed=0
for f in ups.conf upsd.conf upsd.users upsmon.conf; do
  cmp -s "$tmp/$f" "nut-server/local/$f" || changed=1
done
if [ "$changed" = 0 ]; then
  echo "nut-server/local/ unchanged (UPSes: $ups1$([ "$cp" = 1 ] && echo ", cp1500"))"
  exit 0
fi
for f in ups.conf upsd.conf upsd.users upsmon.conf; do
  mv -f "$tmp/$f" "nut-server/local/$f"
done
echo "nut-server/local/ changed (UPSes: $ups1$([ "$cp" = 1 ] && echo ", cp1500"))"
echo "apply: sudo docker compose up -d --force-recreate nut-server   (deploy.sh does this for you)"
