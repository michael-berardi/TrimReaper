"""Loose files directly in the agent-scratch root expire like the folders beside them (0.31.7)."""
import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import Home
from trimreaper import core


class LooseScratchFiles(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def setUp(self):
        super().setUp()
        self.root = self.home / ".cache" / "agent-scratch"

    def loose(self, name, days=20.0):
        path = self.put(self.root, name)
        self.age(path, days)
        return path

    def reap(self, *args):
        return self.cli("reap", "--scratch", *args)["looseFiles"]

    def test_quiet_files_go_and_recent_ones_stay(self):
        old, fresh = self.loose("build.log"), self.loose("today.log", 0)
        out = self.reap()
        self.assertEqual((out["files"], out["due"], out["deleted"]), (2, 1, 1), out)
        self.assertGreater(out["reclaimedBytes"], 0)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_the_window_is_the_policy_and_zero_keeps_everything(self):
        path = self.loose("two-days.log", 2)
        self.assertEqual(self.reap()["due"], 0)
        self.cli("policy-set", "evidenceExpiryDays=0")
        self.assertEqual(self.reap()["due"], 0)
        self.cli("policy-set", "evidenceExpiryDays=1")
        self.assertEqual(self.reap()["deleted"], 1)
        self.assertFalse(path.exists())

    def test_dry_run_and_status_remove_nothing(self):
        path = self.loose("build.log")
        out = self.reap("--dry-run")
        self.assertEqual((out["wouldDelete"], out["deleted"]), (1, 0), out)
        self.assertEqual(self.cli("status")["agentScratchFiles"]["due"], 1)
        self.assertTrue(path.exists())

    def test_links_hidden_and_protected_names_stay(self):
        target = self.put(self.home, "keep/target.txt")
        self.age(target, 20)
        kept = [self.loose(".metadata_never_index"), self.loose(".env.local")]
        link = self.root / "link"
        link.symlink_to(target)
        self.assertEqual(self.reap()["files"], 0)
        self.assertTrue(all(p.exists() for p in kept) and link.is_symlink() and target.exists())

    def test_a_marker_on_the_root_keeps_its_files(self):
        path = self.loose("build.log")
        (self.root / ".ut-retention-evidence").touch()
        self.assertEqual(self.reap()["deleted"], 0)
        self.assertTrue(path.exists())

    def test_a_file_an_unfinished_job_declares_stays(self):
        path, other = self.loose("brief.md"), self.loose("other.md")
        self.add_job("J-0041", path, status="parked")
        out = self.reap()
        self.assertEqual(out["kept"], [{"path": str(path), "reason": "claimed-by:J-0041(parked)"}])
        self.assertTrue(path.exists())
        self.assertFalse(other.exists())

    def test_an_open_file_stays(self):
        path = self.loose("held.log")
        with open(path, "rb") as handle:
            child = subprocess.Popen([sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=(handle.fileno(),))
        try:
            child.stdout.readline()
            out = self.reap()
        finally:
            child.communicate(b"")
        self.assertTrue(path.exists(), out)
        self.assertTrue(out["kept"][0]["reason"].startswith("in-use:"), out)

    def test_a_file_rewritten_after_the_listing_stays(self):
        path = self.loose("busy.log")
        real = core.reap_process_table

        def rewrite():
            path.write_bytes(b"new work")
            return real()
        with mock.patch.object(core, "reap_process_table", rewrite):
            out = self.reap()
        self.assertEqual(out["kept"][0]["reason"], "changed-since-listed", out)
        self.assertEqual(path.read_bytes(), b"new work")

    def test_no_receipt_no_removal(self):
        path = self.loose("build.log")
        with mock.patch.object(core, "reap_receipt", side_effect=core.ReapRefused("receipt-unavailable:test")), \
                self.assertRaises(core.ReapRefused):
            core.reap_scratch_files(False)
        self.assertTrue(path.exists())

    def test_the_tick_expires_them(self):
        path = self.loose("build.log")
        out = self.cli("tick")
        self.assertIn("expired-scratch-files", str(out))
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
