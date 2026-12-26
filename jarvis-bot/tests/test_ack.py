"""Offline tests for the long-tool acknowledgment (jarvis/ack.py + its wiring in agent.ask).

No network, no Ollama, no Discord: third-party modules are stubbed and the Ollama /api/chat call is faked.
Run from jarvis-bot/:  unshare -rn python3 -m unittest discover -s tests -v
"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

# ---- stub third-party modules so the package imports without its deps installed ----
_aiohttp = types.ModuleType("aiohttp")
_aiohttp.ClientTimeout = lambda total=None: total
_aiohttp.ClientSession = object
_aiohttp.web = types.ModuleType("aiohttp.web")
sys.modules.setdefault("aiohttp", _aiohttp)
sys.modules.setdefault("aiohttp.web", _aiohttp.web)
for _name in ("discord", "feedparser", "bs4", "caldav"):
    sys.modules.setdefault(_name, mock.MagicMock())

_tmp = tempfile.mkdtemp(prefix="jarvis-ack-test-")
os.environ.update({"DISCORD_BOT_TOKEN": "x", "JARVIS_CHANNEL_ID": "1", "JARVIS_OWNER_ID": "1", "NETBOX_TOKEN": "x",
                   "MEMORY_FILE": f"{_tmp}/m.json", "HISTORY_FILE": f"{_tmp}/h.json",
                   "REMINDERS_FILE": f"{_tmp}/r.json", "ACTION_LOG_FILE": f"{_tmp}/a.jsonl",
                   "OLLAMA_MODEL": "qwen3:14b"})
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jarvis import ack, agent, guards, lab_state, memory_store, mining, net, registry, routing  # noqa: E402

TOOL_ROUND = {"message": {"role": "assistant", "content": "", "tool_calls": []}, "done_reason": "stop"}
REPLY = "The NAS is fine, sir. Remarkably dull, in fact."


class _Resp:
    def __init__(self, data, delay):
        self.data, self.delay = data, delay

    async def __aenter__(self):
        await asyncio.sleep(self.delay)
        return self

    async def __aexit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self.data

    @property
    def content(self):
        async def lines():
            words = self.data["message"].get("content", "").split(" ")
            for i, w in enumerate(words):
                chunk = w + (" " if i < len(words) - 1 else "")
                yield (json.dumps({"message": {"content": chunk}}) + "\n").encode()
            if self.data["message"].get("tool_calls"):
                yield (json.dumps({"message": {"tool_calls": self.data["message"]["tool_calls"]}}) + "\n").encode()
            yield (json.dumps({"done": True, "done_reason": "stop"}) + "\n").encode()
        return lines()


class _Session:
    """Round 1: call `tool`. Round 2: plain reply. Each model round takes `model_s`."""
    def __init__(self, tool, model_s):
        self.tool, self.model_s, self.n = tool, model_s, 0

    def post(self, url, json=None, timeout=None):
        self.n += 1
        if self.n == 1:
            data = {"message": {"role": "assistant", "content": "",
                                "tool_calls": [{"function": {"name": self.tool, "arguments": {}}}]}, "done_reason": "stop"}
        else:
            data = {"message": {"role": "assistant", "content": REPLY}, "done_reason": "stop"}
        return _Resp(data, self.model_s)


class AckTest(unittest.TestCase):
    def setUp(self):
        memory_store.history.clear()
        ack._last["line"] = ""
        self.patches = [
            mock.patch.object(guards, "shortcut", mock.AsyncMock(return_value=None)),
            mock.patch.object(guards, "needs_thinking", lambda t: False),
            mock.patch.object(lab_state, "build_state", mock.AsyncMock(return_value="STATE: test")),
            mock.patch.object(lab_state, "build_messages",
                              lambda c, u, s, e="": [{"role": "system", "content": "sys"}, {"role": "user", "content": u}]),
            mock.patch.object(routing, "select_tools", lambda t: []),
            mock.patch.object(memory_store, "_hist_save", lambda: None),
            mock.patch.object(mining, "record", lambda *a, **k: None),
            mock.patch.object(ack, "ENABLED", True),
            mock.patch.object(ack, "AFTER_S", 0.2),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def run_turn(self, tool="get_drives", tool_s=0.0, model_s=0.0, stream=False, on_ack=True):
        acks, said, meta = [], [], {}

        async def fake_tool(name, args):
            await asyncio.sleep(tool_s)
            return {"ok": True}

        async def go():
            net.session = _Session(tool, model_s)
            with mock.patch.object(registry, "run_tool", fake_tool):
                async def a(line):
                    acks.append(line)

                async def s(line):
                    said.append(line)
                return await agent.ask(1, "how are the drives on the nas", on_sentence=s if stream else None,
                                       meta=meta, on_ack=a if on_ack else None)
        reply = asyncio.run(go())
        return reply, acks, said, meta

    def test_slow_tool_acks_once(self):
        reply, acks, _, meta = self.run_turn(tool_s=0.4)
        self.assertEqual(reply, REPLY)
        self.assertEqual(len(acks), 1)
        self.assertIn(acks[0], ack.LINES["lab"])
        self.assertEqual(meta["spoken"], "")

    def test_slow_model_round_after_tool_acks(self):
        _, acks, _, _ = self.run_turn(tool_s=0.0, model_s=0.3)    # fast tool, but the reply round runs past 0.2 s
        self.assertEqual(len(acks), 1)

    def test_fast_turn_no_ack(self):
        _, acks, _, _ = self.run_turn(tool_s=0.0, model_s=0.0)
        self.assertEqual(acks, [])

    def test_web_tool_acks_at_once(self):
        _, acks, _, _ = self.run_turn(tool="web_search", tool_s=0.0)
        self.assertEqual(len(acks), 1)
        self.assertIn(acks[0], ack.LINES["web"])

    def test_disabled_never_acks(self):
        with mock.patch.object(ack, "ENABLED", False):
            _, acks, _, _ = self.run_turn(tool="web_search", tool_s=0.4)
        self.assertEqual(acks, [])

    def test_no_callback_no_ack(self):
        reply, acks, _, _ = self.run_turn(tool="web_search", tool_s=0.4, on_ack=False)
        self.assertEqual((reply, acks), (REPLY, []))

    def test_streamed_reply_unaffected(self):
        """The ack is not part of 'spoken', so voice_api._rest and eval --stream's prefix check still hold."""
        reply, acks, said, meta = self.run_turn(tool="web_search", stream=True)
        self.assertEqual(len(acks), 1)
        self.assertTrue(said)
        self.assertNotIn(acks[0], said)
        self.assertEqual(meta["spoken"], " ".join(said))
        self.assertTrue(" ".join(reply.split()).startswith(" ".join(meta["spoken"].split())))

    def test_no_ack_once_reply_is_speaking(self):
        tm = {"start": 0.0, "spoken": ["Already talking."], "first_say": 1.0, "events": []}
        got = []

        async def a(line):
            got.append(line)

        async def go():
            ack.arm(a, tm, ["web_search"], asyncio.get_running_loop())
            await asyncio.sleep(0.05)
        asyncio.run(go())
        self.assertEqual(got, [])

    def test_ack_is_not_flagged_as_a_miss(self):
        """An ack goes to the exchange log as a note; only events put a turn in the weekly miss review."""
        seen = {}
        with mock.patch.object(mining, "record", lambda c, u, r, tm, t: seen.update(tm)):
            _, acks, _, _ = self.run_turn(tool_s=0.4)
        self.assertEqual(len(acks), 1)
        self.assertEqual(seen["events"], [])
        self.assertTrue(seen["notes"][0].startswith("ack: get_drives"))

    def test_lines_long_enough_for_own_clip(self):
        for lines in ack.LINES.values():
            for line in lines:
                self.assertGreaterEqual(len(line), 20, line)   # jarvis-voice STREAM_MIN_CHARS


if __name__ == "__main__":
    unittest.main()
