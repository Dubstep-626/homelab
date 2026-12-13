# Not backed up (on purpose)

What a restore will NOT bring back, and why. Jarvis reads this file.

| What | Where | Why it's skipped | If lost |
|---|---|---|---|
| Ollama models | X570 (deus-vult) | Re-pullable, tens of GB | `ollama pull` each model again |
| jarvis-models (Whisper/Kokoro weights) | M920q volume | Re-downloadable | Re-downloaded on first start |
| Open WebUI `cache/` | M920q, open-webui-data | ~1 GB of embedding/Whisper models | Re-downloaded on demand |
| prometheus-data | M920q volume | Metrics history only | Lose graphs history; alerts keep working |
| Home Assistant recorder DB (`home-assistant_v2.db`) | M920q, homeassistant/ | Large, churns constantly | Lose HA history/logbook; config and entities are backed up |
| grafana-dashboards volume | M920q | Always empty: dashboards live in grafana.db (grafana-data) and ./grafana/provisioning (repo) | Nothing |
| NetBox Redis | M920q | Cache/queue only | Rebuilt by NetBox |
| Anonymous Docker volumes | M920q | Disposable by design | Nothing of value |
| Scrutiny history | NAS | Trend data only | Lose SMART trend graphs; live SMART still read |
| Imp `/mnt/sd` (~477G SD) | Imp (T14) | Scratch/spare storage | Anything there is gone |

Restore tests: `sudo homelab-restore-test last` on the M920q, and the
restore column in the weekly report (flags anything untested for 90+ days).
