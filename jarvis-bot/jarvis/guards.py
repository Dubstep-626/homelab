"""Regex backstops, the instant approval shortcut, and the thinking router."""
import re

from .config import log
from . import lab_actions, registry
ANNOUNCE_RX = re.compile(r"\b(i'?ll|i will|let me|going to|proceed(ing)? to)\b.{0,40}\b(start|stop|shut|power|wake|request|run|lock|unlock|turn)", re.I)
PROMISE_RX = re.compile(r"\b(i'?ll|i will|let me)\s+(check|look|pull|get|find|grab|query|see)\b|\bone moment\b|\bhold on\b|\bjust a (sec|moment)\b", re.I)
STATUS_RX = re.compile(r"\bhow'?s the lab\b|\bhow is the lab\b|\blab status\b|\bstatus of the lab\b|\b(cpu|processor|ram|memory|disks?|drives?|ssds?|hdds?|nvme|storage|hardware|specs|gpus?|temp(erature)?)\b", re.I)
# Replies claiming a lookup that never happened
CLAIM_RX = re.compile(r"\b(i (have |'ve )?(searched|looked (it |that )?up|checked (online|the (news|web)))|according to (my|the) search|my search (found|shows|turned))\b", re.I)
# Questions that need a live search (news, releases, scores, rumours...)
SEARCH_RX = re.compile(r"\b(news|latest|recent(ly)?|any (word|inklings?|rumou?rs?|updates?)|rumou?rs?|announce(d|ment)?|"
                       r"releas(e|ed|ing)|coming (back|out)|moving forward|upcoming|who won|score|standings|price of|"
                       r"how much (is|does|are)|still (alive|available|running|airing))\b", re.I)
# Mitch doubting or correcting an answer: re-check with a tool instead of repeating it
DOUBT_RX = re.compile(r"\bare you sure\b|\bi'?m (pretty )?sure\b|\bi think (there|it|you)\b|\bthat'?s (wrong|not right)\b|\bcheck again\b|\bdouble.?check\b|\bactually\b", re.I)
# Plain lab-health questions: the status is fetched before the model runs, so it answers in one round
HEALTH_RX = re.compile(r"\bhow'?s the lab\b|\bhow is the lab\b|\blab (status|health)\b|\bstatus of the lab\b|"
                       r"\banything (wrong|broken|down|going on)\b|\bis everything (ok|okay|good|fine|running|up)\b|"
                       r"\bhow('?s| is) everything\b", re.I)
BRIEFING_RX = re.compile(r"\b(run|do|give me|send|start|kick off)\b.{0,20}\bbriefing\b|\bbriefing\s+now\b|\bmorning report\b", re.I)


# --- Action guard -----------------------------------------------------------
# Local models often skip request_action on a repeat ask and just reply in text.
# If Mitch clearly asked for an action and the model didn't call the tool, the bot
# calls it itself. Still safe: nothing runs until he clicks Approve in Discord.
_QUESTION = re.compile(r"^\s*(is|are|was|were|did|does|do|has|have|why|when|what|how|which|should)\b", re.I)
_NEGATION = re.compile(r"\b(don'?t|do not|never|not|no need)\b", re.I)
_T430 = r"(t430|pve|proxmox)"
_X570 = r"(x570|(deus[- ]?)?vult|workstation)"
_ON = r"(power on|turn on|start|boot|wake|bring up|spin up)"
_OFF = r"(shut ?down|power off|turn off|stop)"
INTENTS = [
    ("lab_up", re.compile(r"\blab[ -]?up\b|\b(start|bring up|spin up|power on)\b.{0,12}\blab\b", re.I)),
    ("lab_down", re.compile(r"\blab[ -]?down\b|\b(shut ?down|power off|turn off|stop)\b.{0,12}\blab\b", re.I)),
    ("weekly_report", re.compile(r"\b(weekly|lab)\s+(report|check)\b", re.I)),
    ("lockdown_off", re.compile(r"\bunlock\b|\block ?down\s+off\b|\b(turn off|end|lift|disable|cancel)\b.{0,10}\block ?down\b", re.I)),
    ("power_on_t430", re.compile(rf"\b{_ON}\b.{{0,20}}\b{_T430}\b|\b{_T430}\b\s+(on|up)\b", re.I)),
    ("shutdown_t430", re.compile(rf"\b{_OFF}\b.{{0,20}}\b{_T430}\b|\b{_T430}\b\s+(off|down)\b", re.I)),
    ("wake_x570", re.compile(rf"\b{_ON}\b.{{0,20}}\b{_X570}\b|\b{_X570}\b\s+(on|up)\b", re.I)),
    ("shutdown_x570", re.compile(rf"\b{_OFF}\b.{{0,20}}\b{_X570}\b|\b{_X570}\b\s+(off|down)\b", re.I)),
]


_LATER = re.compile(r"\b(remind|tomorrow|tonight|later|schedule|after|when|at \d|in \d+\s*(min|hour))", re.I)
# Conditions ("lab down if the report ran") go to the model, which checks them against STATE first.
_COND = re.compile(r"\b(if|unless|as long as|provided|assuming|depending|only when|once)\b", re.I)


def wanted_actions(text: str) -> list:
    if _QUESTION.search(text) or _NEGATION.search(text) or _LATER.search(text) or _COND.search(text):
        return []
    return [a for a, rx in INTENTS if rx.search(text)]


async def shortcut(user_text: str):
    """Briefing / clear action requests: no LLM, no waking vult."""
    if BRIEFING_RX.search(user_text) and not (_QUESTION.search(user_text) or _NEGATION.search(user_text)):
        res = await registry.tool_run_briefing({})
        return res.get("error") or res["status"]
    # Instant approvals: clear action requests skip the LLM (works even when vult is off).
    if len(user_text.split()) <= 8 and not re.search(r"\b(remind|tomorrow|tonight|later|schedule|at \d|in \d+\s*(min|hour))", user_text, re.I):
        acts = wanted_actions(user_text)
        if "weekly_report" in acts:
            acts = ["weekly_report"]
        elif {"lab_up", "lab_down"} & set(acts):
            acts = [a for a in acts if a in ("lab_up", "lab_down")]
        if acts:
            out = []
            for act in acts:
                res = await lab_actions.tool_request_action({"action": act, "reason": f"Mitch asked: {user_text[:200]}", "_via": "shortcut"})
                log.info("shortcut: %s -> %s", act, res)
                out.append(res.get("error") or res.get("skipped") or res.get("status") or str(res))
            return "\n".join(out)
    return None


def needs_thinking(text: str) -> bool:
    """qwen3 reasoning only where it pays: conditions, multi-step asks, long messages."""
    return bool(_COND.search(text) or re.search(r"\b(then|and then|after that|compare|why)\b", text, re.I)
                or len(text.split()) > 25)
