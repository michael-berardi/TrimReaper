"""Regression tests for TrimReaper 0.26.2 reliability fixes:
- Offload refuses folders containing non-copyable special files (Unix sockets, FIFOs) cleanly instead of copying and failing verification.
- Offload skips clean git-unpushed checkouts inside a CACHEDIR.TAG tool cache root while still refusing dirty edits and real git repos.
- Verified TrimReaper offload symlink for `.git` passes reap_git_metadata_gate while arbitrary `.git` symlinks still fail closed.
- Custom SwiftPM `.build-*` directories beside Package.swift are discovered under project-dependencies (and ignored without Package.swift).
- Non-traversable (0600) directories emit one deduplicated unreadable error per directory, and vanished subfolders emit zero errors.
- Orphaned Colima VM disks under `_lima/_disks/colima-*` with no matching instance dir (and no `in_use_by`) are surfaced in clean_vm_inventory().
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from helpers import DAY, Home, ScratchHome
from trimreaper import clean, core, offload


EMPTY_TABLE = {"files": [], "commands": []}


class OffloadReliabilityTests(Home):
    def setUp(self):
        super().setUp()
        self.overflow = self.tmp / "overflow"
        self.overflow.mkdir()
        self._patches = [
            mock.patch.object(offload, "reads_recorded", lambda path: None),
            mock.patch.object(core, "reap_process_table", lambda: dict(EMPTY_TABLE)),
            mock.patch.object(core, "reap_holders", lambda *a, **kw: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def _age(self, path: Path, seconds: float = 2 * DAY) -> None:
        t = os.path.getmtime(path) - seconds
        for root, dirs, files in os.walk(path, followlinks=False):
            for name in files:
                p = os.path.join(root, name)
                if not os.path.islink(p):
                    try:
                        os.utime(p, (t, t))
                    except OSError:
                        pass
            try:
                os.utime(root, (t, t))
            except OSError:
                pass

    def test_offload_refuses_socket_without_copying(self):
        folder = self.home / ".cache" / "ev-sock"
        folder.mkdir(parents=True)
        (folder / "payload.bin").write_bytes(b"x" * 2048)
        old_cwd = os.getcwd()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            os.chdir(folder)
            s.bind("s")
        finally:
            os.chdir(old_cwd)
            s.close()
        self._age(folder)
        stats = offload.tree_stats(folder)
        self.assertEqual(stats["special"], "socket")
        item = {
            "path": folder,
            "dest": self.overflow / "home" / ".cache" / "ev-sock",
            "owner": "ev-sock",
            "jobs": False,
            "quiet": 3600,
            "minBytes": 0,
            "reads": "recorded",
        }
        with mock.patch.object(offload, "changed_entry", lambda info: info.st_mtime):
            stats = offload.tree_stats(folder)
            why = offload.refusal(item, stats, dict(EMPTY_TABLE), os.path.getmtime(folder) + 2 * DAY, {})
        self.assertEqual(why, "special-file:socket")

    def test_offload_refuses_fifo_without_copying(self):
        folder = self.home / ".cache" / "ev-fifo"
        folder.mkdir(parents=True)
        os.mkfifo(folder / "pipe")
        stats = offload.tree_stats(folder)
        self.assertEqual(stats["special"], "fifo")
        item = {
            "path": folder,
            "dest": self.overflow / "home" / ".cache" / "ev-fifo",
            "owner": "ev-fifo",
            "jobs": False,
            "quiet": 3600,
            "minBytes": 0,
            "reads": "recorded",
        }
        with mock.patch.object(offload, "changed_entry", lambda info: info.st_mtime):
            why = offload.refusal(item, stats, dict(EMPTY_TABLE), os.path.getmtime(folder) + 2 * DAY, {})
        self.assertEqual(why, "special-file:fifo")

    def test_offload_skips_clean_unpushed_nested_git_inside_cachedir_tag_tool_cache(self):
        cache = self.home / ".cache" / "tool-cache"
        cache.mkdir(parents=True)
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        nested = cache / "git-v1" / "checkouts" / "pkg"
        nested.mkdir(parents=True)
        subprocess.run(["git", "-C", str(nested), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(nested), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(nested), "config", "user.name", "Test"], check=True)
        (nested / "README.md").write_text("upstream checkout\n")
        subprocess.run(["git", "-C", str(nested), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(nested), "commit", "-qm", "init"], check=True)
        stats = offload.tree_stats(cache)
        self.assertIn(str(nested), stats["repos"])
        self.assertIsNone(offload.git_refusal(cache, stats))

        # Uncommitted local edits inside a tagged root MUST still be refused
        (nested / "README.md").write_text("local edit\n")
        dirty_why = offload.git_refusal(cache, stats)
        self.assertIsNotNone(dirty_why)
        self.assertTrue(dirty_why.startswith("git-dirty:"), dirty_why)

        # A real git repository that happens to also contain CACHEDIR.TAG is STILL checked for git-unpushed
        real_repo = self.home / ".cache" / "real-repo"
        real_repo.mkdir(parents=True)
        (real_repo / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        subprocess.run(["git", "-C", str(real_repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(real_repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(real_repo), "config", "user.name", "Test"], check=True)
        (real_repo / "a.txt").write_text("work\n")
        subprocess.run(["git", "-C", str(real_repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(real_repo), "commit", "-qm", "init"], check=True)
        real_stats = offload.tree_stats(real_repo)
        why = offload.git_refusal(real_repo, real_stats)
        self.assertIsNotNone(why)
        self.assertTrue(why.startswith("git-unpushed:") or why.startswith("git-dirty:"), why)


class VerifiedOffloadDotGitTests(Home):
    def setUp(self):
        super().setUp()
        self.overflow_root = self.tmp / "overflow-vol"
        self.overflow = self.overflow_root / "home"
        self.overflow.mkdir(parents=True)
        patch = mock.patch.object(core, "reap_overflow_home", lambda: str(self.overflow))
        patch.start()
        self.addCleanup(patch.stop)

    def test_verified_offload_dot_git_symlink_passes_metadata_gate(self):
        repo = self.home / "dev" / "offloaded-git-repo"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "README.md").write_text("hi\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

        dot_git = repo / ".git"
        mirror = self.overflow / dot_git.relative_to(self.home)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(dot_git, mirror)
        shutil.rmtree(dot_git)
        os.symlink(mirror, dot_git)

        # Verified TrimReaper offload symlink resolves cleanly
        gate = core.reap_git_metadata_gate(str(repo))
        self.assertEqual(gate["roots"], [str(mirror)])

        # Arbitrary non-overflow .git symlink MUST still fail closed
        evil = self.tmp / "evil-git"
        shutil.copytree(mirror, evil)
        dot_git.unlink()
        os.symlink(evil, dot_git)
        with self.assertRaisesRegex(core.ReapRefused, "^git-error:unsafe-metadata:symlink$"):
            core.reap_git_metadata_gate(str(repo))


class CleanReliabilityTests(ScratchHome):
    def setUp(self):
        super().setUp()
        self._patches = [
            mock.patch.object(clean, "clean_running", lambda: set()),
            mock.patch.object(clean, "reap_process_table", lambda: dict(EMPTY_TABLE)),
            mock.patch.object(core, "reap_process_table", lambda: dict(EMPTY_TABLE)),
            mock.patch.object(core, "reap_item_holders", lambda *a, **kw: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def test_custom_swiftpm_dot_build_dash_output_requires_package_swift(self):
        repo = self.home / "dev" / "swift-pkg"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / ".gitignore").write_text(".build-*\n")
        (repo / "Package.swift").write_text("// swift-tools-version: 5.9\n")
        build_dir = repo / ".build-cargo" / "debug"
        build_dir.mkdir(parents=True)
        (build_dir / "obj.o").write_bytes(b"o" * 1024)

        other_repo = self.home / "dev" / "non-swift-repo"
        other_repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(other_repo), "init", "-q"], check=True)
        (other_repo / ".build-notes").mkdir()
        (other_repo / ".build-notes" / "memo.txt").write_text("keep\n")

        errors = []
        found = clean.clean_project_outputs(errors, wide=False)
        paths = {p for p, _ in found}
        self.assertIn(str(repo / ".build-cargo"), paths)
        self.assertNotIn(str(other_repo / ".build-notes"), paths)

    def test_non_traversable_dir_emits_single_deduplicated_error(self):
        job_dir = Path(core.reap_cache_root()) / "J-0773" / "no-exec-dir"
        (job_dir / "child1").mkdir(parents=True)
        (job_dir / "child2").mkdir(parents=True)
        os.chmod(job_dir, 0o600)
        self.addCleanup(os.chmod, job_dir, 0o700)
        errors = []
        clean.clean_job_outputs(errors, clean.CLEAN_PROJECT_OUTPUTS)
        clean.clean_job_outputs(errors, {**clean.CLEAN_PROJECT_OUTPUTS, **clean.CLEAN_WIDE_OUTPUTS})
        eacces = [e for e in errors if "no-exec-dir" in str(e)]
        self.assertEqual(len(eacces), 1, errors)

    def test_vanished_subfolder_in_tagged_find_is_not_an_error(self):
        scratch = Path(core.reap_agent_scratch_root())
        parent = scratch / "churn-parent"
        vanishing = parent / "ephemeral-sub"
        vanishing.mkdir(parents=True)
        real_scandir = os.scandir

        def scandir_that_removes_sub(path):
            ctx = real_scandir(path)
            if os.path.realpath(str(path)) == os.path.realpath(str(parent)):
                # Snapshot entries while vanishing still exists, then delete vanishing before the stack pops it
                entries = list(ctx)
                ctx.close()
                shutil.rmtree(vanishing, ignore_errors=True)

                class _ListCtx:
                    def __enter__(self_inner):
                        return iter(entries)

                    def __exit__(self_inner, *a):
                        return False

                return _ListCtx()
            return ctx

        errors = []
        with mock.patch.object(clean, "clean_tagged_roots", lambda errs, steady=False: [str(scratch)]), \
             mock.patch.object(os, "scandir", side_effect=scandir_that_removes_sub):
            clean.clean_tagged_find(errors, steady=True)
        matching = [e for e in errors if "ephemeral-sub" in str(e)]
        self.assertEqual(matching, [], errors)

    def test_orphaned_colima_disk_reported_and_in_use_by_excluded(self):
        colima_home = self.home / ".colima"
        orphan_disk = colima_home / "_lima" / "_disks" / "colima-j9999" / "datadisk"
        orphan_disk.parent.mkdir(parents=True)
        orphan_disk.write_bytes(b"d" * 8192)
        in_use_disk = colima_home / "_lima" / "_disks" / "colima-j8888" / "datadisk"
        in_use_disk.parent.mkdir(parents=True)
        in_use_disk.write_bytes(b"d" * 8192)
        (in_use_disk.parent / "in_use_by").write_text("colima-j8888\n")
        with mock.patch.dict(os.environ, {"COLIMA_HOME": str(colima_home)}):
            inv = clean.clean_vm_inventory()
        orphans = [i for i in inv if i.get("kind") == "vm-disk-orphan"]
        self.assertEqual(len(orphans), 1, inv)
        self.assertEqual(orphans[0]["name"], "colima:j9999")
        self.assertTrue(orphans[0]["orphaned"])
        self.assertGreater(orphans[0]["bytes"], 0)


if __name__ == "__main__":
    unittest.main()
