"""Regex backstops, the instant approval shortcut, and the thinking router."""
import re
import time

from .config import log
from . import lab_actions, memory_store, registry
ANNOUNCE_RX = re.compile(r"\b(i'?ll|i will|let me|going to|proceed(ing)? to)\b.{0,40}\b(start|stop|shut|power|wake|request|run|lock|unlock|turn)"
                         r"|\b(i'?ve|i have|i)\s+(just\s+)?(submitted|initiated|sent|requested|queued|posted|kicked off)\b"
                         r"|\b(awaiting|waiting for|pending) your approval\b|\b(prompt|request|approval)\b.{0,30}\bin discord\b", re.I)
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
    ("lab_down", re.compile(r"\b(shut|power|turn)\s+(everything|it all)\s+(down|off)\b|\blab[ -]?down\b|\b(shut ?down|power off|turn off|stop)\b.{0,12}\blab\b", re.I)),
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


# "shut it down" right after talking about vult: "it" means the last machine mentioned.
# "stop it" is left alone on purpose (usually means "stop talking", not "shut the server down").
_REF = re.compile(r"\b(power on|turn on|start|boot|wake|bring up|spin up|shut ?down|power off|turn off)\s+(it|that|that one|him|her)\b|"
                  r"\b(turn|power|shut|boot|spin|bring)\s+(it|that|him|her)\s+(on|off|down|up)\b", re.I)
_MACHINES = [("T430", re.compile(rf"\b{_T430}\b", re.I)), ("X570", re.compile(rf"\b{_X570}\b|\bfedora\b", re.I))]


def resolve_refs(text: str, channel_id=None, max_age: int = 600) -> str:
    """Replace a pronoun in an action request with the machine from the last few turns.
    Unchanged if there's no pronoun, a machine is already named, or the context is ambiguous."""
    m = _REF.search(text)
    if channel_id is None or not m or any(rx.search(text) for _, rx in _MACHINES) or re.search(r"\blab\b", text, re.I):
        return text
    now = time.time()
    for msg in reversed(list(memory_store.history.get(channel_id, []))[-4:]):
        if now - msg.get("ts", now) > max_age:
            break
        found = [name for name, rx in _MACHINES if rx.search(str(msg.get("content", "")))]
        if len(found) > 1 or re.search(r"\blab\b", str(msg.get("content", "")), re.I):
            return text                      # "both" / "the lab": let the model ask or pick
        if found:
            out = text[:m.start()] + re.sub(r"\b(that one|it|that|him|her)\b", found[0], text[m.start():], count=1, flags=re.I)
            log.info("resolve: %r -> %r", text, out)
            return out
    return text


def wanted_actions(text: str) -> list:
    if _QUESTION.search(text) or _NEGATION.search(text) or _LATER.search(text) or _COND.search(text):
        return []
    return [a for a, rx in INTENTS if rx.search(text)]


# --- Deterministic conditionals ------------------------------------------------
# "X if Y" / "X unless Y" / "if Y, X" where Y is one of the facts STATE already has: the bot checks Y itself
# and either requests X (approval box, as usual) or says why not. Unknown conditions return None -> model.
_COND_SPLIT = [re.compile(r"^\s*(?P<kw>if|unless)\s+(?P<cond>.+?)\s*,\s*(?:then\s+)?(?P<act>.+?)\s*[.!?]?\s*$", re.I),
               re.compile(r"^\s*(?P<act>.+?)\s*,?\s+(?P<kw>if|unless)\s+(?P<cond>.+?)\s*[.!?]?\s*$", re.I)]
_PRON = re.compile(r"\b(it|that|that one)\b", re.I)
_OFF_W = r"(off|down|asleep|shut ?down|powered (off|down)|not running|dark)"
_ON_W = r"(on|up|running|awake|online|powered on|booted)"
_REPORT_DONE = re.compile(r"\b(weekly |lab )?(report|check)\b.{0,25}\b(done|ran|run|finished|complete[d]?|went)\b", re.I)
_GAMING = re.compile(r"\b(i'?m|i am|i'?ve been|currently)\s+gaming\b|\bgaming\s*(mode)?\s*(is\s+)?(on|active)\b|^\s*gaming\s*$", re.I)


def _parse_state(text: str):
    """Facts from the STATE block (same text the model sees). None if POWER is unknown."""
    m = re.search(r"X570=(on \(Fedora\)|on \(Windows, gaming\)|off)[^,]*,\s*T430=(\w+)", text)
    if not m:
        return None
    rep = re.search(r"LAST WEEKLY REPORT:\s*(.*)", text)
    rep_line = rep.group(1).strip() if rep else ""
    return {"X570": not m.group(1).startswith("off"), "T430": m.group(2).lower() in ("on", "up"),
            "gaming": bool(re.search(r"GAMING MODE:\s*on", text)),
            "report_today": bool(re.search(r"\btoday\b", rep_line, re.I)) and "IN PROGRESS" not in rep_line,
            "report_line": rep_line.split(",")[0] or "none on record"}


def _machine(text: str):
    found = [n for n, rx in _MACHINES if rx.search(text)]
    return found[0] if len(found) == 1 else None


def _eval_cond(cond: str, target, f):
    """Returns (holds: bool, explanation) or None if the condition isn't one we can check for sure."""
    c = cond.strip()
    neg = bool(re.search(r"\b(isn'?t|is not|not|wasn'?t|hasn'?t|didn'?t)\b", c, re.I))
    if _REPORT_DONE.search(c):
        holds = f["report_today"]
        why = f"the weekly report {'ran today' if f['report_today'] else 'has not run today'} (last: {f['report_line']})"
        return (holds != neg), why
    if _GAMING.search(c):
        why = "you're gaming (vult is in Windows)" if f["gaming"] else "you're not gaming"
        return (f["gaming"] != neg), why
    m = _machine(c) or (target if _PRON.search(c) or re.search(r"\bit'?s\b", c, re.I) else None)
    if m:
        want_off = re.search(rf"\b{_OFF_W}\b", c, re.I)
        want_on = re.search(rf"\b{_ON_W}\b", c, re.I)
        if bool(want_off) == bool(want_on):
            return None
        is_on = f[m]
        holds = (not is_on) if want_off else is_on
        name = "vult" if m == "X570" else "the T430"
        return (holds != neg), f"{name} is {'on' if is_on else 'off'}"
    return None


async def resolve_conditional(user_text: str):
    if not re.search(r"\b(if|unless)\b", user_text, re.I) or _QUESTION.search(user_text) or \
            re.search(r"\b(remind|tomorrow|tonight|later|schedule|at \d|in \d+\s*(min|hour))", user_text, re.I):
        return None
    for rx in _COND_SPLIT:
        m = rx.match(user_text)
        if m:
            break
    else:
        return None
    kw, cond, act_text = m.group("kw").lower(), m.group("cond"), m.group("act")
    if re.search(r"\b(if|unless)\b", cond + " " + act_text, re.I):
        return None                                   # nested / two conditions: leave it to the model
    # "if the T430 is off, turn it on": the pronoun in the action is the machine in the condition
    cm = _machine(cond)
    if cm and not _machine(act_text) and _PRON.search(act_text):
        act_text = _PRON.sub(cm, act_text, count=1)
    acts = wanted_actions(act_text)
    if len(acts) != 1:
        return None
    act = acts[0]
    target = "T430" if "t430" in act else "X570" if "x570" in act else None
    from . import lab_state
    try:
        f = _parse_state(await lab_state.build_state())
    except Exception as e:
        log.warning("conditional: state unavailable: %s", e)
        return None
    if not f:
        return None
    res = _eval_cond(cond, target, f)
    if res is None:
        return None
    holds, why = res
    go = holds if kw == "if" else not holds
    log.info("conditional: %r -> %s %s (%s) -> %s", user_text, act, kw, why, "request" if go else "skip")
    if go:
        r = await lab_actions.tool_request_action({"action": act, "reason": f"Mitch asked: {user_text[:160]} ({why})", "_via": "conditional"})
        return r.get("error") or r.get("skipped") or r.get("status") or str(r)
    label = act.replace("_", " ").replace("x570", "vult").replace("t430", "T430")
    if target and re.search(r"\b(already|on|off)\b", why):
        return f"Nothing to do, sir: {why} already, so I haven't requested {label}."
    return f"I've left it, sir: {why}, so no {label}."


# --- Reminders need a time --------------------------------------------------------
_REMIND = re.compile(r"^\s*(please\s+|jarvis,?\s+)?remind me\b", re.I)
_WHEN = re.compile(r"\d|\b(today|tonight|tomorrow|morning|afternoon|evening|noon|midnight|later|soon|week|weekend|month|"
                   r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun|"
                   r"an? (hour|minute|min|bit|while)|half an hour|next|after|before|when|once)\b", re.I)


def reminder_needs_time(user_text: str):
    if _REMIND.search(user_text) and not _WHEN.search(user_text):
        what = re.sub(r"^\s*(please\s+|jarvis,?\s+)?remind me\s+(to\s+)?", "", user_text, flags=re.I).rstrip(" .!?")
        return f"Certainly, sir. When should I remind you{' to ' + what if what else ''}?"
    return None


async def shortcut(user_text: str, channel_id=None):
    """Briefing / clear action requests: no LLM, no waking vult."""
    user_text = resolve_refs(user_text, channel_id)
    if BRIEFING_RX.search(user_text) and not (_QUESTION.search(user_text) or _NEGATION.search(user_text)):
        res = await registry.tool_run_briefing({})
        return res.get("error") or res["status"]
    ask_when = reminder_needs_time(user_text)
    if ask_when:
        return ask_when
    cond = await resolve_conditional(user_text)
    if cond is not None:
        return cond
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
    """Model reasoning (where supported) only where it pays: conditions, multi-step asks, long messages."""
    return bool(_COND.search(text) or re.search(r"\b(then|and then|after that|compare|why)\b", text, re.I)
                or len(text.split()) > 25)
