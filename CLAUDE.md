# ReelDigest — Claude Code instructions

## Project Overview

ReelDigest is a fully-local Instagram Reel and carousel summariser. Downloads
posts (including image-only carousels), transcribes audio (Whisper), reads
on-screen text (EasyOCR), and summarises with a local LLM (Ollama). Exposed
as a FastAPI REST API and a Telegram bot. Runs entirely on the user's machine
— no cloud APIs.

For full architecture and usage details, see `README.md`. This file is
specifically for working preferences, conventions, and Git rules.

## Architecture Map

- **`reel_summarizer.py`** — core pipeline: download → transcribe (Whisper) → OCR
  (EasyOCR) → summarise (Ollama). Two-stage download: yt-dlp first, Instagram
  API fallback for image-only carousels.
- **`server.py`** — FastAPI server, async job queue, worker thread. Loads
  models once (`_load_models`). Hardcoded `device="cpu"` due to CUDA/cuDNN
  mismatch.
- **`bot.py`** — Telegram bot. Starts via FastAPI lifespan in the same process
  as the server. Commands: /start, /last, /status, /history, /search. Non-URL
  text is routed to search; a message with several links goes to
  `_queue_batch` (one combined reply). A startup failure is logged, not fatal — the REST
  API still comes up.
- **`enrichment.py`** — Phase 3 enrichment: bounded metadata with
  segment-cited evidence, run by the media worker only while its queue is
  empty. Durable state in `enrichments`; never touches `summaries`/`jobs`.
- **`storage.py`** — summary archive. Persists every finished job to SQLite +
  CSV, and serves it back: `recent()` for /history, `search()` for questions
  (FTS5 keyword + `nomic-embed-text` cosine, filtered by relevance floors).
- **`start.ps1`** — launcher: loads `.env` and runs `server.py` with venv Python.
  Also run at login by the **"ReelDigest Server"** scheduled task (hidden, 30s
  delay, logs to `reeldigest.log`). If port 8001 is unexpectedly busy, that
  task is why — stop it before starting a server by hand.
- **`tests/`** — unittest-based test suite.

## Working Preferences

- **Plan before touching.** For anything non-trivial, propose a plan and wait
  for approval before editing.
- **Read first.** Always read relevant files before writing. Match the
  existing code style.
- **Small, reviewable edits.** Don't rewrite whole files. Don't clean up
  surrounding code unless asked.
- **Don't add dependencies without flagging them first.** This project keeps
  dependencies minimal — every new package needs a real justification.
- When uncertain, ask. Don't guess on architecture or priorities.
- Default to no comments. Only add one when the WHY is non-obvious — a hidden
  constraint, a workaround, a subtle invariant.

## Rules and Conventions

- **Never commit `.env` or any API key.** `.gitignore` covers it but verify
  before every commit.
- **Never commit `instagram_cookies.txt` or any `*_cookies.txt` file.** These
  contain real auth tokens.
- Runtime artifacts (`reel_summaries*.txt`, `*.mp4`, `reels_*/`) stay
  gitignored. Don't add them to tracked files.
- Always use the venv Python (`.\venv\Scripts\python.exe`), not the system
  Python. The system Python is missing required packages.
- `device="cpu"` is hardcoded in `server.py:_load_models` for a reason
  (CUDA/cuDNN mismatch). Don't change to "cuda" without resolving the
  underlying driver issue.
- `OLLAMA_NUM_GPU=0` in `.env` is required on this hardware (Vulkan OOM on
  the RTX 4060). Don't remove unless GPU inference is verified working.

## Git Workflow

1. After every completed task, run `git status` and propose a commit plan
   showing which files go in which commit, with clear messages.
2. **Wait for explicit approval before committing.**
3. Group related changes logically — not one mega-commit unless the work is
   genuinely a single concern.
4. Commit messages: describe what changed and why. "Add cookies-based auth for
   Instagram downloads" not "updates". Brief but specific.
5. Flag uncertainty in commit messages: "WIP: X — runs but not yet tested".
6. After commits are approved, ask whether to push to GitHub.
7. **Do NOT add `Co-Authored-By: Claude` trailers, `🤖 Generated with Claude
   Code` footers, or any other AI-tool attribution to commit messages.**
   Commit messages should describe what changed and why, with no AI-tool
   metadata.
8. **Never `git push --force`, `git reset --hard`, or `git rebase`** without
   explicit instruction in the current session.

## Quirks Worth Knowing

- **yt-dlp image carousel bug.** yt-dlp raises "No video formats found!" for
  image-only carousel posts. Handled by Stage 2 fallback in
  `_fetch_instagram_images` calling Instagram's private API directly. Don't
  remove the fallback even if yt-dlp seems to work for a particular URL.
- **Instagram shortcode → media ID conversion** uses Instagram's custom base-64
  alphabet (`A-Za-z0-9-_`). Not standard base64. Documented in
  `reel_summarizer.py`.
- **Cookies expire periodically** (weeks–months). User must re-export from the
  browser extension. If downloads start failing with auth errors, this is the
  first thing to check.
- **A dropped Telegram connection does NOT kill the server.**
  python-telegram-bot's polling loop retries indefinitely (`max_retries=-1`)
  and only logs, backing off to a 30s ceiling. A log full of `NetworkError:
  getaddrinfo failed` next to a dead process means something else killed it —
  check that before "fixing" resilience that already exists. The real risk is
  silence, which is why `/status` reports the connection state.
- **Archive search needs `ollama pull nomic-embed-text`.** Without it embedding
  fails, and search silently degrades to keyword-only (by design — it never
  fails a job). The model needs its `search_query:` / `search_document:`
  prefixes; without them relevance scores compress and the floors stop
  separating real questions from small talk.
- **The search relevance floors in `storage.py` were measured, not guessed**,
  against the real archive. If you change the embedding model, re-calibrate
  them — the numbers are model-specific.
- **Reposted links are not reprocessed.** The bot's `_on_message` checks
  `server._find_active_job` (already queued/running) and `storage.find_done`
  (already archived) before submitting, both matching on
  `rs.post_key` — the Instagram shortcode / YouTube id, so tracking params
  don't defeat it. `storage.find_done` matches the archived rows' stored
  `post_key` column (indexed; `init()` adds, backfills and indexes it on an
  existing DB); only rows without one fall back to re-parsing the URL.
  Failed jobs may retry. The REST `POST /summarize` does not dedupe.
- **The bot keeps the Telegram backlog** (`drop_pending_updates=False`), so
  links sent while the server was off are processed on startup. Telegram
  only holds them ~24h; older ones must be forwarded again. Bots can't read
  chat history, so there is no way to fetch them from code.
- **Summaries run with `"think": False`** in `summarize()`, paired with a
  detailed nested-bullet prompt. Measured on `gemma4:e4b` (CPU): thinking
  on ≈ 5.5 min for the LLM step, off ≈ 2–3 min with richer but slightly
  noisier output. The user chose speed for now and may switch back — that's
  just removing the `"think"` line (and maybe raising the 600s timeout).
- **The job temp dir is recreated before every download.** `server.py` makes
  it once at import, but the server runs for days and Windows temp cleanup
  (Storage Sense etc.) deletes it. `[WinError 3] ... reeldigest_xxxx` on every
  job, with the post itself fine, means that `os.makedirs` in `_run_job` went
  missing. The "private or deleted" hint the bot shows is misleading for it.
- **The Ollama model comes from `OLLAMA_MODEL` in `.env`**, defaulting to
  `mistral` in code. This machine runs `gemma4:e4b`, re-chosen 2026-11-21
  after a head-to-head on 3 archived posts (same prompt, think off, CPU):
  - `gemma4:e4b`: 29–47s per summary, ~23 tok/s, no invented facts, but
    copies garbled OCR as-is and names tools less. Its cost is RAM: ~9 GB
    resident of 16, so loads occasionally fail with Ollama "out-of-memory
    during startup" (~4% of jobs Jul–Nov). `summarize()` retries 5xx twice,
    30s apart, for exactly this.
  - `Qwen3.5:4b`: 36–76s, ~14 tok/s, ~6 GB (16K ctx) to ~8 GB (64K). Names
    tools from OCR better, but invented details ("Claude (formerly
    ChatGPT)", a made-up testimonial) — worse for a searchable archive.
    The fallback if gemma4's RAM use becomes a problem.
  - `phi4-mini`: fast, but flat bullets and echoes OCR noise.
  - `qwen3:4b` is the "Thinking 2507" build: ignores `"think": False` and
    couldn't finish the shortest post in the 600s timeout.
  The 64K context set in the Ollama app costs gemma4 only ~0.5 GB, so it
  isn't the cause of its OOMs. If the pulled model changes, update `.env`
  and restart — otherwise jobs fail looking for the old default.
- **Ollama models live on `D:\Ollama\models`**, set both as the user env var
  `OLLAMA_MODELS` and as the Ollama app's own Model location setting — the
  app's setting overrides the env var.
- **`Stop-ScheduledTask` can leave the old Python process holding port 8001**,
  so the "restart" silently fails to bind. Kill the listener, then start the
  task (commands in `README.md`).
- **CUDA/cuDNN/Vulkan are a known mess on this machine.** Multiple workarounds
  exist (`device="cpu"`, `OLLAMA_NUM_GPU=0`). Don't try to "fix" individual
  pieces — the whole GPU stack needs resolution together (Phase 4).

## Current Priority Stack

| Status | Item |
|---|---|
| ✅ Done | Phase 1: FastAPI server + async job queue |
| ✅ Done | Phase 2: Telegram bot with push notifications |
| ✅ Done | Phase 3a: Instagram cookies auth + image carousel support |
| ✅ Done | `/history` reads saved summaries from SQLite, so they survive a restart (`storage.recent`) |
| ✅ Done | Archive search: ask the bot "anything about X?" — FTS5 keyword + `nomic-embed-text` embeddings (`storage.search`) |
| ✅ Done | `/status` and `/health` report whether Telegram is actually reachable, so a dropped connection isn't silent |
| ⏳ Pending | `/last` and the REST `/jobs` endpoints are still in-memory only — they go blank after a restart |
| 🅿️ Parked | LLM-written answers over search results — deferred until the plain ranked list proves insufficient (costs 30s+ per query on CPU) |
| ✅ Done | Autostart at login via scheduled task; bot retries until the network is up |
| ⏳ Pending | Phase 3b: Tailscale setup (phone access from any network) |
| ⏳ Pending | Phase 4: Fix GPU inference (cuDNN / Vulkan issues) |
| 🅿️ Parked | Phase 5: Profile analyser — crawl all posts on a profile, meta-summary |