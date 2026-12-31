"""三个知识库 + 元信息表。
  profile   站内画像 KB：一部剧一个向量
  tag       站内标签 KB：一个（剧, 标签）一个向量
  outer     站外 KB
"""
import json
import sqlite3
import threading
from dataclasses import dataclass

import numpy as np
from fastembed import TextEmbedding
from qdrant_client import QdrantClient, models as qm

from .config import DATA
from .text import norm

EMBED_MODEL = "BAAI/bge-small-zh-v1.5"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
MIN_TAG_SIM = 0.6  # 低于它的标签基本不相关

SCHEMA = """
CREATE TABLE items(cid TEXT PRIMARY KEY, title TEXT, tags TEXT, synopsis TEXT, cover_url TEXT, url TEXT, orientation TEXT, style TEXT);
CREATE TABLE plays(cid TEXT PRIMARY KEY, play_cnt INTEGER, hot_rank INTEGER);
CREATE TABLE titles(scope TEXT, id TEXT, title TEXT, key TEXT);
"""


@dataclass
class Hit:
    cid: str
    score: float
    source: str  # title / profile / tag


class Embedder:
    def __init__(self):
        self.model = TextEmbedding(EMBED_MODEL, cache_dir=str(DATA / "models"))

    def __call__(self, texts: list[str], query=False) -> np.ndarray:
        return np.array(list(self.model.embed([QUERY_PREFIX + t if query else t for t in texts])))


class KB:
    """方法都是同步的，图节点用 asyncio.to_thread 并发调用。"""

    def __init__(self):
        if not (DATA / "catalog.db").exists():
            raise RuntimeError("还没建库，请先运行 ./start.sh 或 scripts/build_kb.py")
        self.embed = Embedder()
        self.q = QdrantClient(path=str(DATA / "qdrant"), force_disable_check_same_thread=True)
        # Qdrant 本地模式算余弦时会原地改共享矩阵，多线程同时查会悄悄返回错误结果
        # （实测 16 线程下 240 次错 91 次），所以查询必须串行。换成 Qdrant 服务端就不需要这把锁。
        self._qlock = threading.Lock()
        self._local = threading.local()
        self.titles: dict[str, list[tuple[str, str]]] = {"station": [], "outer": []}
        for scope, id_, key in self._db().execute("SELECT scope,id,key FROM titles"):
            self.titles[scope].append((id_, key))

    def _db(self) -> sqlite3.Connection:
        if not hasattr(self._local, "db"):
            self._local.db = sqlite3.connect(f"file:{DATA / 'catalog.db'}?mode=ro", uri=True)
            self._local.db.row_factory = sqlite3.Row
        return self._local.db

    def _near(self, name: str, vector, limit: int, min_score=None) -> list:
        with self._qlock:
            return self.q.query_points(name, vector, limit=limit, score_threshold=min_score).points

    # ---- 召回 ----
    def by_title(self, names: list[str], scope="station", limit=10) -> list[Hit]:
        """精确相等 1.0；互相包含按长度占比给 0.6~1.0。"""
        best: dict[str, float] = {}
        for name in {norm(n) for n in names} - {""}:
            for id_, key in self.titles[scope]:
                if key == name:
                    s = 1.0
                elif len(name) >= 2 and name in key or len(key) >= 3 and key in name:
                    s = 0.6 + 0.4 * min(len(key), len(name)) / max(len(key), len(name))
                else:
                    continue
                best[id_] = max(best.get(id_, 0), s)
        ranked = sorted(best.items(), key=lambda x: -x[1])[:limit]
        return [Hit(i, s, "title") for i, s in ranked]

    def by_profile(self, query: str, limit: int) -> list[Hit]:
        res = self._near("profile", self.embed([query], query=True)[0], limit)
        return [Hit(p.payload["cid"], p.score, "profile") for p in res]

    def embed_tags(self, tags: list[str]) -> np.ndarray:
        return self.embed(tags)

    def by_tag(self, vector: np.ndarray, limit: int) -> list[Hit]:
        """同一标签下很多剧相似度都是 1.0，用标签热度（标注人数占比）区分先后。"""
        res = self._near("tag", vector, 400, MIN_TAG_SIM)
        best: dict[str, float] = {}
        for p in res:
            s = p.score * (0.7 + 0.3 * p.payload["weight"])
            best[p.payload["cid"]] = max(best.get(p.payload["cid"], 0), s)
        return [Hit(c, s, "tag") for c, s in sorted(best.items(), key=lambda x: -x[1])[:limit]]

    def outer(self, query: str, limit: int) -> list[dict]:
        ids = [h.cid for h in self.by_title([query], "outer", limit)]
        vec = self.embed([query], query=True)[0]
        near = self._near("outer", vec, limit)
        exact = []
        if ids:
            only = qm.Filter(must=[qm.FieldCondition(key="cid", match=qm.MatchAny(any=ids))])
            with self._qlock:
                exact = self.q.scroll("outer", only, limit=limit)[0]
        rows = sorted((p.payload for p in exact), key=lambda x: ids.index(x["cid"])) + [p.payload for p in near if p.payload["cid"] not in ids]
        return rows[:limit]

    # ---- 富化（一次批量，不逐条查）----
    def _batch(self, table: str, cids: list[str]) -> dict[str, dict]:
        marks = ",".join("?" * len(cids))
        return {r["cid"]: dict(r) for r in self._db().execute(f"SELECT * FROM {table} WHERE cid IN ({marks})", cids)}

    def meta(self, cids: list[str]) -> dict[str, dict]:
        rows = self._batch("items", cids)
        for r in rows.values():
            r["tags"] = json.loads(r["tags"])
        return rows

    def plays(self, cids: list[str]) -> dict[str, dict]:
        return self._batch("plays", cids)

    def close(self):
        self.q.close()
