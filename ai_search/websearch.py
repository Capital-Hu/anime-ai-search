"""链路 1 的两路公网检索。任何一路失败或超时都返回空，不影响主链路。"""
import asyncio
import json
import logging
import re
import time

import httpx
from ddgs import DDGS

from .config import cfg

log = logging.getLogger("websearch")
_paused_until = 0.0  # 通用搜索被限流后，在这个时间之前不再请求


async def cached(redis, name: str, query: str, fetch) -> list[str]:
    """公网结果缓存。只存非空结果；Redis 故障时直接去查。"""
    key = f"ai_search:web:v2:{name}:{query}"
    try:
        if raw := await redis.get(key):
            return json.loads(raw)
    except Exception as e:
        log.warning("web cache get failed: %r", e)
    rows = await fetch()
    if rows:
        try:
            await redis.set(key, json.dumps(rows, ensure_ascii=False), ex=cfg()["retrieval"]["web_cache_ttl_sec"])
        except Exception as e:
            log.warning("web cache set failed: %r", e)
    return rows


async def web(query: str) -> list[str]:
    """网络搜索：原词 + 多个改写词并发。"""
    conf = cfg()["retrieval"]

    async def one(q):
        try:
            rows = await asyncio.wait_for(asyncio.to_thread(
                lambda: DDGS(timeout=conf["web_timeout_sec"]).text(q, region="cn-zh", max_results=conf["web_max_results"], safesearch="on", backend=conf["web_backend"])),
                conf["web_timeout_sec"])
            return [f"{r['title']}：{r['body']}" for r in rows]
        except Exception as e:
            log.warning("web search %r failed: %r", q, e)
            return []
    parts = await asyncio.gather(*(one(query + s) for s in conf["query_suffixes"]))
    return [x for p in parts for x in p]


async def general(query: str, client: httpx.AsyncClient) -> list[str]:
    """通用搜索：中文维基百科，补充百科视角。"""
    global _paused_until
    if time.monotonic() < _paused_until:
        return []
    try:
        r = await client.get("https://zh.wikipedia.org/w/api.php", timeout=cfg()["retrieval"]["web_timeout_sec"], params={
            "action": "query", "generator": "search", "gsrsearch": query, "gsrlimit": 3, "prop": "extracts",
            "exintro": 1, "explaintext": 1, "exchars": 400, "format": "json", "variant": "zh-cn"})
        if r.status_code == 429:
            retry = r.headers.get("retry-after", "")
            _paused_until = time.monotonic() + (int(retry) if retry.isdigit() else 60)
        r.raise_for_status()
        pages = r.json().get("query", {}).get("pages", {}).values()
        return [f"{p['title']}：{p.get('extract', '')}" for p in sorted(pages, key=lambda p: p["index"])]
    except Exception as e:
        log.warning("general search failed: %r", e)
        return []


def dedupe(lines: list[str], limit=20) -> list[str]:
    """去掉极短行和重复行。"""
    seen, out = set(), []
    for line in lines:
        line = re.sub(r"\s+", " ", line).strip()[:400]
        key = re.sub(r"\W", "", line)[:60]
        if len(key) < 12 or key in seen:
            continue
        seen.add(key)
        out.append(line)
    return out[:limit]
