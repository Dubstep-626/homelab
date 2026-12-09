#!/bin/bash
# homelab-push.sh - push the M920q's commits to GitHub. The M920q is the ONLY place commits are made;
# Imp and the NAS just pull from GitHub. Run by the post-commit hook (right after every commit) and by
# homelab-push.timer (every 15 min, catches pushes that failed while GitHub or the network was down).
# Auth: a write-access deploy key scoped to this one repo (~havok/.ssh/homelab_deploy, Host github-homelab).
# Runs straight from the checkout, so there is no installed copy to drift.
# Fails (unit shows failed -> weekly report flags it) when the push fails or GitHub has commits the M920q
# lacks, which means someone committed elsewhere; that needs a human, never a force push.
set -uo pipefail
cd "$(dirname "$(readlink -f "$0")")/../.."

branch=$(git symbolic-ref --short HEAD 2>/dev/null || echo detached)
[ "$branch" = main ] || { echo "on '$branch', not main; not pushing"; exit 1; }
git fetch -q origin main || { echo "fetch from GitHub failed"; exit 1; }
behind=$(git rev-list --count HEAD..origin/main)
ahead=$(git rev-list --count origin/main..HEAD)
if [ "$behind" -gt 0 ]; then
  echo "GitHub has $behind commit(s) the M920q doesn't (committed somewhere else). Not pushing."
  echo "Fix by hand: git pull --rebase origin main, check, then rerun this."
  exit 1
fi
[ "$ahead" -eq 0 ] && exit 0
git push -q origin HEAD:main || { echo "push failed; the timer retries"; exit 1; }
echo "pushed $ahead commit(s), now at $(git log --oneline -1)"
