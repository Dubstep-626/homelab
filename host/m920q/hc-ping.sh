#!/bin/bash
# hc-ping.sh - off-site dead-man's switch. Pings a Healthchecks.io check every 5 min (hc-ping.timer).
# If the M920q, its power or the internet dies, the pings stop and Healthchecks.io alerts from outside
# the lab - the one failure Kuma/Alertmanager can't report, since they run on this box.
# Also reports /fail (alert right away) if the on-box alerting itself is down.
# The ping URL holds a secret UUID, so it lives outside the public repo:
#   /etc/homelab/healthchecks.url  (root:root 0600, one line: https://hc-ping.com/<uuid>)
set -uo pipefail
URL_FILE=/etc/homelab/healthchecks.url
[ -r "$URL_FILE" ] || { echo "missing $URL_FILE"; exit 1; }
URL=$(tr -d '[:space:]' < "$URL_FILE")

down=()
for c in uptime-kuma alertmanager prometheus nginx; do
  [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = "true" ] || down+=("$c")
done

if [ ${#down[@]} -eq 0 ]; then
  msg="ok: kuma, alertmanager, prometheus, nginx running; up $(uptime -p)"
  curl -fsS -m 10 --retry 3 --data-raw "$msg" "$URL" >/dev/null
else
  msg="M920q alive but on-box alerting is down: ${down[*]}"
  curl -fsS -m 10 --retry 3 --data-raw "$msg" "$URL/fail" >/dev/null
fi
rc=$?
echo "$msg (curl rc=$rc)"
exit $rc
