import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import blackcat_scraper as collector


class CollectorUnitTests(unittest.TestCase):
    def setUp(self):
        fixtures = Path(__file__).resolve().parent / "fixtures"
        self.hrefs = json.loads((fixtures / "search_hrefs.json").read_text(encoding="utf-8"))
        self.detail = (fixtures / "detail_text.txt").read_text(encoding="utf-8")

    def store(self, root: Path):
        return collector.StateStore(root / "state.sqlite3")

    def test_candidate_links_and_global_dedup(self):
        candidates = collector.candidate_links_from_hrefs(self.hrefs)
        self.assertEqual([item[0] for item in candidates], ["200000001", "200000002"])
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("test", {})
            self.assertTrue(db.add_candidate(run, "iPhone16", *candidates[0]))
            self.assertFalse(db.add_candidate(run, "苹果16", *candidates[0]))
            self.assertEqual(db.stats()["complaints"], 1)
            db.close()

    def test_capture_is_unfiltered_and_full_but_redacted(self):
        large = self.detail + " x" * 13000
        row = collector.parse_detail_text("200000001", self.hrefs[0], "iPhone 16 Pro Max 屏幕故障", large)
        self.assertGreater(len(row["body"]), 12000)
        self.assertEqual(row["model"], "iPhone 16 Pro Max")
        self.assertIn("[手机号已脱敏]", row["body"])
        self.assertIn("[订单号已脱敏]", row["body"])

    def test_progress_and_idempotent_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("discover", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            first = db.update_progress("iPhone16", 1, 1)
            self.assertEqual((first["confirmed_page"], first["discovered_count"]), (1, 1))
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            replay = db.update_progress("iPhone16", 1, 0)
            self.assertEqual(replay["discovered_count"], 1)
            self.assertEqual(db.stats()["complaints"], 1)
            db.reset_progress("iPhone16")
            reset = db.progress("iPhone16")
            self.assertEqual((reset["confirmed_page"], reset["discovered_count"], reset["status"]), (0, 0, "pending"))
            db.close()

    def test_search_tab_checkpoint_persists_resume_position_without_duplicate_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("discover", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            db.update_progress("iPhone16", 3, 1)
            db.checkpoint_search_tab(
                run,
                "iPhone16",
                3,
                "https://tousu.sina.com.cn/index/search/?keywords=iPhone16&t=1",
                30,
                "200000001",
            )
            checkpoint = db.search_checkpoint("iPhone16")
            self.assertEqual((checkpoint["confirmed_page"], checkpoint["last_visible_complaint_id"]), (3, "200000001"))
            self.assertFalse(db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0]))
            self.assertEqual(db.stats()["complaints"], 1)
            self.assertEqual(len(db.claim_tasks(10)), 1)
            db.close()

    def test_replay_end_marks_complete_without_lowering_confirmed_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            db.update_progress("iPhone16", 63, 1)
            db.mark_progress_complete_without_regression("iPhone16", "search_results_ended_during_replay")
            progress = db.progress("iPhone16")
            self.assertEqual((progress["confirmed_page"], progress["status"]), (63, "complete"))
            self.assertEqual(progress["last_error"], "search_results_ended_during_replay")
            db.close()

    def test_runnable_task_count_supports_fetch_only_resume_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("discover", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            db.add_candidate(run, "iPhone16", "200000002", self.hrefs[1])
            self.assertEqual(db.runnable_task_count(), 2)
            db.claim_tasks(1)
            self.assertEqual(db.runnable_task_count(), 1)
            db.close()

    def test_continuous_command_defaults_to_five_batches(self):
        args = collector.build_parser().parse_args(["continuous"])
        self.assertEqual((args.command, args.detail_batches, args.limit), ("continuous", 5, None))
        self.assertFalse(args.existing_only)
        existing_only = collector.build_parser().parse_args(["continuous", "--existing-only"])
        self.assertTrue(existing_only.existing_only)

    def test_live_search_state_keeps_one_keyword_cursor_between_batches(self):
        state = collector.LiveSearch(["iPhone 16"])
        state.keyword, state.loaded_page, state.page_pending = "iPhone 16", 93, False
        state.seen_visible.add("17300000001")
        self.assertEqual((state.keyword, state.loaded_page, state.page_pending), ("iPhone 16", 93, False))
        self.assertIn("17300000001", state.seen_visible)

    def test_old_analysis_statuses_migrate_to_captured(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            now = collector.utcnow()
            with db.conn:
                db.conn.execute("INSERT INTO complaints(complaint_id,url,classification,created_at,updated_at) VALUES(?,?,?,?,?)", ("legacy", "https://tousu.sina.com.cn/complaint/view/9/", "accepted", now, now))
                db.conn.execute("INSERT INTO tasks(complaint_id,url,status,updated_at) VALUES(?,?,?,?)", ("legacy", "https://tousu.sina.com.cn/complaint/view/9/", "accepted", now))
            db._init_schema()
            self.assertEqual(db.stats()["captured"], 1)
            self.assertEqual(db.conn.execute("SELECT classification FROM complaints WHERE complaint_id='legacy'").fetchone()[0], "accepted")
            db.close()

    def test_fetch_state_transition_has_no_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("fetch", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            self.assertEqual(len(db.claim_tasks(1)), 1)
            row = collector.parse_detail_text("200000001", self.hrefs[0], "iPhone 16", self.detail)
            db.store_record(run, row)
            self.assertEqual(db.stats()["captured"], 1)
            self.assertIsNone(db.conn.execute("SELECT classification FROM complaints WHERE complaint_id='200000001'").fetchone()[0])
            db.close()

    def test_raw_export_contains_only_captured_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.store(root)
            run = db.start_run("fetch", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            db.claim_tasks(1)
            db.store_raw_detail(run, "200000001", self.hrefs[0], "iPhone 16", self.detail, "企业已回复", "公开回复")
            collector.export_raw(db, root / "out", run, {"safe": True})
            output = next((root / "out" / "raw_batches").glob("*.jsonl"))
            row = json.loads(output.read_text(encoding="utf-8").strip())
            self.assertEqual(row["complaint_id"], "200000001")
            self.assertNotIn("model", row)
            self.assertNotIn("complaint_date", row)
            self.assertIn("page_text", row)
            db.close()

    def test_reset_raw_state_preserves_urls_and_progress_but_requeues_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("fetch", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            db.update_progress("iPhone16", 3, 1)
            db.claim_tasks(1)
            db.store_raw_detail(run, "200000001", self.hrefs[0], "iPhone 16", self.detail, "", "")
            self.assertEqual(db.reset_raw_state(), 1)
            complaint = db.conn.execute("SELECT url,body,collected_at FROM complaints WHERE complaint_id='200000001'").fetchone()
            self.assertEqual((complaint["url"], complaint["body"], complaint["collected_at"]), (self.hrefs[0], None, None))
            task = db.conn.execute("SELECT status,attempts FROM tasks WHERE complaint_id='200000001'").fetchone()
            self.assertEqual((task["status"], task["attempts"]), ("queued", 0))
            self.assertEqual(db.conn.execute("SELECT confirmed_page FROM query_progress WHERE keyword='iPhone16'").fetchone()[0], 3)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM raw_details").fetchone()[0], 0)
            db.close()

    def test_dual_batch_allocation_is_disjoint_and_alternates_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("discover", {})
            for number in range(5):
                complaint_id = f"2000000{number}"
                db.add_candidate(run, "iPhone16", complaint_id, f"https://tousu.sina.com.cn/complaint/view/{complaint_id}/")
            batches = db.allocate_detail_batches(["blackcat-control", "blackcat2-control"], 2, 6, {"safe": True})
            self.assertEqual([row["profile_name"] for row in batches], ["blackcat-control", "blackcat2-control", "blackcat-control"])
            self.assertEqual([row["batch_number"] for row in batches], [1, 2, 3])
            assigned = db.conn.execute("SELECT COUNT(*) FROM detail_batch_tasks").fetchone()[0]
            unique_ids = db.conn.execute("SELECT COUNT(DISTINCT complaint_id) FROM detail_batch_tasks").fetchone()[0]
            self.assertEqual((assigned, unique_ids, db.stats()["assigned"]), (5, 5, 5))
            db.close()

    def test_dual_batch_recovery_requeues_unfinished_tasks_without_touching_captured(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            run = db.start_run("discover", {})
            for number in range(2):
                complaint_id = f"2000000{number}"
                db.add_candidate(run, "iPhone16", complaint_id, f"https://tousu.sina.com.cn/complaint/view/{complaint_id}/")
            batch = db.allocate_detail_batches(["blackcat-control", "blackcat2-control"], 2, 6, {"safe": True})[0]
            db.begin_detail_batch(batch["batch_id"])
            task = db.claim_detail_batch_task(batch["batch_id"])
            db.store_raw_detail(batch["run_id"], task["complaint_id"], task["url"], "title", "body", "", "", batch_id=batch["batch_id"])
            self.assertEqual(db.recover_open_detail_batches(), 1)
            statuses = [row[0] for row in db.conn.execute("SELECT status FROM tasks ORDER BY complaint_id")]
            self.assertEqual(statuses, ["captured", "retryable_failed"])
            db.close()

    def test_dual_discovery_claims_distinct_keywords_in_config_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            keywords = ["iPhone 16", "iPhone16", "苹果16"]
            db.progress(keywords[0])
            db.mark_progress_complete_without_regression(keywords[0], "done")
            run = db.start_run("dual-discover", {})
            first = db.claim_query_assignment(run, "blackcat-control", keywords)
            second = db.claim_query_assignment(run, "blackcat2-control", keywords)
            self.assertEqual((first["keyword"], second["keyword"]), ("iPhone16", "苹果16"))
            self.assertNotEqual(first["assignment_id"], second["assignment_id"])
            db.close()

    def test_dual_discovery_recovery_preserves_confirmed_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.store(Path(tmp))
            db.update_progress("iPhone16", 23, 227)
            run = db.start_run("dual-discover", {})
            assignment = db.claim_query_assignment(run, "blackcat-control", ["iPhone16"])
            self.assertEqual(assignment["status"], "running")
            self.assertEqual(db.recover_open_query_assignments(), 1)
            progress = db.progress("iPhone16")
            recovered = db.conn.execute(
                "SELECT status FROM query_assignments WHERE assignment_id=?", (assignment["assignment_id"],)
            ).fetchone()
            self.assertEqual((progress["confirmed_page"], progress["status"], recovered["status"]), (23, "pending", "interrupted"))
            db.close()

    def test_url_export_is_globally_deduplicated_and_keeps_all_terms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = self.store(root)
            run = db.start_run("dual-discover", {})
            db.add_candidate(run, "iPhone16", "200000001", self.hrefs[0])
            db.add_candidate(run, "苹果16", "200000001", self.hrefs[0])
            output, manifest = collector.export_urls(db, root / "out", run, {"safe": True})
            rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["matched_terms"], ["iPhone16", "苹果16"])
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["record_count"], 1)
            db.close()

    def test_dual_discover_command_defaults_to_eight_seconds(self):
        args = collector.build_parser().parse_args(
            ["dual-discover", "--profiles", "blackcat-control,blackcat2-control", "--until-complete"]
        )
        self.assertEqual((args.command, args.min_interval, args.until_complete), ("dual-discover", 8, True))


if __name__ == "__main__":
    unittest.main()
