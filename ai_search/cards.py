"""把推荐 LLM 的流式文本解析成事件。标记可能被切在两个 token 之间，所以要缓冲。
标题 / 封面 / 简介一律来自元信息表，模型只能写看点；编造或重复的 cid 整块丢弃。"""
import re

TAG = re.compile(r"\[\[(CID:([^\]]+)|CID_END)\]\]")
MAX_CARDS = 5


class CardRenderer:
    def __init__(self, candidates: list[dict]):
        self.by_cid = {c["cid"]: c for c in candidates}
        self.buf = ""
        self.cur: str | None = None   # 当前卡片 cid；"" 表示正在丢弃
        self.shown: list[str] = []
        self.dropped: list[str] = []

    def _text(self, text):
        if not text or self.cur == "":
            return []
        if self.cur:
            return [{"type": "card_text", "cid": self.cur, "text": text}]
        return [{"type": "text", "text": text}] if text.strip() or not self.shown else []

    def feed(self, text: str) -> list[dict]:
        self.buf += text
        out = []
        while True:
            m = TAG.search(self.buf)
            if not m:
                break
            out += self._text(self.buf[: m.start()]) + self._tag(m)
            self.buf = self.buf[m.end():]
        # 末尾可能是半个标记，留到下次
        hold = self.buf.rfind("[[")
        if hold < 0 and self.buf.endswith("["):
            hold = len(self.buf) - 1
        if hold < 0 or len(self.buf) - hold > 40:
            hold = len(self.buf)
        out += self._text(self.buf[:hold])
        self.buf = self.buf[hold:]
        return out

    def _tag(self, m) -> list[dict]:
        out = self._end()
        if m.group(2):
            cid = m.group(2).strip()
            if cid in self.by_cid and cid not in self.shown and len(self.shown) < MAX_CARDS:
                self.cur = cid
                self.shown.append(cid)
                c = self.by_cid[cid]
                out.append({"type": "card_start", "card": {k: c[k] for k in ("cid", "title", "cover_url", "url", "tags", "synopsis", "play_cnt")}})
            else:
                self.cur = ""
                self.dropped.append(cid)
        return out

    def _end(self) -> list[dict]:
        cur, self.cur = self.cur, None
        return [{"type": "card_end", "cid": cur}] if cur else []

    def close(self) -> list[dict]:
        rest = "" if self.buf.startswith("[") else self.buf
        self.buf = ""
        return self._text(rest) + self._end()
