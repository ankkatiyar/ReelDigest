"""
server.py  —  ReelDigest async job API

Wraps the reel_summarizer pipeline behind a REST API with a background
job queue so the caller (Telegram bot, mobile shortcut, etc.) can submit
a URL and poll for results — or receive a push notification via a
registered completion callback.

Start:
    python server.py
    # or
    uvicorn server:app --host 0.0.0.0 --port 8000

Endpoints:
    POST /summarize          { "url": "https://instagram.com/reel/..." }
    GET  /jobs/{job_id}      current state of one job
    GET  /jobs               all jobs, newest first (optional ?status= filter)
    GET  /health             server + model readiness

Config (all via environment variables — see .env.example):
    WHISPER_MODEL, OLLAMA_MODEL, OLLAMA_HOST, OLLAMA_NUM_GPU, ...
"""

import asyncio
import logging
import os
import queue
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Callable, Optional

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

import pipeline
import reel_summarizer as rs
import storage
import storage_p1

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config  (env-var driven, defaults tuned for weak CPU hardware)
# ---------------------------------------------------------------------------

WHISPER_MODEL  = os.getenv("WHISPER_MODEL",   "tiny")
OLLAMA_MODEL   = os.getenv("OLLAMA_MODEL",    "mistral")
OLLAMA_HOST    = os.getenv("OLLAMA_HOST",     "http://localhost:11434")
OLLAMA_NUM_GPU = int(os.getenv("OLLAMA_NUM_GPU", "0"))   # 0 = CPU-only
OCR_LANG       = [s.strip() for s in os.getenv("OCR_LANG", "en").split(",")]
CAPTION_LANGS  = [s.strip() for s in os.getenv("CAPTION_LANGS", "en").split(",")]
FRAME_INTERVAL = float(os.getenv("FRAME_INTERVAL", "2.0"))
MAX_FRAMES     = int(os.getenv("MAX_FRAMES",     "60"))
DIFF_THRESHOLD = float(os.getenv("DIFF_THRESHOLD", "8.0"))
MAX_CHARS      = int(os.getenv("MAX_CHARS",      "6000"))
DL_ATTEMPTS    = int(os.getenv("DOWNLOAD_ATTEMPTS", "2"))
DL_TIMEOUT     = int(os.getenv("DOWNLOAD_TIMEOUT",  "30"))
RETRY_DELAY    = float(os.getenv("RETRY_DELAY",     "2.0"))
MAX_DURATION   = int(os.getenv("MAX_DURATION",      "1200"))   # cap video length (s); 0 = no limit
MAX_STORED_JOBS = int(os.getenv("MAX_STORED_JOBS", "200"))
INSTAGRAM_COOKIES = os.getenv("INSTAGRAM_COOKIES_FILE", "").strip() or None
FACEBOOK_COOKIES  = os.getenv("FACEBOOK_COOKIES_FILE", "").strip() or None
PORT           = int(os.getenv("PORT", "8000"))
HOST           = os.getenv("HOST", "0.0.0.0")
SUMMARY_DB     = os.getenv("SUMMARY_DB",  "reeldigest.db")
SUMMARY_CSV    = os.getenv("SUMMARY_CSV", "reel_summaries.csv")
ENRICHMENT_ENABLED   = os.getenv("ENRICHMENT_ENABLED", "1").strip() == "1"
ENRICHMENT_TIMEOUT_S = int(os.getenv("ENRICHMENT_TIMEOUT_S", "300"))
ENRICHMENT_IDLE_S    = float(os.getenv("ENRICHMENT_IDLE_S", "30"))

# ---------------------------------------------------------------------------
# Job model
# ---------------------------------------------------------------------------

@dataclass
class Job:
    job_id:      str
    url:         str
    status:      str        = "pending"    # pending | processing | done | failed
    current_step: Optional[str] = None     # downloading | transcribing | ocr | summarizing
    summary:     Optional[str] = None
    error:       Optional[str] = None
    elapsed_s:   Optional[float] = None
    retries_used: int        = 0
    queue_position: int      = 0           # updated on submit; rough estimate
    created_at:  str         = field(default_factory=lambda: _now())
    started_at:  Optional[str] = None
    finished_at: Optional[str] = None
    # Internal — never serialised to the API response
    _notify:     Optional[Callable] = field(default=None, repr=False, compare=False)
    _transcript: Optional[str] = field(default=None, repr=False, compare=False)
    _ocr_text:   Optional[str] = field(default=None, repr=False, compare=False)
    _chat_id:    Optional[int] = field(default=None, repr=False, compare=False)
    # Set when the failure is permanent (the URL can never be processed), so
    # the archive must not schedule an automatic retry for it.
    _permanent:  bool        = field(default=False, repr=False, compare=False)
    # Attempts used, and proof the archive committed — set at finalization for
    # the notifier, which must not announce a result the database lacks.
    attempts:    int         = field(default=0, repr=False, compare=False)
    _committed:  bool        = field(default=False, repr=False, compare=False)
    _cycle:      int         = field(default=0, repr=False, compare=False)
    pipeline_retries_used: int = field(default=0, repr=False, compare=False)
    processing_attempts: int = field(default=0, repr=False, compare=False)
    _transcript_segments: list = field(default_factory=list, repr=False, compare=False)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["pipeline_retries_used"] = self.retries_used
        d["processing_attempts"] = self.attempts
        d.pop("_notify", None)
        d.pop("_transcript", None)
        d.pop("_transcript_segments", None)
        d.pop("_ocr_text", None)
        d.pop("_chat_id", None)
        d.pop("_permanent", None)
        d.pop("attempts", None)
        d.pop("_committed", None)
        return d


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------

_jobs: dict[str, Job]  = {}
_jobs_lock             = threading.Lock()
_job_queue: queue.Queue = queue.Queue()
# Job ids with a retry timer running, so a job is never queued twice.
_pending_retries: set[str] = set()

_models_ready          = threading.Event()
_models_error: Optional[str] = None
_whisper_model         = None
_ocr_reader            = None
_active_job_id: Optional[str] = None
_temp_dir              = tempfile.mkdtemp(prefix="reeldigest_")

# Phase 2 hook: Telegram bot (or any module) calls register_completion_callback()
# to be notified when a job finishes.  Callbacks run from the worker thread.
_completion_callbacks: list[Callable[[Job], None]] = []

# The bot module, once it has started — health() asks it whether Telegram is
# actually reachable. None when the bot is disabled or failed to start.
_telegram = None


def register_completion_callback(fn: Callable[[Job], None]) -> None:
    """Register a function called whenever a job reaches 'done' or 'failed'.

    The function receives the finished Job and runs on the worker thread,
    so it must not block.  Hand async work off with
    asyncio.run_coroutine_threadsafe(coro, loop).
    """
    _completion_callbacks.append(fn)


# ---------------------------------------------------------------------------
# Model loading  (background thread — keeps startup fast)
# ---------------------------------------------------------------------------

def _load_models() -> None:
    global _whisper_model, _ocr_reader, _models_error
    import logging
    log = logging.getLogger(__name__)
    try:
        from faster_whisper import WhisperModel
        import easyocr
        _whisper_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        _ocr_reader    = easyocr.Reader(OCR_LANG, gpu=False, verbose=False)
        _models_ready.set()
        log.info("Models loaded successfully.")
    except Exception as exc:
        _models_error = str(exc)
        log.exception("Model loading failed: %s", exc)
        _models_ready.set()  # unblock health/worker so they can report the error


# ---------------------------------------------------------------------------
# Worker  (single thread — one reel at a time, CPU-friendly)
# ---------------------------------------------------------------------------

def _run_job(job: Job) -> None:
    """Run one attempt for a job and settle it durably. Mutates job in place.

    Handles both single reels and multi-slide carousel posts. Completion
    callbacks fire only when the result is terminal AND the archive write
    committed; a retry waiting out its backoff is neither.
    """
    global _active_job_id
    t0          = time.time()
    media_paths = []
    _active_job_id = job.job_id

    if storage.p1_mode():
        started = storage_p1.begin_attempt(job.job_id)
        if started["result"] != "started":
            _handle_begin_refusal(job, started)
            _active_job_id = None
            return
        job.started_at = started["started_at"]
        job.attempts = started["attempts"]
        job.processing_attempts = started["attempts"]
        job._cycle = started["cycle"]

    try:
        job.status     = "processing"
        job.started_at = job.started_at or _now()
        outcome        = "done"

        job.current_step = "downloading"
        # The server outlives Windows temp cleanup (Storage Sense etc.), which
        # deletes the dir created at import time.
        os.makedirs(_temp_dir, exist_ok=True)
        result = pipeline.process(
            job.url, _temp_dir, _whisper_model, _ocr_reader,
            FRAME_INTERVAL, MAX_FRAMES, DIFF_THRESHOLD, MAX_CHARS,
            OLLAMA_MODEL, OLLAMA_HOST, OLLAMA_NUM_GPU,
            cookies={"instagram": INSTAGRAM_COOKIES, "facebook": FACEBOOK_COOKIES},
            max_duration=MAX_DURATION or None,
            ytdlp_retries=3, socket_timeout=DL_TIMEOUT,
            download_attempts=DL_ATTEMPTS, retry_delay=RETRY_DELAY,
            caption_langs=CAPTION_LANGS,
        )
        media_paths     = result["media_paths"]
        job.retries_used = result["retries_used"]
        job.pipeline_retries_used = result["retries_used"]
        job._transcript  = result["transcript"]
        job._transcript_segments = result.get("transcript_segments", [])
        job._ocr_text    = result["ocr_text"]

        job.summary      = result["summary"]
        job.current_step = None
        job.elapsed_s    = round(time.time() - t0, 1)
        job.finished_at  = _now()

    except Exception as exc:
        outcome          = "failed"
        job.error        = rs.short_reason(exc)
        job._permanent   = _is_permanent_failure(job)
        job.retries_used = getattr(exc, "_retries_used", 0) or 0
        job.current_step = None
        job.elapsed_s    = round(time.time() - t0, 1)
        job.finished_at  = _now()

    finally:
        _active_job_id = None
        for path in media_paths:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # Archive the finished attempt (SQLite + CSV) before notifying anyone. The
    # job stays 'processing' until the archive commits, so a poller can never
    # see a result the database does not hold.
    if storage.p1_mode():
        import recovery
        staged = recovery.stage_result(job.job_id, job._cycle, job.attempts, {
            "outcome": outcome, "summary": job.summary, "error": job.error,
            "transcript": job._transcript,
            "transcript_segments": job._transcript_segments,
            "ocr_text": job._ocr_text,
            "elapsed_s": job.elapsed_s, "finished_at": job.finished_at,
            "permanent": job._permanent,
        }, storage._db_path)
        if not staged["staged"]:
            job.status = "finalizing"
            return
        job._staged_outcome = outcome
        job._use_staged_persist = True
        settled = storage.persist(job, outcome=outcome)
        if not settled["committed"]:
            job.status = "finalizing"
            if settled.get("backoff_s"):
                _schedule_persist_retry(job.job_id, settled["backoff_s"])
            return
    else:
        settled = storage.persist(job, outcome=outcome)

    if not settled["committed"]:
        # The attempt is still open in the database and nobody has been told
        # the job finished, so recover_interrupted() picks it up on the next
        # start instead of the result being silently lost.
        job.status = "failed"
        job.error  = job.error or "archive write failed"
        log.error("Job %s is settled in memory but not in the archive; "
                  "leaving it for recovery.", job.job_id)
        return

    if settled["backoff_s"]:
        # A retryable failure: the job is not finished, it is waiting.
        job.status = "pending"
        _schedule_retry(job.job_id, settled["backoff_s"] + 1)
        log.info("Job %s failed this attempt; retrying in %ss.",
                 job.job_id, settled["backoff_s"])
        return

    job.status = outcome
    # Evidence for the notifier that the archive really holds this result.
    job._committed = True
    if storage.p1_mode():
        settled_row = storage_p1.jobs_for_owner(limit=1)
        row = next((r for r in settled_row
                    if r["job_id"] == job.job_id), None)
        if row:
            job.attempts = row["attempts"]

    for cb in _completion_callbacks:
        try:
            cb(job)
        except Exception:
            pass
    if job._notify:
        try:
            job._notify(job)
        except Exception:
            pass


def _handle_begin_refusal(job: Job, refused: dict) -> None:
    """The archive refused an attempt; it — not the worker — knows the state."""
    reason = refused.get("reason")
    if reason == "backoff_pending":
        _schedule_retry(job.job_id, 5)
    else:
        log.warning("Not running job %s: %s", job.job_id, reason)


def _schedule_persist_retry(job_id: str, delay_s: float) -> None:
    def _fire():
        with _jobs_lock:
            job = _jobs.get(job_id)
        if job:
            settled = storage.persist(job, outcome=getattr(job, "_staged_outcome", "done"))
            if settled.get("backoff_s"):
                job.status = "pending"
                _schedule_retry(job_id, settled["backoff_s"] + 1)
            elif settled.get("committed"):
                job.status = getattr(job, "_staged_outcome", "done")
                job._committed = True
            elif settled.get("persist_exhausted"):
                job.status = "finalizing"
    timer = threading.Timer(delay_s, _fire)
    timer.daemon = True
    timer.start()


def _persist_maintenance() -> None:
    while True:
        time.sleep(300)
        try:
            _recover_staged_jobs()
        except Exception:
            log.exception("Staged-result maintenance failed")


def _schedule_retry(job_id: str, delay_s: float) -> None:
    """Put the job back on the queue after its backoff — no DB polling."""
    with _jobs_lock:
        if job_id in _pending_retries:
            return
        _pending_retries.add(job_id)

    def _fire() -> None:
        with _jobs_lock:
            _pending_retries.discard(job_id)
        _job_queue.put(job_id)

    timer = threading.Timer(max(delay_s, 0), _fire)
    timer.daemon = True
    timer.start()


def _is_permanent_failure(job: Job) -> bool:
    """A failure retrying cannot fix: the URL is not one this app can process."""
    return not rs.is_supported_url(job.url)


def _recover_staged_jobs() -> None:
    import recovery
    for row in recovery.resume_exhausted(storage._db_path):
        job = Job(job_id=row["job_id"], url=row["url"], status="finalizing",
                  summary=row.get("summary"), error=row.get("error"),
                  elapsed_s=row.get("elapsed_s"), finished_at=row.get("finished_at"),
                  _transcript=row.get("transcript"), _ocr_text=row.get("ocr_text"),
                  _transcript_segments=row.get("transcript_segments", []),
                  _permanent=row.get("permanent", False))
        job._staged_outcome = row.get("outcome", "done")
        with _jobs_lock:
            _jobs[job.job_id] = job
        _schedule_persist_retry(job.job_id, 0)


def _recover_jobs() -> None:
    """Re-enqueue what the previous process left open (P1 mode only).

    recover_interrupted() settles the rows, active_job_rows() says which are
    ready now and how long each remaining backoff still has to run.
    """
    try:
        report = storage_p1.recover_interrupted()
        rows = storage_p1.active_job_rows()
    except Exception as exc:
        log.exception("Startup recovery failed; open jobs stay for the next "
                      "restart: %s", exc)
        return
    if report["failed"]:
        log.warning("Jobs that ran out of attempts: %s", report["failed"])
    for row in rows:
        job = Job(job_id=row["job_id"], url=row["url"], status="pending",
                  created_at=row["created_at"])
        with _jobs_lock:
            _evict_old_jobs()
            _jobs[job.job_id] = job
        if row["retry_in_s"]:
            log.info("Job %s waits %ss for its backoff.",
                     job.job_id, row["retry_in_s"])
            _schedule_retry(job.job_id, row["retry_in_s"] + 1)
        else:
            _job_queue.put(job.job_id)
    if rows:
        log.info("Recovered %d open job(s): %s", len(rows),
                 [r["job_id"] for r in rows])


def _enrichment_on() -> bool:
    return ENRICHMENT_ENABLED and storage.p1_mode()


def _enrich_once() -> bool:
    """Enrich one archived item; True if one was attempted. Never raises."""
    import enrichment
    try:
        return enrichment.run_next(storage._db_path, OLLAMA_MODEL, OLLAMA_HOST,
                                   OLLAMA_NUM_GPU, ENRICHMENT_TIMEOUT_S)
    except Exception:
        log.exception("Enrichment step crashed; the worker continues.")
        return False


def _worker() -> None:
    """Serve media jobs; enrich archived items only while the queue is empty.

    Enrichment shares this thread so it never competes with Whisper or the
    summary call for RAM. A job that arrives mid-enrichment waits for that one
    item (at most two model calls), never for a batch.
    """
    _models_ready.wait()
    wait = ENRICHMENT_IDLE_S
    while True:
        wait = _worker_step(wait)


def _worker_step(wait: float) -> float:
    """Run one queued job, or one enrichment if none arrives within `wait`.
    Returns how long the next step should wait for a job."""
    try:
        job_id = _job_queue.get(timeout=wait if _enrichment_on() else None)
    except queue.Empty:
        return 0.1 if _enrich_once() else ENRICHMENT_IDLE_S
    try:
        with _jobs_lock:
            job = _jobs.get(job_id)
        if job:
            _run_job(job)
    except Exception:
        log.exception("Job %s crashed the worker; continuing with the queue.",
                      job_id)
    finally:
        _job_queue.task_done()
    return wait


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    storage.init(SUMMARY_DB, SUMMARY_CSV)
    if storage.p1_mode():
        _recover_staged_jobs()
        _recover_jobs()
        if ENRICHMENT_ENABLED:
            import enrichment
            try:
                enrichment.mark_start(storage._db_path)
                enrichment.reset_interrupted(storage._db_path)
            except Exception:
                log.exception("Could not reset interrupted enrichments.")
    threading.Thread(
        target=storage.backfill_embeddings, daemon=True, name="embed-backfill"
    ).start()
    threading.Thread(target=_load_models, daemon=True, name="model-loader").start()
    threading.Thread(target=_worker,      daemon=True, name="job-worker").start()
    if storage.p1_mode():
        threading.Thread(target=_persist_maintenance, daemon=True, name="persist-maintenance").start()

    global _telegram

    telegram_task = None
    _telegram_token = os.getenv("TELEGRAM_TOKEN", "").strip()
    if _telegram_token:
        import bot
        # Connecting happens in the background: the API must come up whether or
        # not Telegram is reachable, and at login it often isn't yet.
        _telegram = bot
        telegram_task = asyncio.create_task(bot.start_with_retry(_telegram_token))

    yield

    if telegram_task and not telegram_task.done():
        telegram_task.cancel()
    if _telegram:
        await _telegram.stop()


app = FastAPI(
    title="ReelDigest API",
    description="Submit Instagram Reel URLs, get bullet-point summaries.",
    version="1.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Request schema
# ---------------------------------------------------------------------------

class SummarizeRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def must_be_supported_url(cls, v: str) -> str:
        v = v.strip()
        if not rs.is_supported_url(v):
            raise ValueError(
                "URL must be an Instagram reel/post, YouTube video/Shorts, "
                "or Facebook video/reel link"
            )
        return v


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/health", summary="Server and model readiness")
def health():
    loading = not _models_ready.is_set()
    failed  = _models_ready.is_set() and _models_error is not None
    ready   = _models_ready.is_set() and _models_error is None

    with _jobs_lock:
        counts = {"total": 0, "pending": 0, "processing": 0, "done": 0, "failed": 0}
        for j in _jobs.values():
            counts["total"] += 1
            counts[j.status] = counts.get(j.status, 0) + 1

    status_str = "ready" if ready else ("error" if failed else "loading")
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status":        status_str,
            "models_ready":  ready,
            "models_error":  _models_error,
            "whisper_model": WHISPER_MODEL,
            "ollama_model":  OLLAMA_MODEL,
            "ollama_host":   OLLAMA_HOST,
            "queue_depth":   _job_queue.qsize(),
            "accepting_submissions": (__import__("recovery").accepting_submissions(storage._db_path) if storage.p1_mode() else True),
            "drain": (__import__("recovery").drain_status(storage._db_path) if storage.p1_mode() else None),
            "active_job_id": _active_job_id,
            "jobs":          counts,
            "telegram":      _telegram.connection_status() if _telegram else None,
        },
    )


def _find_active_job(url: str, chat_id: int) -> Optional[Job]:
    """The chat's pending or running job for the same post as url, if any."""
    key = rs.post_key(url)
    with _jobs_lock:
        for job in _jobs.values():
            if (
                job.status in ("pending", "processing")
                and job._chat_id == chat_id
                and rs.post_key(job.url) == key
            ):
                return job
    return None


def _submit_job(
    url: str,
    notify_fn: Optional[Callable] = None,
    chat_id: Optional[int] = None,
) -> Job:
    """Create, store, and enqueue a job.

    Called by both the HTTP endpoint and the Telegram bot so neither
    needs to reach the other over HTTP. On a P1 database the durable row is
    written first and only a successful write is queued, so a job can never
    exist in memory alone. A post that already has an active job returns that
    job instead of starting a second one.
    """
    job_id = uuid.uuid4().hex[:12]
    if storage.p1_mode():
        import recovery
        if storage_p1.create_job.__module__ != "storage_p1":
            created = storage_p1.create_job(job_id, storage_p1.OWNER_ID, rs.post_key(url), url)
        else:
            created = recovery.create_job(job_id, storage_p1.OWNER_ID,
                                         rs.post_key(url), url, storage._db_path)
        if not created["created"]:
            with _jobs_lock:
                existing = _jobs.get(created["job_id"])
            if existing is None:
                raise RuntimeError(
                    f"a job for this post is already {created['status']} "
                    f"({created['job_id']})")
            return existing
        job_id = created["job_id"]

    queue_pos = _job_queue.qsize() + (1 if _active_job_id else 0)
    job       = Job(
        job_id=job_id, url=url, queue_position=queue_pos,
        _notify=notify_fn, _chat_id=chat_id,
    )
    with _jobs_lock:
        _evict_old_jobs()
        _jobs[job_id] = job
    _job_queue.put(job_id)
    return job


@app.post("/summarize", status_code=202, summary="Submit a reel URL for summarisation")
def submit(body: SummarizeRequest):
    if storage.p1_mode() and not __import__("recovery").accepting_submissions(storage._db_path):
        raise HTTPException(status_code=503, detail="Submissions are temporarily frozen.")
    if not _models_ready.is_set():
        raise HTTPException(status_code=503, detail="Models are still loading — wait a moment and try again.")
    if _models_error:
        raise HTTPException(status_code=503, detail=f"Model loading failed: {_models_error}")
    try:
        job = _submit_job(body.url)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "job_id":         job.job_id,
        "status":         "pending",
        "queue_position": job.queue_position,
        "poll_url":       f"/jobs/{job.job_id}",
        "created_at":     job.created_at,
    }


@app.get("/jobs/{job_id}", summary="Get the current state of one job")
def get_job(job_id: str):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job.to_dict()


@app.get("/jobs", summary="List all jobs, newest first")
def list_jobs(status: Optional[str] = Query(default=None, description="Filter by status: pending | processing | done | failed")):
    with _jobs_lock:
        jobs = list(_jobs.values())

    jobs.sort(key=lambda j: j.created_at, reverse=True)

    if status:
        jobs = [j for j in jobs if j.status == status]

    return {"total": len(jobs), "jobs": [j.to_dict() for j in jobs]}


# ---------------------------------------------------------------------------
class FreezeRequest(BaseModel):
    accepting: bool


@app.post("/admin/submission-freeze")
def submission_freeze(body: FreezeRequest, request: Request, authorization: str = Header(default="")):
    import hmac
    if request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403)
    expected = os.getenv("ADMIN_TOKEN", "")
    if not expected or not hmac.compare_digest(authorization, f"Bearer {expected}"):
        raise HTTPException(status_code=401)
    if not storage.p1_mode():
        raise HTTPException(status_code=503)
    import recovery
    recovery.set_accepting_submissions(storage._db_path, body.accepting)
    return {"accepting_submissions": body.accepting}


@app.post("/admin/notifications/{notification_id}/retry")
def retry_failed_notification(notification_id: str, request: Request, authorization: str = Header(default="")):
    import hmac
    if request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403)
    expected = os.getenv("ADMIN_TOKEN", "")
    if not expected or not hmac.compare_digest(authorization, f"Bearer {expected}"):
        raise HTTPException(status_code=401)
    import recovery
    if not recovery.retry_notification(notification_id, storage._db_path):
        raise HTTPException(status_code=404, detail="Failed notification not found")
    return {"notification_id": notification_id, "status": "pending"}


# Helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _evict_old_jobs() -> None:
    """Remove oldest terminal jobs when the store exceeds MAX_STORED_JOBS.
    Must be called with _jobs_lock held."""
    terminal = [j for j in _jobs.values() if j.status in ("done", "failed")]
    if len(_jobs) >= MAX_STORED_JOBS and terminal:
        terminal.sort(key=lambda j: j.created_at)
        oldest = terminal[0]
        del _jobs[oldest.job_id]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    uvicorn.run("server:app", host=HOST, port=PORT, reload=False)
