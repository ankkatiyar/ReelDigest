"""Phase 3: evidence-checked enrichment as a separately recoverable stage."""
import csv
import io
import json
import sqlite3
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import enrichment as en
import export_enrichments
import server
import storage
import storage_p1 as p1
from tests.test_server_p1 import T0, _Base

TRANSCRIPT = "Docker compose keeps every service in one file. Run it locally first."
OCR = "KUBERNETES IS OVERKILL\nfor small teams"
RESULT = {"media_paths": [], "retries_used": 0, "transcript": TRANSCRIPT,
          "ocr_text": OCR, "summary": "- compose summary"}


def _answer(**overrides):
    obj = {
        "primary_category": "Programming & Software",
        "secondary_categories": ["Technology & Computing"],
        "topics": ["container orchestration"], "tags": ["devops"],
        "content_type": "opinion",
        "key_points": [{"text": "Compose suits local work", "segment": "T1",
                        "evidence": "Run it locally first"}],
        "claims": [{"text": "Kubernetes is overkill", "segment": "O1",
                    "evidence": "KUBERNETES IS OVERKILL"}],
        "recommendations": [],
        "entities": [{"name": "Zanzibarix", "type": "technology"}],
        "confidence": 0.8,
    }
    obj.update(overrides)
    return json.dumps(obj)


class EvidenceTest(unittest.TestCase):
    SEGS = {"T1": "Money Printer Turbo will generate the script, match footage",
            "T2": "create subtitles and backc in HD.",
            "O1": "vcrsion v1.3.8 platform f unux dutom 3.11"}

    def test_exact_after_case_and_whitespace_normalisation(self):
        self.assertEqual(en.match_evidence("WILL  generate the script", "T1", self.SEGS)[0], "exact")

    def test_an_excerpt_may_straddle_into_the_next_segment(self):
        self.assertEqual(en.match_evidence("match footage create subtitles", "T1", self.SEGS)[0], "exact")

    def test_a_lightly_corrected_ocr_copy_is_fuzzy(self):
        self.assertEqual(en.match_evidence("version v1.3.8 platform f unux dutom 3.11+", "O1", self.SEGS)[0], "fuzzy")

    def test_assembled_or_paraphrased_text_is_rejected(self):
        self.assertEqual(en.match_evidence("turbo generates HD subtitles automatically", "T1", self.SEGS)[0], "unmatched")

    def test_an_unknown_segment_is_rejected(self):
        self.assertEqual(en.match_evidence("will generate the script", "T9", self.SEGS)[0], "unknown_segment")

    def test_segments_are_bounded_and_numbered_per_source(self):
        segs = en.build_segments("word " * 300, "line one\nline two")
        self.assertTrue(all(len(s) <= en.SEGMENT_CHARS for s in segs.values()))
        self.assertIn("T1", segs)
        self.assertEqual(segs["O1"], "line one line two")

    def test_segments_cover_only_the_capped_text(self):
        segs = en.build_segments("a" * 5 + " " + "b" * (en.TRANSCRIPT_CAP + 50), None)
        self.assertLessEqual(sum(len(s) for s in segs.values()), en.TRANSCRIPT_CAP)


class ValidateTest(unittest.TestCase):
    SEGS = en.build_segments(TRANSCRIPT, OCR)

    def test_a_valid_answer_carries_match_kinds(self):
        payload, errors = en.validate(_answer(), self.SEGS)
        self.assertEqual(errors, [])
        self.assertEqual(payload["key_points"][0]["match"], "exact")

    def test_bounds_categories_and_confidence_are_enforced(self):
        cases = {
            "over_bound_tags": {"tags": ["a", "b", "c", "d", "e", "f"]},
            "invalid_category": {"primary_category": "Cybersecurity"},
            "invalid_secondary_category": {"secondary_categories": ["Cybersecurity"]},
            "invalid_confidence": {"confidence": True},
            "invalid_entity": {"entities": [{"name": "X", "type": "animal"}]},
            "missing_claims": {"claims": None},
            "evidence_unmatched": {"claims": [{"text": "x", "segment": "T1", "evidence": "nothing like the source"}]},
        }
        for expected, override in cases.items():
            with self.subTest(expected):
                payload, errors = en.validate(_answer(**override), self.SEGS)
                self.assertIsNone(payload)
                self.assertIn(expected, errors)

    def test_non_json_is_rejected(self):
        self.assertEqual(en.validate("not json", self.SEGS), (None, ["invalid_json"]))


class GenerateTest(unittest.TestCase):
    def test_a_valid_first_answer_needs_one_call(self):
        with patch.object(en, "_call", return_value=_answer()) as call:
            result = en.generate(TRANSCRIPT, OCR, "m", "h")
        self.assertIn("payload", result)
        self.assertEqual(call.call_count, 1)

    def test_one_repair_request_lists_the_errors(self):
        with patch.object(en, "_call", side_effect=[_answer(tags=list("abcdef")), _answer()]) as call:
            result = en.generate(TRANSCRIPT, OCR, "m", "h")
        self.assertIn("payload", result)
        self.assertIn("over_bound_tags", call.call_args_list[1].args[0])

    def test_a_second_rejection_is_final(self):
        bad = _answer(primary_category="Cybersecurity")
        with patch.object(en, "_call", side_effect=[bad, bad, _answer()]) as call:
            result = en.generate(TRANSCRIPT, OCR, "m", "h")
        self.assertEqual(result, {"errors": ["invalid_category"]})
        self.assertEqual(call.call_count, 2)

    def test_no_source_text_never_calls_the_model(self):
        with patch.object(en, "_call") as call:
            self.assertEqual(en.generate("", None, "m", "h"), {"errors": ["no_source_text"]})
        call.assert_not_called()

    def test_ollama_requests_cpu_and_the_schema(self):
        class Resp:
            status_code = 200
            def json(self):
                return {"response": _answer()}
        with patch.object(en.requests, "post", return_value=Resp()) as post:
            en.generate(TRANSCRIPT, OCR, "gemma4:e4b", "http://h", num_gpu=0, timeout=300)
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["options"]["num_gpu"], 0)
        self.assertIs(body["format"], en.SCHEMA)
        self.assertFalse(body["think"])
        self.assertEqual(post.call_args.kwargs["timeout"], (10, 300))

    def test_ollama_failures_are_transient(self):
        class Resp:
            status_code = 500
        with patch.object(en.requests, "post", return_value=Resp()):
            with self.assertRaises(en.TransientError):
                en.generate(TRANSCRIPT, OCR, "m", "h")
        with patch.object(en.requests, "post", side_effect=en.requests.Timeout()):
            with self.assertRaises(en.TransientError):
                en.generate(TRANSCRIPT, OCR, "m", "h")


class _Archive(_Base):
    def _done_job(self, post="A"):
        job = self._submit(f"https://www.instagram.com/reel/{post}/")
        with patch.object(server.pipeline, "process", return_value=RESULT):
            self._run(job, T0)
        return job.job_id

    def _enrichment(self, job_id):
        rows = self._query("SELECT status, attempts, next_attempt_at, last_error,"
                           " primary_category, model, prompt_version FROM enrichments"
                           " WHERE job_id = ?", (job_id,))
        return rows[0] if rows else None

    def _run_next(self, now="2026-12-13T00:00:00+00:00", **call):
        with patch.object(en, "_now", return_value=now), patch.object(en, "_call", **call):
            return en.run_next(self.db, "gemma4:e4b", "http://h")


class SchemaTest(_Archive):
    def test_schema_is_additive_and_idempotent(self):
        en.ensure_schema(self.db)
        en.ensure_schema(self.db)
        names = {r[0] for r in self._query("SELECT name FROM sqlite_master")}
        self.assertTrue({"enrichments", "enrichments_fts"} <= names)

    def test_storage_init_installs_it_on_a_p1_archive(self):
        self._execute("DROP TABLE enrichments")
        storage.init(self.db, self.csv)
        self.assertEqual(self._query("SELECT COUNT(*) FROM enrichments")[0][0], 0)


class QueueTest(_Archive):
    def test_the_existing_archive_is_left_for_backfill(self):
        old = self._done_job("OLD")
        en.mark_start(self.db)
        new = self._done_job("NEW")
        self.assertEqual(en.enqueue_new(self.db), 1)
        self.assertIsNone(self._enrichment(old))
        self.assertEqual(self._enrichment(new)[0], "pending")
        self.assertEqual(en.enqueue_new(self.db), 0)

    def test_failed_summaries_are_not_queued(self):
        en.mark_start(self.db)
        job = self._submit()
        with patch.object(server.pipeline, "process", side_effect=RuntimeError("boom")):
            self._run(job, T0)
        self.assertEqual(en.enqueue_new(self.db), 0)


class RunTest(_Archive):
    def setUp(self):
        super().setUp()
        en.mark_start(self.db)
        self.job_id = self._done_job()
        self.summary_before = self._query("SELECT * FROM summaries")
        self.job_before = self._query("SELECT * FROM jobs")

    def _assert_summary_untouched(self):
        self.assertEqual(self._query("SELECT * FROM summaries"), self.summary_before)
        self.assertEqual(self._query("SELECT * FROM jobs"), self.job_before)

    def test_success_stores_provenance_and_indexes_the_text(self):
        self.assertTrue(self._run_next(return_value=_answer()))
        status, attempts, _, error, category, model, prompt = self._enrichment(self.job_id)
        self.assertEqual((status, attempts, error, category, model, prompt),
                         ("done", 1, None, "Programming & Software", "gemma4:e4b", en.PROMPT_VERSION))
        payload = json.loads(self._query("SELECT payload FROM enrichments")[0][0])
        self.assertEqual(payload["claims"][0]["match"], "exact")
        self.assertEqual(self._query("SELECT job_id FROM enrichments_fts WHERE enrichments_fts MATCH 'zanzibarix'"),
                         [(self.job_id,)])
        self._assert_summary_untouched()

    def test_a_rejected_answer_fails_without_touching_the_summary(self):
        bad = _answer(primary_category="Cybersecurity")
        self._run_next(side_effect=[bad, bad])
        status, attempts, _, error, *_ = self._enrichment(self.job_id)
        self.assertEqual((status, attempts, error), ("failed", 1, "invalid_category"))
        self.assertEqual(self._query("SELECT COUNT(*) FROM enrichments_fts")[0][0], 0)
        self._assert_summary_untouched()

    def test_ollama_failures_back_off_then_give_up(self):
        down = {"side_effect": en.TransientError("ollama returned 500")}
        self._run_next("2026-12-13T00:00:00+00:00", **down)
        self.assertEqual(self._enrichment(self.job_id)[:3], ("pending", 1, "2026-12-13T00:01:00+00:00"))
        self.assertFalse(self._run_next("2026-12-13T00:00:59+00:00", **down))
        self._run_next("2026-12-13T00:01:00+00:00", **down)
        self.assertEqual(self._enrichment(self.job_id)[:3], ("pending", 2, "2026-12-13T00:06:00+00:00"))
        self._run_next("2026-12-13T00:06:00+00:00", **down)
        self.assertEqual(self._enrichment(self.job_id)[:2], ("failed", 3))
        self._assert_summary_untouched()

    def test_an_enrichment_retry_never_reruns_the_pipeline(self):
        with patch.object(server.pipeline, "process", side_effect=AssertionError("reran")) as process, \
                patch.object(en, "_call", side_effect=en.TransientError("down")), \
                patch.object(server, "OLLAMA_MODEL", "gemma4:e4b"):
            server._enrich_once()
        process.assert_not_called()
        self.assertEqual(self._enrichment(self.job_id)[0], "pending")

    def test_an_interrupted_enrichment_is_resumed_or_failed(self):
        en.enqueue_new(self.db)
        self._execute("UPDATE enrichments SET status = 'running', attempts = 1")
        self.assertEqual(en.reset_interrupted(self.db), 1)
        self.assertEqual(self._enrichment(self.job_id)[0], "pending")
        self._execute("UPDATE enrichments SET status = 'running', attempts = 3")
        en.reset_interrupted(self.db)
        self.assertEqual(self._enrichment(self.job_id)[:4], ("failed", 3, None, "interrupted"))

    def test_search_finds_enriched_terms_for_the_owner_only(self):
        self._run_next(return_value=_answer())
        with patch.object(storage, "embed", return_value=None):
            hits = storage.search(42, "zanzibarix")
            self.assertEqual([h["matched_by"] for h in hits], ["keyword"])
            self.assertEqual(storage.search(999, "zanzibarix"), [])

    def test_export_is_read_only_json_and_csv(self):
        self._run_next(return_value=_answer())
        out = io.StringIO()
        with redirect_stdout(out):
            export_enrichments.main(["--db", self.db, "--format", "json"])
        records = json.loads(out.getvalue())
        self.assertEqual(records[0]["payload"]["primary_category"], "Programming & Software")
        out = io.StringIO()
        with redirect_stdout(out):
            export_enrichments.main(["--db", self.db, "--format", "csv"])
        row = next(csv.DictReader(io.StringIO(out.getvalue())))
        self.assertIn("Zanzibarix (technology)", row["entities"])
        self.assertIn("[O1, exact]", row["claims"])


class WorkerTest(_Archive):
    def test_a_queued_job_runs_before_any_enrichment(self):
        server._jobs["j"] = server.Job(job_id="j", url="u")
        server._job_queue.put("j")
        with patch.object(server, "_run_job") as run, patch.object(server, "_enrich_once") as enrich:
            server._worker_step(0.01)
        run.assert_called_once()
        enrich.assert_not_called()

    def test_an_idle_worker_enriches_and_checks_back_quickly(self):
        with patch.object(server, "_enrich_once", return_value=True) as enrich:
            self.assertEqual(server._worker_step(0.01), 0.1)
        enrich.assert_called_once()
        with patch.object(server, "_enrich_once", return_value=False):
            self.assertEqual(server._worker_step(0.01), server.ENRICHMENT_IDLE_S)

    def test_enrichment_can_be_disabled(self):
        with patch.object(server, "ENRICHMENT_ENABLED", False):
            self.assertFalse(server._enrichment_on())
        storage._p1_mode = False
        self.assertFalse(server._enrichment_on())


if __name__ == "__main__":
    unittest.main()
