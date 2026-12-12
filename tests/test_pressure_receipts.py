"""Actual compress-logs and job-sweep partial receipts must propagate incomplete status."""
from unittest import mock

from helpers import Home
from trimreaper import clean, core


class PartialReceipts(Home):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}),
                      mock.patch.object(core, "reap_process_table", return_value={"files": [], "commands": []})):
            patch.start()
            self.addCleanup(patch.stop)

    def make_idle_logs(self, *names):
        root = self.home / "logs"
        root.mkdir(parents=True, exist_ok=True)
        paths = []
        for name in names:
            path = self.put(root, name, b"x" * (256 * 1024))
            paths.append(path)
        self.age(root, 5)
        return root, paths

    def test_compress_timeout_in_final_batch_marks_deferred_and_incomplete(self):
        root, _ = self.make_idle_logs("a.log", "b.log")
        policy = {"compressLogsIdleDays": 2, "compressLogsRoots": [str(root)], "compressLogsMode": "apfs"}
        clock = [1000.0]

        def fake_worker(tool, path, info, deadline):
            clock[0] = deadline + 1.0
            return "timeout"

        with mock.patch.object(clean, "clean_compress_tool", return_value="/usr/bin/afsctool"), \
                mock.patch.object(clean, "clean_free", return_value=17 << 30), \
                mock.patch.object(clean.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(clean, "clean_compress_one", side_effect=fake_worker) as worker:
            receipt = clean.clean_compress({"compress-logs"}, False, policy)

        self.assertEqual(worker.call_count, 1)
        self.assertEqual(receipt["planned"], 2)
        self.assertEqual(receipt["files"], 0)
        self.assertEqual(receipt["kept"], {"timeout": 1})
        self.assertEqual(receipt["errors"], [])
        self.assertEqual(receipt.get("deferred"), 1)
        self.assertEqual(receipt.get("incomplete"), "compress-timeout")
        self.assertIs(clean.clean_pass_incomplete({"compress": receipt}), True)

    def test_compress_timeout_on_single_file_marks_incomplete_without_tail(self):
        root, _ = self.make_idle_logs("only.log")
        policy = {"compressLogsIdleDays": 2, "compressLogsRoots": [str(root)], "compressLogsMode": "apfs"}
        clock = [1000.0]

        with mock.patch.object(clean, "clean_compress_tool", return_value="/usr/bin/afsctool"), \
                mock.patch.object(clean, "clean_free", return_value=17 << 30), \
                mock.patch.object(clean.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(clean, "clean_compress_one", return_value="timeout"):
            receipt = clean.clean_compress({"compress-logs"}, False, policy)

        self.assertEqual(receipt["planned"], 1)
        self.assertEqual(receipt["kept"], {"timeout": 1})
        self.assertEqual(receipt.get("incomplete"), "compress-timeout")
        self.assertIs(clean.clean_pass_incomplete({"compress": receipt}), True)
        self.assertIs(clean.clean_pass_incomplete({"compress": {"kept": {"timeout": 1}}}), True)

    def test_compress_deadline_after_success_in_final_batch_counts_unvisited_tail(self):
        root, _ = self.make_idle_logs("a.log", "b.log")
        policy = {"compressLogsIdleDays": 2, "compressLogsRoots": [str(root)], "compressLogsMode": "apfs"}
        clock = [1000.0]

        def slow_success(tool, path, info, deadline):
            clock[0] = deadline + 1.0
            return None

        with mock.patch.object(clean, "clean_compress_tool", return_value="/usr/bin/afsctool"), \
                mock.patch.object(clean, "clean_free", return_value=17 << 30), \
                mock.patch.object(clean.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(clean, "clean_compress_one", side_effect=slow_success) as worker:
            receipt = clean.clean_compress({"compress-logs"}, False, policy)

        self.assertEqual(worker.call_count, 1)
        self.assertEqual(receipt["files"], 1)
        self.assertEqual(receipt.get("deferred"), 1)
        self.assertIs(clean.clean_pass_incomplete({"compress": receipt}), True)

    def test_job_sweep_propagates_incomplete_scan_and_unreadable_cache_before_continue(self):
        self.add_job("J-0100", status="done", finished_ago=10 * 86400)
        checkout = self.home / "checkout-J-0100"
        checkout.mkdir()
        clones = [(str(checkout), ["J-0100"])]
        rung = clean.clean_profile({}, 4)

        for label, notes, expected_prefix in (
            ("scan-incomplete", [f"scan incomplete: {checkout}"], "job-scan-incomplete:J-0100"),
            ("cache-unreadable", [f"unreadable: {core.reap_cache_root() / 'J-0100'}"], "job-cache-unreadable:J-0100"),
            ("clean-empty", [], None),
        ):
            with self.subTest(label=label), \
                    mock.patch.object(clean, "reap_clone_roots", return_value=clones), \
                    mock.patch.object(clean, "reap_live_snapshot", return_value=(set(), {})), \
                    mock.patch.object(clean, "reap_blocker_index", return_value={}), \
                    mock.patch.object(clean, "reap_job_blocker", return_value=None), \
                    mock.patch.object(clean, "reap_job_items", return_value=([], notes)):
                swept = clean.clean_job_sweep(rung, False, "run-test")

                self.assertEqual(swept["jobs"], 0)
                self.assertEqual(swept["items"], 0)
                self.assertEqual(swept["errors"], [])
                self.assertEqual(swept["incomplete"], expected_prefix)
                projected = {"rungs": [{"jobs": {k: swept[k] for k in ("jobs", "items", "removedBytes", "incomplete")}}]}
                self.assertIs(clean.clean_pass_incomplete(projected), expected_prefix is not None)

    def test_real_producer_receipts_retry_at_600s_for_zero_and_small_positive_removals(self):
        self.add_job("J-0100", status="done", finished_ago=10 * 86400)
        checkout = self.home / "checkout-J-0100"
        checkout.mkdir()
        clones = [(str(checkout), ["J-0100"])]
        rung = clean.clean_profile({}, 4)

        with mock.patch.object(clean, "reap_clone_roots", return_value=clones), \
                mock.patch.object(clean, "reap_live_snapshot", return_value=(set(), {})), \
                mock.patch.object(clean, "reap_blocker_index", return_value={}), \
                mock.patch.object(clean, "reap_job_blocker", return_value=None), \
                mock.patch.object(core, "reap_scan_clone", return_value=([], True)):
            swept = clean.clean_job_sweep(rung, False, "run-test")

        root, _ = self.make_idle_logs("a.log", "b.log")
        compress_policy = {"compressLogsIdleDays": 2, "compressLogsRoots": [str(root)], "compressLogsMode": "apfs"}
        clock = [1000.0]

        def timeout_worker(tool, path, info, deadline):
            clock[0] = deadline + 1.0
            return "timeout"

        with mock.patch.object(clean, "clean_compress_tool", return_value="/usr/bin/afsctool"), \
                mock.patch.object(clean, "clean_free", return_value=17 << 30), \
                mock.patch.object(clean.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(clean, "clean_compress_one", side_effect=timeout_worker):
            compressed = clean.clean_compress({"compress-logs"}, False, compress_policy)

        policy = {"cleanAtPercent": 80, "cleanToPercent": 70}
        disk = {"usedBytes": 83 << 30, "freeBytes": 17 << 30}
        job_proj = {k: swept[k] for k in ("jobs", "items", "removedBytes", "incomplete")}
        cases = (
            ("job-scan-incomplete", {"rungs": [{"name": "routine", "done": 0, "removedBytes": 0, "goalMet": False, "jobs": job_proj}]}),
            ("compress-timeout", {"rungs": [{"name": "routine", "done": 0, "removedBytes": 0, "goalMet": False}], "compress": compressed}),
        )
        for name, extra in cases:
            for removed in (0, 4096):
                out = {
                    "summary": {"done": int(removed > 0), "removedBytes": removed, "freedBytes": removed},
                    "diskAfter": disk, "goalMet": False, "remainingBytes": 13 << 30, "errors": [],
                    **extra,
                }
                with self.subTest(case=name, removed=removed), core.db() as conn, \
                        mock.patch.object(clean, "disk_state", return_value=disk), \
                        mock.patch.object(clean, "now", return_value=1000) as now_mock, \
                        mock.patch.object(clean, "clean_pass", return_value=out):
                    with mock.patch.object(clean, "clean_auto_observe", return_value="pressure"):
                        clean.clean_auto(conn, policy, [], [], "1")
                    self.assertIs(clean.clean_auto_state(conn).get("incomplete"), True)
                    now_mock.return_value = 1599
                    self.assertIsNone(clean.clean_auto_observe(conn, policy, disk, "1"))
                    now_mock.return_value = 1600
                    self.assertEqual(clean.clean_auto_observe(conn, policy, disk, "1"), "pressure")
