"""lab-report - weekly full lab status report, with approve-gated updates.

n8n (workflow "Lab - Weekly Report", Sunday 9 AM, after the 4 AM offsite
backup) calls POST /run. One run:

  1. Lab Up the on-demand tier through control-api, remembering what was off.
     Skipped for the X570 while gaming mode is on.
  2. Collect, all in parallel:
       hosts       Prometheus: CPU (now + 7 d avg), RAM (now + 7 d peak), disk, temps, uptime
       targets     Prometheus `up == 0`
       drives      Scrutiny (NAS SMART) + iDRAC Redfish storage (PERC controller, array, disks)
       UPS         NUT exporter: status, charge, load, runtime, on-battery events this week
       miner       Avalon Nano 3S via miner-exporter: hashrate, temps, power, rejects, share of the week reachable
       backups     systemd results of the backup units (via lab-agent)
       containers  Docker socket proxies on the M920q + NAS: stopped / unhealthy
       network     AdGuard primary + secondary, sentinel lockdown + last scan, Tailscale devices
       updates     lab-agent `check` on every host: apt/dnf packages + stale container images
  3. Put each on-demand box back the way it was (Lab Down, or just the one box).
  4. Post the report to Discord and return it as JSON. n8n asks Approve/Deny if
     there are updates and calls POST /apply on Approve.

A background loop asks for approval (n8n "Jarvis - Actions") to shut the T430/X570 down once one has
been idle for IDLE_HOURS: up the whole window, CPU never above IDLE_CPU_MAX, no running Proxmox
guests (T430), gaming mode off (X570). Re-asks IDLE_HOURS after a Deny.

POST /apply runs in the background: powers up only what needs it, updates one
host at a time (nas -> pve -> deus-vult). After each host: lab-agent's own
verify (containers back + healthy, no crash loops, no new failed units, host
checks) plus node-exporter up in Prometheus; any failure stops the run. Then an
after-check (containers, web UIs/APIs, DNS through both AdGuards, UPS) gates the
M920q, which runs last as a detached systemd unit (its update may restart this
container) and posts its own verified result. If a reboot is pending and every check
passed, the M920q reboots itself (REBOOT_IF_REQUIRED=yes in its lab-agent.conf) and
its boot check posts when it is back. A flag in /data triggers the final after-check
~10 min later, surviving that restart/reboot. Nothing else is ever rebooted.

Routes:  GET /health   GET /last (last report JSON)
         POST /run[?lab=0&post=0]  POST /apply   (both: Authorization: Bearer CONTROL_API_TOKEN)
"""
import asyncio
import datetime
import json
import logging
import os
import pathlib
import time
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("lab-report")

E = os.getenv
TZ = ZoneInfo(E("TZ", "America/Chicago"))
DATA = pathlib.Path(E("DATA_DIR", "/data"))
TOKEN = E("CONTROL_API_TOKEN", "")
WEBHOOK = E("DISCORD_WEBHOOK_URL", "")
CONTROL = E("CONTROL_API_URL", "http://control-api:5000").rstrip("/")
PROM = E("PROMETHEUS_URL", "http://prometheus:9090").rstrip("/")
SCRUTINY = E("SCRUTINY_URL", "http://192.168.0.172:8082").rstrip("/")
SENTINEL = E("SENTINEL_URL", "http://jarvis-sentinel:8000").rstrip("/")
IDRAC = E("IDRAC_HOST", "").rstrip("/")
IDRAC_AUTH = aiohttp.BasicAuth(E("IDRAC_RO_USER", ""), E("IDRAC_RO_PASS", ""))
IDRAC_SYS = E("IDRAC_SYSTEM_ID", "System.Embedded.1")
AG_AUTH = aiohttp.BasicAuth(E("ADGUARD_USER", ""), E("ADGUARD_PASS", ""))
AG = [("primary", E("ADGUARD_PRIMARY_URL", "http://adguard:80")),
      ("secondary", E("ADGUARD_SECONDARY_URL", "http://192.168.0.172:8086"))]
TS_ID, TS_SECRET = E("TS_OAUTH_CLIENT_ID", ""), E("TS_OAUTH_CLIENT_SECRET", "")
TS_API = "https://api.tailscale.com/api/v2"


def pairs(s):  # "a=x b=y" -> {"a": "x", "b": "y"}
    return dict(p.split("=", 1) for p in s.split() if "=" in p)


DOCKER = pairs(E("DOCKER_ENDPOINTS", "m920q=http://docker-proxy:2375 nas=http://192.168.0.172:2375"))
CONTAINER_IGNORE = set(E("CONTAINER_IGNORE", "kuma-seed").split())
# host -> user@ip for lab-agent; order here is the apply order (m920q is always forced last)
AGENTS = pairs(E("AGENTS", "nas=labreport@192.168.0.172 pve=root@192.168.0.10 "
                           "deus-vult=mdubin@192.168.0.24 m920q=havok@192.168.0.91"))
ON_DEMAND = {"pve": "t430", "deus-vult": "x570"}   # agent host -> control-api box
TS_IGNORE = set(E("TS_IGNORE", "").split())        # tailnet devices allowed to be offline (e.g. laptops)
SETTLE = int(E("SCRAPE_SETTLE", "90"))             # s after Lab Up before reading Prometheus
DISK_WARN, RAM_WARN, TEMP_WARN = (float(E("DISK_WARN", "85")), float(E("RAM_WARN", "90")),
                                  float(E("TEMP_WARN", "80")))
AIO_PUMP_MIN, AIO_LIQUID_MAX = float(E("AIO_PUMP_MIN", "1000")), float(E("AIO_LIQUID_MAX", "45"))
PROBES = pairs(E("PROBES", "netbox=http://netbox:8080/login/ n8n=http://n8n:5678/healthz homepage=http://homepage:3000/ "
                           "grafana=http://grafana:3000/api/health prometheus=http://prometheus:9090/-/ready "
                           "kuma=http://uptime-kuma:3001/ control-api=http://control-api:5000/x570/status "
                           "open-webui=http://open-webui:8080/health"))
DNS_SERVERS = pairs(E("DNS_SERVERS", "adguard-primary=192.168.0.91 adguard-secondary=100.94.25.77"))
PROM_HOST = {"pve": "t430", "deus-vult": "x570"}   # agent host -> Prometheus host label (others match)
POSTCHECK_DELAY = int(E("POSTCHECK_DELAY", "600"))
# Idle auto-shutdown: ask (Discord Approve/Deny via n8n "Jarvis - Actions") to shut an on-demand box
# down after it has done nothing for IDLE_HOURS. Asks again IDLE_HOURS after a Deny if still idle.
IDLE_SHUTDOWN = E("IDLE_SHUTDOWN", "1") == "1"
IDLE_HOURS = float(E("IDLE_HOURS", "2"))
IDLE_CPU_MAX = float(E("IDLE_CPU_MAX", "15"))      # % busy, worst 5-min average over the window
JARVIS = E("JARVIS_BOT_URL", "http://jarvis-bot:8099").rstrip("/")
ACTION_HOOK = E("N8N_ACTION_WEBHOOK", "http://n8n:5678/webhook/jarvis-action")  # s after the detached M920q update before the after-check
BACKUP_MAX_AGE = {"m920q-backup.service": 26 * 3600, "homelab-backup.service": 8 * 86400}

# restore tests: written by homelab-restore-test on the M920q, mounted read-only
RESTORE_LOG = "/restore/restore-tests.jsonl"
RESTORE_MAX_DAYS = 90
RESTORE_FLOWS = ("netbox-db stack ha uptime-kuma-data grafana-data "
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

session: aiohttp.ClientSession | None = None
busy = asyncio.Lock()
BG: set = set()


def T(s):
    return aiohttp.ClientTimeout(total=s)


def now():
    return datetime.datetime.now(TZ)


def ago(epoch):
    if not epoch:
        return "never"
    s = time.time() - epoch
    return f"{s / 3600:.0f} h ago" if s < 172800 else f"{s / 86400:.1f} d ago"


async def get_json(url, **kw):
    async with session.get(url, timeout=kw.pop("timeout", T(20)), ssl=False, **kw) as r:
        if r.status >= 400:
            raise RuntimeError(f"HTTP {r.status} from {url.split('?')[0]}")
        return await r.json(content_type=None)


async def post_json(url, body=None, auth=False, timeout=60):
    h = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
    async with session.post(url, json=body or {}, headers=h, timeout=T(timeout), ssl=False) as r:
        txt = await r.text()
        try:
            return r.status, json.loads(txt)
        except ValueError:
            return r.status, {"text": txt[:300]}


async def discord(text):
    if not WEBHOOK:
        return
    chunks, cur = [], ""
    for line in text.split("\n"):           # split on lines so code/format never breaks mid-line
        if len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for c in filter(str.strip, chunks):
        for _ in range(5):
            try:
                async with session.post(WEBHOOK, json={"username": "Lab Report", "content": c}, timeout=T(15)) as r:
                    if r.status == 429:
                        await asyncio.sleep(float((await r.json()).get("retry_after", 2)) + 0.5)
                        continue
                    break
            except Exception as e:
                log.warning("discord post failed: %s", e)
                await asyncio.sleep(2)


# ---------------------------------------------------------------- power (control-api)
async def lab_status_json(tries=5, wait=10):
    """control-api /lab/status, retried: a slow iDRAC mid-POST shouldn't kill a run."""
    import asyncio as _aio, logging as _lg
    for i in range(tries):
        try:
            return await get_json(f"{CONTROL}/lab/status", timeout=T(60))
        except Exception as e:
            if i == tries - 1:
                raise
            _lg.getLogger("lab-report").warning(
                "lab/status try %d/%d failed: %s", i + 1, tries, e)
            await _aio.sleep(wait)


async def power():
    s = await lab_status_json()
    try:
        gaming = (await get_json(f"{CONTROL}/x570/gaming/status")).get("gaming", False)
    except Exception:
        gaming = False
    return {"t430": s.get("t430") == "On", "x570": s.get("x570") == "Up",
            "running": bool((s.get("run") or {}).get("running")), "gaming": gaming}


async def wait_lab_idle(limit=1500):
    end = time.time() + limit
    while time.time() < end:
        if not (await power())["running"]:
            return True
        await asyncio.sleep(10)
    return False


async def lab(action):
    """POST /lab/up|down, retrying while another run holds the lock; wait for it to finish."""
    for _ in range(30):
        code, body = await post_json(f"{CONTROL}/lab/{action}?by=lab-report", auth=(action == "down"))
        if code == 202:
            break
        if code == 409:                    # e.g. the daily briefing or Jarvis is mid-run
            await wait_lab_idle(600)
            continue
        raise RuntimeError(f"Lab {action}: HTTP {code} {body}")
    await asyncio.sleep(3)
    await wait_lab_idle()
    st = await lab_status_json()
    return (st.get("run") or {}).get("result", "?")


async def bring_up(want_t430, want_x570, notes):
    """Power on what is wanted and off; returns the prior state for restore()."""
    prior = await power()
    if prior["gaming"]:
        want_x570 = False
        notes.append("X570 in gaming mode: left alone, not checked")
    if (want_t430 and not prior["t430"]) or (want_x570 and not prior["x570"]):
        if not want_x570 and not prior["x570"]:
            # T430 only: Lab Up would also wake the X570, so power the T430 alone
            await post_json(f"{CONTROL}/api/idrac/power", {"action": "On"}, timeout=60)
            end = time.time() + 900
            while time.time() < end and not await pve_api_up():
                await asyncio.sleep(10)
            notes.append("T430 powered on for the check")
        else:
            res = await lab("up")
            notes.append(f"Lab Up: {res}")
    return prior


async def pve_api_up():
    try:
        st = await get_json(f"{CONTROL}/api/status", timeout=T(60))
        return bool(st.get("proxmox"))
    except Exception:
        return False


async def restore(prior, notes):
    cur = await power()
    t_off, x_off = prior["t430"] is False and cur["t430"], prior["x570"] is False and cur["x570"] and not prior["gaming"]
    if t_off and x_off:
        notes.append(f"Lab Down: {await lab('down')}")
        return
    if x_off:
        await session.post(f"{CONTROL}/x570/shutdown", timeout=T(40))
        notes.append("X570 shut down again")
    if t_off:
        # T430 alone: Proxmox shuts its guests down on an ACPI shutdown (pve-guests.service)
        await post_json(f"{CONTROL}/api/idrac/power", {"action": "GracefulShutdown"}, timeout=60)
        notes.append("T430 sent GracefulShutdown")


# ---------------------------------------------------------------- lab-agent over SSH
async def agent(host, verb, timeout=900):
    target = AGENTS[host]
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=/root/.ssh/known_hosts", "-i", "/root/.ssh/id_ed25519", target, verb,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return [["error", f"timed out after {timeout}s"]], 124
    rows = [l.split("\t") for l in out.decode(errors="replace").splitlines() if l.strip()]
    if proc.returncode == 255:
        rows.append(["error", "ssh: " + err.decode(errors="replace").strip()[:160]])
    return rows, proc.returncode


# ---------------------------------------------------------------- collectors
async def prom(q):
    d = await get_json(f"{PROM}/api/v1/query", params={"query": q})
    return d["data"]["result"]


async def by_host(q):
    return {r["metric"].get("host", r["metric"].get("instance", "?")): float(r["value"][1]) for r in await prom(q)}


FS = 'fstype!~"tmpfs|overlay|squashfs|vfat|ramfs",mountpoint!~"/ugreen.*|/boot.*"'
CPU = '100 * (1 - avg by (host) (rate(node_cpu_seconds_total{mode="idle"}[5m])))'
# Hottest *trusted* sensor: CPU, NVMe/SATA drives, embedded controller, GPU. Super-I/O chips (nct67xx,
# it87) report unconnected AUXTIN inputs as 105-127 C, so they are left out.
TEMP_CHIPS = E("TEMP_CHIPS", "k10temp|coretemp|zenpower|nvme|drivetemp|asusec|amdgpu|acpitz")
TEMP_Q = (f'max by (host) ((node_hwmon_temp_celsius < 120) * on (instance, chip) group_left() '
          f'node_hwmon_chip_names{{chip_name=~"{TEMP_CHIPS}"}})')
RAM = '100 * (1 - avg by (host) (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes))'


async def c_hosts():
    cpu, cpu7, ram, ram7, temp, up = await asyncio.gather(
        by_host(CPU), by_host(f"avg_over_time(({CPU})[7d:15m])"),
        by_host(RAM), by_host(f"max_over_time(({RAM})[7d:15m])"),
        by_host(TEMP_Q),
        by_host("max by (host) (time() - node_boot_time_seconds)"))
    disks = await prom(f"100 * (1 - node_filesystem_avail_bytes{{{FS}}} / node_filesystem_size_bytes{{{FS}}})")
    hosts = {}
    for h in sorted(set(cpu) | set(ram)):
        hosts[h] = {"cpu": cpu.get(h), "cpu7": cpu7.get(h), "ram": ram.get(h), "ram7": ram7.get(h),
                    "temp": temp.get(h), "uptime_d": (up.get(h) or 0) / 86400, "disks": {}}
    for r in disks:
        h = r["metric"].get("host", "?")
        hosts.setdefault(h, {"disks": {}})["disks"][r["metric"].get("mountpoint", "?")] = float(r["value"][1])
    return hosts


async def c_targets():
    return [f'{r["metric"].get("job")} ({r["metric"].get("instance")})' for r in await prom("up == 0")]


POWER_UPS = "cyberpower"      # SL700U: NAS, M920q, T430 (the UPS the update after-check gates on)
UPS_NAMES = {"cyberpower": "SL700U", "cp1500": "CP1500"}


async def c_ups():
    """{ups label: {status, charge, load, runtime, ob_events, ob_max}}, one entry per UPS Prometheus scrapes."""
    q = {"status": 'network_ups_tools_ups_status{flag="OL"}', "charge": "network_ups_tools_battery_charge",
         "load": "network_ups_tools_ups_load", "runtime": "network_ups_tools_battery_runtime",
         "ob_events": 'changes(network_ups_tools_ups_status{flag="OB"}[7d]) / 2',
         "ob_max": 'max_over_time(network_ups_tools_ups_status{flag="OB"}[7d])'}
    res = await asyncio.gather(*(prom(v) for v in q.values()))
    out = {}
    for k, rows in zip(q, res):
        for row in rows:
            out.setdefault(row["metric"].get("ups", POWER_UPS), dict.fromkeys(q))[k] = float(row["value"][1])
    return out


async def c_scrutiny():
    d = (await get_json(f"{SCRUTINY}/api/summary"))["data"]["summary"]
    out = []
    for v in d.values():
        dev, smart = v.get("device", {}), v.get("smart") or {}
        import re
        m = re.search(r"megaraid,(\d+)", dev.get("device_type") or "")
        host = {"pve": "T430", "": "NAS"}.get(dev.get("host_id") or "", dev.get("host_id"))
        where = f"slot {m.group(1)}" if m else dev.get("device_name", "")
        out.append({"name": f'{host} {where} · {dev.get("model_name", "")} · {dev.get("serial_number", "")}',
                    "status": dev.get("device_status", 0), "temp": smart.get("temp"),
                    "hours": smart.get("power_on_hours")})
    return sorted(out, key=lambda d: d["name"])


async def c_raid():
    st, dk, req = await asyncio.gather(prom("node_md_state == 1"), prom("node_md_disks"), prom("node_md_disks_required"))
    out = {}
    key = lambda m: (m.get("host", m.get("instance", "?")), m.get("device", "?"))
    for r in st:
        out.setdefault(key(r["metric"]), {})["state"] = r["metric"].get("state")
    for r in dk:
        out.setdefault(key(r["metric"]), {})[r["metric"].get("state")] = int(float(r["value"][1]))
    for r in req:
        out.setdefault(key(r["metric"]), {})["required"] = int(float(r["value"][1]))
    return [{"host": h, "device": d, **v} for (h, d), v in sorted(out.items())]


async def c_aio():
    """vult's H115i via liquidctl-textfile: now, 7-day pump low and coolant peak."""
    q = {"up": "liquidctl_up", "liquid": "liquidctl_liquid_temp_celsius",
         "liquid7": "max_over_time(liquidctl_liquid_temp_celsius[7d])", "pump": "liquidctl_pump_rpm",
         "pump7": "min_over_time(liquidctl_pump_rpm[7d])", "pump_avg7": "avg_over_time(liquidctl_pump_rpm[7d])"}
    res = await asyncio.gather(*(prom(v) for v in q.values()))
    out = {}
    for k, rows in zip(q, res):
        for r in rows:
            d = out.setdefault((r["metric"].get("host", "?"), r["metric"].get("device", "?")), {})
            d[k] = float(r["value"][1])
    return [{"host": h, "device": dev, **v} for (h, dev), v in sorted(out.items())]


async def c_miner():
    """Avalon Nano 3S (miner-exporter): now plus 7-day figures. {} until the exporter has data."""
    q = {"up": "avalon_up", "up7": "avg_over_time(avalon_up[7d])", "ths": 'avalon_hashrate_ths{window="15m"}',
         "ths7": 'avg_over_time(avalon_hashrate_ths{window="15m"}[7d])', "watts": "avalon_power_watts",
         "chip": 'avalon_temp_celsius{sensor="chip_avg"}', "chip7": 'max_over_time(avalon_temp_celsius{sensor="chip_max"}[7d])',
         "acc7": "increase(avalon_accepted_shares_total[7d])", "rej7": "increase(avalon_rejected_shares_total[7d])",
         "hw7": "increase(avalon_hardware_errors_total[7d])", "uptime": "avalon_uptime_seconds"}
    res = await asyncio.gather(*(prom(v) for v in q.values()))
    return {k: float(rows[0]["value"][1]) for k, rows in zip(q, res) if rows}


async def c_idrac():
    """PERC health via Redfish (read-only iDRAC user). Handles iDRAC8's old and new storage layouts."""
    def g(p):
        return get_json(f"{IDRAC}{p}", auth=IDRAC_AUTH, timeout=T(45))
    system = await g(f"/redfish/v1/Systems/{IDRAC_SYS}")
    out = {"rollup": (system.get("Status") or {}).get("HealthRollup"), "controllers": [], "problems": []}
    try:
        members = (await g(f"/redfish/v1/Systems/{IDRAC_SYS}/Storage")).get("Members", [])
    except RuntimeError:
        members = (await g(f"/redfish/v1/Systems/{IDRAC_SYS}/Storage/Controllers")).get("Members", [])
    for m in members:
        c = await g(m["@odata.id"])
        drives = c.get("Drives") or c.get("Devices") or []
        if not drives:
            continue                                        # AHCI/embedded controllers with nothing on them
        ctl = {"name": c.get("Name") or c.get("Id"), "health": (c.get("Status") or {}).get("Health"),
               "drives": 0, "volumes": []}
        for d in drives:
            if "@odata.id" not in d:
                continue
            dr = await g(d["@odata.id"])
            ctl["drives"] += 1
            h = (dr.get("Status") or {}).get("Health")
            life = dr.get("PredictedMediaLifeLeftPercent")
            if h not in (None, "OK") or dr.get("FailurePredicted") or (life is not None and life < 20):
                out["problems"].append(f'{dr.get("Name")}: health {h}, failure predicted {dr.get("FailurePredicted")}, life {life}%')
        vref = (c.get("Volumes") or {}).get("@odata.id")
        if vref:
            for v in (await g(vref)).get("Members", []):
                vol = await g(v["@odata.id"])
                vh = (vol.get("Status") or {}).get("Health")
                ctl["volumes"].append(f'{vol.get("Name") or vol.get("Id")} {vol.get("RAIDType") or vol.get("VolumeType") or ""} {vh}'.strip())
                if vh not in (None, "OK"):
                    out["problems"].append(f'volume {vol.get("Name")}: {vh}')
        if ctl["health"] not in (None, "OK"):
            out["problems"].append(f'controller {ctl["name"]}: {ctl["health"]}')
        out["controllers"].append(ctl)
    return out


async def c_containers():
    out = {}
    for host, url in DOCKER.items():
        try:
            cs = await get_json(f"{url}/containers/json?all=1")
        except Exception as e:
            out[host] = {"error": str(e)}
            continue
        bad = []
        for c in cs:
            name = (c.get("Names") or ["?"])[0].lstrip("/")
            if name in CONTAINER_IGNORE:
                continue
            if c.get("State") != "running" or "unhealthy" in c.get("Status", "") or "Restarting" in c.get("Status", ""):
                bad.append(f'{name} ({c.get("Status")})')
        out[host] = {"total": len(cs), "bad": bad}
    return out


async def c_adguard():
    out = {}
    for name, url in AG:
        try:
            st = await get_json(f"{url.rstrip('/')}/control/status", auth=AG_AUTH)
            stats = await get_json(f"{url.rstrip('/')}/control/stats", auth=AG_AUTH)
            q, b = stats.get("num_dns_queries", 0), stats.get("num_blocked_filtering", 0)
            out[name] = {"running": st.get("running"), "protection": st.get("protection_enabled"),
                         "version": st.get("version"), "queries": q, "blocked_pct": 100 * b / q if q else 0}
        except Exception as e:
            out[name] = {"error": str(e)}
    return out


async def c_sentinel():
    return await get_json(f"{SENTINEL}/status")


async def c_tailscale():
    if not (TS_ID and TS_SECRET):
        raise RuntimeError("TS_OAUTH_CLIENT_ID/SECRET not set")
    async with session.post(f"{TS_API}/oauth/token", data={"client_id": TS_ID, "client_secret": TS_SECRET},
                            timeout=T(15)) as r:
        tok = (await r.json())["access_token"]
    async with session.get(f"{TS_API}/tailnet/-/devices?fields=all", headers={"Authorization": f"Bearer {tok}"},
                           timeout=T(20)) as r:
        devs = (await r.json()).get("devices", [])
    out = {"total": len(devs), "offline": [], "expiring": [], "updates": []}
    utc = datetime.timezone.utc
    for d in devs:
        name = d.get("hostname") or d.get("name", "?").split(".")[0]
        seen = d.get("lastSeen")
        if seen and name not in TS_IGNORE and not d.get("connectedToControl", True):
            age = datetime.datetime.now(utc) - datetime.datetime.fromisoformat(seen.replace("Z", "+00:00"))
            if age.days >= 7:
                out["offline"].append(f"{name} ({age.days} d)")
        exp = d.get("expires")
        if exp and not d.get("keyExpiryDisabled") and not exp.startswith("0001"):
            left = datetime.datetime.fromisoformat(exp.replace("Z", "+00:00")) - datetime.datetime.now(utc)
            if left.days < 30:
                out["expiring"].append(f"{name} ({left.days} d)")
        if d.get("updateAvailable"):
            out["updates"].append(name)
    return out


async def c_agents(power_now):
    """check + backups on each reachable host."""
    out = {}

    async def one(h):
        box = ON_DEMAND.get(h)
        if box and not power_now.get(box):
            out[h] = {"skipped": "powered off"}
            return
        (rows, rc), (brows, _), (hrows, _) = await asyncio.gather(
            agent(h, "check"), agent(h, "backups", timeout=60), agent(h, "health", timeout=300))
        r = {"manager": None, "os": [], "containers": [], "reboot": [], "errors": [], "backups": [],
             "health_ok": [], "health_fail": []}
        for row in hrows:
            if row[0] == "verify_ok":
                r["health_ok"].append(row[1])
            elif row[0] in ("verify_fail", "error"):
                r["health_fail"].append(row[1])
        for row in rows + brows:
            k, v = row[0], row[1:]
            if k == "os_manager":
                r["manager"] = v[0]
            elif k == "os_update":
                r["os"].append(" ".join(v))
            elif k == "container_update":
                r["containers"].append(f"{v[1]} ({v[2]})")
            elif k == "reboot_required":
                r["reboot"].append(v[0])
            elif k == "backup":
                r["backups"].append({"unit": v[0], "result": v[1], "status": v[2], "epoch": int(v[3] or 0)})
            elif k == "error":
                r["errors"].append(v[0])
        out[h] = r
    await asyncio.gather(*(one(h) for h in AGENTS))
    return out


async def safe(name, coro, errors):
    try:
        return await coro
    except Exception as e:
        log.warning("%s failed: %s", name, e)
        errors.append(f"{name}: {e}")
        return None


# ---------------------------------------------------------------- service checks
def dns_query(server, name="github.com", timeout=3.0):
    """Minimal A-record query over UDP: True if the server answers NOERROR with at least one answer."""
    import random
    import socket
    import struct
    tid = random.randint(0, 65535)
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sk.settimeout(timeout)
    try:
        sk.sendto(q, (server, 53))
        d, _ = sk.recvfrom(1024)
    finally:
        sk.close()
    rid, flags, _qd, an = struct.unpack(">HHHH", d[:8])
    return rid == tid and (flags & 0xF) == 0 and an > 0


async def c_services():
    """HTTP probes (anything under 500 counts as answering) + DNS through both AdGuards."""
    out = {}

    async def probe(name, url):
        try:
            async with session.get(url, timeout=T(10), allow_redirects=False) as r:
                out[name] = (r.status < 500, f"HTTP {r.status}")
        except Exception as e:
            out[name] = (False, type(e).__name__)

    async def dns(name, server):
        try:
            ok = await asyncio.to_thread(dns_query, server)
            out[name] = (ok, "resolves" if ok else "no answer")
        except Exception as e:
            out[name] = (False, type(e).__name__)
    await asyncio.gather(*(probe(n, u) for n, u in PROBES.items()), *(dns(n, a) for n, a in DNS_SERVERS.items()))
    return out


async def quick_check(title):
    """Short health snapshot for after updates. Returns (text, problems)."""
    errors = []
    pnow = await safe("power", power(), errors) or {}
    svc, ctr, targets, ups = await asyncio.gather(
        safe("services", c_services(), errors), safe("containers", c_containers(), errors),
        safe("targets", prom("up == 0"), errors), safe("ups", c_ups(), errors))
    probs, lines = [], [title]
    off = {h for h, box in (("t430", "t430"), ("x570", "x570")) if not pnow.get(box)}
    for r in targets or []:
        h = r["metric"].get("host", "")
        if h in off:                       # on-demand box that is (back to) off
            continue
        probs.append(f'Prometheus target down: {r["metric"].get("job")} ({r["metric"].get("instance")})')
    for h, c in (ctr or {}).items():
        if "error" in c:
            probs.append(f"{h}: Docker API unreachable ({c['error']})")
        else:
            lines.append(f"{'✅' if not c['bad'] else '❌'} {h} containers {c['total'] - len(c['bad'])}/{c['total']}")
            probs += [f"{h} container {b}" for b in c["bad"]]
    if svc:
        bad = [f"{n} ({why})" for n, (ok, why) in svc.items() if not ok]
        lines.append(f"{'✅' if not bad else '❌'} services {len(svc) - len(bad)}/{len(svc)} answering"
                     + (": " + ", ".join(bad) if bad else ""))
        probs += [f"not answering: {b}" for b in bad]
    if ups is not None:
        st = (ups.get(POWER_UPS) or {}).get("status")
        lines.append(f"{'✅' if st == 1 else '❌'} UPS {UPS_NAMES[POWER_UPS]} {'on line' if st == 1 else 'NOT on line'}")
        if st != 1:
            probs.append(f"UPS {UPS_NAMES[POWER_UPS]} not on line (or NUT not reporting)")
    probs += [f"couldn't check {e}" for e in errors]
    if probs:
        lines += ["**Problems:**"] + [f"• {p}" for p in probs]
    return "\n".join(lines), probs


async def host_up_in_prometheus(host):
    label = PROM_HOST.get(host, host)
    for _ in range(4):                      # node-exporter scrape is 15 s; allow a minute
        try:
            r = await prom(f'min(up{{host="{label}"}})')
            if r and r[0]["value"][1] == "1":
                return True
        except Exception:
            pass
        await asyncio.sleep(15)
    return False


async def postcheck_loop():
    """Runs the after-check once the detached M920q update should be done. The flag lives in /data,
    so it survives this container being restarted by that very update."""
    flag = DATA / "postcheck.json"
    await asyncio.sleep(120)                # after a restart/reboot, let the stack settle before judging
    while True:
        try:
            if flag.exists() and time.time() >= json.loads(flag.read_text()).get("due", 0):
                flag.unlink()
                async with busy:
                    text, probs = await quick_check("🩺 **After-update check (all hosts, incl. M920q)**")
                    await discord(text if probs else text + "\n✅ Everything came back.")
        except Exception as e:
            log.warning("postcheck failed: %s", e)
        await asyncio.sleep(30)


# ---------------------------------------------------------------- idle auto-shutdown
async def idle_reason(box, pnow):
    """None if busy/unknown, else a one-line reason the box looks idle."""
    host = {"t430": "t430", "x570": "x570"}[box]
    win = f"{int(IDLE_HOURS * 60)}m"
    up = await prom(f'min_over_time(up{{host="{host}",job=~"node-exporter.*"}}[{win}])')
    if not up or up[0]["value"][1] != "1":
        return None                                   # not up (and scraped) for the whole window yet
    cpu = await prom(f'max_over_time(({CPU})[{win}:5m])')
    peak = next((float(r["value"][1]) for r in cpu if r["metric"].get("host") == host), None)
    if peak is None or peak >= IDLE_CPU_MAX:
        return None
    why = [f"CPU never above {peak:.0f}% for {IDLE_HOURS:g} h"]
    if box == "t430":
        st = await get_json(f"{CONTROL}/api/status", timeout=T(60))
        px = st.get("proxmox") or {}
        running = [g.get("name") or g.get("vmid") for g in (px.get("vms") or []) + (px.get("lxcs") or [])
                   if g.get("status") == "running"]
        if running:
            return None
        why.append("no VMs or containers running")
    else:
        if pnow.get("gaming"):
            return None                               # gaming mode = someone is using it
        why.append("gaming mode off")
        # CPU alone can't tell "idle" from "Mitch is at the desk browsing": also skip if he's in a
        # Discord voice channel with Jarvis or has talked to Jarvis within the idle window
        try:
            act = await get_json(f"{JARVIS}/activity", timeout=T(8))
        except Exception:
            act = None                                # jarvis-bot down: fall back to the CPU-only rule
        if isinstance(act, dict):
            ago = act.get("seconds_since_activity")
            if act.get("in_voice") or (ago is not None and ago < IDLE_HOURS * 3600):
                return None
            why.append("no Jarvis use or voice session")
    return ", ".join(why)


async def idle_loop():
    state_f = DATA / "idle.json"
    await asyncio.sleep(300)
    while True:
        try:
            st = json.loads(state_f.read_text()) if state_f.exists() else {}
            if IDLE_SHUTDOWN and not busy.locked() and not (DATA / "postcheck.json").exists():
                pnow = await power()
                for box, action in (("t430", "shutdown_t430"), ("x570", "shutdown_x570")):
                    if not pnow.get(box):
                        st.pop(box, None)                     # off: forget any earlier ask
                        continue
                    if pnow.get("running") or time.time() - st.get(box, 0) < IDLE_HOURS * 3600:
                        continue
                    why = await idle_reason(box, pnow)
                    if not why:
                        continue
                    code, body = await post_json(ACTION_HOOK, {"action": action, "reason": f"idle: {why}"})
                    log.info("idle ask %s -> HTTP %s", box, code)
                    st[box] = time.time()
                state_f.write_text(json.dumps(st))
        except Exception as e:
            log.warning("idle check failed: %s", e)
        await asyncio.sleep(600)


# ---------------------------------------------------------------- report
def f0(x, unit=""):
    return "?" if x is None else f"{x:.0f}{unit}"


def build(r):
    attn, lines = [], []
    L = lines.append
    L(f"📋 **Weekly lab report** · {r['time']}")

    L("\n**Hosts**  (CPU now/7d avg · RAM now/7d peak · hottest sensor · uptime)")
    for h, v in (r["hosts"] or {}).items():
        if v.get("cpu") is None:
            continue
        L(f"`{h:<9}` CPU {f0(v['cpu'])}/{f0(v['cpu7'])}% · RAM {f0(v['ram'])}/{f0(v['ram7'])}% · "
          f"{f0(v['temp'], '°C')} · up {v['uptime_d']:.1f} d")
        if (v.get("ram7") or 0) >= RAM_WARN:
            attn.append(f"{h} RAM peaked at {v['ram7']:.0f}% this week")
        if (v.get("temp") or 0) >= TEMP_WARN:
            attn.append(f"{h} running hot: {v['temp']:.0f}°C")
        full = [f"{m} {p:.0f}%" for m, p in v["disks"].items() if p >= DISK_WARN]
        if full:
            attn.append(f"{h} disk: " + ", ".join(full))
    if r["targets"]:
        attn.append("Prometheus targets down: " + ", ".join(r["targets"]))

    L("\n**Storage**")
    for d in r["scrutiny"] or []:
        ok = d["status"] == 0
        L(f"{'✅' if ok else '❌'} {d['name']} · {f0(d['temp'], '°C')} · {f0(d['hours'])} h")
        if not ok:
            attn.append(f"Drive {d['name']} failing SMART/Scrutiny checks")
    for a in r.get("raid") or []:
        need = a.get("required", a.get("active", 0))
        ok = a.get("state") == "active" and not a.get("failed") and a.get("active", 0) >= need
        L(f"{'✅' if ok else '❌'} {a['host'].upper()} RAID {a['device']}: {a.get('state', '?')} · "
          f"{a.get('active', 0)}/{need} disks" + (f" · {a['failed']} failed" if a.get("failed") else ""))
        if not ok:
            attn.append(f"{a['host'].upper()} RAID {a['device']} not healthy ({a.get('state', '?')})")
    aio = r.get("aio") or []
    for a in aio:
        name = f"{a['host'].upper()} AIO ({a['device']})"
        if not a.get("up"):
            L(f"❌ {name}: liquidctl can't read it")
            attn.append(f"{name} not reporting (liquidctl-textfile)")
            continue
        bad = []
        if (a.get("pump7") or 0) < AIO_PUMP_MIN:
            bad.append(f"pump dropped to {f0(a.get('pump7'))} rpm")
        if (a.get("liquid7") or 0) >= AIO_LIQUID_MAX:
            bad.append(f"coolant peaked at {a['liquid7']:.1f}°C")
        L(f"{'❌' if bad else '✅'} {name}: coolant {a.get('liquid', 0):.1f}°C (7d peak {f0(a.get('liquid7'), '°C')}) · "
          f"pump {f0(a.get('pump'))} rpm (7d low {f0(a.get('pump7'))}, avg {f0(a.get('pump_avg7'))})")
        attn += [f"{name} {b}" for b in bad]
    if not aio and (r["hosts"] or {}).get("x570", {}).get("cpu") is not None:
        L("❌ X570 AIO: no liquidctl metrics")
        attn.append("X570 AIO not reporting (liquidctl-textfile)")
    if r["idrac"]:
        i = r["idrac"]
        for c in i["controllers"]:
            L(f"{'✅' if c['health'] in (None, 'OK') else '❌'} T430 {c['name']}: {c['drives']} disks · " + "; ".join(c["volumes"]))
        L(f"T430 iDRAC health rollup: {i['rollup']}")
        attn += [f"T430 {p}" for p in i["problems"]]
        if i["rollup"] not in (None, "OK"):
            attn.append(f"T430 iDRAC health rollup is {i['rollup']}")

    for name, u in sorted((r["ups"] or {}).items(), key=lambda kv: kv[0] != POWER_UPS):
        label = UPS_NAMES.get(name, name)
        if u["status"] is None and name != POWER_UPS:     # only 7-day history left: vult is off or in Windows
            L(f"\n**UPS {label}** no live reading (its host is off) · {f0(u['ob_events'])} on-battery events this week")
            continue
        on_line = u["status"] == 1
        L(f"\n**UPS {label}** {'on line' if on_line else '⚠️ NOT on line'} · {f0(u['charge'], '%')} charge · "
          f"{f0(u['load'], '%')} load · {f0(u['runtime'] / 60 if u['runtime'] else None, ' min')} runtime · "
          f"{f0(u['ob_events'])} on-battery events this week")
        if not on_line:
            attn.append(f"UPS {label} is not on line power")
        if (u["charge"] or 100) < 90 and on_line:
            attn.append(f"UPS {label} charge only {u['charge']:.0f}% on line power (battery aging?)")
    if r["ups"] is not None and POWER_UPS not in r["ups"]:
        attn.append(f"UPS {UPS_NAMES[POWER_UPS]} not reporting to Prometheus")

    m = r.get("miner") or {}
    if m:
        up7 = m.get("up7", 0) * 100
        shares = m.get("acc7", 0) + m.get("rej7", 0)
        tail = f"7d: {m.get('ths7', 0):.1f} TH/s avg, reachable {up7:.0f}%"
        if m.get("up"):
            L(f"\n**Miner** {m.get('ths', 0):.1f} TH/s · {f0(m.get('watts'), ' W')} · chips {f0(m.get('chip'), '°C')} "
              f"(7d peak {f0(m.get('chip7'), '°C')}) · up {m.get('uptime', 0) / 86400:.1f} d · {tail}, "
              f"{100 * m.get('rej7', 0) / shares if shares else 0:.2f}% rejected, {f0(m.get('hw7', 0))} hardware errors")
        else:
            L(f"\n**Miner** ❌ not answering · {tail}")
            attn.append("Avalon miner not answering")

    L("\n**Backups**")
    for h, a in (r["agents"] or {}).items():
        for b in a.get("backups", []):
            age = time.time() - b["epoch"] if b["epoch"] else 1e12
            ok = b["result"] == "success" and age <= BACKUP_MAX_AGE.get(b["unit"], 8 * 86400)
            L(f"{'✅' if ok else '❌'} {h} {b['unit']}: {b['result']}, finished {ago(b['epoch'])}")
            if not ok:
                attn.append(f"backup {b['unit']} on {h}: {b['result']}, last {ago(b['epoch'])}")

    L("\n**Restore tests**  (last good restore per flow; details: sudo homelab-restore-test last)")
    for line in restore_lines(attn):
        L(line)

    L("\n**Host health**  (containers that should run, crash loops, failed units, host checks)")
    for h, a in (r["agents"] or {}).items():
        if "skipped" in a:
            continue
        ok, bad = a.get("health_ok", []), a.get("health_fail", [])
        if not ok and not bad:
            L(f"⚠️ {h}: no health answer")
            attn.append(f"{h}: health check gave no answer")
            continue
        L(f"{'✅' if not bad else '❌'} {h}: {len(ok)} ok" + (" · " + "; ".join(bad) if bad else ""))
        attn += [f"{h}: {b}" for b in bad]

    L("\n**Containers**")
    for h, c in (r["containers"] or {}).items():
        if "error" in c:
            L(f"⚠️ {h}: couldn't read ({c['error']})")
            continue
        L(f"{'✅' if not c['bad'] else '❌'} {h}: {c['total'] - len(c['bad'])}/{c['total']} healthy"
          + (" · " + ", ".join(c["bad"]) if c["bad"] else ""))
        if c["bad"]:
            attn.append(f"{h} containers: " + ", ".join(c["bad"]))

    L("\n**Network & security**")
    vers = {a.get("version") for a in (r["adguard"] or {}).values() if a.get("version")}
    if len(vers) > 1:
        attn.append("AdGuard versions differ: " + ", ".join(f"{n} {a.get('version')}" for n, a in r["adguard"].items()))
    for name, a in (r["adguard"] or {}).items():
        if "error" in a:
            L(f"❌ AdGuard {name}: {a['error']}")
            attn.append(f"AdGuard {name} unreachable")
            continue
        ok = a["running"] and a["protection"]
        L(f"{'✅' if ok else '❌'} AdGuard {name} {a['version']}: {a['queries']:,} queries, {a['blocked_pct']:.1f}% blocked")
        if not ok:
            attn.append(f"AdGuard {name}: running={a['running']} protection={a['protection']}")
    sv = r.get("services") or {}
    if sv:
        bad = [f"{n} ({why})" for n, (ok, why) in sv.items() if not ok]
        L(f"{'✅' if not bad else '❌'} Services: {len(sv) - len(bad)}/{len(sv)} answering (web UIs, APIs, DNS)"
          + (" · " + ", ".join(bad) if bad else ""))
        attn += [f"not answering: {b}" for b in bad]
    s = r["sentinel"]
    if s:
        last = s.get("last_scan") or {}
        findings = last.get("findings") or []
        L(f"{'🔒' if s.get('locked') else '✅'} Sentinel: {s.get('mode')} · last scan {str(last.get('time', '?'))[:16]}"
          f" · {len(findings)} finding(s)")
        if s.get("locked"):
            attn.append(f"Lab is in LOCKDOWN since {s.get('since')} ({s.get('reason')})")
        attn += [f"sentinel: {x}" for x in findings[:5]]
    t = r["tailscale"]
    if t:
        L(f"Tailscale: {t['total']} devices" + (f" · client updates: {', '.join(t['updates'])}" if t["updates"] else ""))
        if t["offline"]:
            attn.append("Tailscale offline 7+ days: " + ", ".join(t["offline"]))
        if t["expiring"]:
            attn.append("Tailscale keys expiring <30 d: " + ", ".join(t["expiring"]))

    L("\n**Updates pending**")
    pending = {}
    for h, a in (r["agents"] or {}).items():
        if "skipped" in a:
            L(f"⏭️ {h}: {a['skipped']}")
            continue
        n_os, n_c = len(a["os"]), len(a["containers"])
        if n_os or n_c:
            pending[h] = {"os": n_os, "containers": a["containers"]}
        L(f"`{h:<9}` {a['manager'] or 'n/a'}: {n_os} pkg · containers: "
          + (", ".join(a["containers"]) if n_c else "current")
          + (f" · ♻️ reboot pending ({a['reboot'][0]})" + (", clears at next Lab Down/Up" if h in ON_DEMAND else "")
             if a["reboot"] else ""))
        attn += [f"{h} agent: {e}" for e in a["errors"]]

    if r["notes"]:
        L("\n_" + " · ".join(r["notes"]) + "_")
    if r["errors"]:
        L("⚠️ Couldn't check: " + "; ".join(r["errors"]))

    head = ["\n**Needs attention**"] + [f"• {a}" for a in attn] if attn else ["\n✅ **Nothing needs attention.**"]
    text = "\n".join(lines[:1] + head + lines[1:])
    upd = ", ".join(f"{h} ({v['os']} pkg, {len(v['containers'])} containers)" for h, v in pending.items())
    return text, attn, pending, upd


async def run_report(do_lab=True, post=True):
    t0 = time.time()
    notes, errors = [], []
    prior = None
    if do_lab:
        try:
            prior = await bring_up(True, True, notes)
            notes.append(f"waited {SETTLE}s for metrics")
            await asyncio.sleep(SETTLE)
        except Exception as e:
            errors.append(f"Lab Up: {e}")
    pnow = await safe("power", power(), errors) or {}
    keys = ["hosts", "targets", "ups", "scrutiny", "raid", "aio", "miner", "idrac", "containers", "adguard", "sentinel", "tailscale", "agents",
            "services"]
    vals = await asyncio.gather(
        safe("hosts", c_hosts(), errors), safe("targets", c_targets(), errors), safe("ups", c_ups(), errors),
        safe("scrutiny", c_scrutiny(), errors), safe("raid", c_raid(), errors),
        safe("aio", c_aio(), errors), safe("miner", c_miner(), errors),
        safe("idrac", c_idrac(), errors) if pnow.get("t430") else asyncio.sleep(0),
        safe("containers", c_containers(), errors), safe("adguard", c_adguard(), errors),
        safe("sentinel", c_sentinel(), errors), safe("tailscale", c_tailscale(), errors),
        safe("agents", c_agents(pnow), errors), safe("services", c_services(), errors))
    r = dict(zip(keys, vals))
    if prior:
        try:
            await restore(prior, notes)
        except Exception as e:
            errors.append(f"restore power: {e}")
    notes.append(f"took {(time.time() - t0) / 60:.1f} min")
    r.update(time=now().strftime("%a %b %d %Y, %H:%M"), notes=notes, errors=errors)
    text, attn, pending, upd = build(r)
    result = {"time": now().isoformat(), "text": text, "attention": attn, "updates_pending": bool(pending),
              "pending": pending, "updates_text": upd, "raw": r}
    (DATA / "last.json").write_text(json.dumps(result, default=str, indent=1))
    if post:
        await discord(text)
    return result


async def run_apply():
    try:
        last = json.loads((DATA / "last.json").read_text())
    except (OSError, ValueError):
        await discord("⚠️ No report on file; run the weekly report first.")
        return
    hosts = [h for h in AGENTS if h in last.get("pending", {})]
    if not hosts:
        await discord("Nothing to update.")
        return
    notes = []
    remote = [h for h in hosts if h != "m920q"]
    await discord(f"🔧 Applying approved updates, one host at a time: {', '.join(remote + (['m920q'] if 'm920q' in hosts else []))}")
    prior = None
    try:
        if any(h in ON_DEMAND for h in remote):
            prior = await bring_up("pve" in remote, "deus-vult" in remote, notes)
            pnow = await power()
            if pnow["gaming"] and "deus-vult" in remote:
                remote.remove("deus-vult")
                await discord("⏭️ deus-vult skipped: gaming mode is on")
        for h in remote:
            box = ON_DEMAND.get(h)
            if box and not (await power()).get(box):
                await discord(f"⚠️ {h} did not come up; stopping here.")
                return
            rows, rc = await agent(h, "apply", timeout=3600)
            icons = {"applied": "📦", "healed": "🩹", "verify_ok": "✅", "verify_fail": "❌", "failed": "❌",
                     "error": "⚠️", "reboot_required": "♻️"}
            body = "\n".join(f"{icons.get(r[0], '·')} {' '.join(r[1:])}" for r in rows) or "(no output)"
            if not await host_up_in_prometheus(h):
                body += f"\n❌ node-exporter for {h} not up in Prometheus"
                rc = rc or 1
            await discord(f"{'✅' if rc == 0 else '⚠️'} **Updates on {h}**\n{body[:1700]}")
            if rc != 0:
                await discord(f"🛑 Stopped: {h} failed its update or its health check. Remaining hosts untouched.")
                return
        if remote:
            text, probs = await quick_check("🩺 **After-update check**" + (" (M920q next)" if "m920q" in hosts else ""))
            await discord(text)
            if probs and "m920q" in hosts:
                await discord("🛑 Not starting the M920q update while something above is broken.")
                return
    finally:
        if prior:
            try:
                await restore(prior, notes)
            except Exception as e:
                notes.append(f"restore failed: {e}")
            if notes:
                await discord("_" + " · ".join(notes) + "_")
    if "m920q" in hosts:
        rows, rc = await agent("m920q", "apply-detached", timeout=60)
        await discord(f"{'🕐' if rc == 0 else '⚠️'} " + " ".join(rows[0][1:] if rows else ["m920q: no answer"]))
        if rc == 0:
            (DATA / "postcheck.json").write_text(json.dumps({"due": time.time() + POSTCHECK_DELAY}))
            await discord(f"🩺 Full after-update check in ~{POSTCHECK_DELAY // 60} min.")


# ---------------------------------------------------------------- HTTP
def authorized(req):
    return bool(TOKEN) and req.headers.get("Authorization", "") == f"Bearer {TOKEN}"


async def h_run(req):
    if not authorized(req):
        return web.json_response({"error": "unauthorized"}, status=401)
    if busy.locked():
        return web.json_response({"error": "a report or apply is already running"}, status=409)
    async with busy:
        res = await run_report(req.query.get("lab", "1") != "0", req.query.get("post", "1") != "0")
    return web.json_response({k: v for k, v in res.items() if k != "raw"})


async def h_apply(req):
    if not authorized(req):
        return web.json_response({"error": "unauthorized"}, status=401)
    if busy.locked():
        return web.json_response({"error": "a report or apply is already running"}, status=409)

    async def job():
        async with busy:
            try:
                await run_apply()
            except Exception as e:
                log.exception("apply failed")
                await discord(f"⚠️ Update run crashed: {e}")
    t = asyncio.create_task(job())
    BG.add(t)
    t.add_done_callback(BG.discard)
    return web.json_response({"ok": True, "status": "applying; results go to Discord"}, status=202)


async def h_last(_req):
    try:
        d = json.loads((DATA / "last.json").read_text())
        d.pop("raw", None)
        return web.json_response(d)
    except (OSError, ValueError):
        return web.json_response({"error": "no report yet"}, status=404)


async def h_health(_req):
    return web.json_response({"ok": True, "busy": busy.locked()})


async def on_startup(_app):
    global session
    session = aiohttp.ClientSession()
    DATA.mkdir(parents=True, exist_ok=True)
    t = asyncio.create_task(postcheck_loop())
    BG.add(t)
    t = asyncio.create_task(idle_loop())
    BG.add(t)


async def on_cleanup(_app):
    await session.close()


app = web.Application()
app.router.add_get("/health", h_health)
app.router.add_get("/last", h_last)
app.router.add_post("/run", h_run)
app.router.add_post("/apply", h_apply)
app.on_startup.append(on_startup)
app.on_cleanup.append(on_cleanup)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8000)
