"""Proactive pings: drive health, weekly-report diff, vult services."""
import asyncio
import json
import os
import re

from .config import CHANNEL_ID, LAB_REPORT, OWNER_ID, SCRUTINY, T, log
from .dclient import client
from . import lab_actions, lab_state, net


# --- Proactive pings: lab health changes that Alertmanager/Kuma don't cover ----------------------------
# Template messages (no model needed, so they work while vult is off). Each check keeps a baseline in
# /data/watch.json and only speaks when something CHANGES; the first run after a restart is silent.
WATCH_FILE = os.getenv("WATCH_FILE", "/data/watch.json")
WATCH_EVERY = int(os.getenv("WATCH_EVERY_S", "600"))         # vult services + weekly report diff
DRIVE_EVERY = int(os.getenv("WATCH_DRIVES_EVERY_S", "3600"))  # Scrutiny detail calls are heavier on the NAS
VULT = os.getenv("VULT_IP", "192.168.0.24")
VOICE_HEALTH = os.getenv("VOICE_HEALTH_URL", "http://jarvis-voice:8098")
NVME_WATCH = ("media_errors", "critical_warning")
ATA_WATCH = {"5": "reallocated sectors", "187": "uncorrectable errors", "197": "pending sectors", "198": "offline uncorrectable"}
last_activity = {"t": 0.0}   # last time Mitch talked to Jarvis (Discord or voice); lab-report's idle check reads it


def _watch_load() -> dict:
    try:
        with open(WATCH_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _watch_save(st: dict):
    tmp = WATCH_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, WATCH_FILE)


async def ping(text: str, urgent: bool = False):
    ch = client.get_channel(CHANNEL_ID)
    if not ch:
        return
    try:
        await ch.send((f"<@{OWNER_ID}> " if urgent else "") + text[:1900])
        log.info("ping: %s", text[:120])
    except Exception as e:
        log.warning("ping failed: %s", e)


async def _drive_counters(wwn: str) -> dict:
    """Watched SMART counters for one drive from Scrutiny's details API; {} if unavailable."""
    try:
        d = await net.http_json("GET", f"{SCRUTINY}/api/device/{wwn}/details", timeout=T(20))
        res = (d.get("data") or {}).get("smart_results") or []
        attrs = (res[0] if res else {}).get("attrs") or {}
    except Exception:
        return {}
    out = {}
    for k in NVME_WATCH:
        if isinstance(attrs.get(k), dict) and isinstance(attrs[k].get("value"), (int, float)):
            out[k] = attrs[k]["value"]
    for k, label in ATA_WATCH.items():
        a = attrs.get(k)
        if isinstance(a, dict) and isinstance(a.get("raw_value"), (int, float)):
            out[label] = a["raw_value"]
    return out


async def watch_drives(st: dict, first: bool):
    d = (await net.http_json("GET", f"{SCRUTINY}/api/summary", timeout=T(20))).get("data", {}).get("summary", {})
    names = {"pve": "T430", "": "NAS", "vult": "X570", "m920q": "M920q"}
    old = st.setdefault("drives", {})
    for wwn, v in d.items():
        dev = v.get("device", {})
        host = names.get(dev.get("host_id") or "", dev.get("host_id"))
        label = f"{host} {dev.get('device_name')} ({dev.get('model_name')})"
        status = dev.get("device_status", 0)
        counters = await _drive_counters(wwn)
        prev = old.get(wwn)
        old[wwn] = {"status": status, "counters": counters}
        if first or prev is None:
            continue
        if status > prev.get("status", 0):
            if status & 1:
                await ping(f"🚨 Sir, {label} is now FAILING its own SMART check. Back up what's on it and plan the swap.", urgent=True)
            else:
                await ping(f"⚠️ Sir, {label} just crossed one of Scrutiny's warning thresholds. Not failing, but it's started complaining; worth a look in Scrutiny.")
        elif status < prev.get("status", 0):
            await ping(f"✅ {label} is back to a clean bill of health in Scrutiny.")
        for k, val in counters.items():
            before = (prev.get("counters") or {}).get(k)
            if before is not None and val > before:
                await ping(f"⚠️ {label}: {k} went from {before} to {val}, sir. That number only goes one direction.",
                           urgent=(k != "media_errors" or val - before >= 5))


async def watch_report(st: dict, first: bool):
    last = await net.http_json("GET", f"{LAB_REPORT}/last", timeout=T(10))
    t, items = last.get("time"), [str(a) for a in (last.get("attention") or [])]
    prev = st.get("report")
    st["report"] = {"time": t, "attention": items}
    if first or not prev or not t or t == prev.get("time"):
        return
    # compare with numbers blanked, so "9 media errors" -> "12 media errors" isn't "new" (the drive watch covers growth)
    key = lambda a: re.sub(r"\d+", "#", a)
    before = {key(a) for a in prev.get("attention", [])}
    new = [a for a in items if key(a) not in before]
    gone = [a for a in prev.get("attention", []) if key(a) not in {key(x) for x in items}]
    if new:
        await ping("📋 New in this week's report, sir:\n" + "\n".join(f"• {a[:180]}" for a in new[:8])
                   + (f"\n(and {len(gone)} item(s) from last week resolved)" if gone else ""))
    elif gone and not items:
        await ping("📋 Weekly report is clean: everything from last week is resolved. Disconcerting, really.")


async def _up(url: str) -> bool:
    try:
        async with net.session.get(url, timeout=T(4)) as r:
            return r.status == 200
    except Exception:
        return False


async def watch_vult(st: dict, first: bool):
    """Ollama / Kokoro / GPU speech-to-text / reranker on vult, only while vult is in Fedora and not gaming."""
    parts = lab_state._state_cache.get("parts")
    p = (parts[0] if parts else None) or await lab_actions.lab_power() or {}
    v = st.setdefault("vult", {"fedora_checks": 0, "down": []})
    if p.get("x570") != "Up" or await lab_actions.gaming_mode():
        v["fedora_checks"] = 0
        return
    v["fedora_checks"] += 1
    if v["fedora_checks"] < 2:          # give a fresh boot one interval to start everything
        return
    checks = {"Ollama (my brain)": await lab_actions.ollama_up(),
              "Kokoro (my voice)": await _up(f"http://{VULT}:8880/v1/audio/voices"),
              "GPU speech-to-text": await _up(f"http://{VULT}:8010/health"),
              "Doc-search reranker": await _up(f"http://{VULT}:8011/health")}
    down = sorted(k for k, ok in checks.items() if not ok)
    was = set(v.get("down", []))
    v["down"] = down
    if first:
        return
    for k in down:
        if k not in was:
            await ping(f"⚠️ {k} isn't answering on the X570, sir, though the machine itself is up."
                       + (" I'll be thinking on the CPU fallback, which is to say slowly." if "Kokoro" in k or "speech" in k else ""))
    for k in was - set(down):
        await ping(f"✅ {k} is back on the X570.")


async def watcher_loop():
    await asyncio.sleep(120)            # let STATE warm up after a restart
    st = _watch_load()
    first = not st                      # brand-new baseline: record, don't ping
    last_drive = 0.0
    while True:
        loop = asyncio.get_running_loop()
        for name, fn in (("report", watch_report), ("vult", watch_vult)):
            try:
                await fn(st, first)
            except Exception as e:
                log.warning("watch %s failed: %s", name, e)
        if loop.time() - last_drive >= DRIVE_EVERY:
            try:
                await watch_drives(st, first or "drives" not in st)
                last_drive = loop.time()
            except Exception as e:
                log.warning("watch drives failed: %s", e)
        try:
            _watch_save(st)
        except OSError as e:
            log.warning("watch state save failed: %s", e)
        first = False
        await asyncio.sleep(WATCH_EVERY)
