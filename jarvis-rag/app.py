"""jarvis-rag: semantic search over the homelab repo for Jarvis.

Walks the repo (mounted read-only at /repo), chunks docs/configs/scripts, embeds them with
nomic-embed-text on vult's Ollama, and serves /search. Re-indexes every 15 min, re-embedding
only files whose hash changed. If vult/Ollama is off, /search falls back to keyword scoring,
so Jarvis still gets an answer without waking vult.
"""
import asyncio, hashlib, json, logging, math, os, re, time
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout

REPO = Path(os.getenv("REPO", "/repo"))
DATA = Path(os.getenv("DATA", "/data"))
OLLAMA = os.getenv("OLLAMA_URL", "http://192.168.0.24:11434")
MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")
INTERVAL = int(os.getenv("REINDEX_SECONDS", "900"))
INDEX = DATA / "index.json"

EXTS = {".md", ".yaml", ".yml", ".sh", ".py", ".conf", ".toml", ".service", ".timer", ".txt", ".ini"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "logs", "data"}
SKIP_FILE = re.compile(r"(^\.env)|(\.bak$)|(\.pre-.*\.bak$)|secret|\.key$|\.pem$|id_ed25519|id_rsa", re.I)
REDACT = re.compile(r"(?i)\b([\w-]*(token|password|passwd|secret|api[_-]?key|webhook)[\w-]*)(\s*[:=]\s*)(\"?)[^\s\"']{6,}")
MAX_BYTES = 200_000
CHUNK_LINES, OVERLAP, MAX_CHARS = 40, 8, 1800

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("jarvis-rag")
state = {"files": {}, "last_index": None, "last_error": None}
lock = asyncio.Lock()


def redact(text):
    return REDACT.sub(lambda m: f"{m.group(1)}{m.group(3)}{m.group(4)}[REDACTED]", text)


def wanted(p: Path):
    rel = p.relative_to(REPO)
    if any(part in SKIP_DIRS for part in rel.parts) or SKIP_FILE.search(p.name):
        return False
    return p.suffix.lower() in EXTS or p.name in {"Dockerfile", "README"}


def chunk(path, text):
    lines = text.splitlines()
    out = []
    if path.endswith(".md"):
        # split on headings, then cap size
        start, heading = 0, ""
        for i, ln in enumerate(lines + ["# END"]):
            if ln.startswith("#") and i > start:
                out.append((start, i, heading))
                start, heading = i, ln.lstrip("# ").strip()
            elif ln.startswith("#"):
                heading = ln.lstrip("# ").strip()
    else:
        step = CHUNK_LINES - OVERLAP
        for s in range(0, max(len(lines), 1), step):
            out.append((s, min(s + CHUNK_LINES, len(lines)), ""))
            if s + CHUNK_LINES >= len(lines):
                break
    chunks = []
    for s, e, h in out:
        body = "\n".join(lines[s:e]).strip()
        if not body:
            continue
        while body:  # hard cap very long sections
            piece, body = body[:MAX_CHARS], body[MAX_CHARS:]
            head = f"File: {path} (lines {s+1}-{e})" + (f" | Section: {h}" if h else "")
            chunks.append({"text": f"{head}\n{piece}", "start": s + 1, "end": e})
    return chunks


def norm(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


async def embed(session, texts, kind):
    prefix = "search_document: " if kind == "doc" else "search_query: "
    vecs = []
    for i in range(0, len(texts), 32):
        batch = [prefix + t for t in texts[i:i + 32]]
        async with session.post(f"{OLLAMA}/api/embed", json={"model": MODEL, "input": batch, "keep_alive": "30m"},
                                timeout=ClientTimeout(total=120)) as r:
            r.raise_for_status()
            vecs += [norm(v) for v in (await r.json())["embeddings"]]
    return vecs


def load():
    if INDEX.exists():
        state.update(json.loads(INDEX.read_text()))
        log.info("loaded index: %d files", len(state["files"]))


def save():
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: state[k] for k in ("files", "last_index", "last_error")}))
    tmp.replace(INDEX)


async def reindex():
    async with lock:
        seen, changed, embedded = set(), 0, 0
        try:
            async with ClientSession() as s:
                for p in sorted(REPO.rglob("*")):
                    if not p.is_file() or not wanted(p) or p.stat().st_size > MAX_BYTES:
                        continue
                    rel = str(p.relative_to(REPO))
                    seen.add(rel)
                    try:
                        raw = p.read_text(errors="replace")
                    except OSError:  # unreadable (e.g. 600 root file): skip it
                        seen.discard(rel)
                        continue
                    sha = hashlib.sha256(raw.encode()).hexdigest()
                    old = state["files"].get(rel)
                    if old and old["sha"] == sha and all(c.get("vec") for c in old["chunks"]):
                        continue
                    chunks = chunk(rel, redact(raw))
                    try:
                        vecs = await embed(s, [c["text"] for c in chunks], "doc") if chunks else []
                        for c, v in zip(chunks, vecs):
                            c["vec"] = v
                        embedded += len(chunks)
                    except Exception as e:  # vult off: keep text for keyword search, embed next round
                        state["last_error"] = f"embed: {e!r}"
                    state["files"][rel] = {"sha": sha, "chunks": chunks}
                    changed += 1
            for gone in set(state["files"]) - seen:
                del state["files"][gone]
            state["last_index"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if embedded or changed:
                state["last_error"] = state["last_error"] if changed and not embedded else None
            save()
        except Exception as e:
            state["last_error"] = repr(e)
            log.exception("reindex failed")
        n = sum(len(f["chunks"]) for f in state["files"].values())
        log.info("reindex: %d files changed, %d chunks embedded, %d total chunks", changed, embedded, n)
        return {"files": len(state["files"]), "chunks": n, "changed": changed, "embedded": embedded,
                "last_error": state["last_error"]}


TOK = re.compile(r"[a-z0-9_.:/-]{2,}")


def keyword_scores(q, chunks):
    terms = set(TOK.findall(q.lower())) - {"the", "is", "on", "what", "how", "does", "my", "and", "for", "in", "of", "to"}
    out = []
    for c in chunks:
        t = c["text"].lower()
        hits = sum(1 for w in terms if w in t)
        out.append(hits / (len(terms) or 1))
    return out


async def search(request):
    q = request.query.get("q", "").strip()
    k = min(int(request.query.get("k", 5)), 10)
    if not q:
        return web.json_response({"error": "q required"}, status=400)
    flat = [(path, c) for path, f in state["files"].items() for c in f["chunks"]]
    if not flat:
        return web.json_response({"mode": "empty", "results": []})
    kw = keyword_scores(q, [c for _, c in flat])
    mode, scores = "keyword", kw
    try:
        async with ClientSession() as s:
            qv = (await embed(s, [q], "query"))[0]
        scores = [(sum(a * b for a, b in zip(qv, c["vec"])) if c.get("vec") else 0) + 0.15 * kwv
                  for (_, c), kwv in zip(flat, kw)]
        mode = "semantic"
    except Exception as e:
        log.info("embed unavailable, keyword fallback: %r", e)
    ranked = sorted(zip(scores, flat), key=lambda x: x[0], reverse=True)[:k]
    results = [{"path": p, "lines": f"{c['start']}-{c['end']}", "score": round(sc, 3),
                "text": c["text"].split("\n", 1)[1][:1200]} for sc, (p, c) in ranked if sc > 0]
    return web.json_response({"mode": mode, "results": results})


async def health(_):
    n = sum(len(f["chunks"]) for f in state["files"].values())
    e = sum(1 for f in state["files"].values() for c in f["chunks"] if c.get("vec"))
    return web.json_response({"ok": True, "files": len(state["files"]), "chunks": n, "embedded": e,
                              "last_index": state["last_index"], "last_error": state["last_error"]})


async def do_reindex(_):
    return web.json_response(await reindex())


async def loop(app):
    async def run():
        while True:
            await reindex()
            await asyncio.sleep(INTERVAL)
    app["task"] = asyncio.create_task(run())
    yield
    app["task"].cancel()


def main():
    load()
    app = web.Application()
    app.add_routes([web.get("/health", health), web.get("/search", search), web.post("/reindex", do_reindex)])
    app.cleanup_ctx.append(loop)
    web.run_app(app, port=8000, access_log=None)


if __name__ == "__main__":
    main()
