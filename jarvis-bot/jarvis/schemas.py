"""JSON schemas for every tool the model can call (sent with each request)."""
from .config import ACTIONS

TOOLS = [
    {"type": "function", "function": {
        "name": "get_lab_status",
        "description": "Current health of the lab: which monitored hosts are up or down, disk usage per host, and power state of the X570 and T430.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "list_devices",
        "description": "List every device in the lab inventory (NetBox): name, role, model, status and IP. Use this for 'what devices are in the lab', counts, or any question about the whole inventory.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_device_info",
        "description": "Details for ONE specific device in NetBox: role, model, status, IP, tags, and its interfaces with what each one is cabled to. For the whole inventory use list_devices instead.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Device name or part of it, e.g. pve, m920q, flex-25g, dxp2800"}},
            "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "host_metrics",
        "description": "Current CPU %, memory %, root disk %, load, CPU threads and uptime for ONE lab host (x570/vult, t430/pve, nas, m920q). Use this for any how-busy / CPU / RAM / disk / uptime question; do not write PromQL for those.",
        "parameters": {"type": "object", "properties": {
            "host": {"type": "string", "description": "x570, t430, nas or m920q"}},
            "required": ["host"]}}},
    {"type": "function", "function": {
        "name": "query_prometheus",
        "description": "Run a read-only PromQL instant query, ONLY for metrics host_metrics and get_lab_status don't cover (temperatures, network, per-container). Node-exporter jobs: node-exporter-x570, node-exporter-t430, node-exporter-nas, node-exporter-m920q. If Prometheus rejects a query, read the error and fix the query once; don't repeat it.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "PromQL expression"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "lockdown_status",
        "description": "Is the lab locked down right now, since when, and the latest security scan results.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "lockdown_on",
        "description": "Lock the lab down NOW (no approval needed): strict Tailscale policy, threat DNS blocklists, then a full scan posted to Discord.",
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Short reason, e.g. 'Mitch asked' or what looked suspicious"}}}}},
    {"type": "function", "function": {
        "name": "security_scan",
        "description": "Scan the lab for anything out of place: new network devices, new Tailscale machines, new open ports, new containers, unexpected outages, DNS threat blocks. Takes up to a couple of minutes.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "set_reminder",
        "description": "Set a reminder. At that time Jarvis pings Mitch in Discord (push notification on his phone).",
        "parameters": {"type": "object", "properties": {
            "when": {"type": "string", "description": "Local date-time, ISO format, e.g. 2026-11-19T17:30"},
            "text": {"type": "string", "description": "What to remind him about"}}, "required": ["when", "text"]}}},
    {"type": "function", "function": {
        "name": "list_reminders",
        "description": "List pending reminders with their IDs.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "cancel_reminder",
        "description": "Cancel a pending reminder by ID.",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "get_calendar",
        "description": "Events on Mitch's iCloud calendars between two local dates (default: today through 7 days).",
        "parameters": {"type": "object", "properties": {
            "start": {"type": "string", "description": "ISO date or date-time, local"},
            "end": {"type": "string", "description": "ISO date or date-time, local"}}}}},
    {"type": "function", "function": {
        "name": "add_calendar_event",
        "description": "Add an event to Mitch's iCloud calendar. Cannot edit or delete existing events.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "start": {"type": "string", "description": "Local ISO date-time, or a date for all-day"},
            "end": {"type": "string", "description": "Local ISO date-time; default start + 1 hour"},
            "location": {"type": "string"},
            "calendar": {"type": "string", "description": "Calendar name; omit for the default"}},
            "required": ["title", "start"]}}},
    {"type": "function", "function": {
        "name": "list_containers",
        "description": "List Docker containers on the M920q with state and uptime.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_container_logs",
        "description": "Recent log lines from one container on the M920q (secrets are redacted).",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Container name, e.g. n8n, jarvis-voice, adguard"},
            "since_minutes": {"type": "integer", "description": "How far back, default 60"},
            "grep": {"type": "string", "description": "Only lines containing this text (case-insensitive), e.g. 'error'"},
            "lines": {"type": "integer", "description": "Max lines, default 80"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "search_files",
        "description": "Full-text search of documents on Mitch's NAS (PDF, Word, text, Markdown...) and file names. Returns paths and snippets.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "find_files",
        "description": "Find files on the NAS by (part of) their name or folder.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read the text of one NAS file (8000 characters per call; use offset for more).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path as returned by search_files/find_files"},
            "offset": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "get_weather",
        "description": "Current conditions and a 3-day forecast (Fahrenheit, mph). Defaults to home if no location is given.",
        "parameters": {"type": "object", "properties": {
            "location": {"type": "string", "description": "City name, e.g. 'Birmingham, AL'. Omit for home."}}}}},
    {"type": "function", "function": {
        "name": "get_headlines",
        "description": "General latest headlines from Mitch's chosen independent news feeds only. Not for sports scores, a specific event, person or question: use web_search for those.",
        "parameters": {"type": "object", "properties": {
            "count": {"type": "integer", "description": "Headlines per source, default 5"}}}}},
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web (private SearXNG) for anything specific and current: sports scores, a particular event, product, person or fact. Returns titles, URLs and snippets.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "fetch_page",
        "description": "Fetch a public web page and return its readable text (truncated). Only public internet addresses are allowed.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "run_briefing",
        "description": "Run Mitch's daily lab briefing now (the n8n workflow). It posts in Discord when done.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_quick_status",
        "description": "One-call lab health snapshot: monitored hosts up/down, disk usage, power, and every container's state. Use for 'how's the lab' / 'anything wrong'. (Weather and news have their own tools.)",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "request_action",
        "description": "Ask Mitch to approve a state-changing action. Posts Approve/Deny buttons in Discord; nothing happens unless he approves.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "reason": {"type": "string", "description": "One short sentence on why"}},
            "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "get_drives",
        "description": "Every physical drive Scrutiny knows about, per machine: model, type (NVMe/SSD/HDD), capacity, SMART status, temperature, power-on hours. Use for any question about drives, disks, storage hardware or drive health. Covers the X570 (vult), T430 (pve), M920q and NAS; a host that's off shows its last-known drives.",
        "parameters": {"type": "object", "properties": {
            "host": {"type": "string", "description": "Optional: x570/vult, t430/pve, m920q or nas. Omit for all."}}}}},
    {"type": "function", "function": {
        "name": "remember",
        "description": "Save a lasting fact or preference Mitch asked you to remember. It shows up under REMEMBERED in every future conversation.",
        "parameters": {"type": "object", "properties": {
            "fact": {"type": "string", "description": "The fact in one short sentence, e.g. 'Mitch games only in Windows.'"}},
            "required": ["fact"]}}},
    {"type": "function", "function": {
        "name": "forget",
        "description": "Delete a remembered fact by its number from REMEMBERED.",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "search_lab_docs",
        "description": "Search Mitch's homelab repo (READMEs, docs, compose files, configs, scripts, systemd units) for how something in the lab is set up or works: which port/IP/path a service uses, what a script or workflow does, how Lab Up/Down or backups work, where something is configured. Use this instead of guessing about lab setup. Returns excerpts with file paths; name the file you answer from. For documents on the NAS use search_files instead.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to look up, e.g. 'kokoro port', 'how does lab down decide what to shut off'"}},
            "required": ["query"]}}},
]
