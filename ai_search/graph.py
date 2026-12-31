"""静态 Graph。节点编号对应 README 里的 ①~⑬ 和 ⓪。"""
import asyncio
import json
import logging
import time
from typing import TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from . import rank as rk
from . import websearch
from .config import cfg, lexicon
from .kb import KB, Hit
from .llm import LLM
from .llmcache import Recorder
from .text import parse_json

log = logging.getLogger("graph")
INTENTS = ("drama_name", "genre", "other")


class State(TypedDict, total=False):
    raw_query: str
    query: str
    intent_raw: str
    intent: str
    confidence: float
    context: str            # ④ 合并后的检索文本
    profile: dict           # ⑤
    search_text: str        # ⑥
    tags: list[str]         # ⑧⑩
    expand_raw: str         # ⑨
    candidates: list[dict]  # ⑦⑪
    self_hit: str
    scene: str              # ⑫
    rec_input: str


def is_intent(text: str) -> bool:
    try:
        return parse_json(text, dict).get("intent") in INTENTS
    except ValueError:
        return False


def is_json(kind):
    def valid(text):
        try:
            return bool(parse_json(text, kind))
        except ValueError:
            return False
    return valid


def route_intent(raw: str) -> tuple[str, float, str]:
    """③ 的三层兜底，返回 (意图, 置信度, 说明)。"""
    try:
        data = parse_json(raw, dict)
    except ValueError:
        return "genre", 0.0, "解析失败 → genre"
    intent = data.get("intent")
    if intent not in INTENTS:
        return "genre", 0.0, "意图非法 → genre"
    try:
        conf = float(data.get("confidence", 0))
    except (TypeError, ValueError):
        conf = 0.0
    if conf < cfg()["intent"]["min_confidence"]:
        return "drama_name", conf, f"{intent} 置信度 {conf} 过低 → drama_name"
    return intent, conf, str(data.get("reason", ""))


def clean_tags(value: list) -> list[str]:
    return list(dict.fromkeys(t.strip() for t in value if isinstance(t, str) and t.strip()))[:10]


def known(value) -> str:
    return value if isinstance(value, str) and value not in ("", "未知") else ""


def build_graph(llm: LLM, kb: KB, http: httpx.AsyncClient):
    redis = llm.cache.redis

    async def preprocess(s, rec):                                             # ①
        # 只传本次 query，不带会话历史，避免上次搜索污染意图判断
        q = "".join(ch for ch in s["raw_query"] if ch.isprintable()).strip()
        return {"query": q}, q

    async def intent_llm(s, rec):                                             # ②
        try:
            raw = await llm.generate("intent", s["query"], rec, valid=is_intent)
        except Exception as e:
            log.warning("intent failed: %r", e)
            raw = ""
        return {"intent_raw": raw}, raw

    async def intent_router(s, rec):                                          # ③
        intent, conf, why = route_intent(s["intent_raw"])
        return {"intent": intent, "confidence": conf}, f"{intent}（{conf}）{why}"

    async def external_search(s, rec):                                        # ④
        q = s["query"]

        async def outer():
            try:
                return await asyncio.to_thread(kb.outer, q, cfg()["retrieval"]["outer_top_k"])
            except Exception as e:
                log.warning("outer kb failed: %r", e)
                return []
        rows, web, wiki = await asyncio.gather(
            outer(), websearch.cached(redis, "web", q, lambda: websearch.web(q)),
            websearch.cached(redis, "general", q, lambda: websearch.general(q, http)))
        parts = [f"用户查询：{q}"]
        if rows:
            parts.append("## 🔴 站外知识库\n" + "\n".join(
                f"- 标题: {r['title']}\n  形态: {r['kind']}\n  简介: {r['synopsis'][:300]}\n  标签: {', '.join(r['tags'])}\n  热度: {r['play_cnt']}  评分: {r['score']}" for r in rows))
        lines = websearch.dedupe(web + wiki)
        if lines:
            parts.append("## 网络搜索结果\n" + "\n".join(lines))
        return {"context": "\n\n".join(parts)}, f"站外KB {len(rows)}（{'、'.join(r['title'] for r in rows[:3])}）· 网络 {len(web)} · 通用 {len(wiki)} · 去重后 {len(lines)}"

    async def profile_llm(s, rec):                                            # ⑤
        try:
            profile = parse_json(await llm.generate("profile", s["context"], rec, valid=is_json(dict)), dict)
        except Exception as e:
            log.warning("profile failed: %r", e)
            profile = {"title": s["query"], "tags": []}
        profile["tags"] = clean_tags(profile["tags"]) if isinstance(profile.get("tags"), list) else []
        profile["tags"] = [t for t in profile["tags"] if t != "未知"]
        return {"profile": profile}, json.dumps(profile, ensure_ascii=False)

    async def profile_to_query(s, rec):                                       # ⑥
        p = s["profile"]
        text = " ".join(x for x in [known(p.get("title")) or s["query"], *p["tags"], known(p.get("synopsis"))] if x)
        return {"search_text": text}, text

    async def tag_hits(tags, limit) -> list[Hit]:
        if not tags:
            return []
        vecs = await asyncio.to_thread(kb.embed_tags, tags)
        groups = await asyncio.gather(*(asyncio.to_thread(kb.by_tag, v, limit) for v in vecs))
        return [h for g in groups for h in g]

    async def enrich(hits: dict[str, Hit]) -> list[dict]:
        """元信息和播放量各一次批量查询；没有元信息的剧直接丢弃。"""
        cids = list(hits)
        meta, plays = await asyncio.gather(asyncio.to_thread(kb.meta, cids), asyncio.to_thread(kb.plays, cids))
        none = {"play_cnt": 0, "hot_rank": 10**9}
        return [{**meta[c], **{k: plays.get(c, none)[k] for k in none}, "kb_score": h.score, "source": h.source}
                for c, h in hits.items() if c in meta]

    async def recall_drama(s, rec):                                           # ⑦
        conf, r = cfg()["rank"], cfg()["retrieval"]
        title = known(s["profile"].get("title"))
        groups = await asyncio.gather(
            asyncio.to_thread(kb.by_title, [title, s["query"]]),
            asyncio.to_thread(kb.by_profile, s["search_text"], r["profile_top_k"]),
            tag_hits(s["profile"]["tags"], r["tag_top_k_drama"]))
        ranked = rk.rank(await enrich(rk.merge([h for g in groups for h in g], conf["source_mult"])), conf, True)
        # 先在全部候选里找自身，再截断，避免目标剧因冷门被挤出 Top-K
        found = rk.find_self(ranked, title, s["query"])
        if found:
            ranked.insert(0, ranked.pop(found[0]))
        top = ranked[: conf["top_k"]]
        note = f"标题 {len(groups[0])} + 画像 {len(groups[1])} + 标签 {len(groups[2])} → 去重 {len(ranked)} → Top {len(top)}；" + (
            f"自身命中《{top[0]['title']}》规则 {found[1]}" if found else "站内没有这部剧")
        return {"candidates": top, "self_hit": found[1] if found else ""}, note

    async def lexicon_expand(s, rec):                                         # ⑧
        q = s["query"]
        tags = lexicon().get(q, [])
        return {"tags": tags}, f"词表命中：{'、'.join(tags)}" if tags else "词表未命中 → LLM"

    async def expand_llm(s, rec):                                             # ⑨
        try:
            raw = await llm.generate("expand", s["query"], rec, valid=is_json(list))
        except Exception as e:
            log.warning("expand failed: %r", e)
            raw = ""
        return {"expand_raw": raw}, raw

    async def parse_tags(s, rec):                                             # ⑩
        try:
            tags = clean_tags(parse_json(s["expand_raw"], list))
        except ValueError:
            tags = []
        return {"tags": tags or [s["query"]]}, "、".join(tags) or "解析失败 → 用原词"

    async def recall_genre(s, rec):                                           # ⑪
        conf = cfg()["rank"]
        hits = await tag_hits(s["tags"], cfg()["retrieval"]["tag_top_k_genre"])
        ranked = rk.rank(await enrich(rk.merge(hits, None)), conf, False)
        top = ranked[: conf["top_k"]]
        return {"candidates": top}, f"{len(s['tags'])} 个标签召回 {len(hits)} → 去重 {len(ranked)} → Top {len(top)}"

    async def build_rec_input(s, rec):                                        # ⑫
        cands = s["candidates"]
        if s["intent"] == "genre":
            scene, hint = "genre", "题材搜索，标签：" + "、".join(s["tags"])
        elif s["self_hit"]:
            scene, hint = "drama_found", f"⚠️ 用户搜的就是候选列表第 1 部《{cands[0]['title']}》，已置顶"
        else:
            scene, hint = "drama_not_found", "站内未收录，推荐相似作品。该剧画像：" + json.dumps(s["profile"], ensure_ascii=False)
        rows = "\n".join(f"{i}. cid={c['cid']}, title=《{c['title']}》, 性向={c['orientation']}, tags={c['tags'][:8]}, 简介={c['synopsis'][:150]}, 播放量={c['play_cnt']}"
                         for i, c in enumerate(cands, 1))
        text = f"搜索场景：{scene}\n{hint}\n\n用户搜索词：{s['query']}\n\n候选动画列表：\n{rows}"
        return {"scene": scene, "rec_input": text}, f"{scene}：{hint}"

    async def fallback(s, rec):                                               # ⓪
        return {"scene": "fallback"}, "非找剧意图"

    def node(no, title, fn):
        """统一计时，并把每个节点的输入输出摘要发给前端。"""
        async def run(state: State, runtime: Runtime[Recorder]):
            t = time.perf_counter()
            update, note = await fn(state, runtime.context)
            runtime.stream_writer({"type": "node", "no": no, "name": title, "ms": int((time.perf_counter() - t) * 1000), "note": note[:600]})
            return update
        return run

    async def recommend_llm(state: State, runtime: Runtime[Recorder]):        # ⑬
        runtime.stream_writer({"type": "recommend_start", "scene": state["scene"], "candidates": state["candidates"]})
        async for text in llm.stream("recommend", state["rec_input"], runtime.context):
            runtime.stream_writer({"type": "token", "text": text})
        return {}

    g = StateGraph(State, context_schema=Recorder)
    for name, no, title, fn in [
        ("preprocess", "①", "预处理", preprocess), ("intent_llm", "②", "意图识别 LLM", intent_llm),
        ("intent_router", "③", "意图分流", intent_router), ("external_search", "④", "网络 + 站外检索", external_search),
        ("profile_llm", "⑤", "画像抽取 LLM", profile_llm), ("profile_to_query", "⑥", "画像转检索语句", profile_to_query),
        ("recall_drama", "⑦", "站内召回 + 置顶", recall_drama), ("lexicon_expand", "⑧", "题材扩展（词表）", lexicon_expand),
        ("expand_llm", "⑨", "题材扩展 LLM", expand_llm), ("parse_tags", "⑩", "解析扩展标签", parse_tags),
        ("recall_genre", "⑪", "站内召回（多标签）", recall_genre), ("build_rec_input", "⑫", "组装推荐输入", build_rec_input),
        ("fallback", "⓪", "兜底文案", fallback),
    ]:
        g.add_node(name, node(no, title, fn))
    g.add_node("recommend_llm", recommend_llm)

    g.add_edge(START, "preprocess")
    g.add_edge("preprocess", "intent_llm")
    g.add_edge("intent_llm", "intent_router")
    g.add_conditional_edges("intent_router", lambda s: s["intent"],
                            {"drama_name": "external_search", "genre": "lexicon_expand", "other": "fallback"})
    g.add_edge("external_search", "profile_llm")
    g.add_edge("profile_llm", "profile_to_query")
    g.add_edge("profile_to_query", "recall_drama")
    g.add_edge("recall_drama", "build_rec_input")
    g.add_conditional_edges("lexicon_expand", lambda s: "hit" if s["tags"] else "miss", {"hit": "recall_genre", "miss": "expand_llm"})
    g.add_edge("expand_llm", "parse_tags")
    g.add_edge("parse_tags", "recall_genre")
    g.add_edge("recall_genre", "build_rec_input")
    g.add_conditional_edges("build_rec_input", lambda s: "ok" if s["candidates"] else "empty", {"ok": "recommend_llm", "empty": "fallback"})
    g.add_edge("recommend_llm", END)
    g.add_edge("fallback", END)
    return g.compile()
