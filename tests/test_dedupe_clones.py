"""Synthetic: the clone-dedupe target keeps every path's bytes, mode and times, and never touches code, links or live jobs."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from trimreaper import clean

OLD = time.time() - 2 * 86400
DATA = os.urandom(300 * 1024)


def write(path: Path, data: bytes = DATA, mode: int = 0o644, age: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)
    os.utime(path, (age, age))
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="trimreaper-dedupe-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # ctime cannot be backdated: judge age against a clock six hours and a minute ahead.
        self.now = time.time() + clean.CLEAN_DEDUPE_MIN_AGE_SECONDS + 60


class Rules(Base):
    def test_only_old_plain_data_files_qualify(self):
        plain = write(self.tmp / "plain.bin")
        self.assertIsNotNone(clean.clean_dedupe_candidate(str(plain), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(write(self.tmp / "tool", mode=0o755)), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(write(self.tmp / "lib.dat", b"\xcf\xfa\xed\xfe" + DATA)), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(write(self.tmp / "small.bin", b"x" * 1024)), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(plain), time.time()))  # changed within six hours
        os.link(plain, self.tmp / "hard.bin")
        self.assertIsNone(clean.clean_dedupe_candidate(str(plain), self.now))  # hard-linked
        os.symlink(self.tmp / "hard.bin", self.tmp / "link.bin")
        self.assertIsNone(clean.clean_dedupe_candidate(str(self.tmp / "link.bin"), self.now))

    def test_walk_skips_git_and_symlinked_folders(self):
        write(self.tmp / "a" / ".git" / "objects" / "big")
        target = write(self.tmp / "elsewhere" / "big")
        os.symlink(target.parent, self.tmp / "a" / "linked")
        found = [p for p, _ in clean.clean_dedupe_walk([str(self.tmp / "a")], self.now)]
        self.assertEqual(found, [])

    def test_roots_skip_live_and_unknown_job_folders(self):
        cache = self.tmp / "cache"
        for name in ("J-1", "J-2", "J-3", "notes"):
            (cache / name).mkdir(parents=True)
        roots = clean.clean_dedupe_roots(str(cache), None, {"J-1": "running", "J-2": "parked", "J-3": "cancelled"})
        self.assertEqual([Path(r).name for r in roots], ["J-2", "J-3"])


@unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
class Clone(Base):
    def test_copies_between_checkouts_in_a_policy_root_become_clones_but_git_and_code_stay(self):
        dev = self.tmp / "dev"
        a = write(dev / "site-a" / "corpus" / "book.txt")
        b = write(dev / "site-b" / "corpus" / "book.txt")
        write(dev / "site-a" / ".git" / "objects" / "pack.bin")
        git_copy = write(dev / "site-b" / ".git" / "objects" / "pack.bin")
        tool = write(dev / "site-b" / "bin" / "tool", mode=0o755)
        write(dev / "site-a" / "bin" / "tool", mode=0o755)
        ids = {p: os.lstat(p).st_ino for p in (b, git_copy, tool)}
        done = clean.clean_dedupe_run([str(dev)], dry_run=False, at=self.now)
        self.assertEqual((done["files"], done["errors"]), (1, []))
        self.assertNotEqual(os.lstat(b).st_ino, ids[b])
        self.assertEqual((os.lstat(git_copy).st_ino, os.lstat(tool).st_ino), (ids[git_copy], ids[tool]))
        self.assertEqual((a.read_bytes(), b.read_bytes()), (DATA, DATA))

    def test_duplicates_become_clones_with_identical_bytes_mode_and_times(self):
        a = write(self.tmp / "J-1" / "corpus.txt")
        b = write(self.tmp / "J-2" / "corpus.txt", mode=0o600, age=OLD - 3600)
        before = os.lstat(b)
        plan = clean.clean_dedupe_run([str(self.tmp)], dry_run=True, at=self.now)
        self.assertEqual((plan["files"], plan["bytes"]), (1, len(DATA)))
        self.assertEqual(os.lstat(b).st_ino, before.st_ino)  # a dry run changes nothing
        done = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertEqual((done["files"], done["errors"]), (1, []))
        after = os.lstat(b)
        self.assertNotEqual(after.st_ino, before.st_ino)
        self.assertEqual((b.read_bytes(), a.read_bytes()), (DATA, DATA))
        self.assertEqual((after.st_mode, after.st_mtime_ns), (before.st_mode, before.st_mtime_ns))
        b.write_bytes(b"changed")  # still independently writable
        self.assertEqual(a.read_bytes(), DATA)
        self.assertEqual(list(self.tmp.rglob("*" + clean.CLEAN_DEDUPE_TEMP)), [])

    def test_files_that_already_share_their_blocks_are_neither_redone_nor_counted(self):
        # 2026-10-30: every pass re-cloned the same pairs and reported 30 GB saved while the disk gained 3.8 GB.
        write(self.tmp / "J-1" / "corpus.txt")
        b = write(self.tmp / "J-2" / "corpus.txt")
        first = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertEqual(first["files"], 1)
        inode = os.lstat(b).st_ino
        again = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertEqual((again["files"], again["bytes"], again.get("alreadyShared")), (0, 0, 1))
        self.assertEqual(os.lstat(b).st_ino, inode)  # not replaced a second time
        self.assertEqual(clean.clean_dedupe_private_bytes(str(b)), 0)

    def test_a_file_changed_after_the_scan_is_left_alone(self):
        write(self.tmp / "J-1" / "x.bin")
        b = write(self.tmp / "J-2" / "x.bin")
        def racing_clone(src, dst):
            write(b, os.urandom(len(DATA)))  # a writer changes the target between scan and swap
            clean.clean_dedupe_clone(src, dst)

        before = b.read_bytes()
        done = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now, clone=racing_clone)
        self.assertEqual(done["files"], 0)
        self.assertNotEqual(b.read_bytes(), DATA)
        self.assertEqual(len(b.read_bytes()), len(before))
        self.assertEqual(list(self.tmp.rglob("*" + clean.CLEAN_DEDUPE_TEMP)), [])


class Elsewhere(Base):
    def test_off_macos_the_target_says_why_and_changes_nothing(self):
        b = write(self.tmp / "J-2" / "x.bin")
        write(self.tmp / "J-1" / "x.bin")
        inode = os.lstat(b).st_ino
        fake = os.uname_result(("Linux", "h", "6", "v", "x86_64"))
        with unittest.mock.patch.object(clean.os, "uname", return_value=fake):
            out = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertIn("macOS", out["skipped"])
        self.assertEqual((out["files"], os.lstat(b).st_ino), (0, inode))

    def test_the_target_is_a_named_clean_and_steady_target(self):
        self.assertIn("dedupe-clones", clean.CLEAN_NAMES)
        self.assertIn("dedupe-clones", clean.CLEAN_STEADY_NAMES)


class DependencyTrees(Base):
    """2026-11-26: 17 GB of byte-identical files sat in the node_modules of agent worktrees and live checkouts; the pass planned 0,
    because the roots were only trimreaper's own job folders, the size floor was 256 KB and the quiet window six hours."""

    def test_small_dependency_files_qualify_after_the_short_quiet_window(self):
        dep = write(self.tmp / "repo" / "node_modules" / "pkg" / "index.js", os.urandom(20 * 1024), age=time.time() - 3600)
        own = write(self.tmp / "repo" / "src" / "index.js", os.urandom(20 * 1024), age=time.time() - 3600)
        at = time.time() + clean.CLEAN_DEDUPE_DEP_MIN_AGE_SECONDS + 60   # ctime cannot be backdated
        self.assertIsNotNone(clean.clean_dedupe_candidate(str(dep), at))
        self.assertIsNone(clean.clean_dedupe_candidate(str(own), at))  # a repository's own file keeps the strict floor
        fresh = write(self.tmp / "repo" / "node_modules" / "pkg" / "new.js", os.urandom(20 * 1024), age=time.time())
        self.assertIsNone(clean.clean_dedupe_candidate(str(fresh), time.time()))  # an install still writing is left alone
        tiny = write(self.tmp / "repo" / "node_modules" / "pkg" / "tiny.js", b"x" * 1024, age=time.time() - 3600)
        self.assertIsNone(clean.clean_dedupe_candidate(str(tiny), at))

    def test_dependency_roots_are_found_in_clone_bases_but_never_inside_protected_or_git(self):
        base = self.tmp / "dev"
        (base / "a" / "node_modules").mkdir(parents=True)
        (base / ".seowt-b" / "site" / "node_modules").mkdir(parents=True)
        (base / "c" / ".wrangler" / "node_modules").mkdir(parents=True)
        (base / "d" / ".git" / "node_modules").mkdir(parents=True)
        with unittest.mock.patch.object(clean, "reap_clone_bases", return_value=[(base, None)]):
            found = sorted(clean.clean_dedupe_dep_roots([]))
        self.assertEqual(found, sorted([str(base / "a" / "node_modules"), str(base / ".seowt-b" / "site" / "node_modules")]))

    def test_policy_dedupe_roots_take_only_folders_inside_home(self):
        home = self.tmp / "home"
        (home / "dev" / "site-a").mkdir(parents=True)
        (home / "dev" / ".wrangler").mkdir(parents=True)
        (home / "dev" / "repo" / ".git").mkdir(parents=True)
        errors: list = []
        policy = {"dedupeRoots": ["~/dev", "~", "/", str(self.tmp), "~/dev/.wrangler", "~/dev/repo/.git", "~/missing"]}
        with unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)):
            roots = clean.clean_dedupe_policy_roots(policy, errors)
        self.assertEqual(roots, [str(home / "dev")])
        self.assertEqual(len(errors), 5, errors)  # home, /, outside home, a protected name and .git are refused by name
        self.assertTrue(all(e["error"] == "root-refused:must-be-a-folder-inside-home" for e in errors))
        self.assertEqual(clean.clean_dedupe_policy_roots({"dedupeRoots": []}, []), [])

    def test_walk_never_enters_protected_leaves(self):
        write(self.tmp / "nm" / ".wrangler" / "state.bin")
        write(self.tmp / "nm" / ".vercel" / "out.bin")
        self.assertEqual([p for p, _ in clean.clean_dedupe_walk([str(self.tmp / "nm")], self.now)], [])

    def test_coordinator_roots_take_only_idle_jobs_the_list_names(self):
        coord = self.tmp / "coord"
        for name in ("J-0001", "J-0002", "J-0003", "notes"):
            (coord / name).mkdir(parents=True)
        policy = {"coordinatorRoots": [str(coord)], "coordinatorJobListCommand": ["x"]}
        with unittest.mock.patch.object(clean, "clean_coord_batch", return_value={"J-0001": ("done", None), "J-0002": ("running", None)}):
            roots = clean.clean_dedupe_coord_roots(policy, [])
        self.assertEqual([Path(r).name for r in roots], ["J-0001"])
        errors = []
        with unittest.mock.patch.object(clean, "clean_coord_batch", return_value=None):
            self.assertEqual(clean.clean_dedupe_coord_roots(policy, errors), [])
        self.assertTrue(errors)  # an unreadable job list is named, never guessed

    def test_nested_roots_are_walked_once(self):
        a = str(self.tmp / "x")
        self.assertEqual(clean.clean_dedupe_unnested([a + "/y/node_modules", a, a]), [a])

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_duplicate_dependency_files_across_worktrees_become_clones(self):
        data = os.urandom(40 * 1024)
        a = write(self.tmp / "wt1" / "node_modules" / "p" / "lib.js", data, age=time.time() - 3600)
        b = write(self.tmp / "wt2" / "node_modules" / "p" / "lib.js", data, age=time.time() - 3600)
        done = clean.clean_dedupe_run([str(self.tmp / "wt1"), str(self.tmp / "wt2")], dry_run=False,
                                     at=time.time() + clean.CLEAN_DEDUPE_DEP_MIN_AGE_SECONDS + 60)
        self.assertEqual((done["files"], done["errors"]), (1, []))
        self.assertEqual(clean.clean_dedupe_private_bytes(str(b)), 0)
        self.assertEqual((a.read_bytes(), b.read_bytes()), (data, data))


if __name__ == "__main__":
    unittest.main()
