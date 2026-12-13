"""Power-state lookups, the action precheck, request_action (via n8n approval) and brain wake-up."""
import asyncio
import datetime
import json

from .config import ACTIONS, ACTION_HOOK, ACTION_LOG, CONTROL, LAB_REPORT, OLLAMA, T, TZ, log
from . import lab_state, net


def log_action(action: str, outcome: str, via: str):
    try:
        with open(ACTION_LOG, "a") as f:
            f.write(json.dumps({"t": datetime.datetime.now(TZ).isoformat(timespec="seconds"),
                                "action": action, "outcome": outcome, "via": via}) + "\n")
    except OSError as e:
        log.warning("action log write failed: %s", e)


def recent_actions(hours: float = 48, limit: int = 8) -> list:
    try:
        with open(ACTION_LOG) as f:
            lines = f.readlines()[-200:]
    except OSError:
        return []
    cutoff = datetime.datetime.now(TZ) - datetime.timedelta(hours=hours)
    out = []
    for ln in lines:
        try:
            e = json.loads(ln)
            if datetime.datetime.fromisoformat(e["t"]) >= cutoff:
                out.append(e)
        except (ValueError, KeyError):
            continue
    return out[-limit:]


async def lab_power() -> dict | None:
    """control-api /lab/status: x570 'Up'/'Off', t430 'On'/'Off'/'Unknown', state 'Last: Down ok at 17:40:41' or '... running'."""
    try:
        d = await net.http_json("GET", f"{CONTROL}/lab/status", timeout=T(20))
        return None if "http_status" in d else d
    except Exception as e:
        log.warning("lab/status failed: %s", e)
        return None


async def last_report() -> dict:
    """lab-report /last + /health -> {'time': datetime|None, 'attention': int, 'updates': bool, 'busy': bool}."""
    out = {"time": None, "attention": 0, "updates": False, "busy": False, "error": None}
    last, health = await asyncio.gather(net.http_json("GET", f"{LAB_REPORT}/last", timeout=T(5)),
                                        net.http_json("GET", f"{LAB_REPORT}/health", timeout=T(5)),
                                        return_exceptions=True)
    if isinstance(health, dict):
        out["busy"] = bool(health.get("busy"))
    if isinstance(last, dict) and last.get("time"):
        try:
            out["time"] = datetime.datetime.fromisoformat(last["time"]).astimezone(TZ)
        except ValueError:
            pass
        out["attention"] = len(last.get("attention") or [])
        out["updates"] = bool(last.get("updates_pending"))
    elif isinstance(last, Exception) or (isinstance(last, dict) and last.get("http_status") not in (None, 404)):
        out["error"] = "lab-report unreachable"
    return out


def when(t: datetime.datetime) -> str:
    days = (datetime.datetime.now(TZ).date() - t.date()).days
    day = "today" if days == 0 else "yesterday" if days == 1 else f"{t:%a %b %d} ({days} days ago)"
    return f"{day} at {t:%I:%M %p}".replace(" 0", " ")


async def precheck(action: str):
    """Returns (skip_message, note). Fails open: if state can't be read, the approval box is still the safeguard."""
    if action == "weekly_report":
        r = await last_report()
        if r["busy"]:
            return "A weekly report or update run is already in progress, sir. One audit at a time.", ""
        return None, (f"Last weekly report ran {when(r['time'])}." if r["time"] else "")
    if action == "lockdown_off":
        return None, ""
    parts, age = lab_state._state_cache.get("parts"), asyncio.get_running_loop().time() - lab_state._state_cache.get("t", 0)
    p = parts[0] if parts and parts[0] and age < 30 else await lab_power()
    if not p:
        return None, "(Couldn't read power state first.)"
    x_on, t = p.get("x570") == "Up", p.get("t430", "Unknown")
    state = p.get("state", "")
    if "running" in state:
        return f"{state} right now, sir. Patience; Lab Power will report when it's done.", ""
    if action == "wake_x570" and x_on:
        return "The X570 is already on, sir. In Fedora, humming along; you may well be reading this on it.", ""
    if action == "shutdown_x570" and not x_on:
        return "The X570 is already off, sir (or in Windows, which I leave well alone).", ""
    if action == "power_on_t430" and t == "On":
        return "The T430 is already on, sir. Fans and all.", ""
    if action == "shutdown_t430" and t == "Off":
        return "The T430 is already off, sir. Resting, as on-demand servers do.", ""
    if action == "lab_down":
        targets = (["X570"] if x_on else []) + (["T430 and its guests"] if t != "Off" else [])
        if not targets:
            return f"Already done, sir: the X570 and T430 are both off. {state}.", ""
        return None, f"This will shut down: {', '.join(targets)}."
    if action == "lab_up":
        targets = ([] if x_on else ["X570"]) + ([] if t == "On" else ["T430"])
        if not targets:
            return "The lab is already up, sir. Both the X570 and the T430 are on and awaiting orders.", ""
        return None, f"This will start: {', '.join(targets)}."
    return None, ""


async def tool_request_action(args):
    action = args.get("action")
    via = args.get("_via", "model")
    if action not in ACTIONS:
        return {"error": f"unknown action {action}; allowed: {list(ACTIONS)}"}
    skip, note = await precheck(action)
    if skip:
        log_action(action, f"skipped: {skip}", via)
        return {"skipped": skip}
    reason = " ".join(x for x in (args.get("reason", ""), note) if x)
    res = await net.http_json("POST", ACTION_HOOK, json={"action": action, "reason": reason})
    if isinstance(res, dict) and res.get("http_status"):
        log_action(action, "error: n8n webhook failed", via)
        return {"error": f"n8n webhook failed: {res}"}
    log_action(action, "approval posted", via)
    lab_state.invalidate_state()
    return {"status": f"Approval for '{ACTIONS[action]}' posted in Discord. {note + ' ' if note else ''}"
                      "Nothing happens until Mitch clicks Approve.", "note": note}


async def gaming_mode() -> bool:
    try:
        d = await net.http_json("GET", f"{CONTROL}/x570/gaming/status", timeout=T(3))
        return bool(d.get("gaming"))
    except Exception:
        return False


brain_seen = 0.0   # loop time Ollama (on the X570) last answered; if it answers, the X570 is on


async def ollama_up() -> bool:
    global brain_seen
    try:
        async with net.session.get(f"{OLLAMA}/api/tags", timeout=T(3)) as r:
            ok = r.status == 200
    except Exception:
        return False
    if ok:
        brain_seen = asyncio.get_running_loop().time()
    return ok


async def wake_and_wait(max_wait: int = 150) -> bool:
    try:
        async with net.session.post(f"{CONTROL}/x570/wake", timeout=T(10)) as r:
            await r.read()
    except Exception as e:
        log.warning("wake failed: %s", e)
    for _ in range(max_wait // 5):
        await asyncio.sleep(5)
        if await ollama_up():
            # Shows up in STATE as one of Jarvis's own actions, so "why is the X570 on?" /
            # "how are you thinking if it's off?" get an honest answer.
            log_action("wake_x570", "woken automatically by Jarvis to answer Mitch (its brain runs there); X570 is on now", "brain")
            try:
                await lab_state._refresh_state()
            except Exception as e:
                log.warning("state refresh after wake failed: %s", e)
            return True
    return False


async def ensure_brain(channel) -> bool:
    if await ollama_up():
        return True
    await channel.send("My brain (the X570) is off. Waking it, give me a minute or two.")
    if await wake_and_wait():
        return True
    await channel.send("The X570 didn't come up in time. Check on it, or ask me again in a bit.")
    return False
