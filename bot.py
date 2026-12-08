"""
bot.py  - ReelDigest Telegram bot

Runs inside the same process as server.py (started from its lifespan).
Users send an Instagram Reel or carousel URL; the bot queues the job and
sends the summary back when it is done.

Required env var:
    TELEGRAM_TOKEN          - bot token from @BotFather

Optional env var:
    TELEGRAM_ALLOWED_USERS  - comma-separated Telegram user IDs allowed to
                               use the bot (e.g. "123456789,987654321").
                               Leave unset to allow anyone who finds the bot.
"""

import asyncio
import contextlib
import html
import json
import logging
import os
import time
from collections import defaultdict
from typing import Optional

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import InvalidToken
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import reel_summarizer as rs

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_ALLOWED: set[int] = set(
    int(x.strip())
    for x in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",")
    if x.strip().lstrip("-").isdigit()
)

# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------

_app: Optional[Application] = None
_main_loop: Optional[asyncio.AbstractEventLoop] = None

# When polling last failed. python-telegram-bot retries forever and only logs,
# so without this a lost connection is silent: the server looks healthy while
# no Telegram message reaches it.
_last_poll_error: Optional[tuple[float, str]] = None
_token: str = ""   # kept only to redact it from error text before logging
_last_start_error: Optional[str] = None

# Polling backoff caps at 30s, so during a real outage errors keep arriving at
# least that often. Nothing for twice that long means we are through again.
_DISCONNECTED_AFTER = 60.0

# Maps chat_id -> list of job_ids submitted by that user (newest last)
_user_jobs: dict[int, list[str]] = defaultdict(list)

# The owner's Telegram chat, resolved once: a P1 archive belongs to one owner
# and every submission is filed under storage_p1.OWNER_ID.
_owner_chat: Optional[int] = None
_owner_resolved = False
_completion_hooked = False


# ---------------------------------------------------------------------------
# Public API  (called from server.py lifespan)
# ---------------------------------------------------------------------------

async def start(token: str) -> None:
    """Initialise the bot and start long-polling."""
    global _app, _main_loop, _token
    _main_loop = asyncio.get_running_loop()
    _token = token

    _app = Application.builder().token(token).build()
    _app.add_handler(CommandHandler("start",   _cmd_start))
    _app.add_handler(CommandHandler("status",  _cmd_status))
    _app.add_handler(CommandHandler("last",    _cmd_last))
    _app.add_handler(CommandHandler("history", _cmd_history))
    _app.add_handler(CommandHandler("search",  _cmd_search))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_message))
    _app.add_error_handler(_on_error)

    try:
        await _app.initialize()
        await _app.start()
        # Keep links sent while the laptop was off or asleep. Telegram only
        # holds them ~24h, and reposts are deduped, so replaying is safe.
        await _app.updater.start_polling(
            drop_pending_updates=False, error_callback=_on_poll_error
        )
    except Exception:
        # Tear the half-built Application down, or a caller that retries would
        # leak one open HTTP client per attempt.
        await _shutdown_partial()
        raise
    _hook_completion_callback()
    global _outbox_task
    _outbox_task = asyncio.create_task(_outbox_loop())
    log.info("Telegram bot started and polling.")


def _hook_completion_callback() -> None:
    """Listen for jobs finished with no notifier of their own (recovered ones)."""
    global _completion_hooked
    if _completion_hooked:
        return
    from server import register_completion_callback
    register_completion_callback(_on_job_finished)
    _completion_hooked = True


async def _on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Last line of defence: a handler exception must never stop polling."""
    log.error("Telegram handler failed for %s: %s", update, ctx.error,
              exc_info=ctx.error)


async def _shutdown_partial() -> None:
    global _app
    app, _app = _app, None
    if app is None:
        return
    for step in (app.updater.stop, app.stop, app.shutdown):
        with contextlib.suppress(Exception):
            await step()


async def start_with_retry(token: str) -> None:
    """Keep trying until Telegram answers.

    Starting at login races the Wi-Fi coming up, so a single failed attempt
    must not leave the bot off for the whole session. An invalid token is a
    config error, not a transient one, so that stops immediately.
    """
    global _last_start_error
    delay = 5.0
    while True:
        try:
            await start(token)
            _last_start_error = None
            return
        except InvalidToken:
            _last_start_error = "invalid TELEGRAM_TOKEN"
            log.error("TELEGRAM_TOKEN was rejected - not retrying.")
            return
        except Exception as exc:
            _last_start_error = str(exc).replace(token, "***") if token else str(exc)
            log.error(
                "Telegram bot start failed (%s) - retrying in %.0fs.",
                _last_start_error, delay,
            )
            await asyncio.sleep(delay)
            delay = min(300.0, delay * 2)


def _on_poll_error(exc: Exception) -> None:
    """Record a polling failure. Must not raise — it runs inside PTB's loop."""
    global _last_poll_error
    reason = str(exc)
    if _token:
        reason = reason.replace(_token, "***")
    _last_poll_error = (time.monotonic(), reason)


def connection_status() -> dict:
    """Whether the bot is currently reaching Telegram, for /status and /health."""
    if _app is None:
        return {
            "running": False,
            "connected": False,
            "last_error": _last_start_error,
        }

    if _last_poll_error is None:
        return {"running": True, "connected": True, "last_error": None}

    since = time.monotonic() - _last_poll_error[0]
    return {
        "running": True,
        "connected": since > _DISCONNECTED_AFTER,
        "last_error": _last_poll_error[1],
        "seconds_since_last_error": round(since, 1),
    }


async def stop() -> None:
    """Gracefully shut the bot down."""
    if _outbox_task:
        _outbox_task.cancel()
    if _app:
        await _app.updater.stop()
        await _app.stop()
        await _app.shutdown()
        log.info("Telegram bot stopped.")


# ---------------------------------------------------------------------------
# Permission check
# ---------------------------------------------------------------------------

def _p1_mode() -> bool:
    import storage
    return bool(getattr(storage, "p1_mode", lambda: False)())


def _owner_chat_id() -> Optional[int]:
    """The chat that owns the archive; None when none is mapped."""
    global _owner_chat
    if _owner_chat is None:
        # None also means "looked up and found none", so don't retry forever.
        if _owner_resolved:
            return None
        _resolve_owner_chat()
    return _owner_chat


def _resolve_owner_chat() -> None:
    global _owner_chat, _owner_resolved
    try:
        import storage_p1
        _owner_chat = storage_p1.owner_chat_id()
    except Exception as exc:
        log.error("Could not resolve the archive owner's chat id: %s", exc)
        return
    _owner_resolved = True
    if _owner_chat is None:
        log.error("No Telegram chat is mapped to the archive owner: "
                  "refusing every chat until one is.")


def _is_allowed(update: Update) -> bool:
    """Whether this update may use the bot.

    On a P1 archive only the owner's own chat is let through: every job is
    filed under storage_p1.OWNER_ID, so another chat would otherwise write
    into the owner's records and (Gate E) read them back.
    """
    if _p1_mode():
        owner = _owner_chat_id()
        if owner is None or update.effective_chat.id != owner:
            return False
    if not _ALLOWED:
        return True
    return update.effective_user.id in _ALLOWED


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

async def _cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        return
    await update.message.reply_text(
        "<b>ReelDigest Bot</b>\n\n"
        "Send me any public Instagram reel/carousel, YouTube video, or Facebook "
        "video link and I'll send back a bullet-point summary, fully processed "
        "on your local machine.\n\n"
        "Just paste the URL and I'll handle the rest.\n\n"
        "Ask me a question instead and I'll search everything you've saved — "
        "e.g. <i>anything about making an AI youtube channel?</i>\n\n"
        "<b>Commands</b>\n"
        "/last    - check the status of your last job\n"
        "/status  - server health &amp; queue depth\n"
        "/history - your last 5 completed summaries\n"
        "/search  - search your saved summaries",
        parse_mode=ParseMode.HTML,
    )


async def _cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        return

    from server import (
        _models_ready, _job_queue, _active_job_id,
        _jobs, _jobs_lock, WHISPER_MODEL, OLLAMA_MODEL,
    )

    ready = _models_ready.is_set()
    with _jobs_lock:
        total  = len(_jobs)
        done   = sum(1 for j in _jobs.values() if j.status == "done")
        failed = sum(1 for j in _jobs.values() if j.status == "failed")
        queued = sum(1 for j in _jobs.values() if j.status == "pending")

    conn = connection_status()
    if conn["connected"]:
        link = "📡 Telegram: <b>connected</b>"
    else:
        link = (
            "⚠️ Telegram: <b>reconnecting</b> — "
            f"<code>{html.escape(conn['last_error'] or 'unknown')}</code>"
        )

    lines = [
        link,
        f"{'✅' if ready else '⏳'} Models: <b>{'ready' if ready else 'loading...'}</b>",
        f"🧠 Whisper: <code>{WHISPER_MODEL}</code>  |  Ollama: <code>{OLLAMA_MODEL}</code>",
        f"📋 Queue: <b>{queued}</b> waiting",
        f"⚙️ Active job: <code>{_active_job_id or 'none'}</code>",
        f"📊 All-time: {done} done, {failed} failed, {total} total",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def _cmd_last(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Show the status (and summary if done) of the user's most recent job."""
    if not _is_allowed(update):
        return

    chat_id = update.effective_chat.id
    job_ids = _user_jobs.get(chat_id, [])

    from server import _jobs, _jobs_lock

    # Walk backwards to find the most recent job still in memory
    job = None
    with _jobs_lock:
        for jid in reversed(job_ids):
            if jid in _jobs:
                job = _jobs[jid]
                break

    if job is None:
        # A restart empties _jobs; the archive still knows this chat's job.
        open_jobs = _durable_jobs(
            statuses=("queued", "processing", "retry_wait"), limit=1)
        if open_jobs:
            await update.message.reply_text(_job_row_text(open_jobs[0]),
                                            parse_mode=ParseMode.HTML)
            return
        if job_ids:
            await update.message.reply_text(
                "Your last job is no longer in memory (server was restarted).\n"
                "Send a new URL to start fresh."
            )
        else:
            await update.message.reply_text(
                "You haven't submitted any jobs yet.\n"
                "Send me an Instagram URL to get started."
            )
        return

    step_map = {
        "downloading":  "📥 Downloading...",
        "transcribing": "🎙 Transcribing audio...",
        "ocr":          "🔍 Reading on-screen text...",
        "summarizing":  "🧠 Summarizing...",
    }

    if job.status == "pending":
        text = (
            f"⏳ <b>Still in queue</b>\n\n"
            f"Job: <code>{job.job_id}</code>\n"
            f"Queued at: {job.created_at}"
        )
    elif job.status == "processing":
        step_label = step_map.get(job.current_step or "", f"Step: {job.current_step}")
        text = (
            f"⚙️ <b>Processing now</b>\n\n"
            f"Job: <code>{job.job_id}</code>\n"
            f"{step_label}"
        )
    elif job.status == "done":
        text = (
            f"✅ <b>Summary</b>\n\n"
            f"{html.escape(job.summary or '')}\n\n"
            f"⏱ Done in {_fmt_elapsed(job.elapsed_s)}"
        )
    else:
        text = (
            f"❌ <b>Failed</b>\n\n"
            f"<code>{html.escape(job.error or 'unknown error')}</code>\n\n"
            "The reel may be private, deleted, or temporarily unavailable."
        )

    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def _cmd_history(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        return

    chat_id = update.effective_chat.id

    import storage

    # Read from the archive, not the in-memory job table, so summaries
    # survive a server restart.
    done_jobs = storage.recent(chat_id, limit=5)
    open_jobs = _durable_jobs(statuses=("queued", "processing", "retry_wait"),
                             limit=3)

    if not done_jobs and not open_jobs:
        await update.message.reply_text(
            "No completed summaries yet.\nUse /last to check if a job is still running."
        )
        return

    parts = [_job_row_line(row) for row in open_jobs]
    for j in done_jobs:
        short_url = _short_name(j["url"])
        parts.append(
            f"<b>{html.escape(short_url)}</b>  <i>({_fmt_elapsed(j['elapsed_s'])})</i>\n"
            f"{html.escape(j['summary'] or '')}"
        )

    await update.message.reply_text(
        "\n\n---\n\n".join(parts),
        parse_mode=ParseMode.HTML,
    )


async def _cmd_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        return

    query = " ".join(ctx.args or []).strip()
    if not query:
        await update.message.reply_text(
            "What should I look for?\n"
            "<i>Example:</i> <code>/search AI youtube channel</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    await _reply_with_search(update, query)


async def _reply_with_search(update: Update, query: str) -> None:
    """Search the archive and reply with the matches, or say there are none."""
    import storage

    chat_id = update.effective_chat.id
    await update.effective_chat.send_action(ChatAction.TYPING)

    # storage.search does blocking IO (Ollama call + SQLite), so keep it off
    # the event loop or the bot stops responding while it runs.
    results = await asyncio.to_thread(storage.search, chat_id, query, 5)

    if not results:
        await update.message.reply_text(
            "I don't have anything saved about that.\n\n"
            "I only know about videos you've sent me. Send a link to summarise "
            "one, or use /history to see your recent summaries.",
        )
        return

    parts = []
    for r in results:
        summary = (r["summary"] or "").strip()
        if len(summary) > 500:
            summary = summary[:500].rstrip() + "..."
        parts.append(
            f"<b>{html.escape(_short_name(r['url']))}</b>\n"
            f"{html.escape(r['url'])}\n"
            f"{html.escape(summary)}"
        )

    header = f"Found {len(results)} match{'es' if len(results) > 1 else ''}:\n\n"
    await update.message.reply_text(
        header + "\n\n---\n\n".join(parts),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


# ---------------------------------------------------------------------------
# Durable job lookups  (in-memory first, then the archive)
# ---------------------------------------------------------------------------

def _active_job_for(chat_id: int, url: str):
    """The chat's queued/running job for this post, across restarts.

    The in-memory table is asked first because it carries live progress; after
    a restart only the archive still knows about the job.
    """
    from server import _find_active_job

    job = _find_active_job(url, chat_id)
    if job is not None or not _p1_mode():
        return job
    try:
        import storage_p1
        return storage_p1.find_active_job(rs.post_key(url))
    except Exception as exc:
        log.exception("Durable duplicate check failed for %s: %s", url, exc)
        return None


def _durable_jobs(statuses=None, limit: int = 5) -> list[dict]:
    """The owner's newest job rows in those states, or [] on a legacy archive."""
    if not _p1_mode():
        return []
    try:
        import storage_p1
        return storage_p1.jobs_for_owner(limit=limit, statuses=statuses)
    except Exception as exc:
        log.exception("Could not read the job archive: %s", exc)
        return []


def _max_attempts() -> int:
    try:
        import storage_p1
        return storage_p1.MAX_ATTEMPTS
    except Exception:
        return 3


def _job_row_text(row: dict) -> str:
    """Progress detail for one open job read from the archive."""
    head = f"Job: <code>{html.escape(row['job_id'])}</code>"
    if row["status"] == "retry_wait":
        return (
            f"🔁 <b>Waiting to retry</b>\n\n{head}\n"
            f"Attempt {row['attempts']} of {_max_attempts()} failed.\n"
            f"Next try in about {row['retry_in_s']}s.\n"
            f"Last error: <code>{html.escape(row['error'] or 'unknown')}</code>"
        )
    if row["status"] == "processing":
        return (f"⚙️ <b>Processing now</b>\n\n{head}\n"
                f"Attempt {max(row['attempts'], 1)} of {_max_attempts()}.")
    return (f"⏳ <b>Still in queue</b>\n\n{head}\n"
            f"Queued at: {row['created_at']}")


def _job_row_line(row: dict) -> str:
    """One-line history entry for an open job."""
    state = {
        "queued": "still in queue",
        "processing": "processing now",
        "retry_wait": f"retrying in {row['retry_in_s']}s",
    }[row["status"]]
    return (f"⏳ <b>{html.escape(_short_name(row['url']))}</b>  "
            f"<i>({html.escape(state)})</i>")


def _url_matches(text):
    """Raw URL matches, including duplicates for batch reporting."""
    import pipeline
    return list(pipeline._URL_IN_TEXT_RE.finditer(text or ""))


# ---------------------------------------------------------------------------
# Message handler  (the main flow)
# ---------------------------------------------------------------------------

async def _on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await update.message.reply_text("You are not authorised to use this bot.")
        return

    text = (update.message.text or "").strip()
    # Batch counting needs every raw link, while extract_urls() intentionally
    # collapses repeated posts for the single-link flow.
    urls = rs.extract_urls(text)
    raw_urls = [m.group(0) for m in _url_matches(text)]
    if len(raw_urls) > 1:
        urls = raw_urls

    # No link? Treat it as a question about the archive. Anything genuinely
    # off-topic falls below the relevance floor and gets the "nothing saved"
    # reply, which explains what the bot can actually do.
    if not urls:
        await _reply_with_search(update, text)
        return

    import storage
    if getattr(storage, "p1_mode", lambda: False)() and not __import__("recovery").accepting_submissions(storage._db_path):
        await update.message.reply_text("Submissions are temporarily frozen. Existing jobs will finish.")
        return
    chat_id = update.effective_chat.id

    if len(urls) > 1:
        await _queue_batch(update, chat_id, urls)
        return
    url = urls[0]

    from server import _submit_job, _models_ready, _models_error

    # Reposting a link must not redo minutes of CPU work: point at the job
    # already in flight — in memory, or in the archive after a restart — or
    # replay the archived summary.
    if _active_job_for(chat_id, url):
        await update.message.reply_text(
            "That one is already in the queue — I'll message you when it's ready.\n"
            "Use /last to check progress."
        )
        return

    import storage

    saved = storage.find_done(chat_id, url)
    if saved:
        when = (saved["finished_at"] or "")[:10]
        await update.message.reply_text(
            f"♻️ <b>Already in your archive</b>"
            f"{f' (summarised {when})' if when else ''}\n\n"
            f"{html.escape(saved['summary'] or '')}",
            parse_mode=ParseMode.HTML,
        )
        return

    if not _models_ready.is_set():
        await update.message.reply_text("Models are still loading at startup — try again in a moment.")
        return
    if _models_error:
        await update.message.reply_text(f"Model loading failed:\n<code>{html.escape(_models_error)}</code>", parse_mode=ParseMode.HTML)
        return

    try:
        job = _submit_job(url, notify_fn=_notifier(chat_id), chat_id=chat_id)
    except Exception as exc:
        log.exception("Failed to queue %s: %s", url, exc)
        await update.message.reply_text(
            "I couldn't queue that one — the archive is unavailable right now.\n"
            "Please try again in a moment."
        )
        return

    # Track this job for the user so /last can find it
    _user_jobs[chat_id].append(job.job_id)

    queue_msg = (
        "you're next up"
        if job.queue_position == 0
        else f"{job.queue_position} job{'s' if job.queue_position > 1 else ''} ahead of you"
    )

    # html.escape the URL - the & in tracking params breaks Telegram's HTML parser
    await update.message.reply_text(
        f"⏳ <b>Got it!</b> Processing...\n\n"
        f"<code>{html.escape(url)}</code>\n\n"
        f"Queue: {queue_msg}\n"
        f"Use /last to check progress. I'll message you when it's ready.",
        parse_mode=ParseMode.HTML,
    )


def _notifier(chat_id: int):
    """Completion callback that hands a finished job back to the bot's loop."""
    def _notify(job):
        import storage
        if storage.p1_mode():
            return
        if _app and _main_loop:
            asyncio.run_coroutine_threadsafe(
                _send_result(job, chat_id), _main_loop
            )
    return _notify


async def _queue_batch(update: Update, chat_id: int, urls: list[str]) -> None:
    """Handle a message with several links: one summary reply, then any archived summaries."""
    import storage
    from server import _submit_job, _models_ready, _models_error

    in_queue, archived, new, repeated = [], [], [], []
    seen = set()
    for url in urls:
        # The same post twice in one message is one job, whatever the params.
        key = rs.post_key(url)
        if key in seen:
            repeated.append(url)
            continue
        seen.add(key)
        if _active_job_for(chat_id, url):
            in_queue.append(url)
        elif saved := storage.find_done(chat_id, url):
            archived.append((url, saved))
        else:
            new.append(url)

    not_ready = None
    if new and not _models_ready.is_set():
        not_ready = "models are still loading — resend them in a moment"
    elif new and _models_error:
        not_ready = f"model loading failed: {_models_error}"

    first, queued, unqueued = None, [], []
    if not not_ready:
        for url in new:
            try:
                job = _submit_job(url, notify_fn=_notifier(chat_id), chat_id=chat_id)
            except Exception as exc:
                log.exception("Failed to queue %s: %s", url, exc)
                unqueued.append(url)
                continue
            _user_jobs[chat_id].append(job.job_id)
            queued.append(url)
            first = first or job

    lines = [f"📥 <b>Got {len(urls)} links</b>\n"]
    if new and not_ready:
        lines.append(f"⚠️ {len(new)} not queued: {html.escape(not_ready)}")
    elif queued:
        ahead = (
            "starting now" if first.queue_position == 0
            else f"{first.queue_position} job{'s' if first.queue_position > 1 else ''} ahead"
        )
        lines.append(
            f"⏳ Queued {len(queued)} ({ahead}) — I'll send each summary when it's ready."
        )
    if unqueued:
        lines.append(f"⚠️ {len(unqueued)} could not be queued: archive unavailable.")
    if archived:
        lines.append(f"♻️ {len(archived)} already in your archive — summaries below.")
    if in_queue:
        lines.append(f"🔁 {len(in_queue)} already in the queue.")
    if repeated:
        lines.append(f"🔁 {len(repeated)} repeated in this message, sent once.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    for url, saved in archived:
        when = (saved["finished_at"] or "")[:10]
        await update.message.reply_text(
            f"♻️ <b>{html.escape(_short_name(url))}</b>"
            f"{f' (summarised {when})' if when else ''}\n\n"
            f"{html.escape(saved['summary'] or '')}",
            parse_mode=ParseMode.HTML,
        )


# ---------------------------------------------------------------------------
# Result sender  (scheduled onto the asyncio loop from the worker thread)
# ---------------------------------------------------------------------------

def _on_job_finished(job) -> None:
    """Report a job that has no notifier of its own — i.e. a recovered one.

    Runs on the worker thread from server's completion callbacks. Newly
    submitted jobs carry _notify, so they are reported exactly once.
    """
    import storage
    if storage.p1_mode():
        return
    if getattr(job, "_notify", None) is not None:
        return
    chat_id = getattr(job, "_chat_id", None)
    if chat_id is None:
        chat_id = _owner_chat_id()
    if chat_id is None or not _app or not _main_loop:
        return
    asyncio.run_coroutine_threadsafe(_send_result(job, chat_id), _main_loop)


_outbox_task = None


async def _outbox_loop():
    import recovery
    import storage
    while True:
        try:
            if storage.p1_mode() and _app:
                for row in recovery.claim_notifications(storage._db_path):
                    try:
                        data = json.loads(row["payload"])
                        if data.get("status") == "done":
                            text = "Summary\n\n" + html.escape(data.get("summary") or "")
                        elif data.get("permanent"):
                            text = "Failed permanently: " + html.escape(data.get("error") or "unsupported link")
                        else:
                            text = f"Failed after {data.get('attempts', 0)} attempts: " + html.escape(data.get("error") or "unknown error")
                        await _app.bot.send_message(chat_id=data.get("chat_id") or _owner_chat_id(), text=text, parse_mode=ParseMode.HTML)
                        recovery.notification_sent(row["notification_id"], storage._db_path)
                    except Exception as exc:
                        recovery.notification_failed(row["notification_id"], row["attempts"] + 1, exc, False, storage._db_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Notification outbox pass failed; retrying shortly.")
        await asyncio.sleep(5)


async def _send_result(job, chat_id: int) -> None:
    if not _app:
        return

    if job.status == "done":
        if not getattr(job, "_committed", False):
            # The archive refused the write, so the job is not done — saying
            # so would be a success the database does not hold.
            log.error("Not reporting job %s as done: its archive write did "
                      "not commit.", job.job_id)
            return
        text = (
            f"✅ <b>Summary</b>\n\n"
            f"{html.escape(job.summary or '')}\n\n"
            f"⏱ Done in {_fmt_elapsed(job.elapsed_s)}"
        )
    elif getattr(job, "_permanent", False):
        text = (
            f"❌ <b>Failed</b>\n\n"
            f"<code>{html.escape(job.error or 'unsupported link')}</code>\n\n"
            "This link can't be processed, so retrying won't help."
        )
    elif getattr(job, "attempts", 0) >= _max_attempts():
        text = (
            f"❌ <b>Gave up after {job.attempts} attempts</b>\n\n"
            f"Last error: <code>{html.escape(job.error or 'unknown error')}</code>\n\n"
            "The post may be private, deleted, or temporarily unavailable.\n"
            "Try copying the link fresh from Instagram."
        )
    else:
        text = (
            f"❌ <b>Failed</b>\n\n"
            f"<code>{html.escape(job.error or 'unknown error')}</code>\n\n"
            "The post may be private, deleted, or temporarily unavailable.\n"
            "Try copying the link fresh from Instagram."
        )

    try:
        await _app.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        log.error("Failed to send result to chat %s: %s", chat_id, exc)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _short_name(url: str) -> str:
    """Last path segment of a URL — the closest thing a reel has to a title."""
    return url.split("?")[0].rstrip("/").split("/")[-1]


def _fmt_elapsed(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s}s" if m else f"{s}s"
