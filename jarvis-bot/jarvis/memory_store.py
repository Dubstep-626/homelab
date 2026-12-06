"""Remembered facts (remember/forget) and conversation history that survives restarts."""
from collections import defaultdict
from collections import deque
import datetime
import json
import os

from .config import HISTORY_FILE, HIST_LEN, HIST_MAX_AGE, MEMORY_FILE, TZ, log

history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HIST_LEN))


# --- Long-term memory (facts Mitch asked to keep) -----------------------------
def _memory_load() -> list:
    try:
        with open(MEMORY_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _memory_save(items):
    tmp = MEMORY_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, MEMORY_FILE)


async def tool_remember(args):
    fact = str(args.get("fact", "")).strip()[:300]
    if not fact:
        return {"error": "empty fact"}
    items = _memory_load()
    if len(items) >= 60:
        return {"error": "memory is full (60 facts); ask Mitch which to forget"}
    nid = max((i["id"] for i in items), default=0) + 1
    items.append({"id": nid, "fact": fact, "saved": datetime.datetime.now(TZ).date().isoformat()})
    _memory_save(items)
    return {"status": f"Remembered as #{nid}."}


async def tool_forget(args):
    items = _memory_load()
    keep = [i for i in items if i["id"] != args.get("id")]
    if len(keep) == len(items):
        return {"error": f"no remembered fact #{args.get('id')}"}
    _memory_save(keep)
    return {"status": f"Forgot #{args.get('id')}."}


# --- Conversation history that survives restarts --------------------------------
def _hist_load():
    try:
        with open(HISTORY_FILE) as f:
            for cid, msgs in json.load(f).items():
                history[int(cid)].extend(msgs)
    except (OSError, ValueError):
        pass


def _hist_save():
    try:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({str(k): list(v) for k, v in history.items()}, f)
        os.replace(tmp, HISTORY_FILE)
    except OSError as e:
        log.warning("history save failed: %s", e)


def hist_messages(channel_id: int) -> list:
    """Recent turns for the model, without timestamps, dropping anything older than HIST_MAX_AGE."""
    cutoff = datetime.datetime.now(TZ).timestamp() - HIST_MAX_AGE
    return [{"role": m["role"], "content": m["content"]} for m in history[channel_id] if m.get("ts", 0) >= cutoff]
