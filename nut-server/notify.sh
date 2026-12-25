#!/bin/sh
# Runs INSIDE the nut-server container, invoked by upsmon via NOTIFYCMD (EXEC flags in the rendered
# upsmon.conf). upsmon sets $NOTIFYTYPE (ONLINE, ONBATT, LOWBATT, FSD, SHUTDOWN, ...) and $UPSNAME
# (e.g. cyberpower@localhost; EMPTY for SHUTDOWN, which is about this host and not one UPS).
# Writing "1" to the flag file makes homelab-ups-watch.service power the NAS off. That happens only on:
#   LOWBATT   from the SL700U while it is on battery. upsmon also sends LOWBATT on line power, e.g. when the
#             NAS boots after an outage with a drained battery; acting on that would power it off again.
#   FSD       from the SL700U (forced shutdown)
#   SHUTDOWN  upsmon decided this host must go down. Only the SL700U counts toward that (cp1500 has power
#             value 0). Covers the cases with no usable LOWBATT, e.g. USB lost while on battery.
# Everything else, and every cp1500 event, is only logged.
# NOTIFYCMD may not inherit the container env, so the SL700U's name defaults to cyberpower here.
NUT_POWER_UPS=${NUT_POWER_UPS:-cyberpower}
FLAG=${NUT_FLAG:-/tmp/nut-flag/monitor}
ups=${UPSNAME%%@*}
echo "notify: $NOTIFYTYPE from ${ups:-this host}"
if [ "$NOTIFYTYPE" != SHUTDOWN ] || [ -n "$ups" ]; then
  [ "$ups" = "$NUT_POWER_UPS" ] || exit 0
fi
case "$NOTIFYTYPE" in
  LOWBATT)
    status=$(upsc "$NUT_POWER_UPS@localhost" ups.status 2>/dev/null)
    case " $status " in
      *" OB "*) echo 1 > "$FLAG" ;;
      *) echo "notify: low battery but not on battery (status: ${status:-unknown}); not powering off" ;;
    esac
    ;;
  FSD|SHUTDOWN)
    echo 1 > "$FLAG"
    ;;
esac
