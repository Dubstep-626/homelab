#!/bin/sh
# Runs INSIDE the nut-server container, invoked by upsmon via NOTIFYCMD (EXEC flags in the rendered
# upsmon.conf). upsmon sets $NOTIFYTYPE (ONLINE, ONBATT, LOWBATT, FSD, SHUTDOWN, ...) and $UPSNAME
# (e.g. cyberpower@localhost). Only critical events from the UPS that powers the NAS (the SL700U) write "1"
# to the flag file homelab-ups-watch.service polls; other UPSes (cp1500: vult) are only logged.
# NOTIFYCMD may not inherit the container env, so the SL700U's name defaults to cyberpower here.
NUT_POWER_UPS=${NUT_POWER_UPS:-cyberpower}
ups=${UPSNAME%%@*}
echo "notify: $NOTIFYTYPE from ${ups:-?}"
[ "$ups" = "$NUT_POWER_UPS" ] || exit 0
case "$NOTIFYTYPE" in
  LOWBATT|FSD|SHUTDOWN)
    echo 1 > /tmp/nut-flag/monitor
    ;;
esac
