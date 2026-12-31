"""批量评测：请求正在运行的服务（先 ./start.sh），默认跳过缓存。用法: eval.py [--cache]"""
import asyncio
import json
import os
import statistics
import sys
import time

import httpx

URL = os.environ.get("BASE_URL", "http://127.0.0.1:8020") + "/api/search"

# 搜索词, 期望场景, 期望第 1 张卡片标题包含
CASES = [
    ("斗破苍穹", "drama_found", "斗破苍穹"), ("一人之下", "drama_found", "一人之下"),
    ("罗小黑", "drama_found", "罗小黑"), ("魔道祖师", "drama_found", "魔道祖师"),
    ("凡人修先传", "drama_found", "凡人修仙传"), ("斗罗大路", "drama_found", "斗罗大陆"),
    ("时光代理人第二季", "drama_found", "时光代理人 第二季"), ("全职高手", "drama_found", "全职高手"),
    ("鬼灭之刃", "drama_not_found", None), ("葬送的芙莉莲", "drama_not_found", None), ("进击的巨人", "drama_not_found", None),
    ("兄弟连", "drama_not_found", None), ("琅琊榜", "drama_not_found", None),  # 没有动画版的真人剧
    ("穿越", "genre", None), ("古风甜宠", "genre", None), ("克苏鲁", "genre", None),
    ("有没有好看的修仙爽文", "genre", None), ("轻松搞笑的校园日常", "genre", None),
    ("怎么充值", "fallback", None), ("今天天气怎么样", "fallback", None),
]


async def main():
    headers = {} if "--cache" in sys.argv else {"x-llm-cache-bypass": "1"}
    sem = asyncio.Semaphore(6)
    async with httpx.AsyncClient(timeout=90, headers=headers) as client:
        async def one(q, scene, first):
            async with sem:
                body = (await client.get(URL, params={"q": q})).text
            events = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: ")]
            r = events[-1]["report"]
            cards = r.get("cards", [])
            problems = []
            profile = next((e["note"] for e in events if e.get("no") == "⑤"), "")
            if '"title": "未知"' in profile:
                problems.append("画像未知")
            if r["scene"] != scene:
                problems.append(f"场景应为 {scene}")
            if first and first not in (cards or [""])[0]:
                problems.append(f"首卡应含 {first}")
            if scene != "fallback" and not 3 <= len(cards) <= 5:
                problems.append(f"卡片数 {len(cards)}")
            if r.get("dropped_cids"):
                problems.append(f"丢弃 cid {r['dropped_cids']}")
            if r.get("blocked") or r.get("error"):
                problems.append(r.get("blocked") or r["error"])
            return q, r, problems
        t = time.time()
        rows = await asyncio.gather(*(one(*c) for c in CASES))
    for q, r, problems in rows:
        print(f"{'✗' if problems else '✓'} {q:<12} {r['scene']:<16} 首字 {r['first_token_ms'] or 0:>5}ms 总 {r['total_ms']:>5}ms  {' / '.join(r.get('cards', []))}  {'；'.join(problems)}")
    ok = [r for _, r, _ in rows if r["first_token_ms"]]
    print(f"\n通过 {sum(not p for *_, p in rows)}/{len(rows)}，用时 {time.time() - t:.0f}s")
    for scenes, name in ((("drama_found", "drama_not_found"), "剧名链路"), (("genre",), "题材链路")):
        rs = [r for r in ok if r["scene"] in scenes]
        if rs:
            print(f"{name}: 首字 P50 {statistics.median(r['first_token_ms'] for r in rs):.0f}ms，总耗时 P50 {statistics.median(r['total_ms'] for r in rs):.0f}ms")
            names = {n for r in rs for n in r["nodes"]}
            print("   节点 P50:", {n: int(statistics.median(r["nodes"][n] for r in rs if n in r["nodes"])) for n in rs[0]["nodes"] if n in names})


asyncio.run(main())
