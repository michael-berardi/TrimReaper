"""0.31.0 fixes: audit pass-2 refinement, interruptedExpiryDays in clean_job_claims and clean_coord_gates,
expanded generic dev/temp cache rules, and dead Unix socket handling during finished-job offload."""
from __future__ import annotations

import os
import socket
import stat
import time
import unittest
from pathlib import Path
from unittest import mock

from trimreaper import audit, clean, core, offload

from helpers import Home


class AuditRefinementTests(Home):
    def test_pass2_refines_roots_that_hit_time_budget_in_pass1(self):
        big = self.home / "big-root"
        self.put(big, "data.bin", b"x" * 8192)
        calls = {}

        def fake_bounded_size(path: str, deadline: float, entry_limit: int = audit.PER_ROOT_ENTRY_LIMIT, shared=None) -> dict:
            calls[path] = calls.get(path, 0) + 1
            if path == str(big) and calls[path] == 1:
                return {"bytes": 1024, "complete": False, "reason": "time-budget", "entries": 10, "opaque": [], "prunedProtected": 0}
            return {"bytes": 8192, "complete": True, "reason": None, "entries": 2, "opaque": [], "prunedProtected": 0}

        with mock.patch.object(audit, "_candidate_targets", return_value=[(str(big), "home")]), \
             mock.patch.object(audit, "_bounded_size", side_effect=fake_bounded_size):
            report = audit.run_audit(min_mb=0, budget_seconds=10, top=10)

        self.assertEqual(calls[str(big)], 2)
        self.assertEqual(report["accounting"]["incompleteRootCount"], 0)
        self.assertEqual(report["topHogs"][0]["bytes"], 8192)
        self.assertTrue(report["topHogs"][0]["complete"])


class InterruptedExpiryClaimTests(Home):
    core_disk_percent = 50

    def test_clean_job_claims_ignores_expired_interrupted_but_keeps_recent_interrupted(self):
        expired_dir = self.home / ".cache" / "agent-scratch" / "expired-task"
        recent_dir = self.home / ".cache" / "agent-scratch" / "recent-task"
        self.put(expired_dir, "a.txt", b"a")
        self.put(recent_dir, "b.txt", b"b")
        now = time.time()
        old_ts = now - 20 * 86400
        recent_ts = now - 1 * 86400

        import json
        with core.db() as conn:
            conn.execute(
                "INSERT INTO jobs (id, status, cwd, created_at, started_at, finished_at, meta) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("J-9101", "interrupted", str(expired_dir), old_ts, old_ts, old_ts, json.dumps({"interrupted": {"at": old_ts}})),
            )
            conn.execute(
                "INSERT INTO jobs (id, status, cwd, created_at, started_at, finished_at, meta) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("J-9102", "interrupted", str(recent_dir), recent_ts, recent_ts, recent_ts, json.dumps({"interrupted": {"at": recent_ts}})),
            )
            conn.commit()

        # Expired interrupted job (20d > 7d default) does NOT block clean_job_claims
        clean.clean_job_claims(str(expired_dir))

        # Recent interrupted job (1d < 7d default) MUST still block
        with self.assertRaises(core.ReapRefused) as ctx:
            clean.clean_job_claims(str(recent_dir))
        self.assertEqual(str(ctx.exception), "declared-by-unfinished-job:J-9102")

    def test_clean_coord_gates_allows_expired_interrupted_and_blocks_recent_or_unknown(self):
        job_dir = self.home / ".cache" / "coord-test" / "J-9201"
        out_dir = job_dir / "node_modules"
        self.put(job_dir, "package.json", b"{}")
        self.put(out_dir, "pkg.js", b"x")
        old_ts = time.time() - 15 * 86400
        os.utime(out_dir / "pkg.js", (old_ts, old_ts))
        os.utime(out_dir, (old_ts, old_ts))
        os.utime(job_dir, (old_ts, old_ts))

        entry = {
            "name": "coordinator-outputs",
            "path": str(out_dir),
            "root": str(job_dir),
            "job": "J-9201",
            "jobDir": str(job_dir),
            "command": ["fake"],
            "listCommand": None,
        }

        # Recent interrupted -> refused
        with mock.patch.object(clean, "clean_coord_status", return_value=("interrupted", time.time() - 3600, None)), \
             mock.patch.object(clean, "reap_holders"):
            with self.assertRaises(core.ReapRefused) as ctx:
                clean.clean_coord_gates(entry, table={})
            self.assertEqual(str(ctx.exception), "job-live:interrupted")

        # Unknown active timestamp -> fail closed
        with mock.patch.object(clean, "clean_coord_status", return_value=("interrupted", None, None)), \
             mock.patch.object(clean, "reap_holders"):
            with self.assertRaises(core.ReapRefused) as ctx:
                clean.clean_coord_gates(entry, table={})
            self.assertEqual(str(ctx.exception), "job-live:interrupted")

        # Expired interrupted (15d > 7d default) -> allowed
        with mock.patch.object(clean, "clean_coord_status", return_value=("interrupted", old_ts, None)), \
             mock.patch.object(clean, "reap_holders"):
            clean.clean_coord_gates(entry, table={})


class CacheRuleCoverageTests(unittest.TestCase):
    def test_chrome_for_testing_helper_not_blocked_by_regular_chrome(self):
        spec = next(c for c in clean.CLEAN_DARWIN_USER_CACHES if c["name"] == "com.google.chrome.for.testing.helper")
        self.assertNotIn("chrome", spec["busy"])
        self.assertIn("google chrome for testing", spec["busy"])

    def test_dev_tool_caches_include_claude_cli_codex_and_npx(self):
        tools = {c["tool"]: c for c in clean.CLEAN_DEV_TOOL_CACHES}
        self.assertIn("claude-cli", tools)
        self.assertIn("codex-cache", tools)
        self.assertIn("npm-npx", tools)
        self.assertIn((".npm", "_npx"), tools["npm-npx"]["paths"])

    def test_temp_build_regex_matches_tsx_uid_dir(self):
        self.assertIsNotNone(clean.CLEAN_TEMP_BUILD.match("tsx-501"))
        self.assertIsNone(clean.CLEAN_TEMP_BUILD.match("tsx-abc"))


def _make_dead_socket(sock_path: Path) -> None:
    """Create a dead AF_UNIX socket safely under macOS's 104-byte sun_path limit."""
    prev = os.getcwd()
    try:
        os.chdir(sock_path.parent)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(sock_path.name)
        finally:
            s.close()
    finally:
        os.chdir(prev)


class OffloadDeadSocketTests(Home):
    def test_finished_job_with_dead_unix_socket_offloads_cleanly_while_non_job_refuses(self):
        overflow = self.home / "overflow-vol"
        overflow.mkdir()
        job_root = self.home / ".cache" / "ut-coordinator"
        done_job = job_root / "J-9301"
        self.put(done_job, "evidence/report.txt", b"hello" * 500)
        sock_path = done_job / "evidence" / "s"
        _make_dead_socket(sock_path)
        self.assertTrue(stat.S_ISSOCK(os.lstat(sock_path).st_mode))

        # Backdate files so quiet check passes
        old = time.time() - 7200
        for p in (done_job / "evidence" / "report.txt", done_job / "evidence", done_job):
            os.utime(p, (old, old))

        stats = offload.tree_stats(done_job)
        self.assertEqual(stats["special"], "socket")

        # 1. Finished job -> allowed with skipSockets=True
        item_done = {
            "path": done_job,
            "dest": overflow / "home" / ".cache" / "ut-coordinator" / "J-9301",
            "owner": "J-9301",
            "jobs": True,
            "quiet": 3600,
            "minBytes": 0,
            "parent": None,
            "reads": "noatime",
            "bytes": stats["bytes"],
            "stats": stats,
        }
        future_now = time.time() + 7200
        with mock.patch.object(core, "reap_holders"):
            kept = offload.refusal(item_done, stats, {}, future_now, {"J-9301": "done"})
        self.assertIsNone(kept)
        self.assertTrue(item_done.get("skipSockets"))

        # Move succeeds and copies real files while skipping dead socket
        with mock.patch.object(core, "reap_holders"), \
             mock.patch.object(core, "reap_process_table", return_value={}):
            res = offload.move_one(item_done, dry_run=False, cfg=None)
        self.assertTrue(res["moved"])
        self.assertTrue(done_job.is_symlink())
        self.assertEqual((item_done["dest"] / "evidence" / "report.txt").read_bytes(), b"hello" * 500)
        self.assertFalse((item_done["dest"] / "evidence" / "s").exists())

        # 2. Non-job folder with socket -> still refused
        non_job = self.home / ".cache" / "plain-sock"
        self.put(non_job, "a.txt", b"a" * 500)
        _make_dead_socket(non_job / "s")
        os.utime(non_job / "a.txt", (old, old))
        os.utime(non_job, (old, old))
        stats2 = offload.tree_stats(non_job)
        item_plain = {
            "path": non_job,
            "dest": overflow / "plain-sock",
            "owner": "plain-sock",
            "jobs": False,
            "quiet": 3600,
            "minBytes": 0,
            "parent": None,
            "reads": "noatime",
        }
        kept2 = offload.refusal(item_plain, stats2, {}, future_now, {})
        self.assertEqual(kept2, "special-file:socket")

        # 3. Finished job with FIFO -> still refused
        fifo_job = job_root / "J-9302"
        self.put(fifo_job, "a.txt", b"a" * 500)
        os.mkfifo(fifo_job / "pipe")
        stats3 = offload.tree_stats(fifo_job)
        self.assertEqual(stats3["special"], "fifo")
        item_fifo = {
            "path": fifo_job,
            "dest": overflow / "J-9302",
            "owner": "J-9302",
            "jobs": True,
            "quiet": 3600,
            "minBytes": 0,
            "parent": None,
            "reads": "noatime",
        }
        kept3 = offload.refusal(item_fifo, stats3, {}, future_now, {"J-9302": "done"})
        self.assertEqual(kept3, "special-file:fifo")


if __name__ == "__main__":
    unittest.main()
