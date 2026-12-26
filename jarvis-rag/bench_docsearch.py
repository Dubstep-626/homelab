"""Compare doc-search ranking methods on the live index. Read-only. On the M920q:
  docker exec -i jarvis-rag python - < jarvis-rag/bench_docsearch.py
For each question: did an excerpt Jarvis would be given contain the answer?"""
import asyncio, re, sys
sys.path.insert(0, "/app")
import logging; logging.disable(logging.INFO)
import app
from aiohttp import ClientSession

Q = [  # (question, short form like the model writes, answer regex)
 ("what port does kokoro run on?", "kokoro port", r"8880"),
 ("which port is the speech to text service on vult?", "speech to text port vult", r"8010"),
 ("what does the x570-backup script do?", "x570-backup script", r"x570-backup[\s\S]{0,300}(rsync|nas\b|share)"),
 ("what gets backed up by the m920q backup script?", "m920q backup script", r"pg_dump|netbox.{0,40}(dump|sql)"),
 ("what port is the zwave-js-ui websocket on?", "zwave-js-ui websocket port", r"3010"),
 ("where does the scrutiny hub run and on what port?", "scrutiny hub port", r"8082"),
 ("what port is the doc search reranker on?", "reranker port", r"8011"),
 ("what port does the jarvis-bot api use?", "jarvis-bot api port", r"8099"),
 ("which model does jarvis use for his brain?", "jarvis model", r"gemma4:12b"),
 ("which model embeds the docs for search?", "embedding model", r"nomic-embed-text"),
 ("when does the vult cp1500 trigger a shutdown?", "cp1500 low battery shutdown", r"charge\.low = 40|below 40 ?%"),
 ("what time does the daily briefing run?", "daily briefing time", r"56 6 \* \* \*|6:56|7(:00)? ?AM"),
 ("how do I install host files on a machine?", "install host files", r"install\.sh (check|diff|apply)|homelab-install"),
 ("what is the mac address used to wake vult?", "vult wake on lan mac", r"d4:5d:64"),
 ("how do I deploy changes to the NAS?", "deploy nas", r"deploy\.sh"),
 ("which port does open webui use?", "open webui port", r"3000:8080|:3000|8080"),
 ("what time does the nightly security scan run?", "nightly security scan time", r"03:15|3:15|15 3 \* \* \*"),
 ("what ip is the iot vlan leg on the m920q?", "iot vlan ip m920q", r"192\.168\.30\.2\b"),
 ("which gpu runs whisper?", "whisper gpu", r"4070"),
 ("how long before the nas powers off on low battery?", "nas ups shutdown delay", r"SHUTDOWN_DELAY|45 ?s"),
]
SKIP = re.compile(r"(^|/)(eval|smoke_rerank|bench_\w+|test_\w+)\.py$")
vis = lambda c: c["text"].split("\n", 1)[1][:1200]


async def main():
    app.load()
    flat = [(p, c) for p, f in app.state["files"].items() for c in f["chunks"] if not SKIP.search(p)]
    M = ["old top 5", "rerank top 3", "rerank top 5", "blend top 5", "rerank 3 + old 2", "20 in, top 5", "20 in, blend 5"]
    tot, misses, n = dict.fromkeys(M, 0), {m: [] for m in M}, 0
    async with ClientSession() as s:
        for long, short, ans in Q:
            rx = re.compile(ans, re.I)
            if not any(rx.search(vis(c)) for _, c in flat):
                print("no answer in index, skipped:", long); continue
            for q in (long, short):
                n += 1
                qv = (await app.embed(s, [q], "query"))[0]
                kw = app.keyword_scores(q, [c for _, c in flat])
                sc = [(sum(a * b for a, b in zip(qv, c["vec"])) if c.get("vec") else 0) + .15 * k for (_, c), k in zip(flat, kw)]
                old = sorted(range(len(flat)), key=lambda i: -sc[i])[:20]
                app.RERANK_TIMEOUT = 20
                rs = dict(zip(old, await app.rerank(q, [flat[i][1]["text"] for i in old])))
                r10 = sorted(old[:10], key=lambda i: -rs[i]); r20 = sorted(old, key=lambda i: -rs[i])
                def blend(o, r):   # reciprocal rank fusion
                    return sorted(o, key=lambda i: -(1 / (10 + o.index(i)) + 1 / (10 + r.index(i))))
                got = {"old top 5": old[:5], "rerank top 3": r10[:3], "rerank top 5": r10[:5], "blend top 5": blend(old[:10], r10)[:5],
                       "rerank 3 + old 2": r10[:3] + [i for i in old if i not in r10[:3]][:2],
                       "20 in, top 5": r20[:5], "20 in, blend 5": blend(old, r20)[:5]}
                for m, ids in got.items():
                    if any(rx.search(vis(flat[i][1])) for i in ids): tot[m] += 1
                    else: misses[m].append(q)
    print(f"\nanswer found, out of {n}:")
    for m in M: print(f"  {m:<18} {tot[m]:>3}   missed: {'; '.join(misses[m]) or '-'}")
asyncio.run(main())
