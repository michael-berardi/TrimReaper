"""A dead cleanup owner is auto-acknowledged only when it wrote no receipt (regression: a failed final note left 'started' and
the dead-owner path acknowledged a run that had already written plan receipts)."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from trimreaper import core


def _dead_pid() -> int:
    # A pid that is not alive: spawn and reap a short child, then reuse its number (no live owner remains).
    import subprocess
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


class DeadOwnerReceipts(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="trimreaper-receipts-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(core, "reap_receipt_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.previous = {"pid": _dead_pid(), "run": "run-dead", "scope": "scope"}

    def _receipt(self, run):
        line = {"v": 2, "phase": "plan", "cleanupOwnerRun": run, "path": "synthetic-placeholder"}
        (self.dir / "receipts-20261031.jsonl").write_text(json.dumps(line) + "\n")

    def test_dead_owner_without_receipts_is_auto_acknowledged(self):
        self.assertIsNotNone(core.reap_dead_owner_note(self.previous, "started"))

    def test_dead_owner_with_a_plan_receipt_is_never_auto_acknowledged(self):
        self._receipt("run-dead")
        self.assertIsNone(core.reap_dead_owner_note(self.previous, "started"))

    def test_a_receipt_for_another_run_does_not_block_the_auto_ack(self):
        self._receipt("run-other")
        self.assertIsNotNone(core.reap_dead_owner_note(self.previous, "started"))

    def test_unreadable_receipts_fail_closed(self):
        (self.dir / "receipts-20261031.jsonl").mkdir()  # a directory where a receipt file should be: open() fails
        self.assertIsNone(core.reap_dead_owner_note(self.previous, "started"))

    def test_a_torn_fragment_does_not_name_a_run(self):
        (self.dir / "receipts-20261031.jsonl").write_text('{"cleanupOwnerRun": "run-dead", "pa\n')
        self.assertIsNotNone(core.reap_dead_owner_note(self.previous, "started"))

    def _result(self, run, outcome, path):
        line = {"v": 2, "phase": "result", "outcome": outcome, "cleanupOwnerRun": run, "path": path}
        with (self.dir / "receipts-20261124.jsonl").open("a") as handle:
            handle.write(json.dumps(line) + "\n")

    def test_killed_started_run_with_receipts_gets_a_generated_report(self):
        self.previous["run"] = "a701f519f965"
        self._result("a701f519f965", "refused", "/home/x/J-1/kept")
        self._result("a701f519f965", "deleted", "/home/x/J-1/gone")
        generated = core.reap_dead_owner_report(self.previous, "started")
        self.assertIsNotNone(generated)
        text, summary = generated
        self.assertEqual((summary["deleted"], summary["retained"]), (1, 1))
        self.assertIsNone(core.reap_ack_report_problem("a701f519f965", text.encode()))

    def test_stopped_run_of_a_dead_owner_gets_a_generated_report(self):
        self.previous["run"] = "796f0bbd3e7c"
        self._result("796f0bbd3e7c", "refused", "/home/x/J-2/kept")
        generated = core.reap_dead_owner_report(self.previous, "stopped")
        self.assertIsNotNone(generated)
        self.assertIsNone(core.reap_ack_report_problem("796f0bbd3e7c", generated[0].encode()))
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "stopped", state="alive"))

    def test_stopped_run_with_a_partial_removal_waits_for_a_person(self):
        self.previous["run"] = "796f0bbd3e7d"
        self._result("796f0bbd3e7d", "partial", "/home/x/J-3/half")
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "stopped"))
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "started"))

    def test_stopped_run_whose_note_names_a_partial_cause_waits_for_a_person(self):
        self.previous.update(run="796f0bbd3e7e", outcome="partial:removal-error:OSError:ENOTEMPTY")
        self._result("796f0bbd3e7e", "refused", "/home/x/J-4/kept")
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "stopped"))

    def test_report_names_the_stop_reason(self):
        self.previous.update(run="796f0bbd3e7f", outcome="evidence-interrupted:J-4497:after-8-files")
        self._result("796f0bbd3e7f", "refused", "/home/x/J-5/kept")
        text, _ = core.reap_dead_owner_report(self.previous, "stopped")
        self.assertIn("Stop reason: evidence-interrupted:J-4497:after-8-files", text)

    def test_live_started_owner_is_never_reviewed(self):
        self.previous["run"] = "a701f519f965"
        self._result("a701f519f965", "refused", "/home/x/J-1/kept")
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "started", state="alive"))

    def test_unreadable_receipts_keep_a_started_run_for_a_person(self):
        (self.dir / "receipts-20261031.jsonl").mkdir()
        self.assertIsNone(core.reap_dead_owner_report(self.previous, "started"))


if __name__ == "__main__":
    unittest.main()
