"""Gate C: server orchestration against a P1 scratch database.

The worker is not started here — jobs are driven through _submit_job/_run_job/
_recover_jobs directly, with the clock patched so backoffs are deterministic.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import server
import storage
import storage_p1 as p1
from tests.test_storage_p1 import OLD_SCHEMA

DOC = np.array([1.0, 0.0], dtype=np.float32)
T0 = "2026-12-06T00:00:00+00:00"
URL = "https://www.instagram.com/reel/K/"
OK_RESULT = {"media_paths": [], "retries_used": 0, "transcript": "t",
             "ocr_text": "o", "summary": "canonical"}


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "s.db")
        self.csv = str(root / "s.csv")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            conn.execute(
                "CREATE VIRTUAL TABLE summaries_fts USING fts5("
                " job_id UNINDEXED, summary, transcript, ocr_text)")
            conn.commit()
        finally:
            conn.close()
        p1.migrate(self.db, apply=True, telegram_chat_id="42")
        storage.init(self.db, self.csv)
        self.addCleanup(setattr, storage, "_p1_mode", False)
        self._reset_state()
        self.addCleanup(self._reset_state)
        self.notified = []
        self.retries = []
        server.register_completion_callback(self.notified.append)

    def _reset_state(self):
        with server._jobs_lock:
            server._jobs.clear()
            server._pending_retries.clear()
        while not server._job_queue.empty():
            server._job_queue.get_nowait()
            server._job_queue.task_done()
        server._completion_callbacks.clear()
        server._active_job_id = None

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _execute(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _submit(self, url=URL):
        with patch.object(server, "_schedule_retry") as scheduled:
            job = server._submit_job(url)
        self.scheduled = scheduled
        return job

    def _run(self, job, at):
        """One worker pass at a deterministic clock."""
        with patch.object(server, "_now", return_value=at), \
                patch.object(p1, "_now", return_value=at), \
                patch.object(storage, "embed", return_value=DOC), \
                patch.object(server, "_schedule_retry") as scheduled:
            server._run_job(job)
        self.scheduled = scheduled

    def _create_row(self, status="queued", attempts=0, updated_at=T0, job_id="j1"):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO jobs (job_id, user_id, post_key, url, status,"
                " attempts, cycle, created_at, updated_at)"
                " VALUES (?, ?, 'instagram:K', ?, ?, ?, 0, ?, ?)",
                (job_id, p1.OWNER_ID, URL, status, attempts, T0, updated_at))
            conn.commit()
        finally:
            conn.close()


class SubmitTest(_Base):
    def test_the_durable_row_is_written_before_the_queue(self):
        job = self._submit()
        self.assertEqual(self._query("SELECT status, attempts FROM jobs"),
                         [("queued", 0)])
        self.assertEqual(server._job_queue.qsize(), 1)
        self.assertEqual(server._jobs[job.job_id].status, "pending")

    def test_a_second_submit_returns_the_active_job_without_queueing(self):
        first = self._submit()
        second = self._submit()
        self.assertEqual(second.job_id, first.job_id)
        self.assertEqual(server._job_queue.qsize(), 1)
        self.assertEqual(self._query("SELECT COUNT(*) FROM jobs")[0][0], 1)

    def test_nothing_is_queued_when_the_row_cannot_be_written(self):
        with patch.object(p1, "create_job",
                          side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                server._submit_job(URL)
        self.assertEqual(server._job_queue.qsize(), 0)
        self.assertEqual(server._jobs, {})

    def test_legacy_mode_still_submits_without_a_jobs_table(self):
        storage._p1_mode = False
        job = server._submit_job(URL)
        self.assertEqual(server._job_queue.qsize(), 1)
        self.assertEqual(self._query("SELECT COUNT(*) FROM jobs")[0][0], 0)
        self.assertEqual(server._jobs[job.job_id].status, "pending")


class RunJobTest(_Base):
    def test_a_successful_run_settles_and_notifies(self):
        job = self._submit()
        with patch.object(server.pipeline, "process", return_value=OK_RESULT):
            self._run(job, T0)
        self.assertEqual(self._query("SELECT status, attempts FROM jobs"),
                         [("done", 1)])
        self.assertEqual(
            self._query("SELECT status, summary FROM summaries"),
            [("done", "canonical")])
        self.assertEqual(job.status, "done")
        self.assertEqual([j.status for j in self.notified], ["done"])
        self.assertEqual(server._active_job_id, None)

    def test_a_retryable_failure_waits_60s_then_300s(self):
        job = self._submit()
        boom = RuntimeError("download failed")
        with patch.object(server.pipeline, "process", side_effect=boom):
            self._run(job, T0)
            self.assertEqual(self._query("SELECT status, attempts FROM jobs"),
                             [("retry_wait", 1)])
            self.assertEqual(job.status, "pending")
            self.assertEqual(self.scheduled.call_args[0][1], 61)
            self.assertEqual(self.notified, [])

            self._run(job, "2026-12-06T00:01:02+00:00")
            self.assertEqual(self.scheduled.call_args[0][1], 301)

    def test_the_third_failure_is_terminal_and_notifies_once(self):
        job = self._submit()
        boom = RuntimeError("download failed")
        with patch.object(server.pipeline, "process", side_effect=boom):
            self._run(job, T0)
            self._run(job, "2026-12-06T00:01:02+00:00")
            self._run(job, "2026-12-06T00:06:04+00:00")
        self.assertEqual(self._query("SELECT status, attempts FROM jobs"),
                         [("failed", 3)])
        self.assertEqual([j.status for j in self.notified], ["failed"])
        self.scheduled.assert_not_called()

    def test_a_permanent_failure_is_not_retried(self):
        job = self._submit()
        with patch.object(server.pipeline, "process",
                          side_effect=RuntimeError("unsupported URL")), \
                patch.object(server.rs, "is_supported_url", return_value=False):
            self._run(job, T0)
        self.assertEqual(self._query("SELECT status, attempts FROM jobs"),
                         [("failed", 1)])
        self.scheduled.assert_not_called()
        self.assertEqual([j.status for j in self.notified], ["failed"])

    def test_a_failed_archive_write_is_never_reported_as_a_success(self):
        job = self._submit()
        with patch.object(server.pipeline, "process", return_value=OK_RESULT), \
                patch.object(storage, "persist",
                             return_value={"committed": False, "backoff_s": None}):
            self._run(job, T0)
        self.assertEqual(self.notified, [])
        self.assertEqual(job.status, "finalizing")
        self.assertEqual(self._query("SELECT status FROM jobs"),
                         [("finalizing",)])

    def test_a_poller_never_sees_an_uncommitted_result(self):
        job = self._submit()
        seen = []

        def record(job_arg, outcome=None):
            seen.append((job_arg.status, outcome))
            return {"committed": True, "backoff_s": None}

        with patch.object(server.pipeline, "process", return_value=OK_RESULT), \
                patch.object(storage, "persist", side_effect=record):
            self._run(job, T0)
        self.assertEqual(seen, [("processing", "done")])
        self.assertEqual(job.status, "done")

    def test_an_attempt_the_archive_refuses_is_not_run(self):
        job = self._submit()
        self._execute("UPDATE jobs SET status='done', attempts=1")
        with patch.object(server.pipeline, "process") as process:
            self._run(job, T0)
        process.assert_not_called()
        self.assertEqual(self.notified, [])


class RecoveryTest(_Base):
    def test_a_queued_job_is_requeued(self):
        self._create_row("queued")
        with patch.object(server, "_schedule_retry") as scheduled:
            server._recover_jobs()
        scheduled.assert_not_called()
        self.assertEqual(server._job_queue.qsize(), 1)
        self.assertEqual(
            (server._jobs["j1"].url, server._jobs["j1"].status), (URL, "pending"))
        self.assertEqual(self._query("SELECT status FROM jobs"), [("queued",)])

    def test_an_interrupted_attempt_waits_out_its_backoff(self):
        self._create_row("processing", attempts=1, updated_at=T0)
        with patch.object(server, "_schedule_retry") as scheduled:
            server._recover_jobs()
        self.assertEqual(self._query("SELECT status, attempts, error FROM jobs"),
                         [("retry_wait", 1, "interrupted by restart")])
        self.assertEqual(scheduled.call_args[0][0], "j1")
        self.assertEqual(scheduled.call_args[0][1], 61)
        self.assertEqual(server._job_queue.qsize(), 0)

    def test_a_due_retry_is_requeued(self):
        self._create_row("retry_wait", attempts=1,
                         updated_at="2026-12-06T05:00:00+00:00")
        with patch.object(server, "_schedule_retry") as scheduled:
            server._recover_jobs()
        scheduled.assert_not_called()
        self.assertEqual(self._query("SELECT status FROM jobs"), [("queued",)])
        self.assertEqual(server._job_queue.qsize(), 1)

    def test_an_exhausted_attempt_budget_is_failed_not_requeued(self):
        self._create_row("processing", attempts=3, updated_at=T0)
        with patch.object(server, "_schedule_retry") as scheduled:
            server._recover_jobs()
        scheduled.assert_not_called()
        self.assertEqual(self._query("SELECT status FROM jobs"), [("failed",)])
        self.assertEqual(server._job_queue.qsize(), 0)
        self.assertEqual(server._jobs, {})
        self.assertEqual(self._query(
            "SELECT notification_id, status FROM notification_outbox"),
            [("result:j1", "pending")])

    def test_persist_retry_preserves_a_retryable_failure(self):
        job = self._submit()
        job._staged_outcome = "failed"
        with patch.object(storage, "persist", return_value={"committed": True, "backoff_s": 60}), \
                patch.object(server.threading, "Timer") as timer_cls, \
                patch.object(server, "_schedule_retry") as scheduled:
            server._schedule_persist_retry(job.job_id, 0)
            timer_cls.call_args[0][1]()
        self.assertEqual(job.status, "pending")
        self.assertFalse(job._committed)
        scheduled.assert_called_once_with(job.job_id, 61)

    def test_persist_retry_preserves_a_terminal_failure(self):
        job = self._submit()
        job._staged_outcome = "failed"
        with patch.object(storage, "persist", return_value={"committed": True, "backoff_s": None}), \
                patch.object(server.threading, "Timer") as timer_cls:
            server._schedule_persist_retry(job.job_id, 0)
            timer_cls.call_args[0][1]()
        self.assertEqual(job.status, "failed")
        self.assertTrue(job._committed)


class EmbeddingLockTest(_Base):
    def _probe(self):
        """Embedding stub that fails if anyone holds the SQLite write lock."""
        calls = []

        def probe(*_args, **_kwargs):
            conn = sqlite3.connect(self.db, timeout=0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
            finally:
                conn.close()
            calls.append(1)
            return DOC

        return calls, probe

    def test_finalize_embeds_outside_its_transaction(self):
        job = self._submit()
        calls, probe = self._probe()
        with patch.object(server.pipeline, "process", return_value=OK_RESULT), \
                patch.object(p1, "_embed_bytes",
                             side_effect=lambda summary: probe().tobytes()), \
                patch.object(server, "_now", return_value=T0), \
                patch.object(p1, "_now", return_value=T0), \
                patch.object(server, "_schedule_retry"):
            server._run_job(job)
        self.assertEqual(calls, [1])
        self.assertEqual(self._query("SELECT status FROM jobs"), [("done",)])

    def test_backfill_embeds_outside_the_lock(self):
        calls, probe = self._probe()
        self._execute(
            "INSERT INTO summaries (job_id, url, status, summary, owner_id)"
            " VALUES ('old', ?, 'done', 'an archived summary', ?)",
            (URL, p1.OWNER_ID))
        with patch.object(storage, "embed", side_effect=probe):
            done = storage.backfill_embeddings()
        self.assertEqual((done, calls), (1, [1]))
