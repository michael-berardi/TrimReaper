"""Regression tests for 2026-12-28: a full disk, a preview that listed nothing, and passes that said little about why."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager
from unittest import mock

from helpers import Home
from trimreaper import clean, core

HOUR = 1 / 24   # Home.age counts days
FULL = {"usedBytes": 92 * 10 ** 9, "freeBytes": 8 * 10 ** 9, "usedPercent": 92}
POLICY = {"cleanAtPercent": 75, "cleanToPercent": 60}


class PartialPreview(Home):
    """A preview out of time reports what it proved. It used to drop the whole plan: 90 seconds of work, every count 0."""

    def entry(self, name, number):
        path = self.home / f"{name}-{number}"
        path.mkdir()
        return {"name": name, "kind": "debris", "path": str(path), "root": str(self.home), "paths": [str(path)], "tier": "safe"}

    def preview(self, entries, gate, clock, budget=100):
        @contextmanager
        def locks(*_):
            yield
        with mock.patch.object(clean, "clean_extra_discover", return_value=(entries, [])), \
                mock.patch.object(clean, "clean_extra_gates", side_effect=gate), \
                mock.patch.object(clean, "clean_output_locks"), \
                mock.patch.object(clean, "reap_process_table", lambda: {"files": [], "commands": []}), \
                mock.patch.object(clean, "disk_state", lambda: {"path": str(self.tmp), **FULL}), \
                mock.patch.object(clean.time, "monotonic", lambda: clock[0]):
            return clean.clean_pass(True, only=["project-dependencies", "playwright"], report=False, policy={**POLICY, "_dryRunSeconds": budget})

    def test_what_was_proved_before_the_deadline_is_listed_and_the_rest_is_not(self):
        clock, asked = [0.0], []
        entries = [self.entry("project-dependencies", n) for n in range(6)] + [self.entry("playwright", 0)]

        def gate(entry, table=None, **_):
            clock[0] += 20
            asked.append(os.path.basename(entry["path"]))
            if clock[0] >= 75:   # the refusal a probe cut off by the deadline gives
                raise core.ReapRefused("probe-timeout:git")

        out = self.preview(entries, gate, clock)
        self.assertEqual(asked[:2], ["project-dependencies-0", "playwright-0"], "every rule gets a turn")
        self.assertEqual({os.path.basename(i["path"]) for i in out["items"]}, {"project-dependencies-0", "playwright-0", "project-dependencies-1"})
        self.assertEqual(out["summary"]["candidates"], 3, out["items"])
        self.assertEqual(out["byRule"]["project-dependencies"]["candidates"], 2)
        self.assertEqual(out["uncheckedRules"], ["project-dependencies"])
        self.assertEqual((out["truncated"], out["nextRung"], len(out["rungs"])), (True, "routine", 1))

    def test_a_refusal_before_the_deadline_is_a_reason_not_a_gap(self):
        def gate(entry, table=None, **_):
            raise core.ReapRefused("probe-timeout:git")
        out = self.preview([self.entry("project-dependencies", 0)], gate, [0.0])
        self.assertEqual(out["items"][0]["keep"], "probe-timeout:git")
        self.assertNotIn("uncheckedRules", out)
        self.assertNotIn("truncated", out)

    def test_a_slow_rule_leaves_time_to_discover_the_others(self):
        seen, clock = [], [0.0]

        def find(entries, files, only, errors, hours, rung):
            seen.append(set(only))
            if "rust-build-output" in only:
                clock[0] += 60
                raise clean.CLEAN_DRY_LIMIT
        with mock.patch.object(clean, "clean_extra_find", side_effect=find), \
                mock.patch.object(clean.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(core.REAP_PROBE, "cleanDeadline", 100.0, create=True):
            clean.CLEAN_MEMO.data = {}
            try:
                clean.clean_extra_discover({"rust-build-output", "agent-leftovers"}, [])
                self.assertEqual(clean.clean_memo_get("unchecked"), {"rust-build-output"})
            finally:
                clean.CLEAN_MEMO.data = None
        self.assertEqual(seen, [{"rust-build-output"}, {"agent-leftovers"}])

    def test_every_discovering_rule_is_looked_for_in_a_preview(self):
        seen = set()
        with mock.patch.object(clean, "clean_extra_find", side_effect=lambda e, f, only, *a: seen.update(only)), \
                mock.patch.object(core.REAP_PROBE, "cleanDeadline", time.monotonic() + 60, create=True):
            clean.clean_extra_discover(set(clean.CLEAN_NAMES), [])
        self.assertEqual(seen, set(clean.CLEAN_NAMES))


class OneRepositoryProofPerPlan(Home):
    def test_a_plan_proves_a_repository_once_and_a_removal_proves_it_again(self):
        repo = self.clone("many", ignored=("node_modules/", ".next/", ".turbo/"), tracked={"package.json": "{}"})
        outputs = [repo / name for name in ("node_modules", ".next", ".turbo")]
        for path in outputs:
            path.mkdir()
            (path / "x.js").write_text("x")
        real, calls = core.reap_git_repo_proof, []
        table = {"files": [], "commands": []}
        entry = {"name": "project-dependencies", "repo": str(repo), "idleHours": 0}
        with mock.patch.object(core, "reap_git_repo_proof", side_effect=lambda *a: calls.append(a) or real(*a)):
            clean.CLEAN_MEMO.data = {}
            try:
                for path in outputs:
                    clean.clean_repository_output_gates({**entry, "path": str(path)}, table)
                self.assertEqual(len(calls), 1)
                (repo / "package.json").write_text('{"changed": 1}')   # the plan's verdict must not reach the removal
                with self.assertRaisesRegex(core.ReapRefused, "^dirty"):
                    clean.clean_repository_output_gates({**entry, "path": str(outputs[0])}, None)
                self.assertEqual(len(calls), 2)
            finally:
                clean.CLEAN_MEMO.data = None


class AutomaticPassWaitsForTheLease(Home):
    def waits(self, policy):
        asked = []

        @contextmanager
        def owner(scope, **kwargs):
            asked.append(kwargs.get("wait", 0))
            yield {}
        folder = self.home / "old"
        folder.mkdir(exist_ok=True)
        plan = [{"name": "playwright", "kind": "debris", "path": str(folder), "root": str(self.home), "paths": [str(folder)], "tier": "safe"}]
        with mock.patch.object(clean, "clean_plan", side_effect=lambda *a: [dict(e) for e in plan]), mock.patch.object(clean, "clean_act"), \
                mock.patch.object(clean, "reap_cleanup_owner", owner), \
                mock.patch.object(clean, "disk_state", lambda: {"path": str(self.tmp), **FULL}):
            clean.clean_pass(False, only=["playwright"], report=False, policy=policy, escalate=False)
        return asked

    def test_only_the_automatic_pass_waits(self):
        self.assertEqual(self.waits({**POLICY, "_ladderSeconds": 1200}), [clean.CLEAN_OWNER_WAIT_SECONDS])
        self.assertEqual(self.waits(POLICY), [0])


class CompileCacheInUse(Home):
    """A compile cache some Node program always writes to never was an hour quiet as a whole, and grew to 4.5 GB."""

    def setUp(self):
        super().setUp()
        self.temp = self.tmp / "T"
        self.cache = self.temp / "node-compile-cache" / "v22-arm64"
        self.cache.mkdir(parents=True)
        for name, hours in (("old-a", 3), ("old-b", 2), ("open", 3), ("named", 3), ("new", 0)):
            (self.cache / name).write_bytes(b"x" * 5000)
            if hours:
                self.age(self.cache / name, HOUR * hours)
        self.table = {"files": [("7", "node", "3", str(self.cache / "open"))], "commands": [("8", f"cat {self.cache}/named")]}
        for patch in (mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(self.temp), 6)]),
                      mock.patch.object(clean, "reap_process_table", lambda: self.table),
                      mock.patch.object(clean, "disk_state", lambda: {"path": str(self.tmp), **FULL})):
            patch.start()
            self.addCleanup(patch.stop)

    def run_rule(self, dry=False):
        return clean.clean_pass(dry, only=["temp-build-caches"], report=False, policy=POLICY, escalate=False)

    def test_only_old_unused_files_go(self):
        preview = self.run_rule(dry=True)
        self.assertEqual([i["kind"] for i in preview["items"] if "keep" not in i], ["temp-file-batch"])
        self.assertEqual(len(list(self.cache.iterdir())), 5)
        out = self.run_rule()
        self.assertEqual({p.name for p in self.cache.iterdir()}, {"open", "named", "new"}, out)
        self.assertGreater(out["summary"]["removedBytes"], 0)

    def test_a_marked_or_protected_cache_stays_whole(self):
        for name in (".env.local", ".ut-retention-evidence"):
            with self.subTest(name):
                extra = self.cache / name
                extra.write_text("")
                self.run_rule()
                self.assertTrue((self.cache / "old-a").exists())
                extra.unlink()

    def test_no_other_folder_is_reached_through_the_shorter_window(self):
        other = self.temp / "work" / "v22-arm64"
        other.mkdir(parents=True)
        victim = other / "note"
        victim.write_text("x")
        self.age(victim, HOUR * 3)
        info = victim.stat()
        entry = {"name": "temp-build-caches", "kind": "temp-file-batch", "path": str(other), "root": str(other), "idleHours": 1,
                 "files": [("note", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 4096)]}
        with self.assertRaisesRegex(core.ReapRefused, "outside-temp-roots"):
            clean.clean_remove_temp_files(entry, "run")
        self.assertTrue(victim.exists())


class HonestReceipts(Home):
    def test_compression_reports_its_own_blocks_not_the_volumes(self):
        root = self.home / "logs"
        root.mkdir()
        log = root / "a.log"
        log.write_bytes(b"same line\n" * 40000)
        self.age(log, HOUR * 24 * 9)
        blocks = log.stat().st_blocks
        free = iter([10 ** 10, 7 * 10 ** 9])   # other programs wrote 3 GB meanwhile
        with mock.patch.object(clean, "clean_free", side_effect=lambda: next(free, 7 * 10 ** 9)):
            out = clean.clean_compress({clean.CLEAN_COMPRESS_NAME}, False, {"compressLogsRoots": ["~/logs"], "compressLogsMode": "gzip"})
        self.assertEqual(out["files"], 1, out)
        self.assertEqual(out["freedBytes"], (blocks - (root / "a.log.gz").stat().st_blocks) * 512)
        self.assertGreater(out["freedBytes"], 0)
        self.assertEqual(out["volumeFreeDeltaBytes"], -3 * 10 ** 9)
        actions = []
        clean.clean_compress_report({"compress": out}, actions, [])
        self.assertEqual((actions[0]["freedBytes"], actions[0]["volumeFreeDeltaBytes"]), (out["freedBytes"], -3 * 10 ** 9))

    def test_the_automatic_receipt_names_the_largest_folders_it_kept(self):
        disk = {"path": str(self.tmp), **FULL}
        items = [{"path": f"~/dev/p{n}", "name": "worktrees", "bytes": n, "keep": "git-error:index:128"} for n in range(1, 8)]
        out = {"goalMet": False, "remainingBytes": 1, "summary": {"done": 0, "removedBytes": 0}, "errors": [], "diskAfter": disk,
               "items": [*items, {"path": "~/x", "name": "npm", "bytes": 99}]}
        actions = []
        with clean.db() as conn, mock.patch.object(clean, "clean_disk", return_value=disk), mock.patch.object(clean, "clean_pass", return_value=out):
            clean.clean_auto(conn, POLICY, actions, [])
        self.assertEqual([k["bytes"] for k in actions[0]["largestKept"]], [7, 6, 5, 4, 3])
        self.assertEqual(actions[0]["largestKept"][0]["keep"], "git-error:index:128")


if __name__ == "__main__":
    import unittest
    unittest.main()
