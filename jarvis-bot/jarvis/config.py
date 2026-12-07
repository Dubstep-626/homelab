"""Environment-driven settings, logging setup and the shared timeout helper."""
from zoneinfo import ZoneInfo
import aiohttp
import logging
import os


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("jarvis")

TOKEN = os.environ["DISCORD_BOT_TOKEN"]
CHANNEL_ID = int(os.environ["JARVIS_CHANNEL_ID"])
OWNER_ID = int(os.environ["JARVIS_OWNER_ID"])
NB_TOKEN = os.environ["NETBOX_TOKEN"]
OLLAMA = os.getenv("OLLAMA_URL", "http://192.168.0.24:11434")
MODEL = os.getenv("OLLAMA_MODEL", "gemma4:12b")
PROM = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
NETBOX = os.getenv("NETBOX_URL", "http://netbox:8080")
CONTROL = os.getenv("CONTROL_API_URL", "http://control-api:5000")
ACTION_HOOK = os.getenv("N8N_ACTION_WEBHOOK", "http://n8n:5678/webhook/jarvis-action")
BRIEFING_HOOK = os.getenv("N8N_BRIEFING_WEBHOOK", "http://n8n:5678/webhook/jarvis-briefing")
N8N_HOOK_TOKEN = os.getenv("N8N_HOOK_TOKEN", "")


class _SkipHealthChecks(logging.Filter):
    def filter(self, record):
        return "/brain" not in record.getMessage()


logging.getLogger("aiohttp.access").addFilter(_SkipHealthChecks())
SEARXNG = os.getenv("SEARXNG_URL", "http://searxng:8080")
HOME = {"name": os.getenv("HOME_NAME", "Montevallo, AL"),
        "lat": float(os.getenv("HOME_LAT", "33.1007")), "lon": float(os.getenv("HOME_LON", "-86.8642"))}
NEWS_FEEDS = dict(f.split("=", 1) for f in os.getenv(
    "NEWS_FEEDS",
    "ProPublica=https://www.propublica.org/feeds/propublica/main,"
    "The Conversation=https://theconversation.com/us/articles.atom").split(",") if "=" in f)
UA = {"User-Agent": "Jarvis-homelab/1.0 (+personal assistant)"}
TZ = ZoneInfo(os.getenv("TZ", "America/Chicago"))
DOCKER_PROXY = os.getenv("DOCKER_PROXY_URL", "http://docker-proxy:2375")
FILES_URL = os.getenv("FILES_URL", "http://192.168.0.172:8095")
FILES_TOKEN = os.getenv("FILES_TOKEN", "")
ICLOUD_USER = os.getenv("ICLOUD_USER", "")
ICLOUD_PASS = os.getenv("ICLOUD_APP_PASSWORD", "")
ICLOUD_DEFAULT_CAL = os.getenv("ICLOUD_DEFAULT_CALENDAR", "")
REMINDERS_FILE = os.getenv("REMINDERS_FILE", "/data/reminders.json")
SENTINEL = os.getenv("SENTINEL_URL", "http://jarvis-sentinel:8000")
SCRUTINY = os.getenv("SCRUTINY_URL", "http://192.168.0.172:8082").rstrip("/")
LAB_REPORT = os.getenv("LAB_REPORT_URL", "http://lab-report:8000")
ACTION_LOG = os.getenv("ACTION_LOG_FILE", "/data/actions.jsonl")
MEMORY_FILE = os.getenv("MEMORY_FILE", "/data/memory.json")
HISTORY_FILE = os.getenv("HISTORY_FILE", "/data/history.json")
HIST_LEN = int(os.getenv("JARVIS_HISTORY", "20"))            # messages kept per channel (user + assistant)
HIST_MAX_AGE = float(os.getenv("JARVIS_HISTORY_HOURS", "24")) * 3600

ACTIONS = {
    "wake_x570": "Wake the X570 (deus-vult)",
    "shutdown_x570": "Shut down the X570 (deus-vult)",
    "power_on_t430": "Power on the T430 (pve) via iDRAC",
    "shutdown_t430": "Gracefully shut down the T430 (pve) via iDRAC",
    "lockdown_off": "Turn OFF lab lockdown (restore the normal Tailscale policy and DNS filtering)",
    "lab_up": "Lab Up: wake the X570 and power on the T430 (guests marked start-at-boot follow)",
    "lab_down": "Lab Down: shut down the X570, all Proxmox guests, then the T430 (M920q and NAS stay up)",
    "weekly_report": "Run the weekly lab report now (Lab Up for full coverage, then back to the prior state; updates still need their own Approve)",
}


def T(seconds: float) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=seconds)
