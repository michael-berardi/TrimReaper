"""Pressure cleanup must narrow discovery, never borrow a previous proof of permission."""
import os
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import clean, core


class Pressure(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(clean, "disk_state", return_value={"usedBytes": 90, "freeBytes": 10}),
                      mock.patch.object(clean, "clean_running", return_value=set()),
                      mock.patch.object(core, "reap_process_table", return_value={"files": [], "commands": []}),
                      mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []})):
            patch.start()
            self.addCleanup(patch.stop)

    def swift(self):
        self.repo = self.clone("swift", ignored=(".build/",), tracked={"Package.swift": "// manifest"})
        self.build = self.repo / ".build"
        self.put(self.build, "CACHEDIR.TAG", core.CACHEDIR_SIGNATURE + b"\n")
        self.lock = self.put(self.build, ".lock", b"")
        self.output = self.build / "out"
        self.modules = self.put(self.output, "ModuleCache.noindex/3XYZ/App-ABCD1234.pcm").parent.parent
        self.other = self.put(self.output, "SDKStatCaches.noindex/macos-012345.sdkstatcache").parent
        self.put(self.output, "SDKExplicitPrecompiledModules/Swift-ABCD1234.pcm")
        self.product = self.put(self.output, "Products/Release/App.app/Contents/app")
        self.checkout = self.put(self.build, "checkouts/dep/.git/HEAD")
        self.age(self.repo, 6)

    def select(self, path, *extra):
        return self.cli("clean", "--only", "swift-module-caches", "--exact-path", str(path), "--no-report", *extra)

    def test_exact_preview_and_action_only_remove_compiler_leaf_under_both_locks(self):
        self.swift()
        out = self.select(self.modules, "--dry-run")
        self.assertEqual(len(out["items"]), 1)
        self.assertEqual(out["summary"]["candidates"], 1, out)
        queue = clean.reap_queue_lock(str(self.repo))
        self.assertFalse(queue.exists())
        real = clean.clean_receipt
        def receipt(*args, **kwargs):
            for lock in (self.lock, queue):
                with self.assertRaisesRegex(core.ReapRefused, "lock-busy"):
                    with core.reap_locks([lock], create=False):
                        pass
            real(*args, **kwargs)
        with mock.patch.object(clean, "clean_receipt", side_effect=receipt) as checks:
            out = self.select(self.modules)
        self.assertEqual(out["summary"]["done"], 1, out)
        self.assertEqual(checks.call_count, 2)
        self.assertFalse(self.modules.exists())
        self.assertTrue(all(p.exists() for p in (self.other, self.checkout, self.product, self.lock)))

    def test_ambiguous_cache_members_and_active_producers_are_held(self):
        self.swift()
        with clean.reap_locks([self.lock], create=False):
            self.assertIn("lock-busy", self.select(self.modules)["items"][0]["keep"])
        with mock.patch.object(clean, "clean_running", return_value={"xcodebuild"}):
            self.assertIn("in-use", self.select(self.modules)["items"][0]["keep"])
        for name in ("state.db", "original.swift", "App.app", ".env", "report.pcm", "release/Module-ABCD1234.pcm"):
            with self.subTest(name=name):
                extra = self.put(self.modules, name)
                self.age(self.repo, 6)
                self.assertEqual(self.select(self.modules)["summary"]["done"], 0)
                extra.unlink()
        self.assertTrue(self.modules.exists())

    def test_swift_rechecks_marker_git_and_leaf_contents_after_preview(self):
        self.swift()
        self.assertEqual(self.select(self.modules, "--dry-run")["summary"]["candidates"], 1)
        self.put(self.repo, "README.md")
        self.age(self.repo, 6)
        self.assertIn("dirty", self.select(self.modules)["items"][0]["keep"])
        (self.repo / "README.md").unlink()
        self.age(self.repo, 6)
        real = clean.clean_receipt
        def race(phase, *args, **kwargs):
            real(phase, *args, **kwargs)
            if phase == "plan":
                self.put(self.modules, "evidence.db")
        with mock.patch.object(clean, "clean_receipt", side_effect=race):
            self.assertEqual(self.select(self.modules)["summary"]["done"], 0)
        self.assertTrue((self.modules / "evidence.db").exists())
        (self.build / "CACHEDIR.TAG").unlink()
        self.assertEqual(self.select(self.other)["summary"]["done"], 0)

    def test_exact_never_promotes_a_parent_alias_or_an_aggregate(self):
        self.swift()
        alias = self.home / "alias"
        alias.symlink_to(self.modules)
        for path, rule, options in [(self.output, "swift-module-caches", []), (alias, "swift-module-caches", []),
                                    (self.modules, "npm", []), (self.modules, "swift-module-caches", ["--trim-vm"]),
                                    (self.modules, "finished-jobs", []), (".", "project-dependencies", [])]:
            with self.subTest(path=path, rule=rule):
                self.cli("clean", "--exact-path", str(path), "--only", rule, *options, expect=2)
        self.assertTrue(self.modules.exists())

    def test_exact_rejects_a_replaced_root_and_unpublished_project(self):
        repo = self.clone("app", tracked={"package.json": "{}"})
        modules = self.put(repo, "node_modules/example/index.js").parent.parent
        self.age(repo, 5)
        args = ("clean", "--exact-path", str(modules), "--only", "project-dependencies", "--no-report")
        real = clean.clean_receipt
        def replace(phase, *rest, **kwargs):
            real(phase, *rest, **kwargs)
            if phase == "plan":
                modules.rename(self.tmp / "old")
                self.put(modules, "new")
        with mock.patch.object(clean, "clean_receipt", side_effect=replace):
            self.assertEqual(self.cli(*args)["summary"]["done"], 0)
        self.assertTrue((modules / "new").exists())
        self.git(repo, "commit", "--allow-empty", "-qm", "not published")
        self.age(repo, 5)
        out = self.cli(*args)
        self.assertEqual(out["summary"]["done"], 0)
        self.assertIn("unpushed", out["items"][0]["keep"])

    def test_deep_scratch_discovers_repo_not_unattributed_install(self):
        scratch = self.home / ".cache/agent-scratch/task/a/b"
        repo = self.clone("deep", tracked={"package.json": "{}"})
        scratch.mkdir(parents=True)
        repo = repo.rename(scratch / "repo")
        modules = self.put(repo, "node_modules/dep/index.js").parent.parent
        self.put(scratch, "loose/node_modules/index.js")
        self.put(scratch, "loose/package.json")
        self.age(scratch, 5)
        out = self.cli("clean", "--dry-run", "--only", "project-dependencies", "--no-report")
        self.assertEqual([i["path"] for i in out["items"]], [clean.clean_tilde(str(modules))])

    def test_off_volume_worktree_is_not_a_local_build_or_tagged_root(self):
        repo = self.clone("ext", tracked={"package.json": "{}"}).rename(self.tmp / "external")
        self.put(repo, "node_modules/dep/x.js")
        with mock.patch.object(clean, "clean_worktree_entries", return_value=[{"path": str(repo), "kind": "worktree"}]), \
                mock.patch.object(clean, "clean_local_root", side_effect=lambda p: str(p) != str(repo)):
            self.assertNotIn(str(repo), clean.clean_tagged_roots([]))
            self.assertEqual(clean.clean_project_outputs([]), [])

    def test_release_target_broken_repo_and_busy_artifact_lock_are_held(self):
        job = self.home / "jobs/J-1234"
        target = job / "repo/target"
        self.put(target, ".rustc_info.json")
        lock = self.put(target, "debug/.cargo-artifact-lock")
        self.assertIn(lock, core.reap_cargo_locks(str(target)))
        with core.reap_locks([lock], create=False), self.assertRaisesRegex(core.ReapRefused, "lock-busy"):
            clean.clean_act({"name": "coordinator-outputs", "kind": "debris", "root": str(job), "path": str(target)}, "fixture", 1)
        self.put(target, "aarch64-apple-darwin/release/app")
        self.assertIn("release", clean.clean_coord_regenerable(str(target)))

    def test_registry_prune_refuses_either_package_lock(self):
        root = self.home / ".cargo/registry/src"
        cache = self.put(root, "index/sample").parent
        entry = {"path": str(cache), "root": str(root), "kind": "folder-cache", "name": "cargo-registry"}
        with mock.patch.object(clean, "CLEAN_FOLDERS", ({"name": "cargo-registry", "busy": ()},)):
            for name in (".package-cache", ".package-cache-mutate"):
                with core.reap_locks([self.put(self.home / ".cargo", name)], create=False), self.assertRaisesRegex(core.ReapRefused, "lock-busy"):
                    clean.clean_act(dict(entry), "fixture", 1)
                self.assertTrue(cache.exists())

    def test_job_holds_are_counted_again_but_never_retried_or_converted_to_permission(self):
        self.add_job("J-0099", finished_ago=7 * 86400)
        root = self.home / ".cache/trimreaper/jobs/J-0099"
        self.put(root, "fixtures/.ut-retention-evidence")
        (root / "external").symlink_to(self.tmp / "outside")
        with mock.patch.object(core, "reap_offloaded_mirror", side_effect=AssertionError("do not probe overflow")), \
                mock.patch.object(clean, "reap_sweep", wraps=clean.reap_sweep) as sweep:
            out = clean.clean_pass(True, only=["finished-jobs"], report=False, policy={})
        self.assertFalse(out["errors"])
        self.assertEqual(sweep.call_count, 1)
        self.assertEqual(out["rungs"][-1]["jobs"]["repeatedHolds"], 1)
        self.assertEqual(out["summary"]["candidateBytes"], 0)
        self.assertTrue((root / "fixtures").exists())

    def test_mixed_dedupe_stops_before_next_clone_and_reports_partial_work(self):
        with mock.patch.object(clean.os, "uname", return_value=mock.Mock(sysname="Darwin")), \
                mock.patch.object(clean, "clean_dedupe_clone") as clone:
            result = clean.clean_dedupe_run([str(self.home)], False, deadline=0)
        self.assertEqual(result["incomplete"], "dedupe-time-limit")
        self.assertEqual(result["files"], 0)
        clone.assert_not_called()

    def test_small_cargo_registries_stay_between_builds(self):
        root = self.home / ".cargo/registry/src"
        file = self.put(root, "index/crate/example.rs")
        spec = {"name": "cargo-registry", "busy": (), "roots": lambda: [str(root)]}
        with mock.patch.object(clean, "CLEAN_FOLDERS", (spec,)):
            out = self.cli("clean", "--only", "cargo-registry", "--no-report")
        self.assertTrue(out["items"][0]["keep"].startswith("below-threshold:"))
        self.assertTrue(file.exists())

    def test_swift_build_parents_are_reserved_in_combined_steady_tagged_and_exact_passes(self):
        self.swift()
        self.put(self.repo, ".gitignore", b".build/\n.build-*/\n")
        self.git(self.repo, "commit", "-qam", "ignore builds")
        self.git(self.repo, "push", "-q")
        custom = self.repo / ".build-test"
        protected = [self.put(self.build, "arm64-apple-macosx/release/bin"), self.put(self.build, "build.db"), self.checkout,
                     self.put(custom, "out/Products/release"), self.put(custom, "build.db"), self.put(custom, ".lock"),
                     self.put(custom, "CACHEDIR.TAG", core.CACHEDIR_SIGNATURE), self.put(custom, "debug/CACHEDIR.TAG", core.CACHEDIR_SIGNATURE)]
        self.age(self.repo, 6)
        # Fail before any default action if the fixture could enumerate real temp/session roots.
        self.assertEqual(clean.clean_leftover_roots(), [])
        self.assertEqual(clean.clean_temp_roots(), [])
        self.assertEqual(clean.clean_clone_roots(), [])
        with clean.reap_locks([self.lock], create=False), mock.patch.object(clean, "clean_dedupe", return_value={}), \
                mock.patch.object(clean, "clean_compress", return_value={}):
            for options in ([], ["--steady"], ["--only", "project-dependencies"], ["--only", "tagged-caches"]):
                with self.subTest(options=options):
                    out = self.cli("clean", "--no-report", *options)
                    self.assertEqual(out["summary"]["done"], 0, out)
                    self.assertTrue(self.modules.exists())
                    self.assertTrue(all(p.exists() for p in protected))
            for parent in (self.build, custom):
                self.cli("clean", "--only", "project-dependencies", "--exact-path", str(parent), "--no-report", expect=2)
        out = self.cli("clean", "--only", "project-dependencies,tagged-caches,swift-module-caches", "--no-report")
        self.assertEqual(out["summary"]["done"], 3, out)
        self.assertTrue(all(p.exists() for p in protected))

    def test_swift_post_proof_arrival_and_replacement_fail_before_first_unlink(self):
        self.swift()
        nested = self.modules / "3XYZ"
        safe = self.put(self.modules, "Session.modulevalidation")
        leaf = nested / "App-ABCD1234.pcm"
        remove = clean.reap_remove_and_verify
        for mutation in ("new", "replace", "rewrite", "link", "chmod", "missing"):
            with self.subTest(mutation=mutation):
                self.age(self.repo, 6)
                original_ctime = self.modules.stat().st_ctime_ns
                def race(*args, **kwargs):
                    if mutation == "new":
                        self.put(nested, "original.txt")
                    elif mutation == "replace":
                        leaf.rename(self.tmp / "moved")
                        self.put(nested, leaf.name)
                    elif mutation == "rewrite":
                        leaf.write_bytes(b"new work")
                    elif mutation == "link":
                        os.link(leaf, self.tmp / "other-link")
                    elif mutation == "chmod":
                        leaf.chmod(0o400)
                    else:
                        leaf.unlink()
                    self.assertEqual(self.modules.stat().st_ctime_ns, original_ctime)
                    return remove(*args, **kwargs)
                with mock.patch.object(clean, "reap_remove_and_verify", side_effect=race) as remove_call:
                    out = self.select(self.modules)
                self.assertEqual(remove_call.call_count, 1, out)
                self.assertEqual(out["summary"]["done"], 0)
                self.assertEqual(out["items"][0]["outcome"], "refused")
                self.assertTrue(safe.exists())
                if mutation == "new":
                    self.assertTrue((nested / "original.txt").exists())
                    (nested / "original.txt").unlink()
                elif mutation == "link":
                    (self.tmp / "other-link").unlink()
                elif mutation == "chmod":
                    leaf.chmod(0o600)
                if mutation != "missing":
                    self.assertTrue(leaf.exists())

    def test_swift_rejects_missing_fresh_proof_and_swapped_package_lock(self):
        self.swift()
        with mock.patch.object(clean, "clean_swift_gates", return_value=None):
            out = self.select(self.modules)
        self.assertIn("swift-member-proof-missing", out["items"][0]["keep"])
        self.assertTrue(self.modules.exists())
        real = clean.clean_receipt
        def swap(phase, *args, **kwargs):
            real(phase, *args, **kwargs)
            if phase == "plan":
                self.lock.rename(self.tmp / "old-lock")
                self.put(self.build, ".lock")
                self.age(self.repo, 6)
        with mock.patch.object(clean, "clean_receipt", side_effect=swap):
            out = self.select(self.modules)
        self.assertEqual(out["summary"]["done"], 0)
        self.assertTrue(self.modules.exists())

    def test_nested_mount_never_listed_or_locked_and_action_rechecks_each_component(self):
        self.swift()
        mount = self.home / ".cache/agent-scratch/task/mount"
        mount.mkdir(parents=True)
        nested = self.clone("foreign", tracked={"package.json": "{}"}).rename(mount / "repo")
        self.put(nested, "node_modules/dep/data")
        self.put(nested, "cache/CACHEDIR.TAG", core.CACHEDIR_SIGNATURE)
        scan, lstat = os.scandir, os.lstat
        def guarded_scan(path):
            if isinstance(path, (str, Path)) and Path(path).is_relative_to(mount):
                self.fail("scanned beyond mount: " + str(path))
            return scan(path)
        def foreign(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            if str(path) == str(mount):
                return mock.Mock(st_dev=info.st_dev + 1, st_mode=info.st_mode)
            return info
        with mock.patch.object(os, "scandir", side_effect=guarded_scan), mock.patch.object(os, "lstat", side_effect=foreign):
            self.assertFalse(any(p.startswith(str(mount)) for p, _ in clean.clean_project_outputs([])))
            self.assertFalse(any(p.startswith(str(mount)) for p, _ in clean.clean_tagged_find([])))
            self.assertFalse(any(p.startswith(str(mount)) for p, _ in clean.clean_detached_rust_targets([])))
        entry = {"name": "swift-module-caches", "path": str(self.modules), "root": str(self.output), "kind": "debris", "repo": str(self.repo)}
        for point in (self.repo, self.build, self.output, self.modules):
            with self.subTest(point=point), mock.patch.object(clean, "clean_local_root", side_effect=lambda path: Path(path) != point), \
                    mock.patch.object(clean, "reap_locks") as locks:
                with self.assertRaisesRegex(core.ReapRefused, "outside-home-volume"):
                    clean.clean_act(entry, "fixture", 1)
                locks.assert_not_called()
        self.assertTrue(self.modules.exists())

    def test_incomplete_classification_includes_nested_work_not_policy_skips(self):
        for record in ({"errors": ["failed"]}, {"stopped": True}, {"incomplete": "deadline"}, {"summary": {"failed": 1}},
                       {"rungs": [{"incomplete": "timed out"}]}, {"rungs": [{"errors": ["failed"]}]},
                       {"rungs": [{"jobs": {"incomplete": True}}]}, {"rungs": [{"jobs": {"errors": [1]}}]}):
            self.assertIs(clean.clean_pass_incomplete(record), True, record)
        for rule in ("compress", "dedupe"):
            for partial in ({"errors": [1]}, {"incomplete": "deadline"}, {"deferred": 1}, {"skipped": "owner-busy"}):
                self.assertIs(clean.clean_pass_incomplete({rule: partial}), True)
        for skip in ("compressLogsIdleDays is 0 (off)", "no compressLogsRoots configured", None):
            self.assertIs(clean.clean_pass_incomplete({"compress": {"skipped": skip}, "rungs": [{"jobs": {"incomplete": None}}],
                                                     "dedupe": {"deferred": 0}, "summary": {"failed": 0}}), False)

    def test_partial_zero_and_low_nonzero_retry_after_debounce_even_without_new_event(self):
        policy = {"cleanAtPercent": 80, "cleanToPercent": 70}
        for percent in (77, 83):
            disk = {"usedBytes": percent << 30, "freeBytes": (100 - percent) << 30}
            for removed, partial, delay in ((0, True, 600), (0, False, 3600), (4096, True, 600), (4096, False, 600)):
                rung = {"name": "routine", "done": 0, "removedBytes": removed, "goalMet": False, "jobs": {"incomplete": partial}}
                out = {"summary": {"done": 0, "removedBytes": removed}, "rungs": [rung],
                       "diskAfter": disk, "goalMet": False, "remainingBytes": 5, "errors": []}
                with self.subTest(percent=percent, removed=removed, partial=partial), core.db() as conn, \
                        mock.patch.object(clean, "disk_state", return_value=disk), mock.patch.object(clean, "now", return_value=1000) as now, \
                        mock.patch.object(clean, "clean_pass", return_value=out):
                    with mock.patch.object(clean, "clean_auto_observe", return_value="pressure"):
                        clean.clean_auto(conn, policy, [], [], "one")
                    state = clean.clean_auto_state(conn)
                    self.assertEqual(state["removedBytes"], removed)
                    self.assertEqual(state.get("incomplete", False), partial)
                    now.return_value = 1599
                    self.assertIsNone(clean.clean_auto_observe(conn, policy, disk, "two"))
                    now.return_value = 1600
                    self.assertEqual(clean.clean_auto_observe(conn, policy, disk, "two"), "release")
                    if delay > 600:
                        self.assertIsNone(clean.clean_auto_observe(conn, policy, disk, "one"))
                    now.return_value = 1000 + delay
                    self.assertEqual(clean.clean_auto_observe(conn, policy, disk, "one"), "pressure" if percent >= 80 else "unfinished")

    def test_new_crossing_and_urgent_growth_wake_after_normal_cooldown(self):
        policy = {"cleanAtPercent": 80, "cleanToPercent": 70}
        state = {"at": 1000, "freeBytes": 21 << 30, "usedPercent": 79, "removedBytes": 0, "goalMet": False, "event": "one"}
        with core.db() as conn, mock.patch.object(clean, "now", return_value=1600), mock.patch.object(clean, "clean_auto_state", return_value=state):
            self.assertEqual(clean.clean_auto_observe(conn, policy, {"usedBytes": 80 << 30, "freeBytes": 20 << 30}, "one"), "pressure")
            state["usedPercent"] = 81
            self.assertEqual(clean.clean_auto_observe(conn, policy, {"usedBytes": 88 << 30, "freeBytes": 12 << 30}, "one"), "growth")
