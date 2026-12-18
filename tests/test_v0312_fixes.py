"""0.31.2 fixes: linked git worktrees in temp folders (shared stash/branch immunity + metadata prune),
batched process-table & wall-clock budget for small agent-leftovers temp directories,
largest-first compress-logs ordering, and updater download caches."""
from __future__ import annotations

import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from trimreaper import clean, core

from helpers import Home


class TempLinkedWorktreeTests(Home):
    """Linked git worktrees inside temp folders (e.g. /tmp/ultraterm-5-1-22) must not be blocked by
    stashes or unrelated unpushed branches in the main repository's shared .git directory."""

    def setUp(self):
        super().setUp()
        self.usertmp = self.home.parent / "usertmp"
        self.usertmp.mkdir(parents=True, exist_ok=True)
        self.remote = self.home.parent / "remote.git"
        self.repo = self.home / "dev" / "app"
        self.repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-q", str(self.remote)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "a.txt").write_text("hello\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(self.remote)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "push", "-qu", "origin", "main"], check=True)
        # Create a stash AND an unpushed local branch in the main repository.
        (self.repo / "a.txt").write_text("stashed work\n")
        subprocess.run(["git", "-C", str(self.repo), "stash", "push", "-qm", "main-repo-wip"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-qb", "local-wip"], check=True)
        (self.repo / "wip.txt").write_text("unpushed local branch\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "wip.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "local wip"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-q", "main"], check=True)

    def _run_agent_leftovers(self, dry_run=False):
        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(self.usertmp), 6)]), \
                mock.patch.object(clean, "clean_leftover_roots", return_value=[]), \
                mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}), \
                mock.patch.object(clean, "reap_holders", return_value=None):
            return clean.clean_pass(dry_run=dry_run, deep=False, only=["agent-leftovers"], escalate=False)

    def test_clean_pushed_linked_worktree_in_temp_passes_despite_main_stash_and_forgets_metadata(self):
        wt = self.usertmp / "app-release-1"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "release/1.0", str(wt), "origin/main"], check=True)
        self.age(wt, 2)
        out = self._run_agent_leftovers(dry_run=False)
        self.assertEqual(out["summary"]["done"], 1, out)
        self.assertFalse(wt.exists())
        # Main repo's stash and unpushed local branch are untouched.
        stashes = subprocess.check_output(["git", "-C", str(self.repo), "stash", "list"], text=True)
        self.assertIn("main-repo-wip", stashes)
        wt_list = subprocess.check_output(["git", "-C", str(self.repo), "worktree", "list"], text=True)
        self.assertNotIn("app-release-1", wt_list)

    def test_dirty_locked_and_unpushed_linked_worktrees_in_temp_stay_refused(self):
        # 1. Dirty linked worktree
        wt_dirty = self.usertmp / "app-dirty"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "--detach", str(wt_dirty), "origin/main"], check=True)
        (wt_dirty / "untracked.txt").write_text("unsaved\n")
        self.age(wt_dirty, 2)

        # 2. Locked linked worktree
        wt_locked = self.usertmp / "app-locked"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "--detach", str(wt_locked), "origin/main"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "worktree", "lock", str(wt_locked)], check=True)
        self.age(wt_locked, 2)

        # 3. Linked worktree with unpushed HEAD commit
        wt_unpushed = self.usertmp / "app-unpushed"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "feat/unpushed", str(wt_unpushed), "origin/main"], check=True)
        (wt_unpushed / "new.txt").write_text("only local\n")
        subprocess.run(["git", "-C", str(wt_unpushed), "add", "new.txt"], check=True)
        subprocess.run(["git", "-C", str(wt_unpushed), "commit", "-qm", "local commit"], check=True)
        self.age(wt_unpushed, 2)

        out = self._run_agent_leftovers(dry_run=True)
        by_name = {os.path.basename(i["path"]): i.get("keep", "") for i in out["items"]}
        self.assertIn("nested-git-dirty", by_name["app-dirty"])
        self.assertIn("nested-git-locked", by_name["app-locked"])
        self.assertIn("nested-git-unpushed", by_name["app-unpushed"])

    def test_standalone_repo_with_stash_in_temp_still_refused(self):
        clone = self.usertmp / "standalone-clone"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(clone), "config", "user.name", "Test"], check=True)
        (clone / "a.txt").write_text("local stash\n")
        subprocess.run(["git", "-C", str(clone), "stash", "push", "-qm", "must-keep"], check=True)
        self.age(clone, 2)
        out = self._run_agent_leftovers(dry_run=True)
        by_name = {os.path.basename(i["path"]): i.get("keep", "") for i in out["items"]}
        self.assertIn("nested-git-stash", by_name["standalone-clone"])


class SmallTempDirBatchAndBudgetTests(Home):
    def setUp(self):
        super().setUp()
        self.usertmp = self.home.parent / "usertmp"
        self.usertmp.mkdir(parents=True, exist_ok=True)

    def test_small_temp_dirs_batch_process_table_and_enforce_budget(self):
        dirs = []
        for idx in range(7):
            d = self.usertmp / f"carl-scratch-{idx}"
            self.put(d, "x.txt", b"hi")
            self.age(d, 2)
            dirs.append(d)

        table_calls = 0
        holder_tables = []

        def fake_table():
            nonlocal table_calls
            table_calls += 1
            return {"files": [], "commands": []}

        def fake_holders(path, root, table=None):
            holder_tables.append(table)

        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(self.usertmp), 6)]), \
                mock.patch.object(clean, "clean_leftover_roots", return_value=[]), \
                mock.patch.object(clean, "reap_process_table", side_effect=fake_table), \
                mock.patch.object(clean, "reap_holders", side_effect=fake_holders):
            out = clean.clean_pass(dry_run=False, deep=False, only=["agent-leftovers"], escalate=False)

        self.assertEqual(out["summary"]["done"], 7, out)
        # Planning takes 1 table + batched deletion takes 1 table (NOT 7 separate per-item probes).
        self.assertLessEqual(table_calls, 3)
        self.assertTrue(all(t is not None for t in holder_tables))
        for d in dirs:
            self.assertFalse(d.exists())

    def test_small_temp_dir_budget_defers_tail_without_stopping_pass(self):
        for idx in range(6):
            d = self.usertmp / f"carl-budget-{idx}"
            self.put(d, "x.txt", b"hi")
            self.age(d, 2)

        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(self.usertmp), 6)]), \
                mock.patch.object(clean, "clean_leftover_roots", return_value=[]), \
                mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}), \
                mock.patch.object(clean, "reap_holders", return_value=None), \
                mock.patch.object(clean, "CLEAN_SMALL_TEMP_DIR_SECONDS", 0.0):
            out = clean.clean_pass(dry_run=False, deep=False, only=["agent-leftovers"], escalate=False)

        # First tiny dir initializes timer and runs; remaining 5 hit budget 0.0 and defer cleanly.
        self.assertEqual(out["summary"]["done"], 1, out)
        self.assertFalse(out.get("stopped"))
        deferred = [i for i in out["items"] if i.get("keep") == "deferred:temp-dir-budget"]
        self.assertEqual(len(deferred), 5, out["items"])


class CompressOrderAndCachesTests(Home):
    def test_compress_logs_processes_largest_files_first(self):
        hist = self.home / ".agent-history"
        hist.mkdir(parents=True, exist_ok=True)
        (hist / "small.jsonl").write_text("a" * 150_000)
        (hist / "huge.jsonl").write_text("b" * 500_000)
        (hist / "medium.jsonl").write_text("c" * 300_000)
        seen_order = []

        def fake_worker(tool, path, info, deadline):
            seen_order.append(os.path.basename(path))
            return None

        later = time.time() + 10 * 86400
        with mock.patch.object(clean, "now", return_value=later), \
                mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}), \
                mock.patch.object(clean, "clean_compress_tool", return_value="/usr/bin/true"), \
                mock.patch.object(clean, "clean_compress_one", side_effect=fake_worker):
            out = clean.clean_compress({clean.CLEAN_COMPRESS_NAME}, False, {"compressLogsIdleDays": 2, "compressLogsRoots": [".agent-history"]})
        self.assertEqual(out["files"], 3)
        self.assertEqual(seen_order, ["huge.jsonl", "medium.jsonl", "small.jsonl"])

    def test_dev_tool_caches_include_updater_caches(self):
        tools = {spec["tool"]: spec for spec in clean.CLEAN_DEV_TOOL_CACHES}
        self.assertIn("gemini-updates", tools)
        self.assertIn("codex-sparkle", tools)


if __name__ == "__main__":
    unittest.main()


class CoordBatchFailClosedTests(Home):
    """When coordinatorJobListCommand fails or times out, planning must fail closed instead of
    falling through to an unbounded N+1 storm of per-job `job-get` subprocess calls."""

    def test_failed_batch_list_never_falls_back_to_n_plus_one_job_get(self):
        coord = self.home / ".cache" / "coord"
        coord.mkdir(parents=True)
        for idx in range(1, 6):
            proj = coord / f"J-{idx:04d}" / "app"
            self.put(proj, "package.json", b"{}")
            self.put(proj, "node_modules/pkg/index.js", b"x")
            self.age(coord / f"J-{idx:04d}", 1)
        calls_log = self.tmp / "coord-calls.log"
        script = self.tmp / "coord-fail"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"open({str(calls_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(1)\n"
        )
        script.chmod(0o755)
        self.write_config({
            "policy": {
                "coordinatorRoots": [str(coord)],
                "coordinatorJobCommand": [str(script), "job-get"],
                "coordinatorJobListCommand": [str(script), "list-jobs"],
            }
        })
        with mock.patch.object(clean, "clean_running", lambda: set()), \
                mock.patch.object(clean, "reap_process_table", lambda: {"byPid": {}, "cwds": {}, "opens": {}}), \
                mock.patch.object(core, "reap_process_table", lambda: {"byPid": {}, "cwds": {}, "opens": {}}), \
                mock.patch.object(clean, "reap_holders", lambda *a, **kw: None):
            planned = self.cli("clean", "--dry-run", "--only", "coordinator-outputs")
        self.assertEqual(planned["byRule"]["coordinator-outputs"]["candidates"], 0, planned)
        calls = calls_log.read_text().splitlines()
        self.assertEqual(calls, ["list-jobs"], f"expected single failed batch call with zero job-get fallbacks, got: {calls}")


class DependencyBinaryDedupeTests(Home):
    """Inside node_modules, APFS clonefile safely deduplicates Mach-O executables and co-located
    hardlink pairs (such as Cloudflare `workerd`), while keeping executables/Mach-O outside
    node_modules and partial external hardlinks strictly untouched."""

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_node_modules_macho_and_workerd_hardlink_pairs_dedupe_while_outside_stays_skipped(self):
        old = time.time() - 2 * 86400
        now_t = time.time() + clean.CLEAN_DEDUPE_MIN_AGE_SECONDS + 60
        payload = b"\xcf\xfa\xed\xfe" + os.urandom(64 * 1024 - 4)

        def write_bin(p: Path) -> Path:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)
            os.chmod(p, 0o755)
            os.utime(p, (old, old))
            return p

        # Two projects with workerd-style nlink=2 hardlink pairs inside node_modules
        nm_a = self.home / "dev" / "site-a" / "node_modules"
        nm_b = self.home / "dev" / "site-b" / "node_modules"
        a1 = write_bin(nm_a / "@cloudflare" / "workerd-darwin-arm64" / "bin" / "workerd")
        a2 = nm_a / "workerd" / "bin" / "workerd"
        a2.parent.mkdir(parents=True, exist_ok=True)
        os.link(a1, a2)

        b1 = write_bin(nm_b / "@cloudflare" / "workerd-darwin-arm64" / "bin" / "workerd")
        b2 = nm_b / "workerd" / "bin" / "workerd"
        b2.parent.mkdir(parents=True, exist_ok=True)
        os.link(b1, b2)

        # Partial hardlink: one link inside node_modules, sibling link outside -> must NOT be touched
        nm_c = self.home / "dev" / "site-c" / "node_modules"
        c1 = write_bin(nm_c / "@cloudflare" / "workerd-darwin-arm64" / "bin" / "workerd")
        c_outside = self.home / "dev" / "outside-workerd"
        os.link(c1, c_outside)

        # Plain Mach-O executable outside node_modules -> must STILL be skipped
        ext_a = write_bin(self.home / "dev" / "bin-a" / "tool")
        ext_b = write_bin(self.home / "dev" / "bin-b" / "tool")

        b1_ino_before, b2_ino_before = os.lstat(b1).st_ino, os.lstat(b2).st_ino
        c1_ino_before = os.lstat(c1).st_ino
        ext_b_ino_before = os.lstat(ext_b).st_ino

        roots = [str(nm_a), str(nm_b), str(nm_c), str(self.home / "dev" / "bin-a"), str(self.home / "dev" / "bin-b")]
        plan = clean.clean_dedupe_run(roots, dry_run=True, at=now_t)
        self.assertEqual(plan["files"], 2, plan)
        self.assertEqual(plan["bytes"], len(payload), plan)

        done = clean.clean_dedupe_run(roots, dry_run=False, at=now_t, held=lambda _p: False)
        self.assertEqual(done["errors"], [], done)
        self.assertEqual(done["files"], 2, done)
        self.assertEqual(done["bytes"], len(payload), done)

        # Duplicate workerd pair in site-b was swapped onto APFS clones sharing extents with site-a
        self.assertNotEqual(os.lstat(b1).st_ino, b1_ino_before)
        self.assertNotEqual(os.lstat(b2).st_ino, b2_ino_before)
        self.assertEqual(os.lstat(b1).st_mode & 0o777, 0o755)
        self.assertEqual(os.lstat(b2).st_mode & 0o777, 0o755)
        self.assertEqual(b1.read_bytes(), payload)
        self.assertEqual(b2.read_bytes(), payload)
        self.assertEqual(clean.clean_dedupe_private_bytes(str(b1)), 0)
        self.assertEqual(clean.clean_dedupe_private_bytes(str(b2)), 0)

        # Partial external hardlink and outside-node_modules binaries stay untouched
        self.assertEqual(os.lstat(c1).st_ino, c1_ino_before)
        self.assertEqual(os.lstat(ext_b).st_ino, ext_b_ino_before)

        # Re-running dedupe sees 0 new files and counts them as alreadyShared
        again = clean.clean_dedupe_run(roots, dry_run=False, at=now_t, held=lambda _p: False)
        self.assertEqual((again["files"], again["bytes"]), (0, 0), again)


class SteakPiCleanWalkTests(Home):
    """Untracked root .steak-pi/ agent state must not falsely mark clean repos dirty, while real
    untracked files outside .steak-pi/ still refuse."""

    def test_root_steak_pi_ignored_while_real_untracked_stays_dirty(self):
        repo = self.home / "dev" / "clean-app"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "README.md").write_text("ok\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

        self.put(repo, ".steak-pi/snaps/snap-1.json", b"{}")
        code, out = core.reap_git_clean_closed(str(repo))
        self.assertEqual((code, out), (0, ""))

        self.put(repo, "wip.txt", b"unsaved")
        code, out = core.reap_git_clean_closed(str(repo))
        self.assertEqual(code, 0)
        self.assertTrue(out.strip(), "real untracked source file must still report dirty")
