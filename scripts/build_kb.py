"""离线建库：清洗 → LLM 抽画像（带缓存，可中断续跑）→ 向量化 → 写 Qdrant + SQLite。"""
import asyncio
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from qdrant_client import QdrantClient, models as qm

from ai_search.config import DATA
from ai_search.kb import SCHEMA, Embedder
from ai_search.llm import LLM
from ai_search.llmcache import LLMCache, Recorder
from ai_search.text import norm, parse_json

NOISE = re.compile(r"\d|^(TV|WEB|OVA|OAD|剧场版|短片|国产|国产动画|国创|国漫|中国|中国动画|中国大陆|大陆|动画|动漫|漫画|小说|轻小说|日本|日本动画|原创|漫画改|小说改|漫改|轻小说改|游戏改|网文改|网络小说改|泡面番|未确定|季番|年番|续作|动画电影|电影|美国|欧美|韩国|B站|bilibili|哔哩哔哩|爱奇艺|优酷|3D|2D|CG|三次元|单行本|已完结|完结|连载中)$", re.I)


def load(name):
    with open(DATA / f"raw_{name}.jsonl", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def clean(x):
    # 公司名、人名这类标签全站使用次数少，用 total_count 过滤
    tags = [(t["name"], t["count"]) for t in x["tags"] if t["total_count"] >= 2000 and not NOISE.search(t["name"])]
    aliases = []
    for box in x.get("infobox") or []:
        if box["key"] == "别名":
            v = box["value"]
            aliases += [v] if isinstance(v, str) else [a.get("v", "") for a in v]
    col = x["collection"]
    return {
        "cid": f"c{x['id']}", "title": x["name_cn"] or x["name"], "names": [x["name_cn"], x["name"], *aliases],
        "kind": {1: "书籍/" + (x["platform"] or ""), 2: "动画"}[x["type"]], "tags": tags[:10],
        "synopsis": re.sub(r"\s+", " ", x["summary"]).strip(), "cover_url": x["images"]["common"].replace("http://", "https://"),
        "url": f"https://bgm.tv/subject/{x['id']}", "score": x["rating"]["score"],
        # Bangumi 没有播放量，用「看过 + 在看」人数作为同类热度信号
        "play_cnt": col["collect"] + col["doing"],
    }


async def enrich(items, llm):
    sem, rec, done = asyncio.Semaphore(40), Recorder(), 0

    def ok(text):
        try:
            return isinstance(parse_json(text, dict).get("tags"), list)
        except ValueError:
            return False

    async def one(it):
        nonlocal done
        user = f"标题: {it['title']}\n标签: {', '.join(t for t, _ in it['tags'])}\n简介: {it['synopsis'][:800]}"
        async with sem:
            try:
                text = await llm.generate("kb_profile", user, rec, valid=ok)
                it["profile"] = parse_json(text, dict) if ok(text) else {}
            except Exception as e:
                print("enrich failed:", it["title"], repr(e)[:120])
                it["profile"] = {}
        done += 1
        if done % 200 == 0:
            print(f"画像 {done}/{len(items)}", flush=True)
    await asyncio.gather(*(one(i) for i in items))
    print("画像缓存:", rec.info().split(";")[0], "| 失败", sum(not i["profile"] for i in items))


def merged_tags(it):
    """人工标签按标注人数给权重；LLM 补充的标签给中等权重。"""
    top = max((c for _, c in it["tags"]), default=1)
    out = {t: c / top for t, c in it["tags"]}
    for t in it["profile"].get("tags", []):
        if isinstance(t, str) and 0 < len(t) <= 8 and not NOISE.search(t):
            out[t] = max(out.get(t, 0), 0.6)
    return out


def profile_text(it):
    p = it["profile"]
    known = [p.get(k) for k in ("orientation", "character_archetype", "style") if p.get(k) and p.get(k) != "未知"]
    return " ".join([it["title"], *merged_tags(it), *map(str, known), it["synopsis"][:300]])


async def main():
    station = [c for c in map(clean, load("station")) if len(c["synopsis"]) >= 30]
    outer = {c["cid"]: c for c in map(clean, load("outer")) if len(c["synopsis"]) >= 30}
    outer = [*outer.values(), *(c for c in station if c["cid"] not in outer)]
    print(f"站内 {len(station)} 部，站外 {len(outer)} 条")

    cache = LLMCache()
    embed = Embedder()
    outer_text = [" ".join([o["title"], *(t for t, _ in o["tags"]), o["synopsis"][:200]]) for o in outer]
    # LLM 抽画像主要在等网络，向量化主要吃 CPU，两件事同时做
    _, outer_vec = await asyncio.gather(enrich(station, LLM(cache)), asyncio.to_thread(embed, outer_text))
    await cache.close()

    prof_vec = embed([profile_text(s) for s in station])
    tag_rows = [(s["cid"], t, w) for s in station for t, w in merged_tags(s).items()]
    vocab = sorted({t for _, t, _ in tag_rows})
    tag_vec = dict(zip(vocab, embed(vocab)))

    # 先写到临时目录，全部成功再替换，建库失败不影响旧库
    tmp = DATA / "qdrant.new"
    shutil.rmtree(tmp, ignore_errors=True)
    q = QdrantClient(path=str(tmp))

    def put(name, vectors, payloads):
        q.create_collection(name, vectors_config=qm.VectorParams(size=512, distance=qm.Distance.COSINE))
        q.upload_collection(name, vectors=vectors, payload=payloads, ids=range(len(payloads)))
        print(name, len(payloads), "个向量", flush=True)
    put("profile", prof_vec, [{"cid": s["cid"]} for s in station])
    put("tag", [tag_vec[t] for _, t, _ in tag_rows], [{"cid": c, "tag": t, "weight": w} for c, t, w in tag_rows])
    put("outer", outer_vec, [{k: o[k] for k in ("cid", "title", "kind", "synopsis", "play_cnt", "score")} | {"tags": [t for t, _ in o["tags"]]} for o in outer])
    q.close()

    dbf = DATA / "catalog.new.db"
    dbf.unlink(missing_ok=True)
    db = sqlite3.connect(dbf)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO items VALUES(?,?,?,?,?,?,?,?)", [
        (s["cid"], s["title"], json.dumps(sorted(m := merged_tags(s), key=lambda t: -m[t])[:10], ensure_ascii=False), s["synopsis"],
         s["cover_url"], s["url"], s["profile"].get("orientation", "未知"), str(s["profile"].get("style", "未知"))) for s in station])
    ranked = sorted(station, key=lambda s: -s["play_cnt"])
    db.executemany("INSERT INTO plays VALUES(?,?,?)", [(s["cid"], s["play_cnt"], i) for i, s in enumerate(ranked, 1)])
    for scope, rows in (("station", station), ("outer", outer)):
        db.executemany("INSERT INTO titles VALUES(?,?,?,?)", {(scope, r["cid"], n, norm(n)) for r in rows for n in r["names"] if n and norm(n)})
    db.commit()
    db.close()
    shutil.rmtree(DATA / "qdrant", ignore_errors=True)
    tmp.rename(DATA / "qdrant")
    dbf.replace(DATA / "catalog.db")
    print("建库完成")


asyncio.run(main())
