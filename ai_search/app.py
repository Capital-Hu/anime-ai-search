import json
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, StreamingResponse

from .config import ROOT, cfg
from .graph import build_graph
from .kb import KB
from .llm import LLM
from .llmcache import LLMCache
from .session import search

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
for name in ("httpx", "httpx2", "primp"):
    logging.getLogger(name).setLevel(logging.WARNING)


@asynccontextmanager
async def runtime():
    """服务和评测脚本共用同一套依赖。"""
    (ROOT / "logs").mkdir(exist_ok=True)
    kb, cache = KB(), LLMCache()
    llm = LLM(cache)
    async with httpx.AsyncClient(headers={"User-Agent": "anime-ai-search/0.1"}) as http:
        yield build_graph(llm, kb, http), llm
    await cache.close()
    kb.close()


@asynccontextmanager
async def lifespan(app):
    async with runtime() as (app.state.graph, app.state.llm):
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(ROOT / "web" / "index.html")


@app.get("/api/search")
async def api_search(request: Request, q: str = Query(min_length=1, max_length=100)):
    header = cfg()["llm_cache"]["bypass"]["force_refresh_header"]
    force = request.headers.get(header) == "1"

    async def sse():
        async for ev in search(app.state.graph, app.state.llm, q, force):
            yield f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
    return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
