"""A retention marker on a folder keeps everything below it, on every path that can remove something, in a dry run and for real."""
import os
import subprocess
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from helpers import DAY, Home
from trimreaper import clean, core, offload

ROLLBACK = ".ut-retention-release-runtime-rollback"


class MarkerAbove(Home):
    core_disk_percent = 50
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def mark(self, folder: Path, name: str = ROLLBACK) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"")
        return folder

    def outputs(self, job: str) -> tuple:
        repo = self.clone(f"app-{job.lower().replace('-', '')}")
        node = self.put(repo, "node_modules/pkg/index.js").parent.parent
        target = self.put(repo, "target/debug/app.o").parent.parent
        self.put(target, "CACHEDIR.TAG", b"Signature: 8a477f597d28d172789f06886806bc55\n")
        self.add_job(job, repo)
        return repo, node, target

    def assert_kept(self, job: str, paths, why: str):
        for args in (("--dry-run",), ()):
            out = self.cli("reap", "--job", job, *args)
            self.assertEqual(out["deleted"], 0, out)
            self.assertTrue(out["items"], out)
            for item in out["items"]:
                self.assertEqual((item["outcome"], item["reason"]), ("refused", why), item)
            for path in paths:
                self.assertTrue(path.exists(), (args, path))

    # ---- the reported defect ----------------------------------------------------------------------------------------

    def test_a_marked_clone_keeps_its_target_and_node_modules(self):
        repo, node, target = self.outputs("J-0801")
        self.mark(repo)
        self.assert_kept("J-0801", (node, target), "retention-preserved:release-runtime-rollback")
        out = self.cli("reap", "--job", "J-0801", "--dry-run")
        self.assertEqual({i["retentionFrom"] for i in out["items"]}, {str(repo)})

    def test_the_same_clone_without_a_marker_still_gives_up_its_output(self):
        repo, node, target = self.outputs("J-0802")
        self.assertEqual(self.cli("reap", "--job", "J-0802", "--dry-run")["deleted"], 0)
        self.assertEqual(self.cli("reap", "--job", "J-0802")["deleted"], 2)
        self.assertFalse(node.exists() or target.exists())

    def test_every_preserving_class_and_every_parent_keeps_the_output(self):
        repo = self.clone("app-j0803", ignored=("node_modules/",))
        node = self.put(repo, "packages/web/node_modules/pkg/index.js").parent.parent
        self.add_job("J-0803", repo)
        for folder in (repo / "packages" / "web", repo / "packages", repo, self.dev, self.home):
            for label in ("evidence", "customer", "release-runtime-rollback"):
                marker = self.mark(folder, ".ut-retention-" + label) / (".ut-retention-" + label)
                with self.subTest(folder=folder.name, label=label):
                    self.assert_kept("J-0803", (node,), "retention-preserved:" + label)
                marker.unlink()
        self.assertEqual(self.cli("reap", "--job", "J-0803")["deleted"], 1)

    def test_a_disposable_marker_on_the_output_does_not_outrank_a_marked_clone(self):
        repo, node, target = self.outputs("J-0804")
        self.mark(repo)
        self.mark(node, ".ut-retention-disposable")
        self.assert_kept("J-0804", (node, target), "retention-preserved:release-runtime-rollback")

    def test_a_disposable_marker_on_the_clone_does_not_keep_its_output(self):
        repo, node, target = self.outputs("J-0805")
        self.mark(repo, ".ut-retention-disposable")
        self.assertEqual(self.cli("reap", "--job", "J-0805")["deleted"], 2)

    # ---- fail closed ------------------------------------------------------------------------------------------------

    def test_a_marker_that_cannot_be_judged_keeps_the_output(self):
        repo, node, target = self.outputs("J-0806")
        cases = {"unknown": lambda p: (p / ".ut-retention-mystery").write_bytes(b""),
                 "case": lambda p: (p / ".UT-Retention-Disposable").write_bytes(b""),
                 "link": lambda p: os.symlink("/nowhere", p / ".ut-retention-disposable"),
                 "folder": lambda p: (p / ".ut-retention-disposable").mkdir()}
        for name, make in cases.items():
            make(repo)
            with self.subTest(name):
                self.assert_kept("J-0806", (node, target), "retention-preserved:ambiguous")
            for entry in list(repo.iterdir()):
                if entry.name.casefold().startswith(".ut-retention-"):
                    entry.rmdir() if entry.is_dir() and not entry.is_symlink() else entry.unlink()

    def test_a_parent_that_cannot_be_listed_keeps_the_output(self):
        repo = self.clone("app-j0807", ignored=("node_modules/",))
        node = self.put(repo, "packages/web/node_modules/pkg/index.js").parent.parent
        item = {"path": str(node), "root": str(repo), "owner": "J-0807", "class": "job-clone-regenerable", "kind": "node_modules"}
        self.assertEqual(core.reap_item_retention(dict(item)), "disposable")
        os.chmod(repo / "packages", 0o311)  # enterable, not listable: a marker there would go unseen
        self.addCleanup(os.chmod, repo / "packages", 0o755)
        self.assertEqual(core.reap_marker_above(str(node)), ("ambiguous", str(repo / "packages")))
        self.assertEqual(core.reap_item_retention(dict(item)), "ambiguous")
        with self.assertRaisesRegex(core.ReapRefused, "retention:ambiguous"):
            clean.clean_folder_gates(str(node))

    def test_a_marker_written_after_the_last_look_stops_the_removal(self):
        repo, node, target = self.outputs("J-0808")
        real, calls = core.reap_vendored_templates, []
        def late(path):
            calls.append(path)
            self.mark(repo)
            return real(path)
        with mock.patch.object(core, "reap_vendored_templates", side_effect=late):
            out = self.cli("reap", "--job", "J-0808")
        self.assertTrue(calls)
        self.assertEqual(out["deleted"], 0, out)
        self.assertTrue(node.exists() and target.exists())

    # ---- the other removal paths ------------------------------------------------------------------------------------

    def test_a_marked_clone_base_keeps_an_expired_clone_whole(self):
        repo = self.clone("site-j0810")
        self.put(repo, "node_modules/pkg/index.js")
        self.add_job("J-0810", repo, finished_ago=4 * DAY)
        self.mark(self.dev)
        self.assert_kept("J-0810", (repo,), "retention-preserved:release-runtime-rollback")

    def test_a_marked_cache_root_keeps_job_caches_and_evidence_files(self):
        root = self.home / ".cache" / "trimreaper" / "jobs"
        shot = self.put(root, "J-0811/screens/home.png", b"0" * 2000)
        self.age(root / "J-0811", 20)
        self.add_job("J-0811", None, finished_ago=20 * DAY)
        self.mark(root)
        for args in (("--dry-run",), ()):
            out = self.cli("reap", "--job", "J-0811", "--expire-evidence", *args)
            self.assertEqual((out["expired"], out["files"], out["reason"]), (0, 0, "retention-preserved:release-runtime-rollback"), out)
            self.cli("reap", "--job", "J-0811", *args)
            self.assertTrue(shot.exists())

    def test_a_marked_parent_of_the_scratch_root_keeps_idle_scratch(self):
        task = self.put(self.home / ".cache" / "agent-scratch", "idle-task/out.log").parent
        self.age(task, 20)
        self.mark(self.home / ".cache")
        for args in (("--dry-run",), ()):
            self.assertEqual(self.cli("reap", "--scratch", *args)["deleted"], 0)
            self.assertTrue(task.exists())
        (self.home / ".cache" / ROLLBACK).unlink()
        out = self.cli("reap", "--scratch")
        self.assertEqual(out["deleted"], 1, out)

    def test_an_offloaded_folder_is_kept_by_a_marker_above_its_link_in_home(self):
        link_root = self.mark(self.home / "jobs")
        away = self.tmp / "away" / "J-0812"
        moved = self.put(away, "cache/blob").parent
        item = {"path": str(moved), "root": str(away), "link": str(link_root / "J-0812" / "cache"), "owner": "J-0812",
                "class": "job-cache-subdir", "ownership": "job-cache-dir-offloaded"}
        (link_root / "J-0812").mkdir()
        self.assertEqual(core.reap_item_marker_above(item), ("release-runtime-rollback", str(link_root)))

    def test_a_worktree_below_a_marked_folder_is_kept(self):
        repo = self.clone("lib")
        home = self.mark(self.home / "trees")
        tree = home / "old"
        self.git(repo, "worktree", "add", "-q", "--detach", str(tree))
        entry = {"path": str(tree), "git": {}, "gitdir": str(repo / ".git" / "worktrees" / "old"), "repo": str(repo)}
        with self.assertRaisesRegex(core.ReapRefused, "^retention:release-runtime-rollback$"):
            clean.clean_worktree_gates(entry, 0, {"files": [], "processes": {}})
        self.assertTrue(tree.exists())

    def test_a_marked_repository_keeps_its_worktree_entries(self):
        repo = self.clone("lib")
        tree = self.home / "trees" / "gone"
        self.git(repo, "worktree", "add", "-q", "--detach", str(tree))
        gitdir = repo / ".git" / "worktrees" / "gone"
        subprocess.run(["rm", "-rf", str(tree)], check=True)
        stamp = time.time() - 400 * DAY
        os.utime(gitdir / "gitdir", (stamp, stamp))
        entry = {"path": str(tree), "git": {}, "gitdir": str(gitdir), "repo": str(repo)}
        clean.clean_entry_gates(entry)
        self.mark(repo)
        with self.assertRaisesRegex(core.ReapRefused, "^retention:release-runtime-rollback$"):
            clean.clean_entry_gates(entry)
        self.assertEqual(core.reap_worktree_forget(str(repo / ".git"), str(gitdir), str(tree)),
                         "worktree-entry-kept:retention:release-runtime-rollback")
        self.assertTrue(gitdir.exists())

    def test_the_guarded_removal_itself_refuses_below_a_marked_parent(self):
        root = self.home / "caches" / "tool"
        path = self.put(root, "old/blob").parent
        self.mark(self.home / "caches")
        entry = {"name": "dev-tool-caches", "kind": "debris", "path": str(path), "root": str(root), "paths": [str(path)], "bytes": 0}
        with self.assertRaisesRegex(core.ReapRefused, "^retention:release-runtime-rollback$"):  # even when a rule's own last look says yes
            clean.clean_remove_folder(entry, uuid.uuid4().hex[:12], str(root), False, lambda: None)
        with self.assertRaisesRegex(core.ReapRefused, "^retention:release-runtime-rollback$"):
            clean.clean_extra_gates(entry, {"files": [], "processes": {}})
        self.assertTrue((path / "blob").exists())

    def test_loose_temp_files_in_a_marked_temp_folder_stay(self):
        root = self.home / "temp"
        blob = self.put(root, "old.bin")
        info = blob.stat()
        self.mark(root)
        entry = {"name": "agent-leftovers", "kind": "temp-file-batch", "path": str(root), "idleHours": 0,
                 "files": [("old.bin", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 4096)]}
        with mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(root), 24)]):
            with self.assertRaisesRegex(core.ReapRefused, "^retention:release-runtime-rollback$"):
                clean.clean_remove_temp_files(entry, "run")
        self.assertTrue(blob.exists())

    def test_a_tool_does_not_prune_a_marked_cache(self):
        store = self.home / "caches" / "store"
        self.put(store, "blob")
        self.mark(self.home / "caches")
        ran = self.home / "ran"
        tool = self.home / "fake-tool"
        tool.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
        tool.chmod(0o755)
        spec = {"name": "pnpm", "argv": [str(tool)], "busy": ("fake-busy",), "where": lambda: [str(store)]}
        with mock.patch.object(clean, "CLEAN_TOOLS", (spec,)):
            for args in (("--dry-run",), ()):
                out = self.cli("clean", "--only", "pnpm", *args)
                self.assertEqual(next(i for i in out["items"] if i["name"] == "pnpm")["keep"], "retention:release-runtime-rollback")
        clean.clean_run_tool({"name": "pnpm", "kind": "tool-cache", "spec": spec, "paths": [str(store)]}, "run")  # marked after the plan
        self.assertFalse(ran.exists())

    def test_gzip_keeps_the_originals_of_a_marked_folder(self):
        logs = self.home / ".agent-history"
        log = self.put(logs, "deep/one.jsonl", b"a" * 200_000)
        self.mark(logs)
        self.write_config({"policy": {"compressLogsRoots": ["~/.agent-history"], "compressLogsIdleDays": 1, "compressLogsMode": "gzip"}})
        with mock.patch.object(clean, "now", lambda: time.time() + 5 * DAY), mock.patch.object(clean, "clean_compress_held", lambda p: False):
            for args in (("--dry-run",), ()):
                out = self.cli("clean", "--only", "compress-logs", *args)["compress"]
                self.assertEqual((out["planned"], out["files"], out["kept"]), (0, 0, {"retention": 1}), out)
            self.assertEqual(clean.clean_compress_gzip_one("/usr/bin/gzip", str(log), log.lstat(), time.monotonic() + 60),
                             "retention:release-runtime-rollback")
        self.assertEqual([p.name for p in log.parent.iterdir()], ["one.jsonl"])

    def test_an_orphan_below_a_marked_overflow_folder_is_kept(self):
        root = self.tmp / "volume"
        mirror = self.put(root / "home" / "jobs", "J-0813/blob").parent
        gone = self.home / "jobs" / "J-0813"
        self.mark(root / "home")
        found = [(mirror, gone, None, {})]
        with mock.patch.object(offload, "mirrors_of", lambda cfg: found):
            for dry in (True, False):
                out = offload.prune_orphans({"root": root}, {}, dry)
                self.assertEqual((out["pruned"], out["kept"][0]["why"]), ([], "retention:release-runtime-rollback"), out)
            self.assertTrue(mirror.exists())
            (root / "home" / ROLLBACK).unlink()
            self.assertEqual(len(offload.prune_orphans({"root": root}, {}, False)["pruned"]), 1)


if __name__ == "__main__":
    unittest.main()
