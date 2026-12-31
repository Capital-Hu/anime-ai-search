"""从剧库自动生成评测集 → eval/cases.jsonl。随机种子固定，重复运行结果相同。
需要额外装 pypinyin（只用来造同音错别字）：uv pip install --python .venv/bin/python pypinyin"""
import json
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pypinyin import lazy_pinyin

from ai_search.config import DATA, ROOT
from ai_search.text import norm, norm_full

SIZES = {"exact": 50, "typo_sound": 70, "typo_random": 40, "typo_missing": 40, "alias": 60, "absent": 60, "genre": 40, "other": 20}
OTHER = ["我的会员什么时候到期", "怎么修改密码", "视频一直卡顿怎么办", "帮我写一封请假邮件", "明天上海会下雨吗", "怎么联系人工客服", "退款多久到账", "一公里等于多少米",
         "附近有什么好吃的", "怎么关闭自动续费", "手机号换了怎么登录", "今天几号", "帮我算一下 25 乘 48", "如何投诉", "字幕怎么调大", "北京到广州的高铁多久",
         "感冒了吃什么药", "怎么清理缓存", "发票在哪里开", "你是谁开发的"]
ZH = re.compile(r"[一-鿿]+")
rnd = random.Random(20261231)


def main():
    db = sqlite3.connect(DATA / "catalog.db")
    items = dict(db.execute("SELECT cid,title FROM items"))
    plays = dict(db.execute("SELECT cid,play_cnt FROM plays"))
    names = defaultdict(set)      # 规范化名字 → 站内 cid
    for cid, title in db.execute("SELECT id,title FROM titles WHERE scope='station'"):
        names[norm(title)].add(cid)
        names[norm_full(title)].add(cid)
    known = set(names) | {k for (k,) in db.execute("SELECT key FROM titles")}

    def accept(cid, name):
        """这些都算找对：同名的剧；用户没写季数时，任何一季都算。"""
        return sorted({cid} | {c for c, t in items.items() if norm_full(t) == norm_full(name) or (norm(t) == norm_full(name))})

    # 站内标题：纯中文、3~8 字。一半取热门，一半随机，避免只测热门剧
    pool = sorted((c for c, t in items.items() if ZH.fullmatch(t) and 3 <= len(t) <= 8), key=lambda c: -plays[c])
    hot, rest = pool[:len(pool) // 4], pool[len(pool) // 4:]
    rnd.shuffle(hot), rnd.shuffle(rest)
    order = [c for pair in zip(hot, rest) for c in pair] + rest[len(hot):]
    chars = [ch for t in items.values() for ch in t if ZH.fullmatch(ch)]
    freq = Counter(chars)
    same_sound = defaultdict(list)
    for ch in sorted(freq):
        same_sound[lazy_pinyin(ch)[0]].append(ch)

    def sound(t):
        opts = [(i, ch) for i, old in enumerate(t) for ch in same_sound[lazy_pinyin(old)[0]] if ch != old]
        if not opts:
            return None
        i, ch = rnd.choices(opts, [freq[c] for _, c in opts])[0]   # 常用字更容易被打错成
        return t[:i] + ch + t[i + 1:]

    def swap(t):
        i = rnd.randrange(len(t))
        return t[:i] + rnd.choice([c for c in chars if c != t[i]]) + t[i + 1:]

    def drop(t):
        i = rnd.randrange(len(t))
        return t[:i] + t[i + 1:] if len(t) >= 4 else None

    cases, used = [], iter(order)

    def add(kind, query, **kw):
        cases.append({"id": f"{kind}-{sum(c['kind'] == kind for c in cases) + 1:02d}", "kind": kind, "query": query, **kw})

    for kind, make in (("exact", lambda t: t), ("typo_sound", sound), ("typo_random", swap), ("typo_missing", drop)):
        n = 0
        while n < SIZES[kind]:
            cid = next(used, None)
            if cid is None:
                break
            q = make(items[cid])
            if not q or (kind != "exact" and norm(q) in known):   # 改完碰巧是另一部作品的名字，不用
                continue
            add(kind, q, scene="drama_found", title=items[cid], accept=accept(cid, items[cid]))
            n += 1

    # 别名：和正式名互不包含
    alias = sorted({(c, t) for c, t in db.execute("SELECT id,title FROM titles WHERE scope='station'")
                    if c in items and ZH.fullmatch(t) and 3 <= len(t) <= 10 and norm(t) not in norm(items[c]) and norm(items[c]) not in norm(t)})
    rnd.shuffle(alias)
    seen = set()
    for cid, t in alias:
        if cid not in seen and len(seen) < SIZES["alias"]:
            seen.add(cid)
            add("alias", t, scene="drama_found", title=items[cid], accept=sorted(set(accept(cid, items[cid])) | names[norm(t)]))

    # 站内没有的热门作品：名字和站内任何一部都互不包含
    keys = [k for k in names if len(k) >= 2]
    outer = []
    for line in open(DATA / "raw_outer.jsonl", encoding="utf-8"):
        x = json.loads(line)
        t, k = x["name_cn"] or x["name"], norm(x["name_cn"] or x["name"])
        if f"c{x['id']}" not in items and ZH.search(t) and 2 <= len(k) <= 12 and not any(k in s or s in k for s in keys):
            outer.append((x["collection"]["collect"] + x["collection"]["doing"], t))
    top = sorted(set(outer), reverse=True)[:400]
    for _, t in rnd.sample(top, SIZES["absent"]):
        add("absent", t, scene="drama_not_found")

    # 题材：至少 15 部剧有这个标签。一半只给词，一半写成一句话
    tag_of = defaultdict(set)
    for line in open(DATA / "raw_station.jsonl", encoding="utf-8"):
        x = json.loads(line)
        for t in x["tags"]:
            if f"c{x['id']}" in items and t["count"] >= 2:
                tag_of[t["name"]].add(f"c{x['id']}")
    for cid, tags in db.execute("SELECT cid,tags FROM items"):
        for t in json.loads(tags):
            tag_of[t].add(cid)
    usable = json.loads((ROOT / "eval" / "genres.json").read_text(encoding="utf-8"))
    for i, t in enumerate(usable[:SIZES["genre"]]):
        add("genre", t if i % 2 else f"想看{t}的动画", scene="genre", tag=t, accept=sorted(tag_of[t]))
    for q in OTHER[:SIZES["other"]]:
        add("other", q, scene="fallback")

    out = ROOT / "eval" / "cases.jsonl"
    out.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    print(f"{len(cases)} 条 →", dict(Counter(c["kind"] for c in cases)))


main()
