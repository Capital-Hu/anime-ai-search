# Anime AI Search

English | [中文](README.zh-CN.md)

Type a title or a genre and get 3–5 Chinese animated shows, each with a short reason to watch it. It still gives useful results when the title is misspelled or isn't in the catalog.

LangGraph runs the workflow, DeepSeek handles understanding and writing, Qdrant and SQLite handle retrieval, and Redis handles caching. Show data comes from the public [Bangumi](https://bgm.tv) API. The interface, prompts and data are in Chinese.

## Getting started

You need [uv](https://docs.astral.sh/uv/) and a [DeepSeek API key](https://platform.deepseek.com).

```bash
cp .env.example .env
```

Set `DEEPSEEK_API_KEY` in `.env`, then run:

```bash
./start.sh
```

Open http://localhost:8020. The first run downloads the data and the embedding model, then asks the LLM to add tags to 1,139 shows. This takes a few minutes and incurs a small API cost. To use another port, run `PORT=8030 ./start.sh`.

The right side of the page shows the time and output of each step. The table below shows how each candidate was scored.

## How a search works

```
query → ① clean up → ② detect intent (LLM) → ③ route
  title → ④ search reference library, web and Wikipedia in parallel → ⑤ build a profile (LLM)
          → ⑥ build the search text → ⑦ retrieve and score
  genre → ⑧ look up the genre table → if missing: ⑨ expand into tags (LLM) → ⑩ parse
          → ⑪ retrieve by tag and score
  other → ⓪ fixed message

  title and genre continue → ⑫ assemble the input → ⑬ pick shows and write (LLM, streamed)
```

For example, take the misspelled title 「凡人修先传」 (it should be 「凡人修仙传」):

1. Step ④ searches with the text as typed. Vector search still finds the right series, because the two titles are close in meaning and wording.
2. Step ⑤ reads those results and works out the correct title.
3. Step ⑦ finds the show in the catalog and puts it first.

There are two sets of data. The **catalog** has 1,139 Chinese animated shows, and only these can be recommended. The **reference library** has 3,107 entries, including Japanese anime, manga and novels. It is only used to work out what the user is looking for.

## Scoring

Step ⑦ looks for shows in three ways: title match, profile similarity and tag similarity. If a show is found more than once, only its highest weighted match is kept.

```
score = 0.5 × source weight × similarity
      + 0.3 × 1 / (chart rank + 1)
      + 0.2 × normalized log(viewers)
```

The source weight is 1.3 for a title match, 1.0 for a profile match and 0.7 for a tag match, because titles are the most precise signal and tags the broadest. The top 20 go to the LLM, which makes the final selection.

Bangumi has no play counts, so the number of users who have watched or are watching a show is used instead.

## Design choices

| Choice | Reason |
|---|---|
| A fixed graph instead of letting the model choose tools | There are only three intents, so a fixed flow is faster and easier to debug |
| Treat unclear queries as titles | That route recommends similar shows even when the title isn't found |
| Code decides whether a show is in the catalog, then tells the model | Stops the model from saying a show is missing when it isn't |
| The model only writes show IDs and descriptions | Titles, covers and synopses come from the database, and made-up IDs are dropped |
| Show text immediately and moderate it in parallel | Doesn't delay the first word; if a check fails, the text is withdrawn and generation stops |
| Cache a recommendation only after it passes moderation | Keeps bad output from being served again |
| Cache keys include the prompt and model | Changing either one invalidates old entries automatically |

## Lessons learned

**Qdrant's local mode returned wrong results under concurrent threads, without any error.** With 16 threads, 91 of 240 queries were wrong. End-to-end tests still passed, because the LLM could pick reasonable shows from a scrambled candidate list. The problem only became visible when I looked at the candidates themselves. Queries now go through a lock, and a test checks that concurrent results match sequential ones exactly. The lesson: evaluate retrieval separately from generation.

**Titles without an animated version weren't recognized.** An early prompt only looked for animation, so searching for live-action series such as 「兄弟连」 (Band of Brothers) or 「琅琊榜」 (Nirvana in Fire) produced an empty profile and poor recommendations. The prompt now accepts live-action, film and novel sources, and both titles are in the evaluation set.

## Tests

```bash
.venv/bin/python -m pytest -q           # unit tests, no external services
.venv/bin/python scripts/eval.py        # 20 real searches, server must be running
.venv/bin/python tests/live_check.py    # caching, moderation, disconnects, concurrency
```

Measured locally on 2026-12-31 with 6 concurrent requests. All 20 cases passed. Times are medians:

| Route | First text | Complete | Complete, cached |
|---|---|---|---|
| Title | 3.4 s | 4.9 s | 0.4 s |
| Genre | 1.4 s | 3.1 s | 0.2 s |

The set is small and I wrote the cases myself, so this shows that the workflow runs correctly. It is not a measure of accuracy for real users.

For search quality there is a separate [380-case benchmark](eval/README.md). The right show comes first in 88.6% of homophone typos and 91.7% of aliases. For genre searches, 83% of the recommended shows carry the requested tag.

## Known limitations

- Broad tags bring in some loosely related candidates. For now, the final LLM step filters them out.
- The free web search and Wikipedia have rate limits. When they are hit, only the reference library is used.
- Vector queries run one at a time, and only one process can open the database. For higher traffic, use a Qdrant server.

## Project layout

```
ai_search/   workflow, retrieval, scoring, caching, moderation
prompts/     prompt for each LLM step, reloaded on save
scripts/     data download, index building, evaluation
tests/       unit tests and live checks
eval/        benchmark cases and baseline
web/         single-page interface
config.yaml  models, retrieval limits, scoring weights, cache lifetimes
```
