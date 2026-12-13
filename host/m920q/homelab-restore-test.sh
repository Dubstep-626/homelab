#!/bin/bash
# homelab-restore-test - prove the M920q backups on the NAS actually restore.
# Pulls each archive from the NAS drop folder (the copy we'd really restore
# from) into a scratch dir, restores it, checks it, and appends one JSON line
# per flow to $LOG. The weekly report reads $LOG for its restore-test column.
#
#   homelab-restore-test                     test every M920q flow
#   homelab-restore-test FLOW...             test only these flows
#   homelab-restore-test record FLOW ok|fail "how" [YYYY-MM-DD]
#                                            log a manual test (remote flows)
#   homelab-restore-test last                last result per flow, flags >90 days
#
# Flows: netbox-db stack ha <volume archives> ; manual: rclone-gdrive
#        di-backup x570-backup pve-config
set -uo pipefail

NAS=Havok@192.168.0.172
SRC=/volume1/docker/m920q-backup
KEY=/root/.ssh/id_ed25519_nas
LOG=/var/lib/homelab-restore/restore-tests.jsonl
NETBOX_DB=netbox-postgres-1
PG=restore-test-pg
MAX_DAYS=90

VOL_FLOWS="uptime-kuma-data grafana-data scrypted-data
  fail2ban-config n8n-data jarvis-bot-data sentinel-data open-webui-data
  netbox_netbox-media-files netbox_netbox-scripts-files netbox_netbox-reports-files"
AUTO_FLOWS=$(echo netbox-db stack ha $VOL_FLOWS)  # one line, single spaces
MANUAL_FLOWS="rclone-gdrive di-backup x570-backup pve-config"

mkdir -p "$(dirname "$LOG")"

record() { # flow result method detail [date]
  python3 - "$@" >>"$LOG" <<'PY'
import json, sys, time, datetime
a = sys.argv[1:] + ["", "", ""]
flow, result, method, detail, day = a[0], a[1], a[2], a[3], a[4]
if day:
    dt = datetime.datetime.strptime(day, "%Y-%m-%d").replace(hour=12).astimezone()
else:
    dt = datetime.datetime.now().astimezone()
print(json.dumps({"flow": flow, "result": result, "method": method, "detail": detail,
                  "date": dt.isoformat(timespec="seconds"), "epoch": int(dt.timestamp())}))
PY
}

last() {
  python3 - "$LOG" "$MAX_DAYS" $AUTO_FLOWS $MANUAL_FLOWS <<'PY'
import json, sys, time
log, maxd, flows = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
ok, tried = {}, {}
try:
    for line in open(log):
        try: r = json.loads(line)
        except ValueError: continue
        tried[r["flow"]] = r
        if r["result"] == "ok": ok[r["flow"]] = r
except FileNotFoundError:
    pass
now = time.time()
for f in flows:
    r = ok.get(f)
    if not r:
        print(f"⚠️  {f:30} never restore-tested")
        continue
    d = int((now - r["epoch"]) // 86400)
    flag = "⚠️ " if d > maxd else "✅"
    extra = "  (last try FAILED)" if tried[f]["result"] != "ok" else ""
    print(f"{flag} {f:30} {r['date'][:10]} ({d}d) {r['detail'][:60]}{extra}")
PY
}

[ "${1:-}" = record ] && { shift; [ $# -ge 3 ] || { echo "usage: record FLOW ok|fail HOW [YYYY-MM-DD]" >&2; exit 2; }
  record "$1" "$2" "manual" "$3" "${4:-}"; echo "recorded $1 $2"; exit 0; }
[ "${1:-}" = last ] && { last; exit 0; }

[ "$(id -u)" = 0 ] || { echo "run as root (needs $KEY)" >&2; exit 2; }
exec 9>/run/homelab-restore-test.lock
flock -n 9 || { echo "another restore test is running" >&2; exit 1; }

WORK=$(mktemp -d /var/tmp/restore-test.XXXXXX)
cleanup() { docker rm -f "$PG" >/dev/null 2>&1; rm -rf "$WORK"; }
trap cleanup EXIT

fetch() { # file -> $WORK/file
  [ -s "$WORK/$1" ] && return 0
  scp -O -q -i "$KEY" "$NAS:$SRC/$1" "$WORK/$1" 2>/dev/null && [ -s "$WORK/$1" ] && return 0
  # NAS force_command fallback: ssh cat
  ssh -i "$KEY" -o BatchMode=yes "$NAS" "cat $SRC/$1" >"$WORK/$1" 2>/dev/null && [ -s "$WORK/$1" ] \
    || { echo "could not fetch $1 from NAS"; return 1; }
}

check_tree() { # dir: every SQLite DB passes integrity_check, every .json parses
  python3 - "$1" <<'PY'
import os, sys, json, sqlite3
root = sys.argv[1]; n = dbs = js = 0; bad = []
for d, dirs, fs in os.walk(root):
    dirs[:] = [x for x in dirs if x not in ("node_modules", ".git", ".config-db")]
    for f in fs:
        p = os.path.join(d, f); rel = os.path.relpath(p, root)
        if os.path.islink(p) or not os.path.isfile(p): continue
        n += 1
        try:
            with open(p, "rb") as h: head = h.read(16)
        except OSError as e:
            bad.append(f"{rel}: {e}"); continue
        if head == b"SQLite format 3\x00":
            dbs += 1
            try:
                c = sqlite3.connect(p)  # scratch copy, read-write is fine (WAL replay)
                res = c.execute("PRAGMA integrity_check").fetchone()[0]; c.close()
                if res != "ok": bad.append(f"{rel}: {res[:80]}")
            except Exception as e:
                bad.append(f"{rel}: {e}")
        elif f.endswith(".json") and os.path.getsize(p) < 50_000_000:
            js += 1
            try:
                with open(p, encoding="utf-8") as h: json.load(h)
            except Exception as e:
                bad.append(f"{rel}: bad json ({e.__class__.__name__})")
msg = f"{n} files, {dbs} sqlite ok, {js} json ok"
if bad: msg += f"; FAIL {len(bad)}: " + "; ".join(bad[:3])
if n == 0: msg += "; FAIL: archive empty"
print(msg)
sys.exit(1 if bad or n == 0 else 0)
PY
}

test_volume() { # flow = archive name without .tar.gz
  local f=$1 dir="$WORK/vol-$1"
  fetch "$f.tar.gz" || return 1
  mkdir -p "$dir"
  tar xzf "$WORK/$f.tar.gz" -C "$dir" 2>/dev/null || { echo "tar extract failed"; return 1; }
  check_tree "$dir"
}

test_netbox_db() {
  local img user live got tables errs
  fetch netbox-postgres.sql.gz || return 1
  gzip -t "$WORK/netbox-postgres.sql.gz" || { echo "gzip corrupt"; return 1; }
  img=$(docker inspect -f '{{.Config.Image}}' "$NETBOX_DB" 2>/dev/null) || { echo "no $NETBOX_DB to copy image from"; return 1; }
  user=$(docker exec "$NETBOX_DB" printenv POSTGRES_USER)
  docker rm -f "$PG" >/dev/null 2>&1
  docker run -d --name "$PG" --network none -e POSTGRES_USER="$user" \
    -e POSTGRES_PASSWORD=restoretest -e POSTGRES_DB=restoretest "$img" >/dev/null \
    || { echo "scratch postgres failed to start"; return 1; }
  # initdb restarts the server once; require two good probes 5 s apart
  local i ready=0
  for i in $(seq 40); do
    if docker exec "$PG" psql -U "$user" -d restoretest -tAc 'select 1' >/dev/null 2>&1; then
      ready=$((ready + 1)); [ $ready -ge 2 ] && break; sleep 5
    else ready=0; sleep 2; fi
  done
  [ $ready -ge 2 ] || { echo "scratch postgres never became ready"; return 1; }
  errs=$(gunzip -c "$WORK/netbox-postgres.sql.gz" \
    | docker exec -i "$PG" psql -q -U "$user" -d restoretest 2>&1 >/dev/null | grep -c '^ERROR\|ERROR:')
  tables=$(docker exec "$PG" psql -U "$user" -d restoretest -tAc \
    "select count(*) from information_schema.tables where table_schema='public'")
  got=$(docker exec "$PG" psql -U "$user" -d restoretest -tAc "select count(*) from dcim_device" 2>/dev/null)
  live=$(docker exec "$NETBOX_DB" sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select count(*) from dcim_device"' 2>/dev/null)
  echo "$tables tables, dcim_device $got (live $live), $errs psql errors"
  [ "${errs:-1}" = 0 ] && [ "${tables:-0}" -gt 50 ] && [ -n "$got" ] && [ "$got" -gt 0 ]
}

extract_stack() { # tests run in $( ) subshells, so remember via a marker file
  [ -f "$WORK/stack.extracted" ] && return 0
  fetch stack.tar.gz || return 1
  mkdir -p "$WORK/stack"
  tar xzf "$WORK/stack.tar.gz" -C "$WORK/stack" 2>/dev/null || { echo "tar extract failed"; return 1; }
  touch "$WORK/stack.extracted"
}

test_stack() {
  extract_stack || return 1
  local p miss=""
  for p in homelab-bundle/docker-compose.m920q.yml homelab-bundle/docker-compose.m920q.override.yml \
           netbox homeassistant/configuration.yaml matter-server zwave-js-ui authelia; do
    [ -e "$WORK/stack/$p" ] || miss="$miss $p"
  done
  [ -z "$miss" ] || { echo "missing:$miss"; return 1; }
  check_tree "$WORK/stack"
}

test_ha() {
  extract_stack || return 1
  local img out
  img=$(docker ps --format '{{.Image}}' | grep -m1 -E '(^|/)home-?assistant/home-assistant(:|$)') || { echo "no running HA image"; return 1; }
  out=$(timeout 600 docker run --rm --entrypoint python -v "$WORK/stack/homeassistant":/config "$img" \
          -m homeassistant --script check_config -c /config 2>&1)
  local rc=$?
  if [ $rc = 0 ]; then echo "check_config passed on restored copy"
  else echo "check_config rc=$rc: $(printf '%s' "$out" | grep -v '^[[:space:]]*$' | tail -n 3 | tr '\n' ' ' | cut -c1-200)"; return 1; fi
}

run_flow() {
  local f=$1 method detail rc
  case " $AUTO_FLOWS " in *" $f "*) ;; *) echo "unknown flow $f (manual flows: use 'record')" >&2; return 2;; esac
  case $f in
    netbox-db) method="pg_dump restored into scratch postgres"; detail=$(test_netbox_db 2>&1 | tail -n1) ;;
    stack)     method="extract + key files + sqlite/json checks"; detail=$(test_stack 2>&1 | tail -n1) ;;
    ha)        method="check_config on restored config"; detail=$(test_ha 2>&1 | tail -n1) ;;
    *)         method="extract + sqlite/json checks"; detail=$(test_volume "$f" 2>&1 | tail -n1) ;;
  esac
  rc=$?
  if [ $rc = 0 ]; then record "$f" ok "$method" "$detail"; printf '✅ %-30s %s\n' "$f" "$detail"
  else record "$f" fail "$method" "$detail"; printf '❌ %-30s %s\n' "$f" "$detail"; fi
  return $rc
}

flows=${*:-$AUTO_FLOWS}
fails=0
for f in $flows; do run_flow "$f" || fails=$((fails + 1)); done
echo "restore test done: $fails failed"
[ $fails = 0 ]
