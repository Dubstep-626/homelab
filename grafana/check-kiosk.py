#!/usr/bin/env python3
"""Run every query on the kiosk dashboards against the live Prometheus and say which return nothing.

On the M920q:  grafana/check-kiosk.py      (no arguments; goes through `docker compose exec prometheus`)
"no data" is normal for a box that's off, and for "Firing now" when nothing is.
"""
import json, pathlib, subprocess, sys

here = pathlib.Path(__file__).resolve().parent
bad = 0
for f in sorted((here / "provisioning/dashboards/kiosk").glob("*.json")):
    d = json.loads(f.read_text())
    print(f"\n{d['title']}")
    for p in d["panels"]:
        for t in p.get("targets", []):
            r = subprocess.run(["docker", "compose", "exec", "-T", "prometheus", "promtool", "query", "instant",
                                "http://localhost:9090", t["expr"]], cwd=here.parent, capture_output=True, text=True)
            label = p["title"] or t["legendFormat"]
            lines = [x for x in r.stdout.splitlines() if x.strip()]
            if r.returncode:
                bad += 1
                print(f"  ERROR    {label}: {r.stderr.strip().splitlines()[-1]}")
            elif not lines:
                print(f"  no data  {label}")
            else:
                print(f"  ok       {label}: {len(lines)} series, e.g. {lines[0].split(' @[')[0][-90:]}")
sys.exit(1 if bad else 0)
