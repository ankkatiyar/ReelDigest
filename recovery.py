import json
import sqlite3
from datetime import datetime, timedelta, timezone

import storage_p1 as p1

PERSIST_BACKOFF = (30, 60, 120)
NOTIFY_BACKOFF = (30, 60, 120, 300, 900)


def ensure_schema(db_path):
    conn = sqlite3.connect(db_path)
    try:
        p1._create_job_tables(conn)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active ON jobs(user_id,post_key) WHERE status IN ('queued','processing','retry_wait','finalizing')")
        if not p1._has_column(conn, "jobs", "persist_attempts"):
            conn.execute("ALTER TABLE jobs ADD COLUMN persist_attempts INTEGER NOT NULL DEFAULT 0")
        if not p1._has_column(conn, "summaries", "transcript_segments"):
            conn.execute("ALTER TABLE summaries ADD COLUMN transcript_segments TEXT")
        conn.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES('accepting_submissions','1')")
        conn.commit()
    finally:
        conn.close()


def accepting_submissions(db_path):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key='accepting_submissions'").fetchone()
        return row is None or row[0] == "1"
    finally:
        conn.close()


def set_accepting_submissions(db_path, accepting):
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO app_settings(key,value) VALUES('accepting_submissions',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if accepting else "0",))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction: conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def create_job(job_id, user_id, post_key, url, db_path):
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        allowed = conn.execute("SELECT value FROM app_settings WHERE key='accepting_submissions'").fetchone()
        if allowed and allowed[0] == "0":
            conn.execute("ROLLBACK")
            raise PermissionError("submissions are frozen")
        try:
            conn.execute("INSERT INTO jobs(job_id,user_id,post_key,url,status,attempts,cycle,created_at,updated_at) VALUES(?,?,?,?,'queued',0,0,?,?)", (job_id,user_id,post_key,url,p1._now(),p1._now()))
        except sqlite3.IntegrityError:
            existing = conn.execute("SELECT job_id,status,attempts,cycle FROM jobs WHERE user_id=? AND post_key=? AND status IN ('queued','processing','retry_wait','finalizing')", (user_id,post_key)).fetchone()
            if not existing: raise
            conn.execute("ROLLBACK")
            return {"job_id":existing["job_id"],"status":existing["status"],"attempts":existing["attempts"],"cycle":existing["cycle"],"created":False}
        conn.execute("COMMIT")
        return {"job_id":job_id,"status":"queued","attempts":0,"cycle":0,"created":True}
    except Exception:
        if conn.in_transaction: conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def stage_result(job_id, cycle, attempt, payload, db_path):
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT status,cycle,attempts FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not job or job["status"] not in ("processing", "finalizing") or (job["cycle"], job["attempts"]) != (cycle, attempt):
            conn.execute("ROLLBACK")
            return {"staged": False, "reason": "stale_attempt"}
        conn.execute("INSERT INTO job_results(job_id,cycle,attempt,payload,created_at) VALUES(?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET cycle=excluded.cycle,attempt=excluded.attempt,payload=excluded.payload,created_at=excluded.created_at WHERE job_results.cycle<=excluded.cycle AND job_results.attempt<=excluded.attempt", (job_id,cycle,attempt,json.dumps(payload),p1._now()))
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            conn.execute("ROLLBACK")
            return {"staged": False, "reason": "stale_attempt"}
        conn.execute("UPDATE jobs SET status='finalizing',persist_attempts=0,updated_at=? WHERE job_id=? AND cycle=? AND attempts=?", (p1._now(),job_id,cycle,attempt))
        conn.execute("COMMIT")
        return {"staged": True}
    except Exception:
        if conn.in_transaction: conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def recover_staged(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT j.job_id,j.url,r.payload FROM jobs j JOIN job_results r USING(job_id) WHERE j.status='finalizing'").fetchall()
        return [{"job_id":r["job_id"],"url":r["url"],**json.loads(r["payload"])} for r in rows]
    finally:
        conn.close()


def resume_exhausted(db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE jobs SET persist_attempts=0 WHERE status='finalizing' AND persist_attempts>=?", (len(PERSIST_BACKOFF),))
        conn.commit()
    finally:
        conn.close()
    return recover_staged(db_path)


def retry_persist(job, db_path):
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT persist_attempts FROM jobs WHERE job_id=? AND status='finalizing'", (job.job_id,)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return {"committed": False, "backoff_s": None}
        attempts = row[0]
        conn.execute("UPDATE jobs SET persist_attempts=persist_attempts+1,updated_at=? WHERE job_id=?", (p1._now(),job.job_id))
        conn.execute("COMMIT")
    finally:
        conn.close()
    try:
        result = p1.finalize_job(job.job_id, "success" if getattr(job,"_staged_outcome","done") == "done" else "failure", summary=job.summary, error=job.error, transcript=job._transcript,
                 transcript_segments=getattr(job, "_transcript_segments", None),
                 ocr_text=job._ocr_text, url=job.url, post_key=__import__('reel_summarizer').post_key(job.url), elapsed_s=job.elapsed_s, finished_at=job.finished_at, db_path=db_path, permanent=job._permanent, persist_attempts=attempts)
        return {"committed": True, "backoff_s": result.get("backoff_s")}
    except Exception:
        delay = PERSIST_BACKOFF[min(attempts, len(PERSIST_BACKOFF)-1)] if attempts < len(PERSIST_BACKOFF) else None
        return {"committed": False, "backoff_s": delay, "persist_exhausted": delay is None}


def drain_status(db_path):
    conn = sqlite3.connect(db_path)
    try:
        jobs = conn.execute("SELECT status,count(*) FROM jobs WHERE status IN ('queued','processing','retry_wait','finalizing') GROUP BY status").fetchall()
        notices = conn.execute("SELECT count(*) FROM notification_outbox WHERE status='pending'").fetchone()[0]
        failed = [dict(zip(("notification_id","job_id","last_error"), row)) for row in conn.execute("SELECT notification_id,job_id,last_error FROM notification_outbox WHERE status='failed' ORDER BY created_at")]
        return {"active_jobs":dict(jobs),"pending_notifications":notices,"failed_notifications":failed,"drained":not jobs and notices == 0}
    finally:
        conn.close()


def enqueue_notification(job, db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT OR IGNORE INTO notification_outbox(notification_id,job_id,payload,next_attempt_at,created_at) VALUES(?,?,?,?,?)", (f"result:{job.job_id}",job.job_id,json.dumps({"status":job.status,"summary":job.summary,"error":job.error,"elapsed_s":job.elapsed_s,"attempts":job.attempts,"permanent":job._permanent}),p1._now(),p1._now()))
        conn.commit()
    finally:
        conn.close()


def claim_notifications(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM notification_outbox WHERE status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY created_at", (p1._now(),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def notification_sent(notification_id, db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE notification_outbox SET status='sent',sent_at=?,last_error=NULL WHERE notification_id=?", (p1._now(),notification_id)); conn.commit()
    finally:
        conn.close()


def retry_notification(notification_id, db_path):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("UPDATE notification_outbox SET status='pending',attempts=0,next_attempt_at=?,last_error=NULL WHERE notification_id=? AND status='failed'", (p1._now(),notification_id))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def notification_failed(notification_id, attempts, error, permanent, db_path):
    conn = sqlite3.connect(db_path)
    try:
        status = "failed" if permanent or attempts >= len(NOTIFY_BACKOFF) else "pending"
        next_at = (datetime.now(timezone.utc)+timedelta(seconds=NOTIFY_BACKOFF[min(attempts-1,len(NOTIFY_BACKOFF)-1)])).isoformat() if status == "pending" else None
        conn.execute("UPDATE notification_outbox SET status=?,attempts=?,next_attempt_at=?,last_error=? WHERE notification_id=?", (status,attempts,next_at,str(error),notification_id)); conn.commit()
    finally:
        conn.close()
    return status
