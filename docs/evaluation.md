# Evaluation register

Updated: 2026-12-08.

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
- Enrichment evaluation dataset: not yet created.
- Enrichment model benchmark: not yet run.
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
