"""Failure mining: log every model turn, flag likely misses, post a weekly review list to #jarvis.

Each exchange is one JSON line in /data/exchanges.jsonl (backed up with the jarvis-bot-data volume).
Flags come from two places:
  at record time  - what happened inside the turn: nudges, forced guard actions, think retries, runaway
                    replies, tool errors, exceptions, "went in circles", hedged replies
  at review time  - what Mitch did next: a correction ("no", "wrong", "I meant") or a rephrase of the same
                    request within a couple of minutes, or Deny on an approval box the turn posted
The review only lists candidates; the real misses become eval cases by hand.
"""
import asyncio
import datetime
import json
import os
import re

from .config import CHANNEL_ID, TZ, log
from .dclient import client

EXCHANGE_LOG = os.getenv("EXCHANGE_LOG_FILE", "/data/exchanges.jsonl")
MINING_STATE = os.getenv("MINING_STATE_FILE", "/data/mining.json")
ENABLED = os.getenv("JARVIS_MINING", "1") == "1"
KEEP_DAYS = int(os.getenv("JARVIS_MINING_KEEP_DAYS", "30"))
REVIEW_DAY = int(os.getenv("JARVIS_REVIEW_WEEKDAY", "6"))     # Monday=0 ... Sunday=6
REVIEW_HOUR = int(os.getenv("JARVIS_REVIEW_HOUR", "11"))      # after the 9 AM weekly report
REVIEW_MAX = int(os.getenv("JARVIS_REVIEW_MAX", "15"))        # items in the Discord post; the file has all

FOLLOW_S = 120          # a correction or rephrase only counts against the turn right before it, this soon
DENY_S = 300            # a Deny this soon after a turn that posted an approval box
REPHRASE_J = 0.5        # word-set overlap that counts as "asked the same thing again"

HEDGE_RX = re.compile(r"\b(i (?:don't|do not) (?:know|have)|i'?m not sure|i (?:can't|cannot|couldn't|could not)"
                      r"|unable to|no (?:data|information|results)|not available)\b", re.I)
CORRECT_RX = re.compile(r"^\s*(no\b|nope|wrong|incorrect|that'?s not|that is not|not what i|i said|i meant"
                        r"|i asked|you didn'?t|you did not|try again|actually\b)", re.I)
_WORD = re.compile(r"[a-z0-9']+")
_STOP = {"the", "a", "an", "is", "are", "to", "of", "and", "on", "in", "it", "my", "me", "jarvis", "please",
         "can", "you", "what", "whats", "what's", "i", "for", "do", "does", "be"}


def record(channel_id: int, user_text: str, reply, tm: dict, total: float):
    """Append one exchange. Never raises: logging must not break a turn."""
    if not ENABLED or channel_id == 0:          # channel 0 = eval.py
        return
    try:
        events = list(tm.get("events", []))
        if reply and HEDGE_RX.search(reply):
            events.append("hedge")
        called = sorted(a for a in (tm.get("called") or ()) if a)
        entry = {"t": datetime.datetime.now(TZ).isoformat(timespec="seconds"), "ch": channel_id,
                 "src": tm.get("source", "text"), "text": user_text[:500],
                 "reply": (reply or "")[:800], "tools": tm.get("tools_used", []), "actions": called,
                 "events": events, "notes": tm.get("notes", []), "rounds": tm.get("rounds", 0), "think": bool(tm.get("think")),
                 "secs": round(total, 1), "model_s": round(tm.get("model", 0.0), 1)}
        with open(EXCHANGE_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")
        if events:
            log.info("mining: flagged %r -> %s", user_text[:60], events)
    except Exception as e:
        log.warning("mining: record failed (%s)", e)


def _load(days: float) -> list:
    cutoff = datetime.datetime.now(TZ) - datetime.timedelta(days=days)
    out = []
    try:
        with open(EXCHANGE_LOG) as f:
            for ln in f:
                try:
                    e = json.loads(ln)
                    e["_t"] = datetime.datetime.fromisoformat(e["t"])
                except (ValueError, KeyError):
                    continue
                if e["_t"] >= cutoff:
                    out.append(e)
    except OSError:
        pass
    return out


def _prune():
    keep = _load(KEEP_DAYS)
    tmp = EXCHANGE_LOG + ".tmp"
    with open(tmp, "w") as f:
        for e in keep:
            e = {k: v for k, v in e.items() if k != "_t"}
            f.write(json.dumps(e) + "\n")
    os.replace(tmp, EXCHANGE_LOG)


def _words(t: str) -> set:
    return {w for w in _WORD.findall(t.lower()) if w not in _STOP}


async def _denials(since: datetime.datetime) -> list:
    """Times of n8n's '❌ Denied: ...' posts in #jarvis since `since`."""
    ch = client.get_channel(CHANNEL_ID)
    if not ch:
        return []
    out = []
    try:
        async for m in ch.history(after=since, limit=2000):
            if m.author.bot and m.content.startswith("❌ Denied"):
                out.append((m.created_at.astimezone(TZ), m.content[:120]))
    except Exception as e:
        log.warning("mining: could not read channel history (%s)", e)
    return out


async def build_review(days: float = 7) -> list:
    ex = _load(days)
    flags = {i: list(e.get("events", [])) for i, e in enumerate(ex)}
    by_ch = {}
    for i, e in enumerate(ex):
        by_ch.setdefault(e.get("ch"), []).append(i)
    for idx in by_ch.values():
        for a, b in zip(idx, idx[1:]):
            prev, cur = ex[a], ex[b]
            gap = (cur["_t"] - prev["_t"]).total_seconds()
            if gap > FOLLOW_S:
                continue
            if CORRECT_RX.search(cur.get("text", "")):
                flags[a].append(f"corrected next: {cur['text'][:60]!r}")
                continue
            w1, w2 = _words(prev.get("text", "")), _words(cur.get("text", ""))
            if w1 and w2 and len(w1 & w2) / len(w1 | w2) >= REPHRASE_J:
                flags[a].append(f"rephrased next: {cur['text'][:60]!r}")
    posted = [i for i, e in enumerate(ex) if e.get("actions")]
    if posted:
        for when, what in await _denials(ex[posted[0]]["_t"]):
            before = [i for i in posted if 0 <= (when - ex[i]["_t"]).total_seconds() <= DENY_S]
            if before:
                flags[before[-1]].append(f"denied: {what.removeprefix('❌ Denied: ')[:60]}")
    return [(ex[i], f) for i, f in flags.items() if f]


def _fmt(e: dict, f: list) -> str:
    src = "🎙️" if e.get("src") == "voice" else "💬"
    reply = " ".join((e.get("reply") or "").split())[:110]
    return (f"• {e['_t']:%a %H:%M} {src} \"{e['text'][:90]}\"\n"
            f"  ↳ {', '.join(f)[:160]}\n  ↳ said: {reply}")


async def post_review(days: float = 7) -> str:
    items = await build_review(days)
    total = len(_load(days))
    stamp = datetime.datetime.now(TZ)
    path = f"/data/review-{stamp:%Y%m%d}.jsonl"
    try:
        with open(path, "w") as fh:
            for e, f in items:
                fh.write(json.dumps({**{k: v for k, v in e.items() if k != "_t"}, "flags": f}) + "\n")
    except OSError as ex:
        log.warning("mining: review file write failed (%s)", ex)
    if not items:
        msg = f"🔎 Miss review ({days:g} days, {total} exchanges): nothing flagged. Suspiciously competent of me."
    else:
        head = (f"🔎 Miss review, last {days:g} days: {len(items)} of {total} exchanges flagged. "
                f"Real misses go into eval.py; the rest are noise.\n")
        body = "\n".join(_fmt(e, f) for e, f in items[-REVIEW_MAX:])
        more = f"\n(+{len(items) - REVIEW_MAX} older ones in {path})" if len(items) > REVIEW_MAX else f"\n(full list: {path})"
        msg = head + body + more
    ch = client.get_channel(CHANNEL_ID)
    if ch:
        for i in range(0, len(msg), 1900):
            await ch.send(msg[i:i + 1900])
    return msg


def _state() -> dict:
    try:
        with open(MINING_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


async def review_loop():
    """Sunday (REVIEW_DAY) at REVIEW_HOUR: prune to KEEP_DAYS, then post the week's flagged list."""
    if not ENABLED:
        return
    await asyncio.sleep(180)
    while True:
        now = datetime.datetime.now(TZ)
        st = _state()
        if now.weekday() == REVIEW_DAY and now.hour >= REVIEW_HOUR and st.get("last") != now.date().isoformat():
            try:
                _prune()
                await post_review(7)
                st["last"] = now.date().isoformat()
                with open(MINING_STATE, "w") as f:
                    json.dump(st, f)
            except Exception as e:
                log.warning("mining: weekly review failed (%s)", e)
        await asyncio.sleep(600)
