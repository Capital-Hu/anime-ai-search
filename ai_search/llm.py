"""模型池 + 阶段映射；所有 LLM 调用都从这里走，并统一套缓存。"""
import asyncio
import time
from collections.abc import AsyncIterator

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from .config import cfg, prompt, secret
from .llmcache import LLMCache, Recorder, build_key


class LLM:
    def __init__(self, cache: LLMCache):
        self.cache = cache
        self._clients: dict[str, ChatOpenAI] = {}

    def _client(self, stage: str) -> ChatOpenAI:
        c = cfg()
        conn = c["models"][c["stage_models"][stage]]
        gen = c["stage_generation_overrides"].get(stage, {})
        ident = repr((conn, gen))
        if ident not in self._clients:
            extra = {"response_format": {"type": "json_object"}} if gen.get("json") else {}
            self._clients[ident] = ChatOpenAI(
                model=conn["model"], base_url=conn["base_url"], api_key=secret(conn["api_key_env"]),
                max_tokens=gen.get("max_tokens"), temperature=gen.get("temperature"),
                timeout=60, max_retries=2, model_kwargs=extra,
                extra_body={"thinking": {"type": "disabled"}},  # 关闭思考，降低延迟
            )
        return self._clients[ident]

    @staticmethod
    def _model_name(stage: str) -> str:
        c = cfg()
        return c["models"][c["stage_models"][stage]]["model"]

    async def _lookup(self, stage, system, user, rec: Recorder):
        """返回 (key 或 None, 命中文本或 None)。key 为 None 表示不写缓存。"""
        if not self.cache.stage_cfg(stage) or self.cache.too_short_or_long(stage, user):
            rec.add(stage, "bypass")
            return None, None
        key = build_key(stage, system, self._model_name(stage), user)
        if rec.force_refresh:  # 跳过读取，但用新结果覆盖旧缓存
            rec.add(stage, "bypass", key)
            return key, None
        t = time.perf_counter()
        hit = await self.cache.get(key)
        ms = int((time.perf_counter() - t) * 1000)
        if hit:
            rec.add(stage, "hit", key, hit[1], hit[2], ms)
            return key, hit[0]
        rec.add(stage, "miss", key, ms=ms)
        return key, None

    async def generate(self, stage: str, user: str, rec: Recorder, valid=None) -> str:
        """非流式。valid 用来拦住解析不了的输出，避免坏结果被缓存 30 天。"""
        system = prompt(stage)
        key, text = await self._lookup(stage, system, user, rec)
        if text is not None:
            return text
        reply = await self._client(stage).ainvoke([SystemMessage(system), HumanMessage(user)])
        text = reply.text
        if key and text and reply.response_metadata.get("finish_reason") == "stop" and (valid is None or valid(text)):
            self.cache.set(stage, key, text)
        return text

    async def stream(self, stage: str, user: str, rec: Recorder) -> AsyncIterator[str]:
        """流式 + 延迟写：完整结果先放进 rec.pending，等安审通过再提交。"""
        system = prompt(stage)
        key, text = await self._lookup(stage, system, user, rec)
        if text is not None:
            for i in range(0, len(text), 32):  # 命中时模拟流式回放
                yield text[i : i + 32]
                await asyncio.sleep(0.002)
            return
        parts, finish = [], None
        async for chunk in self._client(stage).astream([SystemMessage(system), HumanMessage(user)]):
            finish = chunk.response_metadata.get("finish_reason") or finish
            if chunk.text:
                parts.append(chunk.text)
                yield chunk.text
        if key and finish == "stop":
            rec.pending.append((stage, key, "".join(parts)))
