"""Gate D: bot behaviour against a migrated scratch archive."""
import asyncio
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import bot
import storage
import storage_p1 as p1
from tests.test_storage_p1 import OLD_SCHEMA

URL = "https://www.instagram.com/reel/AAA/"
T0 = "2026-12-06T00:00:00+00:00"


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = str(root / "b.db")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(OLD_SCHEMA)
            conn.execute("CREATE VIRTUAL TABLE summaries_fts USING fts5("
                         " job_id UNINDEXED, summary, transcript, ocr_text)")
            conn.commit()
        finally:
            conn.close()
        p1.migrate(self.db, apply=True, telegram_chat_id="42")
        storage.init(self.db, str(root / "b.csv"))
        self.addCleanup(setattr, storage, "_p1_mode", False)
        self.addCleanup(setattr, storage, "_db_path", "")
        self.addCleanup(setattr, bot, "_owner_chat", None)
        self.addCleanup(setattr, bot, "_owner_resolved", False)
        bot._owner_chat = None
        bot._owner_resolved = False

    def _update(self, text="", chat_id=42, user_id=7):
        update = MagicMock()
        update.message.text = text
        update.message.reply_text = AsyncMock()
        update.effective_chat.id = chat_id
        update.effective_user.id = user_id
        return update

    def _replies(self, update):
        return [c.args[0] for c in update.message.reply_text.call_args_list]

    def _seed_job(self, job_id="j1", status="queued", attempts=0, post="AAA"):
        with patch.object(p1, "_now", return_value=T0):
            p1.create_job(job_id, p1.OWNER_ID, f"instagram:{post}",
                          f"https://www.instagram.com/reel/{post}/", db_path=self.db)
        if status == "queued":
            return
        with patch.object(p1, "_now", return_value=T0):
            p1.begin_attempt(job_id, db_path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE jobs SET status = ?, attempts = ? WHERE job_id = ?",
                         (status, attempts, job_id))
            conn.commit()
        finally:
            conn.close()


class OwnershipTest(_Base):
    def test_only_the_owner_chat_may_submit(self):
        foreign = self._update(URL, chat_id=99)
        asyncio.run(bot._on_message(foreign, None))
        self.assertIn("not authorised", self._replies(foreign)[0])
        self.assertEqual(p1.jobs_for_owner(db_path=self.db), [])

    def test_an_unmapped_owner_refuses_every_chat(self):
        with patch.object(p1, "owner_chat_id", return_value=None):
            foreign = self._update(URL, chat_id=42)
            asyncio.run(bot._on_message(foreign, None))
        self.assertIn("not authorised", self._replies(foreign)[0])

    def test_the_owner_chat_is_accepted(self):
        update = self._update(URL, chat_id=42)
        self.assertTrue(bot._is_allowed(update))

    def test_legacy_mode_keeps_the_existing_behaviour(self):
        storage._p1_mode = False
        update = self._update(chat_id=99)
        with patch.object(bot, "_ALLOWED", set()):
            self.assertTrue(bot._is_allowed(update))
        with patch.object(bot, "_ALLOWED", {7}):
            self.assertTrue(bot._is_allowed(update))
        with patch.object(bot, "_ALLOWED", {8}):
            self.assertFalse(bot._is_allowed(update))


class DedupeTest(_Base):
    def _fake_server(self):
        submitted = []
        ready = threading.Event()
        ready.set()

        def submit(url, notify_fn=None, chat_id=None):
            submitted.append(url)
            return types.SimpleNamespace(job_id=f"job{len(submitted)}",
                                         queue_position=len(submitted) - 1)

        return types.SimpleNamespace(
            _submit_job=submit, _find_active_job=lambda url, chat_id: None,
            _models_ready=ready, _models_error=None), submitted

    def test_a_repost_after_restart_finds_the_durable_job(self):
        self._seed_job("j1", status="queued")
        server, submitted = self._fake_server()
        update = self._update(URL)
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertEqual(submitted, [])
        self.assertIn("already in the queue", self._replies(update)[0])

    def test_a_new_url_is_submitted(self):
        server, submitted = self._fake_server()
        update = self._update(URL)
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertEqual(submitted, [URL])
        self.assertIn("Got it!", self._replies(update)[0])

    def test_a_submit_failure_tells_the_user_instead_of_crashing(self):
        server, _ = self._fake_server()
        server._submit_job = MagicMock(
            side_effect=sqlite3.OperationalError("disk I/O error"))
        update = self._update(URL)
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertIn("couldn't queue", self._replies(update)[0])

    def test_the_same_post_twice_in_one_batch_is_queued_once(self):
        server, submitted = self._fake_server()
        repeat = "https://www.instagram.com/reel/AAA/?igsh=xyz"
        update = self._update(f"{URL}\n{repeat}")
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertEqual(submitted, [URL])
        first = self._replies(update)[0]
        self.assertIn("Got 2 links", first)
        self.assertIn("Queued 1", first)
        self.assertIn("1 repeated in this message", first)

    def test_a_batch_repost_after_restart_is_not_requeued(self):
        self._seed_job("j1", status="retry_wait", attempts=1)
        server, submitted = self._fake_server()
        other = "https://www.instagram.com/reel/BBB/"
        update = self._update(f"{URL}\n{other}")
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertEqual(submitted, [other])
        self.assertIn("1 already in the queue", self._replies(update)[0])

    def test_a_batch_submit_failure_does_not_stop_the_other_links(self):
        server, submitted = self._fake_server()
        other = "https://www.instagram.com/reel/BBB/"

        def flaky(url, notify_fn=None, chat_id=None):
            if url == URL:
                raise sqlite3.OperationalError("disk I/O error")
            submitted.append(url)
            return types.SimpleNamespace(job_id="job1", queue_position=0)

        server._submit_job = flaky
        update = self._update(f"{URL}\n{other}")
        with patch.dict(sys.modules, {"server": server}):
            asyncio.run(bot._on_message(update, None))
        self.assertEqual(submitted, [other])
        self.assertIn("1 could not be queued", self._replies(update)[0])


class DisplayTest(_Base):
    def test_last_after_restart_shows_the_durable_job(self):
        self._seed_job("j1", status="retry_wait", attempts=2)
        update = self._update()
        with patch.dict(bot._user_jobs, clear=True):
            asyncio.run(bot._cmd_last(update, None))
        text = self._replies(update)[0]
        self.assertIn("Waiting to retry", text)
        self.assertIn("Attempt 2 of 3", text)
        self.assertIn("j1", text)

    def test_last_after_restart_with_a_queued_job(self):
        self._seed_job("j1", status="queued")
        update = self._update()
        with patch.dict(bot._user_jobs, clear=True):
            asyncio.run(bot._cmd_last(update, None))
        self.assertIn("Still in queue", self._replies(update)[0])

    def test_last_after_restart_with_nothing_open(self):
        update = self._update()
        with patch.dict(bot._user_jobs, clear=True):
            asyncio.run(bot._cmd_last(update, None))
        self.assertIn("haven't submitted any jobs", self._replies(update)[0])

    def test_history_lists_open_jobs_then_completed_ones(self):
        self._seed_job("j1", status="processing", attempts=1, post="AAA")
        self._seed_job("j2", status="retry_wait", attempts=1, post="BBB")
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "INSERT INTO summaries (job_id, url, status, summary, owner_id,"
                " finished_at, elapsed_s) VALUES ('old', ?, 'done', 'an old summary',"
                " ?, ?, 5.0)", (URL, p1.OWNER_ID, T0))
            conn.commit()
        finally:
            conn.close()
        with patch.object(storage, "recent", return_value=[
                {"url": URL, "summary": "an old summary", "elapsed_s": 5.0,
                 "finished_at": T0}]):
            update = self._update()
            asyncio.run(bot._cmd_history(update, None))
        text = self._replies(update)[0]
        self.assertIn("BBB", text)
        self.assertIn("retrying in", text)
        self.assertIn("AAA", text)
        self.assertIn("processing now", text)
        self.assertIn("an old summary", text)

    def test_history_does_not_show_another_owners_jobs(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("INSERT INTO users (id, created_at) VALUES ('other', ?)", (T0,))
            conn.execute(
                "INSERT INTO jobs (job_id, user_id, post_key, url, status, attempts,"
                " cycle, created_at, updated_at) VALUES ('theirs', 'other',"
                " 'instagram:AAA', ?, 'queued', 0, 0, ?, ?)", (URL, T0, T0))
            conn.commit()
        finally:
            conn.close()
        update = self._update()
        with patch.object(storage, "recent", return_value=[]):
            asyncio.run(bot._cmd_history(update, None))
        self.assertIn("No completed summaries", self._replies(update)[0])


class NotificationTest(_Base):
    def _job(self, status="done", notify=None, attempts=1, committed=True):
        return types.SimpleNamespace(
            job_id="j1", status=status, summary="a summary", error=None,
            elapsed_s=5.0, _notify=notify, _chat_id=None,
            _permanent=False, attempts=attempts, _committed=committed)

    def test_a_recovered_job_is_reported_once(self):
        bot._app = MagicMock()
        scheduled = MagicMock(name="schedule")
        bot._main_loop = scheduled
        self.addCleanup(setattr, bot, "_app", None)
        self.addCleanup(setattr, bot, "_main_loop", None)
        job = self._job()
        with patch.object(bot.asyncio, "run_coroutine_threadsafe") as schedule:
            bot._on_job_finished(job)
            schedule.assert_not_called()

    def test_a_newly_submitted_job_is_not_reported_twice(self):
        bot._app = MagicMock()
        bot._main_loop = MagicMock()
        self.addCleanup(setattr, bot, "_app", None)
        self.addCleanup(setattr, bot, "_main_loop", None)
        bot._on_job_finished(self._job(notify=object()))
        bot._main_loop.run_coroutine_threadsafe.assert_not_called()

    def test_an_uncommitted_result_is_never_announced_as_a_success(self):
        bot._app = MagicMock()
        bot._app.bot.send_message = AsyncMock()
        self.addCleanup(setattr, bot, "_app", None)
        asyncio.run(bot._send_result(self._job(committed=False), 42))
        bot._app.bot.send_message.assert_not_awaited()

    def test_an_exhausted_failure_says_it_gave_up(self):
        bot._app = MagicMock()
        bot._app.bot.send_message = AsyncMock()
        self.addCleanup(setattr, bot, "_app", None)
        asyncio.run(bot._send_result(self._job(status="failed", attempts=3), 42))
        text = bot._app.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Gave up after 3 attempts", text)

    def test_a_permanent_failure_says_retrying_will_not_help(self):
        bot._app = MagicMock()
        bot._app.bot.send_message = AsyncMock()
        self.addCleanup(setattr, bot, "_app", None)
        job = self._job(status="failed", attempts=1)
        job._permanent = True
        asyncio.run(bot._send_result(job, 42))
        text = bot._app.bot.send_message.await_args.kwargs["text"]
        self.assertIn("retrying won't help", text)
