import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import recovery
import storage_p1 as p1
from tests.test_storage_p1 import OLD_SCHEMA


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name)/"r.db")
        c=sqlite3.connect(self.db); c.execute(OLD_SCHEMA); c.execute("CREATE VIRTUAL TABLE summaries_fts USING fts5(job_id UNINDEXED,summary,transcript,ocr_text)"); c.commit(); c.close()
        p1.migrate(self.db,apply=True,telegram_chat_id="42"); recovery.ensure_schema(self.db)
        p1.create_job("j",p1.OWNER_ID,"instagram:K","https://www.instagram.com/reel/K/",db_path=self.db)
        self.started=p1.begin_attempt("j",db_path=self.db)
        self.job=SimpleNamespace(job_id="j",status="done",summary="new",error=None,_transcript="t",_ocr_text="o",url="https://www.instagram.com/reel/K/",elapsed_s=1,finished_at=p1._now(),_permanent=False,attempts=1)

    def test_stale_worker_cannot_stage_or_overwrite_new_cycle(self):
        old=self.started
        self.assertTrue(recovery.stage_result("j",old["cycle"],old["attempts"],{"summary":"old"},self.db)["staged"])
        c=sqlite3.connect(self.db); c.execute("UPDATE jobs SET status='failed'"); c.commit(); c.close()
        p1.start_retry("j",db_path=self.db); new=p1.begin_attempt("j",db_path=self.db)
        self.assertFalse(recovery.stage_result("j",old["cycle"],old["attempts"],{"summary":"old-late"},self.db)["staged"])
        self.assertTrue(recovery.stage_result("j",new["cycle"],new["attempts"],{"summary":"new"},self.db)["staged"])
        c=sqlite3.connect(self.db); row=c.execute("SELECT cycle,attempt,payload FROM job_results").fetchone(); c.close()
        self.assertEqual(row[:2],(1,1)); self.assertEqual(json.loads(row[2])["summary"],"new")

    def test_failed_staging_leaves_processing(self):
        with patch("recovery.json.dumps",side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError): recovery.stage_result("j",0,1,{"summary":"s"},self.db)
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT status FROM jobs").fetchone()[0],"processing"); c.close()

    def test_finalization_recovers_without_pipeline(self):
        recovery.stage_result("j",0,1,{"summary":"saved"},self.db)
        with patch("storage_p1._embed_bytes",return_value=None),patch("pipeline.process") as process:
            result=recovery.retry_persist(self.job,self.db)
        self.assertTrue(result["committed"]); process.assert_not_called()
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT status FROM jobs").fetchone()[0],"done"); self.assertEqual(c.execute("SELECT count(*) FROM job_results").fetchone()[0],0); self.assertEqual(c.execute("SELECT count(*) FROM notification_outbox").fetchone()[0],1); c.close()

    def test_persist_failure_retries_then_exhausts(self):
        recovery.stage_result("j",0,1,{"summary":"saved"},self.db)
        with patch("storage_p1.finalize_job",side_effect=sqlite3.OperationalError("locked")):
            delays=[recovery.retry_persist(self.job,self.db) for _ in range(4)]
        self.assertEqual([d["backoff_s"] for d in delays],[30,60,120,None])
        self.assertTrue(delays[-1]["persist_exhausted"])
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT status FROM jobs").fetchone()[0],"finalizing"); self.assertEqual(c.execute("SELECT count(*) FROM job_results").fetchone()[0],1); c.close()
        self.assertEqual(len(recovery.resume_exhausted(self.db)),1)
        with patch("storage_p1._embed_bytes",return_value=None):
            self.assertTrue(recovery.retry_persist(self.job,self.db)["committed"])

    def test_retry_wait_does_not_create_notification(self):
        recovery.stage_result("j",0,1,{"summary":None},self.db)
        failed=SimpleNamespace(**vars(self.job)); failed.summary=None; failed._staged_outcome="failed"; failed.error="temporary"
        with patch("storage_p1._embed_bytes",return_value=None):
            result=recovery.retry_persist(failed,self.db)
        self.assertEqual(result["backoff_s"],60)
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT count(*) FROM notification_outbox").fetchone()[0],0); c.close()

    def test_notification_retry_and_crash_after_send(self):
        recovery.enqueue_notification(self.job,self.db)
        rows=recovery.claim_notifications(self.db); self.assertEqual(len(rows),1)
        self.assertEqual(recovery.notification_failed(rows[0]["notification_id"],1,"network",False,self.db),"pending")
        recovery.notification_sent(rows[0]["notification_id"],self.db)
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT status FROM notification_outbox").fetchone()[0],"sent"); c.close()
        self.assertEqual(recovery.claim_notifications(self.db),[])

    def test_freeze_is_persistent_and_admission_atomic(self):
        recovery.set_accepting_submissions(self.db,False)
        self.assertFalse(recovery.accepting_submissions(self.db))
        with self.assertRaises(PermissionError): recovery.create_job("new",p1.OWNER_ID,"instagram:N","https://www.instagram.com/reel/N/",self.db)
        recovery.ensure_schema(self.db); self.assertFalse(recovery.accepting_submissions(self.db))
        recovery.set_accepting_submissions(self.db,True)
        self.assertTrue(recovery.create_job("new",p1.OWNER_ID,"instagram:N","https://www.instagram.com/reel/N/",self.db)["created"])

    def test_concurrent_freeze_admission_has_one_consistent_outcome(self):
        import threading
        barrier=threading.Barrier(2); errors=[]
        def submit():
            barrier.wait()
            try: recovery.create_job("race",p1.OWNER_ID,"instagram:R","https://www.instagram.com/reel/R/",self.db)
            except PermissionError: errors.append("frozen")
        t=threading.Thread(target=submit); t.start(); barrier.wait(); recovery.set_accepting_submissions(self.db,False); t.join()
        c=sqlite3.connect(self.db); count=c.execute("SELECT count(*) FROM jobs WHERE job_id='race'").fetchone()[0]; c.close()
        self.assertTrue((count==1 and not errors) or (count==0 and errors==["frozen"]))

    def test_restart_staged_payload_recovers(self):
        import server
        recovery.stage_result("j",0,1,{"outcome":"done","summary":"saved","transcript":"t","ocr_text":"o","elapsed_s":1,"finished_at":p1._now()},self.db)
        rows=recovery.recover_staged(self.db)
        self.assertEqual(rows[0]["summary"],"saved")
        self.assertFalse(recovery.drain_status(self.db)["drained"])

    def test_server_restart_finalizes_without_pipeline(self):
        import server, storage
        storage.init(self.db,str(Path(self.tmp.name)/"r.csv"))
        recovery.stage_result("j",0,1,{"outcome":"done","summary":"saved","transcript":"t","ocr_text":"o","elapsed_s":1,"finished_at":p1._now()},self.db)
        with patch("pipeline.process") as process,patch("server._schedule_persist_retry") as schedule:
            server._recover_staged_jobs()
        process.assert_not_called(); schedule.assert_called_once()
        job=server._jobs["j"]
        with patch("storage_p1._embed_bytes",return_value=None):
            result=recovery.retry_persist(job,self.db)
        self.assertTrue(result["committed"])
        c=sqlite3.connect(self.db); self.assertEqual(c.execute("SELECT status FROM jobs").fetchone()[0],"done"); c.close()

    def test_staged_transcript_segments_survive_restart(self):
        import server, storage
        evidence = [{"media_index": 0, "text": "t", "start": 0.0, "end": 1.0}]
        storage.init(self.db,str(Path(self.tmp.name)/"segments.csv"))
        recovery.stage_result("j",0,1,{"outcome":"done","summary":"saved","transcript":"t","transcript_segments":evidence,"ocr_text":"o","elapsed_s":1,"finished_at":p1._now()},self.db)
        server._recover_staged_jobs()
        job = server._jobs["j"]
        self.assertEqual(job._transcript_segments, evidence)
        with patch("storage_p1._embed_bytes",return_value=None):
            self.assertTrue(recovery.retry_persist(job,self.db)["committed"])
        c=sqlite3.connect(self.db)
        stored=c.execute("SELECT transcript_segments FROM summaries WHERE job_id='j'").fetchone()[0]
        c.close()
        self.assertEqual(json.loads(stored), evidence)

    def test_outbox_permanent_failure_and_retry_limit(self):
        recovery.enqueue_notification(self.job,self.db)
        for attempt in range(1,6):
            status=recovery.notification_failed("result:j",attempt,"bad",attempt==5,self.db)
        self.assertEqual(status,"failed")
        self.assertEqual(recovery.claim_notifications(self.db),[])
        drain=recovery.drain_status(self.db)
        self.assertEqual(drain["pending_notifications"],0)
        self.assertEqual(drain["failed_notifications"][0]["notification_id"],"result:j")
        self.assertEqual(drain["failed_notifications"][0]["last_error"],"bad")
        self.assertTrue(recovery.retry_notification("result:j",self.db))
        self.assertEqual(recovery.drain_status(self.db)["failed_notifications"],[])
        self.assertEqual(recovery.drain_status(self.db)["pending_notifications"],1)

    def test_failed_notification_admin_retry_and_non_local_rejection(self):
        import server
        from types import SimpleNamespace
        from fastapi import HTTPException
        recovery.enqueue_notification(self.job,self.db)
        recovery.notification_failed("result:j",5,"permanent",True,self.db)
        req=SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
        with patch.dict("os.environ",{"ADMIN_TOKEN":"secret"}),patch("storage._db_path",self.db),patch("storage.p1_mode",return_value=True):
            with self.assertRaises(HTTPException) as missing:
                server.retry_failed_notification("result:j",req,"")
            self.assertEqual(missing.exception.status_code,401)
            self.assertEqual(server.retry_failed_notification("result:j",req,"Bearer secret")["status"],"pending")
            nonlocal_req=SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
            with self.assertRaises(HTTPException) as remote:
                server.retry_failed_notification("result:j",nonlocal_req,"Bearer secret")
            self.assertEqual(remote.exception.status_code,403)
        with patch.dict("os.environ",{"ADMIN_TOKEN":""}),patch("storage._db_path",self.db):
            with self.assertRaises(HTTPException) as unset:
                server.retry_failed_notification("result:j",req,"Bearer anything")
            self.assertEqual(unset.exception.status_code,401)

if __name__ == "__main__": unittest.main()
