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
