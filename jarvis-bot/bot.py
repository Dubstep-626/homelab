"""Jarvis - Discord text bot (entry point; the code lives in jarvis/) for the homelab (Phase 5a).

Listens in #jarvis (and on @mentions) for messages from the owner only, thinks with
gemma4:12b on the X570 via Ollama tool calling, reads the lab through Prometheus,
NetBox and control-api, and routes anything that changes state through the n8n
approval workflow (Approve/Deny buttons in Discord). It never acts directly.
"""
import aiohttp
import asyncio
import discord

from jarvis.config import CHANNEL_ID, OWNER_ID, TOKEN, log
from jarvis.prompts import GAMING_MSG
from jarvis.dclient import client
from jarvis import agent, guards, lab_actions, lab_state, memory_store, mining, net, tools_personal, voice_api, warm, watchers


@client.event
async def on_ready():
    if net.session is None:
        net.session = aiohttp.ClientSession()
    await voice_api.start_api()
    if not memory_store.history:
        memory_store._hist_load()
    if not getattr(client, '_reminders_started', False):
        client._reminders_started = True
        asyncio.create_task(tools_personal.reminder_loop())
        asyncio.create_task(lab_state.state_refresher())
        asyncio.create_task(watchers.watcher_loop())
        asyncio.create_task(mining.review_loop())
        asyncio.create_task(warm.warm_loop())
    log.info("Logged in as %s; listening in channel %s for owner %s", client.user, CHANNEL_ID, OWNER_ID)


@client.event
async def on_message(m: discord.Message):
    if m.author.bot or m.author.id != OWNER_ID:
        return
    if m.channel.id != CHANNEL_ID and client.user not in m.mentions:
        return
    text = m.content.replace(f"<@{client.user.id}>", "").replace(f"<@!{client.user.id}>", "").strip()
    if not text:
        return
    watchers.last_activity["t"] = asyncio.get_running_loop().time()
    if text.lower() in {"reset", "forget", "new topic"}:
        memory_store.history[m.channel.id].clear()
        memory_store._hist_save()
        await m.reply("Context cleared. (Things you asked me to remember stay; say 'forget #N' to drop one.)")
        return
    if text.lower() in {"review misses", "miss review"}:
        await mining.post_review(7)
        return
    if await lab_actions.gaming_mode():
        await m.reply(GAMING_MSG)
        return
    quick = await guards.shortcut(text, m.channel.id)
    if quick is not None:
        await m.reply(quick)
        return
    if not await lab_actions.ensure_brain(m.channel):
        return
    async with m.channel.typing():
        try:
            task = asyncio.create_task(agent.ask(m.channel.id, text))
            done, _ = await asyncio.wait({task}, timeout=6)
            if not done:
                await m.reply("On it, this one takes a few seconds…")
            reply = await task
        except Exception as e:
            log.exception("ask failed")
            reply = f"Something broke on my end: {type(e).__name__}: {e}"
    for i in range(0, len(reply), 1900):
        chunk = reply[i:i + 1900]
        if i == 0:
            await m.reply(chunk)
        else:
            await m.channel.send(chunk)


if __name__ == "__main__":  # eval.py imports this module without connecting
    client.run(TOKEN)
