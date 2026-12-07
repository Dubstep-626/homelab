#!/usr/bin/env bash
# X570 (deus-vult, Fedora) - remote power + metrics. Run as the login user.
set -euo pipefail
# Tailscale SSH: control-api's poweroff authenticates by tailnet identity (no keys)
sudo tailscale set --ssh
# Allow exactly one passwordless command for remote shutdown
echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff" | sudo tee /etc/sudoers.d/remote-poweroff >/dev/null
sudo chmod 440 /etc/sudoers.d/remote-poweroff
sudo visudo -c
# node-exporter (no Fedora package) - container, same as the M920q
sudo systemctl enable --now docker
sudo mkdir -p /var/lib/node_exporter/textfile   # liquidctl-textfile (H115i) writes here
sudo docker run -d --name node-exporter --restart unless-stopped \
  --net host --pid host -v /:/host:ro,rslave \
  prom/node-exporter:latest --path.rootfs=/host \
  --collector.textfile.directory=/host/var/lib/node_exporter/textfile
sleep 3
curl -s localhost:9100/metrics | grep -q node_boot_time_seconds && echo "node-exporter OK on :9100"
echo "X570_TS_IP=$(tailscale ip -4)"
# H115i AIO metrics: liquidctl (no Fedora 45 package) -> node-exporter textfile collector -> Prometheus/weekly report
HERE="$(cd "$(dirname "$0")" && pwd)"
sudo dnf install -y pipx python3-devel libusb1
sudo pipx install --global liquidctl
sudo install -m 755 "$HERE/files/usr/local/sbin/liquidctl-textfile" /usr/local/sbin/
sudo install -m 644 "$HERE"/files/etc/systemd/system/liquidctl-textfile.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now liquidctl-textfile.timer
