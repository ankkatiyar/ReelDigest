"""Baseline safety checks for storage.py as it behaves today.

P0 only: these pin existing behaviour (schema, init, persist, CSV, recent)
so the P1 migration has an explicit before-state. Nothing here exercises
ownership, tokens or the jobs table - those arrive with P1/P1b/P2.
"""
import csv
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import storage

DOC = np.array([1.0, 0.0], dtype=np.float32)


def _job(job_id, summary, chat_id=1, url=None, status="done"):
    return types.SimpleNamespace(
        job_id=job_id,
        url=url or f"https://www.instagram.com/reel/{job_id}/",
        status=status,
        summary=summary,
        error=None if status == "done" else "boom",
        elapsed_s=1.0,
        retries_used=0,
        created_at="2026-01-01T00:00:00",
        started_at="2026-01-01T00:00:01",
        finished_at="2026-01-01T00:00:02",
        _transcript="t",
        _ocr_text="o",
        _chat_id=chat_id,
    )


class StorageBaseline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "t.db")
        self.csv = str(root / "t.csv")

    def _init(self):
        previous = storage._db_path
        with patch.object(storage, "embed", return_value=DOC):
            storage.init(self.db, self.csv)
        # init() moves storage._db_path; restore it so later connects in this
        # file go to the temp DB, not whatever the previous test pointed at.
        self.addCleanup(setattr, storage, "_db_path", previous)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _table_info(self, name):
        return [r[1] for r in self._query(f"PRAGMA table_info({name})")]

    def test_query_helper_targets_the_temp_db(self):
        self._init()
        self.assertEqual(self._query("PRAGMA database_list")[0][2], self.db)

    def test_schema_and_indexes_are_as_expected_before_p1(self):
        self._init()
        self.assertEqual(
            self._table_info("summaries"),
            [
                "job_id", "url", "status", "summary", "transcript", "ocr_text",
                "error", "elapsed_s", "retries_used", "created_at", "started_at",
                "finished_at", "chat_id", "embedding", "post_key",
                "transcript_segments",
            ],
        )
        tables = {r[0] for r in self._query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {r[1] for r in self._query("PRAGMA index_list(summaries)")}
        self.assertIn("summaries", tables)
        self.assertIn("summaries_fts", tables)
        self.assertIn("idx_summaries_post_key", indexes)

    def test_init_twice_leaves_schema_and_rows_unchanged(self):
        self._init()
        with patch.object(storage, "embed", return_value=DOC):
            storage.persist(_job("aaa", "first"))
        def snapshot():
            schema = sorted(self._query(
                "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'summaries_fts_%'"
            ))
            rows = self._query("SELECT COUNT(*) FROM summaries")[0][0]
            fts = self._query("SELECT COUNT(*) FROM summaries_fts")[0][0]
            return schema, rows, fts
        before = snapshot()
        self._init()
        self.assertEqual(snapshot(), before)

    def test_init_on_old_schema_adds_missing_columns_and_backfills_post_key(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                CREATE TABLE summaries (
                    job_id TEXT PRIMARY KEY, url TEXT, status TEXT, summary TEXT,
                    transcript TEXT, ocr_text TEXT, error TEXT, elapsed_s REAL,
                    retries_used INTEGER, created_at TEXT, started_at TEXT,
                    finished_at TEXT
                )
                """
            )
            conn.execute("INSERT INTO summaries VALUES "
                         "('old', 'https://www.instagram.com/reel/OLDCODE/?x=1', 'done',"
                         " 'a summary', '', '', NULL, 1.0, 0,"
                         " '2026-01-01T00:00:00', '2026-01-01T00:00:01', '2026-01-01T00:00:02')")
            conn.commit()
        finally:
            conn.close()
        self._init()
        cols = self._table_info("summaries")
        for col in ("chat_id", "embedding", "post_key"):
            self.assertIn(col, cols)
        hit = storage.find_done(1, "https://www.instagram.com/reel/OLDCODE/?xtok=abc")
        self.assertEqual(hit["summary"], "a summary")
        self.assertEqual(self._query("SELECT post_key FROM summaries")[0][0], "instagram:OLDCODE")
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries_fts")[0][0], 1)

    def test_persist_writes_summary_fts_and_csv_row(self):
        self._init()
        with patch.object(storage, "embed", return_value=None):
            storage.persist(_job("abc", "a video about web scraping"))
        self.assertEqual(self._query("SELECT status FROM summaries")[0][0], "done")
        self.assertEqual(self._query("SELECT summary FROM summaries_fts")[0][0],
                         "a video about web scraping")
        with open(self.csv, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], list(storage._CSV_COLUMNS))
        self.assertIn("a video about web scraping", rows[1])

    def test_persist_repersisting_a_job_does_not_duplicate_fts_rows(self):
        self._init()
        with patch.object(storage, "embed", return_value=None):
            storage.persist(_job("abc", "first summary"))
            storage.persist(_job("abc", "second summary"))
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries")[0][0], 1)
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries_fts")[0][0], 1)
        self.assertEqual(self._query("SELECT summary FROM summaries_fts")[0][0], "second summary")

    def test_failed_status_is_stored_but_not_searchable(self):
        self._init()
        with patch.object(storage, "embed", return_value=None):
            storage.persist(_job("bad", "", status="failed"))
            results = storage.search(1, "boom")
        row = self._query("SELECT status, error FROM summaries")[0]
        self.assertEqual(row, ("failed", "boom"))
        self.assertEqual(results, [])

    def test_persist_is_a_noop_without_init(self):
        previous = storage._db_path
        storage._db_path = ""
        self.addCleanup(setattr, storage, "_db_path", previous)
        storage.persist(_job("abc", "ignored"))
        self.assertFalse(Path(self.db).exists())

    def test_recent_returns_only_this_chats_done_rows_newest_first(self):
        self._init()
        with patch.object(storage, "embed", return_value=None):
            first = _job("aaa", "one")
            second = _job("bbb", "two")
            second.finished_at = "2026-01-02T00:00:00"
            storage.persist(first)
            storage.persist(second)
            storage.persist(_job("ccc", "other chat", chat_id=2))
            storage.persist(_job("ddd", "", status="failed"))
        rows = storage.recent(1, limit=10)
        self.assertEqual([r["summary"] for r in rows], ["two", "one"])


if __name__ == "__main__":
    unittest.main()
