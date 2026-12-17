"""Keep-warm: while vult is up in Fedora (and not gaming), poke Ollama, Kokoro and the GPU speech-to-text
every KEEP_WARM_SECS so the first question after a quiet spell doesn't pay cold-start costs (GPU clocks,
lazy CUDA init, an evicted prompt prefix).

- Ollama gets the exact production prefix (system prompt + every tool, JARVIS_ROUTING=all) with
  num_predict 1, so its slot keeps that prefix cached.
- Kokoro synthesizes one word; STT transcribes half a second of silence.
- Never wakes vult, never touches watchers.last_activity, so lab-report's idle auto-shutdown still works.
- Warm on wake: readiness is checked every KEEP_WARM_POLL seconds, and the first time vult is ready again
  (after a boot, a wake, a Windows session or an Ollama restart) it warms at once instead of up to
  KEEP_WARM_SECS later, so the first question after a wake doesn't pay the cold prompt read (~2.5 s).
KEEP_WARM_SECS=0 turns it off.
"""
import asyncio
import io
import os
import wave

from .config import MODEL, OLLAMA, T, TZ, log
from . import lab_actions, lab_state, net, routing
from .prompts import SYSTEM

VULT = os.getenv("VULT_IP", "192.168.0.24")
SECS = float(os.getenv("KEEP_WARM_SECS", "240"))
POLL = float(os.getenv("KEEP_WARM_POLL", "15"))        # readiness check interval; cheap when vult is off
VOICE = os.getenv("KOKORO_VOICE", "bm_lewis")


def _silence_wav(seconds: float = 0.5, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


_WAV = _silence_wav()


async def _timed(name: str, coro) -> str:
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        ok = await coro
        return f"{name} {'ok' if ok else 'FAIL'} {round((loop.time() - t0) * 1000)}ms"
    except Exception as e:
        return f"{name} ERR {type(e).__name__}"


async def _ollama() -> bool:
    payload = {"model": MODEL, "stream": False, "think": False, "options": {"num_predict": 1},
               "tools": routing.select_tools("keep-warm"),
               "messages": [{"role": "system", "content": SYSTEM + f"\n\nTime zone: {TZ}."},
                            {"role": "user", "content": "keep-warm ping, ignore"}]}
    async with net.session.post(f"{OLLAMA}/api/chat", json=payload, timeout=T(60)) as r:
        await r.read()
        return r.status == 200


async def _kokoro() -> bool:
    body = {"model": "kokoro", "input": "ok", "voice": VOICE, "response_format": "wav"}
    async with net.session.post(f"http://{VULT}:8880/v1/audio/speech", json=body, timeout=T(20)) as r:
        await r.read()
        return r.status == 200


async def _stt() -> bool:
    async with net.session.post(f"http://{VULT}:8010/stt", data=_WAV,
                                headers={"Content-Type": "audio/wav"}, timeout=T(20)) as r:
        await r.read()
        return r.status == 200


async def ready() -> bool:
    """vult up in Fedora with Ollama answering. Uses the background STATE snapshot first, so polling
    while vult is off or gaming costs nothing; brain_override covers a wake control-api hasn't seen yet."""
    loop = asyncio.get_running_loop()
    parts = lab_state._state_cache.get("parts")
    p = lab_state.brain_override((parts[0] if parts else None) or {}, loop.time())
    if p.get("x570") != "Up" or (parts and parts[3]):
        return False                     # vult off or in Windows: never wake it just to keep it warm
    return await lab_actions.ollama_up()  # in Windows Ollama is down too, so a stale gaming flag can't slip through


async def warm_once() -> str | None:
    if not await ready():
        return None
    res = await asyncio.gather(_timed("ollama", _ollama()), _timed("kokoro", _kokoro()), _timed("stt", _stt()))
    return ", ".join(res)


async def warm_loop():
    if SECS <= 0:
        log.info("keep-warm disabled (KEEP_WARM_SECS=0)")
        return
    await asyncio.sleep(90)              # let STATE fill in after a restart
    loop = asyncio.get_running_loop()
    was_ready, last = False, float("-inf")
    while True:
        try:
            is_ready = await ready()
            due = loop.time() - last >= SECS
            if is_ready and (not was_ready or due):
                res = await asyncio.gather(_timed("ollama", _ollama()), _timed("kokoro", _kokoro()), _timed("stt", _stt()))
                last = loop.time()
                log.info("keep-warm%s: %s", "" if was_ready else " (vult ready, warming on wake)", ", ".join(res))
            elif was_ready and not is_ready:
                log.info("keep-warm: vult not ready (off, gaming or Ollama down); next warm-up fires when it's back")
            was_ready = is_ready
        except Exception as e:
            log.warning("keep-warm failed: %s", e)
            was_ready = False            # retry the warm-up on the next poll
        await asyncio.sleep(POLL)
