"""Regression tests for trimreaper status scan performance and output equivalence."""
from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import core


def _strip_volatile(out: dict) -> dict:
    cleaned = json.loads(json.dumps(out))
    cleaned.pop("at", None)
    cleaned.pop("elapsedSeconds", None)
    cleaned.pop("dfFreeBytes", None)
    if isinstance(cleaned.get("agentScratch"), list):
        for entry in cleaned["agentScratch"]:
            if isinstance(entry.get("idleProof"), dict):
                entry["idleProof"].pop("elapsed", None)
    return cleaned


class TestFoldAndProtectedEquivalence(unittest.TestCase):
    def test_fast_fold_protected_and_is_git_match_nfkc_casefold(self) -> None:
        samples = [
            "", ".", "..", "index.js", "README.md", "node_modules",
            ".git", ".GIT", ".Git", "\uff0egit", ".gitmodules",
            ".env", ".ENV", ".Env.local", ".env.example", "\uff0eenv", "\uff0eENV.local",
            ".dev.vars", ".DEV.VARS.prod", "\uff0edev.vars",
            ".wrangler", ".Wrangler", ".WRANGLER", "\uff0ewrangler",
            ".vercel", ".VERCEL", "\uff0evercel",
            "cafe\u0301", "caf\u00e9", "\ufb01le.txt",
        ]
        for s in samples:
            expected_fold = unicodedata.normalize("NFKC", s).casefold()
            self.assertEqual(core.reap_fold(s), expected_fold, repr(s))
            expected_prot = expected_fold in core.REAP_PROTECTED_ROOTS or expected_fold.startswith(core.REAP_PROTECTED_PREFIXES)
            self.assertEqual(core.reap_protected(s), expected_prot, repr(s))
            self.assertEqual(core.reap_is_git(s), expected_fold == ".git", repr(s))


class TestStatusWalkPerfAndEquivalence(Home):
    core_disk_percent = 50
    config_extra = {
        "scratchRoot": "~/.cache/agent-scratch",
        "policy": {"evidenceExpiryDays": 1, "cloneArchive": "keep"},
    }

    def _make_tree(self, root: Path, dirs: int = 4, files_per_dir: int = 8, old: bool = False) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        for d in range(dirs):
            sub = root / f"pkg_{d:02d}" / "lib"
            sub.mkdir(parents=True, exist_ok=True)
            for f in range(files_per_dir):
                p = sub / f"file_{f:02d}.js"
                p.write_bytes(b"x" * ((f + 1) * 512))
        # Hardlink and symlink inside tree
        os.link(root / "pkg_00" / "lib" / "file_00.js", root / "pkg_00" / "hardlink.js")
        os.symlink("file_00.js", root / "pkg_00" / "lib" / "sym.js")
        if old:
            old_ts = time.time() - 3 * 86400
            for dirpath, dirnames, filenames in os.walk(root, topdown=False):
                for name in filenames:
                    p = os.path.join(dirpath, name)
                    if not os.path.islink(p):
                        os.utime(p, (old_ts, old_ts))
                os.utime(dirpath, (old_ts, old_ts))
        return root

    def _build_fixture(self) -> Path:
        scratch = self.home / ".cache" / "agent-scratch"
        # 5 recent unmarked folders (triggers bounded thread-pool path)
        for i in range(5):
            self._make_tree(scratch / f"recent-{i}", dirs=3, files_per_dir=6, old=False)
        # 1 folder with a protected leaf
        prot = self._make_tree(scratch / "has-secret", dirs=2, files_per_dir=4, old=False)
        (prot / ".env.local").write_text("SECRET=1\n")
        # 1 disposable (marked) folder with no protected leaves
        disp = self._make_tree(scratch / "disposable-clean", dirs=3, files_per_dir=6, old=False)
        (disp / (core.REAP_MARKER_PREFIX + core.REAP_DISPOSABLE)).write_text("ok\n")
        # 1 disposable folder containing a clean pushed git repo
        repo_dir = scratch / "disposable-git"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / (core.REAP_MARKER_PREFIX + core.REAP_DISPOSABLE)).write_text("ok\n")
        remote = self.home / "remotes" / "r.git"
        remote.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        repo = repo_dir / "repo"
        repo.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, env=env)
        (repo / "a.txt").write_text("hello\n")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True, capture_output=True, env=env)
        subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True, env=env)
        return scratch

    def test_core_never_imports_ctypes_or_calls_os_fork(self) -> None:
        """TrimReaper core is vendored into long-running threaded hosts; ctypes and os.fork are forbidden."""
        source = inspect.getsource(core)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".")[0], "ctypes", "core.py must not import ctypes")
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    self.assertNotEqual(node.module.split(".")[0], "ctypes", "core.py must not import from ctypes")
                    if node.module == "os":
                        for alias in node.names:
                            self.assertNotEqual(alias.name, "fork", "core.py must not import os.fork")
            elif isinstance(node, ast.Attribute):
                if node.attr == "fork" and isinstance(node.value, ast.Name) and node.value.id == "os":
                    self.fail("core.py must not reference os.fork")
        self._build_fixture()
        if hasattr(os, "fork"):
            with mock.patch.object(os, "fork", side_effect=AssertionError("os.fork must not be called")):
                out = core.tool_reap_status({"items": True})
        else:
            out = core.tool_reap_status({"items": True})
        self.assertGreater(len(out["agentScratch"]), 0)

    def test_status_output_equivalence_fast_vs_sequential_fallback(self) -> None:
        self._build_fixture()
        fast_out = _strip_volatile(core.tool_reap_status({"items": True}))
        # Force sequential + synchronous process-table fallback by wrapping reap_audit_item
        real_audit_item = core.reap_audit_item
        with mock.patch.object(core, "reap_audit_item", side_effect=real_audit_item):
            seq_out = _strip_volatile(core.tool_reap_status({"items": True}))
        self.assertEqual(fast_out, seq_out)

    def test_no_duplicate_walks_or_eager_vendored_scans_on_disposable_tree(self) -> None:
        """Regression guard: auditing a disposable tree with no protected leaves must not walk it
        multiple times for vendored templates, protected scan, sizing, and audit-mode last-look."""
        scratch = self.home / ".cache" / "agent-scratch"
        disp = self._make_tree(scratch / "disp-one", dirs=8, files_per_dir=6, old=False)
        (disp / (core.REAP_MARKER_PREFIX + core.REAP_DISPOSABLE)).write_text("ok\n")
        disp_real = os.path.realpath(str(disp))

        fd_walks = 0
        vendored_calls = 0
        fd_scandir_calls = 0
        stat_calls = 0
        real_fd_walk = core.reap_fd_walk
        real_vendored = core.reap_vendored_templates
        real_scandir = os.scandir
        real_stat = os.stat

        def count_fd_walk(top, *args, **kwargs):
            nonlocal fd_walks
            if os.path.realpath(str(top)) == disp_real:
                fd_walks += 1
            return real_fd_walk(top, *args, **kwargs)

        def count_vendored(path, *args, **kwargs):
            nonlocal vendored_calls
            if os.path.realpath(str(path)) == disp_real:
                vendored_calls += 1
            return real_vendored(path, *args, **kwargs)

        def count_scandir(path="."):
            nonlocal fd_scandir_calls
            if isinstance(path, int):
                fd_scandir_calls += 1
            return real_scandir(path)

        def count_stat(*args, **kwargs):
            nonlocal stat_calls
            if kwargs.get("dir_fd") is not None:
                stat_calls += 1
            return real_stat(*args, **kwargs)

        # Count directories and total entries in disp (1 root + 8 pkg_* + 8 lib = 17 dirs, ~67 entries)
        expected_dirs = sum(1 for _ in os.walk(disp_real))
        expected_entries = sum(len(d) + len(f) for _, d, f in os.walk(disp_real))
        with mock.patch.object(core, "reap_fd_walk", side_effect=count_fd_walk), \
             mock.patch.object(core, "reap_vendored_templates", side_effect=count_vendored), \
             mock.patch.object(core.os, "scandir", side_effect=count_scandir), \
             mock.patch.object(core.os, "stat", side_effect=count_stat):
            out = core.tool_reap_status({"items": True})

        self.assertEqual(len(out["agentScratch"]), 1)
        self.assertEqual(out["agentScratch"][0]["state"], "reapable")
        self.assertGreater(out["agentScratch"][0]["bytes"], 0)
        # Exactly ONE full-tree walk (reap_protected_scan with shared size_out), ZERO eager vendored scans,
        # and single-walk bounds on both descriptor scandir and dir_fd stat counts.
        self.assertEqual(fd_walks, 1, f"expected 1 walk of disposable tree, got {fd_walks}")
        self.assertEqual(vendored_calls, 0, f"expected 0 eager vendored scans, got {vendored_calls}")
        self.assertLessEqual(fd_scandir_calls, expected_dirs + 10, f"expected <= {expected_dirs + 10} fd scandir calls (1 walk + root marker checks + 3 parents read twice for markers), got {fd_scandir_calls}")
        self.assertLessEqual(stat_calls, expected_entries + 6, f"expected <= {expected_entries + 6} dir_fd stat calls (1 walk), got {stat_calls}")


if __name__ == "__main__":
    unittest.main()


class SizeDeadlineEveryEntry(unittest.TestCase):
    def test_size_deadline_is_checked_before_every_entry(self):
        import tempfile
        from unittest import mock
        from trimreaper import core
        with tempfile.TemporaryDirectory() as raw:
            tmp = os.path.realpath(raw)
            for i in range(3):
                open(os.path.join(tmp, f"f{i}"), "w").close()
            clock = iter([0.0, 0.0] + [100.0] * 50)
            with mock.patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
                out = core.reap_metadata_size(tmp, 10)
            self.assertFalse(out["complete"])
            self.assertEqual(out["reason"], "size-time-limit")
