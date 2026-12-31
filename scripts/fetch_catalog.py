"""从 Bangumi 公开 API 拉真实作品数据。
站内 = 国产动画；站外 = 站内 + 热门动画 / 漫画 / 小说。"""
import asyncio
import json
import sys

import httpx

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
from ai_search.config import DATA

URL = "https://api.bgm.tv/v0/search/subjects"
PAGE = 20
POOLS = [  # 名称, type(1=书籍 2=动画), 标签, 最多条数
    ("station", 2, ["国产动画"], 1000), ("station", 2, ["国创"], 1000), ("station", 2, ["国漫"], 600),
    ("outer", 2, [], 1000), ("outer", 1, [], 1000),
]


async def page(client, sem, typ, tags, offset):
    body = {"keyword": "", "sort": "heat", "filter": {"type": [typ], "nsfw": False, **({"tag": tags} if tags else {})}}
    async with sem:
        for attempt in range(4):
            try:
                r = await client.post(URL, params={"limit": PAGE, "offset": offset}, json=body)
                if r.status_code == 400:
                    return {"total": 0, "data": []}
                r.raise_for_status()
                return r.json()
            except httpx.HTTPError as e:
                err = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise err


async def main():
    DATA.mkdir(exist_ok=True)
    sem = asyncio.Semaphore(5)
    out = {"station": {}, "outer": {}}
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "anime-ai-search/0.1"}) as client:
        async def pool(name, typ, tags, cap):
            first = await page(client, sem, typ, tags, 0)
            rest = await asyncio.gather(*(page(client, sem, typ, tags, o) for o in range(PAGE, min(cap, first["total"]), PAGE)))
            rows = [x for p in [first, *rest] for x in p["data"] or []]
            print(name, tags, "total", first["total"], "got", len(rows))
            for x in rows:
                out[name].setdefault(x["id"], x)
        await asyncio.gather(*(pool(*p) for p in POOLS))
    for name, rows in out.items():
        with open(DATA / f"raw_{name}.jsonl", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in rows.values())
        print(name, len(rows))


asyncio.run(main())
