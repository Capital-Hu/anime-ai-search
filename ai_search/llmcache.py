"""LLM 调用缓存：L1 进程内 + L2 Redis。任何缓存故障都当作未命中（fail-open）。"""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field

import redis.asyncio as aioredis
from cachetools import TTLCache

from .config import cfg

log = logging.getLogger("llmcache")


def _md5(text: str, n: int) -> str:
    return hashlib.md5(text.encode()).hexdigest()[:n]


def build_key(stage: str, system: str, model: str, user: str) -> str:
    # prompt 或模型一变，key 就变，旧缓存自然失效
    return f"ai_search:llm:v1:{stage}:p{_md5(system, 16)}:m{_md5(model, 8)}:q{_md5(user, 24)}"


@dataclass
class Recorder:
    """每个请求一份：缓存事件 + 等待安审结果的写入。"""
    force_refresh: bool = False
    events: list[dict] = field(default_factory=list)
    pending: list[tuple[str, str, str]] = field(default_factory=list)  # stage, key, text

    def add(self, stage, reason, key="", tier=None, age_ms=None, ms=0):
        event = {"stage": stage, "reason": reason, "ms": ms}
        if key:
            event["key"] = "..." + key[-16:]
        if tier:
            event |= {"tier": tier, "age_ms": age_ms}
        self.events.append(event)

    def info(self) -> str:
        n = {r: sum(e["reason"] == r for e in self.events) for r in ("hit", "miss", "bypass")}
        parts = [f"{e['stage']}={e['reason']}({e.get('tier', '-')},{e['ms']}ms)" for e in self.events if e["stage"] != "audit"]
        return ",".join(f"{k}={v}" for k, v in n.items()) + ";" + ";".join(parts)


class LLMCache:
    def __init__(self):
        c = cfg()["llm_cache"]
        self.l1_bytes = c["l1"]["max_size_mb"] * 1024 * 1024
        self.l1 = TTLCache(self.l1_bytes, c["l1"]["ttl_sec"], getsizeof=lambda v: len(v.encode()))
        timeout = c["redis_timeout_ms"] / 1000
        self.redis = aioredis.from_url(c["redis_url"], socket_timeout=timeout, socket_connect_timeout=timeout, decode_responses=True)
        self._flights: dict[str, asyncio.Task] = {}
        self._writes: set[asyncio.Task] = set()

    @staticmethod
    def stage_cfg(stage: str) -> dict | None:
        c = cfg()["llm_cache"]
        s = c["stages"].get(stage)
        return s if c["enabled"] and s and s.get("enabled") else None

    @staticmethod
    def too_short_or_long(stage: str, user: str) -> bool:
        c = cfg()["llm_cache"]
        s = c["stages"][stage]
        limit = s.get("max_input_runes") or c["bypass"]["max_query_runes"]
        return not c["bypass"]["min_query_runes"] <= len(user) <= limit

    async def get(self, key: str) -> tuple[str, str, int] | None:
        """返回 (文本, 层级, 已缓存毫秒)。"""
        raw, tier = self.l1.get(key), "l1"
        if raw is None:
            tier = "l2"
            # singleflight：同 key 并发只查一次 Redis
            task = self._flights.get(key)
            if task is None:
                task = asyncio.create_task(self._get_l2(key))
                self._flights[key] = task
                task.add_done_callback(lambda _: self._flights.pop(key, None))
            raw = await asyncio.shield(task)
            if raw is not None:
                self._set_l1(key, raw)
        if raw is None:
            return None
        try:
            item = json.loads(raw)
            return item["text"], tier, int((time.time() - item["at"]) * 1000)
        except (ValueError, KeyError):
            return None

    async def _get_l2(self, key):
        try:
            return await self.redis.get(key)
        except Exception as e:
            log.warning("redis get failed: %r", e)
            return None

    def _set_l1(self, key, raw):
        if len(raw.encode()) <= self.l1_bytes // 1024:  # 单条上限为容量的 1/1024，超出只进 L2
            self.l1[key] = raw

    def set(self, stage: str, key: str, text: str):
        raw = json.dumps({"text": text, "at": time.time()}, ensure_ascii=False)
        self._set_l1(key, raw)
        task = asyncio.create_task(self._set_l2(key, raw, self.stage_cfg(stage)["ttl_sec"]))
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def _set_l2(self, key, raw, ttl):
        try:
            await self.redis.set(key, raw, ex=ttl)
        except Exception as e:
            log.warning("redis set failed: %r", e)

    def commit_pending(self, rec: Recorder, audit_passed: bool):
        """流式推荐只有通过安审才落缓存。"""
        for stage, key, text in rec.pending:
            if audit_passed and self.stage_cfg(stage):
                self.set(stage, key, text)
            else:
                log.info("CommitPending drop key=...%s", key[-16:])
        rec.pending.clear()

    async def close(self):
        if self._writes:
            await asyncio.gather(*self._writes)
        await self.redis.aclose()
