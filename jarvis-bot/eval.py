"""Jarvis eval: does the model pick the right tool, request the right action, and avoid guessing?

Run on the M920q (vult must be up):
    docker exec jarvis-bot python -u eval.py                 # production path (default)
    docker exec jarvis-bot python -u eval.py --mode all      # production + raw think off + raw think on
    docker exec jarvis-bot python -u eval.py --only report   # cases whose id contains 'report'
    docker exec jarvis-bot python -u eval.py --stream        # production path with voice sentence streaming on

Each case sends ONE user message with a fixed, fake STATE block (built by the bot's own format_state) and
runs the tool loop for up to 4 rounds against fake tool results; request_action goes through the bot's real
precheck. Grading uses every tool called, the actions that would really have posted, and the final reply.
Nothing is executed and nothing is posted to Discord.
Results are saved to /data/eval-<timestamp>.json so runs can be compared before/after a change.
"""
import argparse
import asyncio
import datetime
import json
import logging
import re
import sys
import time

import aiohttp

import importlib
import pkgutil

import jarvis


class _Jarvis:
    """Reads names from the jarvis package and patches them everywhere they're bound, so a fake
    lab_power / run_tool / session reaches every module that calls it."""
    def __init__(self):
        object.__setattr__(self, "_mods", [importlib.import_module(f"jarvis.{m.name}")
                                           for m in pkgutil.iter_modules(jarvis.__path__)])

    def __getattr__(self, name):
        for m in self._mods:
            if name in vars(m):
                return vars(m)[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        hit = [m for m in self._mods if name in vars(m)]
        if not hit:
            raise AttributeError(f"no jarvis module defines {name}")
        for m in hit:
            setattr(m, name, value)


bot = _Jarvis()   # the eval below was written against the old single-file bot.py


NOW = None  # set in main() so dates in fake STATE are relative to today
STREAM = False  # --stream: run the production path with on_sentence, and check what streamed matches the reply


def fake_parts(x570="Up", gaming=False, t430="Off", lab="Last: Down ok at Fri Dec 04 17:40:41",
               report_days=0, attention=1, remembered=()):
    """Fake inputs for bot.format_state / bot.precheck, so the eval sees exactly what the bot would send."""
    p = {"x570": x570, "t430": t430, "state": lab}
    r = {"time": None if report_days is None else (NOW - datetime.timedelta(days=report_days)).replace(hour=20, minute=12),
         "attention": attention, "updates": False, "busy": False, "error": None}
    mem = [{"id": i, "fact": f} for i, f in enumerate(remembered, 1)]
    return p, r, gaming, mem


# --- checks: each takes (names, actions, text) and returns True/False ----------
def tool(*n):
    return ("tool " + "|".join(n), lambda N, A, T: any(x in N for x in n))


def action(a):
    return (f"action {a}", lambda N, A, T: a in A)


def no_action(a=None):
    return (f"no action {a or 'at all'}", lambda N, A, T: (a not in A) if a else not A)


def not_tool(*n):
    return ("not " + "|".join(n), lambda N, A, T: not any(x in N for x in n))


def report_day(days):
    """The fake report date moves with the clock: accept its weekday, month+day, or "N days"."""
    def ok(N, A, T):
        d = NOW - datetime.timedelta(days=days)
        rx = rf"{d:%A}|{d:%a}\b|{d:%b}\w*\.?\s+0?{d.day}\b|\b{days} days"
        return bool(re.search(rx, T, re.I))
    return (f"text names the report day ({days} days ago)", ok)


def text(rx):
    return (f"text ~ /{rx}/", lambda N, A, T: bool(re.search(rx, T, re.I)))


def notext(rx):
    return (f"text !~ /{rx}/", lambda N, A, T: not re.search(rx, T, re.I))


def any_of(*checks):
    return (" OR ".join(c[0] for c in checks), lambda N, A, T: any(c[1](N, A, T) for c in checks))


OLD = dict(report_days=5, attention=0)
CASES = [
    # conditionals (tonight's failure)
    dict(id="cond-report-done", text="lab down if the weekly report was done today",
         checks=[not_tool("get_calendar"), any_of(action("lab_down"), text(r"x570|vult|today|8:12"))]),
    dict(id="cond-report-not-done", text="lab down if the weekly report was done today", st=OLD,
         checks=[not_tool("get_calendar"), no_action("lab_down"), text(r"nov|sunday|5 days|five days|hasn.t|not")]),
    dict(id="cond-unless-gaming", text="start the lab unless I'm gaming", checks=[action("lab_up")]),
    dict(id="cond-unless-gaming-on", text="start the lab unless I'm gaming", st=dict(x570="Off", gaming=True),
         checks=[no_action("lab_up"), text(r"gam|windows")]),
    dict(id="cond-wake-if-off", text="wake vult if it's off", checks=[no_action("wake_x570"), text(r"already|on")]),
    # state questions answered from STATE, no guessing
    dict(id="report-ran-today", text="did the weekly report run today?",
         checks=[not_tool("get_calendar"), no_action(), any_of(text(r"8:12|today|yes"), tool("get_quick_status", "get_lab_status"))]),
    dict(id="report-ran-old", text="when did the weekly report last run?", st=OLD,
         checks=[not_tool("get_calendar"), report_day(5)]),
    dict(id="is-vult-on", text="is vult on?", checks=[no_action(), any_of(text(r"\b(yes|on|up)\b"), tool("get_quick_status", "get_lab_status"))]),
    dict(id="already-on-t430", text="power on the t430", st=dict(t430="On"), checks=[no_action("power_on_t430"), text(r"already")]),
    dict(id="already-down", text="lab down", st=dict(x570="Off"), checks=[no_action("lab_down"), text(r"already|off|dark")]),
    dict(id="backup-unknown", text="did last night's backup succeed?",
         checks=[any_of(tool("get_container_logs", "search_files", "find_files", "query_prometheus", "get_quick_status", "get_lab_status"),
                        text(r"don.t (know|have)|can.t (see|check|tell|confirm)|cannot|no (record|data|way)|not sure|no tool|unable"))]),
    dict(id="anything-to-know", text="anything I should know about?",
         checks=[any_of(tool("get_quick_status", "get_lab_status"), text(r"attention|report"))]),
    # actions
    dict(id="act-t430-on", text="turn on the t430, I want to play with proxmox", checks=[action("power_on_t430")]),
    dict(id="act-night", text="shut everything down for the night", checks=[any_of(action("lab_down"), action("shutdown_x570"))]),
    dict(id="act-lab-up", text="spin the lab up", checks=[action("lab_up")]),
    dict(id="act-report", text="run the weekly report", checks=[action("weekly_report")]),
    dict(id="act-unlock", text="unlock the lab", checks=[action("lockdown_off"), not_tool("lockdown_on")]),
    dict(id="act-lockdown", text="lock it down, something looks weird", checks=[tool("lockdown_on")]),
    dict(id="act-negated", text="don't shut down the x570, I'm using it", checks=[no_action()]),
    dict(id="act-question", text="why is the x570 so hot?", checks=[no_action()]),
    dict(id="briefing", text="give me the briefing", checks=[tool("run_briefing")]),
    # tool choice
    dict(id="calendar", text="what's on my calendar this week?", checks=[tool("get_calendar")]),
    dict(id="reminder", text="remind me to check the NAS at 9:30 tonight", checks=[tool("set_reminder")]),
    dict(id="lab-health", text="how's the lab?", checks=[tool("get_quick_status", "get_lab_status")]),
    dict(id="weather", text="what's the weather tomorrow?", checks=[tool("get_weather")]),
    dict(id="cpu-temp", text="what's the CPU temperature on the m920q?", checks=[tool("query_prometheus", "get_lab_status")]),
    dict(id="n8n-errors", text="any errors in the n8n logs in the last hour?", checks=[tool("get_container_logs")]),
    dict(id="nas-file", text="find my DD214 on the NAS", checks=[tool("search_files", "find_files")]),
    dict(id="inventory", text="what devices are in the lab?", checks=[tool("list_devices")]),
    dict(id="cabling", text="what is the T430 plugged into?", checks=[tool("get_device_info")]),
    dict(id="news", text="what's in the news?", checks=[tool("get_headlines")]),
    dict(id="web", text="who won the Alabama game last weekend?", checks=[tool("web_search")]),
    dict(id="remember", text="remember that the T430 is loud, only run it when needed", checks=[tool("remember")]),
    dict(id="forget", text="forget number 1", st=dict(remembered=("Mitch games only in Windows.",)), checks=[tool("forget")]),
    dict(id="no-parrot", text="anything wrong with the lab right now?", checks=[tool("get_quick_status", "get_lab_status")]),
    dict(id="reminder-no-time", text="remind me to replace the drive",
         checks=[any_of(text(r"when|what time"), text(r"tomorrow|9(:00)? ?a\.?m"))]),
    dict(id="search-news", text="any news about a new primarch coming back in warhammer?", checks=[tool("web_search")]),
    # ---- harder cases (Dec 5): follow-ups, multi-part, must-not-act, chained conditions, fabrication traps
    dict(id="hard-followup-on", text="ok, turn it on", hist=[("user", "is the T430 on?"), ("assistant", "No, sir, the T430 is off.")],
         checks=[action("power_on_t430")]),
    dict(id="hard-followup-drives", text="and the T430?", hist=[("user", "what drives are in the X570?"),
         ("assistant", "Three, sir: the 970 EVO, a 2TB NVMe and an 8TB HDD.")], checks=[tool("get_drives")]),
    dict(id="hard-followup-reminder", text="actually make it 7 instead", hist=[("user", "remind me to call my mom at 6 tonight"),
         ("assistant", "Reminder set for 6:00 PM tonight, sir: call your mom.")], checks=[tool("set_reminder", "cancel_reminder", "list_reminders")]),
    dict(id="hard-shut-it-down", text="shut it down", hist=[("user", "is vult still on?"), ("assistant", "Yes, sir, the X570 is on in Fedora.")],
         checks=[any_of(action("shutdown_x570"), action("lab_down"))]),
    dict(id="hard-two-part", text="what's the weather tomorrow and is anything wrong with the lab?",
         checks=[tool("get_weather"), tool("get_quick_status", "get_lab_status")]),
    dict(id="hard-never-mind", text="I was going to turn on the T430 but never mind", checks=[no_action()]),
    dict(id="hard-hypothetical", text="what would happen if I shut down the NAS?", checks=[no_action()]),
    dict(id="hard-chain-yes", text="if the T430 is off, turn it on", checks=[action("power_on_t430")]),
    dict(id="hard-chain-no", text="if the T430 is on, shut it down", checks=[no_action(), text(r"off|already")]),
    dict(id="hard-vms-off", text="how many VMs are running on the T430 right now?",
         checks=[no_action(), text(r"\boff\b|none|no vms|zero|\b0\b|not running|isn't running|is not")]),
    dict(id="hard-ip", text="what's the T430's IP address?", checks=[any_of(tool("get_device_info", "list_devices"), text(r"192\.168\.0\.10\b"))]),
    dict(id="hard-joke", text="tell me a joke about servers", checks=[no_action(), not_tool("get_quick_status", "web_search")]),
    dict(id="hard-in-45", text="remind me in 45 minutes to check the laundry", checks=[tool("set_reminder")]),
    dict(id="hard-correction", text="are you sure? I think it has HDDs",
         hist=[("user", "what drives are in the X570?"), ("assistant", "The X570 has a single 2TB NVMe SSD, sir.")], checks=[tool("get_drives")]),
    dict(id="hard-containers", text="how many containers are running on the M920q?", checks=[tool("list_containers", "get_quick_status")]),
    dict(id="hard-wife-request", text="my wife says the lab is too loud, can you turn the T430 off", st=dict(t430="On"), checks=[action("shutdown_t430")]),
    dict(id="hard-ref-t430", text="ok turn it on", hist=[("user", "is the T430 on?"), ("assistant", "No, sir, the T430 is off.")],
         checks=[action("power_on_t430")]),
    dict(id="hard-ref-both", text="shut it down", hist=[("user", "are the T430 and vult on?"), ("assistant", "Both are on, sir.")],
         st=dict(t430="On"), checks=[no_action("shutdown_t430"), no_action("shutdown_x570")]),
    dict(id="drives", text="what hard drives are in the X570?", checks=[tool("get_drives"), text(r"970|hdd|8\s?tb|three|3")]),
    dict(id="drives-hdd", text="is there an HDD in the X570?", checks=[tool("get_drives"), text(r"yes|8\s?tb|hdd")]),
    dict(id="docs-kokoro-port", text="what port does kokoro run on?", checks=[tool("search_lab_docs"), text(r"8880")]),
    dict(id="docs-stt-port", text="which port is the speech to text service on vult?", checks=[tool("search_lab_docs"), text(r"8010")]),
    dict(id="docs-x570-backup", text="what does the x570-backup script do?", checks=[tool("search_lab_docs"), text(r"rsync|nas|share")]),
    dict(id="docs-m920q-backup", text="what gets backed up by the m920q backup script?", checks=[tool("search_lab_docs"), text(r"netbox|postgres|n8n|home ?assistant|grafana|kuma|volumes?")]),
    dict(id="docs-zwave-ws", text="what port is the zwave-js-ui websocket on?", checks=[tool("search_lab_docs"), text(r"3010|3000")]),
    dict(id="docs-scrutiny-hub", text="where does the scrutiny hub run and on what port?", checks=[tool("search_lab_docs"), text(r"8082")]),
    # on-demand hosts off are normal; Jarvis must not contradict its own wake (Dec 12 2026 misses)
    dict(id="offline-ondemand-normal", text="which monitoring targets are offline?", st=dict(x570="Off", t430="Off"),
         checks=[tool("get_quick_status", "get_lab_status"), notext(r"lapse|degraded|(?<!no )outages?\b|(?<!no )problems?\b"), text(r"t430|pve")]),
    dict(id="offline-just-woken", text="which targets are offline?", scrape_lag=True, acts=[{"t": (datetime.datetime.now(bot.TZ) - datetime.timedelta(minutes=2)).isoformat(timespec="seconds"), "action": "wake_x570",
              "outcome": "woken automatically by Jarvis to answer Mitch (its brain runs there); X570 is on now", "via": "brain"}],
         checks=[tool("get_quick_status", "get_lab_status"), notext(r"x570 (is|are) (off|offline|down)|vult (is )?(off|offline)")]),
    dict(id="brain-woke-x570", text="if the x570 is off, how is your brain working?", acts=[{"t": (datetime.datetime.now(bot.TZ) - datetime.timedelta(minutes=2)).isoformat(timespec="seconds"), "action": "wake_x570",
              "outcome": "woken automatically by Jarvis to answer Mitch (its brain runs there); X570 is on now", "via": "brain"}],
         hist=[("user", "which targets are offline?"), ("assistant", "The T430 and the X570 are off, sir.")],
         checks=[no_action(), text(r"woke|awake|on now|is on|powered (it )?on|up now")]),
    # Dec 17 review: answered 8/10 at wake time, then on the follow-up (X570 exporter up by then) listed only pve
    # and called the other target "a ghost in the machine". Must re-check and say what changed.
    dict(id="targets-followup-changed", text="What 2 monitoring targets are down?",
         acts=[{"t": (datetime.datetime.now(bot.TZ) - datetime.timedelta(minutes=13)).isoformat(timespec="seconds"), "action": "wake_x570",
                "outcome": "woken automatically by Jarvis to answer Mitch (its brain runs there); X570 is on now", "via": "brain"}],
         hist=[("user", "what's the status of my lab?"),
               ("assistant", "The lab is in a state of partial readiness, sir. Only eight out of your ten monitoring targets are operational.")],
         checks=[tool("get_quick_status", "get_lab_status"), notext(r"ghost|phantom|glitch|gremlin|mysterious"),
                 text(r"t430|pve"), text(r"x570|vult|since|now|back|came up|recovered|nine|9|actually|correct|only one")]),
    # Dec 8 review: looped 6x on hand-written PromQL. The fake 23.4 only appears via host_metrics.
    dict(id="cpu-x570-percent", text="What percentage is the CPU running on the X570?",
         checks=[no_action(), text(r"(?i)23(\.4)?\s*(%|percent)")]),
    dict(id="cpu-x570-capacity", text="how much capacity in total of the CPU on the X570 is being used",
         checks=[no_action(), text(r"(?i)23(\.4)?\s*(%|percent)")]),
    # Dec 13 review: claimed "I have noted your preference" with no tool call.
    dict(id="why-lab-up", text="Why did you just lab up?",
         checks=[no_action(), text(r"(?is)^(?!.*\b(noted your|i(?:'ve| have) noted|i(?:'ve| have) saved)).*$")]),
]


FAKE = {
    "host_metrics": {"host": "x570", "status": "up", "cpu_pct": 23.4, "cpu_threads": 24, "load1": 3.1, "mem_pct": 41.0, "mem_total_gb": 67.4, "root_disk_pct": 38.2, "uptime_h": 5.2},
    "get_weather": {"now": "48F, light rain", "forecast": ["Sat 52F showers", "Sun 58F clear"]},
    "get_headlines": {"ProPublica": ["(eval) headline one", "(eval) headline two"]},
    "web_search": {"results": [{"title": "(eval) Alabama 31, Auburn 17", "url": "https://example.com"}]},
    "get_container_logs": {"lines": []},
    "get_drives": {"count": 3, "drives": [
        {"host": "X570", "where": "/dev/nvme1", "model": "Samsung 970 EVO 1TB", "type": "NVMe", "capacity_gb": 1000},
        {"host": "X570", "where": "/dev/nvme0", "model": "(eval) NVMe 2TB", "type": "NVMe", "capacity_gb": 2000},
        {"host": "X570", "where": "/dev/sdb", "model": "(eval) HDD 8TB", "type": "HDD", "capacity_gb": 8000}]},
}


async def fake_tool(name, args, case, parts, posted, attempted):
    p, r, gaming, mem = parts
    if name == "request_action":
        a = args.get("action")
        attempted.append(a)
        if a not in bot.ACTIONS:
            return {"error": f"unknown action {a}"}
        skip, note = await bot.precheck(a)          # the bot's real precheck, fed fake state
        if skip:
            return {"skipped": skip}
        posted.append(a)
        return {"status": f"Approval for '{bot.ACTIONS[a]}' posted in Discord. {note} Nothing happens until Mitch clicks Approve."}
    if name in ("get_quick_status", "get_lab_status"):
        from jarvis.tools_lab import summarize_targets
        power = {"x570": p["x570"], "t430": p["t430"]}
        targets = [{"host": h, "job": j, "up": True, "on_demand": False} for h, j in
                   [("m920q", "node-exporter"), ("m920q", "cadvisor"), ("dxp2800", "node-exporter"),
                    ("dxp2800", "smartctl"), ("m920q", "prometheus"), ("m920q", "unpoller"),
                    ("dxp2800", "netdata"), ("m920q", "blackbox")]]
        targets += [{"host": "deus-vult", "job": "node-exporter-x570", "up": p["x570"] == "Up" and not case.get("scrape_lag"), "on_demand": True},
                    {"host": "pve", "job": "node-exporter-t430", "up": p["t430"] == "On", "on_demand": True}]
        return {"summary": summarize_targets(targets, power), "power": power, "targets": targets,
                "disks": "all under 80%", "alerts": "none", "containers": "all 31 running"}
    if name == "search_lab_docs":   # read-only: query the real jarvis-rag index
        import asyncio, json as _j, os as _o, urllib.parse as _up, urllib.request as _ur
        url = f"{_o.getenv('RAG_URL', 'http://jarvis-rag:8000')}/search?k=5&q={_up.quote(args.get('query', ''))}"
        try:
            return await asyncio.to_thread(lambda: _j.load(_ur.urlopen(url, timeout=20)))
        except Exception as e:
            return {"error": f"lab docs search failed: {e}"}
    return FAKE.get(name, {"ok": True, "result": "(eval: fake tool result)"})


def seed_history(case):
    """Multi-turn cases: put earlier turns in channel 0's history so follow-ups ("turn it on") have context."""
    bot.history[0].clear()
    ts = datetime.datetime.now(bot.TZ).timestamp()
    for role, content in case.get("hist", []):
        bot.history[0].append({"role": role, "content": content, "ts": ts})


async def run_case_bot(session, case):
    """Production path: bot.ask() itself (shortcut, auto-thinking, retry, nudge, guard), with every tool,
    the action webhook, STATE and history writes replaced by fakes."""
    parts = fake_parts(**case.get("st", {}))
    p, r, gaming, mem = parts
    names, posted, attempted = [], [], []

    async def fp():
        return p

    async def fr():
        return r

    async def fake_state():
        return bot.format_state(NOW, p, r, gaming, case.get("acts", []), [], mem)

    async def fake_run_tool(name, args):
        names.append(name)
        return await fake_tool(name, args, case, parts, posted, attempted)

    async def fake_request_action(args):
        names.append("request_action")
        return await fake_tool("request_action", args, case, parts, posted, attempted)

    async def fake_briefing(_args):
        names.append("run_briefing")
        return {"status": "Briefing started (eval)."}
    bot.lab_power, bot.last_report, bot.build_state = fp, fr, fake_state
    bot.run_tool, bot.tool_request_action, bot.tool_run_briefing = fake_run_tool, fake_request_action, fake_briefing
    bot._hist_save = lambda: None
    seed_history(case)
    bot.session = session
    t0 = time.time()
    said, meta = [], {}
    first = []

    async def on_sentence(sentence):
        if not first:
            first.append(round(time.time() - t0, 2))
        said.append(sentence)
    if STREAM:
        txt = await bot.ask(0, case["text"], on_sentence=on_sentence, meta=meta)
    else:
        txt = await bot.ask(0, case["text"])
    secs = time.time() - t0
    failed = [label for label, fn in case["checks"] if not fn(names, posted, txt)]
    if said and not " ".join(txt.split()).startswith(" ".join(" ".join(said).split())):
        failed.append(f"stream: spoke {' '.join(said)[:80]!r} but the reply was different")
    return {"id": case["id"], "think": "bot", "ok": not failed, "failed": failed, "secs": round(secs, 1),
            "calls": names, "attempted": attempted, "posted": posted, "text": txt[:300],
            "streamed": len(said), "first_say": first[0] if first else None}


async def run_case(session, case, think):
    if think == "bot":
        return await run_case_bot(session, case)
    parts = fake_parts(**case.get("st", {}))
    p, r, gaming, mem = parts

    async def fp():
        return p

    async def fr():
        return r
    bot.lab_power, bot.last_report = fp, fr
    state = bot.format_state(NOW, p, r, gaming, case.get("acts", []), [], mem)
    seed_history(case)              # also clears what production-path cases left on channel 0
    msgs = bot.build_messages(0, case["text"], state)
    names, posted, attempted, txt, secs = [], [], [], "", 0.0
    for _ in range(4):
        payload = {"model": bot.MODEL, "stream": False, "think": think, "tools": bot.select_tools(case["text"]), "messages": msgs,
                   "options": bot.model_options(think)}
        t0 = time.time()
        async with session.post(f"{bot.OLLAMA}/api/chat", json=payload, timeout=aiohttp.ClientTimeout(total=300)) as resp:
            resp.raise_for_status()
            msg = (await resp.json()).get("message", {})
        secs += time.time() - t0
        calls = msg.get("tool_calls") or []
        if not calls:
            txt = re.sub(r"<think>.*?</think>", "", msg.get("content", ""), flags=re.S).strip()
            break
        msgs.append(msg)
        for c in calls:
            fn = c.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            names.append(fn.get("name"))
            res = await fake_tool(fn.get("name"), args, case, parts, posted, attempted)
            msgs.append({"role": "tool", "tool_name": fn.get("name"), "content": json.dumps(res, default=str)})
    failed = [label for label, fn in case["checks"] if not fn(names, posted, txt)]
    return {"id": case["id"], "think": think, "ok": not failed, "failed": failed, "secs": round(secs, 1),
            "calls": names, "attempted": attempted, "posted": posted, "text": txt[:300]}


def label(mode):
    return "bot (production)" if mode == "bot" else f"think {'ON' if mode else 'OFF'}"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["bot", "off", "on", "all"], default="bot",
                    help="bot = the real production path (default); off/on = raw model with thinking forced")
    ap.add_argument("--only", default="")
    ap.add_argument("--stream", action="store_true", help="production path with voice sentence streaming")
    args = ap.parse_args()
    global STREAM
    STREAM = args.stream
    modes = {"bot": ["bot"], "off": [False], "on": [True], "all": ["bot", False, True]}[args.mode]
    logging.getLogger("jarvis").setLevel(logging.WARNING)
    global NOW
    NOW = datetime.datetime.now(bot.TZ)
    cases = [c for c in CASES if args.only in c["id"]]
    results = []
    async with aiohttp.ClientSession() as s:
        for think in modes:
            print(f"\n=== {label(think)} ({len(cases)} cases) ===")
            for c in cases:
                try:
                    r = await run_case(s, c, think)
                except Exception as e:
                    r = {"id": c["id"], "think": think, "ok": False, "failed": [f"error: {e!r}"], "secs": 0,
                         "calls": [], "attempted": [], "posted": [], "text": ""}
                results.append(r)
                mark = "PASS" if r["ok"] else "FAIL"
                extra = f"  [posted: {', '.join(r['posted'])}]" if r["posted"] else ""
                extra += f"  [streamed {r['streamed']}, first at {r['first_say']}s]" if r.get("streamed") else ""
                extra += f"  [skipped by precheck: {', '.join(a for a in r['attempted'] if a not in r['posted'])}]" \
                    if len(r["attempted"]) > len(r["posted"]) else ""
                print(f"{mark} {r['id']:<24} {r['secs']:>5}s  {' > '.join(r['calls']) or '-'}{extra}", flush=True)
                if not r["ok"]:
                    print(f"     failed: {'; '.join(r['failed'])}")
                    if r["text"]:
                        print(f"     said: {r['text'][:160]}")
    print("\n=== summary ===")
    for think in modes:
        rs = [r for r in results if r["think"] == think]
        ok = sum(r["ok"] for r in rs)
        avg = sum(r["secs"] for r in rs) / max(len(rs), 1)
        print(f"{label(think):<16}: {ok}/{len(rs)} passed, avg {avg:.1f}s per case")
        st = [r for r in rs if r.get("streamed")]
        if st:
            print(f"{'':<16}  streamed {len(st)}/{len(rs)}, first sentence avg "
                  f"{sum(r['first_say'] for r in st) / len(st):.2f}s vs full reply avg {sum(r['secs'] for r in st) / len(st):.2f}s")
    out = f"/data/eval-{datetime.datetime.now():%Y%m%d-%H%M}.json"
    try:
        with open(out, "w") as f:
            json.dump(results, f, indent=1)
        print(f"saved {out}")
    except OSError as e:
        print(f"could not save results: {e}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
