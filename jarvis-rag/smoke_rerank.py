"""Offline smoke test for jarvis-rag's RERANK_URL step. No Ollama, no vult, no lab access.

  python smoke_rerank.py                         # fake reranker on localhost: rerank + every fallback path
  python smoke_rerank.py --real http://HOST:PORT # also rerank real repo chunks through a running jarvis-rerank

On the lab, after host/x570/rerank-run.sh (needs only aiohttp, which the jarvis-rag image has):
  docker compose exec jarvis-rag python /repo/jarvis-rag/smoke_rerank.py --real http://192.168.0.24:8011
The index goes to a temp dir; the service's own index is untouched.
"""
import asyncio, json, os, sys, tempfile, time
from pathlib import Path

from aiohttp import web

HERE = Path(__file__).resolve().parent
os.environ.setdefault("REPO", str(HERE.parent))
os.environ["DATA"] = tempfile.mkdtemp(prefix="rag-smoke-")
os.environ["OLLAMA_URL"] = "http://127.0.0.1:9"  # nothing listens: keyword first stage (also in the container)
sys.path.insert(0, str(HERE))
import app  # noqa: E402

QUERIES = [
    ("which port does the speech to text service on vult use", "8010"),
    ("how do I apply host files with the manifest installer", "install"),
    ("what renews the wildcard TLS certificate", "certbot"),
]


class Req:
    def __init__(self, **q):
        self.query = {k: str(v) for k, v in q.items()}


async def call(**q):
    return json.loads((await app.search(Req(**q))).text)


def hits(res):
    return [(r["path"], r["lines"]) for r in res["results"]]


def old_ranking(q, k):
    """The pre-rerank algorithm (keyword mode), for comparison."""
    flat = [(p, c) for p, f in app.state["files"].items() for c in f["chunks"]]
    kw = app.keyword_scores(q, [c for _, c in flat])
    ranked = sorted(zip(kw, flat), key=lambda x: x[0], reverse=True)[:k]
    return [(p, f"{c['start']}-{c['end']}") for sc, (p, c) in ranked if sc > 0]


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    check.failed |= not cond


check.failed = False


class Fake:
    """jarvis-rerank stand-in. behaviour: ok (prefers the *last* candidate) | slow | error | short."""

    def __init__(self):
        self.behaviour, self.seen = "ok", []

    async def handle(self, request):
        body = await request.json()
        n = len(body["documents"])
        self.seen.append(n)
        if self.behaviour == "slow":
            await asyncio.sleep(app.RERANK_TIMEOUT + 1)
        if self.behaviour == "error":
            return web.json_response({"error": "model not loaded"}, status=503)
        res = [{"index": i, "score": round((i + 1) / (n + 1), 4)} for i in reversed(range(n))]
        if self.behaviour == "short":
            res = res[:2]
        return web.json_response({"results": res, "ms": 1.0})


def reset():
    app.rr.update(status="unknown", last_error=None, skip_until=0.0)


async def logic():
    fake = Fake()
    srv = web.Application()
    srv.add_routes([web.post("/rerank", fake.handle)])
    runner = web.AppRunner(srv)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    saved = app.RERANK_URL, app.RERANK_TIMEOUT, app.RERANK_BACKOFF
    app.RERANK_URL, app.RERANK_TIMEOUT = f"http://127.0.0.1:{port}", 0.5
    q = QUERIES[0][0]
    try:
        # 1) service up -> 10 candidates in, its top RERANK_TOP_N out, mode +rerank
        reset()
        res = await call(q=q, k=5)
        cands = old_ranking(q, app.RERANK_CANDIDATES)
        check(len(cands) == 10 and fake.seen == [10], f"reranker got {fake.seen} candidates (want [10])")
        check(res["mode"] == "keyword+rerank", f"mode is keyword+rerank (got {res['mode']})")
        check(hits(res) == list(reversed(cands))[:app.RERANK_TOP_N], f"returns the reranker's top {app.RERANK_TOP_N}")
        check(all(0 < r["score"] <= 1 for r in res["results"]), "scores are the reranker's (0..1]")
        check(app.rr["status"] == "ok" and app.rr["last_ms"] is not None, "health: status ok, last_ms set")

        # 2) k smaller than RERANK_TOP_N is respected
        res = await call(q=q, k=2)
        check(len(res["results"]) == 2 and res["mode"].endswith("+rerank"), "k=2 returns 2")

        # 3) every failure -> exactly the old top-5, status down, back-off armed
        for b in ("slow", "error", "short"):
            reset()
            fake.behaviour = b
            t0 = time.monotonic()
            res = await call(q=q, k=5)
            dt = time.monotonic() - t0
            check(res["mode"] == "keyword" and hits(res) == old_ranking(q, 5),
                  f"{b}: falls back to the old top-5 ({dt:.2f}s, error {app.rr['last_error']})")
            check(app.rr["status"] == "down" and app.rr["skip_until"] > time.monotonic(), f"{b}: back-off armed")

        # 4) inside the back-off window: no request at all
        fake.behaviour, n = "ok", len(fake.seen)
        res = await call(q=q, k=5)
        check(len(fake.seen) == n and res["mode"] == "keyword", "back-off: reranker not called")

        # 5) back-off expired -> reranks again, status back to ok
        app.rr["skip_until"] = 0.0
        res = await call(q=q, k=5)
        check(res["mode"] == "keyword+rerank" and app.rr["status"] == "ok", "after back-off: reranks again")

        # 6) nothing listening (vult off-ish): fast fallback
        reset()
        app.RERANK_URL = "http://127.0.0.1:9"
        t0 = time.monotonic()
        res = await call(q=q, k=5)
        check(res["mode"] == "keyword" and hits(res) == old_ranking(q, 5),
              f"connection refused: old top-5 in {time.monotonic() - t0:.2f}s")

        # 7) RERANK_URL empty -> off, no request
        reset()
        app.RERANK_URL, n = "", len(fake.seen)
        res = await call(q=q, k=5)
        check(res["mode"] == "keyword" and len(fake.seen) == n and hits(res) == old_ranking(q, 5),
              "RERANK_URL empty: old behaviour, no request")

        # 8) /health carries the rerank block
        h = json.loads((await app.health(None)).text)
        check(set(h["rerank"]) == {"url", "status", "last_ms", "last_error", "retry_in"}, "/health has rerank status")
    finally:
        app.RERANK_URL, app.RERANK_TIMEOUT, app.RERANK_BACKOFF = saved
        await runner.cleanup()


async def real(url):
    app.RERANK_URL, app.RERANK_TIMEOUT = url.rstrip("/"), float(os.getenv("RERANK_TIMEOUT", "60"))
    reset()
    await call(q="warm up", k=5)
    for q, want in QUERIES:
        reset()
        before = old_ranking(q, 3)
        t0 = time.monotonic()
        res = await call(q=q, k=5)
        dt = time.monotonic() - t0
        print(f"\nQ: {q}\n  mode={res['mode']}  {dt:.2f}s total, reranker {app.rr['last_ms']} ms")
        print("  before:", [f"{p}:{ln}" for p, ln in before])
        print("  after: ", [f"{x['path']}:{x['lines']} ({x['score']})" for x in res["results"]])
        check(res["mode"].endswith("+rerank") and len(res["results"]) == app.RERANK_TOP_N, f"real rerank returned {app.RERANK_TOP_N} ({app.rr['last_error']})")
        check(any(want in x["path"].lower() or want in x["text"].lower() for x in res["results"]),
              f"a returned hit mentions '{want}'")


async def main():
    await app.reindex()  # embed fails (no Ollama) -> chunks kept for keyword search
    print(f"indexed {sum(len(f['chunks']) for f in app.state['files'].values())} chunks from {app.REPO}")
    await logic()
    if "--real" in sys.argv:
        await real(sys.argv[sys.argv.index("--real") + 1])
    print("\nFAILED" if check.failed else "\nOK")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
