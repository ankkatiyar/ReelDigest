"""
storage.py  —  ReelDigest summary archive

Persists every finished job to two places:
  * SQLite (reeldigest.db)   — full record incl. transcript and OCR text,
                               the source of truth for referring back later.
  * CSV    (reel_summaries.csv) — a lighter, always-live spreadsheet view
                                  (Excel opens it directly).

Also serves the archive back: recent() for history, search() for asking
"do I have anything about X?".  search() combines two retrievers —
FTS5 keyword matching over summary/transcript/OCR (catches exact names and
phrases) and cosine similarity over Ollama embeddings of the summary
(catches paraphrase).

Every write is best-effort: a storage failure must never fail a job, so
persist() swallows and logs its own errors.  Embedding is best-effort too —
a row with no embedding stays keyword-searchable.
"""

import contextlib
import csv
import logging
import os
import re
import sqlite3
import threading
from typing import Optional

import numpy as np
import requests

import reel_summarizer as rs
import storage_p1

log =logging.getLogger(__name__)

_db_path: str = ""
_csv_path: str = ""
# Set by init(): a P1 database owns the job lifecycle, so persist() settles the
# job row instead of inserting a second, unowned summary.
_p1_mode = False
_lock = threading.Lock()

_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
_EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")

# Relevance floors, measured against the real archive rather than guessed.
# Real questions that have a match scored >= 0.685; questions with no match in
# the archive, and small talk, scored <= 0.578. Keyword side: exact tool-name
# queries scored >= 0.682, while small talk that merely shares a word with a
# video topped out at 0.557. The floors sit in those gaps.
SEMANTIC_FLOOR = float(os.getenv("SEARCH_SEMANTIC_FLOOR", "0.62"))
KEYWORD_FLOOR  = float(os.getenv("SEARCH_KEYWORD_FLOOR",  "0.60"))
KEYWORD_BONUS  = 0.15   # ranking nudge so exact-term hits sort above pure paraphrase

# Dropped from keyword queries: too common to narrow anything down, and they
# are what small talk ("how are you") is mostly made of.
_STOPWORDS = {
    "a", "about", "am", "an", "and", "any", "anything", "are", "as", "at", "be",
    "can", "could", "did", "do", "does", "for", "from", "get", "give", "got",
    "has", "have", "how", "i", "if", "in", "is", "it", "its", "know", "like",
    "me", "my", "of", "on", "or", "please", "que", "show", "so", "some",
    "something", "tell", "that", "the", "their", "them", "then", "there",
    "these", "they", "this", "to", "up", "us", "was", "we", "were", "what",
    "when", "where", "which", "who", "why", "will", "with", "would", "you",
    "your",
}

# CSV omits transcript/ocr_text on purpose — those are large and only useful
# in the DB. Summary is multi-line but the csv module quotes it correctly.
_CSV_COLUMNS = [
    "created_at", "finished_at", "status", "url",
    "elapsed_s", "retries_used", "summary", "error",
]


@contextlib.contextmanager
def _connect():
    """Open the archive, commit on success, and always close the handle.

    `with sqlite3.connect(...)` alone commits but leaves the file open, which
    on Windows keeps a lock on the database file.
    """
    conn = sqlite3.connect(_db_path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init(db_path: str, csv_path: str) -> None:
    """Create the DB table and CSV header if they don't exist yet."""
    global _db_path, _csv_path, _p1_mode
    _db_path, _csv_path = db_path, csv_path
    try:
        with _connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS summaries (
                    job_id       TEXT PRIMARY KEY,
                    url          TEXT,
                    status       TEXT,
                    summary      TEXT,
                    transcript   TEXT,
                    ocr_text     TEXT,
                    error        TEXT,
                    elapsed_s    REAL,
                    retries_used INTEGER,
                    created_at   TEXT,
                    started_at   TEXT,
                    finished_at  TEXT,
                    chat_id      INTEGER,
                    embedding    BLOB,
                    post_key     TEXT
                )
                """
            )
            columns = {r[1] for r in conn.execute("PRAGMA table_info(summaries)")}
            if "chat_id" not in columns:
                conn.execute("ALTER TABLE summaries ADD COLUMN chat_id INTEGER")
            if "embedding" not in columns:
                conn.execute("ALTER TABLE summaries ADD COLUMN embedding BLOB")
            if "post_key" not in columns:
                conn.execute("ALTER TABLE summaries ADD COLUMN post_key TEXT")
            if "transcript_segments" not in columns:
                conn.execute("ALTER TABLE summaries ADD COLUMN transcript_segments TEXT")

            # Rows archived before the key column existed: fill it in, then
            # index once the backfill has emptied the NULL set.
            if conn.execute(
                "SELECT 1 FROM summaries WHERE post_key IS NULL LIMIT 1"
            ).fetchone():
                todo = conn.execute(
                    "SELECT job_id, url FROM summaries WHERE post_key IS NULL"
                ).fetchall()
                conn.executemany(
                    "UPDATE summaries SET post_key = ? WHERE job_id = ?",
                    [(rs.post_key(r[1]), r[0]) for r in todo],
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_summaries_post_key "
                "ON summaries (post_key)"
            )

            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS summaries_fts USING fts5(
                    job_id UNINDEXED, summary, transcript, ocr_text
                )
                """
            )
            # Backfill the keyword index for rows archived before it existed.
            conn.execute(
                """
                INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text)
                SELECT job_id, COALESCE(summary, ''), COALESCE(transcript, ''),
                       COALESCE(ocr_text, '')
                FROM summaries
                WHERE status = 'done'
                  AND job_id NOT IN (SELECT job_id FROM summaries_fts)
                """
            )
            _p1_mode = storage_p1._is_p1(conn)
        if _p1_mode:
            import recovery
            recovery.ensure_schema(_db_path)
            try:
                import enrichment
                enrichment.ensure_schema(_db_path)
            except Exception as exc:
                log.exception("Enrichment schema unavailable: %s", exc)
        if not os.path.exists(_csv_path) or os.path.getsize(_csv_path) == 0:
            with open(_csv_path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(_CSV_COLUMNS)
        log.info("Summary archive ready (%s schema): %s + %s",
                 "P1" if _p1_mode else "legacy", _db_path, _csv_path)
    except Exception as exc:
        log.exception("Storage init failed (summaries will not be saved): %s", exc)


def embed(text: str, kind: str = "document"):
    """Return an L2-normalised float32 vector for text, or None if unavailable.

    nomic-embed-text is trained with task prefixes and scores poorly without
    them — stored summaries are documents, a user's question is a query.

    Best-effort by design: Ollama may be down or the embedding model may not
    be pulled, and neither is worth failing a job over.
    """
    text = (text or "").strip()
    if not text:
        return None
    if "nomic" in _EMBED_MODEL:
        text = f"search_{'query' if kind == 'query' else 'document'}: {text}"
    try:
        resp = requests.post(
            f"{_OLLAMA_HOST}/api/embeddings",
            json={"model": _EMBED_MODEL, "prompt": text},
            timeout=60,
        )
        resp.raise_for_status()
        vec = np.asarray(resp.json()["embedding"], dtype=np.float32)
        norm = np.linalg.norm(vec)
        if not norm:
            return None
        return vec / norm
    except Exception as exc:
        log.warning("Embedding failed (%s) - row stays keyword-searchable.", exc)
        return None


def p1_mode() -> bool:
    """True when init() found the P1 schema (a jobs table + owned summaries)."""
    return _p1_mode


def persist(job, outcome: Optional[str] = None) -> dict:
    """Write one finished job to SQLite and append it to the CSV.

    Duck-typed on the Job dataclass — reads the transcript and OCR text from
    the internal _transcript / _ocr_text attributes set by the worker.
    Called once per job from the worker thread; never raises.

    outcome defaults to job.status, and is passed explicitly by the worker so
    the job can keep reporting 'processing' until the write commits.

    Returns {"committed": bool, "backoff_s": int | None}. committed says
    whether the archive actually holds the result: the worker must not report
    a job as finished when it is False. backoff_s is set when the archive
    parked the job for an automatic retry.

    A P1 database already holds the job row, so the summary is written by
    storage_p1.finalize_job(); if that fails the attempt stays open and
    recover_interrupted() retries it on the next start.
    """
    outcome = outcome or job.status
    if not _db_path:
        return {"committed": False, "backoff_s": None}

    if _p1_mode and getattr(job, "_use_staged_persist", False):
        import recovery
        settled = recovery.retry_persist(job, _db_path)
        if settled["committed"]:
            _append_csv(job, outcome)
        return settled

    if _p1_mode:
        committed, backoff_s = False, None
        with _lock:
            try:
                backoff_s = _settle_p1(job, outcome).get("backoff_s")
                committed = True
            except Exception as exc:
                log.exception("Failed to settle job %s in DB: %s", job.job_id, exc)
            _append_csv(job, outcome)
        return {"committed": committed, "backoff_s": backoff_s}

    # Embed before taking the lock — it is a network call to Ollama.
    vector = embed(job.summary) if outcome == "done" else None

    with _lock:
        committed = True
        try:
            with _connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO summaries (
                        job_id, url, status, summary, transcript, ocr_text,
                        error, elapsed_s, retries_used,
                        created_at, started_at, finished_at, chat_id, embedding,
                        post_key, transcript_segments
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.job_id, job.url, outcome, job.summary,
                        getattr(job, "_transcript", None),
                        getattr(job, "_ocr_text", None),
                        job.error, job.elapsed_s, job.retries_used,
                        job.created_at, job.started_at, job.finished_at,
                        getattr(job, "_chat_id", None),
                        None if vector is None else vector.tobytes(),
                        rs.post_key(job.url),
                        _segments_json(getattr(job, "_transcript_segments", None)),
                    ),
                )
                if outcome == "done":
                    conn.execute(
                        "DELETE FROM summaries_fts WHERE job_id = ?", (job.job_id,)
                    )
                    conn.execute(
                        """
                        INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            job.job_id, job.summary or "",
                            getattr(job, "_transcript", None) or "",
                            getattr(job, "_ocr_text", None) or "",
                        ),
                    )
        except Exception as exc:
            committed = False
            log.exception("Failed to write job %s to DB: %s", job.job_id, exc)

        _append_csv(job, outcome)
    return {"committed": committed, "backoff_s": None}


def _settle_p1(job, outcome: str) -> dict:
    """Write this job's result onto the row the P1 schema already keeps for it."""
    return storage_p1.finalize_job(
        job.job_id,
        "success" if outcome == "done" else "failure",
        summary=job.summary,
        error=job.error,
        transcript=getattr(job, "_transcript", None),
        transcript_segments=getattr(job, "_transcript_segments", None),
        ocr_text=getattr(job, "_ocr_text", None),
        url=job.url,
        post_key=rs.post_key(job.url),
        elapsed_s=job.elapsed_s,
        finished_at=job.finished_at,
        db_path=_db_path,
        permanent=getattr(job, "_permanent", False),
    )


def _segments_json(segments) -> Optional[str]:
    if segments is None:
        return None
    import json
    return json.dumps(segments)


def _append_csv(job, outcome: str) -> None:
    try:
        with open(_csv_path, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                job.created_at, job.finished_at, outcome, job.url,
                job.elapsed_s, job.retries_used, job.summary or "", job.error or "",
            ])
    except Exception as exc:
        log.exception("Failed to append job %s to CSV: %s", job.job_id, exc)


def backfill_embeddings() -> int:
    """Embed archived summaries that have no vector yet. Returns the count done.

    Runs on a background thread at startup, so rows saved before embedding
    existed (or while Ollama was down) become searchable without a manual step.
    """
    if not _db_path:
        return 0
    try:
        with _connect() as conn:
            pending = conn.execute(
                """
                SELECT job_id, summary FROM summaries
                WHERE status = 'done' AND embedding IS NULL
                  AND summary IS NOT NULL AND summary != ''
                """
            ).fetchall()
    except Exception as exc:
        log.exception("Could not list rows needing embeddings: %s", exc)
        return 0

    done = 0
    for job_id, summary in pending:
        vector = embed(summary)
        if vector is None:
            log.warning("Embedding backfill stopped after %d rows.", done)
            break
        with _lock:
            try:
                with _connect() as conn:
                    conn.execute(
                        "UPDATE summaries SET embedding = ? WHERE job_id = ?",
                        (vector.tobytes(), job_id),
                    )
                done += 1
            except Exception as exc:
                log.exception("Failed to store embedding for %s: %s", job_id, exc)

    if done:
        log.info("Embedded %d archived summaries.", done)
    return done


def _owner_id_for_chat(conn, chat_id: int) -> Optional[str]:
    """Resolve Telegram identity to durable owner identity, or None."""
    row = conn.execute(
        "SELECT user_id FROM user_identities WHERE provider='telegram'"
        " AND external_id = ?", (str(chat_id),)).fetchone()
    return row[0] if row else None


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def _fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 MATCH expression, or "" if nothing useful.

    Each term is quoted, so punctuation and FTS5 operators in the user's
    question cannot change the query's meaning.
    """
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    terms = [w for w in words if len(w) > 2 and w not in _STOPWORDS]
    return " OR ".join(f'"{t}"' for t in terms)


def search(chat_id: int, query: str, limit: int = 5) -> list[dict]:
    """Find archived summaries relevant to a free-text question.

    Runs both retrievers and merges them: cosine similarity over summary
    embeddings catches paraphrase, FTS5 keyword matching catches exact names
    the embedding may gloss over. Results below the relevance floors are
    dropped, so small talk returns nothing rather than a bad guess.

    Returns dicts with url, summary, finished_at, score and matched_by.
    Never raises.
    """
    if not _db_path or not (query or "").strip():
        return []
    try:
        with _connect() as conn:
            owner_id = _owner_id_for_chat(conn, chat_id) if _p1_mode else None
            if _p1_mode and not owner_id:
                return []
            owner_clause = "s.owner_id = ?" if _p1_mode else "(s.chat_id = ? OR s.chat_id IS NULL)"
            owner_param = owner_id if _p1_mode else chat_id
            rows = conn.execute(
                """
                SELECT job_id, url, summary, elapsed_s, finished_at, embedding
                FROM summaries s
                WHERE status = 'done' AND """ + owner_clause,
                (owner_param,),
            ).fetchall()

            match = _fts_query(query)
            keyword_hits = set()
            if match:
                keyword_hits = {
                    r["job_id"]
                    for r in conn.execute(
                        """
                        SELECT f.job_id FROM summaries_fts f
                        JOIN summaries s ON s.job_id = f.job_id
                        WHERE summaries_fts MATCH ?
                          AND s.status = 'done'
                          AND """ + owner_clause + """
                        ORDER BY bm25(summaries_fts)
                        LIMIT ?
                        """,
                        (match, owner_param, limit * 4),
                    ).fetchall()
                }
                if _p1_mode and _has_table(conn, "enrichments_fts"):
                    keyword_hits |= {
                        r["job_id"]
                        for r in conn.execute(
                            """
                            SELECT f.job_id FROM enrichments_fts f
                            JOIN summaries s ON s.job_id = f.job_id
                            WHERE enrichments_fts MATCH ?
                              AND s.status = 'done'
                              AND """ + owner_clause + """
                            ORDER BY bm25(enrichments_fts)
                            LIMIT ?
                            """,
                            (match, owner_param, limit * 4),
                        ).fetchall()
                    }

        query_vec = embed(query, kind="query")
        # No query vector means Ollama is unreachable. Rather than return
        # nothing, fall back to keyword-only matching for every row.
        degraded = query_vec is None

        results = []
        for row in rows:
            cosine = 0.0
            if query_vec is not None and row["embedding"]:
                doc = np.frombuffer(row["embedding"], dtype=np.float32)
                cosine = float(np.dot(query_vec, doc))

            is_keyword = row["job_id"] in keyword_hits
            # A keyword hit still has to be topically plausible, or small talk
            # that happens to share a word with one video would match it.
            if degraded or not row["embedding"]:
                if not is_keyword:
                    continue
                matched_by = "keyword"
            elif cosine >= SEMANTIC_FLOOR:
                matched_by = "keyword+semantic" if is_keyword else "semantic"
            elif is_keyword and cosine >= KEYWORD_FLOOR:
                matched_by = "keyword"
            else:
                continue

            results.append({
                "url": row["url"],
                "summary": row["summary"],
                "finished_at": row["finished_at"],
                "elapsed_s": row["elapsed_s"],
                "score": round(cosine + (KEYWORD_BONUS if is_keyword else 0.0), 4),
                "matched_by": matched_by,
            })

        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:limit]
    except Exception as exc:
        log.exception("Search failed for %r: %s", query, exc)
        return []


def find_done(chat_id: int, url: str):
    """Return that chat's finished summary of the same post as url, or None.

    Matches on the indexed post_key, so a link with different tracking params
    still hits. Rows with no stored key (should be none after init()'s
    backfill) fall through to comparing rs.post_key on the URL. Never raises.
    """
    if not _db_path:
        return None
    key = rs.post_key(url)
    try:
        with _connect() as conn:
            owner_id = _owner_id_for_chat(conn, chat_id) if _p1_mode else None
            if _p1_mode and not owner_id:
                return None
            owner_clause = "owner_id = ?" if _p1_mode else "(chat_id = ? OR chat_id IS NULL)"
            owner_param = owner_id if _p1_mode else chat_id
            rows = conn.execute(
                """
                SELECT job_id, url, summary, elapsed_s, finished_at, post_key
                FROM summaries
                WHERE status = 'done'
                  AND """ + owner_clause + """
                ORDER BY finished_at DESC
                """,
                (owner_param,),
            ).fetchall()
        for row in rows:
            if row["post_key"] is None:
                if rs.post_key(row["url"]) != key:
                    continue
            elif row["post_key"] != key:
                continue
            return {k: row[k] for k in ("url", "summary", "elapsed_s", "finished_at")}
        return None
    except Exception as exc:
        log.exception("Failed to look up %s in the archive: %s", url, exc)
        return None


def recent(chat_id: int, limit: int = 5) -> list[dict]:
    """Return that chat's most recent completed summaries, newest first.

    Rows with a NULL chat_id predate per-chat attribution, so they are
    included too rather than being stranded. Never raises.
    """
    if not _db_path:
        return []
    try:
        with _connect() as conn:
            owner_id = _owner_id_for_chat(conn, chat_id) if _p1_mode else None
            if _p1_mode and not owner_id:
                return []
            owner_clause = "owner_id = ?" if _p1_mode else "(chat_id = ? OR chat_id IS NULL)"
            owner_param = owner_id if _p1_mode else chat_id
            rows = conn.execute(
                """
                SELECT url, summary, elapsed_s, finished_at
                FROM summaries
                WHERE status = 'done'
                  AND """ + owner_clause + """
                ORDER BY finished_at DESC
                LIMIT ?
                """,
                (owner_param, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        log.exception("Failed to read recent summaries: %s", exc)
        return []
