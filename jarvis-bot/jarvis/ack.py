"""Long-tool acknowledgment (voice): a short in-persona line spoken while a slow tool round runs.

The lines are canned, never model-written: no extra model call and nothing added to the prompt, so the
prompt prefix (and Ollama's prompt cache) stays byte-identical. The ack goes out on its own callback, not
on_sentence, so it is never part of "spoken": the reply's streamed-prefix check, the retry rules and
voice_api._rest() behave exactly as without it.

When it fires (at most once per turn, and only before any reply sentence was spoken):
- at once when the round calls a tool listed in JARVIS_TOOL_ACK_NOW (known slow: web, scans);
- otherwise after JARVIS_TOOL_ACK_AFTER_S of silence since the tool round started (the timer keeps running
  through the model round that reads the result, which is where most of the wait is).
"""
import asyncio
import os
import random

from .config import log

ENABLED = os.getenv("JARVIS_TOOL_ACK", "0") == "1"
AFTER_S = float(os.getenv("JARVIS_TOOL_ACK_AFTER_S", "3.0"))
NOW_TOOLS = {t.strip() for t in os.getenv(
    "JARVIS_TOOL_ACK_NOW", "web_search,fetch_page,get_headlines,security_scan,lockdown_on").split(",") if t.strip()}

# Each line is >= 20 chars so jarvis-voice speaks it as its own clip instead of holding it for the next one.
LINES = {
    "web": ["One moment, sir. Consulting the internet, against my better judgement.",
            "Bear with me, sir. The internet is being its usual leisurely self.",
            "A moment, sir. I'm reading so you don't have to."],
    "scan": ["Running the checks now, sir. Thoroughness takes a moment.",
             "One moment, sir. I'm having a proper look around."],
    "lab": ["One moment, sir. Having a look.",
            "Bear with me, sir. Checking now.",
            "A moment, sir. The lab is being consulted."],
}
_KIND = {"web_search": "web", "fetch_page": "web", "get_headlines": "web", "get_weather": "web",
         "security_scan": "scan", "lockdown_on": "scan"}
_last = {"line": ""}


def pick(tool_names) -> str:
    kinds = [_KIND.get(n, "lab") for n in tool_names]
    kind = "scan" if "scan" in kinds else "web" if "web" in kinds else "lab"
    choices = [x for x in LINES[kind] if x != _last["line"]] or LINES[kind]
    _last["line"] = random.choice(choices)
    return _last["line"]


async def _say(on_ack, tm: dict, tool_names, loop):
    if tm.get("acked") or tm["spoken"] or tm["first_say"] is not None:
        return
    tm["acked"] = True
    line = pick(tool_names)
    secs = loop.time() - tm["start"]
    # "notes", not "events": mining flags any turn with events as a likely miss, and an ack is normal
    tm.setdefault("notes", []).append(f"ack: {','.join(tool_names)} at {secs:.1f}s")
    log.info("ack: %r (tools %s, %.1fs into the turn)", line, ",".join(tool_names), secs)
    try:
        await on_ack(line)
    except Exception as e:                       # the voice client went away, etc.: never break the turn
        log.warning("ack: emit failed (%s)", e)


async def _later(on_ack, tm, tool_names, loop):
    await asyncio.sleep(AFTER_S)
    await _say(on_ack, tm, tool_names, loop)


def arm(on_ack, tm: dict, tool_names: list, loop):
    """Call when a tool round starts (after the open-mic gate passed)."""
    if not (ENABLED and on_ack) or tm.get("acked"):
        return
    if NOW_TOOLS & set(tool_names):
        disarm(tm)                               # a later round turned slow: don't wait out the timer
        tm["ack_task"] = asyncio.ensure_future(_say(on_ack, tm, tool_names, loop))
    elif not tm.get("ack_task"):
        tm["ack_task"] = asyncio.ensure_future(_later(on_ack, tm, tool_names, loop))


def disarm(tm: dict):
    """Call when the reply starts being spoken or the turn ends."""
    task = tm.pop("ack_task", None)
    if task and not task.done():
        task.cancel()
