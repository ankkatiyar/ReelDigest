# Issue and risk register

Updated: 2026-12-08. Use UTC for new entries.

| ID | Status | Severity | Issue / impact | Resolution or next action |
|---|---|---|---|---|
| I-001 | Resolved | High | yt-dlp 2026.03.17 could not extract an approved Instagram URL, blocking the first post-P1 job | Upgraded to 2026.12.6; job `2aaf6d1b680a` completed on attempt 2 |
| I-002 | Resolved | High | Naive local retry timestamps were interpreted as UTC, delaying retries by 5.5 hours | Corrected local-naive timestamp handling; relevant recovery tests passed |
| I-003 | Resolved | Medium | P1 staged persistence bypassed the documented CSV archive | CSV appended after committed staged persistence |
| I-004 | Resolved | High | Persistence retry could mark a failed result done or lose its retry | Retry outcome/backoff preserved with focused regressions |
| I-005 | Resolved | Medium | Restart-exhausted failures had no outbox notification | Stable failure notification inserted during terminal recovery |
| I-006 | Resolved | Medium | Outbox task could terminate on transient database/payload errors | Pass-level exception handling with cancellation preserved |
| I-007 | Open | High | Instagram extraction depends on cookies, access decisions and extractor compatibility | Monitor real failures; keep yt-dlp and cookie guidance current |
| I-008 | Open | Medium | Existing items may lack timestamped transcript segments | Inventory in Phase 1; do not fabricate historical evidence |
| I-009 | Open | Medium | Local CPU processing can take many minutes | Benchmark enrichment separately and set a measured latency ceiling |
| I-010 | Open | High | Enrichment may invent categories, entities, facts or timestamps | Controlled taxonomy, bounded schema, source excerpts and validation |
| I-011 | Open | High | New browser access could expose owner data if authentication is incomplete | Owner-only authentication and isolation tests before web release |
| I-012 | Open | Medium | Backfill could delay new submissions on the single worker | Idle-only scheduling and measured submission latency |
| I-013 | Open | Medium | Notification delivery is not guaranteed after permanent outbox failure | Keep failed notifications visible; authorised manual retry |

## Entry format

Record ID, UTC dates, severity, observed impact, evidence, owner, workaround,
resolution, verification and any schedule consequence. Do not record secrets or
private archive contents.
