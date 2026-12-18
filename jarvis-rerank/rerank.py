"""jarvis-rerank: cross-encoder reranker for jarvis-rag, on vult's RTX 4070 Super.

POST /rerank  json = {"query": str, "documents": [str, ...], "top_n": int (optional)}
              -> {"results": [{"index": i, "score": s}, ...], "ms": float}
                 best first; index points into the documents you sent; score is sigmoid(logit) in 0..1
GET  /health  -> {"ready": bool, "model", "revision", "device", "dtype", "error"}   (503 until ready)

bge-reranker-v2-m3 in fp16 (~1.2 GB VRAM with activations for 10 x 512-token pairs). jarvis-rag
(M920q) sends its first-stage top 10 and keeps the best 3; when this service is down, slow or
vult is off, jarvis-rag returns its old ranking. Built and run by host/x570/rerank-run.sh.
Weights download on first start into /models (a named volume), then load from disk.
"""
import asyncio
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rerank")

MODEL = os.getenv("RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
REVISION = os.getenv("RERANK_REVISION", "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e")  # HF commit, 2024-06-24
DEVICE = os.getenv("RERANK_DEVICE", "cuda")   # cpu only for a smoke test: far too slow for jarvis-rag's timeout
MAX_LENGTH = int(os.getenv("RERANK_MAX_LENGTH", "512"))
BATCH = int(os.getenv("RERANK_BATCH", "16"))  # pairs per forward pass; jarvis-rag sends 10, so one pass
MAX_DOCS = 64
MAX_CHARS = 8000                              # per document; the tokenizer truncates to MAX_LENGTH anyway
PORT = int(os.getenv("PORT", "8000"))

state = {"tok": None, "model": None, "torch": None, "dtype": None, "error": None}
pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rerank")  # one model, one job at a time


def _load():
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    if DEVICE.startswith("cuda") and not torch.cuda.is_available():
        raise RuntimeError("RERANK_DEVICE=cuda but torch sees no GPU (check --gpus and the NVIDIA container toolkit)")
    dtype = torch.float16 if DEVICE.startswith("cuda") else torch.float32
    t0 = time.monotonic()
    tok = AutoTokenizer.from_pretrained(MODEL, revision=REVISION)
    model = AutoModelForSequenceClassification.from_pretrained(MODEL, revision=REVISION, dtype=dtype)
    model.to(DEVICE).eval()
    state.update(tok=tok, model=model, torch=torch, dtype=str(dtype).replace("torch.", ""))
    _score("warm up", ["warm up"])   # first pass compiles kernels / allocates; keep it out of real requests
    log.info("loaded %s@%s on %s (%s) in %.1fs", MODEL, REVISION[:7], DEVICE, state["dtype"], time.monotonic() - t0)


def _score(query, docs):
    torch, tok, model = state["torch"], state["tok"], state["model"]
    # length-sorted batches: padding short pairs up to a long one wastes compute
    order = sorted(range(len(docs)), key=lambda i: len(docs[i]))
    out = [0.0] * len(docs)
    with torch.inference_mode():
        for j in range(0, len(order), BATCH):
            idx = order[j:j + BATCH]
            enc = tok([[query, docs[i]] for i in idx], padding=True, truncation=True,
                      max_length=MAX_LENGTH, return_tensors="pt").to(DEVICE)
            logits = model(**enc, return_dict=True).logits.view(-1).float()
            for i, v in zip(idx, torch.sigmoid(logits).tolist()):
                out[i] = v
    return out


async def rerank(request):
    if state["model"] is None:
        return web.json_response({"error": "model not loaded", "detail": state["error"]}, status=503)
    try:
        body = await request.json()
        query = str(body["query"]).strip()
        docs = [str(d)[:MAX_CHARS] for d in body["documents"]]
        top_n = int(body.get("top_n") or len(docs))
    except Exception:
        return web.json_response({"error": "json body {query, documents[, top_n]} required"}, status=400)
    if not query or not docs or len(docs) > MAX_DOCS:
        return web.json_response({"error": f"need a query and 1..{MAX_DOCS} documents"}, status=400)
    t0 = time.monotonic()
    scores = await asyncio.get_running_loop().run_in_executor(pool, _score, query, docs)
    ms = round((time.monotonic() - t0) * 1000, 1)
    ranked = sorted(range(len(docs)), key=lambda i: scores[i], reverse=True)[:max(top_n, 1)]
    log.info("rerank %d docs in %.0f ms", len(docs), ms)
    return web.json_response({"results": [{"index": i, "score": round(scores[i], 4)} for i in ranked], "ms": ms})


async def health(_):
    ready = state["model"] is not None
    return web.json_response({"ready": ready, "model": MODEL, "revision": REVISION[:7], "device": DEVICE,
                              "dtype": state["dtype"], "error": state["error"]}, status=200 if ready else 503)


async def loader(app):
    async def run():
        delay = 30
        while state["model"] is None:
            try:
                await asyncio.get_running_loop().run_in_executor(pool, _load)
                state["error"] = None
            except Exception as e:  # no network on first download, no GPU, OOM...: retry, /health says why
                state["error"] = repr(e)
                log.warning("load failed, retrying in %ds: %r", delay, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 600)
    app["loader"] = asyncio.create_task(run())
    yield
    app["loader"].cancel()


def main():
    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.add_routes([web.post("/rerank", rerank), web.get("/health", health)])
    app.cleanup_ctx.append(loader)
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
