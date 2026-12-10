"""Synthetic: the clone-dedupe target keeps every path's bytes, mode and times, and never touches code, links or live jobs."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import unittest.mock
from contextlib import contextmanager
from pathlib import Path

from trimreaper import clean, host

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


class Hardening0291(Base):
    """Regression tests pinning both directions for the 0.29.1 dedupeRoots hardening fixes."""

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_open_file_is_left_alone_so_writes_survive_while_closed_twin_is_cloned(self):
        a = write(self.tmp / "a" / "data.bin")
        b = write(self.tmp / "b" / "data.bin")
        c = write(self.tmp / "c" / "data.bin")
        inode_b, inode_c = os.lstat(b).st_ino, os.lstat(c).st_ino
        with open(b, "r+b") as handle:
            done = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
            self.assertEqual((done["files"], done.get("held"), done["errors"]), (1, 1, []))
            self.assertEqual(os.lstat(b).st_ino, inode_b)  # open file kept its inode
            self.assertNotEqual(os.lstat(c).st_ino, inode_c)  # closed twin became a clone
            handle.seek(0)
            handle.write(b"LIVE")
            handle.flush()
        self.assertTrue(b.read_bytes().startswith(b"LIVE"))  # write to the open handle was not lost
        self.assertEqual((a.read_bytes(), c.read_bytes()), (DATA, DATA))
        self.assertEqual(list(self.tmp.rglob("*" + clean.CLEAN_DEDUPE_TEMP)), [])

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_open_sqlite_store_is_skipped_until_closed(self):
        src_db = self.tmp / "a" / "store.db"
        src_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(src_db))
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body BLOB)")
        conn.execute("INSERT INTO items (body) VALUES (?)", (b"z" * (300 * 1024),))
        conn.commit()
        conn.close()
        raw = src_db.read_bytes()
        a = write(src_db, raw)
        b = write(self.tmp / "b" / "store.db", raw)
        inode_b = os.lstat(b).st_ino

        live = sqlite3.connect(str(b))
        live.execute("SELECT count(*) FROM items").fetchall()  # ensures SQLite opens the file descriptor
        try:
            blocked = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
            self.assertEqual((blocked["files"], blocked.get("held"), blocked["errors"]), (0, 1, []))
            self.assertEqual(os.lstat(b).st_ino, inode_b)
            live.execute("INSERT INTO items (body) VALUES (?)", (b"kept-write",))
            live.commit()
        finally:
            live.close()

        # Confirm the committed write survived on disk.
        check = sqlite3.connect(str(b))
        try:
            self.assertEqual(check.execute("SELECT count(*) FROM items").fetchone()[0], 2)
        finally:
            check.close()

        # Once closed and identical again, the clone swap succeeds.
        b_closed = write(self.tmp / "c" / "store.db", raw)
        inode_c = os.lstat(b_closed).st_ino
        done = clean.clean_dedupe_run([str(a.parent), str(b_closed.parent)], dry_run=False, at=self.now)
        self.assertEqual((done["files"], done.get("held", 0), done["errors"]), (1, 0, []))
        self.assertNotEqual(os.lstat(b_closed).st_ino, inode_c)
        self.assertEqual(clean.clean_dedupe_private_bytes(str(b_closed)), 0)

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_open_handle_probe_failure_fails_closed(self):
        write(self.tmp / "a" / "corpus.bin")
        b = write(self.tmp / "b" / "corpus.bin")
        inode_b = os.lstat(b).st_ino
        with unittest.mock.patch.object(clean, "clean_compress_held", side_effect=clean.ReapRefused("probe-timeout:lsof")):
            done = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertEqual((done["files"], done.get("held"), done["errors"]), (0, 1, []))
        self.assertEqual(os.lstat(b).st_ino, inode_b)
        self.assertEqual(list(self.tmp.rglob("*" + clean.CLEAN_DEDUPE_TEMP)), [])

    def test_sqlite_with_wal_or_journal_sidecar_is_skipped_but_closed_sqlite_qualifies(self):
        closed = write(self.tmp / "closed.db")
        wal = write(self.tmp / "wal.db")
        (self.tmp / "wal.db-wal").write_bytes(b"wal")
        journal = write(self.tmp / "journal.sqlite3")
        (self.tmp / "journal.sqlite3-journal").write_bytes(b"j")
        self.assertIsNotNone(clean.clean_dedupe_candidate(str(closed), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(wal), self.now))
        self.assertIsNone(clean.clean_dedupe_candidate(str(journal), self.now))

    def test_policy_dedupe_roots_refuse_job_cache_roots_descendants_ancestors_and_symlinks(self):
        home = self.tmp / "home"
        cache_root = home / ".cache" / "jobs"
        coord_root = home / ".cache" / "ut-coordinator"
        (cache_root / "J-0001").mkdir(parents=True)
        (coord_root / "J-0002").mkdir(parents=True)
        sibling = home / ".cache" / "datasets"
        sibling.mkdir(parents=True)
        dev = home / "dev"
        dev.mkdir(parents=True)
        link = dev / "coord-link"
        link.symlink_to(coord_root)

        errors: list = []
        policy = {
            "coordinatorRoots": ["~/.cache/ut-coordinator"],
            "dedupeRoots": [
                "~/.cache/jobs",
                "~/.cache/jobs/J-0001",
                "~/.cache/ut-coordinator",
                "~/.cache/ut-coordinator/J-0002",
                "~/.cache",
                "~/dev/coord-link",
                "~/.cache/datasets",
                "~/dev",
            ],
        }
        with unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root):
            roots = clean.clean_dedupe_policy_roots(policy, errors)
        self.assertEqual(roots, [str(sibling), str(dev)])
        self.assertEqual(len(errors), 6, errors)
        self.assertTrue(all(e["error"] == "root-refused:job-cache-root" for e in errors), errors)

    def test_walk_and_unnested_skip_job_cache_roots_while_keeping_idle_job_folders(self):
        cache_parent = self.tmp / "cache"
        coord = cache_parent / "ut-coordinator"
        live_file = write(coord / "J-0001" / "live.bin")
        idle_file = write(coord / "J-0002" / "idle.bin")
        other_file = write(cache_parent / "datasets" / "ok.bin")

        # Walking parent with coord in skip_roots never enters coord/J-0001 or coord/J-0002.
        walked_parent = [p for p, _ in clean.clean_dedupe_walk([str(cache_parent)], self.now, skip_roots=(str(coord),))]
        self.assertEqual(walked_parent, [str(other_file)])

        # Unnesting preserves an explicitly admitted idle job folder below a skipped job-cache root.
        unnested = clean.clean_dedupe_unnested([str(cache_parent), str(coord / "J-0002")], skip_roots=(str(coord),))
        self.assertEqual(unnested, [str(cache_parent), str(coord / "J-0002")])
        walked_both = [p for p, _ in clean.clean_dedupe_walk(unnested, self.now, skip_roots=(str(coord),))]
        self.assertEqual(sorted(walked_both), sorted([str(other_file), str(idle_file)]))
        self.assertNotIn(str(live_file), walked_both)

    def test_protected_file_names_and_git_files_are_skipped_while_normal_files_qualify(self):
        folder = self.tmp / "proj"
        protected_files = [
            write(folder / ".env"),
            write(folder / ".env.local"),
            write(folder / ".dev.vars"),
            write(folder / ".dev.vars.production"),
            write(folder / ".wrangler"),
            write(folder / ".vercel"),
            write(folder / ".git"),
        ]
        normal_files = [
            write(folder / "env.txt"),
            write(folder / "data.bin"),
            write(folder / ".corpus.bin"),
        ]
        for p in protected_files:
            self.assertIsNone(clean.clean_dedupe_candidate(str(p), self.now), p.name)
        for p in normal_files:
            self.assertIsNotNone(clean.clean_dedupe_candidate(str(p), self.now), p.name)
        found = sorted(p for p, _ in clean.clean_dedupe_walk([str(folder)], self.now))
        self.assertEqual(found, sorted(str(p) for p in normal_files))

    @unittest.skipUnless(os.uname().sysname == "Darwin", "APFS clones need macOS")
    def test_protected_files_are_never_cloned_while_sibling_data_files_are(self):
        a_env = write(self.tmp / "a" / ".env.local")
        b_env = write(self.tmp / "b" / ".env.local")
        a_dat = write(self.tmp / "a" / "corpus.bin")
        b_dat = write(self.tmp / "b" / "corpus.bin")
        env_ino, dat_ino = os.lstat(b_env).st_ino, os.lstat(b_dat).st_ino
        done = clean.clean_dedupe_run([str(self.tmp)], dry_run=False, at=self.now)
        self.assertEqual((done["files"], done["errors"]), (1, []))
        self.assertEqual(os.lstat(b_env).st_ino, env_ino)
        self.assertNotEqual(os.lstat(b_dat).st_ino, dat_ino)
        self.assertEqual((a_env.read_bytes(), a_dat.read_bytes()), (DATA, DATA))

    def test_malformed_dedupe_roots_and_nul_bytes_are_rejected_without_raising(self):
        home = self.tmp / "home"
        dev = home / "dev"
        dev.mkdir(parents=True)
        with unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=home / ".cache" / "jobs"):
            for bad in ("~/dev", 123, True, {"path": "~/dev"}):
                errors: list = []
                self.assertEqual(clean.clean_dedupe_policy_roots({"dedupeRoots": bad}, errors), [])
                self.assertEqual(len(errors), 1, (bad, errors))
                self.assertIn("list of folder paths", errors[0]["error"])

            errors = []
            roots = clean.clean_dedupe_policy_roots(
                {"dedupeRoots": [123, None, True, "", "   ", "~/dev\x00bad", "~/dev"]},
                errors,
            )
            self.assertEqual(roots, [str(dev)])
            self.assertEqual(len(errors), 6, errors)
            self.assertTrue(all(e["error"] == "root-refused:invalid-path" for e in errors), errors)

        # check_policy rejects NUL bytes while accepting valid dedupeRoots.
        host.check_policy({"dedupeRoots": ["~/dev"]})
        with self.assertRaises(host.HostError):
            host.check_policy({"dedupeRoots": ["~/dev\x00bad"]})

    def test_clean_dedupe_surfaces_malformed_dedupe_roots_not_job_states_unreadable(self):
        home = self.tmp / "home"
        dev = home / "dev"
        cache_root = home / ".cache" / "jobs"
        (cache_root / "J-0001").mkdir(parents=True)
        dev.mkdir(parents=True)

        @contextmanager
        def fake_db():
            yield object()

        with unittest.mock.patch.object(clean, "db", fake_db), \
                unittest.mock.patch.object(clean, "rows", return_value=[{"id": "J-0001", "status": "running"}]), \
                unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                unittest.mock.patch.object(clean, "clean_dedupe_dep_roots", return_value=[]):
            out = clean.clean_dedupe(
                {clean.CLEAN_DEDUPE_NAME},
                True,
                {"dedupeRoots": [123, "~/dev\x00bad", str(cache_root), "~/dev"], "coordinatorRoots": []},
            )
        self.assertNotIn("skipped", out)
        error_texts = [e["error"] for e in out["errors"]]
        self.assertEqual(error_texts.count("root-refused:invalid-path"), 2, out)
        self.assertEqual(error_texts.count("root-refused:job-cache-root"), 1, out)
        self.assertEqual(out["roots"], 1, out)  # only ~/dev; running J-0001 and refused cache_root excluded

        # Reverse direction: an actual unreadable job table still reports job states unreadable.
        with unittest.mock.patch.object(clean, "db", side_effect=RuntimeError("db-locked")):
            failed = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": ["~/dev"]})
        self.assertIn("job states unreadable: db-locked", failed.get("skipped", ""))

    def test_unreadable_dedupe_root_is_skipped_while_real_policy_error_raises(self):
        home = self.tmp / "home"
        dev = home / "dev"
        cache_root = home / ".cache" / "jobs"
        (cache_root / "J-0001").mkdir(parents=True)
        dev.mkdir(parents=True)

        @contextmanager
        def fake_db():
            yield object()

        # Synthetic probe (PermissionError from clean_dedupe_roots): returns skipped instead of raising.
        with unittest.mock.patch.object(clean, "db", fake_db), \
                unittest.mock.patch.object(clean, "rows", return_value=[]), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                unittest.mock.patch.object(clean, "clean_dedupe_roots", side_effect=PermissionError(13, "Permission denied", str(cache_root))):
            skipped = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": [], "coordinatorRoots": []})
        self.assertIn("dedupe roots unreadable:", skipped.get("skipped", ""), skipped)
        self.assertEqual((skipped["files"], skipped["bytes"]), (0, 0))

        # Real unreadable cache_root (chmod 0o000): skipped while unreadable, succeeds once readable again.
        if os.geteuid() != 0:
            os.chmod(cache_root, 0o000)
            try:
                with unittest.mock.patch.object(clean, "db", fake_db), \
                        unittest.mock.patch.object(clean, "rows", return_value=[{"id": "J-0001", "status": "done"}]), \
                        unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)), \
                        unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                        unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                        unittest.mock.patch.object(clean, "clean_dedupe_dep_roots", return_value=[]):
                    real_skipped = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": [], "coordinatorRoots": []})
            finally:
                os.chmod(cache_root, 0o700)
            self.assertIn("dedupe roots unreadable:", real_skipped.get("skipped", ""), real_skipped)

            with unittest.mock.patch.object(clean, "db", fake_db), \
                    unittest.mock.patch.object(clean, "rows", return_value=[{"id": "J-0001", "status": "done"}]), \
                    unittest.mock.patch.object(clean, "clean_home", lambda *parts: os.path.join(str(home), *parts)), \
                    unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                    unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                    unittest.mock.patch.object(clean, "clean_dedupe_dep_roots", return_value=[]):
                readable = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": [], "coordinatorRoots": []})
            self.assertNotIn("skipped", readable, readable)
            self.assertEqual(readable["roots"], 1, readable)

        # Outer caller clean_pass still completes and preserves the skipped dedupe receipt.
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.row_factory = sqlite3.Row
        mem_conn.executescript(host.SCHEMA)
        self.addCleanup(mem_conn.close)

        @contextmanager
        def real_mem_db():
            yield mem_conn

        with unittest.mock.patch.object(clean, "db", real_mem_db), \
                unittest.mock.patch.object(clean, "clean_disk", return_value={"usedBytes": 50, "freeBytes": 50, "usedPercent": 50.0}), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                unittest.mock.patch.object(clean, "clean_dedupe_roots", side_effect=PermissionError(13, "Permission denied", str(cache_root))):
            passed = clean.clean_pass(True, only=[clean.CLEAN_DEDUPE_NAME], report=False, policy={"dedupeRoots": [], "coordinatorRoots": []})
        self.assertIn("dedupe roots unreadable:", passed["dedupe"].get("skipped", ""), passed)

        # Reverse direction: real policy errors (HostError) still raise out of clean_dedupe.
        with unittest.mock.patch.object(clean, "load_policy", side_effect=host.HostError("invalid policy")):
            with self.assertRaisesRegex(host.HostError, "invalid policy"):
                clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, None)
        with unittest.mock.patch.object(clean, "db", side_effect=host.HostError("bad config at db")):
            with self.assertRaisesRegex(host.HostError, "bad config at db"):
                clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": []})
        with unittest.mock.patch.object(clean, "db", fake_db), \
                unittest.mock.patch.object(clean, "rows", return_value=[]), \
                unittest.mock.patch.object(clean, "reap_cache_root", return_value=cache_root), \
                unittest.mock.patch.object(clean, "reap_agent_scratch_root", return_value=home / ".cache" / "missing-scratch"), \
                unittest.mock.patch.object(clean, "reap_clone_bases", side_effect=host.HostError("bad cloneBases")):
            with self.assertRaisesRegex(host.HostError, "bad cloneBases"):
                clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME}, True, {"dedupeRoots": [], "coordinatorRoots": []})


if __name__ == "__main__":
    unittest.main()
