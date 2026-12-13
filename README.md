# ReelDigest

A fully local Instagram Reel and carousel post summariser. Downloads posts
(including image-only carousels), transcribes audio (Whisper), reads on-screen
text (EasyOCR), and summarises with a local LLM (Ollama). Works for any topic —
medical, fitness, finance, tech, cooking, etc. Exposed as a REST API and a
Telegram bot. Runs entirely on your own machine.

## How to run

```powershell
# First time only: install dependencies
.\venv\Scripts\python.exe -m pip install -r requirements.txt

# Every time: start the server (loads .env automatically)
.\start.ps1
```

The server starts at `http://0.0.0.0:8000`, or whatever `PORT` is set to in
`.env` — this machine uses `8001`, which is the port the examples below use.
The Telegram bot starts automatically if `TELEGRAM_TOKEN` is set in `.env`,
and keeps retrying in the background until it can reach Telegram.

On a P1 archive, `recovery.py` adds durable result staging, finalization retries,
a Telegram notification outbox, and persistent submission admission. The local
`POST /admin/submission-freeze` endpoint accepts `{"accepting": false}` and
requires `Authorization: Bearer <ADMIN_TOKEN>` from localhost. `/health` reports
submission and drain state. Set `ADMIN_TOKEN` only when this control is deployed;
do not expose the token in logs or command output. ReelDigest supports exactly
one application process: its in-memory queue, single worker and Telegram poller
are not multi-process safe. The scheduled task must not be used to launch a
second instance; SQLite constraints protect durable rows, not queue duplication.

Failed outbox notifications remain visible in `/health` with their last error.
An authorised localhost operator can retry one with
`POST /admin/notifications/<notification_id>/retry` using the same admin token.
Exhausted delivery is not guaranteed; a crash after Telegram accepts a message
but before it is marked sent can produce a duplicate.

## Start automatically at login

A scheduled task named **ReelDigest Server** runs the server hidden in the
background 30 seconds after you log in, so the bot is always available without
opening a terminal. The delay lets Ollama (which starts from the Startup
folder) come up first.

```powershell
# is it running?
Get-ScheduledTask -TaskName "ReelDigest Server" | Select-Object State
Invoke-RestMethod http://127.0.0.1:8001/health | ConvertTo-Json

# start / stop it now
Start-ScheduledTask -TaskName "ReelDigest Server"
Stop-ScheduledTask  -TaskName "ReelDigest Server"

# turn autostart off, or back on
Disable-ScheduledTask -TaskName "ReelDigest Server"
Enable-ScheduledTask  -TaskName "ReelDigest Server"
```

Because it runs hidden, its output goes to `reeldigest.log` in the project
root (gitignored). Each start adds a few lines of PowerShell error-stream
noise before the real log — harmless.

`Stop-ScheduledTask` sometimes leaves the Python process alive. If port 8001
is still busy afterwards:

```powershell
Get-NetTCPConnection -LocalPort 8001 -State Listen |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
```

To recreate the task from scratch, see the settings that matter: working
directory `D:\ReelDigest` (the SQLite path is relative), *allow start on
batteries*, and no execution time limit — otherwise Windows kills it after
72 hours.

**Don't run it twice.** If the task is already running, `.\start.ps1` in a
terminal will fail to bind port 8001. Stop the task first.

## Key files

| File | Purpose |
|---|---|
| `reel_summarizer.py` | Core pipeline: download → transcribe → OCR → summarise |
| `server.py` | FastAPI server + async job queue + worker thread |
| `bot.py` | Telegram bot (same process as server, starts via lifespan) |
| `storage.py` | Summary archive: saves every finished job, and searches it |
| `enrichment.py` | Categories, topics and evidence-checked key points for archived summaries |
| `export_enrichments.py` | Read-only JSON/CSV export of enrichments for review |
| `start.ps1` | Launcher: loads `.env` and runs server with venv Python |
| `.env.example` | All config options documented with defaults |
| `instagram_cookies.txt` | Your Instagram session (see setup below — gitignored) |
| `urls.txt` | Input for the CLI mode (one URL per line) |

## Instagram authentication (required)

Meta disabled anonymous API access. Every download now requires a valid
Instagram session exported as a Netscape cookies file.

**One-time setup:**

1. Install the **"Get cookies.txt LOCALLY"** extension in Chrome or Edge
2. Log in to `instagram.com` in that browser
3. Click the extension icon, select `instagram.com`, click **Export**
4. Save the file as `instagram_cookies.txt` in the project root
5. Add to `.env`: `INSTAGRAM_COOKIES_FILE=instagram_cookies.txt`

The cookies file is gitignored. Re-export when Instagram invalidates your
session (usually weeks–months).

## Environment / config

Copy `.env.example` to `.env` and fill in:
- `INSTAGRAM_COOKIES_FILE=instagram_cookies.txt` — required for all downloads
- `TELEGRAM_TOKEN` — from @BotFather
- `TELEGRAM_ALLOWED_USERS` — your Telegram user ID (get from @userinfobot)
- `OLLAMA_NUM_GPU=0` — required on this machine (Vulkan OOM on GPU)
- `EMBED_MODEL=nomic-embed-text` — for archive search; `ollama pull` it first

## Download pipeline (two-stage)

**Stage 1 — yt-dlp** handles video reels and video carousels (`format: best`).

**Stage 2 — Instagram API fallback** (`_fetch_instagram_images`) kicks in when
yt-dlp raises "No video formats found!" — a known yt-dlp extractor limitation
for image-only carousel posts. It calls
`instagram.com/api/v1/media/{media_id}/info/` directly with the session cookies
to get slide image URLs and downloads them as `.jpg` files.

The shortcode → numeric media ID conversion uses Instagram's base-64 alphabet:
`ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_`

## API

```
POST /summarize   { "url": "https://instagram.com/reel/..." }  → 202 { job_id }
GET  /jobs/{id}   → { status, current_step, summary, elapsed_s, ... }
GET  /jobs        → list all jobs (filter: ?status=done|failed|pending|processing)
GET  /health      → server + model readiness, and whether Telegram is reachable
```

`/health` includes a `telegram` field: `{"running": true, "connected": true}`
when the bot is polling normally, or `connected: false` with the last error
when the connection has dropped. It is `null` when no `TELEGRAM_TOKEN` is set.

Supported URL patterns:
- `instagram.com/reel/{shortcode}/` — video reel
- `instagram.com/p/{shortcode}/` — photo post or image/video carousel
- `instagram.com/p/{shortcode}/?img_index=N` — deep-link to a specific slide (whole carousel is still processed)

## Telegram bot commands

| Command | Description |
|---|---|
| `/start` | Welcome message and usage |
| `/last` | Live status of your most recent job, including durable open jobs after restart |
| `/status` | Telegram connection, server health, model status, queue depth |
| `/history` | Last 5 completed summaries (read from the archive — survives restarts) |
| `/search` | Search your saved summaries (`/search algo trading`) |

Send any Instagram, YouTube or Facebook link directly to the bot to queue a
job. You get a push notification when it finishes.

- **Several links in one message** are all queued. You get one reply that
  counts what was queued, what was already in your archive (those summaries
  follow straight away) and what was already in the queue.
- **Reposting a link doesn't reprocess it.** If it's already archived, the bot
  replays the saved summary; if it's still running, it says so. Tracking
  params (`?igsh=`, `?xtok=`...) don't count as a different link.
- **Links sent while the server was off or the laptop asleep** are picked up
  when it comes back — but only within ~24 hours, because that's how long
  Telegram holds undelivered messages. Older ones are gone: forward them to
  the bot again (select them in the chat → Forward → ReelDigest).

Send anything that **isn't** a link and the bot treats it as a question about
your archive — see below.

## Searching your archive

Every finished job is saved to `reeldigest.db` (SQLite — full record including
transcript and OCR text) and appended to `reel_summaries.csv` (a lighter view
that opens in Excel). Both are gitignored.

Ask the bot a question instead of sending a link and it searches that archive:

> **you:** anything about making an AI youtube channel?
> **bot:** Found 3 matches: *(video links + their saved summaries)*

Small talk gets nothing rather than a bad guess — ask "how are you" and it
tells you it has nothing saved on that, instead of returning a random video.

**Setup — one extra model:**

```powershell
ollama pull nomic-embed-text
```

Without it, search silently falls back to keyword-only matching (it never
fails a job). Existing summaries are embedded automatically in the background
the next time the server starts.

## Enrichment

On a P1 archive, each newly archived summary is also enriched: a primary and
up to three secondary categories, topics, tags, content type, key points,
claims, recommendations and entities. Every key point, claim and
recommendation must quote the transcript/OCR segment it came from, or the
enrichment is rejected. Enrichment runs on the same worker only while no job is
waiting, uses `OLLAMA_MODEL`, and never changes or fails the summary. Enriched
terms are keyword-searchable through the bot.

Items archived before enrichment was first enabled are not enriched
automatically (that is the later backfill). Set `ENRICHMENT_ENABLED=0` to turn
it off. Review the results with:

```powershell
.\venv\Scripts\python.exe export_enrichments.py --format csv --out enrichments.csv
```

The export contains archive content and is gitignored.

## Project documentation for developers and AI assistants

Start with `docs/product-vision.md` and `docs/roadmap.md` for product direction
and delivery milestones. `docs/progress.md` tracks current work;
`docs/decisions.md`, `docs/issues.md` and `docs/quirks.md` record decisions,
risks and operational findings. `docs/deployment.md` contains production state;
`docs/evaluation.md` tracks benchmarks and acceptance evidence. Keep these
records current rather than relying on chat history.

## P1 migration and recovery

The deployed archive uses the P1 schema. `storage_p1.py` is the one-shot
migration utility; it is not part of normal server startup. It assigns archive
ownership, deduplicates completed summaries and creates the durable-job,
result-recovery, notification-outbox and application-settings tables.

Before any migration, stop the single application process and verify that no
SQLite writers remain. Take an independent SQLite `Connection.backup()` copy
and verify its integrity and logical contents. Keep that backup unchanged.
The migration also creates its own timestamped backup beside the target.

A dry run is the default, but it is not completely read-only on a legacy
database: it may add missing `chat_id`, `embedding` and `post_key` columns and
backfill post keys. Never point the utility at the live database unless that
is the intended migration. `--apply` is required for changes and `--allow-live`
explicitly authorises the configured live target.

```powershell
.\venv\Scripts\python.exe storage_p1.py D:\ReelDigest\reeldigest.db `
  --apply --allow-live --telegram <OWNER_CHAT_ID>
```

After migration, verify row/status counts, ownership, FTS contents, embeddings,
foreign keys, required indexes and `PRAGMA integrity_check`. Rollback restores
a pre-P1 backup and intentionally discards later P1-only job/recovery tables;
post-migration activity must be preserved separately and reprocessed if needed:

```powershell
.\venv\Scripts\python.exe storage_p1.py D:\ReelDigest\reeldigest.db `
  --rollback-to D:\ReelDigest\backups\<verified-backup>
```

The integrated application can still start against a restored legacy archive.
Use a separate controlled migration window; these commands are not ordinary
runtime operations.

**How matching works.** Two retrievers run and are merged:

- **Keyword** (SQLite FTS5) over summary + transcript + OCR — catches exact
  names like a tool or channel, even if the summary phrases things differently
- **Semantic** (cosine similarity over `nomic-embed-text` embeddings of the
  summary) — catches paraphrase, so "setting up AI locally" can match a video
  that says "run Llama on your own hardware"

A result must clear a relevance floor to be shown. The defaults were measured
against a real archive, not guessed: genuine questions with a match scored
≥ 0.685, while small talk and questions with nothing to match scored ≤ 0.578.

| Setting | Default | Effect |
|---|---|---|
| `SEARCH_SEMANTIC_FLOOR` | `0.62` | Raise for fewer, stricter results; lower if real questions come back empty |
| `SEARCH_KEYWORD_FLOOR` | `0.60` | The weaker bar an exact-word hit must clear to be shown |
| `EMBED_MODEL` | `nomic-embed-text` | Change it and you must re-calibrate the floors — they are model-specific |

Searches run entirely in SQLite and numpy plus one small embedding call, and
return in well under a second. No LLM call is involved, so nothing rewrites
your summaries — you see exactly what was saved.

## CLI mode (bypasses the server)

For headless batch processing without the FastAPI server or Telegram bot, run
the pipeline directly from the command line:

```powershell
.\venv\Scripts\python.exe reel_summarizer.py -i urls.txt -o reel_summaries.txt --device cpu --ollama-num-gpu 0
```

### CLI options

| Option | Default | What it does |
|---|---|---|
| `-i, --input` | `urls.txt` | Input file, one URL per line |
| `-o, --output` | `reel_summaries.txt` | Output file |
| `--whisper-model` | `base` | `tiny`/`base`/`small`/`medium`/`large-v3` — smaller is faster |
| `--ollama-model` | `mistral` | Any model you've pulled in Ollama |
| `--device` | `auto` | `auto`/`cpu`/`cuda` for Whisper + OCR |
| `--ollama-num-gpu` | (env) | Override `OLLAMA_NUM_GPU`. Use `0` to force CPU |
| `--frame-interval` | `2.0` | Seconds between sampled frames for OCR |
| `--max-frames` | `60` | Cap on frames OCR'd per reel |
| `--lang` | `en` | OCR language(s), e.g. `en,es` |
| `--keep-temp` | off | Keep downloaded videos instead of deleting |
| `--no-resume` | off | Regenerate everything (overwrite output) |
| `--preflight-only` | off | Check setup without downloading or processing |
| `--download-attempts` | `2` | Number of download attempts per reel before skipping |
| `--download-timeout` | `30` | Download socket timeout in seconds |
| `--retry-delay` | `2.0` | Seconds between download attempts |

### Examples

Faster run on a slow CPU (smaller models, fewer OCR frames):

```powershell
.\venv\Scripts\python.exe reel_summarizer.py -i urls.txt --whisper-model tiny --ollama-model phi3 --frame-interval 3
```

Verify setup before a real run (no downloads, no processing):

```powershell
.\venv\Scripts\python.exe reel_summarizer.py -i urls.txt --preflight-only
```

### Resume behavior

By default the tool **skips URLs already present in the output file**, so you
can stop it (Ctrl+C) and re-run later — finished reels are saved. To start
fresh, use `--no-resume` or delete the output file.

## Run tests

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Known issues / workarounds

- **CUDA/cuDNN mismatch**: EasyOCR's bundled PyTorch doesn't match the installed
  cuDNN. Workaround: `--device cpu` in CLI, hardcoded `device="cpu"` in
  `server.py:_load_models`.
- **Ollama Vulkan OOM**: Ollama tries to use the GPU via Vulkan and runs out of
  VRAM. Workaround: `OLLAMA_NUM_GPU=0` in `.env` forces CPU inference.
- **Always use the venv Python**: `python server.py` uses system Python (missing
  packages). Use `.\start.ps1` or `.\venv\Scripts\python.exe server.py`.
- **yt-dlp image carousel bug**: yt-dlp raises "No video formats found!" for
  image-only carousel posts — handled automatically by Stage 2 fallback.
- **Telegram needs the network at startup**: if `api.telegram.org` is
  unreachable when the server starts, the bot is skipped with a logged error
  and the REST API still comes up. Restart once the network is back to get the
  bot running again.
- **A dropped connection is retried, not fatal**: python-telegram-bot retries
  polling indefinitely, so a sleeping laptop or a Wi-Fi blip does not kill the
  server — but no Telegram messages arrive until it reconnects. `/status` and
  `/health` show the connection state so the outage isn't silent. If the bot
  seems to ignore you, send `/status`: *reconnecting* means it will resume by
  itself; no reply at all means the process is down.
- **Summaries run with the model's thinking turned off**: `summarize()` sends
  `"think": false`. On a thinking model like `gemma4` that cut the LLM step
  from ~5.5 min to ~2–3 min on CPU; the prompt asks for a detailed, nested
  summary to make up for it. Thinking on is a little more accurate (fewer
  OCR-noise slips) — to switch back, drop the `"think"` line in
  `reel_summarizer.py`.
- **Ollama "out-of-memory during startup"**: the 9.6 GB model can't load when
  other services hold the RAM. The summary step retries twice, 30s apart, so
  a brief spike passes on its own. If the job still fails, free memory (stop
  other heavy processes) and resend the link.
- **Search returns "nothing saved" for something you did save**: lower
  `SEARCH_SEMANTIC_FLOOR` in `.env` (try `0.55`) and restart. If *every* search
  comes back empty, check `ollama list` includes `nomic-embed-text`.

## Troubleshooting

Common runtime errors and their fixes:

- **"Could not reach Ollama"** — start Ollama (open the desktop app, or run
  `ollama serve`). Check the configured host in `.env` matches.
- **"model not found"** — run `ollama pull <model>` for the model you've
  configured. Default is `mistral`; lighter alternatives are `phi3` or
  `llama3.2`.
- **"missing Python package(s)"** — install dependencies with
  `.\venv\Scripts\python.exe -m pip install -r requirements.txt`. Don't use
  the system Python.
- **A reel is skipped or returns "content not available"** — the post is
  private, deleted, or your Instagram session cookies have expired. Re-export
  cookies via the browser extension (see the Instagram authentication section).
- **Temporary network failure** — raise `--download-attempts` or
  `--download-timeout` (CLI mode) to give downloads more chances.
- **Downloads suddenly stop working** — Instagram changes their internal API
  often. Update yt-dlp: `.\venv\Scripts\python.exe -m pip install -U yt-dlp`.
- **Too slow on CPU** — use `--whisper-model tiny`, a smaller Ollama model
  (`phi3`), and a larger `--frame-interval` (e.g. `3` or `4`).

## Hardware

Currently running on **MSI Katana 15 B13 V** (i7-13620H, RTX 4060 8 GB,
16 GB DDR5). Everything runs on CPU due to the CUDA/Vulkan issues above. Once
the driver/library mismatch is resolved, GPU inference will significantly speed
up Whisper and OCR.

## Adding a new Telegram bot command

1. Add a handler function `async def _cmd_name(update, ctx)` in `bot.py`
2. Register it in `start()`: `_app.add_handler(CommandHandler("name", _cmd_name))`
3. Restart the server

## Phase roadmap

- [x] Phase 1: FastAPI server + async job queue
- [x] Phase 2: Telegram bot with push notifications
- [x] Phase 3a: Instagram authentication (cookies) + image carousel support
- [x] Summary archive: every finished job saved to SQLite + CSV
- [x] Ask the bot questions about your archive (keyword + semantic search)
- [ ] Phase 3b: Tailscale setup (reach server from phone on any network)
- [ ] Phase 4: Fix GPU inference (cuDNN / Vulkan issues on MSI Katana)
- [ ] Phase 5: Profile analyser — given an Instagram (or YouTube) profile URL,
      crawl all posts, run the summarise pipeline on each, then produce a
      meta-analysis via LLM covering: content evolution timeline, engagement
      pivot point, originality/novelty ranking per post (1–5 scale),
      monetisation potential rating, and AI-replication feasibility assessment.
      Planned as a standalone CLI script first, then optionally a Telegram
      command (`/profile <username>`).
