"""Reminders (and the reminder loop) and iCloud calendar."""
import asyncio
import datetime
import json
import os

from .config import CHANNEL_ID, ICLOUD_DEFAULT_CAL, ICLOUD_PASS, ICLOUD_USER, OWNER_ID, REMINDERS_FILE, TZ, log
from .dclient import client



# ---------------------------------------------------------------------------
# Reminders (Discord ping), iCloud calendar, container logs, NAS files
# ---------------------------------------------------------------------------
def _reminders_load():
    try:
        return json.load(open(REMINDERS_FILE))
    except (FileNotFoundError, ValueError):
        return []


def _reminders_save(items):
    os.makedirs(os.path.dirname(REMINDERS_FILE), exist_ok=True)
    tmp = REMINDERS_FILE + ".tmp"
    json.dump(items, open(tmp, "w"), indent=1)
    os.replace(tmp, REMINDERS_FILE)


def _parse_local(s: str) -> datetime.datetime:
    d = datetime.datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    return d.replace(tzinfo=TZ) if d.tzinfo is None else d.astimezone(TZ)


async def tool_set_reminder(args):
    try:
        when = _parse_local(args["when"])
    except Exception:
        return {"error": "couldn't understand the time; use ISO like 2026-11-19T17:30"}
    if when <= datetime.datetime.now(TZ):
        return {"error": f"{when:%a %b %d %I:%M %p} is in the past"}
    items = _reminders_load()
    rid = max([i["id"] for i in items], default=0) + 1
    items.append({"id": rid, "when": when.isoformat(), "text": str(args.get("text", "")).strip()[:300]})
    _reminders_save(items)
    return {"ok": True, "id": rid, "when": f"{when:%A %b %d, %I:%M %p}"}


async def tool_list_reminders(_args):
    items = sorted(_reminders_load(), key=lambda i: i["when"])
    return [{"id": i["id"], "when": f"{_parse_local(i['when']):%a %b %d, %I:%M %p}", "text": i["text"]} for i in items] or {"reminders": "none"}


async def tool_cancel_reminder(args):
    items = _reminders_load()
    keep = [i for i in items if i["id"] != int(args.get("id", -1))]
    if len(keep) == len(items):
        return {"error": "no reminder with that id"}
    _reminders_save(keep)
    return {"ok": True}


async def reminder_loop():
    while True:
        try:
            items = _reminders_load()
            now = datetime.datetime.now(TZ)
            due = [i for i in items if _parse_local(i["when"]) <= now]
            if due:
                ch = client.get_channel(CHANNEL_ID)
                for i in due:
                    if ch:
                        await ch.send(f"<@{OWNER_ID}> ⏰ **Reminder:** {i['text']}")
                _reminders_save([i for i in items if i not in due])
        except Exception:
            log.exception("reminder loop")
        await asyncio.sleep(20)


def _cal_calendars():
    import caldav
    if not (ICLOUD_USER and ICLOUD_PASS):
        raise RuntimeError("iCloud calendar not configured")
    principal = caldav.DAVClient(url="https://caldav.icloud.com/", username=ICLOUD_USER, password=ICLOUD_PASS).principal()
    return principal.calendars()


def _cal_read(start, end):
    out = []
    for cal in _cal_calendars():
        try:
            evs = cal.search(start=start, end=end, event=True, expand=True)
        except Exception:
            continue
        for ev in evs:
            c = ev.icalendar_component
            ds, de = c.get("dtstart"), c.get("dtend")
            sv = ds.dt if ds else None
            allday = sv is not None and not isinstance(sv, datetime.datetime)
            fmt = (lambda v: v.strftime("%a %b %d") if allday else v.astimezone(TZ).strftime("%a %b %d %I:%M %p")) if sv else None
            out.append({"calendar": cal.name, "title": str(c.get("summary", "")), "all_day": allday,
                        "start": fmt(sv) if sv else "", "end": fmt(de.dt) if de else "",
                        "location": str(c.get("location", "") or ""), "_sort": str(sv)})
    out.sort(key=lambda e: e["_sort"])
    for e in out:
        e.pop("_sort")
    return out


def _cal_add(title, start, end, location, cal_name):
    cals = _cal_calendars()
    want = (cal_name or ICLOUD_DEFAULT_CAL).lower()
    cal = next((c for c in cals if want and c.name and c.name.lower() == want), None) or cals[0]
    kw = {"dtstart": start, "dtend": end, "summary": title}
    if location:
        kw["location"] = location
    cal.save_event(**kw)
    return cal.name


async def tool_get_calendar(args):
    today = datetime.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        start = _parse_local(args["start"]) if args.get("start") else today
        end = _parse_local(args["end"]) if args.get("end") else start + datetime.timedelta(days=7)
        if end <= start:
            end = start + datetime.timedelta(days=1)
    except Exception:
        return {"error": "bad date; use ISO like 2026-11-20"}
    evs = await asyncio.get_running_loop().run_in_executor(None, _cal_read, start, end)
    return {"from": f"{start:%a %b %d}", "to": f"{end:%a %b %d}", "events": evs[:40]}


async def tool_add_calendar_event(args):
    title = str(args.get("title", "")).strip()
    raw = str(args.get("start", "")).strip()
    try:
        if len(raw) == 10:  # all-day
            start = datetime.date.fromisoformat(raw)
            end = datetime.date.fromisoformat(args["end"][:10]) if args.get("end") else start + datetime.timedelta(days=1)
        else:
            start = _parse_local(raw)
            end = _parse_local(args["end"]) if args.get("end") else start + datetime.timedelta(hours=1)
    except Exception:
        return {"error": "bad date/time; use ISO like 2026-11-20T15:00"}
    name = await asyncio.get_running_loop().run_in_executor(
        None, _cal_add, title, start, end, str(args.get("location") or ""), str(args.get("calendar") or ""))
    return {"ok": True, "calendar": name, "title": title, "start": str(start), "end": str(end)}
