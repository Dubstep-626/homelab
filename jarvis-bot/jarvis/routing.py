"""Tool routing: send the model a small core toolset plus only the groups a message plausibly needs.

Fewer tools per request means fewer wrong-tool picks for a 14B model, and room to add more tools (Home
Assistant) later without overloading it. When no group matches, every tool is sent (the old behavior),
so ambiguous messages and short follow-ups ("yes", "and the T430?") never lose a tool they need.
Tools keep a fixed order (core first, then groups in order) so Ollama's prompt cache reuses as much of
the tool section as possible between turns.
"""
import os
import re

from .config import log

# all = every tool every turn (stable prompt prefix, Ollama cache hits); groups = per-message subsets
ROUTING = os.getenv("JARVIS_ROUTING", "all").lower()
from .schemas import TOOLS

CORE = ["get_quick_status", "get_lab_status", "request_action", "web_search", "remember", "forget", "run_briefing"]
GROUPS = {
    "lab": (["list_devices", "get_device_info", "host_metrics", "query_prometheus", "list_containers", "get_container_logs",
             "get_drives", "lockdown_status", "lockdown_on", "security_scan", "search_lab_docs"],
            r"\b(lab|repo|readme|configs?|configur\w*|scripts?|documented|set ?up|how does|server|hosts?|t430|x570|vult|m920q?|nas|proxmox|pve|containers?|docker|logs?|errors?|cpu|ram|"
            r"memory|disks?|drives?|ssds?|hdds?|nvme|storage|gpus?|temps?|temperature of|prometheus|netbox|devices?|"
            r"cabl\w*|plugged|ports?|ip|lockdown|lock (it )?down|unlock|security|scan|intrud\w*|tailscale|network|"
            r"ups|battery|backups?|updates?|uptime|services?|ollama|kokoro|whisper|n8n|kuma|grafana|scrutiny|smart|"
            r"raid|idrac|power(ed)? (on|off)|shut ?down|wake|boot|reboot|running|online|offline|healthy|health)\b"),
    "personal": (["set_reminder", "list_reminders", "cancel_reminder", "get_calendar", "add_calendar_event"],
                 r"\b(remind\w*|calendar|schedule\w*|appointments?|meetings?|events?|agenda|tomorrow|tonight|"
                 r"next (week|month)|(mon|tues|wednes|thurs|fri|satur|sun)day|o'?clock|\d{1,2}(:\d\d)? ?(am|pm)|"
                 r"in \d+ (min|minute|hour)s?)\b"),
    "files": (["search_files", "find_files", "read_file"],
              r"\b(files?|documents?|docs?|pdfs?|folders?|dd214|resume|transcript|find my|where('?s| is) my|"
              r"read (me )?(the|my)|open (the|my)|scan(ned)?)\b"),
    "web": (["get_weather", "get_headlines", "web_search", "fetch_page"],
            r"\b(weather|rain\w*|snow\w*|forecast|cold|hot outside|umbrella|jacket|news|headlines?|search|look (it |that )?up|"
            r"google|latest|recent|announced?|release\w*|price|cost|score|game|who (is|was|won)|what('?s| is) (a|an|the)|"
            r"when (is|was|did)|how (much|many|old|far|long)|website|article|link|url|https?)\b"),
}
_RX = {g: re.compile(rx, re.I) for g, (_tools, rx) in GROUPS.items()}
_BY_NAME = {t["function"]["name"]: t for t in TOOLS}
_ORDER = list(dict.fromkeys(CORE + [n for g in GROUPS.values() for n in g[0]]))   # fixed order, no duplicates
missing = set(_BY_NAME) - set(_ORDER)
if missing:   # a tool added to schemas.py but not to a group would silently vanish from routed requests
    raise RuntimeError(f"routing.py: tools not assigned to CORE or a group: {sorted(missing)}")


def select_tools(text: str) -> list:
    if ROUTING == "all":
        return [_BY_NAME[n] for n in _ORDER]
    groups = [g for g, rx in _RX.items() if rx.search(text)]
    if not groups:
        return [_BY_NAME[n] for n in _ORDER]          # nothing obvious: everything, as before
    wanted = set(CORE).union(*(GROUPS[g][0] for g in groups))
    log.info("routing: %s -> %d tools", "+".join(groups), len(wanted))
    return [_BY_NAME[n] for n in _ORDER if n in wanted]
