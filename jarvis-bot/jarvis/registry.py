"""Maps tool names to functions and runs them."""
from .config import BRIEFING_HOOK, N8N_HOOK_TOKEN, T, log
from . import lab_actions, memory_store, net, tools_lab, tools_personal, tools_web


TOOL_FUNCS = {
    "get_lab_status": tools_lab.tool_lab_status,
    "list_devices": tools_lab.tool_list_devices,
    "get_device_info": tools_lab.tool_device_info,
    "host_metrics": tools_lab.tool_host_metrics,
    "query_prometheus": tools_lab.tool_promql,
    "lockdown_status": tools_lab.tool_lockdown_status,
    "lockdown_on": tools_lab.tool_lockdown_on,
    "security_scan": tools_lab.tool_security_scan,
    "set_reminder": tools_personal.tool_set_reminder,
    "list_reminders": tools_personal.tool_list_reminders,
    "cancel_reminder": tools_personal.tool_cancel_reminder,
    "get_calendar": tools_personal.tool_get_calendar,
    "add_calendar_event": tools_personal.tool_add_calendar_event,
    "list_containers": tools_lab.tool_list_containers,
    "get_container_logs": tools_lab.tool_container_logs,
    "search_files": tools_lab.tool_search_files,
    "find_files": tools_lab.tool_find_files,
    "read_file": tools_lab.tool_read_file,
    "get_weather": tools_web.tool_weather,
    "get_headlines": tools_web.tool_headlines,
    "web_search": tools_web.tool_search,
    "fetch_page": tools_web.tool_fetch,
    "request_action": lab_actions.tool_request_action,
    "search_lab_docs": tools_lab.tool_search_lab_docs,
}


async def tool_run_briefing(_args):
    headers = {"X-Jarvis-Token": N8N_HOOK_TOKEN} if N8N_HOOK_TOKEN else {}
    res = await net.http_json("POST", BRIEFING_HOOK, json={"source": "jarvis"}, headers=headers, timeout=T(15))
    if "http_status" in res:
        return {"error": f"briefing webhook failed: {res}"}
    return {"status": f"Briefing started (n8n execution {res.get('executionId', '?')}). It will post in Discord in a few minutes."}


EXTRA_TOOLS = {"run_briefing": tool_run_briefing, "get_quick_status": tools_lab.tool_quick_status, "get_drives": tools_lab.tool_get_drives,
               "remember": memory_store.tool_remember, "forget": memory_store.tool_forget}


async def run_tool(name, args):
    fn = TOOL_FUNCS.get(name) or EXTRA_TOOLS.get(name)
    if not fn:
        return {"error": f"no such tool {name}"}
    try:
        return await fn(args)
    except Exception as e:
        log.exception("tool %s failed", name)
        return {"error": f"{type(e).__name__}: {e}"}
