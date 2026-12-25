"""Regression tests for browser-clone holders/sizing, APFS-clone compression, volume delta reporting, and test isolation."""
import os
import time
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import clean, core


class BrowserCloneHolders(Home):
    def _table(self, pid, cmd, fd, name, cmd_text=""):
        cmds = [(str(pid), cmd_text)] if cmd_text else []
        return {
            "files": [(str(pid), cmd, fd, str(name))],
            "filesFolded": [(str(pid), cmd, fd, core.reap_fold(core.reap_private_alias(str(name))))],
            "commands": cmds,
            "commandsFolded": [(p, t, core.reap_fold(t)) for p, t in cmds],
        }

    def test_abandoned_hardlinked_clone_passes_but_live_clone_stays(self):
        clone = self.tmp / "code_sign_clone.AbC123"
        app = self.tmp / "App"
        exe = self.put(clone, "Contents/MacOS/Browser", b"binary")
        self.put(app, "Contents/MacOS/Browser", b"")
        other = app / "Contents/MacOS/Browser"
        other.unlink()
        os.link(exe, other)
        old = time.time() - 7200
        os.utime(clone, (old, old))
        clone_birth = getattr(os.lstat(clone), "st_birthtime", None) or os.lstat(clone).st_mtime

        table = self._table(100, "Browser", "txt", exe)
        # Process started well before/after clone creation: stale sibling handle is ignored.
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth - 3600):
            clean.clean_browser_clone_holders(str(clone), table)
        # Process started within ±120s of clone creation: live clone MUST stay.
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth + 10):
            with self.assertRaises(core.ReapRefused):
                clean.clean_browser_clone_holders(str(clone), table)
        # Unreadable process start time fails closed.
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=None):
            with self.assertRaises(core.ReapRefused):
                clean.clean_browser_clone_holders(str(clone), table)
        # Non-txt handle on the same hard-linked file still blocks.
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth - 3600):
            with self.assertRaises(core.ReapRefused):
                clean.clean_browser_clone_holders(str(clone), self._table(100, "Browser", "3r", exe))
        # Command line naming the clone suffix still blocks.
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth - 3600):
            with self.assertRaises(core.ReapRefused):
                clean.clean_browser_clone_holders(
                    str(clone), self._table(100, "Browser", "txt", exe, "Browser --unique-temp-dir-suffix=AbC123")
                )

    def test_two_hardlinks_inside_same_clone_still_block(self):
        clone = self.tmp / "code_sign_clone.InSide1"
        exe = self.put(clone, "a/Browser", b"binary")
        twin = clone / "b/Browser"
        twin.parent.mkdir(parents=True)
        os.link(exe, twin)
        clone_birth = getattr(os.lstat(clone), "st_birthtime", None) or os.lstat(clone).st_mtime
        table = self._table(100, "Browser", "txt", exe)
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth - 7200):
            with self.assertRaises(core.ReapRefused):
                clean.clean_browser_clone_holders(str(clone), table)

    def test_extra_gates_wiring_for_browser_clones(self):
        clone = self.tmp / "code_sign_clone.Wire01"
        exe = self.put(clone, "Contents/MacOS/Browser", b"binary")
        other = self.tmp / "App/Browser"
        other.parent.mkdir(parents=True)
        os.link(exe, other)
        old = time.time() - 7200
        os.utime(clone, (old, old))
        clone_birth = getattr(os.lstat(clone), "st_birthtime", None) or os.lstat(clone).st_mtime
        entry = {"name": "browser-clones", "kind": "debris", "path": str(clone), "root": str(self.tmp), "paths": [str(clone)]}
        table = self._table(100, "Browser", "txt", exe)
        with mock.patch.object(clean, "clean_proc_start_epoch", return_value=clone_birth - 3600):
            clean.clean_extra_gates(entry, table)

    def test_proc_start_epoch_parses_utc_and_avoids_dst_ambiguity(self):
        # 2026-11-01 08:30:00 UTC == 01:30 PDT (repeated autumn hour in America/Los_Angeles).
        seen = {}
        def fake_probe(argv, timeout, env=None):
            seen["env"] = env
            return (0, "Sun Nov  1 08:30:00 2026\n")
        with mock.patch.object(clean, "reap_probe", side_effect=fake_probe):
            got = clean.clean_proc_start_epoch("100")
        self.assertEqual(seen["env"]["TZ"], "UTC")
        self.assertEqual(seen["env"]["LC_ALL"], "C")
        self.assertEqual(got, 1793521800.0)

    def test_links_inside_tree_fails_closed_on_stat_error(self):
        clone = self.tmp / "code_sign_clone.StatErr"
        exe = self.put(clone, "a/Browser", b"binary")
        st = os.lstat(exe)
        fake_entry = mock.Mock(path=str(exe))
        fake_entry.stat.side_effect = PermissionError("denied")
        with mock.patch.object(clean.os, "scandir") as scan:
            scan.return_value.__enter__.return_value = [fake_entry]
            scan.return_value.__exit__.return_value = False
            self.assertGreaterEqual(clean.clean_links_inside_tree(str(clone), st.st_dev, st.st_ino), 10**9)

    def test_reap_holders_live_lsof_without_name_line_refuses(self):
        clone = self.tmp / "clone-lsof"
        clone.mkdir()
        with mock.patch.object(core, "reap_probe", return_value=(0, "p100\nfcwd\n")):
            with self.assertRaises(core.ReapRefused):
                core.reap_holders(str(clone), str(clone), None)


class BrowserClonePrivateSizing(Home):
    def test_browser_clone_size_skips_hardlinks_and_shared_extents(self):
        clone = self.tmp / "code_sign_clone.abc123"
        app = self.tmp / "App"
        shared = self.put(clone, "shared.bin", b"x" * 16384)
        self.put(app, "shared.bin", b"")
        (app / "shared.bin").unlink()
        os.link(shared, app / "shared.bin")
        unique = self.put(clone, "unique.bin", b"y" * 8192)

        fake_priv = {str(unique): 4096}
        entry = {"name": "browser-clones", "kind": "debris", "path": str(clone), "root": str(self.tmp), "paths": [str(clone)]}
        with mock.patch.object(clean.os, "uname", return_value=mock.Mock(sysname="Darwin")), \
                mock.patch.object(clean, "clean_dedupe_private_bytes", side_effect=lambda p: fake_priv.get(p, 0)):
            clean.clean_size_all([entry])
        self.assertEqual(entry["bytes"], 4096)
        self.assertTrue(entry["sizeComplete"])

    def test_private_size_fallback_timeout_and_unreadable(self):
        clone = self.tmp / "code_sign_clone.edge01"
        self.put(clone, "a.bin", b"a" * 4096)
        with mock.patch.object(clean.os, "uname", return_value=mock.Mock(sysname="Darwin")):
            with mock.patch.object(clean, "clean_dedupe_private_bytes", return_value=None):
                self.assertIsNone(clean.clean_clone_private_size(str(clone), 5))
            res = clean.clean_clone_private_size(str(clone), -1)
            self.assertFalse(res["complete"])
            self.assertEqual(res["reason"], "size-time-limit")
        missing = clean.clean_clone_private_size(str(self.tmp / "does-not-exist"), 5)
        self.assertFalse(missing["complete"])

    def test_home_isolates_clean_clone_roots(self):
        self.assertEqual(clean.clean_clone_roots(), [])


class CompressSkipsSharedClones(Home):
    def test_skips_files_whose_private_bytes_are_below_allocated(self):
        root = self.tmp / "logs"
        shared = self.put(root, "shared.log", b"a" * 32768)
        unique = self.put(root, "unique.log", b"b" * 32768)
        old = time.time() - 5 * 86400
        for p in (shared, unique):
            os.utime(p, (old, old))
        def fake_priv(p):
            return 0 if Path(p).resolve() == shared.resolve() else os.lstat(p).st_blocks * 512
        with mock.patch.object(clean.os, "uname", return_value=mock.Mock(sysname="Darwin")), \
                mock.patch.object(clean, "clean_dedupe_private_bytes", side_effect=fake_priv):
            found = [Path(p).resolve() for p, _ in clean.clean_compress_candidates([str(root)], 1, time.time() + 5 * 86400, min_bytes=1024)]
        self.assertIn(unique.resolve(), found)
        self.assertNotIn(shared.resolve(), found)


class AutoVolumeDeltaAndUnreachable(Home):
    def _run_auto(self, *, goal_met, removed, done, incomplete=False):
        before = {"path": str(self.tmp), "usedBytes": 90 * 10**9, "freeBytes": 10 * 10**9, "usedPercent": 90}
        after = {"path": str(self.tmp), "usedBytes": 93 * 10**9, "freeBytes": 7 * 10**9, "usedPercent": 93}
        out = {
            "goalMet": goal_met,
            "remainingBytes": 20 * 10**9,
            "diskAfter": after,
            "summary": {"done": done, "removedBytes": removed, "failed": 0},
            "rungs": [],
            "errors": [],
            "topBlockers": [],
            **({"nextRung": "worktrees"} if incomplete else {}),
        }
        actions, errors = [], []
        with clean.db() as conn:
            conn.execute("DELETE FROM meta WHERE key=?", (clean.CLEAN_AUTO_KEY,))
        with clean.db() as conn, \
                mock.patch.object(clean, "clean_disk", return_value=before), \
                mock.patch.object(clean, "clean_pass", return_value=out), \
                mock.patch.object(clean, "clean_compress_report"), \
                mock.patch.object(clean, "clean_swap_report"):
            clean.clean_auto(conn, {"cleanAtPercent": 80, "cleanToPercent": 70}, actions, errors)
        return actions[0]

    def test_reports_volume_free_delta_and_goal_unreachable_now(self):
        act = self._run_auto(goal_met=False, removed=0, done=0)
        self.assertEqual(act["freedBytes"], -3 * 10**9)
        self.assertEqual(act["volumeFreeDeltaBytes"], -3 * 10**9)
        self.assertTrue(act["goalUnreachableNow"])

    def test_goal_unreachable_now_absent_when_ambiguous_or_progressed(self):
        for kw in (
            dict(goal_met=False, removed=None, done=0),
            dict(goal_met=None, removed=0, done=0),
            dict(goal_met=False, removed=0, done=1),
            dict(goal_met=False, removed=100, done=0),
            dict(goal_met=False, removed=0, done=0, incomplete=True),
            dict(goal_met=True, removed=0, done=0),
        ):
            with self.subTest(kw=kw):
                self.assertNotIn("goalUnreachableNow", self._run_auto(**kw))
