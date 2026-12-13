# ReelDigest progress

Updated: 2026-12-13 (UTC).

## Current phase: Phase 2 — benchmark measured, awaiting owner gate

Target was 2026-12-12; slipped (I-015). The v2 harness cites numbered source
segments and accepts exact or ≥0.90 contiguous fuzzy excerpts only within the
cited segment. `gemma4:e4b` with Ollama JSON-schema output was valid on 17/18
items on CPU (median 63 s, max 266 s); `Qwen3.5:4b` was 3/18. Details in
`evaluation.md`, recommendations and proposed DDL in `enrichment-design.md`.

Owner decisions needed: taxonomy, model/output mode, 300 s latency ceiling,
bounds, schema, dropping the merged-call comparison, and the product direction
(owner-only vs public), which determines the re-plan of later phases.

## Previous phase: evidence readiness complete in development

Archive inventory: 203 rows (201 completed, 2 failed); every completed item has
OCR text, a source URL and post key, and 172 have transcripts. No legacy item
has persisted media paths or timestamped segments. Timestamp capture is now
implemented for new processing and survives staged-result restart recovery.
The additive column is installed at startup; legacy records remain valid.
Full suite: 179 tests pass. Scratch migration/persistence verification passed
on a read-only copy of the live archive. Production restart/deployment is not
part of this development step.

Next: select 15–20 representative items, propose the bounded taxonomy and
benchmark two local models before implementing enrichment.

## Previous phase: Phase 0 baseline

| Item | Status | Evidence |
|---|---|---|
| Preserve production P1 source and tests | Complete pending approved commits | 176 tests pass |
| Preserve migration/recovery documentation | Complete pending approved commits | `docs/deployment.md`, README migration section |
| Exclude credentials and database artifacts | Complete | `.env`, cookies and `*.db` ignored; `*.db.pre-*` ignored |
| Commit baseline | In progress | Logical commit groups prepared |
| Push baseline | Not authorised in this task | Waiting for owner approval after commits |
| Timestamped evidence capture | Next development phase | Not implemented |
| Automatic enrichment | Not started | Follows evidence readiness and design benchmark |
| Web knowledge library | Not started | Follows useful enrichment output |

## Completed in this baseline session

- Reviewed the uncommitted production foundation.
- Fixed P1 staged-result CSV persistence.
- Fixed persistence retries so failed outcomes are not changed to success.
- Added durable notifications for restart-exhausted jobs.
- Protected the notification loop against transient database/payload failures.
- Documented admin configuration, migration, rollback and production evidence.
- Added backup-file ignore coverage.
- Ran the full suite: 176 tests passed.

## Issues resolved

- Staged P1 persistence bypassed the CSV archive.
- Persistence retry incorrectly marked failed outcomes done.
- Terminal restart recovery did not create failure notifications.
- Outbox task could terminate on a transient pass-level exception.
- `/last` documentation still described memory-only behaviour.
- Timestamped migration backup names were not covered by the ignore rules.

## Next actions

1. Commit the reviewed baseline and obtain approval to push.
2. Inventory existing transcript/OCR/timestamp data.
3. Add additive timestamped transcript-segment capture.
4. Seed a small representative evaluation set and benchmark enrichment.
