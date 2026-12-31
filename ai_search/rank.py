"""代码初筛：几十上百条召回 → Top-K，再交给 LLM。以及「自身命中」判断。"""
import math

from .kb import Hit
from .text import norm, norm_full


def merge(hits: list[Hit], source_mult: dict | None) -> dict[str, Hit]:
    """按 cid 去重；同一部剧多路命中时，保留乘过来源系数后最高的那一路。"""
    best: dict[str, Hit] = {}
    weight = lambda h: h.score * (source_mult or {}).get(h.source, 1.0)
    for h in hits:
        if h.cid not in best or weight(h) > weight(best[h.cid]):
            best[h.cid] = h
    return best


def rank(cands: list[dict], conf: dict, use_source_mult: bool) -> list[dict]:
    """final = w.kb × m[source] × kb + w.hot × hot + w.play × play"""
    if not cands:
        return []
    w = conf["weights"]
    max_kb = max(c["kb_score"] for c in cands) or 1
    max_play = max(math.log10(c["play_cnt"] + 1) for c in cands) or 1
    for c in cands:
        kb = c["kb_score"] / max_kb
        if use_source_mult:
            kb *= conf["source_mult"][c["source"]]
        hot = 1 / (c["hot_rank"] + 1) if c["hot_rank"] <= conf["chart_size"] else 0
        # 头部播放量是尾部的上百倍，取 log 后尾部才有区分度
        play = math.log10(c["play_cnt"] + 1) / max_play
        parts = {"kb": w["kb"] * kb, "hot": w["hot"] * hot, "play": w["play"] * play}
        c["score"] = round(sum(parts.values()), 4)
        c["parts"] = {k: round(v, 4) for k, v in parts.items()}  # 只给前端展示打分明细
    return sorted(cands, key=lambda c: -c["score"])  # sorted 稳定，同分保留召回顺序


def find_self(cands: list[dict], profile_title: str, query: str) -> tuple[int, str] | None:
    """返回 (下标, 命中规则)。按规则优先级找，不是按候选顺序找。"""
    p, q = norm(profile_title), norm(query)
    if p == norm("未知"):
        p = ""
    # 下面的规则会忽略季数，搜「XX第二季」可能置顶第一季，所以先做一次带季数的精确匹配
    for i, c in enumerate(cands):
        if norm_full(query) and norm_full(c["title"]) == norm_full(query):
            return i, "0 等于用户输入（含季数）"
    rules = [
        ("1 等于画像标题", lambda t: p and t == p),
        ("2 等于用户输入", lambda t: q and t == q),
        ("3 包含画像标题", lambda t: len(p) >= 4 and p in t),
        ("4a 包含长输入且长度差≤4", lambda t: len(q) >= 5 and q in t and len(t) - len(q) <= 4),
        ("4b 包含短关键词", lambda t: 2 <= len(q) <= 4 and q in t),
    ]
    for name, rule in rules:
        for i, c in enumerate(cands):
            if rule(norm(c["title"])):
                return i, name
    return None
