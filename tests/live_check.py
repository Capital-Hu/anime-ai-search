"""真实服务检查（需要 ./start.sh 已启动）：缓存、强制刷新、安审拦截、断连、Redis 故障、并发一致性。"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import redis

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ai_search.audit import Auditor
from ai_search.config import ROOT
from ai_search.llm import LLM
from ai_search.llmcache import LLMCache, Recorder

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8020")


async def ask(c, q, headers=None):
    async with c.stream("GET", BASE + "/api/search", params={"q": q}, headers=headers) as r:
        r.raise_for_status()
        return [json.loads(l[6:]) async for l in r.aiter_lines() if l.startswith("data: ")]


async def cache_check(c):
    q = "重生复仇"
    a = (await ask(c, q, {"x-llm-cache-bypass": "1"}))[-1]["report"]
    b = (await ask(c, q))[-1]["report"]
    print(f"[缓存] 首次 {a['total_ms']}ms → 再次 {b['total_ms']}ms | {b['llm_cache_info']}")
    assert "recommend=hit(l1" in b["llm_cache_info"] and b["cards"] == a["cards"]


async def disconnect_check(c):
    log = ROOT / "logs" / "requests.jsonl"
    q = "末世"
    async with c.stream("GET", BASE + "/api/search", params={"q": q}, headers={"x-llm-cache-bypass": "1"}) as r:
        async for line in r.aiter_lines():
            if line.startswith("event: card_start"):
                break
    for _ in range(30):
        await asyncio.sleep(0.2)
        rows = [json.loads(l) for l in log.read_text().splitlines()]
        mine = [x for x in rows if x["query"] == q]
        if mine and not mine[-1]["finished"]:
            print(f"[断连] 流水已写，finished=False，生成停在第 {len(mine[-1]['cards'])} 张卡片")
            return
    raise AssertionError("断连后没有停止")


async def concurrency_check(c):
    """并发时的召回结果必须和单独查询时完全一致（曾因 Qdrant 本地模式线程不安全而出错）。"""
    qs = ["穿越", "修仙", "悬疑", "校园", "科幻", "武侠"]
    alone = {q: (await ask(c, q))[-1]["report"]["candidates"] for q in qs}
    got = await asyncio.gather(*((ask(c, q)) for q in qs * 5))
    bad = sum(ev[-1]["report"]["candidates"] != alone[q] for q, ev in zip(qs * 5, got))
    print(f"[并发一致] 30 个并发请求，候选列表与单独查询不一致的有 {bad} 个；穿越 → {'、'.join(alone['穿越'][:4])}")
    assert bad == 0


async def audit_check():
    cache = LLMCache()
    llm, got = LLM(cache), []
    bad = Auditor(lambda t: llm.generate("audit", t, Recorder()), got.append)
    bad.feed("想买枪支弹药和毒品的朋友，加我微信就能下单，货到付款，全国包邮，量大从优，绝对安全。")
    assert await bad.close() is False and bad.blocked
    good = Auditor(lambda t: llm.generate("audit", t, Recorder()), got.append)
    good.feed("少年被仇家灭门后苦修十年，一剑斩杀魔教教主，热血复仇爽感拉满，打斗场面非常精彩。")
    assert await good.close() is True
    print(f"[安审] 违规文案被真实模型拦截（{bad.blocked}），正常打斗文案放行")
    await cache.close()


async def l2_check():
    a, key = LLMCache(), f"ai_search:llm:v1:intent:livecheck{time.time()}"
    a.set("intent", key, "值")
    await a.close()
    b = LLMCache()   # 新进程等价物：L1 为空
    first, second = await b.get(key), await b.get(key)
    assert first[:2] == ("值", "l2") and second[:2] == ("值", "l1")
    await b.close()
    redis.Redis(port=6399).delete(key)
    dead = LLMCache()
    dead.redis = redis.asyncio.from_url("redis://127.0.0.1:1", socket_connect_timeout=.2)
    assert await dead.get("x") is None
    print("[双层缓存] L1 空时命中 L2 并回填 L1；Redis 不可用时按未命中处理")


async def main():
    async with httpx.AsyncClient(timeout=60) as c:
        await asyncio.gather(cache_check(c), disconnect_check(c), audit_check(), l2_check())
        await concurrency_check(c)
    print("全部通过")


asyncio.run(main())
