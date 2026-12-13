# Decision register

## D-001 — Preserve the single-process P1 architecture

Date: 2026-12-08

Keep SQLite, one processing worker, one Telegram poller and the in-memory queue
as dispatcher. Durable jobs, staged results and notification outbox records are
the recovery boundary. No new broker or distributed processing is introduced.

## D-002 — Recovery corrections are part of the baseline

Date: 2026-12-08

Before committing the production baseline, preserve CSV compatibility, correct
persistence-retry outcome handling, notify restart-exhausted failures and keep
the outbox loop alive across transient failures. These are correctness fixes,
not new product scope.

## D-003 — Runtime artifacts are not source artifacts

Date: 2026-12-08

Credentials, cookies, databases, migration backups, logs and generated media
remain outside Git. `*.db.pre-*` is explicitly ignored because it does not match
the existing `*.db` suffix rule.

## D-004 — Development proceeds after baseline preservation

Date: 2026-12-08

The next product work is timestamp/evidence readiness followed by bounded,
recoverable enrichment. The web library follows useful enriched data. Advanced
Q&A, synthesis, proactive intelligence and commercialisation are not part of the
initial release.

## D-005 — Timestamp evidence is additive and never changes transcript text

Date: 2026-12-08

Whisper evidence is captured once per video as JSON objects containing text,
start and end seconds, with a media index for multi-video posts. The existing
plain transcript and summary pipeline are unchanged. `transcript_segments` is a
nullable column added idempotently at storage startup, so P1 and legacy archives
require no destructive migration and old records remain valid. Staged results
carry the same evidence through restart recovery. Existing archives without
media or timestamps can still be enriched from stored transcript/OCR text, but
must not be presented as having timestamp citations.

## D-006 — Close each phase before starting the next

Date: 2026-12-08

Every development phase ends with verification, updated project records and a
commit containing its implementation and documentation. The next phase starts
only after that closure is reported. Production restart, migration and push
remain separately controlled operations and are not implied by a phase commit.

## D-007 — The release stays owner-only

Date: 2026-12-13

The owner considered making ReelDigest publicly usable, including through
Telegram Serverless, and chose to keep this release owner-only. Telegram
Serverless (JavaScript-only V8 sandbox, no packages, binaries or filesystem)
cannot run download, Whisper, OCR or Ollama; a public service on this machine
would be limited by one CPU worker, would download with the owner's personal
platform cookies and would hold other people's data. Self-hosted distribution
and a hosted service remain possible later directions; neither is planned.
Telegram Mini App authentication may be reconsidered for Phase 4 phone access.

## D-008 — Phase 2 enrichment gate

Date: 2026-12-13

The owner approved the recommendations in `enrichment-design.md`:

- Model and mode: `gemma4:e4b` via Ollama with a JSON-schema `format`
  (category, content-type and entity-type enums; required keys; list limits),
  temperature 0.1, thinking off, `num_gpu=0`.
- Evidence: numbered source segments; each key point, claim and recommendation
  cites a segment; excerpts accepted only as normalised-exact or >=0.90
  contiguous fuzzy matches within the cited segment and its successor. Match
  kind is stored. Items failing evidence are failed enrichments, not repaired.
- Latency ceiling: 300 s per enrichment call.
- Taxonomy: the proposed 16 categories, unchanged for this release. The schema
  enum prevents invented categories; finer distinctions inside the dominant
  AI/technology area are carried by topics and tags. Category usefulness has
  not been human-reviewed and is re-checked once enriched items are browsable.
- Bounds: unchanged (3 secondary categories, 5 topics, 5 tags, 7 key points,
  5 claims, 3 recommendations, 8 entities); revisited with the same review.
- Storage: the additive `enrichments` table as proposed; overrides in a
  separate table in Phase 5.
- Enrichment is a separate call after summarisation; the merged-call
  comparison is dropped.

## D-009 — Phase 3 enrichment implementation choices

Date: 2026-12-13

- Enrichment runs on the existing media worker, only when no job is queued, one
  item per step. It never runs alongside Whisper or the summary call (I-014).
- Work is discovered by an idle-time scan for done summaries without an
  enrichment row, so normal, staged-recovery and persistence-retry completions
  are covered without hooking each path.
- Only summaries with a rowid above `app_settings.enrichment_since_rowid`
  (recorded when enrichment first starts) are enriched automatically; the
  existing archive is the Phase 6 backfill. Rowids avoid comparing legacy
  local-naive and P1 UTC timestamps.
- Approved DDL corrected: `owner_id` is TEXT (P1 `users.id`), `next_attempt_at`
  holds retry backoff, an index serves the due-item query, and enriched text
  goes in a separate `enrichments_fts` table so `summaries_fts` is not rebuilt.
- Each attempt is one model call plus at most one repair request. Ollama errors
  and timeouts retry after 60 s then 300 s, at most 3 attempts; a rejected
  answer or missing source text fails at once. A `running` row left by a dead
  process returns to `pending` at startup, or fails if its attempts are spent.
- Enrichment is P1-only; legacy archives keep their previous behaviour.
