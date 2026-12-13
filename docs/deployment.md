# ReelDigest production baseline

Last verified: 2026-12-08 (UTC).

## Architecture

One Python application process runs the FastAPI API, Telegram poller, one media
worker, recovery timers and notification outbox. SQLite is the durable record;
the in-memory queue is only a dispatcher. Multiple application processes are
not supported.

## P1 deployment

The P1 migration ran on 2026-12-07. The independent pre-migration backup is:

`D:\ReelDigest\backups\reeldigest-pre-p1-20261207T210943Z.db`

At the 2026-12-07T21:09:43Z cutoff it contained 212 summaries: 197 completed
and 15 failed. Its integrity check passed. SHA-256:
`99d60475e1fc5da35c9d99ba51358f0a2b442f2afac6e62c37578d825ee22a6c`.

Migration retained 198 summaries: 196 completed and 2 failed. Fourteen records
were removed by the accepted deduplication rule. Ownership was assigned to the
owner's Telegram identity; 196 FTS entries and 196 embeddings were retained.
Foreign-key and integrity checks passed. Required job, attempt, staged-result,
outbox and application-settings tables were created.

## Post-deployment verification

The first post-migration submission initially failed Instagram extraction.
yt-dlp was upgraded from 2026.03.17 to 2026.12.6. Retry scheduling was also
corrected for naive local timestamps being interpreted as UTC.

Job `2aaf6d1b680a` subsequently completed on attempt 2 in 788.3 seconds. It
produced 2,154 transcript characters, 7,071 OCR characters, a persisted summary
and a Telegram outbox record marked `sent`.

## Pending deployment: Phase 3 enrichment

Not deployed. Deploying needs an owner-approved restart. On first start the
additive `enrichments`/`enrichments_fts` tables are created and the enrichment
start marker is recorded; existing summaries are not enriched. Rollback: set
`ENRICHMENT_ENABLED=0` and restart; the new tables are inert. Take a verified
backup before the restart as usual.

## Operations

- Exactly one application process may run.
- `ADMIN_TOKEN` protects localhost-only submission-freeze and failed-notification
  retry controls. Never log or commit the token.
- Freeze persists in SQLite. `/health` reports active work, pending notifications
  and failed notifications.
- Stop the scheduled task and verify its listener separately: stopping the task
  can leave Python listening on port 8001.
- Take verified backups before migrations. Migration/rollback commands and their
  cautions are documented in `README.md`.
- Do not commit `.env`, cookies, databases, backups, logs or generated media.

## Known limitations

- Instagram extraction remains dependent on cookie validity, Instagram access
  decisions and yt-dlp extractor compatibility.
- Telegram delivery is at-least-once when it eventually succeeds; a crash after
  provider acceptance but before marking the outbox sent can duplicate a message.
- Permanent outbox failure does not guarantee delivery and needs operator review.
- Local CPU processing can take many minutes for longer videos.
- Existing records may lack timestamped transcript segments.
