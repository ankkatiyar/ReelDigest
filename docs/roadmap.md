# ReelDigest delivery roadmap

Last updated: 2026-12-13. Target release: 2026-12-27. Contingency: 2026-12-28.

Re-planned 2026-12-13: Phase 2 closed one day late (I-015); every later phase
moves by one day. Original targets are kept in each phase for comparison.

Dates are working targets, not evidence of completion. A phase is complete only
when its deliverable works and its verification is recorded.

Product scope is defined in `product-vision.md`; implementation status belongs
in `progress.md`, accepted choices in `decisions.md`, defects and schedule risks
in `issues.md`, and measurements in `evaluation.md`. Deployment evidence belongs
in `deployment.md`. Record surprising platform or model behaviour in `quirks.md`.

## Phase 0 — Production baseline (completed)

Target: 2026-12-09; completed: 2026-12-08.

- Preserve P1 production source, tests and documentation in Git.
- Exclude credentials, cookies, databases, logs and backups.
- Record migration, recovery, deployment and known limitations.
- Establish decision, progress, issue and evaluation records.

Evidence: baseline pushed at commit `e16cc18`; 176 tests passed.

## Phase 1 — Evidence readiness

Target: 2026-12-10.

- Inventory transcript/OCR, URL, metadata, media and timestamp availability.
- Add additive timestamped Whisper-segment storage for new items.
- Preserve plain-transcript and legacy-record compatibility.
- Capture OCR frame/time references only where available without another pass.
- Seed 15–20 representative evaluation items.

Exit: new items retain timestamped evidence; existing records still work; the
data-availability report determines backfill feasibility.

## Phase 2 — Enrichment design and model selection (completed)

Target: 2026-12-11 to 2026-12-12; completed: 2026-12-13 (D-008).

- Propose 12–16 broad categories plus `Uncategorised / Other`.
- Define bounded categories, topics, optional tags, content type, key points,
  claims, recommendations, entities, confidence and provenance.
- Define evidence requirements per field; never invent timestamps.
- Benchmark two local models (separate-versus-merged comparison dropped, D-008).
- Measure category quality, structured-output validity, evidence and latency.
- Propose additive schema with separate automatic and override values.

Exit: owner approves taxonomy, model approach, latency ceiling and schema.

## Phase 3 — Enrichment for new submissions

Target: 2026-12-13 to 2026-12-16 (originally 2026-12-15). Status 2026-12-13:
implemented, verified in development (D-009) and deployed 2026-12-13; first
live enrichment pending.

- Add separately recoverable enrichment after extraction/summarisation.
- Never rerun download, Whisper or OCR for an enrichment retry.
- Preserve the original summary on enrichment failure.
- Validate structure with one repair retry and enforce bounds in code.
- Store model, prompt and enrichment versions.
- Add useful enriched text to FTS; initially leave embeddings unchanged.
- Provide a read-only JSON/CSV review export.

Exit: new submissions produce useful enrichment without regressing existing
jobs, retries, ownership or notifications.

## Phase 4 — Secure read-only web library

Target: 2026-12-17 to 2026-12-19 (originally 2026-12-16 to 2026-12-18).

- Authenticated owner-only browser access.
- Responsive list, detail, evidence and source views.
- Search and category/type/source/date filters.
- Secure phone access without exposing a raw port.

Exit: the owner can browse and search the complete library on desktop/phone.

## Phase 5 — Editing, collections and related content

Target: 2026-12-20 to 2026-12-22 (originally 2026-12-19 to 2026-12-21).

- Edit categories/topics and reset to automatic values.
- Preserve overrides across re-enrichment.
- Custom and deterministic smart collections.
- Related-content suggestions using existing embeddings/shared entities.
- Explain relationships and permit collection exclusions.

Exit: corrections persist, collections are useful and relationships are clear.

## Phase 6 — Backfill, hardening and release candidate

Target: 2026-12-23 to 2026-12-25 (originally 2026-12-22 to 2026-12-24).

- Idle-only, resumable, idempotent backfill with new submissions taking priority.
- Return control after each item; no uninterrupted batch loop.
- Expand evaluation only if needed for release confidence.
- Rehearse migration, rollback and recovery on a fresh snapshot.

Exit: owner accepts the release candidate.

## Phase 7 — Release and stabilisation

Target: 2026-12-26 to 2026-12-27 (originally 2026-12-25 to 2026-12-26).

- Deploy the approved release.
- Verify Telegram, web access, search, editing and recovery.
- Start controlled backfill and monitor failures/latency.
- Complete handover documentation and the post-release backlog.

2026-12-28 is reserved for release-blocking fixes and owner acceptance, not new
features.

## Scope protection under delay

Defer optional tags, secondary categories, richer relationships and interface
refinements first. Do not defer ownership, evidence integrity, summary fallback,
override protection, backups/rollback or existing Telegram behaviour.

Q&A, synthesis, proactive intelligence, new ingestion platforms and billing are
outside this release.
