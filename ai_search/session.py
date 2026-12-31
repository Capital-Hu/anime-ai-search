"""一次搜索的完整会话：跑图、解析卡片、流式安审、提交缓存、写流水。"""
import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator

from .audit import Auditor
from .cards import CardRenderer
from .config import ROOT
from .llm import LLM
from .llmcache import Recorder

log = logging.getLogger("session")
FALLBACK = "您好！您搜索的「{q}」不是动画内容，暂时无法为您推荐。\n如果您想搜索动画，可以直接输入剧名（如「斗破苍穹」）或题材（如「穿越甜宠」）。"
ERROR = "抱歉，搜索「{q}」时出了点问题，请稍后再试。"


async def search(graph, llm: LLM, query: str, force_refresh=False) -> AsyncIterator[dict]:
    start = time.perf_counter()
    ms = lambda: int((time.perf_counter() - start) * 1000)
    rec = Recorder(force_refresh=force_refresh)
    queue: asyncio.Queue = asyncio.Queue()
    auditor = Auditor(lambda chunk: llm.generate("audit", chunk, rec), lambda why: queue.put_nowait({"type": "blocked", "reason": why}))
    report = {"query": query, "scene": "error", "nodes": {}, "first_token_ms": None}
    renderer = None

    async def run_graph():
        try:
            async for ev in graph.astream({"raw_query": query}, context=rec, stream_mode="custom"):
                queue.put_nowait(ev)
            queue.put_nowait({"type": "graph_end"})
        except Exception as e:
            log.exception("graph failed")
            queue.put_nowait({"type": "graph_error", "error": repr(e)[:200]})

    def show(events):
        for ev in events:
            if ev["type"] in ("text", "card_text"):
                auditor.feed(ev["text"])
                if report["first_token_ms"] is None:
                    report["first_token_ms"] = ms()
        return events

    task = asyncio.create_task(run_graph())
    ended = committed = False
    try:
        while True:
            ev = await queue.get()
            kind = ev["type"]
            if kind == "node":
                report["nodes"][ev["name"]] = ev["ms"]
                if ev["no"] == "⓪":
                    report["scene"] = "fallback"
                    yield ev
                    yield {"type": "text", "text": FALLBACK.format(q=query.strip())}
                    continue
                yield ev
            elif kind == "recommend_start":
                report["scene"] = ev["scene"]
                report["candidates"] = [c["title"] for c in ev["candidates"]]
                renderer = CardRenderer(ev["candidates"])
                yield {"type": "candidates", "scene": ev["scene"], "items": [
                    {k: c[k] for k in ("cid", "title", "source", "kb_score", "hot_rank", "play_cnt", "score", "parts")} for c in ev["candidates"]]}
            elif kind == "token":
                for out in show(renderer.feed(ev["text"])):
                    yield out
            elif kind == "blocked":      # 命中违规：撤回已展示内容，停止生成
                task.cancel()
                report["blocked"] = ev["reason"]
                yield {"type": "cancel", "text": "内容未通过安全审核，已撤回。"}
                break
            elif kind == "graph_error":
                report["error"] = ev["error"]
                if renderer and renderer.shown:
                    yield {"type": "error", "text": "生成中断，以上为部分结果。"}
                else:
                    yield {"type": "text", "text": ERROR.format(q=query.strip())}
                await auditor.close()
                break
            elif kind == "graph_end":
                if renderer:
                    for out in show(renderer.close()):
                        yield out
                ended = True
                passed = await auditor.close()  # 等最后几块的审核结果
                if auditor.blocked:
                    continue                    # 队列里已有 blocked 事件
                llm.cache.commit_pending(rec, passed)
                committed = True
                break
    finally:
        # 正常结束、被拦截、用户断开连接都会走到这里
        if not task.done():
            task.cancel()
        for t in auditor.tasks:
            if not t.done():
                t.cancel()
        if not committed:
            llm.cache.commit_pending(rec, False)
        report |= {"total_ms": ms(), "finished": ended, "llm_cache_info": rec.info(), "llm_cache_events": rec.events,
                   "audit_chunks": len(auditor.tasks)}
        if renderer:
            report |= {"cards": [renderer.by_cid[c]["title"] for c in renderer.shown], "dropped_cids": renderer.dropped}
        with open(ROOT / "logs" / "requests.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%F %T"), **report}, ensure_ascii=False) + "\n")
    yield {"type": "done", "report": report}
