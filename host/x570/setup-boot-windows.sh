#!/bin/bash
# Run once on the X570 (deus-vult), in Fedora:  sudo bash setup-boot-windows.sh
# Installs the Windows one-shot helper + a sudoers rule for it, then checks GRUB.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
U=${SUDO_USER:-mdubin}
here=$(dirname "$(readlink -f "$0")")

install -o root -g root -m 0755 "$here/x570-boot-windows" /usr/local/sbin/x570-boot-windows
tmp=$(mktemp)
echo "$U ALL=(root) NOPASSWD: /usr/local/sbin/x570-boot-windows" > "$tmp"
visudo -cf "$tmp"
install -o root -g root -m 0440 "$tmp" /etc/sudoers.d/x570-boot-windows
rm -f "$tmp"
echo "installed helper + sudoers for $U"

if grep -q '^GRUB_DEFAULT=saved' /etc/default/grub; then echo "OK   GRUB_DEFAULT=saved"
else echo "FIX  set GRUB_DEFAULT=saved in /etc/default/grub, then: grub2-mkconfig -o /boot/grub2/grub.cfg"; fi
if grep -q '^GRUB_SAVEDEFAULT=true' /etc/default/grub; then echo "FIX  remove GRUB_SAVEDEFAULT=true (Windows would stick as the default)"
else echo "OK   no GRUB_SAVEDEFAULT"; fi
/usr/local/sbin/x570-boot-windows --check
