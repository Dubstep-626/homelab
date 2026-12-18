"""The ask loop: STATE + history -> Ollama tool calling -> guards -> reply."""
import asyncio
import datetime
import json
import os
import re

from .config import ACTIONS, MODEL, OLLAMA, T, TZ, log
from . import ack, guards, lab_actions, lab_state, memory_store, mining, net, registry, routing

# replies that claim a state change; only allowed when a tool actually ran
DONE_CLAIM_RX = re.compile(r"\b(i(?:'ve| have)? (?:noted|saved|remembered|recorded|logged|updated|changed|set|scheduled|turned (?:on|off)|disabled|enabled)|(?:noted|logged) your|i(?:'ll| will) (?:remember|keep that in mind))\b", re.I)


MAX_TOKENS = int(os.getenv("JARVIS_MAX_TOKENS", "700"))
# JARVIS_SAMPLING=qwen: Qwen3's recommended settings per mode (non-thinking 0.7/0.8, thinking 0.6/0.95, top_k 20,
# presence penalty 1.5 for quantized models). =default: whatever the Ollama model file sets (one set for both modes).
SAMPLING = os.getenv("JARVIS_SAMPLING", "default")   # production stays as-is until the eval says otherwise
_QWEN = {False: {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0, "presence_penalty": 1.5},
         True: {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0, "presence_penalty": 1.5}}


# GEMMA_ADAPTER: per-family settings. Qwen unchanged; gemma gets low-temperature sampling for steadier
# tool calls and never thinks (it burned the whole think budget on conditionals in the Dec 2026 shootout).
IS_GEMMA = MODEL.lower().startswith("gemma")
# MISTRAL_ADAPTER (Dec 2026 Ministral 3 test): the instruct checkpoint has no thinking mode (Ollama rejects
# think=true for it) and Mistral recommends very low temperature for steady tool calls.
IS_MISTRAL = MODEL.lower().startswith(("ministral", "mistral"))
THINK_OK = not (IS_GEMMA or IS_MISTRAL)
_GEMMA = {"temperature": float(os.getenv("JARVIS_GEMMA_TEMP", "0.3")), "top_p": 0.95, "top_k": 64}
_MISTRAL = {"temperature": float(os.getenv("JARVIS_MISTRAL_TEMP", "0.15")), "top_p": 0.95}


def model_options(think: bool) -> dict:
    opts = {"num_predict": MAX_TOKENS_THINK if think else MAX_TOKENS}
    if SAMPLING == "qwen":
        opts.update(_QWEN[bool(think)])
    elif IS_GEMMA and SAMPLING in ("default", "gemma"):
        opts.update(_GEMMA)
    elif IS_MISTRAL and SAMPLING in ("default", "mistral"):
        opts.update(_MISTRAL)
    return opts
MAX_TOKENS_THINK = int(os.getenv("JARVIS_MAX_TOKENS_THINK", "3000"))


# ---- sentence streaming (voice) ----
# On a round that can only end in plain text, the reply is streamed from Ollama and handed to on_sentence one
# sentence at a time, so jarvis-voice speaks sentence 1 while the model writes the rest. Each sentence is checked
# against the same regex guards the full reply gets; the first hit stops streaming and the normal path decides.
STREAM_MIN_CHARS = int(os.getenv("JARVIS_STREAM_MIN_CHARS", "20"))   # shorter bits wait for the next sentence
_SENT_END = re.compile(r"[.!?]+[\"')\]]?\s+(?=[\"'(\[]?[A-Z0-9])")
_ABBR = re.compile(r"\b(?:mr|mrs|ms|dr|st|vs|etc|e\.g|i\.e|approx)\.$", re.I)


class NotAddressed(Exception):
    """The open-mic check said the words weren't for Jarvis: drop the turn."""


async def pass_gate(tm: dict):
    """Wait for the open-mic check (if any) before anything visible happens; raise if it said no."""
    gate = tm.get("gate")
    if gate is not None and not await gate:
        raise NotAddressed()


def _norm(t: str) -> str:
    return " ".join((t or "").split())


class SentenceStream:
    def __init__(self, emit, checks, spoken: list):
        self.buf, self.pending, self.emit, self.checks, self.spoken, self.ok = "", "", emit, checks, spoken, True

    async def feed(self, text: str):
        self.buf += text
        while self.ok:
            cut = None
            for m in _SENT_END.finditer(self.buf):
                end = m.start() + len(m.group(0).rstrip())
                if not _ABBR.search(self.buf[:end]):
                    cut = (end, m.end())
                    break
            if not cut:
                return
            piece, self.buf = self.buf[:cut[0]].strip(), self.buf[cut[1]:]
            await self._add(piece)

    async def _add(self, piece: str, final: bool = False):
        self.pending = f"{self.pending} {piece}".strip()
        if not self.pending or (len(self.pending) < STREAM_MIN_CHARS and not final):
            return
        sent, self.pending = self.pending, ""
        hit = next((rx.pattern[:40] for rx in self.checks if rx.search(sent)), None)
        if hit:
            self.ok = False
            log.info("stream: stopped at %r (guard %s...)", sent[:80], hit)
            return
        self.spoken.append(sent)
        try:
            await self.emit(sent)
        except NotAddressed:
            raise
        except Exception as e:
            log.warning("stream: emit failed (%s)", e)

    async def flush(self):
        if self.ok:
            rest, self.buf = self.buf.strip(), ""
            await self._add(rest, final=True)


_STATS = ("prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration", "load_duration")


def _log_stats(data: dict, streamed: bool):
    """Ollama's own numbers: how much of the round was reading the prompt vs writing the reply."""
    ns = lambda k: (data.get(k) or 0) / 1e9
    gen_n, gen_s = data.get("eval_count") or 0, ns("eval_duration")
    log.info("ollama: prompt %s tok in %.2fs | gen %s tok in %.2fs (%.0f tok/s) | load %.2fs | %s",
             data.get("prompt_eval_count"), ns("prompt_eval_duration"), gen_n, gen_s,
             gen_n / gen_s if gen_s else 0, ns("load_duration"), "streamed" if streamed else "plain")


async def _chat_streamed(payload: dict, ss: SentenceStream) -> dict:
    content, calls, done_reason, stats = [], [], None, {}
    async with net.session.post(f"{OLLAMA}/api/chat", json={**payload, "stream": True}, timeout=T(180)) as r:
        r.raise_for_status()
        async for line in r.content:
            if not line.strip():
                continue
            d = json.loads(line)
            m = d.get("message") or {}
            if m.get("tool_calls"):
                calls += m["tool_calls"]
                ss.ok = False                       # a tool round after all: nothing more gets spoken from it
            if m.get("content"):
                content.append(m["content"])
                if not calls:
                    await ss.feed(m["content"])
            if d.get("done"):
                done_reason = d.get("done_reason")
                stats = {k: d.get(k) for k in _STATS}
                break
    if not calls and done_reason != "length":
        await ss.flush()
    msg = {"role": "assistant", "content": "".join(content)}
    if calls:
        msg["tool_calls"] = calls
    return {"message": msg, "done_reason": done_reason, **stats}


async def ask(channel_id: int, user_text: str, extra_system: str = "", on_sentence=None, meta: dict | None = None,
              gate=None, on_ack=None) -> str:
    """on_sentence (async, optional): called with each sentence as it streams on a plain-text final round.
    meta (optional dict): gets "spoken", the text already handed to on_sentence.
    on_ack (async, optional): called at most once with a canned "one moment" line when a tool round runs long
    (see ack.py; off unless JARVIS_TOOL_ACK=1). Never part of the reply or of "spoken"."""
    meta = {} if meta is None else meta
    meta["spoken"] = ""
    quick = await guards.shortcut(user_text, channel_id)
    if quick is not None:
        return quick
    loop = asyncio.get_running_loop()
    tm = {"start": loop.time(), "state": 0.0, "model": 0.0, "tools": 0.0, "rounds": 0, "think": guards.needs_thinking(user_text),
          "spoken": [], "first_say": None, "gate": gate,
          "source": meta.get("source", "text"), "events": [], "tools_used": [], "called": set()}
    reply, skip_log = None, False
    try:
        reply = await _ask(channel_id, user_text, extra_system, tm, on_sentence, on_ack)
        return reply
    except (NotAddressed, asyncio.CancelledError):
        skip_log = True                     # open mic said "not for Jarvis": not an exchange
        raise
    except Exception as e:
        tm["events"].append(f"exception: {type(e).__name__}")
        raise
    finally:
        ack.disarm(tm)
        meta["spoken"] = " ".join(tm["spoken"])
        if not skip_log:
            mining.record(channel_id, user_text, reply, tm, loop.time() - tm["start"])
        first = f" | first sentence {tm['first_say']:.1f}s" if tm["first_say"] is not None else ""
        log.info("timing: state %.1fs | model %.1fs (%d rounds, think %s) | tools %.1fs | total %.1fs%s",
                 tm["state"], tm["model"], tm["rounds"], "on" if tm["think"] else "off", tm["tools"],
                 loop.time() - tm["start"], first)


async def _ask(channel_id: int, user_text: str, extra_system: str, tm: dict, on_sentence=None, on_ack=None) -> str:
    loop = asyncio.get_running_loop()
    hist = memory_store.history[channel_id]
    t0 = loop.time()
    state = await lab_state.build_state()
    tm["state"] = loop.time() - t0
    msgs = lab_state.build_messages(channel_id, user_text, state, extra_system)
    tools = routing.select_tools(user_text)
    if guards.HEALTH_RX.search(user_text):
        # fetch the health snapshot up front and hand it over as if the model had asked for it:
        # one model round instead of two or three
        t0 = loop.time()
        snap = await registry.run_tool("get_quick_status", {})
        tm["tools"] += loop.time() - t0
        msgs += [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_quick_status", "arguments": {}}}]},
                 {"role": "tool", "tool_name": "get_quick_status", "content": json.dumps(snap, default=str)[:6000]}]
        log.info("prefetch: get_quick_status for a health question")
    think = tm["think"] = tm["think"] and THINK_OK
    called = tm["called"]
    nudged = False
    for _ in range(6):
        # Context length comes from the server (OLLAMA_CONTEXT_LENGTH in vult's zz-gpu.conf), so the bot,
        # the briefing and the warm-up all use the same value and Ollama never reloads the model between them.
        # Cap output so a runaway generation (a small model stuck repeating itself) ends in seconds, not at the
        # timeout. Thinking needs room for its reasoning; plain replies and tool calls are short.
        payload = {"model": MODEL, "messages": msgs, "tools": tools, "stream": False, "think": think,
                   "options": model_options(think)}
        t0 = loop.time()
        ss = _stream_plan(on_sentence, think, nudged, msgs, called, user_text, channel_id, tm, loop)
        if ss:
            data = await _chat_streamed(payload, ss)
        else:
            async with net.session.post(f"{OLLAMA}/api/chat", json=payload, timeout=T(180)) as r:
                r.raise_for_status()
                data = await r.json()
        tm["model"] += loop.time() - t0
        tm["rounds"] += 1
        _log_stats(data, bool(ss))
        msg = data.get("message", {})
        calls = msg.get("tool_calls") or []
        if not calls and data.get("done_reason") == "length":
            tm["events"].append("runaway")
            log.warning("runaway: reply hit the %d-token cap (think %s)", payload["options"]["num_predict"], think)
            if not think and not tm.get("runaway_retried"):
                tm["runaway_retried"] = True
                think = tm["think"] = THINK_OK          # one retry with reasoning usually breaks the loop
                continue
            msg = {**msg, "content": (msg.get("content") or "")[:1500].rstrip() + " ... (I got stuck there, sir; ask me again?)"}
        if not calls:
            raw = re.sub(r"<think>.*?</think>", "", msg.get("content", ""), flags=re.S).strip()
            # Empty or "I'll do X" reply: retry ONCE. Models that can think rerun with thinking; models that can't
            # (gemma) get told to act instead. Never retry after something was already spoken (voice would repeat
            # it), and never more than once (a non-thinking model reruns identically and burns all 6 rounds).
            if (not think and (not raw or guards.ANNOUNCE_RX.search(raw)) and not tm.get("retried")
                    and not tm["spoken"]):
                tm["retried"] = True
                tm["events"].append("retry: " + ("empty" if not raw else "announced"))
                if THINK_OK:
                    think = tm["think"] = True
                    log.info("retry: fast path gave %s; rerunning with thinking", "nothing" if not raw else "an announcement")
                else:
                    log.info("retry: fast path gave %s; telling the model to act", "nothing" if not raw else "an announcement")
                    msgs += [{"role": "assistant", "content": raw or "(nothing)"},
                             {"role": "user", "content": "Don't announce it. If that needs an action, call request_action "
                              "(or the right tool) now. Otherwise just answer in one or two sentences."}]
                continue
            reply = raw or "(no reply)"
            used_tool = any(m.get("role") == "tool" for m in msgs)
            # Claimed it saved/changed/noted something but no tool ran (Dec 13: "I have noted your preference").
            if not used_tool and DONE_CLAIM_RX.search(reply):
                if ss or tm.get("spoken"):
                    tm["events"].append("claim_spoken")   # already said aloud; mining flags it
                elif not tm.get("claim_nudged"):
                    tm["claim_nudged"] = True
                    tm["events"].append("nudge_claim")
                    msgs += [{"role": "assistant", "content": reply},
                             {"role": "user", "content": "No tool ran, so nothing was saved, noted or changed - don't claim it was. "
                              "Answer the actual question. If it's about something the lab did, call the status tool first."}]
                    continue
                else:
                    tm["events"].append("claim_blocked")
                    reply = "Correction, sir: I haven't saved or changed anything - no tool ran. Ask again and I'll check properly."
            used_names = {m.get("tool_name") for m in msgs if m.get("role") == "tool"}
            web_used = used_names & {"web_search", "fetch_page", "get_headlines", "get_weather", "get_calendar"}
            if not nudged and not web_used and (guards.CLAIM_RX.search(reply) or guards.SEARCH_RX.search(user_text)):
                nudged = True
                tm["events"].append("nudge_search")
                log.info("nudge: %s without searching", "claimed a search" if guards.CLAIM_RX.search(reply) else "news-type question answered")
                msgs += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": "That needs a live search: call web_search now (then fetch_page if the snippets are thin) and answer only from what it returns. If it finds nothing solid, say so."}]
                continue
            if not nudged and not used_tool and (guards.PROMISE_RX.search(reply) or guards.STATUS_RX.search(user_text)
                                                 or guards.DOUBT_RX.search(user_text)):
                nudged = True
                tm["events"].append("nudge_tool")
                log.info("nudge: model answered without a tool; asking it to call one")
                msgs += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": "Don't announce it or answer from memory. Call the right tool now and answer from its result."}]
                continue
            await pass_gate(tm)
            forced = []
            for act in guards.wanted_actions(guards.resolve_refs(user_text, channel_id)):
                if act in called:
                    continue
                res = await lab_actions.tool_request_action({"action": act, "reason": f"Mitch asked: {user_text[:200]}", "_via": "guard"})
                log.info("guard: model skipped request_action, forced %s -> %s", act, res)
                tm["events"].append(f"guard_forced: {act}")
                forced.append(res.get("error") or res.get("skipped") or
                              f"Approval box posted for: {ACTIONS[act]}. {res.get('note') + ' ' if res.get('note') else ''}"
                              "Nothing happens until you click Approve.")
                if "status" in res or "skipped" in res:
                    called.add(act)
            if forced:
                reply = "\n".join(forced)
            if called:
                # Keep action turns out of history: a text-only "approval posted" reply there
                # teaches the model to answer the next request without calling the tool.
                return reply
            ts = datetime.datetime.now(TZ).timestamp()
            hist.append({"role": "user", "content": user_text, "ts": ts})
            hist.append({"role": "assistant", "content": reply, "ts": ts})
            memory_store._hist_save()
            return reply
        msgs.append(msg)
        await pass_gate(tm)
        ack.arm(on_ack, tm, [c.get("function", {}).get("name") or "?" for c in calls], loop)
        for c in calls:
            fn = c.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            log.info("tool call: %s %s", fn.get("name"), args)
            t0 = loop.time()
            result = await registry.run_tool(fn.get("name"), args)
            tm["tools"] += loop.time() - t0
            tm["tools_used"].append(fn.get("name"))
            if isinstance(result, dict) and result.get("error"):
                tm["events"].append(f"tool_error: {fn.get('name')}: {str(result['error'])[:80]}")
            if fn.get("name") == "request_action" and isinstance(result, dict) and ("status" in result or "skipped" in result):
                called.add(args.get("action"))
            msgs.append({"role": "tool", "tool_name": fn.get("name"),
                         "content": json.dumps(result, default=str)[:6000]})
    tm["events"].append("loop")
    return "I went in circles calling tools. Try rephrasing that."


def _stream_plan(on_sentence, think, nudged, msgs, called, user_text, channel_id, tm, loop):
    """A SentenceStream for this round, or None when the full reply has to be seen first: thinking rounds,
    and turns the post-reply guards would redo for reasons known up front (search/status/doubt nudges,
    actions the guard would force)."""
    if not on_sentence or think:
        return None
    used_tool = any(m.get("role") == "tool" for m in msgs)
    used_names = {m.get("tool_name") for m in msgs if m.get("role") == "tool"}
    web_used = used_names & {"web_search", "fetch_page", "get_headlines", "get_weather", "get_calendar"}
    if not nudged and not web_used and guards.SEARCH_RX.search(user_text):
        return None
    if not nudged and not used_tool and (guards.STATUS_RX.search(user_text) or guards.DOUBT_RX.search(user_text)):
        return None
    if any(a not in called for a in guards.wanted_actions(guards.resolve_refs(user_text, channel_id))):
        return None
    checks = [guards.ANNOUNCE_RX]
    if not nudged and not web_used:
        checks.append(guards.CLAIM_RX)
    if not nudged and not used_tool:
        checks.append(guards.PROMISE_RX)

    async def emit(sentence):
        await pass_gate(tm)
        ack.disarm(tm)                      # the reply itself is starting: no "one moment" over it
        if tm["first_say"] is None:
            tm["first_say"] = loop.time() - tm["start"]
        await on_sentence(sentence)
    return SentenceStream(emit, checks, tm["spoken"])
