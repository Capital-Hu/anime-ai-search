"""纯逻辑单测，不调外部服务。真实链路用 scripts/eval.py 和 tests/live_check.py。"""
import asyncio

import pytest

from ai_search.audit import Auditor
from ai_search.cards import CardRenderer
from ai_search.config import cfg
from ai_search.graph import route_intent
from ai_search.kb import Hit
from ai_search.llmcache import build_key
from ai_search.rank import find_self, merge, rank


def cand(title, **kw):
    return {"cid": title, "title": title, "cover_url": "", "url": "", "tags": [], "synopsis": "",
            "kb_score": 1.0, "source": "profile", "play_cnt": 0, "hot_rank": 10**9} | kw


@pytest.mark.parametrize("raw,want", [
    ('{"intent":"genre","confidence":0.9}', "genre"),
    ('```json\n{"intent":"other","confidence":0.9}\n```', "other"),
    ('{"intent":"genre","confidence":0.55}', "drama_name"),   # 低置信度
    ('{"intent":"actor","confidence":0.9}', "genre"),         # 非法枚举
    ("乱码", "genre"),                                         # 解析失败
    ('{"intent":"genre","confidence":null}', "drama_name"),
])
def test_route(raw, want):
    assert route_intent(raw)[0] == want


def test_rank_matches_worked_example():
    """三部剧算例：1.00 / 0.668 / 0.331。"""
    conf = {"weights": {"kb": .5, "hot": .3, "play": .2}, "source_mult": {"title": 1.3, "profile": 1, "tag": .7}, "chart_size": 100}
    out = rank([cand("妖神记", kb_score=.70, source="tag", play_cnt=500_000),
                cand("武动乾坤", kb_score=.85, hot_rank=2, play_cnt=2_000_000),
                cand("斗破苍穹", kb_score=1.0, source="title", hot_rank=1, play_cnt=5_000_000)], conf, True)
    assert [c["title"] for c in out] == ["斗破苍穹", "武动乾坤", "妖神记"]
    assert out[0]["score"] == 1.0
    # 示例的 play_norm 是示意值，按公式 log10 算出来更高，这里校验公式本身
    assert out[1]["score"] == pytest.approx(.5 * .85 + .3 / 3 + .2 * 6.30103 / 6.69897, abs=1e-3)


def test_merge_keeps_best_source():
    got = merge([Hit("a", .9, "tag"), Hit("a", .8, "title")], {"title": 1.3, "profile": 1, "tag": .7})
    assert got["a"].source == "title"


@pytest.mark.parametrize("titles,profile,query,want", [
    (["斗破苍穹 年番", "斗破苍穹"], "斗破苍穹", "斗破", 1),
    (["斗破苍穹之少年归来"], "斗破苍穹", "豆破苍穹", 0),
    (["凡人修仙传外篇"], "未知", "凡人修仙传", 0),
    (["大小姐，您给恶魔执事调成啥了"], "未知", "恶魔执事", 0),
    (["时光代理人", "时光代理人 第二季"], "时光代理人", "时光代理人第二季", 1),
    (["刺客伍六七"], "鬼灭之刃", "鬼灭之刃", None),
    (["刺客伍六七"], "", "！！", None),
])
def test_find_self(titles, profile, query, want):
    got = find_self([cand(t) for t in titles], profile, query)
    assert (got and got[0]) == want


@pytest.mark.parametrize("size", [1, 2, 7, 1000])
def test_cards_any_chunking(size):
    text = "这几部——\n[[CID:A]]\n看点A[1]\n[[CID_END]]\n[[CID:假的]]\n编造\n[[CID_END]]\n[[CID:A]]重复[[CID_END]][[CID:B]]看点B[[CID_END]]"
    r = CardRenderer([cand("A"), cand("B")])
    ev = [e for i in range(0, len(text), size) for e in r.feed(text[i:i + size])] + r.close()
    assert [e["card"]["cid"] for e in ev if e["type"] == "card_start"] == ["A", "B"]
    shown = "".join(e.get("text", "") for e in ev)
    assert "看点A[1]" in shown and "看点B" in shown and "编造" not in shown and "重复" not in shown and "CID" not in shown
    assert r.dropped == ["假的", "A"]


def test_cache_key_changes_with_prompt_and_model():
    keys = {build_key("intent", p, m, "穿越") for p in ("a", "b") for m in ("x", "y")}
    assert len(keys) == 4


@pytest.mark.parametrize("reply,ok,blocked", [
    ('{"pass": true}', True, None), ('{"pass": false, "reason": "违规"}', False, "违规"), ("坏输出", False, None)])
def test_audit_commit_rule(reply, ok, blocked):
    async def run():
        async def check(_):
            return reply
        got = []
        a = Auditor(check, got.append)
        a.feed("很普通的一句话。" * 8)
        assert len(a.tasks) >= 1 and all(cfg()["audit"]["min_chunk_chars"] > 0 for _ in a.tasks)
        assert await a.close() is ok
        assert a.blocked == blocked and got == ([blocked] if blocked else [])
    asyncio.run(run())
