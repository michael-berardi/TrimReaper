"""Tests for 0.28.7 leak-reclaim rules:
1. Idle $TMPDIR/tmp*/coord copies (older than 2 days, no open handles).
2. Orphaned Chrome-headless scoped_dir* profiles/caches (older than 2 days, no open handles).
3. Blocked uv cache prune fallback for unused archive-v0 entries (older than 3 days, no open handles).
"""
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import clean


class DiskLeakRulesTest(Home):
    def setUp(self):
        super().setUp()
        self.user_tmp = self.tmp / "user-tmp"
        self.user_tmp.mkdir()
        self.shared_tmp = self.tmp / "shared-tmp"
        self.shared_tmp.mkdir()

    def age_hours(self, path: Path, hours: float) -> None:
        stamp = time.time() - hours * 3600
        for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
            for name in files + dirs:
                os.utime(os.path.join(root, name), (stamp, stamp), follow_symlinks=False)
        os.utime(path, (stamp, stamp), follow_symlinks=False)

    def run_target(self, target: str, dry_run: bool = False, extra_running: set[str] | None = None):
        running = set(extra_running or ())
        with mock.patch.object(clean, "clean_running", return_value=running), \
                mock.patch.object(clean, "clean_installed", return_value=None):
            return clean.clean_pass(only=[target], dry_run=dry_run, escalate=False)

    # ---- 1. Idle $TMPDIR/tmp*/coord copies (>48h, no open handles) ----

    def test_idle_tmpdir_coord_copy_removed_after_48h_while_recent_and_held_stay(self):
        old_coord = self.put(self.user_tmp, "tmpAAAA/coord/coordinator.sqlite3", b"x" * 4096).parents[1]
        recent_coord = self.put(self.user_tmp, "tmpBBBB/coord/coordinator.sqlite3", b"x" * 4096).parents[1]
        held_coord = self.put(self.user_tmp, "tmpCCCC/coord/coordinator.sqlite3", b"x" * 4096).parents[1]
        generic_50h = self.put(self.user_tmp, "tmpDDDD/other/data.bin", b"x" * 4096).parents[1]

        self.age_hours(old_coord, 50)
        self.age_hours(recent_coord, 36)
        self.age_hours(held_coord, 50)
        self.age_hours(generic_50h, 50)  # no coord/ dir -> keeps 72h user temp window

        table = {"files": [("4242", "python3", "reg", str(held_coord / "coord" / "coordinator.sqlite3"))], "commands": []}
        with mock.patch.object(clean, "clean_temp_roots",
                               return_value=[(str(self.shared_tmp), 24), (str(self.user_tmp), 72)]), \
                mock.patch.object(clean, "clean_leftover_roots", return_value=[]), \
                mock.patch.object(clean, "reap_process_table", return_value=table):
            dry = self.run_target("agent-leftovers", dry_run=True)
            self.assertTrue(old_coord.exists())
            old_dry = [i for i in dry["items"] if i.get("path", "").endswith("tmpAAAA")]
            self.assertEqual(len(old_dry), 1, dry["items"])
            self.assertNotIn("keep", old_dry[0], old_dry[0])

            out = self.run_target("agent-leftovers", dry_run=False)

        self.assertFalse(old_coord.exists(), out)
        self.assertTrue(recent_coord.exists(), out)
        self.assertTrue(held_coord.exists(), out)
        self.assertTrue(generic_50h.exists(), out)
        by_name = {Path(i["path"]).name: i for i in out["items"] if i.get("path")}
        self.assertEqual(by_name["tmpAAAA"].get("outcome"), "removed")
        self.assertTrue(str(by_name["tmpBBBB"].get("keep", "")).startswith("recent:"), by_name["tmpBBBB"])
        self.assertTrue(str(by_name["tmpCCCC"].get("keep", "")).startswith("in-use:"), by_name["tmpCCCC"])
        self.assertTrue(str(by_name["tmpDDDD"].get("keep", "")).startswith("recent:"), by_name["tmpDDDD"])

    def test_symlink_coord_inside_tmp_does_not_shorten_window(self):
        target = self.tmp / "real-coord"
        target.mkdir()
        (target / "coordinator.sqlite3").write_bytes(b"real")
        wrapper = self.user_tmp / "tmpLINK"
        wrapper.mkdir()
        os.symlink(str(target), str(wrapper / "coord"))
        self.age_hours(wrapper, 50)

        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(self.user_tmp), 72)]), \
                mock.patch.object(clean, "clean_leftover_roots", return_value=[]), \
                mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}):
            out = self.run_target("agent-leftovers")
        self.assertTrue(wrapper.exists(), out)
        self.assertTrue((target / "coordinator.sqlite3").exists())

    # ---- 2. Chrome-headless scoped_dir* (>48h, no open handles) ----

    def test_chrome_headless_scoped_dirs_clean_idle_and_keep_recent_held_and_non_scoped(self):
        self.assertIn("chrome-headless", clean.CLEAN_NAMES)
        cache_root = self.home / "Library" / "Caches" / "Google" / "Chrome-headless"
        support_root = self.home / "Library" / "Application Support" / "Google" / "Chrome-headless"
        cache_root.mkdir(parents=True)
        support_root.mkdir(parents=True)

        old_cache = self.put(cache_root, "scoped_dirOLD001/Default/Cache/data", b"c" * 4096).parents[2]
        old_support = self.put(support_root, "scoped_dirOLD002/Default/Preferences", b"{}").parents[1]
        recent_cache = self.put(cache_root, "scoped_dirNEW001/Default/Cache/data", b"c" * 4096).parents[2]
        held_cache = self.put(cache_root, "scoped_dirHLD001/Default/Cache/data", b"c" * 4096).parents[2]
        pair_cache = self.put(cache_root, "scoped_dirPAI001/Default/Cache/data", b"c" * 4096).parents[2]
        pair_support = self.put(support_root, "scoped_dirPAI001/SingletonLock", b"lock").parent
        other_dir = self.put(cache_root, "Crashpad/settings.dat", b"x").parent

        for d in (old_cache, old_support, held_cache, pair_cache, pair_support, other_dir):
            self.age_hours(d, 50)
        self.age_hours(recent_cache, 24)

        table = {
            "files": [
                ("7001", "Google Chrome", "reg", str(held_cache / "Default" / "Cache" / "data")),
                ("7002", "Google Chrome", "reg", str(pair_support / "SingletonLock")),
            ],
            "commands": [],
        }
        with mock.patch.object(clean, "reap_process_table", return_value=table):
            out = self.run_target("chrome-headless")

        self.assertFalse(old_cache.exists(), out)
        self.assertFalse(old_support.exists(), out)
        self.assertTrue(recent_cache.exists(), out)
        self.assertTrue(held_cache.exists(), out)
        # Active companion in Application Support keeps Caches copy safe too
        self.assertTrue(pair_support.exists(), out)
        self.assertTrue(pair_cache.exists(), out)
        # Non-scoped_dir folders are never candidates
        self.assertTrue(other_dir.exists(), out)
        self.assertEqual(out["summary"]["done"], 2, out)

    # ---- 3. Blocked uv cache prune -> archive-v0 entries (>72h, unused) ----

    def test_blocked_uv_cleans_idle_unused_archive_v0_entries_older_than_3_days(self):
        uv_cache = self.home / ".cache" / "uv"
        archive = uv_cache / "archive-v0"
        old_unused = self.put(archive, "entryOldUnused/lib/mod.py", b"a" * 8192).parents[1]
        old_held_fd = self.put(archive, "entryOldHeldFd/bin/python", b"b" * 8192).parents[1]
        old_held_cmd = self.put(archive, "entryOldHeldCmd/bin/mcp-proxy", b"c" * 8192).parents[1]
        recent_entry = self.put(archive, "entryRecent/lib/mod.py", b"d" * 8192).parents[1]
        dot_dir = self.put(archive, ".hidden/state", b"e").parent
        symlink_target = self.tmp / "outside-uv"
        symlink_target.mkdir()
        (symlink_target / "keep.txt").write_text("keep")
        os.symlink(str(symlink_target), str(archive / "entryLink"))

        for d in (old_unused, old_held_fd, old_held_cmd, dot_dir):
            self.age_hours(d, 80)
        self.age_hours(recent_entry, 48)

        table = {
            "files": [("1907", "Python", "txt", str(old_held_fd / "bin" / "python"))],
            "commands": [("1908", f"{old_held_cmd}/bin/mcp-proxy --port 8783")],
        }
        uv_spec = {"name": "uv", "argv": ["uv", "cache", "prune"], "busy": ("uv", "uvx"),
                   "where": lambda: [str(uv_cache)], "argvLarge": ["uv", "cache", "clean"],
                   "largeBytes": 2 << 30, "minBytes": 256 << 20}
        with mock.patch.object(clean, "CLEAN_TOOLS", (uv_spec,)), \
                mock.patch.object(clean, "reap_process_table", return_value=table):
            dry = self.run_target("uv", dry_run=True, extra_running={"uvx"})
            self.assertTrue(old_unused.exists())
            dry_unused = [i for i in dry["items"] if i.get("path", "").endswith("entryOldUnused")]
            self.assertEqual(len(dry_unused), 1, dry["items"])
            self.assertNotIn("keep", dry_unused[0], dry_unused[0])
            self.assertGreater(dry_unused[0].get("bytes", 0), 0)

            out = self.run_target("uv", dry_run=False, extra_running={"uvx"})

        self.assertFalse(old_unused.exists(), out)
        self.assertTrue(old_held_fd.exists(), out)
        self.assertTrue(old_held_cmd.exists(), out)
        self.assertTrue(recent_entry.exists(), out)
        self.assertTrue(dot_dir.exists(), out)
        self.assertTrue((symlink_target / "keep.txt").exists())

        tool_items = [i for i in out["items"] if i.get("kind") == "tool-cache"]
        self.assertEqual(len(tool_items), 1)
        self.assertEqual(tool_items[0].get("keep"), "in-use:uvx")
        by_name = {Path(i["path"]).name: i for i in out["items"] if i.get("kind") == "debris"}
        self.assertEqual(by_name["entryOldUnused"].get("outcome"), "removed")
        self.assertTrue(str(by_name["entryOldHeldFd"].get("keep", "")).startswith("in-use:"), by_name["entryOldHeldFd"])
        self.assertTrue(str(by_name["entryOldHeldCmd"].get("keep", "")).startswith("in-use:"), by_name["entryOldHeldCmd"])
        self.assertTrue(str(by_name["entryRecent"].get("keep", "")).startswith("recent:"), by_name["entryRecent"])
        self.assertNotIn("uvArchive", by_name["entryOldUnused"])

    def test_unblocked_uv_runs_prune_and_skips_archive_v0_fallback(self):
        uv_cache = self.home / ".cache" / "uv"
        old_unused = self.put(uv_cache / "archive-v0", "entryOld/lib/mod.py", b"a" * 4096).parents[1]
        self.age_hours(old_unused, 96)

        uv_spec = {"name": "uv", "argv": ["uv", "cache", "prune"], "busy": ("uv", "uvx"),
                   "where": lambda: [str(uv_cache)], "argvLarge": ["uv", "cache", "clean"],
                   "largeBytes": 2 << 30, "minBytes": 256 << 20}
        with mock.patch.object(clean, "CLEAN_TOOLS", (uv_spec,)), \
                mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []}):
            out = self.run_target("uv", dry_run=True, extra_running=set())

        debris = [i for i in out["items"] if i.get("kind") == "debris"]
        self.assertEqual(debris, [], out["items"])
        self.assertTrue(old_unused.exists())


if __name__ == "__main__":
    unittest.main()
