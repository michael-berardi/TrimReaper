"""Offline ladder regressions. The process table, disks, locks, updater and all actions are synthetic."""
from __future__ import annotations

import contextlib
import errno
import os
import re
from unittest import mock

from helpers import Home
from trimreaper import clean, cli, core


class Disposition(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def setUp(self):
        super().setUp()
        self.target = self.home / ".cache/agent-scratch/task/cargo-target"
        self.disk = {"usedBytes": 95, "freeBytes": 5}
        self.table = {"files": [], "commands": []}
        for patch in (
            mock.patch.object(clean, "disk_state", return_value=self.disk),
            mock.patch.object(clean, "clean_running", return_value=set()),
            mock.patch.object(clean, "reap_process_table", return_value=self.table),
            mock.patch.object(clean, "reap_locks", side_effect=lambda *a, **kw: contextlib.nullcontext()),
            mock.patch.object(clean, "reap_cleanup_owner", side_effect=lambda *a: contextlib.nullcontext()),
            mock.patch.object(clean, "clean_act", side_effect=AssertionError("no real actions")),
            mock.patch.object(clean, "reap_acl_denies", return_value=None),
            mock.patch.object(cli.update, "prune"), mock.patch.object(cli.update, "after_command"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def cargo(self, minutes=34):
        self.put(self.target, "CACHEDIR.TAG", core.CACHEDIR_SIGNATURE + b"\n# Cargo\n")
        file = self.put(self.target, "debug/object.o", b"x" * 16384)
        self.age(self.target, minutes / 1440)
        return file

    def plan(self, **kwargs):
        return clean.clean_pass(True, only=["rust-build-output", "project-dependencies"], report=False, policy={}, **kwargs)

    def test_emergency_candidate_survives_archive_window_without_changing_archive_policy(self):
        file = self.cargo()
        out = self.plan()
        self.assertEqual([r["candidates"] for r in out["rungs"]], [0, 0, 1, 0, 0, 0])
        item, = out["items"]
        self.assertNotIn("keep", item)
        self.assertEqual(item["firstEligibleRung"], 2)
        self.assertEqual(item["idleHours"], 0.5)
        self.assertEqual([v["regenQuietHours"] for v in item["rungDecisions"]], [2, 2, .5, .5, .5, 2])
        self.assertEqual([v.get("keep") for v in item["rungDecisions"]],
                         ["recent:less-than-2h"] * 2 + [None] * 3 + ["recent:less-than-2h"])
        self.assertEqual(out["summary"]["candidates"], 1)
        self.assertGreater(item["bytes"], 0)
        self.assertEqual(out["summary"]["candidateBytes"], item["bytes"])
        self.assertEqual(out["byRule"]["rust-build-output"]["candidateBytes"], item["bytes"])
        self.assertEqual((out["summary"]["keptReasons"], out["topBlockers"]), ({}, []))
        self.assertTrue(file.exists())
        clean.clean_act.assert_not_called()

    def test_scratch_repo_keeps_git_proofs_and_a_separate_repository_timer(self):
        repo = self.target.parent / "checkout"
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q")
        self.put(repo, ".gitignore", b"target/\nnode_modules/\n")
        self.put(repo, "package.json", b"{}")
        self.git(repo, "add", ".gitignore", "package.json")
        self.git(repo, "commit", "-qm", "fixture")
        binary = self.put(repo, "src-tauri/target/debug/object.o")
        self.put(repo, "node_modules/package/index.js")
        self.age(repo, 1.862 / 24)
        self.age(binary.parent, 34 / 1440)
        out = self.plan()
        items = {i["name"]: i for i in out["items"]}
        self.assertEqual(items["rust-build-output"]["firstEligibleRung"], 2)
        self.assertNotIn("keep", items["rust-build-output"])
        deps = items["project-dependencies"]
        self.assertEqual((deps["quietGate"], deps["idleHours"], deps["regenQuietHours"]), ("repository", 2, .5))
        self.assertNotEqual("recent:2h-of-2h", deps["keep"])
        self.assertIsNone(deps["firstEligibleRung"])
        self.git(repo, "add", "-f", "src-tauri/target/debug/object.o")
        self.assertEqual(self.plan()["summary"]["candidates"], 0)
        self.assertTrue(binary.exists())

    def test_nested_preview_bytes_are_counted_once_including_jobs_and_separate_overflow(self):
        parent = self.home / "tree"
        child = self.put(parent, "cache/data").parent
        self.put(parent, "extra")
        other = self.put(self.home, "tree-other/data").parent
        external = self.put(self.home, "overflow/data").parent
        def plan(*args):
            return [{"path": str(path), "paths": [str(path)], "name": rule, "kind": "debris"}
                    for path, rule in ((child, "project-dependencies"), (other, "tagged-caches"),
                                       (external, "overflow-retention")) if rule in args[0]]
        def size(path):
            return core.reap_metadata_size(str(path))["bytes"]
        sweep = {"jobs": 1, "items": 1, "errors": [], "kept": {}, "incomplete": None,
                 "candidateBytes": size(parent), "candidatePaths": {str(parent): size(parent)}}
        with mock.patch.object(clean, "clean_plan", side_effect=plan), mock.patch.object(clean, "clean_job_sweep", return_value=sweep):
            out = clean.clean_pass(True, only=["project-dependencies", "finished-jobs", "tagged-caches", "overflow-retention"],
                                   report=False, policy={})
            overflow = clean.clean_pass(True, only=["overflow-retention"], report=False, policy={})
        expected = size(parent) + size(other)
        self.assertEqual(out["summary"]["candidateBytes"], expected)
        self.assertEqual(sum(r["candidateBytes"] for r in out["rungs"]), expected)
        self.assertEqual(out["byRule"]["overflow-retention"]["candidateBytes"], size(external))
        self.assertEqual(overflow["summary"]["candidateBytes"], size(external))

    def test_job_sweep_counts_the_parent_once_and_omits_offloaded_copies(self):
        job = "J-0001"
        self.add_job(job, finished_ago=3 * 86400)
        parent = str(self.home / "job")
        rows = [{"path": path, "bytes": size, "outcome": "would-delete", "ownership": owner}
                for path, size, owner in ((parent, 200, "job-cache-dir"), (parent + "/out", 100, "job-cache-dir"),
                                          (str(self.tmp / "external"), 400, "job-cache-dir-offloaded"))]
        with mock.patch.object(clean, "reap_clone_roots", return_value=[(parent, [job])]), \
                mock.patch.object(clean, "reap_live_snapshot", return_value=(set(), {})), \
                mock.patch.object(clean, "reap_job_blocker", return_value=None), \
                mock.patch.object(clean, "reap_job_items", return_value=(rows, [])), \
                mock.patch.object(clean, "reap_output_order", side_effect=lambda items: items), \
                mock.patch.object(clean, "reap_sweep", return_value=(rows, None)):
            out = clean.clean_job_sweep(clean.clean_profile({}, 4), True, "fixture")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["candidateBytes"], 200)
        self.assertNotIn(str(self.tmp / "external"), out["candidatePaths"])

    def test_duplicate_paths_and_overlapping_temp_batches_do_not_inflate_bytes(self):
        folder = {"name": "agent-leftovers", "kind": "debris", "path": str(self.tmp / "build"), "bytes": 25}
        batch = {"name": "agent-leftovers", "kind": "temp-file-batch", "path": str(self.tmp), "bytes": 5}
        self.assertEqual(clean.clean_preview_bytes([folder, folder, batch, dict(batch, bytes=15)], {}), 40)

    def test_output_too_young_shows_shortest_applicable_window(self):
        self.cargo(10)
        out = self.plan()
        item, = out["items"]
        self.assertEqual(item["keep"], "recent:less-than-0.5h")
        self.assertIsNone(item["firstEligibleRung"])
        self.assertEqual(out["summary"]["candidates"], 0)
        self.assertEqual(self.plan(escalate=False)["items"][0]["keep"], "recent:less-than-2h")
        self.assertEqual(self.plan(steady=True)["items"][0]["keep"], "recent:less-than-2h")

    def test_no_emergency_from_unmeasured_below_threshold_or_disabled_policy(self):
        self.cargo()
        for disk, policy in ((None, {}), ({"usedBytes": 89, "freeBytes": 11}, {}),
                             (self.disk, {"cleanEmergencyPercent": 0}), (self.disk, {"cleanEmergencyHours": 0})):
            with self.subTest(disk=disk, policy=policy), mock.patch.object(clean, "disk_state", return_value=disk):
                out = clean.clean_pass(True, only=["rust-build-output"], report=False, policy=policy)
                self.assertEqual(out["summary"]["candidates"], 0)
                self.assertEqual(out["items"][0]["keep"], "recent:less-than-2h")

    def test_activity_claim_release_and_lock_are_never_overruled(self):
        file = self.cargo()
        self.table["files"] = [(9, "compiler", "cwd", str(self.target))]
        self.assertTrue(self.plan()["items"][0]["keep"].startswith("in-use:"))
        self.table["files"].clear()
        with mock.patch.object(clean, "clean_tagged_live_job", side_effect=clean.ReapRefused("in-use-by-running-job:J-1234")):
            self.assertEqual(self.plan()["items"][0]["keep"], "in-use-by-running-job:J-1234")
        with mock.patch.object(clean, "reap_locks", side_effect=clean.ReapRefused("locked:cargo")):
            self.assertEqual(self.plan()["items"][0]["keep"], "locked:cargo")
        self.put(self.target, "release/build/output.dmg")
        self.age(self.target, 1)
        out = self.plan()
        build = next(i for i in out["items"] if i["path"].endswith("/build"))
        self.assertTrue(build["keep"].startswith("release-artifact:"), build)
        self.assertTrue(file.exists())

    def test_late_safety_hold_beats_an_earlier_plan(self):
        self.cargo()
        late = [None] * 5 + [clean.ReapRefused("job-state-unreadable")]
        with mock.patch.object(clean, "clean_tagged_live_job", side_effect=late):
            out = self.plan()
        self.assertEqual(out["items"][0]["keep"], "job-state-unreadable")
        self.assertEqual(out["items"][0]["firstEligibleRung"], 2)
        self.assertEqual(out["summary"]["candidates"], 0)

    def test_holder_arriving_on_the_archive_rung_wins_over_its_age_check(self):
        self.cargo()
        busy = {"files": [(9, "compiler", "cwd", str(self.target))], "commands": []}
        with mock.patch.object(clean, "reap_process_table", side_effect=[self.table] * 5 + [busy]):
            out = self.plan()
        self.assertEqual(out["summary"]["candidates"], 0)
        self.assertTrue(out["items"][0]["keep"].startswith("in-use:"))

    def test_marker_foreign_owner_and_fresh_change_keep_output(self):
        file = self.cargo()
        with mock.patch.object(clean.os, "getuid", return_value=file.stat().st_uid + 1):
            with self.assertRaisesRegex(clean.ReapRefused, "not-owned-by-user"):
                clean.clean_stale_tree(str(file.parent), .5, strict=True)
        clean.CLEAN_MEMO.data = {}
        self.addCleanup(setattr, clean.CLEAN_MEMO, "data", None)
        clean.clean_stale_tree(str(file.parent), .5, fresh=False, strict=True)
        self.put(file.parent, "new-object.o")
        with self.assertRaisesRegex(clean.ReapRefused, "recent:"):
            clean.clean_stale_tree(str(file.parent), .5, fresh=True, strict=True)
        self.put(self.target, ".ut-retention-evidence")
        self.age(self.target, 1)
        item, = self.plan()["items"]
        self.assertEqual(item["keep"], "retention:evidence")
        self.assertIsNone(item["firstEligibleRung"])

    def test_shipped_dependencies_never_enter_coordinator_plan_or_fresh_proof(self):
        job = self.home / ".cache/ut-coordinator/J-0123"
        app = job / "install/App.app/Contents/Resources/lib"
        self.put(app, "package.json")
        packaged = self.put(app, "node_modules/data").parent
        source = self.put(job, "project/node_modules/data").parent
        found = []
        clean.clean_coord_entries([], clean.clean_reclaim_settings({}), lambda name, path, *a, **kw: found.append(path))
        self.assertEqual(found, [str(source)])
        with self.assertRaisesRegex(clean.ReapRefused, "vendored-path"):
            clean.clean_coord_gates({"path": str(packaged), "root": str(job), "job": job.name}, None)

    def test_shipped_dependencies_are_excluded_from_repository_discovery_and_recheck(self):
        repo = self.dev / "project"
        repo.mkdir()
        self.git(repo, "init", "-q")
        app = repo / "install/App.app/Contents/Resources/lib"
        self.put(app, "package.json")
        packaged = self.put(app, "node_modules/data").parent
        self.assertEqual(clean.clean_project_outputs([]), [])
        with self.assertRaisesRegex(clean.ReapRefused, "vendored-path"):
            clean.clean_repository_output_gates({"path": str(packaged), "repo": str(repo)}, None)

    def test_attempt_wins_over_replanning_even_when_refused_or_failed(self):
        file = self.cargo()
        for outcome in ("refused", "failed", "removed"):
            def simulate(entry, *_):
                entry["outcome"] = outcome
                if outcome != "removed":
                    entry["reason"] = "fresh-proof"
            with self.subTest(outcome=outcome), mock.patch.object(clean, "clean_act", side_effect=simulate) as action:
                out = clean.clean_pass(False, only=["rust-build-output"], report=False, policy={})
                action.assert_called_once()
                item, = out["items"]
                self.assertEqual((item["outcome"], item["attemptedRung"], item["firstEligibleRung"]), (outcome, 2, 2))
                self.assertEqual(item.get("keep"), "fresh-proof" if outcome == "refused" else None)
                self.assertEqual(out["summary"]["failed"], int(outcome == "failed"))
                self.assertEqual(bool(out["errors"]), outcome == "failed")
                self.assertTrue(file.exists())

    def test_a_recent_walk_must_restart_when_its_first_witness_ages_out(self):
        clean.CLEAN_MEMO.data = {}
        self.addCleanup(setattr, clean.CLEAN_MEMO, "data", None)
        with mock.patch.object(clean, "now", return_value=2000) as clock, \
                mock.patch.object(clean, "clean_tree_walk", side_effect=[("recent", 201), ("refused", "protected-leaf")]) as walk:
            with self.assertRaisesRegex(clean.ReapRefused, "recent:"):
                clean.clean_stale_tree(str(self.target), 0.5, fresh=False, strict=True)
            clock.return_value = 2002
            with self.assertRaisesRegex(clean.ReapRefused, "protected-leaf"):
                clean.clean_stale_tree(str(self.target), 0.5, fresh=False, strict=True)
            self.assertEqual(walk.call_count, 2)

    def test_output_crossing_the_cutoff_can_qualify_only_after_a_complete_walk(self):
        file = self.cargo(29)
        start = clean.now()
        clean.CLEAN_MEMO.data = {}
        self.addCleanup(setattr, clean.CLEAN_MEMO, "data", None)
        with mock.patch.object(clean, "now", return_value=start) as clock, \
                mock.patch.object(clean, "clean_tree_walk", wraps=clean.clean_tree_walk) as walk:
            with self.assertRaisesRegex(clean.ReapRefused, "recent:"):
                clean.clean_stale_tree(str(file.parent), .5, fresh=False, strict=True)
            clock.return_value = start + 61
            clean.clean_stale_tree(str(file.parent), .5, fresh=False, strict=True)
            self.assertEqual(walk.call_count, 2)

    def test_repository_window_is_independent_and_does_not_round_up(self):
        entry = {"idleHours": 2, "regenQuietHours": .5, "repo": str(self.dev)}
        with mock.patch.object(clean, "now", return_value=100000), \
                mock.patch.object(clean, "clean_repository_output_gates", return_value=2), \
                mock.patch.object(clean, "clean_repo_idle_hours", return_value=1.862):
            with self.assertRaisesRegex(clean.ReapRefused, "recent:1.862h-of-2h"):
                clean.clean_project_gates(entry, self.table)
        self.assertEqual(entry["quietGate"], "repository")
        self.assertAlmostEqual(entry["quietUntil"], 100496.8)

    def test_worktree_reports_the_effective_deadline_without_rounding_up_to_the_limit(self):
        tree = self.home / "scratch" / "example"
        tree.mkdir(parents=True)
        entry = {"path": str(tree), "git": {}, "gitdir": None, "name": "worktrees"}
        with mock.patch.object(clean, "now", return_value=100000), mock.patch.object(clean, "clean_idle_days", return_value=.99):
            with self.assertRaisesRegex(clean.ReapRefused, "recent:0.99d-of-1d"):
                clean.clean_worktree_gates(entry, 1, self.table, archive=True)
        self.assertEqual(entry["quietGate"], "worktree")
        self.assertAlmostEqual(entry["quietUntil"], 100864)
        self.assertTrue(clean.clean_archive_window_reset(dict(entry, worktreeQuietHours=.5), entry))
        self.assertFalse(clean.clean_archive_window_reset(entry, entry))

    def test_final_blocker_sizing_does_not_revisit_paths_absent_from_the_last_plan(self):
        path = str(self.home / "disappeared")
        first = {"path": path, "paths": [path], "name": "project-dependencies", "kind": "debris", "keep": "dirty"}
        with mock.patch.object(clean, "clean_plan", side_effect=[[first], [], [], [], [], []]), \
                mock.patch.object(clean, "reap_metadata_size", side_effect=AssertionError("stale path revisited")):
            out = clean.clean_pass(False, only=["project-dependencies"], report=False, policy={})
        self.assertEqual(out["items"][0]["keep"], "dirty")
        clean.clean_act.assert_not_called()

    def test_darwin_service_temporary_items_are_never_probed_but_other_denials_still_fail(self):
        darwin = "/private/var/folders/aa/fixture_1/T"
        self.assertTrue(clean.clean_system_temp_entry(darwin, 1, "TemporaryItems"))
        self.assertFalse(clean.clean_system_temp_entry(darwin, 2, "TemporaryItems"))
        self.assertFalse(clean.clean_system_temp_entry("/tmp", 1, "TemporaryItems"))
        self.assertFalse(clean.clean_system_temp_entry(darwin, 1, "TemporaryItems-old"))
        tmp = self.tmp / "private/var/folders/aa/fixture/T"
        denied = {str(tmp / service / "TemporaryItems") for service in ("homed", "heard", "duetexpertd", "a.b.c.d")}
        for folder in denied:
            os.makedirs(folder)
        checked = []
        def access(path, mode):
            checked.append(path)
            return path not in denied
        args = ("clean", "--dry-run", "--no-report", "--only", "tagged-caches")
        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(tmp), 72)]), \
                mock.patch.object(clean, "CLEAN_DARWIN_TEMP_PATTERN", re.compile(re.escape(str(tmp)))), \
                mock.patch.object(clean.os, "access", side_effect=access):
            self.assertEqual(self.cli(*args)["errors"], [])
            self.assertFalse(denied.intersection(checked))
            for folder in denied:
                with self.assertRaisesRegex(clean.ReapRefused, "system-temp-entry"):
                    clean.clean_tagged_identity(folder, str(tmp))
            ordinary = tmp / "homed/ordinary"
            deeper = tmp / "work/build/TemporaryItems"
            outside = self.dev / "work/TemporaryItems"
            for path in (ordinary, deeper, outside):
                path.mkdir(parents=True)
                denied.add(str(path))
            errors = self.cli(*args, expect=3)["errors"]
            self.assertEqual({e["path"] for e in errors}, {str(ordinary), str(deeper), "~/dev/work/TemporaryItems"})
            self.assertTrue(all(e["error"] == "unreadable:PermissionError:EACCES" for e in errors))

    def test_protected_temp_names_are_excluded_before_metadata_but_matching_errors_still_exit_three(self):
        tmp = self.tmp / "user-temp"
        tmp.mkdir()
        apple = mock.Mock(path=str(tmp / "com.apple.system"))
        apple.name = "com.apple.system"
        apple.is_dir.return_value = True
        apple.stat.side_effect = PermissionError(errno.EPERM, "protected by macOS")
        matched = mock.Mock(path=str(tmp / "oss-leaks-test"))
        matched.name = "oss-leaks-test"
        matched.is_dir.return_value = True
        matched.stat.side_effect = PermissionError(errno.EPERM, "genuine failure")
        with mock.patch.object(clean, "clean_temp_roots", return_value=[(str(tmp), 72)]), \
                mock.patch.object(clean, "clean_scan", return_value=[apple]) as scan:
            args = ("clean", "--dry-run", "--no-report", "--only", "temp-build-caches")
            out = self.cli(*args)
            self.assertEqual(out["errors"], [])
            apple.is_dir.assert_not_called()
            apple.stat.assert_not_called()
            scan.return_value = [apple, matched]
            errors = self.cli(*args, expect=3)["errors"]
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["error"], "unreadable:PermissionError:EPERM")
            self.assertTrue(errors[0]["path"].endswith(matched.name))
