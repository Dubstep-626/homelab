"""The ask loop: STATE + history -> Ollama tool calling -> guards -> reply."""
import asyncio
import datetime
import json
import os
import re

from .config import ACTIONS, MODEL, OLLAMA, T, TZ, log
from . import guards, lab_actions, lab_state, memory_store, net, registry, routing


MAX_TOKENS = int(os.getenv("JARVIS_MAX_TOKENS", "700"))
# JARVIS_SAMPLING=qwen: Qwen3's recommended settings per mode (non-thinking 0.7/0.8, thinking 0.6/0.95, top_k 20,
# presence penalty 1.5 for quantized models). =default: whatever the Ollama model file sets (one set for both modes).
SAMPLING = os.getenv("JARVIS_SAMPLING", "default")   # production stays as-is until the eval says otherwise
_QWEN = {False: {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0, "presence_penalty": 1.5},
         True: {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0, "presence_penalty": 1.5}}


# GEMMA_ADAPTER: per-family settings. Qwen unchanged; gemma gets low-temperature sampling for steadier
# tool calls and never thinks (it burned the whole think budget on conditionals in the Dec 2026 shootout).
IS_GEMMA = MODEL.lower().startswith("gemma")
THINK_OK = not IS_GEMMA
_GEMMA = {"temperature": float(os.getenv("JARVIS_GEMMA_TEMP", "0.3")), "top_p": 0.95, "top_k": 64}


def model_options(think: bool) -> dict:
    opts = {"num_predict": MAX_TOKENS_THINK if think else MAX_TOKENS}
    if SAMPLING == "qwen":
        opts.update(_QWEN[bool(think)])
    elif IS_GEMMA and SAMPLING in ("default", "gemma"):
        opts.update(_GEMMA)
    return opts
MAX_TOKENS_THINK = int(os.getenv("JARVIS_MAX_TOKENS_THINK", "3000"))


async def ask(channel_id: int, user_text: str, extra_system: str = "") -> str:
    quick = await guards.shortcut(user_text, channel_id)
    if quick is not None:
        return quick
    loop = asyncio.get_running_loop()
    tm = {"start": loop.time(), "state": 0.0, "model": 0.0, "tools": 0.0, "rounds": 0, "think": guards.needs_thinking(user_text)}
    try:
        return await _ask(channel_id, user_text, extra_system, tm)
    finally:
        log.info("timing: state %.1fs | model %.1fs (%d rounds, think %s) | tools %.1fs | total %.1fs",
                 tm["state"], tm["model"], tm["rounds"], "on" if tm["think"] else "off", tm["tools"],
                 loop.time() - tm["start"])


async def _ask(channel_id: int, user_text: str, extra_system: str, tm: dict) -> str:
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
    called = set()
    nudged = False
    for _ in range(6):
        # Context length comes from the server (OLLAMA_CONTEXT_LENGTH in vult's zz-gpu.conf), so the bot,
        # the briefing and the warm-up all use the same value and Ollama never reloads the model between them.
        # Cap output so a runaway generation (a small model stuck repeating itself) ends in seconds, not at the
        # timeout. Thinking needs room for its reasoning; plain replies and tool calls are short.
        payload = {"model": MODEL, "messages": msgs, "tools": tools, "stream": False, "think": think,
                   "options": model_options(think)}
        t0 = loop.time()
        async with net.session.post(f"{OLLAMA}/api/chat", json=payload, timeout=T(180)) as r:
            r.raise_for_status()
            data = await r.json()
        tm["model"] += loop.time() - t0
        tm["rounds"] += 1
        msg = data.get("message", {})
        calls = msg.get("tool_calls") or []
        if not calls and data.get("done_reason") == "length":
            log.warning("runaway: reply hit the %d-token cap (think %s)", payload["options"]["num_predict"], think)
            if not think and not tm.get("runaway_retried"):
                tm["runaway_retried"] = True
                think = tm["think"] = THINK_OK          # one retry with reasoning usually breaks the loop
                continue
            msg = {**msg, "content": (msg.get("content") or "")[:1500].rstrip() + " ... (I got stuck there, sir; ask me again?)"}
        if not calls:
            raw = re.sub(r"<think>.*?</think>", "", msg.get("content", ""), flags=re.S).strip()
            if not think and (not raw or guards.ANNOUNCE_RX.search(raw)):
                think = tm["think"] = THINK_OK
                log.info("retry: fast path gave %s; rerunning with thinking", "nothing" if not raw else "an announcement")
                continue
            reply = raw or "(no reply)"
            used_tool = any(m.get("role") == "tool" for m in msgs)
            used_names = {m.get("tool_name") for m in msgs if m.get("role") == "tool"}
            web_used = used_names & {"web_search", "fetch_page", "get_headlines", "get_weather", "get_calendar"}
            if not nudged and not web_used and (guards.CLAIM_RX.search(reply) or guards.SEARCH_RX.search(user_text)):
                nudged = True
                log.info("nudge: %s without searching", "claimed a search" if guards.CLAIM_RX.search(reply) else "news-type question answered")
                msgs += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": "That needs a live search: call web_search now (then fetch_page if the snippets are thin) and answer only from what it returns. If it finds nothing solid, say so."}]
                continue
            if not nudged and not used_tool and (guards.PROMISE_RX.search(reply) or guards.STATUS_RX.search(user_text)
                                                 or guards.DOUBT_RX.search(user_text)):
                nudged = True
                log.info("nudge: model answered without a tool; asking it to call one")
                msgs += [{"role": "assistant", "content": reply},
                         {"role": "user", "content": "Don't announce it or answer from memory. Call the right tool now and answer from its result."}]
                continue
            forced = []
            for act in guards.wanted_actions(guards.resolve_refs(user_text, channel_id)):
                if act in called:
                    continue
                res = await lab_actions.tool_request_action({"action": act, "reason": f"Mitch asked: {user_text[:200]}", "_via": "guard"})
                log.info("guard: model skipped request_action, forced %s -> %s", act, res)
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
            if fn.get("name") == "request_action" and isinstance(result, dict) and ("status" in result or "skipped" in result):
                called.add(args.get("action"))
            msgs.append({"role": "tool", "tool_name": fn.get("name"),
                         "content": json.dumps(result, default=str)[:6000]})
    return "I went in circles calling tools. Try rephrasing that."
