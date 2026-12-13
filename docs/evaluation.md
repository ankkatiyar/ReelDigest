# Evaluation register

Updated: 2026-12-13 (UTC).

## Current baseline

- Production foundation: P1 deployed and first normal post-deployment Telegram
  submission completed and notified.
- Baseline regression suite: 176 tests passed on 2026-12-08.
- Baseline source: pushed at commit `e16cc18`.
- Archive inventory (read-only, 2026-12-08): 203 archived rows; 201 completed and
  2 failed. All 201 completed items have a source URL, post key and OCR text;
  172 also have transcript text. Platforms: 183 Instagram, 15 Facebook and
  3 YouTube. Existing rows have no persisted media paths or timestamped
  transcript segments, so initial backfill can use stored text without promising
  timestamp citations for legacy items.
- Enrichment evaluation dataset: `evaluation-v1`, 18 items, created 2026-12-08.
- Enrichment model benchmark: runs v1–v2c below (2026-12-08 to 2026-12-13).
- Web library retrieval benchmark: not yet run.

## Initial evaluation set

Select 15–20 representative completed items with varied subjects, source types,
transcript lengths and OCR reliance. Record stable item IDs and selection
reasons without committing private archive contents.

Initial owner review covers expected primary category and obvious unsupported
claims. Expand to approximately 50 only when release confidence requires it.

## Enrichment measurements

| Measure | Initial expectation |
|---|---|
| Primary category | Useful and within the controlled taxonomy; target agreed after initial benchmark |
| Structured output | Valid after at most one repair retry |
| Claims | Never silently converted into verified facts |
| Evidence | References resolve to real transcript/OCR evidence; no invented timestamps |
| Tags/topics | Bounded, non-redundant and useful for retrieval |
| Original summary | Not materially reduced; survives enrichment failure |
| Job behaviour | Enrichment failure never fails the original processing job |
| Latency | Reported separately from extraction and summarisation |

## Enrichment runs (dataset `evaluation-v1`, 18 items, stored text only)

| Run | UTC | Model | Mode | Valid | Failures | Latency s (median / p90 / max) |
|---|---|---|---|---|---|---|
| v1 | 2026-12-08 | both | exact evidence, `json`, first 6,000 chars | 7/36 reported | unmatched evidence 14, Ollama 500 ×5, bounds 10 (reported) | 12–87 reported |
| v2a | 2026-12-12 | gemma4:e4b | segments, `json`, **GPU (unintended)** | 17/18 | invented category + 1 excerpt (same item) | 7.8 / 9.7 / 93 |
| v2a | 2026-12-12 | Qwen3.5:4b | segments, `json`, GPU (unintended) | 3/18 | bounds 11 items, truncated JSON 4, evidence 2 | 22.9 / 33.9 / 39.9 |
| v2b | 2026-12-12 | gemma4:e4b | segments, `json`, CPU | 15/18 | missing fields/confidence 2, invented category 1 | 53.6 / 84.4 / 122.5 |
| v2c | 2026-12-12/13 | gemma4:e4b | segments, JSON schema, CPU | 17/18 | 1 unmatched excerpt | 62.9 / 123.0 / 266.0 |

Notes:

- v1 figures were reported by the previous session; only 1 of its 36 records
  survives on disk, so they cannot be re-derived. The restarted v1 harness
  crashed on resume (it built a set of dicts), which looked like a stall.
- v2a omitted `num_gpu`, so Ollama used the GPU (~155 tok/s for gemma4); its
  latencies do not represent production. Validity is still informative.
  v2b/v2c pass `num_gpu=0`, like production (~24 tok/s).
- Same prompt at temperature 0.1 produced different failing items between v2a
  and v2b; primary categories matched across v2a, v2b and v2c for all 18.
- v2c's 266 s maximum is the 16,761-character item (87 s in v2b); the slowdown
  is not explained and may be memory contention.
- Evidence match kinds, gemma4 across v2a–v2c: 754 exact, 11 fuzzy (≥0.90),
  2 unmatched.
- Human category review is pending (`phase2-category-review.md`, scratch only).
- Harness and raw results are in the session scratch area, not Git.

## Phase 3 verification (2026-12-13)

- Full suite: 209 tests passed (179 existing + 30 enrichment tests covering
  evidence matching, bounds, repair, backoff, interruption, failure isolation,
  no pipeline rerun, worker priority, owner-scoped search and export).
- End-to-end on a backup-API copy of the live archive (production untouched):
  the 2 newest done items enriched on attempt 1 in 90.9 s (incl. model load)
  and 65.7 s; 29 of 30 excerpts exact, 1 fuzzy; summaries byte-identical;
  2 FTS rows; CSV export produced both rows.

## Reporting format

For each run record UTC date, dataset version, model, prompt/enrichment version,
item count, category results, structured-output validity, evidence failures,
latency distribution, observed quirks and the resulting decision.

Separate observed measurements from human quality judgements and proposed
thresholds. A passing JSON schema check is not evidence of correct enrichment.

## Future retrieval evaluation

Build realistic natural-language queries after the library exists. Compare
existing hybrid FTS/embedding retrieval before changing the embedding source or
index contents. Record precision, missed relevant items and usefulness of
returned excerpts.
