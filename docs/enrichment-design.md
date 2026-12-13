# Phase 2 enrichment design and benchmark

Status: approved at the owner gate on 2026-12-13 (D-008). Production behaviour
is unchanged until Phase 3 ships.

## Evaluation set

`evaluation-v1` contains 18 completed items, selected deterministically from a
read-only archive copy: 12 Instagram, 3 Facebook and 3 YouTube. It includes
OCR-only items, short/medium/long transcripts and different transcript/OCR
balances. Raw source text remains in scratch and is not committed to Git.

## Proposed taxonomy

Technology & Computing; Artificial Intelligence; Programming & Software;
Business & Entrepreneurship; Finance & Economics; Investing & Markets;
Career & Professional Development; Education & Learning; Science & Research;
Health & Wellbeing; Productivity & Self Improvement; News & Current Affairs;
Media & Content Creation; Lifestyle & Culture; Marketing & Sales;
Uncategorised / Other.

The list is intentionally broad. `Uncategorised / Other` is a valid low-evidence
outcome, not a processing failure. Categories can change after benchmark review
without rewriting historical source material.

## Proposed bounded output

- One primary category and up to three secondary categories.
- Up to five topics and five optional retrieval-alias tags.
- One controlled content type.
- Up to seven key points, five claims and three recommendations.
- Up to eight named entities with a small type vocabulary.
- Confidence from 0 to 1, plus model, prompt and enrichment version at storage.

Key points, claims and recommendations require an exact supporting source
excerpt. Category/topic assignments do not receive invented timestamps. Legacy
items without timestamps remain enrichable but cannot cite timestamps. A source
claim is not a verified fact.

## Benchmark rules

Two installed candidates: `gemma4:e4b` and `Qwen3.5:4b`. Calls use stored
transcript/OCR only, Ollama JSON mode, temperature 0.1 and thinking disabled.
No media is downloaded and no job is submitted. The harness saves every result
and can resume completed model/item pairs.

The benchmark validates JSON shape, category membership, output bounds and
evidence excerpts. The prompt presents the source as numbered segments
(`[T#]` transcript, `[O#]` OCR, at most 280 characters each) built from exactly
the text sent to the model (transcript capped at 12,000 characters, OCR at
6,000). Each key point, claim and recommendation cites one segment and copies an
excerpt from it. An excerpt is accepted only if, after case and whitespace
normalisation, it occurs in the cited segment plus the following one (exact),
or a contiguous window there has character similarity of at least 0.90 (fuzzy,
for OCR typos the model silently corrected). The match kind is recorded per
excerpt. Word-overlap matching was rejected because it accepts excerpts
assembled from separate places. Failures are recorded rather
than repaired away. Human review remains necessary: valid JSON is not evidence
of a correct or useful classification.

Separate versus merged summarisation/enrichment has not been benchmarked. The
Phase 3 requirements (separately recoverable stage, summary survives enrichment
failure, no reprocessing on enrichment retry) already imply a separate call, so
the merged comparison is proposed for removal from the gate.

## Benchmark findings (details in `evaluation.md`)

- `gemma4:e4b` is the recommended model: 17/18, 15/18 and 17/18 valid across
  three runs; zero call failures; primary category identical across all runs.
- `Qwen3.5:4b` was 3/18 valid: frequent bound overflows, four outputs truncated
  at the 1,800-token limit, and slower per item. No CPU re-run was justified.
- Evidence: after segment citation, 2 of 767 gemma4 excerpts failed matching
  across all runs; v1 exact matching had failed most items.
- Ollama JSON-schema output (`format` given a schema rather than `"json"`)
  enforced category/content-type enums, required keys and list limits: it
  removed every shape failure. The model then fills most lists to their maximum
  (16/18 items), so bounds should be reviewed for usefulness.
- Every gemma4 primary category was one of five; 15/18 were Artificial
  Intelligence or Technology & Computing. One output invented `Cybersecurity`.
  No item was classified `Uncategorised / Other`.

## Gate recommendations (approved 2026-12-13, D-008)

1. Model: `gemma4:e4b` with JSON-schema output, temperature 0.1, thinking off,
   CPU (`num_gpu=0`), evidence by segment citation as above.
2. Latency ceiling: 300 s per enrichment call (observed CPU maximum 266 s,
   median 54–63 s). Enrichment adds about one minute to a normal job; a full
   archive backfill is roughly 3–4 hours of idle CPU.
3. Taxonomy: decide whether to split the dominant AI/technology area and
   whether to add Cybersecurity; review `phase2-category-review.md` in scratch.
4. Bounds: keep, or lower key points/claims/entities given schema mode fills
   them.
5. Schema: as below.

## Storage schema (approved)

Additive; no change to `summaries`, `jobs` or retry semantics.

```sql
CREATE TABLE IF NOT EXISTS enrichments (
  job_id TEXT PRIMARY KEY REFERENCES summaries (job_id),
  owner_id INTEGER NOT NULL,
  status TEXT NOT NULL,             -- pending | done | failed
  attempts INTEGER NOT NULL DEFAULT 0,
  model TEXT, prompt_version TEXT, enrichment_version INTEGER,
  primary_category TEXT, content_type TEXT, confidence REAL,
  payload TEXT,                     -- validated JSON incl. evidence + match kind
  last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_enrichments_owner_category
  ON enrichments (owner_id, primary_category);
```

User overrides (Phase 5) go in a separate `enrichment_overrides` table keyed by
`job_id` and field, so re-enrichment rewrites `enrichments` without touching
them.

## Proposed storage boundary

Store enrichment separately from the original summary and extraction evidence.
Keep automatic values, user overrides and provenance distinct. Do not change
pipeline retry semantics or embeddings in this phase. No schema migration is
authorised in this phase; Phase 3 adds the table idempotently at startup.

Implemented in Phase 3 with the corrections recorded in D-009 (`owner_id TEXT`,
`next_attempt_at`, a status index and a separate `enrichments_fts`).
