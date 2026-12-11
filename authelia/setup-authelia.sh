#!/usr/bin/env bash
# One-time Authelia host setup on the M920q. Safe to re-run (won't overwrite).
set -euo pipefail
BASE=/opt/homelab/authelia
IMG=authelia/authelia:4.39.28

sudo install -d -m 700 "$BASE" "$BASE/data" "$BASE/secrets"

for s in jwt session storage; do
  f="$BASE/secrets/$s"
  if sudo test -s "$f"; then
    echo "keep   $f"
  else
    openssl rand -hex 64 | sudo tee "$f" >/dev/null
    sudo chmod 600 "$f"
    echo "create $f"
  fi
done

USERS="$BASE/data/users_database.yml"
if sudo test -s "$USERS"; then
  echo "keep   $USERS"
else
  read -rp "Authelia username [mitch]: " U; U=${U:-mitch}
  read -rp "Email (only used as a label): " EMAIL
  read -rsp "Password: " P1; echo
  read -rsp "Again: " P2; echo
  [[ "$P1" == "$P2" ]] || { echo "Passwords don't match"; exit 1; }
  HASH=$(docker run --rm "$IMG" authelia crypto hash generate argon2 --password "$P1" | sed -n 's/^Digest: //p')
  unset P1 P2
  [[ -n "$HASH" ]] || { echo "Hash generation failed"; exit 1; }
  sudo tee "$USERS" >/dev/null <<EOF
users:
  ${U}:
    disabled: false
    displayname: 'Mitch'
    email: '${EMAIL}'
    password: '${HASH}'
    groups:
      - admins
EOF
  sudo chmod 600 "$USERS"
  echo "create $USERS"
fi

echo
echo "Save these to KeePass (storage key is needed to restore db.sqlite3):"
echo "  sudo cat $BASE/secrets/storage"
