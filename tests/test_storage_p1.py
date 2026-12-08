"""P1 migration + finalization tests, run only against temp copies.

Covers storage_p1.migrate (ownership backfill, table rebuild, dedupe, indexes,
idempotency, atomic failure, pre-migration backup, live target guard),
rollback(), and finalize_job/start_retry (new completion, competing completion
loses, failed retry updates in place).
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

import storage_p1 as p1

DOC = np.array([1.0, 0.0], dtype=np.float32)

OLD_SCHEMA = """
CREATE TABLE summaries (
    job_id TEXT PRIMARY KEY, url TEXT, status TEXT, summary TEXT,
    transcript TEXT, ocr_text TEXT, error TEXT, elapsed_s REAL,
    retries_used INTEGER, created_at TEXT, started_at TEXT, finished_at TEXT
)
"""


def _row(job_id, post_key, status, finished, summary="s", chat_id=42,
         transcript="t", ocr_text="o"):
    url = f"https://www.instagram.com/reel/{post_key}/"
    return {
        "job_id": job_id, "url": url, "status": status, "summary": summary,
        "transcript": transcript, "ocr_text": ocr_text,
        "error": None if status == "done" else "boom", "elapsed_s": 1.0,
        "retries_used": 0, "created_at": finished, "started_at": finished,
        "finished_at": finished, "chat_id": chat_id,
        "embedding": DOC.tobytes() if status == "done" else None,
        "post_key": post_key,
    }


class MigrateBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "m.db")
        self.backup = str(root / "pre.db")

    def _old_db(self, rows):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            for column, decl in (("chat_id", "INTEGER"), ("embedding", "BLOB"),
                                 ("post_key", "TEXT")):
                conn.execute(f"ALTER TABLE summaries ADD COLUMN {column} {decl}")
            names = list(rows[0])
            conn.executemany(
                f"INSERT INTO summaries ({', '.join(names)})"
                f" VALUES ({', '.join('?' * len(names))})",
                [tuple(r[n] for n in names) for r in rows])
            conn.execute("CREATE INDEX idx_summaries_post_key ON summaries (post_key)")
            conn.execute(
                "CREATE VIRTUAL TABLE summaries_fts USING fts5("
                " job_id UNINDEXED, summary, transcript, ocr_text)")
            conn.executemany(
                "INSERT INTO summaries_fts VALUES (?, ?, ?, ?)",
                [(r["job_id"], r["summary"], r["transcript"], r["ocr_text"])
                 for r in rows if r["status"] == "done"])
            conn.commit()
        finally:
            conn.close()

    def _snapshot(self):
        conn = sqlite3.connect(self.db)
        try:
            schema = sorted(conn.execute(
                "SELECT type, name, sql FROM sqlite_master"
                " WHERE sql IS NOT NULL ORDER BY name").fetchall())
            rows = conn.execute(
                "SELECT * FROM summaries ORDER BY job_id").fetchall()
            fts = conn.execute(
                "SELECT job_id, summary FROM summaries_fts ORDER BY job_id").fetchall()
            return schema, rows, fts
        finally:
            conn.close()

    def _snapshot_of(self, path):
        conn = sqlite3.connect(path)
        try:
            return sorted(conn.execute(
                "SELECT type, name, sql FROM sqlite_master"
                " WHERE sql IS NOT NULL ORDER BY name").fetchall()), conn.execute(
                "SELECT * FROM summaries ORDER BY job_id").fetchall()
        finally:
            conn.close()

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def test_rebuild_preserves_everything_and_adds_ownership(self):
        rows = [
            _row("a", "instagram:A", "done", "2026-01-02T00:00:00"),
            _row("b", "instagram:B", "failed", "2026-01-03T00:00:00"),
            _row("c", "instagram:C", "done", "2026-01-04T00:00:00", chat_id=None),
        ]
        self._old_db(rows)
        old_cols = {r[1] for r in self._query("PRAGMA table_info(summaries)")}
        report = p1.migrate(self.db, apply=False)
        self.assertEqual(report["before"]["rows"], 3)
        self.assertEqual(report["before"]["done"], 2)
        self.assertEqual(len(old_cols), 15)

        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            report = p1.migrate(self.db, apply=True)
        self.assertTrue(report["applied"])

        cols = {r[1] for r in self._query("PRAGMA table_info(summaries)")}
        self.assertEqual(cols, old_cols | {"owner_id", "kept_job_id"})
        notnull = {r[1]: r[3] for r in self._query("PRAGMA table_info(summaries)")}
        self.assertEqual(notnull["owner_id"], 1)
        self.assertEqual(self._query(
            "SELECT COUNT(*) FROM summaries WHERE owner_id != ?", (p1.OWNER_ID,))[0][0], 0)
        self.assertEqual(self._query(
            "SELECT provider, external_id, user_id FROM user_identities"),
            [("telegram", "42", p1.OWNER_ID)])
        after = report["after"]
        self.assertEqual((after["rows"], after["done"], after["failed"]), (3, 2, 1))
        self.assertEqual(after["embeddings"], 2)
        self.assertEqual(after["fts"], 2)
        self.assertEqual((after["fts_orphans"], after["fts_missing"]), (0, 0))
        self.assertEqual(after["integrity"], "ok")
        self.assertIn("idx_summaries_owner_post_done", after["indexes"])
        self.assertIn("idx_jobs_active", after["indexes"])
        self.assertIn("idx_jobs_done", after["indexes"])
        emb = self._query("SELECT length(embedding) FROM summaries WHERE job_id='a'")[0][0]
        self.assertEqual(emb, len(DOC.tobytes()))

    def test_duplicates_resolve_done_beats_failed_latest_done_wins(self):
        rows = [
            _row("f1", "instagram:D", "failed", "2026-01-09T00:00:00", summary=""),
            _row("d1", "instagram:D", "done", "2026-01-05T00:00:00", summary="first"),
            _row("d2", "instagram:D", "done", "2026-01-07T00:00:00", summary="second"),
            _row("x1", "instagram:E", "failed", "2026-01-02T00:00:00", summary=""),
            _row("x2", "instagram:E", "failed", "2026-01-03T00:00:00", summary=""),
        ]
        self._old_db(rows)
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            report = p1.migrate(self.db, apply=True)
        self.assertEqual(report["keep"], {"instagram:D": "d2", "instagram:E": "x2"})
        self.assertEqual(sorted(report["delete"]["instagram:D"]), ["d1", "f1"])
        self.assertEqual(self._query("SELECT job_id FROM summaries ORDER BY job_id"),
                         [("d2",), ("x2",)])
        self.assertEqual(self._query(
            "SELECT COUNT(*) FROM summaries_fts")[0][0], 1)

    def test_tie_on_finished_at_is_deterministic(self):
        rows = [
            _row("m", "instagram:T", "done", "2026-01-05T00:00:00"),
            _row("n", "instagram:T", "done", "2026-01-05T00:00:00"),
        ]
        self._old_db(rows)
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            report = p1.migrate(self.db, apply=True)
        self.assertEqual(report["keep"], {"instagram:T": "n"})

    def test_second_run_changes_nothing(self):
        self._old_db([
            _row("d1", "instagram:D", "done", "2026-01-05T00:00:00"),
            _row("d2", "instagram:D", "done", "2026-01-07T00:00:00"),
            _row("b", "instagram:B", "failed", "2026-01-03T00:00:00"),
        ])
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            p1.migrate(self.db, apply=True)
        first = self._snapshot()
        with patch.object(p1, "_now", return_value="2027-01-01T00:00:00+00:00"):
            report = p1.migrate(self.db, apply=True)
        self.assertTrue(report["already_migrated"])
        self.assertFalse(report["applied"])
        self.assertEqual(self._snapshot(), first)

    def test_failed_rebuild_rolls_back_completely(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch.object(p1, "_rebuild_fts", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                p1.migrate(self.db, apply=True)
        self.assertEqual(self._snapshot(), before)

    def test_apply_creates_a_verified_backup_matching_the_old_database(self):
        self._old_db([
            _row("a", "instagram:A", "done", "2026-01-02T00:00:00"),
            _row("b", "instagram:B", "failed", "2026-01-03T00:00:00"),
        ])
        pre = self._snapshot_of(self.db)
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            report = p1.migrate(self.db, apply=True)
        self.assertTrue(report["applied"])
        backup = report["backup_path"]
        self.assertTrue(backup.startswith(self.db + ".pre-p1-"))
        self.assertNotEqual(backup, self.db)
        self.assertEqual(self._snapshot_of(backup), pre)
        self.assertFalse(p1._is_p1_db(backup))
        self.assertNotEqual(self._snapshot_of(self.db), pre)

    def test_backup_is_kept_when_the_migration_fails(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch.object(p1, "_rebuild_fts", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                p1.migrate(self.db, apply=True)
        backups = list(Path(self._tmp.name).glob("m.db.pre-p1-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(self._snapshot_of(backups[0]), before[:2])
        self.assertEqual(self._snapshot(), before)

    def test_backup_failure_aborts_without_modifying_the_target(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch.object(p1, "_rebuild_fts", side_effect=AssertionError("must not run")):
            with patch.object(p1, "_backup_path", return_value=self._tmp.name):
                with self.assertRaises(sqlite3.OperationalError):
                    p1.migrate(self.db, apply=True)
        self.assertEqual(sorted(p.name for p in Path(self._tmp.name).iterdir()),
                         ["m.db"])
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(p1._is_p1_db(self.db))

    def test_backup_failing_verification_aborts_without_modifying_the_target(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        corrupt = str(Path(self._tmp.name) / "corrupt-copy.db")
        real_connect = p1.sqlite3.connect

        def fake_connect(path, **kwargs):
            if kwargs:
                return real_connect(path, **kwargs)
            conn = real_connect(path)

            class Src:
                def backup(self, dst):
                    Path(corrupt).write_bytes(b"not a database")

                def __getattr__(self, name):
                    return getattr(conn, name)

            return Src() if path == self.db else conn

        with patch.object(p1.sqlite3, "connect", side_effect=fake_connect) as connect:
            with patch.object(p1, "_backup_path", return_value=corrupt):
                with self.assertRaises(RuntimeError) as raised:
                    p1.migrate(self.db, apply=True)
        self.assertEqual(connect.call_args_list[-1].args, (corrupt,))
        self.assertIn("integrity_check", str(raised.exception))
        self.assertEqual(self._snapshot(), before)
        self.assertFalse(p1._is_p1_db(self.db))

    def test_live_target_is_refused_without_allow_live(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch("storage._db_path", self.db):
            with patch.object(p1, "_pre_migration_backup") as backup:
                with self.assertRaises(RuntimeError) as raised:
                    p1.migrate(self.db, apply=True)
        message = str(raised.exception)
        self.assertIn("--allow-live", message)
        self.assertIn("live database", message)
        backup.assert_not_called()
        self.assertEqual(self._snapshot(), before)

    def test_live_target_is_migrated_with_allow_live(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        with patch("storage._db_path", self.db):
            with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
                report = p1.migrate(self.db, apply=True, allow_live=True)
        self.assertTrue(report["applied"])
        self.assertTrue(p1._is_p1_db(self.db))
        self.assertTrue(os.path.exists(report["backup_path"]))

    def test_a_scratch_copy_named_like_the_live_db_is_not_blocked(self):
        live = Path(self._tmp.name) / "live" / "reeldigest.db"
        live.parent.mkdir()
        copy = str(Path(self._tmp.name) / "reeldigest.db")
        self.db = copy
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        with patch("storage._db_path", str(live)):
            with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
                report = p1.migrate(copy, apply=True)
        self.assertTrue(report["applied"])
        self.assertTrue(p1._is_p1_db(copy))

    def test_dry_run_needs_no_allow_live_and_changes_nothing(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch("storage._db_path", self.db):
            report = p1.migrate(self.db, apply=False)
        self.assertFalse(report["applied"])
        self.assertNotIn("backup_path", report)
        self.assertEqual(self._snapshot(), before)

    def test_bare_cli_refuses_the_repository_default_live_db(self):
        target = Path(p1.__file__).resolve().parent / "reeldigest.db"
        with patch("storage._db_path", ""):
            with self.assertRaises(RuntimeError) as raised:
                p1._check_live_target(str(target))
        self.assertIn("--allow-live", str(raised.exception))
        self.assertIn(repr(str(target.resolve())), str(raised.exception))

    def test_uninitialised_storage_falls_back_to_the_repo_default(self):
        expected = (Path(p1.__file__).resolve().parent / "reeldigest.db").resolve()
        with patch("storage._db_path", ""), patch.dict(
                os.environ, {"SUMMARY_DB": "reeldigest.db"}):
            self.assertEqual(p1._configured_live_db().resolve(), expected)

    def test_summary_db_env_override_is_the_protected_path(self):
        with patch("storage._db_path", ""), patch.dict(
                os.environ, {"SUMMARY_DB": "other.db"}):
            self.assertEqual(p1._configured_live_db().resolve(),
                             (Path(p1.__file__).resolve().parent / "other.db").resolve())

    def test_same_named_scratch_copy_passes_the_bare_cli_guard(self):
        live = Path(p1.__file__).resolve().parent / "reeldigest.db"
        self.db = str(Path(self._tmp.name) / "reeldigest.db")
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        with patch("storage._db_path", ""), patch.object(
                p1, "_configured_live_db", return_value=live):
            with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
                self.assertEqual(p1.main([self.db, "--apply"]), 0)
        self.assertTrue(p1._is_p1_db(self.db))

    def test_bare_cli_allow_live_override_permits_the_live_path(self):
        live = Path(p1.__file__).resolve().parent / "reeldigest.db"
        with patch("storage._db_path", ""):
            self.assertIsNone(p1._check_live_target(str(live), allow_live=True))

    def test_cli_refuses_the_live_target_and_accepts_allow_live(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        before = self._snapshot()
        with patch("storage._db_path", self.db):
            with self.assertRaises(RuntimeError):
                p1.main([self.db, "--apply"])
            self.assertEqual(self._snapshot(), before)
            with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
                self.assertEqual(p1.main([self.db, "--apply", "--allow-live"]), 0)
        self.assertTrue(p1._is_p1_db(self.db))

    def test_owner_id_is_mandatory_after_migration(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            p1.migrate(self.db, apply=True)
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO summaries (job_id, status, owner_id) VALUES ('z','done',NULL)")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO summaries (job_id, status, post_key, owner_id)"
                    " VALUES ('z','done','instagram:A',?)", (p1.OWNER_ID,))
        finally:
            conn.close()

    def test_rollback_restores_pre_migration_database(self):
        self._old_db([
            _row("d1", "instagram:D", "done", "2026-01-05T00:00:00"),
            _row("d2", "instagram:D", "done", "2026-01-07T00:00:00"),
        ])
        import shutil
        shutil.copyfile(self.db, self.backup)
        pre = self._snapshot()
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            p1.migrate(self.db, apply=True)
        self.assertNotEqual(self._snapshot(), pre)

        result = p1.rollback(self.db, self.backup)
        self.assertEqual(result["rows"], 2)
        self.assertFalse(result["has_owner_id"])
        self.assertFalse(result["has_jobs_table"])
        self.assertEqual(result["integrity"], "ok")
        self.assertEqual(self._snapshot(), pre)
        self.assertEqual(self._query(
            "SELECT COUNT(*) FROM summaries_fts WHERE summaries_fts MATCH 's'")[0][0], 2)

    def test_rollback_refuses_a_p1_backup(self):
        self._old_db([_row("a", "instagram:A", "done", "2026-01-02T00:00:00")])
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            p1.migrate(self.db, apply=True)
        with self.assertRaises(RuntimeError):
            p1.rollback(self.db, self.db)


class Finalize(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "f.db")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            conn.execute(
                "CREATE VIRTUAL TABLE summaries_fts USING fts5("
                " job_id UNINDEXED, summary, transcript, ocr_text)")
            conn.commit()
        finally:
            conn.close()
        with patch.object(p1, "_now", return_value="2026-12-06T00:00:00+00:00"):
            p1.migrate(self.db, apply=True, telegram_chat_id="42")
        self._job("j1", "instagram:K")

    def _job(self, job_id, post_key, user=p1.OWNER_ID):
        p1.create_job(job_id, user, post_key, f"https://www.instagram.com/reel/{post_key}/",
                      db_path=self.db)
        p1.begin_attempt(job_id, db_path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE jobs SET started_at = '2026-12-06T00:00:01'"
                         " WHERE job_id = ?", (job_id,))
            conn.commit()
        finally:
            conn.close()

    def _finalize(self, job_id, outcome, **kw):
        with patch.object(p1, "_embed_bytes", return_value=DOC.tobytes()):
            return p1.finalize_job(job_id, outcome, db_path=self.db, **kw)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def test_retry_after_failure_updates_the_same_row(self):
        self._finalize("j1", "failure", error="ollama down")
        self.assertEqual(self._query("SELECT status FROM summaries WHERE job_id='j1'"),
                         [("failed",)])
        self.assertEqual(self._query("SELECT COUNT(*) FROM summaries_fts")[0][0], 0)
        with patch.object(p1, "_now", return_value="2026-12-06T01:00:00+00:00"):
            started = p1.start_retry("j1", db_path=self.db)
        self.assertEqual(started, {"job_id": "j1", "cycle": 1, "status": "queued"})
        p1.begin_attempt("j1", db_path=self.db)
        result = self._finalize("j1", "success", summary="recovered",
                                transcript="t", ocr_text="o")
        self.assertEqual(result["result"], "done")
        rows = self._query("SELECT job_id, status, summary, owner_id FROM summaries")
        self.assertEqual(rows, [("j1", "done", "recovered", p1.OWNER_ID)])
        self.assertEqual(self._query(
            "SELECT summary FROM summaries_fts")[0][0], "recovered")
        self.assertEqual(self._query(
            "SELECT cycle, attempt, status, error FROM job_attempts"
            " ORDER BY cycle, attempt"),
            [(0, 1, "failed", "ollama down"), (1, 1, "done", None)])
        self.assertEqual(self._query("SELECT cycle, status FROM jobs"),
                         [(1, "done")])

    def test_competing_completion_loses_and_cannot_replace_the_result(self):
        self._finalize("j1", "success", summary="canonical", transcript="t",
                       ocr_text="o")
        self._job("j2", "instagram:K")
        result = self._finalize("j2", "success", summary="late rival")
        self.assertEqual(result, {"job_id": "j2", "result": "superseded",
                                  "kept_job_id": "j1"})
        self.assertEqual(self._query(
            "SELECT job_id, status, summary, kept_job_id FROM summaries"
            " ORDER BY job_id"),
            [("j1", "done", "canonical", None), ("j2", "superseded", "late rival", "j1")])
        self.assertEqual(self._query("SELECT summary FROM summaries_fts"), [("canonical",)])
        self.assertEqual(self._query(
            "SELECT job_id, status, summary_id, kept_job_id FROM jobs ORDER BY job_id"),
            [("j1", "done", "j1", None), ("j2", "superseded", None, "j1")])

    def test_success_without_result_is_rejected(self):
        with self.assertRaises(ValueError):
            self._finalize("j1", "success", summary="   ")
        self.assertEqual(self._query("SELECT status FROM jobs"), [("processing",)])

    def test_finalize_is_idempotent(self):
        self._finalize("j1", "success", summary="canonical")
        again = self._finalize("j1", "success", summary="overwrite attempt")
        self.assertEqual(again["result"], "already_settled")
        self.assertEqual(self._query("SELECT summary FROM summaries"), [("canonical",)])
        self.assertEqual(self._query("SELECT COUNT(*) FROM job_attempts")[0][0], 1)

    def test_every_done_summary_is_retrievable(self):
        self._finalize("j1", "success", summary="canonical", transcript="t", ocr_text="o")
        rows = self._query(
            "SELECT s.job_id FROM summaries s WHERE s.status='done'"
            " AND (s.summary IS NULL OR s.summary=''"
            "      OR s.job_id NOT IN (SELECT job_id FROM summaries_fts))")
        self.assertEqual(rows, [])
        self.assertEqual(self._query("PRAGMA foreign_key_check"), [])


class Lifecycle(unittest.TestCase):
    """create_job / begin_attempt / recover_interrupted against a P1 temp DB."""

    T0 = "2026-12-06T00:00:00+00:00"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "l.db")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            conn.execute(
                "CREATE VIRTUAL TABLE summaries_fts USING fts5("
                " job_id UNINDEXED, summary, transcript, ocr_text)")
            conn.commit()
        finally:
            conn.close()
        with patch.object(p1, "_now", return_value=self.T0):
            p1.migrate(self.db, apply=True, telegram_chat_id="42")

    def _create(self, job_id="j1", post_key="instagram:K", user=p1.OWNER_ID,
                at=T0):
        with patch.object(p1, "_now", return_value=at):
            return p1.create_job(job_id, user, post_key,
                                 f"https://www.instagram.com/reel/{post_key}/",
                                 db_path=self.db)

    def _begin(self, job_id="j1", at=T0):
        with patch.object(p1, "_now", return_value=at):
            return p1.begin_attempt(job_id, db_path=self.db)

    def _recover(self, at=T0):
        with patch.object(p1, "_now", return_value=at):
            return p1.recover_interrupted(db_path=self.db, now=at)

    def _finalize(self, job_id, outcome, **kw):
        with patch.object(p1, "_embed_bytes", return_value=DOC.tobytes()):
            return p1.finalize_job(job_id, outcome, db_path=self.db, **kw)

    def _query(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _job(self, job_id="j1"):
        row = self._query(
            "SELECT status, attempts, cycle, error, updated_at FROM jobs"
            " WHERE job_id = ?", (job_id,))
        return row[0] if row else None

    # ---------------------------------------------------------- create_job --
    def test_create_job_returns_the_existing_active_job_instead_of_raising(self):
        first = self._create("j1")
        self.assertTrue(first["created"])
        second = self._create("j2")
        self.assertFalse(second["created"])
        self.assertEqual(second["job_id"], "j1")
        self.assertEqual(second["status"], "queued")
        self.assertEqual(self._query("SELECT job_id FROM jobs"), [("j1",)])

    def test_duplicate_after_dispatch_still_returns_the_running_job(self):
        self._create("j1")
        self._begin("j1")
        self.assertEqual(self._create("j2")["job_id"], "j1")
        self.assertEqual(self._query("SELECT status FROM jobs"), [("processing",)])

    def test_duplicate_while_retry_waiting_still_returns_the_job(self):
        self._create("j1")
        self._begin("j1")
        self._finalize("j1", "failure", error="boom")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE jobs SET status='retry_wait', attempts=1"
                         " WHERE job_id='j1'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._create("j2")["job_id"], "j1")

    def test_a_settled_job_does_not_block_a_new_one(self):
        self._create("j1")
        self._begin("j1")
        self._finalize("j1", "failure", error="boom", permanent=True)
        self.assertTrue(self._create("j2")["created"])
        self.assertEqual(sorted(r[0] for r in self._query("SELECT job_id FROM jobs")),
                         ["j1", "j2"])

    def test_same_post_key_for_another_owner_is_not_a_duplicate(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("INSERT INTO users (id, created_at) VALUES ('u2', ?)", (self.T0,))
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(self._create("j1")["created"])
        self.assertTrue(self._create("j2", user="u2")["created"])
        self.assertEqual(self._query(
            "SELECT user_id, status FROM jobs ORDER BY user_id"),
            [("u2", "queued"), (p1.OWNER_ID, "queued")])

    # -------------------------------------------------------- begin_attempt --
    def test_begin_attempt_starts_the_attempt_and_records_it(self):
        self._create("j1")
        result = self._begin("j1")
        self.assertEqual((result["result"], result["attempts"], result["cycle"]),
                         ("started", 1, 0))
        self.assertEqual(self._job(), ("processing", 1, 0, None, self.T0))
        self.assertEqual(self._query(
            "SELECT cycle, attempt, started_at, finished_at, status FROM job_attempts"),
            [(0, 1, self.T0, None, "processing")])

    def test_begin_attempt_refuses_a_second_concurrent_attempt(self):
        self._create("j1")
        self._begin("j1")
        refused = self._begin("j1")
        self.assertEqual((refused["result"], refused["reason"]),
                         ("refused", "already_processing"))
        self.assertEqual(self._query("SELECT COUNT(*) FROM job_attempts")[0][0], 1)

    def test_begin_attempt_refuses_a_settled_or_unknown_job(self):
        self._create("j1")
        self._begin("j1")
        self._finalize("j1", "success", summary="ok")
        self.assertEqual(self._begin("j1")["reason"], "not_active")
        with self.assertRaises(KeyError):
            self._begin("nope")

    def test_begin_attempt_refuses_past_the_attempt_budget(self):
        self._create("j1")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE jobs SET attempts = ? WHERE job_id='j1'",
                         (p1.MAX_ATTEMPTS,))
            conn.commit()
        finally:
            conn.close()
        refused = self._begin("j1")
        self.assertEqual(refused["reason"], "attempts_exhausted")
        self.assertEqual(self._job()[0], "queued")

    def test_failed_finalize_after_begin_does_not_collide_on_the_attempt_row(self):
        self._create("j1")
        self._begin("j1")
        with patch.object(p1, "_now", return_value=self.T0):
            first = self._finalize("j1", "failure", error="pipeline boom")
        self.assertEqual(first["result"], "failed")
        self.assertEqual(self._job()[:3], ("retry_wait", 1, 0))
        self._recover(at="2026-12-06T00:01:00+00:00")
        self._begin("j1", at="2026-12-06T00:01:00+00:00")
        with patch.object(p1, "_now", return_value="2026-12-06T00:02:00+00:00"):
            again = self._finalize("j1", "failure", error="db boom")
        self.assertEqual(again["result"], "failed")
        self.assertEqual(self._query(
            "SELECT cycle, attempt, status, error FROM job_attempts ORDER BY attempt"),
            [(0, 1, "failed", "pipeline boom"), (0, 2, "failed", "db boom")])
        self.assertEqual(self._job()[:3], ("retry_wait", 2, 0))

    def test_retry_policy_is_60s_then_300s_then_terminal(self):
        self._create("j1")
        minute = 0
        observed = []
        for _ in range(4):
            at = f"2026-12-06T00:{minute:02d}:00+00:00"
            self._recover(at=at)
            started = self._begin("j1", at=at)
            if started["result"] != "started":
                break
            with patch.object(p1, "_now", return_value=at):
                done = self._finalize("j1", "failure", error="transient")
            observed.append((started["attempts"], done.get("backoff_s"),
                             self._job()[:3]))
            minute += (done.get("backoff_s") or 100) // 60
        self.assertEqual(observed, [
            (1, 60, ("retry_wait", 1, 0)),
            (2, 300, ("retry_wait", 2, 0)),
            (3, None, ("failed", 3, 0)),
        ])
        self.assertEqual(self._begin("j1", at="2026-12-06T01:00:00+00:00")["reason"],
                         "not_active")

    def test_a_permanent_failure_is_not_retried_automatically(self):
        self._create("j1")
        self._begin("j1")
        done = self._finalize("j1", "failure", error="unsupported URL", permanent=True)
        self.assertEqual(done, {"job_id": "j1", "result": "failed", "kept_job_id": None})
        self.assertEqual(self._job()[:4], ("failed", 1, 0, "unsupported URL"))
        self.assertEqual(self._recover(at="2026-12-06T09:00:00+00:00"),
                         {"queued": [], "retried": [], "failed": []})

    def test_a_failure_before_any_attempt_is_not_retried(self):
        self._create("j1")
        with self.assertRaises(RuntimeError):
            self._finalize("j1", "failure", error="bad URL")
        self.assertEqual(self._job()[:2], ("queued", 0))

    def test_start_retry_opens_a_new_cycle_without_overwriting_history(self):
        self._create("j1")
        self._begin("j1")
        self._finalize("j1", "failure", error="transient")
        with patch.object(p1, "_now", return_value=self.T0):
            p1.start_retry("j1", db_path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT cycle, attempts FROM jobs").fetchone()
        finally:
            conn.close()
        self.assertEqual(tuple(row), (1, 0))
        started = self._begin("j1")
        self.assertEqual((started["cycle"], started["attempts"]), (1, 1))
        self._finalize("j1", "failure", error="transient")
        self.assertEqual(
            self._query("SELECT cycle, attempt, error FROM job_attempts"
                        " ORDER BY cycle, attempt"),
            [(0, 1, "transient"), (1, 1, "transient")])

    # --------------------------------------------------- recover_interrupted --
    def test_recovery_returns_an_undispatched_queued_job_to_the_queue(self):
        self._create("j1")
        self.assertEqual(self._recover(), {"queued": ["j1"], "retried": [], "failed": []})
        self.assertEqual(self._job()[0], "queued")
        self.assertEqual(self._begin("j1")["attempts"], 1)

    def test_recovery_counts_an_interrupted_attempt_towards_the_budget(self):
        self._create("j1")
        self._begin("j1")
        report = self._recover()
        self.assertEqual(report, {"queued": [], "retried": ["j1"], "failed": []})
        self.assertEqual(
            tuple(self._job()[:4]),
            ("retry_wait", 1, 0, "interrupted by restart"))
        self.assertEqual(self._query(
            "SELECT attempt, status, error FROM job_attempts"),
            [(1, "interrupted", "interrupted by restart")])

    def test_recovery_expires_a_retry_whose_backoff_has_not_elapsed(self):
        self._create("j1")
        self._begin("j1")
        self._recover()
        early = self._recover(at="2026-12-06T00:00:30+00:00")
        self.assertEqual(early, {"queued": [], "retried": [], "failed": []})
        self.assertEqual(self._job()[0], "retry_wait")
        late = self._recover(at="2026-12-06T00:01:00+00:00")
        self.assertEqual(late, {"queued": ["j1"], "retried": [], "failed": []})
        self.assertEqual(self._job()[0], "queued")

    def test_repeated_restarts_cannot_exceed_the_attempt_budget(self):
        self._create("j1")
        for minute in (0, 6, 12, 30, 45):
            at = f"2026-12-06T00:{minute:02d}:00+00:00"
            self._recover(at=at)
            started = self._begin("j1", at=at)
            if started["result"] != "started" and started["status"] == "failed":
                break
        self.assertEqual(self._job()[:3], ("failed", p1.MAX_ATTEMPTS, 0))
        self.assertEqual(
            [r[0] for r in self._query(
                "SELECT status FROM job_attempts ORDER BY attempt")],
            ["interrupted", "interrupted", "failed"])
        blocked = self._begin("j1")
        self.assertEqual(blocked["reason"], "not_active")

    def test_a_manual_retry_opens_a_fresh_cycle_after_exhaustion(self):
        self._create("j1")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE jobs SET status='processing', attempts=?,"
                         " started_at=?, updated_at=? WHERE job_id='j1'",
                         (p1.MAX_ATTEMPTS, self.T0, self.T0))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._recover(), {"queued": [], "retried": [], "failed": ["j1"]})
        self.assertEqual(self._job()[0], "failed")
        with patch.object(p1, "_now", return_value=self.T0):
            p1.start_retry("j1", db_path=self.db)
        started = self._begin("j1")
        self.assertEqual((started["result"], started["cycle"], started["attempts"]),
                         ("started", 1, 1))

    def test_recovery_leaves_a_settled_job_alone(self):
        self._create("j1")
        self._begin("j1")
        self._finalize("j1", "success", summary="ok")
        self.assertEqual(self._recover(), {"queued": [], "retried": [], "failed": []})
        self.assertEqual(self._query("SELECT COUNT(*) FROM job_attempts")[0][0], 1)

    def test_recovery_rolls_back_entirely_on_a_database_error(self):
        self._create("j1")
        self._begin("j1")
        self._create("j2", post_key="instagram:L")
        before = self._query(
            "SELECT job_id, status, attempts, updated_at FROM jobs ORDER BY job_id")
        with patch.object(p1, "_schedule_retry", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                self._recover()
        self.assertEqual(self._query(
            "SELECT job_id, status, attempts, updated_at FROM jobs ORDER BY job_id"),
            before)
        self.assertEqual(self._query(
            "SELECT status FROM job_attempts ORDER BY job_id"), [("processing",)])

    # ------------------------------- pipeline failure vs finalization failure --
    def test_a_failed_finalization_leaves_the_job_recoverable_not_double_failed(self):
        self._create("j1")
        self._begin("j1")
        with patch.object(p1, "_embed_bytes", return_value=DOC.tobytes()), \
                patch.object(p1.sqlite3, "connect",
                             side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                p1.finalize_job("j1", "success", summary="ok", db_path=self.db)
        self.assertEqual(self._job()[0], "processing")
        self.assertEqual(self._query(
            "SELECT status FROM job_attempts"), [("processing",)])
        self.assertEqual(self._recover()["retried"], ["j1"])
        self._begin("j1")
        self.assertEqual(
            self._finalize("j1", "success", summary="ok")["result"], "done")
        self.assertEqual(self._job()[0], "done")


if __name__ == "__main__":
    unittest.main()
