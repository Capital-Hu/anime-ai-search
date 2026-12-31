"""自动评测：跑 eval/cases.jsonl，输出指标。直接调用搜索代码，不需要启动服务（要先停掉正在运行的服务）。
  bench.py                      跑全部，结果存到 eval/results/latest.json
  bench.py --save baseline      存成 eval/results/baseline.json
  bench.py --compare baseline   跑完和 baseline 对比
  bench.py --kind alias         只跑一类
  bench.py --fresh              不读模型缓存
找作品的用例看到候选列表就停，不等推荐语，这样更快也更省钱。"""
import argparse
import asyncio
import json
import logging
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from langchain_core.callbacks import get_usage_metadata_callback

from ai_search.app import runtime
from ai_search.config import ROOT
from ai_search.session import search

NAMES = {"exact": "剧名正确", "typo_sound": "同音错字", "typo_random": "随机错字", "typo_missing": "漏一个字", "alias": "别名",
         "absent": "站内没有的作品", "genre": "题材", "other": "不是找剧"}
FIND = ("exact", "typo_sound", "typo_random", "typo_missing", "alias")
RESULTS = ROOT / "eval" / "results"


async def run_case(graph, llm, case, fresh, full=False):
    r = {"id": case["id"], "kind": case["kind"], "query": case["query"], "want": case.get("title") or case.get("tag") or "", "want_scene": case["scene"]}
    full = full or case["kind"] == "genre"
    events = search(graph, llm, case["query"], fresh)
    cards = []
    try:
        async for e in events:
            if e["type"] == "node" and e["no"] == "④":
                r["web"] = int(e["note"].split("网络 ")[1].split(" ")[0])
            elif e["type"] == "node" and e["no"] == "⑤":
                try:
                    r["profile_title"] = json.loads(e["note"]).get("title")
                except ValueError:      # 说明文字超过 600 字会被截断
                    pass
            elif e["type"] == "node" and e["no"] == "⓪":
                r["scene"] = "fallback"
            elif e["type"] == "candidates":
                r["scene"], r["top"] = e["scene"], [(c["cid"], c["title"]) for c in e["items"]]
                if not full:
                    break
            elif e["type"] == "card_start":
                cards.append((e["card"]["cid"], e["card"]["title"]))
            elif e["type"] == "done":
                r |= {"first_ms": e["report"]["first_token_ms"], "total_ms": e["report"]["total_ms"], "error": e["report"].get("error")}
    except Exception as e:
        r["error"] = repr(e)[:200]
    finally:
        await events.aclose()
    r["cards"] = cards
    ok, top = set(case.get("accept", [])), [c for c, _ in r.get("top", [])]
    r["scene_ok"] = r.get("scene") == case["scene"]
    if case["kind"] in FIND:
        r["hit1"] = r["scene_ok"] and top[:1] != [] and top[0] in ok
        r["hit20"] = any(c in ok for c in top)
    if case["kind"] == "genre":
        r["card_match"] = sum(c in ok for c, _ in cards) / len(cards) if cards else 0
        r["top_match"] = sum(c in ok for c in top) / len(top) if top else 0
    return r


def margin(p, n):
    """95% 置信区间的半宽（Wilson）。"""
    return 1.96 * ((p * (1 - p) + 0.9604 / n) / n) ** .5 / (1 + 3.8416 / n) if n else 0


def summarize(rows):
    out = {}
    group = lambda *k: [r for r in rows if r["kind"] in k]

    def rate(key, name, rs, test):
        if rs:
            p = sum(map(test, rs)) / len(rs)
            out[key] = {"name": name, "value": p, "n": len(rs), "margin": margin(p, len(rs))}
    for k in FIND:
        rate(f"hit1.{k}", f"找对率 · {NAMES[k]}", group(k), lambda r: r["hit1"])
    find = group(*FIND)
    rate("hit20", "覆盖率 · 要找的剧在前 20", find, lambda r: r["hit20"])
    rate("false_missing", "误报没收录 · 站内有却说没有", find, lambda r: r.get("scene") == "drama_not_found")
    rate("lost_in_judge", "其中：前 20 里有，判断时没认出来", find, lambda r: r.get("scene") == "drama_not_found" and r["hit20"])
    rate("false_found", "误报已收录 · 站内没有却说有", group("absent"), lambda r: r.get("scene") == "drama_found")
    rate("intent", "意图判断正确率", rows, lambda r: (r.get("scene") or "").split("_")[0] == r["want_scene"].split("_")[0])
    for key, name, field in (("genre_card", "题材相关性 · 推荐的 3~5 部", "card_match"), ("genre_top", "题材相关性 · 前 20 名", "top_match")):
        if g := group("genre"):
            out[key] = {"name": name, "value": statistics.mean(r[field] for r in g), "n": len(g), "margin": 1.96 * statistics.pstdev([r[field] for r in g]) / len(g) ** .5}
    rate("web_empty", "网络搜索没拿到结果的比例", [r for r in rows if "web" in r], lambda r: r["web"] == 0)
    rate("error", "出错的比例", rows, lambda r: bool(r.get("error")) or "scene" not in r)
    return out


async def cost_and_speed(graph, llm, cases):
    """每条路线抽 8 条，不读缓存、完整跑完，统计用时和 token。"""
    make = llm._client

    def client(stage):          # 流式调用默认不返回用量，这里打开
        c = make(stage)
        c.stream_usage = True
        return c
    llm._client = client
    out = {}
    for name, kinds in (("剧名", ("exact", "typo_sound")), ("题材", ("genre",))):
        pick = [c for c in cases if c["kind"] in kinds][::7][:8]
        sem = asyncio.Semaphore(2)

        async def one(c):
            async with sem:
                with get_usage_metadata_callback() as usage:
                    r = await run_case(graph, llm, c, True, full=True)
                    await asyncio.sleep(0)
                u = usage.usage_metadata.values()
                return r, sum(x["input_tokens"] for x in u), sum(x["output_tokens"] for x in u), sum((x.get("input_token_details") or {}).get("cache_read", 0) for x in u)
        got = [g for g in await asyncio.gather(*(one(c) for c in pick)) if g[0].get("first_ms")]
        if got:
            med = lambda f: round(statistics.median(f(g) for g in got))
            out[name] = {"n": len(got), "first_ms": med(lambda g: g[0]["first_ms"]), "total_ms": med(lambda g: g[0]["total_ms"]),
                         "tokens_in": med(lambda g: g[1]), "tokens_out": med(lambda g: g[2]), "tokens_in_cached": med(lambda g: g[3])}
    llm._client = make
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--save", default="latest"), ap.add_argument("--compare"), ap.add_argument("--kind", choices=NAMES)
    ap.add_argument("--fresh", action="store_true"), ap.add_argument("--concurrency", type=int, default=12)
    args = ap.parse_args()
    logging.disable(logging.WARNING)
    cases = [json.loads(l) for l in open(ROOT / "eval" / "cases.jsonl", encoding="utf-8")]
    if args.kind:
        cases = [c for c in cases if c["kind"] == args.kind]
    old = json.loads((RESULTS / f"{args.compare}.json").read_text())["metrics"] if args.compare else {}
    t = time.time()
    async with runtime() as (graph, llm):
        speed = {} if args.kind else await cost_and_speed(graph, llm, cases)
        sem = asyncio.Semaphore(args.concurrency)

        async def one(c):
            async with sem:
                return await run_case(graph, llm, c, args.fresh)
        rows = await asyncio.gather(*(one(c) for c in cases))
    metrics = summarize(rows)
    RESULTS.mkdir(parents=True, exist_ok=True)
    data = {"at": time.strftime("%F %T"), "metrics": metrics, "speed": speed, "rows": [r | {"top": r.get("top", [])[:5]} for r in rows]}
    (RESULTS / f"{args.save}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"{len(rows)} 条，用时 {time.time() - t:.0f} 秒，明细在 eval/results/{args.save}.json\n")
    for k, m in metrics.items():
        diff = f"   之前 {old[k]['value']:.1%}（{(m['value'] - old[k]['value']) * 100:+.1f}）" if k in old else ""
        print(f"{m['value']:>7.1%} ±{m['margin'] * 100:>4.1f}  n={m['n']:<4}{m['name']}{diff}")
    for name, s in speed.items():
        print(f"{name}：首字 {s['first_ms'] / 1000:.1f} 秒，全部 {s['total_ms'] / 1000:.1f} 秒，输入 {s['tokens_in']} token，输出 {s['tokens_out']} token（{s['n']} 条中位数，不读缓存）")


asyncio.run(main())
