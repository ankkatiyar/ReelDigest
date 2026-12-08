"""Gate E: owner-scoped summary retrieval on a two-owner P1 scratch DB."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import storage
import storage_p1 as p1
from tests.test_storage_p1 import OLD_SCHEMA

DOC = np.array([1.0, 0.0], dtype=np.float32)
T0 = "2026-12-06T00:00:00+00:00"


class OwnerIsolationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "owners.db")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            conn.execute("CREATE VIRTUAL TABLE summaries_fts USING fts5(job_id UNINDEXED,summary,transcript,ocr_text)")
            conn.commit()
        finally:
            conn.close()
        p1.migrate(self.db, apply=True, telegram_chat_id="42")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("INSERT INTO users (id, created_at) VALUES ('owner_b', ?)", (T0,))
            conn.execute("INSERT INTO user_identities (provider, external_id, user_id, created_at) VALUES ('telegram', '99', 'owner_b', ?)", (T0,))
            conn.commit()
        finally:
            conn.close()
        storage.init(self.db, str(root / "owners.csv"))
        self.addCleanup(setattr, storage, "_p1_mode", False)

    def _summary(self, job_id, owner, post, text, finished):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO summaries (job_id, url, status, summary, owner_id, post_key, finished_at, embedding, chat_id)"
                " VALUES (?, ?, 'done', ?, ?, ?, ?, ?, ?)",
                (job_id, f"https://www.instagram.com/reel/{post}/", text, owner, f"instagram:{post}", finished, DOC.tobytes(), 42 if owner == p1.OWNER_ID else 99))
            conn.execute("INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text) VALUES (?, ?, '', '')", (job_id, text))
            conn.commit()
        finally:
            conn.close()

    def test_recent_and_history_are_owner_scoped(self):
        self._summary("a1", p1.OWNER_ID, "AAA", "alpha trading tools", T0)
        self._summary("b1", "owner_b", "BBB", "beta cooking ideas", "2026-12-06T00:01:00+00:00")
        self.assertEqual([r["summary"] for r in storage.recent(42)], ["alpha trading tools"])
        self.assertEqual([r["summary"] for r in storage.recent(99)], ["beta cooking ideas"])

    def test_same_post_key_is_owner_scoped_for_find_done(self):
        self._summary("a1", p1.OWNER_ID, "SAME", "alpha version", T0)
        self._summary("b1", "owner_b", "SAME", "beta version", T0)
        self.assertEqual(storage.find_done(42, "https://www.instagram.com/reel/SAME/")["summary"], "alpha version")
        self.assertEqual(storage.find_done(99, "https://www.instagram.com/reel/SAME/")["summary"], "beta version")

    def test_search_filters_owner_in_sql_and_fts(self):
        self._summary("a1", p1.OWNER_ID, "AAA", "shared keyword alpha trading", T0)
        self._summary("b1", "owner_b", "BBB", "shared keyword beta cooking", T0)
        with patch.object(storage, "embed", return_value=DOC):
            self.assertEqual([r["summary"] for r in storage.search(42, "shared keyword")], ["shared keyword alpha trading"])
            self.assertEqual([r["summary"] for r in storage.search(99, "shared keyword")], ["shared keyword beta cooking"])

    def test_unmapped_identity_fails_closed(self):
        self._summary("a1", p1.OWNER_ID, "AAA", "secret alpha", T0)
        self.assertEqual(storage.recent(12345), [])
        self.assertIsNone(storage.find_done(12345, "https://www.instagram.com/reel/AAA/"))
        with patch.object(storage, "embed", return_value=DOC):
            self.assertEqual(storage.search(12345, "secret"), [])

    def test_both_owners_can_have_same_post_key(self):
        self._summary("a1", p1.OWNER_ID, "SAME", "alpha", T0)
        self._summary("b1", "owner_b", "SAME", "beta", T0)
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries WHERE post_key='instagram:SAME'")[0][0], 2)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()


class LegacyIsolationTest(unittest.TestCase):
    def test_legacy_chat_id_behavior_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "legacy.db")
            csv = str(Path(d) / "legacy.csv")
            storage.init(db, csv)
            self.addCleanup(setattr, storage, "_p1_mode", False)
            conn = sqlite3.connect(db)
            try:
                conn.execute("INSERT INTO summaries (job_id, url, status, summary, chat_id, post_key, finished_at) VALUES ('a', 'u', 'done', 'legacy alpha', 42, 'k', 't')")
                conn.execute("INSERT INTO summaries_fts (job_id, summary, transcript, ocr_text) VALUES ('a', 'legacy alpha', '', '')")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(len(storage.recent(42)), 1)
            self.assertEqual(len(storage.recent(99)), 0)
            with patch.object(storage, "embed", return_value=DOC):
                self.assertEqual(len(storage.search(42, "legacy")), 1)
                self.assertEqual(storage.search(99, "legacy"), [])
