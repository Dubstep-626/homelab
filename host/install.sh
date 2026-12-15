#!/bin/bash
# install.sh - the ONE way host-level files (scripts in /usr/local/sbin, systemd units, /etc configs) get
# onto a lab host, and the drift check that proves they match the repo.
#
#   sudo host/install.sh check  [host]     compare installed files with the repo; exit 1 on any drift
#   sudo host/install.sh diff   [host]     same, with a diff for each drifted file
#   sudo host/install.sh apply  [host]     install what differs (backs up the old copy first)
#
# Which files: host/manifest/<host>.txt ("repo-path  dest  mode" per line). host defaults from hostname:
# m920q -> m920q, deus-vult -> x570, pve -> pve, a UGOS box (/volume1) -> nas.
# Source of truth:
#   run from a checkout (host/install.sh)            -> that checkout's files (apply right after a commit)
#   run as the installed copy (/usr/local/sbin/homelab-install) -> GitHub main, no checkout needed;
#     main is resolved to its commit SHA first (GitHub API), so every file comes from that one commit and a
#     fresh push is never hidden by raw.githubusercontent.com's ~5 min cache. HOMELAB_RAW=<url> overrides.
# The installed copy is what lab-agent's VERIFY_CMDS runs, so drift shows up in the weekly report.
# apply never restarts anything; it daemon-reloads / reapplies sysctl and lists units you may want to restart.
set -uo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RAW=${HOMELAB_RAW:-https://raw.githubusercontent.com/Dubstep-626/homelab/main}
BACKUP_ROOT=/var/backups/homelab-install

verb=${1:-check}; host=${2:-}
case "$verb" in check|diff|apply) ;; *) echo "usage: $0 check|diff|apply [m920q|nas|pve|x570]"; exit 2;; esac
[ "$(id -u)" = 0 ] || { echo "run with sudo (installed files are root-owned)"; exit 2; }
if [ -z "$host" ]; then
  case "$(hostname -s)" in
    m920q) host=m920q;; deus-vult) host=x570;; pve) host=pve;;
    *) [ -d /volume1 ] && host=nas || { echo "can't tell which host this is; pass it: $0 $verb <host>"; exit 2; };;
  esac
fi

here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
if [ -d "$here/../.git" ] && [ -f "$here/manifest/$host.txt" ]; then
  root=$(cd "$here/.." && pwd); from="checkout $root ($(git -C "$root" log --oneline -1 2>/dev/null | cut -c1-50))"
  fetch() { cat "$root/$1"; }
else
  root=""
  if [ -n "${HOMELAB_RAW:-}" ]; then
    from="$RAW (HOMELAB_RAW)"
  else
    api=https://api.github.com/repos/Dubstep-626/homelab/commits/main
    if command -v curl >/dev/null; then
      sha=$(curl -fsSL --max-time 10 -H 'Accept: application/vnd.github.sha' "$api" 2>/dev/null)
    else
      sha=$(wget -qO- --timeout=10 --header='Accept: application/vnd.github.sha' "$api" 2>/dev/null)
    fi
    if [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
      RAW=https://raw.githubusercontent.com/Dubstep-626/homelab/$sha
      from="GitHub main @ ${sha:0:7}"
    else
      echo "warning: couldn't resolve main to a commit (GitHub API down or rate-limited); using raw main," \
           "which can lag a fresh push by ~5 min" >&2
      from="GitHub main (unpinned)"
    fi
  fi
  fetch() {
    if command -v curl >/dev/null; then curl -fsSL --max-time 20 "$RAW/$1"
    else wget -qO- --timeout=20 "$RAW/$1"; fi
  }
fi

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
fetch "host/manifest/$host.txt" > "$tmp/manifest" || { echo "error: can't read host/manifest/$host.txt from $from"; exit 3; }

n=0; bad=0; todo=()
while read -r src dest mode _; do
  case "$src" in ''|'#'*) continue;; esac
  n=$((n + 1))
  f="$tmp/f$n"
  if ! fetch "$src" > "$f"; then echo "ERROR    $src (not in $from)"; bad=$((bad + 1)); continue; fi
  if [ ! -e "$dest" ]; then
    echo "MISSING  $dest"; bad=$((bad + 1)); todo+=("$f|$dest|$mode"); continue
  fi
  why=""
  cmp -s "$f" "$dest" || why="content"
  have=$(stat -Lc %a "$dest"); [ "$((8#$have))" = "$((8#$mode))" ] || why="${why:+$why, }mode $have (want ${mode#0})"
  if [ -n "$why" ]; then
    echo "DRIFT    $dest ($why)"; bad=$((bad + 1)); todo+=("$f|$dest|$mode")
    [ "$verb" = diff ] && diff -u --label "installed $dest" --label "repo $src" "$dest" "$f" | sed 's/^/    /'
  fi
done < "$tmp/manifest"

if [ "$bad" -eq 0 ]; then echo "ok: $n files on $host match $from"; exit 0; fi
echo "$bad of $n files on $host differ from $from"
[ "$verb" = apply ] || exit 1

ts=$(date +%Y%m%d-%H%M%S); reload=0; sysctl=0; units=()
for t in "${todo[@]}"; do
  IFS='|' read -r f dest mode <<<"$t"
  [ -n "$f" ] && [ -s "$f" ] || { echo "skip $dest (nothing fetched)"; continue; }
  if [ -e "$dest" ]; then install -D -m 0644 "$dest" "$BACKUP_ROOT/$ts$dest"; fi
  install -D -o root -g root -m "$mode" "$f" "$dest" && echo "installed $dest"
  case "$dest" in
    /etc/systemd/system/*) reload=1; u=${dest#/etc/systemd/system/}; u=${u%%/*}; units+=("${u%.d}");;
    /etc/sysctl.d/*) sysctl=1;;
  esac
done
[ "$reload" = 1 ] && systemctl daemon-reload && echo "systemd: daemon-reload done"
[ "$sysctl" = 1 ] && sysctl --system >/dev/null && echo "sysctl: reapplied"
[ -d "$BACKUP_ROOT/$ts" ] && echo "old copies: $BACKUP_ROOT/$ts"
[ "${#units[@]}" -gt 0 ] && echo "changed units (restart by hand if needed): ${units[*]}"
echo "Scripts called by those units take effect on their next run."
