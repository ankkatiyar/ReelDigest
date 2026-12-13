# Operational quirks and observations

Updated: 2026-12-13. These are observations to preserve for future developers,
not invitations to redesign accepted architecture.

- **Scheduled-task stop:** `Stop-ScheduledTask` can leave Python listening on
  port 8001. Verify the exact listener and all writers before migration backup.
- **Windows paths:** an unquoted backslash path passed through Git Bash caused
  one migration invocation to target an invalid path. Quote absolute paths.
- **Migration dry runs:** the migration utility may add/backfill legacy columns
  even without `--apply`; it is not completely read-only on old schemas.
- **Migration backups:** names such as `reeldigest.db.pre-p1-...` do not match
  `*.db`; `.gitignore` therefore also excludes `*.db.pre-*`.
- **Instagram:** cookie configuration alone does not guarantee extraction.
  Extractor compatibility and Instagram access decisions also matter.
- **Audio:** an audio stream does not imply intelligible speech. Empty Whisper
  output requires evidence before being classified as a transcription failure.
- **Timestamps:** legacy local-naive and P1 UTC-aware values coexist. Parse them
  with their actual timezone semantics; do not assume every naive value is UTC.
- **Retry counters:** pipeline retries and durable processing attempts are
  different measurements. A first attempt is not a retry.
- **Notification guarantee:** outbox delivery can duplicate after a provider
  acceptance/process crash window. It is not exactly-once delivery.
- **Search floors:** relevance floors are model-specific and measured against
  the real archive. Changing embedding models requires recalibration.
- **GPU stack:** CPU settings are intentional on this machine; do not change
  Whisper/Ollama GPU settings independently of a verified GPU-stack resolution.
- **Model comparison:** benchmark structured enrichment separately. A model that
  writes pleasant summaries may still produce invalid or unfaithful metadata.

- **Ollama GPU is per request:** `OLLAMA_NUM_GPU` only reaches Ollama because
  `pipeline.summarize` sends `num_gpu` per request. A script calling Ollama
  directly uses the GPU by default here; benchmarks must pass `num_gpu=0` to
  reflect production. (36 GPU calls on 2026-12-12 had no Vulkan OOM: evidence
  for the GPU phase, not a reason to change settings.)
- **Run-to-run variance:** identical prompts at temperature 0.1 fail on
  different items between runs. Measure validity over more than one pass.
- **Ollama JSON schema:** Ollama 0.40.22 enforces `enum`, `required` and
  `maxItems` from a schema passed as `format`; models then tend to fill each
  list to its limit.

See `CLAUDE.md` for additional project conventions and historical technical
constraints.
