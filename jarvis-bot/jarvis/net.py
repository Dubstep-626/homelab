"""Shared aiohttp session (created in on_ready) and HTTP/Prometheus/NetBox helpers."""
import aiohttp
import json

from .config import NB_TOKEN, NETBOX, PROM, T
session: aiohttp.ClientSession | None = None


async def http_json(method: str, url: str, **kw):
    kw.setdefault("timeout", T(20))
    async with session.request(method, url, **kw) as r:
        text = await r.text()
        try:
            data = json.loads(text)
        except ValueError:
            data = {"raw": text[:300]}
        if r.status >= 400:
            data = {"http_status": r.status, "body": data}
        return data


async def prom(query: str):
    d = await http_json("GET", f"{PROM}/api/v1/query", params={"query": query})
    if "data" not in d:
        b = d.get("body") if isinstance(d.get("body"), dict) else d
        why = str(b.get("error") or b.get("raw") or d)[:300]
        raise RuntimeError(f"prometheus rejected the query ({b.get('errorType', d.get('http_status', '?'))}): {why}")
    return d["data"].get("result", [])


async def netbox(path: str, params=None):
    return await http_json("GET", f"{NETBOX}/api/{path}", params=params,
                           headers={"Authorization": f"Bearer {NB_TOKEN}"})
