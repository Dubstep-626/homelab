# Alerts

Prometheus evaluates `prometheus/rules/lab.yml`; Alertmanager (`alertmanager/alertmanager.yml`) posts
firing and resolved alerts to the Jarvis Discord channel, grouped by alert + host, reminding every 12 h.
Firing alerts: https://alerts.lab.mitchthedubs.com

The T430 and X570 are on-demand, so only the M920q and NAS get "host down" alerts; disk, RAM and
temperature rules apply to every host while it is up. Failed systemd units are left to the weekly
report's Host health section.

## Webhook file (not in git)
Alertmanager runs as `nobody` (65534), so the file must be readable by that user:
```bash
cd /opt/homelab/homelab-bundle
grep ^JARVIS_WEBHOOK_URL= .env | cut -d= -f2- | tr -d '"' | sudo tee alertmanager/discord-webhook >/dev/null
sudo chown 65534:65534 alertmanager/discord-webhook && sudo chmod 400 alertmanager/discord-webhook
```

## Changing rules
Edit on the laptop, push, then on the M920q validate before deploying:
```bash
git pull -q --ff-only
docker run --rm -v $PWD/prometheus:/etc/prometheus --entrypoint promtool prom/prometheus check config /etc/prometheus/prometheus.yml
./deploy.sh prometheus     # rules are read at start; or: curl -X POST localhost:9090/-/reload (if --web.enable-lifecycle)
```

## Test
```bash
docker exec alertmanager amtool alert add TestAlert severity=info host=m920q \
  --annotation=summary="Test alert - ignore" --end="$(date -u -d '+2 min' +%Y-%m-%dT%H:%M:%SZ)" \
  --alertmanager.url=http://localhost:9093
```
Silence something noisy (e.g. during maintenance) from the alerts page, or
`amtool silence add alertname=DiskAlmostFull host=nas --duration=24h --comment=... --alertmanager.url=http://localhost:9093`.
