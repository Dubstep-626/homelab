cd /opt/homelab/homelab-bundle && cp lab-report/report.py /tmp/report.py.bak && python3 - <<'PY'
import pathlib, re
p = pathlib.Path("lab-report/report.py")
s = p.read_text()
assert "def restore_lines" not in s, "already patched"
helper = '''
# restore tests: written by homelab-restore-test on the M920q, mounted read-only
RESTORE_LOG = "/restore/restore-tests.jsonl"
RESTORE_MAX_DAYS = 90
RESTORE_FLOWS = ("netbox-db stack ha uptime-kuma-data grafana-data grafana-dashboards "
                 "scrypted-data fail2ban-config n8n-data jarvis-bot-data sentinel-data "
                 "open-webui-data netbox_netbox-media-files netbox_netbox-scripts-files "
                 "netbox_netbox-reports-files rclone-gdrive di-backup x570-backup pve-config").split()


def restore_lines(attn):
    """One summary line + a line per flow that is untested, stale (>90 d) or last failed."""
    import json
    ok, last = {}, {}
    try:
        with open(RESTORE_LOG) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                last[r["flow"]] = r
                if r.get("result") == "ok":
                    ok[r["flow"]] = r
    except OSError as e:
        attn.append(f"restore-test log unreadable ({e.__class__.__name__})")
        return [f"⚠ restore-test log unreadable: {RESTORE_LOG}"]
    now, out, bad = time.time(), [], []
    for f in RESTORE_FLOWS:
        r = ok.get(f)
        failed = f in last and last[f].get("result") != "ok"
        if not r:
            bad.append(f"⚠ {f}: never restore-tested" + (" (last try FAILED)" if failed else ""))
            continue
        days = int((now - r["epoch"]) // 86400)
        if failed:
            bad.append(f"❌ {f}: last try failed ({last[f].get('detail', '')[:80]}); last good {days}d ago")
        elif days > RESTORE_MAX_DAYS:
            bad.append(f"⚠ {f}: last restore test {days}d ago")
    good = len(RESTORE_FLOWS) - len(bad)
    out.append(f"{'✅' if not bad else '⚠'} {good}/{len(RESTORE_FLOWS)} flows restore-tested "
               f"within {RESTORE_MAX_DAYS} days")
    out += bad
    if bad:
        attn.append(f"restore tests: {len(bad)} flow(s) untested 90+ days or failing")
    return out
'''
m = re.search(r'^BACKUP_MAX_AGE = .*\n', s, re.M)
assert m, "BACKUP_MAX_AGE line not found"
s = s[:m.end()] + helper + s[m.end():]
anchor = re.search(r'^( *)L\("\\n\*\*Host health\*\*', s, re.M)
assert anchor, "Host health section not found"
ind = anchor.group(1)
block = (f'{ind}L("\\n**Restore tests**  (last good restore per flow; details: sudo homelab-restore-test last)")\n'
         f'{ind}for line in restore_lines(attn):\n{ind}    L(line)\n\n')
s = s[:anchor.start()] + block + s[anchor.start():]
p.write_text(s)
print("report patched")
PY
python3 -m py_compile lab-report/report.py && echo "compiles OK" && diff -u /tmp/report.py.bak lab-report/report.py | grep '^[+-]' | grep -v '^+++\|^---' | tail -8
