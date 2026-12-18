"""HTTP API for jarvis-voice and lab-report (/brain, /ask, /activity) and the open-mic check."""
from aiohttp import web
import asyncio
import contextlib
import json
import os
import re

from .config import CHANNEL_ID, MODEL, OLLAMA, T, log
from .prompts import ADDRESSED_PROMPT, GAMING_MSG, VOICE_NOTE
from .dclient import client
from . import agent, guards, lab_actions, net, watchers
voice_lock = asyncio.Lock()
last_voice = {"t": 0.0, "reply": ""}
FOLLOWUP_S = float(os.getenv("VOICE_FOLLOWUP_S", "30"))   # right after Jarvis speaks, replies count as addressed


async def addressed_to_jarvis(text: str, noisy: bool = False) -> bool:
    """Open-mic gate: a tiny think-off model call (~0.3-0.8 s). Fails open so a model hiccup never eats a command."""
    ago = asyncio.get_running_loop().time() - last_voice["t"]
    if last_voice["t"] and ago < FOLLOWUP_S and not noisy:   # TV/people nearby: always ask the model
        log.info("addressed? %r -> yes (follow-up, Jarvis spoke %.0f s ago)", text[:80], ago)
        return True
    ctx = (f"Jarvis last spoke {ago:.0f} seconds ago and said: \"{last_voice['reply'][:200]}\"\n"
           if last_voice["t"] and ago < 120 else "")
    payload = {"model": MODEL, "stream": False, "think": False, "options": {"num_predict": 3, "temperature": 0},
               "messages": [{"role": "system", "content": ADDRESSED_PROMPT},
                            {"role": "user", "content": f"{ctx}Mitch said: \"{text}\"\nFor Jarvis?"}]}
    try:
        async with net.session.post(f"{OLLAMA}/api/chat", json=payload, timeout=T(15)) as r:
            ans = ((await r.json()).get("message", {}).get("content", "") or "").strip().lower()
        ans = re.sub(r"<think>.*?</think>", "", ans, flags=re.S).strip()
        log.info("addressed? %r -> %r", text[:80], ans)
        return not ans.startswith("no")
    except Exception as e:
        log.warning("addressed check failed (%s); treating as addressed", e)
        return True
api_started = False


async def api_brain(_req):
    return web.json_response({"up": await lab_actions.ollama_up()})


async def api_ask(req):
    """POST {"text", "open_mic"?, "noisy"?, "stream"?}. Without stream: one JSON object. With stream: NDJSON,
    {"say": sentence} lines as the reply streams, then the final object, whose "rest" is what still needs
    speaking (all of the reply when nothing streamed, the tail when the spoken part is its start)."""
    data = await req.json()
    if not data.get("stream"):
        return web.json_response(await _voice_turn(data, None))
    resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
    await resp.prepare(req)

    async def say(sentence):
        await resp.write((json.dumps({"say": sentence}) + "\n").encode())
    # the long-tool ack rides the same {"say"} lines (jarvis-voice speaks them as they come), but goes in
    # through on_ack so it is never counted as part of the reply
    final = await _voice_turn(data, say, on_ack=say)
    try:
        await resp.write((json.dumps(final) + "\n").encode())
        await resp.write_eof()
    except ConnectionError:
        log.warning("voice client went away before the final line")
    return resp


def _rest(reply: str, spoken: str) -> str:
    if not spoken:
        return reply
    r, s = " ".join(reply.split()), " ".join(spoken.split())
    if r.startswith(s):
        return r[len(s):].strip()
    log.info("stream: final reply differs from what was spoken; speaking it in full")
    return reply


async def _voice_turn(data: dict, on_sentence, on_ack=None) -> dict:
    text = str(data.get("text", "")).strip()
    if not text:
        return {"reply": "", "rest": ""}
    watchers.last_activity["t"] = asyncio.get_running_loop().time()
    open_mic = bool(data.get("open_mic"))
    if await lab_actions.gaming_mode():
        # open mic while gaming: stay quiet rather than answering game chatter
        return {"reply": "", "ignored": True} if open_mic else {"reply": GAMING_MSG, "rest": GAMING_MSG}
    # clear action requests ("turn off the T430") post their approval box instantly, before any model call
    quick = await guards.shortcut(text, CHANNEL_ID)
    if quick is not None:
        last_voice.update(t=asyncio.get_running_loop().time(), reply=quick)
        return {"reply": quick, "rest": quick}
    if open_mic and not await lab_actions.ollama_up():
        return {"reply": "", "ignored": True}   # never wake vult for unprompted speech
    meta = {"source": "voice"}
    async with voice_lock:
        if not await lab_actions.ollama_up() and not await lab_actions.wake_and_wait():
            msg = "The X570 did not come up, so I can't think right now."
            return {"reply": msg, "rest": msg}
        # Open mic: the "for Jarvis?" check runs alongside the turn instead of before it. The model starts
        # reading the prompt at once; tool calls, speech, approval boxes and history writes wait for the
        # check (agent.pass_gate), and a "no" cancels the turn before anything visible happens.
        gate = asyncio.ensure_future(addressed_to_jarvis(text, noisy=bool(data.get("noisy")))) if open_mic else None
        task = asyncio.create_task(agent.ask(CHANNEL_ID, text, extra_system=VOICE_NOTE, on_sentence=on_sentence,
                                             meta=meta, gate=gate, on_ack=on_ack))
        try:
            if gate is not None and not await gate:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                log.info("open mic: not for Jarvis; turn cancelled")
                return {"reply": "", "ignored": True}
            reply = await task
        except agent.NotAddressed:
            return {"reply": "", "ignored": True}
        except Exception as e:
            log.exception("voice ask failed")
            reply = f"Something broke on my end: {type(e).__name__}."
    last_voice.update(t=asyncio.get_running_loop().time(), reply=reply)
    ch = client.get_channel(CHANNEL_ID)
    if ch and os.getenv("VOICE_ECHO", "1") == "1":
        try:
            await ch.send(f"🎙️ **You:** {text}\n**Jarvis:** {reply}"[:1990])
        except Exception:
            log.warning("could not echo voice exchange to channel")
    return {"reply": reply, "rest": _rest(reply, meta.get("spoken", "")), "streamed": bool(meta.get("spoken"))}


async def api_activity(_req):
    """For lab-report's idle check: is Mitch actually using Jarvis/vult right now?"""
    in_voice = False
    try:
        async with net.session.get(watchers.VOICE_HEALTH, timeout=T(3)) as r:
            in_voice = bool((await r.json(content_type=None)).get("in_voice"))
    except Exception:
        pass
    ago = asyncio.get_running_loop().time() - watchers.last_activity["t"] if watchers.last_activity["t"] else None
    return web.json_response({"seconds_since_activity": None if ago is None else round(ago), "in_voice": in_voice})


async def start_api():
    global api_started
    if api_started:
        return
    app = web.Application()
    app.router.add_get("/brain", api_brain)
    app.router.add_post("/ask", api_ask)
    app.router.add_get("/activity", api_activity)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8099).start()
    api_started = True
    log.info("voice API listening on :8099")
