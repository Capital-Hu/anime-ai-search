"""流式安审：文字先下发，同时异步送审；命中违规则通知撤回。"""
import asyncio
import logging
from collections.abc import Callable

from .config import cfg
from .text import parse_json

log = logging.getLogger("audit")
STOPS = "。！？!?\n"


class Auditor:
    def __init__(self, check: Callable, on_block: Callable[[str], None]):
        self.check, self.on_block = check, on_block
        self.enabled = cfg()["audit"]["enabled"]
        self.min_chars = cfg()["audit"]["min_chunk_chars"]
        self.buf, self.tasks = "", []
        self.blocked: str | None = None
        self.failed = False

    def feed(self, text: str):
        if not self.enabled:
            return
        for ch in text:
            self.buf += ch
            if ch in STOPS and len(self.buf) >= self.min_chars:
                self._flush()

    def _flush(self):
        chunk, self.buf = self.buf.strip(), ""
        if chunk:
            self.tasks.append(asyncio.create_task(self._run(chunk)))

    async def _run(self, chunk):
        try:
            verdict = parse_json(await self.check(chunk), dict)
            if not isinstance(verdict.get("pass"), bool):
                raise ValueError("bad verdict")
        except Exception as e:
            log.warning("audit failed: %r", e)  # 审核服务故障：不撤回，但结果不进缓存
            self.failed = True
            return
        if not verdict["pass"] and self.blocked is None:
            self.blocked = str(verdict.get("reason") or "违规内容")
            self.on_block(self.blocked)

    async def close(self) -> bool:
        """送审残余并等全部结果。返回是否可以写缓存。"""
        self._flush()
        if self.tasks:
            await asyncio.gather(*self.tasks)
        return self.enabled and not self.failed and self.blocked is None
