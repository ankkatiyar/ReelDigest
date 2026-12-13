# Issue and risk register

Updated: 2026-12-13. Use UTC for new entries.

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
| I-014 | Open | High | Ollama model loads fail with HTTP 500 under memory pressure. 2026-12-12T23:05Z: 2.9 of 15.7 GB free with no model loaded; the production log shows repeated `Ollama returned 500` retries; v1 benchmark recorded 5 | Benchmarks run one model at a time and unload between models (0 call failures in v2). Find what holds memory before Phase 3 adds a second LLM call per job |
| I-016 | Open | Low | A submission arriving while an enrichment is running waits for that item: typically about 1 minute on CPU, at worst two 300 s model calls | Accepted for the single-worker design (D-009); measure real submission delay after deployment |
| I-015 | Resolved | Medium | Phase 2 missed its 2026-12-12 target. Causes: v1 benchmark validity 19.4%, a resume crash in the restarted harness that looked like a stall, Ollama memory pressure, and no surviving v1 results to diagnose from | v2 benchmark completed 2026-12-13. Revised: Phase 2 closes at the owner gate; all later phase dates (Phase 3 15 Dec … release 26 Dec) re-planned on 2026-12-13: Phase 2 closed that day (one day late) and every later phase moves one day; release 2026-12-27, contingency 2026-12-28 (`roadmap.md`) |

## Entry format

Record ID, UTC dates, severity, observed impact, evidence, owner, workaround,
resolution, verification and any schedule consequence. Do not record secrets or
private archive contents.
