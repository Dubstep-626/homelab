#!/usr/bin/env bash
# lab-map/publish.sh — build the page and push it to the GitHub Pages site repo.
# Config: /etc/lab-map.env (not in git). See publish.env.example.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${LAB_MAP_ENV:-/etc/lab-map.env}"
# shellcheck disable=SC1090
[[ -r "$ENV_FILE" ]] && source "$ENV_FILE"

: "${SITE_REPO:?set SITE_REPO in $ENV_FILE}"
SITE_BRANCH="${SITE_BRANCH:-main}"
SITE_PATH="${SITE_PATH:-lab}"
SITE_KEY="${SITE_KEY:-$HOME/.ssh/site_deploy}"
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/lab-map"
CLONE="$STATE/site"
export GIT_SSH_COMMAND="ssh -i $SITE_KEY -o IdentitiesOnly=yes -o BatchMode=yes"

mkdir -p "$STATE"
python3 "$HERE/build.py" --out "$STATE/index.html" --dump-live "$STATE/live.json"

if [[ ! -d "$CLONE/.git" ]]; then
  git clone --depth 1 --branch "$SITE_BRANCH" "$SITE_REPO" "$CLONE"
fi
git -C "$CLONE" fetch --depth 1 origin "$SITE_BRANCH"
git -C "$CLONE" reset --hard "origin/$SITE_BRANCH"   # this clone is ours alone; never edit it by hand

mkdir -p "$CLONE/$SITE_PATH"

# Ignore a change that is only the timestamp line (commit-triggered runs would otherwise spam the site repo)
strip() { grep -v 'class="gen"' "$1" 2>/dev/null || true; }
OLD="$CLONE/$SITE_PATH/index.html"
if [[ -f "$OLD" ]] && diff -q <(strip "$OLD") <(strip "$STATE/index.html") >/dev/null; then
  echo "lab-map: no change (timestamp only)"
  [[ -n "${KUMA_PUSH_URL:-}" ]] && curl -fsS -m 10 "$KUMA_PUSH_URL?status=up&msg=unchanged" >/dev/null || true
  exit 0
fi
cp "$STATE/index.html" "$OLD"

git -C "$CLONE" add "$SITE_PATH/index.html"
if git -C "$CLONE" diff --cached --quiet; then
  echo "lab-map: no change"
else
  git -C "$CLONE" -c user.name="lab-map" -c user.email="lab-map@users.noreply.github.com" \
    commit -q -m "lab: weekly state of the lab ($(date +%F))"
  git -C "$CLONE" push -q origin "HEAD:$SITE_BRANCH"
  echo "lab-map: published to $SITE_PATH/"
fi

# Optional Uptime Kuma push monitor so a missed week shows up as down
if [[ -n "${KUMA_PUSH_URL:-}" ]]; then
  curl -fsS -m 10 "$KUMA_PUSH_URL?status=up&msg=published" >/dev/null || true
fi
