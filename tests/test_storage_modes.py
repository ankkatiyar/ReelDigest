"""storage.persist on a legacy vs a P1 database.

Legacy (no jobs table): persist() keeps its own INSERT and never raises.
P1 (jobs table present): persist() settles the job row through
storage_p1.finalize_job(), so jobs / job_attempts / summaries stay in step and
a failure is parked for retry instead of being archived as terminal.
"""
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import storage
import storage_p1 as p1
from tests.test_storage_p1 import OLD_SCHEMA

DOC = np.array([1.0, 0.0], dtype=np.float32)
T0 = "2026-12-06T00:00:00+00:00"


def _job(job_id="j1", status="done", summary="canonical", error=None):
    return types.SimpleNamespace(
        job_id=job_id,
        url="https://www.instagram.com/reel/K/",
        status=status,
        summary=summary,
        error=error,
        elapsed_s=1.0,
        retries_used=0,
        created_at=T0,
        started_at=T0,
        finished_at="2026-12-06T00:01:00+00:00",
        _transcript="t",
        _ocr_text="o",
        _chat_id=42,
    )


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "t.db")
        self.csv = str(root / "t.csv")

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _csv_rows(self):
        return Path(self.csv).read_text(encoding="utf-8").strip().splitlines()


class LegacyModeTest(_Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, storage, "_p1_mode", False)
        with patch.object(storage, "embed", return_value=DOC):
            storage.init(self.db, self.csv)

    def test_legacy_database_stays_in_legacy_mode(self):
        self.assertFalse(storage._p1_mode)
        self.assertEqual(
            self._query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"),
            [])

    def test_persist_writes_summary_and_csv(self):
        job = _job()
        job._transcript_segments = [{"text": "t", "start": 0.0, "end": 1.0}]
        with patch.object(storage, "embed", return_value=DOC):
            storage.persist(job)
        self.assertEqual(
            self._query("SELECT job_id, status, summary, chat_id FROM summaries"),
            [("j1", "done", "canonical", 42)])
        self.assertIn('"start": 0.0',
                      self._query("SELECT transcript_segments FROM summaries")[0][0])
        self.assertEqual(self._query("SELECT summary FROM summaries_fts"),
                         [("canonical",)])
        self.assertEqual(len(self._csv_rows()), 2)


class P1ModeTest(_Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, storage, "_p1_mode", False)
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

    def _queue(self, job_id="j1"):
        with patch.object(p1, "_now", return_value=T0):
            p1.create_job(job_id, p1.OWNER_ID, "instagram:K",
                          "https://www.instagram.com/reel/K/", db_path=self.db)
            p1.begin_attempt(job_id, db_path=self.db)

    def test_p1_database_is_detected_and_keeps_its_indexes(self):
        self.assertTrue(storage._p1_mode)
        names = {r[1] for r in self._query("PRAGMA index_list(jobs)")}
        self.assertLessEqual({"idx_jobs_active", "idx_jobs_done"}, names)

    def test_persist_settles_the_job_row(self):
        self._queue()
        job = _job()
        job._transcript_segments = [{"text": "t", "start": 0.0, "end": 1.0}]
        with patch.object(storage, "embed", return_value=DOC):
            settled = storage.persist(job)
        self.assertEqual(settled, {"committed": True, "backoff_s": None})
        self.assertIn('"end": 1.0',
                      self._query("SELECT transcript_segments FROM summaries")[0][0])
        self.assertEqual(
            self._query("SELECT status, summary_id, finished_at FROM jobs"),
            [("done", "j1", "2026-12-06T00:01:00+00:00")])
        self.assertEqual(
            self._query("SELECT job_id, status, summary, owner_id FROM summaries"),
            [("j1", "done", "canonical", p1.OWNER_ID)])
        self.assertEqual(
            self._query("SELECT cycle, attempt, status FROM job_attempts"),
            [(0, 1, "done")])
        self.assertEqual(self._query("SELECT summary FROM summaries_fts"),
                         [("canonical",)])
        self.assertEqual(len(self._csv_rows()), 2)

    def test_persist_parks_a_failure_for_retry(self):
        self._queue()
        with patch.object(storage, "embed", return_value=DOC):
            storage.persist(_job(status="failed", summary=None, error="boom"))
        self.assertEqual(
            self._query("SELECT status, error FROM jobs"), [("retry_wait", "boom")])
        self.assertEqual(
            self._query("SELECT status, error FROM summaries"), [("failed", "boom")])
        self.assertEqual(len(self._csv_rows()), 2)

    def test_a_failed_finalize_is_reported_as_uncommitted(self):
        self._queue()
        with patch.object(p1, "finalize_job",
                          side_effect=sqlite3.OperationalError("disk I/O error")), \
                patch.object(storage, "embed", return_value=DOC):
            settled = storage.persist(_job())
        self.assertEqual(settled, {"committed": False, "backoff_s": None})

    def test_persist_never_raises_when_the_job_row_is_missing(self):
        with patch.object(storage, "embed", return_value=DOC):
            storage.persist(_job("ghost"))
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries")[0][0], 0)
        self.assertEqual(self._query("SELECT COUNT(*) FROM jobs")[0][0], 0)
        self.assertEqual(len(self._csv_rows()), 2)
