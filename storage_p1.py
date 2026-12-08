"""
storage_p1.py — P1 schema migration for the ReelDigest archive.

Adds mandatory ownership (users / user_identities / summaries.owner_id), the
durable jobs + job_attempts tables, the partial unique indexes that make
duplicates impossible, and summaries.kept_job_id for superseded completions.

SQLite cannot add a NOT NULL column to a populated table, and the new FK
needs the parent tables in place, so summaries is migrated by rebuild
(CREATE new -> INSERT SELECT -> DROP old -> RENAME). The rebuild runs inside
one transaction with foreign keys temporarily off, so a failure leaves the
original table untouched. FTS is rebuilt from the surviving rows.

Everything here is idempotent: a second run finds the P1 schema and changes
nothing.

Before modifying an existing database the migration writes a verified backup
next to it (<db>.pre-p1-<UTC timestamp>.db) and leaves it there, whether the
migration then succeeds or fails. An --apply against the live database is
refused unless --allow-live is also given.

CAUTION: only an --apply run is enclosed in a transaction. The dry run still
calls _ensure_live_columns, which ALTERs a legacy database that lacks the
chat_id/embedding/post_key columns and backfills post_key. Point even a dry
run at a copy if the target may be an older schema.

CLI (always run against a COPY):
    python storage_p1.py <db> --apply [--telegram <chat_id>]
    python storage_p1.py <db> --apply --allow-live [--telegram <chat_id>]
    python storage_p1.py <db> --rollback-to <backup.db>
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import reel_summarizer as rs

log = logging.getLogger(__name__)

OWNER_ID = "u_telegram_owner"
ACTIVE_STATUSES = ("queued", "processing", "retry_wait", "finalizing")

# Automatic attempts per cycle (manual start_retry opens a new cycle).
MAX_ATTEMPTS = 3
# Wait after automatic attempt N; there is no third entry.
BACKOFF_S = (60, 300)
# No attempt legitimately runs longer; past this a 'processing' row is dead.
MAX_SECONDS = 2 * 3600

_SUMMARIES_COLUMNS = (
    "job_id", "url", "status", "summary", "transcript", "ocr_text", "error",
    "elapsed_s", "retries_used", "created_at", "started_at", "finished_at",
    "chat_id", "embedding", "post_key", "owner_id", "kept_job_id",
)

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_summaries_post_key ON summaries (post_key)",
    "CREATE INDEX IF NOT EXISTS idx_summaries_owner_finished"
    " ON summaries (owner_id, finished_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_summaries_owner_post_done"
    " ON summaries (owner_id, post_key) WHERE status = 'done'",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active"
    " ON jobs (user_id, post_key) WHERE status IN ('queued', 'processing', 'retry_wait', 'finalizing')",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_done"
    " ON jobs (user_id, post_key) WHERE status = 'done'",
)


def _has_column(conn, table, column):
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- decisions --
def decision_key(row):
    """Ordering for duplicate groups: done beats failed, latest finish wins.

    Then latest creation, then job_id, so the choice is deterministic even on
    equal timestamps. No text-length term — it is not a quality signal.
    """
    return (row["status"] == "done", row["finished_at"] or "",
            row["created_at"] or "", row["job_id"])


def plan_duplicates(conn, owner_id):
    """Return the duplicate decisions without changing anything."""
    groups = conn.execute(
        "SELECT post_key FROM summaries WHERE post_key IS NOT NULL"
        " GROUP BY post_key HAVING COUNT(*) > 1 ORDER BY post_key"
    ).fetchall()
    decisions = []
    for (post_key,) in groups:
        rows = conn.execute(
            "SELECT job_id, status, created_at, finished_at FROM summaries"
            " WHERE post_key = ?", (post_key,)
        ).fetchall()
        rows = [dict(r) for r in rows]
        keep = max(rows, key=decision_key)
        decisions.append({
            "owner_id": owner_id,
            "post_key": post_key,
            "keep": keep["job_id"],
            "delete": [r["job_id"] for r in rows if r["job_id"] != keep["job_id"]],
            "rows": rows,
        })
    return decisions


# --------------------------------------------------------------- migration --
def _rebuild_summaries(conn, set_owner):
    """Rebuild summaries with owner_id/kept_job_id present and populated."""
    backup_table = "_summaries_pre_p1"
    conn.execute(f"DROP TABLE IF EXISTS {backup_table}")
    conn.execute(f"CREATE TABLE {backup_table} AS SELECT * FROM summaries")
    log.info("Rebuild: snapshot of %d rows kept in %s",
             conn.execute(f"SELECT COUNT(*) FROM {backup_table}").fetchone()[0],
             backup_table)

    # Populate owner_id on the current table so INSERT SELECT can copy it.
    if not _has_column(conn, "summaries", "owner_id"):
        conn.execute("ALTER TABLE summaries ADD COLUMN owner_id TEXT")
    if not _has_column(conn, "summaries", "kept_job_id"):
        conn.execute("ALTER TABLE summaries ADD COLUMN kept_job_id TEXT")
    set_owner(conn)

    stale = conn.execute(
        "SELECT COUNT(*) FROM summaries WHERE owner_id IS NULL").fetchone()[0]
    if stale:
        raise RuntimeError(f"{stale} summary rows still have no owner_id")

    conn.execute("DROP TABLE IF EXISTS _summaries_new")
    conn.execute(
        f"""
        CREATE TABLE _summaries_new (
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
            post_key     TEXT,
            owner_id     TEXT NOT NULL REFERENCES users (id),
            kept_job_id  TEXT REFERENCES summaries (job_id)
        )
        """
    )
    cols = ", ".join(_SUMMARIES_COLUMNS)
    conn.execute(
        f"INSERT INTO _summaries_new ({cols}) SELECT {cols} FROM summaries")
    conn.execute("DROP TABLE summaries")
    conn.execute("ALTER TABLE _summaries_new RENAME TO summaries")


def _create_identity_tables(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        " id TEXT PRIMARY KEY,"
        " created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_identities ("
        " provider TEXT NOT NULL,"
        " external_id TEXT NOT NULL,"
        " user_id TEXT NOT NULL REFERENCES users (id),"
        " created_at TEXT NOT NULL,"
        " PRIMARY KEY (provider, external_id))")


def _create_job_tables(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id       TEXT PRIMARY KEY,
            user_id      TEXT NOT NULL REFERENCES users (id),
            post_key     TEXT NOT NULL,
            url          TEXT,
            status       TEXT NOT NULL,
            attempts     INTEGER NOT NULL DEFAULT 0,
            cycle        INTEGER NOT NULL DEFAULT 0,
            summary_id   TEXT REFERENCES summaries (job_id),
            kept_job_id  TEXT REFERENCES jobs (job_id),
            error        TEXT,
            created_at   TEXT,
            started_at   TEXT,
            finished_at  TEXT,
            updated_at   TEXT
        )
        """
    )
    for statement in (
        "CREATE TABLE IF NOT EXISTS job_results (job_id TEXT PRIMARY KEY REFERENCES jobs (job_id), cycle INTEGER NOT NULL, attempt INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS notification_outbox (notification_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs (job_id), payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT, last_error TEXT, created_at TEXT NOT NULL, sent_at TEXT)",
        "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ):
        conn.execute(statement)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS job_attempts (
            job_id       TEXT NOT NULL REFERENCES jobs (job_id),
            cycle        INTEGER NOT NULL,
            attempt      INTEGER NOT NULL,
            started_at   TEXT,
            finished_at  TEXT,
            status       TEXT NOT NULL,
            error        TEXT,
            elapsed_s    REAL,
            PRIMARY KEY (job_id, cycle, attempt)
        )
        """
    )


def _rebuild_fts(conn):
    conn.execute("DROP TABLE IF EXISTS summaries_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE summaries_fts USING fts5("
        " job_id UNINDEXED, summary, transcript, ocr_text)")
    conn.execute(
        """
        INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text)
        SELECT job_id, COALESCE(summary, ''), COALESCE(transcript, ''),
               COALESCE(ocr_text, '')
        FROM summaries WHERE status = 'done'
        """)


def _set_owner_for_all(conn, owner_id, chat_id):
    now = _now()
    conn.execute(
        "INSERT OR IGNORE INTO users (id, created_at) VALUES (?, ?)",
        (owner_id, now))
    if chat_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO user_identities"
            " (provider, external_id, user_id, created_at)"
            " VALUES ('telegram', ?, ?, ?)",
            (str(chat_id), owner_id, now))
    conn.execute(
        "UPDATE summaries SET owner_id = ? WHERE owner_id IS NULL", (owner_id,))


_LIVE_DB_ERROR = (
    "refusing to migrate the live database {target!r}: it is the archive"
    " storage.py connects to. Migrate a copy instead, or pass --allow-live"
    " to explicitly authorise the live target.")


_REPO_ROOT = Path(__file__).resolve().parent


def _configured_live_db():
    """The archive path the app connects to, without running storage.init()."""
    import storage
    if storage._db_path:
        return Path(storage._db_path)
    return _REPO_ROOT / os.getenv("SUMMARY_DB", "reeldigest.db")


def _check_live_target(db_path, allow_live=False):
    """Refuse the configured live archive unless the caller opted in."""
    if allow_live:
        return
    try:
        live = _configured_live_db().resolve()
    except OSError:
        live = (_REPO_ROOT / "reeldigest.db").resolve()
    target = Path(db_path).resolve()
    if target == live:
        raise RuntimeError(_LIVE_DB_ERROR.format(target=str(target)))


def _backup_path(db_path):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"{db_path}.pre-p1-{stamp}"
    path, suffix = base, 1
    while os.path.exists(path):
        path, suffix = f"{base}-{suffix}", suffix + 1
    return path


def _pre_migration_backup(db_path):
    """Copy the database aside with sqlite3's backup API and verify the copy."""
    backup_path = _backup_path(db_path)
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
            try:
                integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.DatabaseError as exc:
                integrity = str(exc)
        finally:
            dst.close()
    except BaseException:
        # A half-written copy is not a usable backup; a good one is kept as is.
        try:
            os.remove(backup_path)
        except OSError:
            pass
        raise
    finally:
        src.close()
    if integrity != "ok":
        raise RuntimeError(
            f"pre-migration backup {backup_path} fails integrity_check:"
            f" {integrity} (the target was not modified)")
    log.info("Pre-migration backup: %s", backup_path)
    return backup_path


def migrate(db_path, owner_id=OWNER_ID, telegram_chat_id=None, apply=False,
            allow_live=False):
    """Run (or dry-run) the P1 migration. Returns a report dict."""
    if apply:
        _check_live_target(db_path, allow_live)
    was_p1 = _is_p1_db(db_path)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        _ensure_live_columns(conn)
        before = _measure(conn)
        decisions = plan_duplicates(conn, owner_id)
        report = {
            "applied": False,
            "already_migrated": was_p1,
            "owner_id": owner_id,
            "before": before,
            "duplicate_groups": len(decisions),
            "keep": {d["post_key"]: d["keep"] for d in decisions},
            "delete": {d["post_key"]: d["delete"] for d in decisions},
        }
        if not apply or report["already_migrated"]:
            report["after"] = before if report["already_migrated"] else None
            return report

        if telegram_chat_id is None:
            chat_ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT chat_id FROM summaries WHERE chat_id IS NOT NULL")]
            if len(chat_ids) != 1:
                raise RuntimeError(f"expected one archived chat_id, got {chat_ids}")
            telegram_chat_id = chat_ids[0]
        report["telegram_chat_id"] = telegram_chat_id
        report["backup_path"] = _pre_migration_backup(db_path)

        conn.execute("BEGIN IMMEDIATE")
        try:
            _create_identity_tables(conn)
            if not _has_column(conn, "summaries", "owner_id"):
                conn.execute("ALTER TABLE summaries ADD COLUMN owner_id TEXT")
            _set_owner_for_all(conn, owner_id, telegram_chat_id)
            _rebuild_summaries(conn, lambda c: _set_owner_for_all(
                c, owner_id, telegram_chat_id))

            to_delete = [j for d in decisions for j in d["delete"]]
            for jid in to_delete:
                # kept_job_id points at a live row; clear it before the owner goes.
                conn.execute(
                    "UPDATE summaries SET kept_job_id = NULL WHERE kept_job_id = ?",
                    (jid,))
            conn.executemany(
                "DELETE FROM summaries WHERE job_id = ?", [(j,) for j in to_delete])

            _rebuild_fts(conn)
            _create_job_tables(conn)
            for stmt in _INDEXES:
                conn.execute(stmt)

            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"foreign key violations: {violations}")
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"integrity check: {integrity}")
            conn.execute(f"DROP TABLE IF EXISTS _summaries_pre_p1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        conn.execute("PRAGMA foreign_keys=ON")
        report["after"] = _measure(conn)
        report["applied"] = True
        return report
    finally:
        conn.close()


def _is_p1(conn):
    return (_has_column(conn, "summaries", "owner_id")
            and _has_column(conn, "summaries", "kept_job_id")
            and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
            ).fetchone() is not None)


def _is_p1_db(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return _is_p1(conn)
    finally:
        conn.close()


def _ensure_live_columns(conn):
    """Pre-P1 databases may lack columns storage.init() adds over time."""
    for column, decl in (("chat_id", "INTEGER"), ("embedding", "BLOB"),
                         ("post_key", "TEXT")):
        if not _has_column(conn, "summaries", column):
            conn.execute(f"ALTER TABLE summaries ADD COLUMN {column} {decl}")
    todo = conn.execute(
        "SELECT job_id, url FROM summaries WHERE post_key IS NULL").fetchall()
    if todo:
        conn.executemany(
            "UPDATE summaries SET post_key = ? WHERE job_id = ?",
            [(rs.post_key(url), jid) for jid, url in todo])


def _measure(conn):
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    out = {}
    if "summaries" in tables:
        q = lambda sql: conn.execute(sql).fetchone()[0]
        out["rows"] = q("SELECT COUNT(*) FROM summaries")
        out["done"] = q("SELECT COUNT(*) FROM summaries WHERE status='done'")
        out["failed"] = q("SELECT COUNT(*) FROM summaries WHERE status='failed'")
        out["distinct_post_key"] = q(
            "SELECT COUNT(DISTINCT post_key) FROM summaries")
        out["embeddings"] = q(
            "SELECT COUNT(*) FROM summaries WHERE embedding IS NOT NULL")
        out["dup_groups"] = conn.execute(
            "SELECT COUNT(*) FROM (SELECT post_key FROM summaries"
            " GROUP BY post_key HAVING COUNT(*) > 1)").fetchone()[0]
        out["chat_ids"] = q("SELECT COUNT(DISTINCT chat_id) FROM summaries")
        if "owner_id" in {r[1] for r in conn.execute("PRAGMA table_info(summaries)")}:
            out["owner_null"] = q(
                "SELECT COUNT(*) FROM summaries WHERE owner_id IS NULL")
    if "summaries_fts" in tables:
        out["fts"] = conn.execute("SELECT COUNT(*) FROM summaries_fts").fetchone()[0]
        out["fts_orphans"] = conn.execute(
            "SELECT COUNT(*) FROM summaries_fts"
            " WHERE job_id NOT IN (SELECT job_id FROM summaries)").fetchone()[0]
        out["fts_missing"] = conn.execute(
            "SELECT COUNT(*) FROM summaries WHERE status='done'"
            " AND job_id NOT IN (SELECT job_id FROM summaries_fts)").fetchone()[0]
    if "users" in tables:
        out["users"] = [dict(r) for r in conn.execute("SELECT * FROM users")]
        out["identities"] = [dict(r) for r in conn.execute(
            "SELECT provider, external_id, user_id FROM user_identities")]
    out["integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
    out["indexes"] = sorted(r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"))
    return out


# ---------------------------------------------------------------- rollback --
def _check_backup(backup_path):
    src = sqlite3.connect(backup_path)
    try:
        tables = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "jobs" in tables:
            raise RuntimeError(f"{backup_path} is not a pre-P1 backup")
        integrity = src.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        src.close()
    if integrity != "ok":
        raise RuntimeError(f"{backup_path} fails integrity_check: {integrity}")


def rollback(db_path, backup_path):
    """Restore db_path from a pre-migration backup. Returns a report dict."""
    _check_backup(backup_path)

    # Copy out of the backup before touching the target: ATTACH during a write
    # transaction locks the attached file, so DETACH fails mid-transaction.
    # CREATE TABLE ... AS loses the column names, so the original DDL is
    # replayed instead and the rows are inserted into it as-is.
    src = sqlite3.connect(backup_path)
    try:
        objects = [
            r[0] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%'"
                " AND name NOT LIKE 'summaries_fts_%' ORDER BY name")
        ]
        ddl = {
            name: (src.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name = ?",
                (name,)).fetchone()[0],
                src.execute(f'SELECT * FROM "{name}"').fetchall())
            for name in objects
        }
        index_sql = [r[0] for r in src.execute(
            "SELECT sql FROM sqlite_master WHERE type='index'"
            " AND sql IS NOT NULL ORDER BY name")]
    finally:
        src.close()

    dst = sqlite3.connect(db_path, isolation_level=None)
    try:
        dst.execute("PRAGMA foreign_keys=OFF")
        dst.execute("BEGIN IMMEDIATE")
        try:
            for (name,) in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name IN ('jobs', 'job_attempts', 'job_results', 'notification_outbox', 'app_settings', 'user_identities', 'users',"
                " '_summaries_new', '_summaries_pre_p1', 'summaries')"
            ).fetchall():
                dst.execute(f"DROP TABLE IF EXISTS {name}")
            for (name,) in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND (name = 'summaries_fts' OR name LIKE 'summaries_fts_%')"
            ).fetchall():
                dst.execute(f'DROP TABLE IF EXISTS "{name}"')
            try:
                dst.execute("DROP TABLE IF EXISTS summaries_fts")
            except sqlite3.DatabaseError:
                pass  # already gone with its shadow tables
            for name, (create_sql, rows) in ddl.items():
                dst.execute(create_sql)
                if rows:
                    width = len(rows[0])
                    dst.executemany(
                        f'INSERT INTO "{name}" VALUES ({", ".join("?" * width)})',
                        rows)
            for sql in index_sql:
                dst.execute(sql)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"restored DB fails integrity_check: {integrity}")
            dst.execute("COMMIT")
        except Exception:
            dst.execute("ROLLBACK")
            raise
        dst.execute("PRAGMA foreign_keys=ON")
        restored = {
            "rows": dst.execute("SELECT COUNT(*) FROM summaries").fetchone()[0],
            "done": dst.execute(
                "SELECT COUNT(*) FROM summaries WHERE status='done'").fetchone()[0],
            "failed": dst.execute(
                "SELECT COUNT(*) FROM summaries WHERE status='failed'").fetchone()[0],
            "fts": dst.execute("SELECT COUNT(*) FROM summaries_fts").fetchone()[0],
            "has_owner_id": "owner_id" in {
                r[1] for r in dst.execute("PRAGMA table_info(summaries)")},
            "has_jobs_table": dst.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
            ).fetchone() is not None,
            "integrity": dst.execute("PRAGMA integrity_check").fetchone()[0],
        }
        restored["backup_rows"] = rows
        return restored
    finally:
        dst.close()


# ----------------------------------------------------------- finalization --
def finalize_job(job_id, outcome, *, summary=None, error=None,
                 transcript=None, transcript_segments=None,
                 ocr_text=None, url=None, post_key=None,
                 elapsed_s=None, finished_at=None, db_path=None, permanent=False, persist_attempts=None):
    """Settle a job's current attempt; idempotent and duplicate-safe.

    - Success on a first completion inserts the canonical summary.
    - A competing completion loses: its summary row is written as
      'superseded' pointing at the kept job, and its job ends 'superseded'.
      Neither replaces the canonical result nor is ever 'done'.
    - A failure is retryable: the same job row moves back to 'queued' on retry,
      and a later successful retry UPDATEs that same summary row (PK job_id),
      so no INSERT collides with the primary key.
    - A failure after attempt 1 or 2 parks the job in 'retry_wait' for its
      backoff; after attempt 3 it stays 'failed'. With permanent=True (an URL
      that can never work) or as a pre-attempt-recorded failure (attempts 0),
      it is 'failed' at once and never retried.
    - Every settle completes the attempt begun by begin_attempt; jobs keep
      a reference to their live attempts in job_attempts, so history survives
      across manual retries. The attempt was started in begin_attempt, not
      here, so re-finalizing does not move the original start time.
    """
    finished_at = finished_at or _now()
    segments_json = None if transcript_segments is None else json.dumps(transcript_segments)
    # The embedding is a slow Ollama call, so it is computed before the write
    # transaction opens. The transaction still writes the job and its summary
    # together, so completion is never split from persistence.
    embedding = None
    if outcome == "success" and (summary or "").strip():
        embedding = _embed_bytes(summary)
    conn = sqlite3.connect(db_path) if db_path else sqlite3.connect(_default_db())
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(job_id)
        if job["status"] not in ACTIVE_STATUSES:
            conn.execute("ROLLBACK")
            return {"job_id": job_id, "result": "already_settled",
                    "status": job["status"], "kept_job_id": job["kept_job_id"]}
        if job["attempts"] < 1:
            conn.execute("ROLLBACK")
            raise RuntimeError(f"job {job_id!r} has no attempt to finalize")
        if persist_attempts is not None:
            staged = conn.execute("SELECT cycle,attempt,payload FROM job_results WHERE job_id=?", (job_id,)).fetchone()
            if not staged or (staged["cycle"], staged["attempt"]) != (job["cycle"], job["attempts"]):
                raise RuntimeError("staged result does not match current attempt")
        user_id = job["user_id"]
        post_key = post_key or job["post_key"]
        url = url or job["url"]
        status = "done" if outcome == "success" else "failed"
        kept = None

        if status == "done":
            existing = conn.execute(
                "SELECT job_id FROM summaries WHERE owner_id = ? AND post_key = ?"
                " AND status = 'done' AND job_id != ?",
                (user_id, post_key, job_id)).fetchone()
            if existing:
                status = "superseded"
                kept = existing["job_id"]
            elif not (summary or "").strip():
                raise ValueError("successful completion without a summary")

        summary_columns = [r[1] for r in conn.execute("PRAGMA table_info(summaries)")]
        insert_columns = [
            "job_id", "url", "status", "summary", "transcript", "ocr_text", "error",
            "elapsed_s", "retries_used", "created_at", "started_at", "finished_at",
            "chat_id", "embedding", "post_key", "owner_id", "kept_job_id",
        ]
        values = [
            job_id, url, status, summary, transcript, ocr_text, error,
            elapsed_s, max(0, job["attempts"] - 1), job["created_at"], job["started_at"],
            finished_at, _telegram_chat_id(conn, user_id),
            embedding if status == "done" else None, post_key, user_id, kept,
        ]
        update_columns = [
            "url", "status", "summary", "transcript", "ocr_text", "error",
            "elapsed_s", "retries_used", "finished_at", "embedding", "post_key", "kept_job_id",
        ]
        if "transcript_segments" in summary_columns:
            insert_columns.append("transcript_segments")
            values.append(segments_json)
            if segments_json is not None:
                update_columns.append("transcript_segments")
        updates = ", ".join(f"{column}=excluded.{column}" for column in update_columns)
        conn.execute(
            f"INSERT INTO summaries ({', '.join(insert_columns)}) "
            f"VALUES ({', '.join('?' * len(insert_columns))}) "
            f"ON CONFLICT(job_id) DO UPDATE SET {updates}",
            values,
        )

        if status == "done":
            conn.execute("DELETE FROM summaries_fts WHERE job_id = ?", (job_id,))
            conn.execute(
                "INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text)"
                " VALUES (?, ?, ?, ?)",
                (job_id, summary, transcript or "", ocr_text or ""))
        else:
            conn.execute("DELETE FROM summaries_fts WHERE job_id = ?", (job_id,))

        conn.execute(
            "INSERT OR REPLACE INTO job_attempts (job_id, cycle, attempt, started_at,"
            " finished_at, status, error, elapsed_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, job["cycle"], job["attempts"], job["started_at"],
             finished_at, status, error, elapsed_s))
        conn.execute(
            "UPDATE jobs SET status = ?, summary_id = ?, kept_job_id = ?,"
            " error = ?, finished_at = ?, updated_at = ? WHERE job_id = ?",
            (status, None if status == "superseded" else job_id, kept,
             error, finished_at, finished_at, job_id))
        if persist_attempts is not None:
            conn.execute("DELETE FROM job_results WHERE job_id=? AND cycle=? AND attempt=?", (job_id, job["cycle"], job["attempts"]))
            terminal_failure = status == "failed" and (permanent or job["attempts"] >= MAX_ATTEMPTS)
            if status == "done" or terminal_failure:
                payload = {"status":status,"summary":summary,"error":error,"elapsed_s":elapsed_s,"attempts":job["attempts"],"permanent":permanent,"chat_id":_telegram_chat_id(conn,user_id)}
                conn.execute("INSERT OR IGNORE INTO notification_outbox(notification_id,job_id,payload,next_attempt_at,created_at) VALUES(?,?,?,?,?)", (f"result:{job_id}", job_id, json.dumps(payload), _now(), _now()))
        if status == "failed" and not permanent and job["attempts"] < MAX_ATTEMPTS:
            # Retryable for now; recover_interrupted() retries it once the backoff
            # has elapsed, or fails it for good if the process died before that.
            conn.execute("UPDATE jobs SET status = 'retry_wait' WHERE job_id = ?",
                         (job_id,))
            conn.execute("COMMIT")
            return {"job_id": job_id, "result": "failed", "kept_job_id": kept,
                    "retry": "scheduled", "backoff_s": BACKOFF_S[job["attempts"] - 1]}
        conn.execute("COMMIT")
        return {"job_id": job_id, "result": status, "kept_job_id": kept}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def start_retry(job_id, *, started_at=None, db_path=None):
    """Reopen a failed job for another manual retry cycle on the same job row."""
    started_at = started_at or _now()
    conn = sqlite3.connect(db_path) if db_path else sqlite3.connect(_default_db())
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(job_id)
        if job["status"] not in ("failed", "retry_wait"):
            conn.execute("ROLLBACK")
            raise RuntimeError(f"job is {job['status']!r}, not retryable")
        conn.execute("DELETE FROM summaries_fts WHERE job_id = ?", (job_id,))
        conn.execute(
            "UPDATE jobs SET status = 'queued', cycle = cycle + 1, attempts = 0,"
            " error = NULL, finished_at = NULL, started_at = ?, updated_at = ?"
            " WHERE job_id = ?", (started_at, started_at, job_id))
        conn.execute("COMMIT")
        return {"job_id": job_id, "cycle": job["cycle"] + 1, "status": "queued"}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _default_db():
    import storage
    return storage._db_path


# ------------------------------------------------------------ job lifecycle --
def create_job(job_id, user_id, post_key, url, *, db_path=None):
    """Record a new job, or return the active one that already covers it.

    idx_jobs_active is the authority on duplicates: an INSERT that loses to it
    is answered with the job already queued/running for that owner + post, so
    the caller never sees a raw IntegrityError and never gets a second run.
    """
    now = _now()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO jobs (job_id, user_id, post_key, url, status,"
                " attempts, cycle, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'queued', 0, 0, ?, ?)",
                (job_id, user_id, post_key, url, now, now))
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT job_id, status, attempts, cycle FROM jobs"
                " WHERE user_id = ? AND post_key = ?"
                " AND status IN ('queued', 'processing', 'retry_wait')",
                (user_id, post_key)).fetchone()
            if existing is None:
                raise
            conn.execute("ROLLBACK")
            return {"job_id": existing["job_id"], "status": existing["status"],
                    "attempts": existing["attempts"], "cycle": existing["cycle"],
                    "created": False}
        conn.execute("COMMIT")
        return {"job_id": job_id, "status": "queued", "attempts": 0,
                "cycle": 0, "created": True}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def begin_attempt(job_id, *, db_path=None):
    """Atomically start the job's next automatic attempt, or say why not.

    Claiming the attempt number is part of the same transaction, so two workers
    can never both hold the same attempt, and the attempt row is written here
    rather than in finalize_job (which only completes it).
    """
    now = _now()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(job_id)
        reason = _begin_refusal(job, now)
        if reason == "already_processing" and _elapsed(job, now) >= MAX_SECONDS:
            # That attempt died with its process, not with a live worker.
            _record_interrupted(conn, job, now)
            attempts = job["attempts"]
            if attempts >= MAX_ATTEMPTS:
                _fail_terminally(conn, job, attempts, now)
                conn.execute("COMMIT")
                return {"job_id": job_id, "result": "failed",
                        "reason": "attempts_exhausted",
                        "status": "failed", "attempts": attempts}
            conn.execute(
                "UPDATE jobs SET status = 'queued', error = ?, updated_at = ?"
                " WHERE job_id = ?", ("interrupted by restart", now, job_id))
            job = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            reason = _begin_refusal(job, now)
        if not reason:
            prior = conn.execute(
                "SELECT COUNT(*) FROM job_attempts WHERE job_id = ? AND cycle = ?"
                " AND status != 'processing'", (job_id, job["cycle"])).fetchone()[0]
            if (0 if not job["attempts"] else prior) + 1 > MAX_ATTEMPTS:
                reason = "attempts_exhausted"
        if reason:
            conn.execute("ROLLBACK")
            return {"job_id": job_id, "result": "refused", "reason": reason,
                    "status": job["status"], "attempts": job["attempts"]}
        attempt = job["attempts"] + 1
        if job["status"] == "queued":
            # A new cycle restarts numbering; past cycles stay in job_attempts.
            attempt = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) + 1 FROM job_attempts"
                " WHERE job_id = ? AND cycle = ?", (job_id, job["cycle"])).fetchone()[0]
        conn.execute(
            "INSERT INTO job_attempts (job_id, cycle, attempt, started_at, status)"
            " VALUES (?, ?, ?, ?, 'processing')",
            (job_id, job["cycle"], attempt, now))
        conn.execute(
            "UPDATE jobs SET status = 'processing', attempts = ?, started_at = ?,"
            " finished_at = NULL, updated_at = ? WHERE job_id = ?",
            (attempt, now, now, job_id))
        conn.execute("COMMIT")
        return {"job_id": job_id, "result": "started", "status": "processing",
                "attempts": attempt, "cycle": job["cycle"], "started_at": now}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def recover_interrupted(*, db_path=None, now=None):
    """Settle what a restart left behind. Safe to call on every startup.

    - queued: created but never dispatched -> stay queued, start now.
    - processing: the process died mid-attempt -> that attempt is counted as
      interrupted, then retried or failed by the usual attempt budget.
    - retry_wait: the scheduled retry is due -> back to queued.
    The attempt budget is per cycle and only a manual start_retry opens a new
    cycle, so restarting the app repeatedly cannot retry a job indefinitely.
    """
    now = now or _now()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        queued, retried, failed = [], [], []
        for job in conn.execute(
                "SELECT * FROM jobs WHERE status IN ('queued', 'processing',"
                " 'retry_wait') ORDER BY created_at, job_id").fetchall():
            if job["status"] == "processing":
                _record_interrupted(conn, job, now)
            elif (job["status"] == "retry_wait" and not _due(job, now)
                    and job["attempts"] < MAX_ATTEMPTS):
                continue

            attempts = job["attempts"]
            if attempts >= MAX_ATTEMPTS:
                _fail_terminally(conn, job, attempts, now)
                failed.append(job["job_id"])
            elif job["status"] == "processing" and attempts + 1 < MAX_ATTEMPTS:
                _schedule_retry(conn, job, attempts, now)
                retried.append(job["job_id"])
            else:
                conn.execute(
                    "UPDATE jobs SET status = 'queued', updated_at = ? WHERE job_id = ?",
                    (now, job["job_id"]))
                queued.append(job["job_id"])
        conn.execute("COMMIT")
        return {"queued": queued, "retried": retried, "failed": failed}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def active_job_rows(*, db_path=None, now=None):
    """Open job rows after recover_interrupted(), oldest first.

    The worker uses this to re-enqueue what a restart left behind: queued rows
    start now, retry_wait rows carry retry_in_s so it can wait for their
    backoff instead of polling the database.
    """
    now = now or _now()
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT job_id, url, status, attempts, cycle, created_at, updated_at"
            " FROM jobs WHERE status IN ('queued', 'retry_wait')"
            " ORDER BY created_at, job_id").fetchall()
    finally:
        conn.close()
    open_rows = []
    for row in rows:
        job = dict(row)
        if job["status"] == "queued":
            job["retry_in_s"] = 0
        else:
            waited = BACKOFF_S[max(job["attempts"], 1) - 1]
            job["retry_in_s"] = max(0, int(waited - _elapsed(job, now)))
        open_rows.append(job)
    return open_rows


def owner_chat_id(*, db_path=None):
    """The owner's Telegram chat id, or None when no chat is mapped to them."""
    conn = _connect(db_path)
    try:
        return _telegram_chat_id(conn, OWNER_ID)
    finally:
        conn.close()


def find_active_job(post_key, *, user_id=OWNER_ID, db_path=None):
    """The open job row for this owner + post, if one exists.

    create_job() is the authority for new submissions; this is the read the
    bot uses to recognise a job that survived a restart.
    """
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT job_id, status, attempts, cycle, created_at FROM jobs"
            " WHERE user_id = ? AND post_key = ?"
            " AND status IN ('queued', 'processing', 'retry_wait')",
            (user_id, post_key)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def jobs_for_owner(*, limit=5, statuses=None, user_id=OWNER_ID, db_path=None):
    """This owner's newest job rows, newest first.

    statuses narrows to a set of states; retry_wait rows carry retry_in_s so a
    reader can say how long is left without re-deriving the backoff.
    """
    sql = ("SELECT job_id, url, status, attempts, cycle, error, created_at,"
           " updated_at FROM jobs WHERE user_id = ?")
    params = [user_id]
    if statuses:
        sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
        params.extend(statuses)
    sql += " ORDER BY created_at DESC, job_id DESC LIMIT ?"
    params.append(limit)
    now = _now()
    conn = _connect(db_path)
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    jobs = []
    for row in rows:
        job = dict(row)
        job["retry_in_s"] = 0
        if job["status"] == "retry_wait":
            waited = BACKOFF_S[max(job["attempts"], 1) - 1]
            job["retry_in_s"] = max(0, int(waited - _elapsed(job, now)))
        jobs.append(job)
    return jobs


def _connect(db_path):
    conn = sqlite3.connect(db_path or _default_db())
    conn.row_factory = sqlite3.Row
    return conn


def _begin_refusal(job, now):
    if job["status"] == "processing":
        return "already_processing"
    if job["status"] not in ("queued", "retry_wait"):
        return "not_active"
    if job["attempts"] >= MAX_ATTEMPTS:
        return "attempts_exhausted"
    if job["status"] == "retry_wait" and not _due(job, now):
        return "backoff_pending"
    return None


def _due(job, now):
    """retry_wait is due once its backoff has elapsed since updated_at."""
    return _elapsed(job, now) >= BACKOFF_S[max(job["attempts"], 1) - 1]


def _elapsed(job, now):
    return (_parse(now) - _parse(job["updated_at"])).total_seconds()


def _parse(stamp):
    if not stamp:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(stamp)
    # Legacy rows used server._now(), which is local-naive; P1 stamps are UTC.
    return parsed.astimezone() if parsed.tzinfo is None else parsed


def _record_interrupted(conn, job, now):
    conn.execute(
        "INSERT OR REPLACE INTO job_attempts (job_id, cycle, attempt, started_at,"
        " finished_at, status, error) VALUES (?, ?, ?, ?, ?, 'interrupted', ?)",
        (job["job_id"], job["cycle"], job["attempts"], job["started_at"], now,
         "interrupted by restart"))


def _schedule_retry(conn, job, attempts, now):
    conn.execute(
        "UPDATE jobs SET status = 'retry_wait', error = ?, finished_at = NULL,"
        " updated_at = ? WHERE job_id = ?",
        ("interrupted by restart", now, job["job_id"]))


def _fail_terminally(conn, job, attempts, now):
    conn.execute(
        "INSERT OR REPLACE INTO job_attempts (job_id, cycle, attempt, started_at,"
        " finished_at, status, error) VALUES (?, ?, ?, ?, ?, 'failed', ?)",
        (job["job_id"], job["cycle"], attempts, job["started_at"], now,
         "attempts exhausted"))
    conn.execute(
        "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?,"
        " updated_at = ? WHERE job_id = ?",
        ("attempts exhausted", now, now, job["job_id"]))
    payload = {"status": "failed", "summary": None,
               "error": "attempts exhausted", "elapsed_s": None,
               "attempts": attempts, "permanent": False,
               "chat_id": _telegram_chat_id(conn, job["user_id"])}
    conn.execute(
        "INSERT OR IGNORE INTO notification_outbox"
        " (notification_id, job_id, payload, next_attempt_at, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (f"result:{job['job_id']}", job["job_id"], json.dumps(payload), now, now))


def _telegram_chat_id(conn, user_id):
    row = conn.execute(
        "SELECT external_id FROM user_identities"
        " WHERE user_id = ? AND provider = 'telegram'", (user_id,)).fetchone()
    return int(row[0]) if row else None


def _embed_bytes(summary):
    import storage
    vector = storage.embed(summary)
    return None if vector is None else vector.tobytes()


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("db")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--owner", default=OWNER_ID)
    ap.add_argument("--telegram", type=str, default=None)
    ap.add_argument("--allow-live", action="store_true",
                    help="permit --apply on the configured live database")
    ap.add_argument("--rollback-to", default=None)
    args = ap.parse_args(argv)
    if args.rollback_to:
        print(json.dumps(rollback(args.db, args.rollback_to), indent=1))
        return 0
    report = migrate(args.db, owner_id=args.owner,
                     telegram_chat_id=args.telegram, apply=args.apply,
                     allow_live=args.allow_live)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
