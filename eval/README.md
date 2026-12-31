# Benchmark

380 generated cases that measure search quality. Only the 40 genre words and the 20 off-topic queries were chosen by hand.

| Kind | Cases | How they are made | Correct result |
|---|---|---|---|
| `exact` | 50 | Catalog title, unchanged | That show is first |
| `typo_sound` | 70 | One character replaced by a homophone | That show is first |
| `typo_random` | 40 | One character replaced at random | That show is first |
| `typo_missing` | 40 | One character removed | That show is first |
| `alias` | 60 | Alternative title listed on Bangumi | That show is first |
| `absent` | 60 | Popular work whose name doesn't overlap with any catalog title | Reported as not in the catalog |
| `genre` | 40 | Genre word, alone or in a sentence | Shows that carry the tag |
| `other` | 20 | Unrelated question | Fixed message |

## Run

Stop the server first, because the vector database allows only one process. Redis must still be running.

```bash
.venv/bin/python scripts/bench.py --compare baseline
```

Options: `--kind alias` runs one kind, `--save NAME` stores the result, `--fresh` skips the LLM cache. A full run takes about 2 minutes. `scripts/make_cases.py` regenerates the cases.

## Baseline (2026-12-31)

| Metric | Result | 95% margin |
|---|---|---|
| Right show first: exact title | 100% | ±3.6 |
| Right show first: homophone typo | 88.6% | ±7.5 |
| Right show first: random typo | 82.5% | ±11.6 |
| Right show first: missing character | 100% | ±4.4 |
| Right show first: alias | 91.7% | ±7.2 |
| Right show in the top 20 | 96.5% | ±2.3 |
| Wrongly reported as not in the catalog | 5.0% | ±2.7 |
| Wrongly reported as in the catalog | 0% | ±3.0 |
| Intent detected correctly | 99.7% | ±0.7 |
| Genre match: recommended shows | 83.0% | ±8.0 |
| Genre match: top 20 candidates | 55.5% | ±9.4 |

Median tokens per uncached search: 7,409 in and 440 out for a title, 4,926 in and 286 out for a genre.

## Limits

- Typos are generated, not collected from users.
- `absent` leaves out names that overlap with a catalog title, so it doesn't cover the hardest cases.
- Genre labels use the same tags that the search uses, and those tags are incomplete. Use this score to compare versions, not as an absolute measure of relevance.
- Reruns reuse cached LLM answers unless `--fresh` is set.
