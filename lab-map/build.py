#!/usr/bin/env python3
"""lab-map: render a public "state of the lab" page from lab.toml + live status.

Stdlib only (Python 3.11+). Every live source is best-effort: if it fails, the page
still renders and the footer says which sources were used.

  build.py                       collect live data, write out/index.html
  build.py --out PATH            write somewhere else
  build.py --dump-live F.json    also save the raw (sanitized) live data
  build.py --live F.json         skip collection, render from a saved file (testing)
  build.py --no-live             render inventory only
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import shutil
import socket
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
e = html.escape


# ------------------------------------------------------------------ live collection
def tcp_open(ip: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_host(h: dict, timeout: float) -> dict:
    for p in h.get("probes", []):
        if tcp_open(h["ip"], int(p["port"]), timeout):
            return {"up": True, "label": p.get("label", "online")}
    return {"up": False, "label": h.get("idle_label", "down")}


def run(cmd: list[str], timeout: int = 10) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def collect_docker() -> list[str] | None:
    out = run(["docker", "ps", "--format", "{{.Names}}"])
    return None if out is None else sorted(n for n in out.split() if n)


def collect_tailscale() -> dict | None:
    out = run(["tailscale", "status", "--json"])
    if not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    # Keep only non-identifying fields: hostname, online, OS. No IPs, no tags, no users.
    nodes = []
    me = data.get("Self") or {}
    for n in [me, *(data.get("Peer") or {}).values()]:
        if not n:
            continue
        nodes.append({
            "host": (n.get("HostName") or "").lower(),
            "online": bool(n.get("Online")) or n is me,
            "os": n.get("OS") or "",
        })
    return {"nodes": nodes}


def collect_prometheus(url: str) -> dict | None:
    if not url:
        return None
    try:
        q = urllib.parse.urlencode({"query": "up"})
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/v1/query?{q}", timeout=5) as r:
            res = json.load(r)["data"]["result"]
    except Exception:
        return None
    jobs: dict[str, list[int]] = {}
    for s in res:
        job = s["metric"].get("job", "?")
        jobs.setdefault(job, [0, 0])
        jobs[job][1] += 1
        jobs[job][0] += int(float(s["value"][1]) == 1)
    up = sum(v[0] for v in jobs.values())
    total = sum(v[1] for v in jobs.values())
    return {"up": up, "total": total, "jobs": len(jobs)}


def collect(cfg: dict) -> dict:
    live_cfg = cfg.get("live", {})
    timeout = float(live_cfg.get("probe_timeout", 1.5))
    hosts = cfg.get("host", [])
    with ThreadPoolExecutor(max_workers=8) as ex:
        probes = dict(zip([h["id"] for h in hosts], ex.map(lambda h: probe_host(h, timeout), hosts)))
    return {
        "probes": probes,
        "docker": collect_docker() if live_cfg.get("docker", True) else None,
        "tailscale": collect_tailscale() if live_cfg.get("tailscale", True) else None,
        "prometheus": collect_prometheus(live_cfg.get("prometheus_url", "")),
        "generated": dt.datetime.now().astimezone().isoformat(timespec="minutes"),
        "tz": dt.datetime.now().astimezone().tzname(),
    }


# ------------------------------------------------------------------ rendering helpers
def show_ip(ip: str, mode: str) -> str:
    if not ip or mode == "none":
        return ""
    return "." + ip.rsplit(".", 1)[-1] if mode == "octet" else ip


def chip(text: str, cls: str = "") -> str:
    return f'<span class="chip {cls}">{e(text)}</span>'


def days_since(iso: str, today: dt.date) -> int | None:
    try:
        return (today - dt.date.fromisoformat(iso)).days
    except (TypeError, ValueError):
        return None


def svc_state(name: str, match: str | None, containers: list[str] | None) -> str:
    if containers is None:
        return "unk"
    m = (match or name).lower().replace(" ", "")
    return "up" if any(m in c.lower().replace("-", "").replace("_", "") or m in c.lower()
                       for c in containers) else "unk"


# ------------------------------------------------------------------ page
def render(cfg: dict, live: dict | None) -> str:
    site = cfg["site"]
    ipmode = site.get("show_lan_ips", "octet")
    live = live or {}
    probes = live.get("probes", {})
    containers = live.get("docker")
    ts = live.get("tailscale")
    prom = live.get("prometheus")
    gen = live.get("generated") or dt.datetime.now().astimezone().isoformat(timespec="minutes")
    gen_dt = dt.datetime.fromisoformat(gen)
    today = gen_dt.date()
    ts_by_host = {n["host"]: n for n in (ts or {}).get("nodes", [])}

    hosts = cfg.get("host", [])
    n_up = sum(1 for h in hosts if probes.get(h["id"], {}).get("up"))

    # ---- summary chips
    summary = [chip(f"{n_up}/{len(hosts)} hosts awake", "ok" if probes else "")]
    if containers is not None:
        summary.append(chip(f"{len(containers)} containers running", "ok"))
    if ts:
        on = sum(n["online"] for n in ts["nodes"])
        summary.append(chip(f"{on}/{len(ts['nodes'])} tailnet nodes online", "teal"))
    if prom:
        summary.append(chip(f"{prom['up']}/{prom['total']} Prometheus targets up",
                            "ok" if prom["up"] == prom["total"] else "warn"))
    summary.append(chip("0 ports open to the internet", "ok"))

    # ---- left rail
    nets = "".join(
        f'<div class="net c-{e(n.get("color","blue"))}"><div><b>{e(n["name"])}</b>'
        f'<small>{e(n.get("note",""))}</small></div><code>{e(n["cidr"])}</code></div>'
        for n in cfg.get("network", []))
    sec = cfg.get("security", {})
    exposure = "".join(f"<li>{e(x)}</li>" for x in sec.get("exposure", []))
    dns = "".join(f"<li>{e(x)}</li>" for x in sec.get("dns", []))

    ups_html = ""
    for u in cfg.get("ups", []):
        planned = u.get("status") == "planned"
        ups_html += (f'<div class="mini {"planned" if planned else ""}"><b>{e(u["name"])}</b>'
                     f'{chip("planned","dash") if planned else ""}<small>{e(" · ".join(u.get("loads", [])))}</small></div>')

    jobs = "".join(f'<tr><td>{e(j["when"])}</td><td>{e(j["what"])}</td></tr>'
                   for j in cfg.get("schedule", {}).get("jobs", []))

    # ---- topology chain
    chain = ""
    edges = cfg.get("edge", [])
    for i, ed in enumerate(edges):
        cls = "cloud" if i == 0 else "dev"
        ports = f'<small class="ports">{e(ed["ports"])}</small>' if ed.get("ports") else ""
        chain += (f'<div class="node {cls}"><b>{e(ed["name"])}</b><small>{e(ed.get("detail",""))}</small>{ports}</div>')
        if i < len(edges) - 1:
            chain += '<div class="wire"></div>'

    # ---- host cards
    cards = ""
    for h in hosts:
        p = probes.get(h["id"])
        if p is None:
            state_cls, state_txt = "unk", "status not collected"
        elif p["up"]:
            state_cls, state_txt = "up", p["label"]
        else:
            state_cls = "idle" if h.get("idle_label") else "down"
            state_txt = p["label"]
        tsn = ts_by_host.get((h.get("tailscale_name") or "").lower())
        badges = []
        if tsn:
            badges.append(chip("tailnet " + ("online" if tsn["online"] else "offline"),
                               "teal" if tsn["online"] else ""))
        if h.get("ups"):
            badges.append(chip("UPS: " + h["ups"]))
        ip = show_ip(h.get("ip", ""), ipmode)
        specs = "".join(f"<li>{e(s)}</li>" for s in h.get("specs", []))
        svcs = ""
        if h.get("services"):
            svcs = '<div class="svcs">' + "".join(chip(s) for s in h["services"]) + "</div>"
        if h.get("docker_host"):
            svcs = f'<div class="svcs"><small class="muted">Service stack below ↓</small></div>'
        cards += f"""
<article class="host">
  <header><span class="dot {state_cls}"></span><div><h3>{e(h["name"])}</h3><small>{e(h.get("role",""))}</small></div>
  <code class="ip">{e(ip)}</code></header>
  <div class="state {state_cls}">{e(state_txt)}</div>
  <div class="meta">{e(h.get("model",""))} · {e(h.get("os",""))} · <span class="muted">{e(h.get("link",""))}</span></div>
  <ul class="specs">{specs}</ul>
  {svcs}
  <div class="badges">{"".join(badges)}</div>
</article>"""

    # ---- service stack
    stacks = ""
    for st in cfg.get("stack", []):
        items = ""
        for s in st.get("services", []):
            state = svc_state(s["name"], s.get("match"), containers)
            note = f'<small>{e(s["note"])}</small>' if s.get("note") else ""
            items += f'<li><span class="dot sm {state}"></span>{e(s["name"])}{note}</li>'
        stacks += f'<div class="stack"><h4>{e(st["name"])}</h4><ul>{items}</ul></div>'

    # Anything running that lab.toml doesn't list still shows up — the lab moves faster than the inventory.
    if containers:
        listed = [(s.get("match") or s["name"]).lower().replace(" ", "")
                  for st in cfg.get("stack", []) for s in st.get("services", [])]
        def is_listed(c: str) -> bool:
            flat = c.lower().replace("-", "").replace("_", "")
            return any(m in flat or m in c.lower() for m in listed)
        extra = [c for c in containers if not is_listed(c)]
        if extra:
            items = "".join(f'<li><span class="dot sm up"></span>{e(c)}</li>' for c in extra)
            stacks += (f'<div class="stack auto"><h4>Also running</h4><ul>{items}</ul>'
                       f'<small>auto-detected · not yet described</small></div>')

    # ---- jarvis
    jv = cfg.get("jarvis", {})
    pipe = ""
    for i, s in enumerate(jv.get("pipeline", [])):
        pipe += (f'<div class="step"><small class="where">{e(s["where"])}</small><b>{e(s["step"])}</b>'
                 f'<small>{e(s.get("note",""))}</small></div>')
        if i < len(jv["pipeline"]) - 1:
            pipe += '<div class="arrow">→</div>'

    # ---- backups
    warn = int(site.get("restore_warn_days", 90))
    brows = ""
    for b in cfg.get("backup", []):
        d = days_since(b.get("last_restore", ""), today)
        if d is None:
            rs = chip("never restore-tested", "bad")
        elif d > warn:
            rs = chip(f"restore-tested {d} d ago", "warn")
        else:
            note = f" ({b['restore_note']})" if b.get("restore_note") else ""
            rs = chip(f"restore-tested {d} d ago{note}", "ok")
        brows += (f'<tr><td><b>{e(b["name"])}</b><small>{e(b.get("what",""))}</small></td>'
                  f'<td class="flow">{e(b["src"])} <span>→</span> {e(b["dst"])}</td><td>{rs}</td></tr>')
    nbu = cfg.get("backup_notes", {}).get("not_backed_up", [])
    nbu_html = ("<p class='muted small'>Deliberately not backed up: " + e(", ".join(nbu)) + "</p>") if nbu else ""

    # ---- roadmap
    road = "".join(
        f'<li class="r-{e(r.get("status","planned"))}">{chip(r.get("status","planned"), "dash")}{e(r["item"])}</li>'
        for r in cfg.get("roadmap", {}).get("items", []))

    # ---- footer sources
    used = ["hand-kept inventory (lab.toml)"]
    if probes: used.append("TCP probes from the M920q")
    if containers is not None: used.append("docker ps")
    if ts: used.append("tailscale status")
    if prom: used.append("Prometheus")
    links = "".join(f'<a href="{e(l["url"])}">{e(l["label"])}</a>' for l in cfg.get("link", []))
    gen_txt = gen_dt.strftime("%a %b %-d, %Y · %-I:%M %p ") + (live.get("tz") or gen_dt.strftime("%Z"))

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(site["title"])} · state of the lab</title>
<meta name="description" content="{e(site.get("subtitle",""))}">
<link rel="canonical" href="{e(site.get("url",""))}">
<style>{CSS}</style></head>
<body><main>
<nav class="links">{links}</nav>
<header class="top">
  <div><h1>{e(site["title"])}</h1><p class="muted">{e(site.get("subtitle",""))}</p></div>
  <div class="gen"><small>Regenerated on every lab commit + weekly</small><b>{e(gen_txt)}</b></div>
</header>
<div class="summary">{"".join(summary)}</div>

<div class="grid">
<aside>
  <section class="panel"><h2>Networks</h2>{nets}</section>
  <section class="panel good"><h2>Open to the internet</h2><p class="big">Nothing.</p><ul class="tight">{exposure}</ul></section>
  <section class="panel"><h2>How DNS resolves</h2><ul class="tight">{dns}</ul></section>
  <section class="panel"><h2>Power</h2>{ups_html}</section>
  <section class="panel"><h2>Schedules</h2><table class="jobs">{jobs}</table></section>
</aside>

<div class="main">
  <section class="panel"><h2>Path to the internet</h2><div class="chain">{chain}</div><div class="fan"></div>
    <div class="hosts">{cards}</div></section>

  <section class="panel"><h2>M920q service stack</h2>
    <p class="muted small">Docker Compose, deployed from a Git repo that only accepts committed changes · green = container seen running at build time</p>
    <div class="stacks">{stacks}</div></section>

  <section class="panel"><h2>Jarvis</h2><p class="muted small">{e(jv.get("summary",""))}</p>
    <div class="pipe">{pipe}</div><p class="muted small">{e(jv.get("fallback",""))}</p></section>

  <section class="panel"><h2>Backups &amp; restore tests</h2>
    <table class="backups">{brows}</table>{nbu_html}</section>

  <section class="panel"><h2>Roadmap</h2><ul class="road">{road}</ul></section>
</div>
</div>
<footer>Sources: {e(" · ".join(used))}. Tailscale addresses, credentials and domain names are never published.
Built by <code>lab-map</code> · {e(site.get("author",""))}</footer>
</main></body></html>
"""


CSS = r"""
:root{--bg:#0d1117;--panel:#141a22;--line:#263040;--txt:#d6dde6;--mut:#8592a3;--blue:#5aa2ff;--teal:#3ccfbf;
--amber:#f0b44c;--green:#4fd17f;--red:#ff6b6b;--violet:#b58cff;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
*{box-sizing:border-box}html{background:var(--bg)}
body{margin:0;color:var(--txt);font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:1280px;margin:0 auto;padding:28px 20px 40px}
h1{margin:0;font-size:30px;letter-spacing:-.02em}h2{font-size:12px;text-transform:uppercase;letter-spacing:.09em;color:var(--mut);margin:0 0 12px}
h3{margin:0;font-size:16px}h4{margin:0 0 8px;font-size:13px;color:var(--blue)}
small{display:block;color:var(--mut);font-size:12px}.muted{color:var(--mut)}.small{font-size:12px}code{font-family:var(--mono);font-size:12px}
.top{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding-bottom:16px}
.top p{margin:4px 0 0}.gen{text-align:right}.gen b{font-family:var(--mono);font-size:13px}
.summary{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 20px}
.chip{display:inline-block;font:500 11.5px/1 var(--mono);padding:5px 8px;border:1px solid var(--line);border-radius:999px;color:var(--mut);margin:2px 4px 2px 0;white-space:nowrap}
.chip.ok{color:var(--green);border-color:#2b5a3c}.chip.warn{color:var(--amber);border-color:#5e4a22}.chip.bad{color:var(--red);border-color:#5c2c2c}
.chip.teal{color:var(--teal);border-color:#1f5550}.chip.dash{border-style:dashed}
.grid{display:grid;grid-template-columns:300px 1fr;gap:18px}@media(max-width:900px){.grid{grid-template-columns:1fr}.main{order:-1}.gen{text-align:left}}
aside,.main{display:flex;flex-direction:column;gap:18px;min-width:0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
.panel.good{border-color:#2b5a3c}.big{font-size:22px;font-weight:700;color:var(--green);margin:0 0 6px}
.net{display:flex;justify-content:space-between;gap:8px;padding:8px 0 8px 10px;border-left:3px solid var(--blue);margin-bottom:8px}
.net.c-amber{border-color:var(--amber)}.net.c-teal{border-color:var(--teal)}.net.c-violet{border-color:var(--violet)}
.tight{margin:0;padding-left:18px}.tight li{margin:3px 0;color:var(--mut)}
.mini{padding:8px 0;border-bottom:1px solid var(--line)}.mini:last-child{border:0}.mini.planned{opacity:.75}
.jobs{width:100%;border-collapse:collapse;font-size:12.5px}.jobs td{padding:5px 0;border-bottom:1px solid var(--line);vertical-align:top}
.jobs td:first-child{font-family:var(--mono);color:var(--teal);white-space:nowrap;padding-right:10px}
.chain{display:flex;flex-direction:column;align-items:center}
.node{text-align:center;border:1px solid var(--line);border-radius:10px;padding:10px 16px;min-width:280px;background:#10161e}
.node.cloud{border-radius:999px;border-style:dashed}.ports{font-family:var(--mono);margin-top:4px;color:var(--teal)}
.wire,.fan{width:2px;height:20px;background:var(--blue);margin:0 auto}
.hosts{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px;border-top:2px solid var(--blue);padding-top:16px}
.host{border:1px solid var(--line);border-radius:10px;padding:12px;background:#10161e;display:flex;flex-direction:column;gap:6px}
.host header{display:flex;align-items:flex-start;gap:8px}.host header>div{flex:1}.ip{color:var(--blue)}
.state{font:12px var(--mono)}.state.up{color:var(--green)}.state.idle{color:var(--amber)}.state.down{color:var(--red)}.state.unk{color:var(--mut)}
.meta{font-size:12px}.specs{margin:0;padding-left:16px;font-size:12.5px}.specs li{margin:2px 0}
.dot{width:10px;height:10px;border-radius:50%;background:var(--mut);margin-top:5px;flex:none;display:inline-block}
.dot.up{background:var(--green);box-shadow:0 0 8px var(--green)}.dot.idle{background:var(--amber)}.dot.down{background:var(--red)}
.dot.sm{width:7px;height:7px;margin:0 7px 1px 0}
.stacks{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px}
.stack{border:1px solid var(--line);border-radius:10px;padding:10px 12px}.stack ul{list-style:none;margin:0;padding:0}
.stack.auto{border-style:dashed}.stack li{padding:3px 0;font-size:13px}.stack li small{display:inline;margin-left:6px}
.pipe{display:flex;align-items:stretch;gap:8px;flex-wrap:wrap;margin:8px 0}
.step{flex:1;min-width:150px;border:1px solid var(--line);border-radius:10px;padding:10px;background:#10161e}
.where{font-family:var(--mono);color:var(--violet)!important}.arrow{align-self:center;color:var(--mut)}
.backups{width:100%;border-collapse:collapse}.backups td{padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:top}
.flow{font-family:var(--mono);font-size:12px;white-space:nowrap}.flow span{color:var(--blue)}
@media(max-width:640px){.backups td{display:block;border:0;padding:2px 0}.backups tr{display:block;border-bottom:1px solid var(--line);padding:8px 0}}
.road{list-style:none;margin:0;padding:0}.road li{padding:7px 10px;border:1px dashed var(--line);border-radius:8px;margin-bottom:6px}
.road .r-next .chip{color:var(--amber)}.road .r-evaluating .chip{color:var(--violet)}
.links{display:flex;flex-wrap:wrap;gap:6px 18px;margin-bottom:18px;font-size:13px}
.links a{color:var(--blue);text-decoration:none}.links a:hover{text-decoration:underline}
footer{margin-top:24px;color:var(--mut);font-size:12px;border-top:1px solid var(--line);padding-top:12px}
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "lab.toml"))
    ap.add_argument("--out", default=str(HERE / "out" / "index.html"))
    ap.add_argument("--live", help="render from a saved live JSON instead of collecting")
    ap.add_argument("--dump-live", help="save collected live data here")
    ap.add_argument("--no-live", action="store_true")
    a = ap.parse_args()

    cfg = tomllib.loads(Path(a.config).read_text())
    if a.no_live:
        live = None
    elif a.live:
        live = json.loads(Path(a.live).read_text())
    else:
        live = collect(cfg)
    if a.dump_live and live:
        Path(a.dump_live).write_text(json.dumps(live, indent=2))

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    page = render(cfg, live)
    # Belt-and-braces: refuse to publish anything that looks like a tailnet address.
    import re
    if re.search(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b(?!/)", page):
        print("refusing to write: page contains a Tailscale CGNAT address", file=sys.stderr)
        return 2
    out.write_text(page)
    print(f"wrote {out} ({len(page)//1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
