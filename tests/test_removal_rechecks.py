"""Every remover looks at the retention markers, and a dedupe swap at the file, once more right before it acts; shared data counts once."""
import contextlib
import ctypes
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import DAY, GIT_ENV, Home
from test_cached_audit import CachedAudit as _CachedAudit
from test_dedupe_clones import Base as DedupeBase
from test_scratch_regen import MergedWorktrees as _MergedWorktrees
from trimreaper import audit, clean, core, offload

CUSTOMER = ".ut-retention-customer"
DISPOSABLE = ".ut-retention-disposable"
NOBODY = {"files": [], "commands": [], "filesFolded": [], "commandsFolded": []}
MIB = 1 << 20


def mark(folder: Path, name: str = CUSTOMER) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"")
    return folder / name


def clonefile(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.clonefile(os.fsencode(source), os.fsencode(target), 0) != 0:
        raise unittest.SkipTest(f"no clones on this volume: errno {ctypes.get_errno()}")


BAD_DISPOSABLE = {  # named disposable, but not a plain file of this user with one link
    "folder": lambda p: (p / DISPOSABLE).mkdir(),
    "link": lambda p: os.symlink("/nowhere", p / DISPOSABLE),
    "hard link": lambda p: ((p / "twin").write_bytes(b""), os.link(p / "twin", p / DISPOSABLE)),
    "case": lambda p: (p / ".UT-Retention-Disposable").write_bytes(b""),
}


@unittest.skipUnless(sys.platform == "darwin", "APFS clones")
class HardLinkSwap(DedupeBase):
    """dedupe-clones replaces the links of one file one by one; whatever changes the file meanwhile must stop it."""

    def pair(self) -> tuple[Path, Path, Path]:
        source, one, two = (self.tmp / f"{r}/node_modules/{p}/bin" for r, p in (("a", "pkg"), ("b", "pkg"), ("b", "pkg2")))
        for path in (source, one):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"B" * 32768)
            path.chmod(0o755)
        two.parent.mkdir(parents=True)
        os.link(one, two)
        return source, one, two

    def swap(self, during) -> dict:
        """The pass, with `during(path)` run by the open-handle probe inside each swap: after the hashes, before the rename."""
        seen: dict = {}
        def held(path):
            seen[path] = seen.get(path, 0) + 1
            if seen[path] == 2:   # the first probe of each path is the one before the first swap
                during(Path(path))
            return False
        return clean.clean_dedupe_run([str(self.tmp / r / "node_modules") for r in "ab"], False, at=time.time() + 7200, held=held)

    def test_every_change_during_the_swap_keeps_the_changed_file(self):
        def content(path):
            info = path.stat()
            with open(path, "r+b") as handle:
                handle.write(b"MODIFIED")
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        def attribute(path):
            subprocess.run(["/usr/bin/xattr", "-w", "user.note", "keep", str(path)], check=True)
        checks = {"content": (content, lambda p: p.read_bytes()[:8] == b"MODIFIED"),
                  "mode": (lambda p: p.chmod(0o600), lambda p: p.stat().st_mode & 0o777 == 0o600),
                  "xattr": (attribute, lambda p: b"user.note" in subprocess.run(["/usr/bin/xattr", str(p)], capture_output=True).stdout)}
        for which in (1, 2):   # the first link swapped, and its sibling after the first one is done
            for name, (change, survived) in checks.items():
                with self.subTest(change=name, link=which):
                    _, *links = self.pair()
                    order: list = []
                    def during(path):
                        order.append(path)
                        if len(order) == which:
                            change(path)
                    out = self.swap(during)
                    self.assertEqual((out["files"], out.get("changed"), out["errors"]), (which - 1, 1, []), out)
                    self.assertTrue(survived(order[-1]), out)
                    self.assertEqual(sorted(p.name for p in order[-1].parent.iterdir()), ["bin"])   # no temporary clone left
                for root in "ab":
                    subprocess.run(["rm", "-rf", str(self.tmp / root)], check=True)

    def test_a_mode_changed_since_the_scan_keeps_the_file(self):
        _, one, two = self.pair()
        info = one.lstat()
        one.chmod(0o600)
        reason = clean.clean_dedupe_swap(str(self.tmp / "a/node_modules/pkg/bin"), str(one), info, clean.clean_dedupe_hash(str(one)), None,
                                         lambda p: False, lambda: False, expected_nlink=2)
        self.assertEqual((reason, one.stat().st_mode & 0o777), ("changed", 0o600))

    def test_an_undisturbed_pair_is_still_replaced_link_by_link(self):
        source, one, two = self.pair()
        out = self.swap(lambda path: None)
        self.assertEqual((out["files"], out["errors"]), (2, []), out)
        self.assertEqual(len({p.stat().st_ino for p in (source, one, two)}), 3)
        for path in (one, two):
            self.assertEqual((path.read_bytes(), path.stat().st_mode & 0o777, path.stat().st_nlink), (b"B" * 32768, 0o755, 1))


class OffloadMarkers(Home):
    """The three pruners of `offload` read the markers like every other cleaner."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "volume"
        self.mirror, self.real = self.root / "home" / "jobs", self.home / "jobs"
        self.mirror.mkdir(parents=True)
        self.real.mkdir()
        (self.root / "README.txt").write_text("overflow")
        self.write_config({"offload": {"root": str(self.root), "minFreeGB": 0, "sources": [{"path": "~/jobs", "children": True, "minMB": 0}]}})
        for patch in (mock.patch.object(offload, "volume_ready", return_value=None),
                      mock.patch.object(core, "reap_process_table", return_value=NOBODY)):
            patch.start()
            self.addCleanup(patch.stop)

    def orphans(self, dry: bool = False) -> dict:
        return offload.prune_orphans(offload.settings(), {}, dry)

    def partials(self, dry: bool = False) -> dict:
        return offload.prune_stale_partials(offload.settings(), dry, now=time.time() + DAY)

    def kept(self, prune, path: Path, why: str):
        for dry in (True, False):
            out = prune(dry)
            self.assertEqual((out["pruned"], [k["why"] for k in out["kept"]], out["errors"]), ([], [why], []), (dry, out))
            self.assertTrue(os.path.lexists(path))

    def test_only_a_real_disposable_marker_lets_an_orphan_go(self):
        for name, make in BAD_DISPOSABLE.items():
            orphan = self.put(self.mirror, "old/deep/blob").parent
            make(orphan)
            with self.subTest(name):
                self.kept(self.orphans, orphan, "retention:" + next(n for n in os.listdir(orphan) if n.casefold() == DISPOSABLE))
            subprocess.run(["rm", "-rf", str(self.mirror / "old")], check=True)
        orphan = self.put(self.mirror, "old/deep/blob").parent
        mark(orphan, DISPOSABLE)
        self.assertEqual(len(self.orphans()["pruned"]), 1)
        self.assertFalse((self.mirror / "old").exists())

    def test_a_marker_inside_or_above_a_partial_or_its_home_path_keeps_it(self):
        partial = self.put(self.mirror, ".offload-task.partial/deep/blob").parent.parent
        places = {partial: "retention:" + CUSTOMER, partial / "deep": "retention:" + CUSTOMER, self.mirror: "retention:customer",
                  self.root: "retention:customer", self.real: "retention:customer", self.home: "retention:customer"}
        for folder, why in places.items():
            with self.subTest(folder.name):
                marker = mark(folder)
                self.kept(self.partials, partial, why)
                marker.unlink()
        for name, make in BAD_DISPOSABLE.items():
            with self.subTest(name):
                make(partial / "deep")
                self.assertEqual(self.partials()["pruned"], [])
                subprocess.run(["rm", "-rf", str(partial / "deep")], check=True)
                self.put(partial, "deep/blob")
        self.assertEqual(len(self.partials()["pruned"]), 1)
        self.assertFalse(partial.exists())

    def test_a_partial_link_is_kept_by_the_same_markers(self):
        link = self.mirror / ".offload-task.partial"
        os.symlink("/nowhere", link)
        marker = mark(self.real)
        self.kept(self.partials, link, "retention:customer")
        marker.unlink()
        self.assertEqual(len(self.partials()["pruned"]), 1)

    def test_a_marker_above_the_target_of_a_dangling_link_keeps_the_link(self):
        link = self.real / "gone"
        os.symlink(self.mirror / "gone", link)
        prune = lambda dry: {**offload.prune_dangling(dry), "errors": []}
        for folder in (self.mirror, self.root / "home", self.root, self.real):
            with self.subTest(folder.name):
                marker = mark(folder)
                self.kept(prune, link, "retention:customer")
                marker.unlink()
        self.assertEqual(offload.prune_dangling()["prunedCount"], 1)
        self.assertFalse(os.path.lexists(link))

    def test_a_marker_written_during_the_process_probe_stops_the_pruning(self):
        orphan = self.put(self.mirror, "old/deep/blob").parent.parent
        partial = self.put(self.mirror, ".offload-task.partial/deep/blob").parent.parent
        for prune, tree in ((self.orphans, orphan), (self.partials, partial)):
            with self.subTest(tree.name), mock.patch.object(core, "reap_holders", side_effect=lambda *a: mark(tree / "deep")):
                out = prune()
                self.assertEqual((out["pruned"], [k["why"] for k in out["kept"]]), ([], ["retention:" + CUSTOMER]), out)
                self.assertTrue((tree / "deep" / "blob").exists())


class MarkedMainRepository(_MergedWorktrees):
    def test_a_marked_main_repository_keeps_the_worktree_and_its_entry(self):
        main, wt = self.worktree()
        entry = main / ".git" / "worktrees" / "wt"
        self.quiet()
        for folder in (main, main / ".git", entry, self.dev):
            marker = mark(folder)
            for dry in (True, False):
                with self.subTest(folder=folder.name, dry=dry):
                    (item,) = self.mine(self.regen(dry))
                    self.assertEqual((item["outcome"], item["reason"], item["retentionFrom"]),
                                     ("refused", "retention-preserved:customer", str(folder)), item)
                    self.assertTrue(wt.exists() and entry.exists())
            marker.unlink()

    def test_a_marker_written_during_the_last_probe_keeps_both(self):
        main, wt = self.worktree()
        self.quiet()
        real, calls = core.reap_holders, []
        def holders(*args):
            calls.append(args)
            if len(calls) == 2:
                mark(main)
            return real(*args)
        with mock.patch.object(core, "reap_holders", side_effect=holders), \
                mock.patch.object(core, "reap_scratch_regen_items", return_value=([], [])):
            (item,) = self.mine(self.regen())
        self.assertEqual((item["outcome"], item["reason"]), ("refused", "retention-preserved:customer"), item)
        self.assertTrue(wt.exists() and (main / ".git" / "worktrees" / "wt").exists())

    def test_a_marked_main_repository_keeps_the_pin_of_a_thin_archive(self):
        main, _ = self.worktree()
        ref = "refs/trimreaper/thin/0123456789ab"
        self.git(main, "update-ref", ref, "HEAD")
        with mock.patch.object(core, "reap_archive_pin_ref", side_effect=lambda r: r):
            marker = mark(main)
            self.assertEqual(core.reap_archive_pin_release(str(main / ".git"), ref), "thin-pin-kept:retention:customer")
            self.git(main, "rev-parse", "--verify", ref)
            marker.unlink()
            self.assertEqual(core.reap_archive_pin_release(str(main / ".git"), ref), "released")


for _name in [n for n in dir(_MergedWorktrees) if n.startswith("test_")]:
    setattr(MarkedMainRepository, _name, None)   # only the fixture is borrowed


class LastLook(Home):
    """A marker that appears after a remover's checks, during its slowest probe, still keeps everything."""
    core_disk_percent = 50

    def tool(self, name: str = "simulators", **spec) -> tuple[dict, Path]:
        ran, script = self.home / "ran", self.home / "fake-tool"
        script.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
        script.chmod(0o755)
        return {"name": name, "argv": [str(script)], "busy": ("fake-busy",), **spec}, ran

    def test_a_marked_home_keeps_the_caches_of_tools_without_a_path(self):
        spec, ran = self.tool()
        marker = mark(self.home)
        with mock.patch.object(clean, "CLEAN_TOOLS", (spec,)):
            for args in (("--dry-run",), ()):
                out = self.cli("clean", "--only", "simulators", *args)
                self.assertEqual([i.get("keep") for i in out["items"]], ["retention:customer"], out)
            clean.clean_run_tool({"name": "simulators", "kind": "tool-cache", "spec": spec}, "run")   # marked after the plan
            self.assertFalse(ran.exists())
            marker.unlink()
            self.cli("clean", "--only", "simulators")
        self.assertTrue(ran.exists())

    def test_a_tool_does_not_run_when_its_cache_is_marked_while_it_is_measured(self):
        store = self.put(self.home / "caches" / "store", "blob").parent
        spec, ran = self.tool("pnpm")
        real = clean.clean_measure_paths
        entry = {"name": "pnpm", "kind": "tool-cache", "spec": spec, "paths": [str(store)]}
        with mock.patch.object(clean, "clean_measure_paths", side_effect=lambda paths: (mark(store), real(paths))[1]):
            clean.clean_run_tool(entry, "run")
        self.assertEqual((entry["keep"], ran.exists()), ("retention:customer", False))

    def test_a_target_marked_during_the_last_process_probe_is_kept(self):
        repo = self.clone("app-j0921")
        target = self.put(repo, "target/debug/app.o").parent.parent
        self.put(target, "CACHEDIR.TAG", b"Signature: 8a477f597d28d172789f06886806bc55\n")
        self.add_job("J-0921", repo)
        real, calls = core.reap_item_holders, []
        def holders(item, table):
            calls.append(item["path"])
            if len(calls) == 2:
                mark(target)
            return real(item, table)
        with mock.patch.object(core, "reap_item_holders", side_effect=holders):
            out = self.cli("reap", "--job", "J-0921")
        self.assertEqual([(i["outcome"], i["reason"]) for i in out["items"]], [("refused", "retention-changed")])
        self.assertEqual(sorted(p.name for p in target.iterdir()), [CUSTOMER, "CACHEDIR.TAG", "debug"])

    def test_the_removal_walk_stops_at_a_preserving_marker_before_that_folder_loses_anything(self):
        for name, make in {"customer": lambda p: mark(p), **BAD_DISPOSABLE}.items():
            for rel in ("", "deep"):
                with self.subTest(marker=name, folder=rel or "."):
                    root = self.home / "caches"
                    item = self.put(root, "item/deep/blob").parent.parent
                    make(item / rel)
                    entry = {"name": "dev-tool-caches", "kind": "debris", "path": str(item), "root": str(root), "paths": [str(item)], "bytes": 0}
                    if rel:   # even when a rule's own last look says yes
                        clean.clean_remove_folder(entry, "run", str(root), False, lambda: None)
                        self.assertNotEqual(entry["outcome"], "removed")
                        self.assertTrue(entry["reason"].startswith("removal-stopped:preserving-marker-appeared:" + rel), entry)
                    else:
                        with self.assertRaisesRegex(core.ReapRefused, "^retention:(customer|ambiguous)$"):
                            clean.clean_remove_folder(entry, "run", str(root), False, lambda: None)
                    self.assertTrue((item / "deep" / "blob").exists())
                    subprocess.run(["rm", "-rf", str(root)], check=True)
        item = self.put(self.home / "caches", "item/deep/blob").parent.parent
        mark(item / "deep", DISPOSABLE)
        entry = {"name": "dev-tool-caches", "kind": "debris", "path": str(item), "root": str(item.parent), "paths": [str(item)], "bytes": 0}
        clean.clean_remove_folder(entry, "run", str(item.parent), False, lambda: None)
        self.assertEqual((entry["outcome"], item.exists()), ("removed", False))

    def test_loose_temp_files_marked_during_the_process_probe_stay(self):
        root = self.home / "temp"
        blob = self.put(root, "old.bin")
        info = blob.stat()
        entry = {"name": "agent-leftovers", "kind": "temp-file-batch", "path": str(root), "idleHours": 0,
                 "files": [("old.bin", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 4096)]}
        with mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(root), 24)]), \
                mock.patch.object(clean, "now", lambda: time.time() + 30 * DAY), \
                mock.patch.object(clean, "reap_process_table", side_effect=lambda: (mark(root), NOBODY)[1]):
            with self.assertRaisesRegex(core.ReapRefused, "^retention:customer$"):
                clean.clean_remove_temp_files(entry, "run")
        self.assertTrue(blob.exists())

    def test_an_archive_staging_folder_with_its_own_marker_stays(self):
        partial = self.put(core.reap_archive_root(), "J-0922/.partial-old/files.tar.gz").parent
        marker = mark(partial)
        os.utime(partial, (time.time() - 3 * DAY,) * 2)
        self.assertEqual(core.reap_archive_clean_partials(), 0)
        self.assertTrue((partial / "files.tar.gz").exists())
        marker.unlink()
        os.utime(partial, (time.time() - 3 * DAY,) * 2)
        self.assertEqual(core.reap_archive_clean_partials(), 1)

    def test_evidence_files_stay_when_a_parent_is_marked_while_they_are_hashed(self):
        root = self.home / ".cache" / "trimreaper" / "jobs"
        shot = self.put(root, "J-0923/screens/home.png", b"0" * 2000)
        self.age(root / "J-0923", 20)
        self.add_job("J-0923", None, finished_ago=20 * DAY)
        real, manifest = core.reap_durable, root / "J-0923" / core.EVIDENCE_MANIFEST
        def durable(fd):   # flushed once the first batch is hashed
            if manifest.exists() and manifest.stat().st_size:
                mark(root)
            return real(fd)
        with mock.patch.object(core, "reap_durable", side_effect=durable):
            out = self.cli("reap", "--job", "J-0923", "--expire-evidence", expect=3)   # stopped part-way: said, not silent
        self.assertEqual((out["expired"], out.get("stopped")), (0, "retention-changed"), out)
        self.assertTrue(shot.exists())

    def test_a_marked_worktree_entry_is_not_forgotten(self):
        repo = self.clone("lib")
        tree = self.home / "trees" / "gone"
        self.git(repo, "worktree", "add", "-q", "--detach", str(tree))
        subprocess.run(["rm", "-rf", str(tree)], check=True)
        gitdir = repo / ".git" / "worktrees" / "gone"
        mark(gitdir)
        self.assertEqual(core.reap_worktree_forget(str(repo / ".git"), str(gitdir), str(tree)), "worktree-entry-kept:retention:customer")
        with self.assertRaisesRegex(core.ReapRefused, "^retention:customer$"):
            clean.clean_entry_gates({"path": str(tree), "git": {}, "gitdir": str(gitdir), "repo": str(repo)})
        self.assertTrue(gitdir.exists())

    def test_a_killed_compression_leaves_its_copy_in_a_marked_folder(self):
        done = subprocess.Popen(["/usr/bin/true"])
        done.wait()
        copy = self.put(self.home / "history", f"one.jsonl.{clean.CLEAN_COMPRESS_TEMP}-{done.pid}")
        marker = mark(copy.parent)
        clean.clean_compress_stale_temp(str(copy))
        self.assertTrue(copy.exists())
        marker.unlink()
        clean.clean_compress_stale_temp(str(copy))
        self.assertFalse(copy.exists())

    def test_the_home_link_of_a_removed_overflow_folder_stays_below_a_marker(self):
        overflow = self.tmp / "volume" / "home"
        overflow.mkdir(parents=True)
        jobs = self.home / "jobs"
        jobs.mkdir()
        moved, link = overflow / "jobs" / "J-0924", jobs / "J-0924"
        moved.parent.mkdir()
        os.symlink(moved, link)
        marker = mark(jobs)
        item = {"path": str(moved), "link": str(link), "class": "job-cache-subdir", "owner": "J-0924"}
        result: dict = {}
        core.reap_unlink_offloaded(item, result)
        entry = {"path": str(moved)}
        with mock.patch.object(clean, "reap_overflow_home", lambda: str(overflow)):
            clean.clean_overflow_unlink(entry)
            self.assertEqual((result, entry["linkKept"], os.path.lexists(link)), ({"linkKept": "retention:customer"}, "retention:customer", True))
            marker.unlink()
            clean.clean_overflow_unlink(entry)
        self.assertFalse(os.path.lexists(link))


class VolumeBoundary(Home):
    """Outside home the markers are read up to the volume's root, never beyond it."""

    def boundary(self, mount: Path):
        real = os.lstat
        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if not core.reap_inside(os.path.abspath(path), str(mount)):
                return info
            fields = list(info)
            fields[2] = info.st_dev + 1
            return os.stat_result(fields)
        return mock.patch.object(core.os, "lstat", side_effect=lstat)

    def test_a_marker_above_the_mount_point_does_not_count_and_one_on_the_volume_does(self):
        volume = self.tmp / "outside" / "Drive"
        path = self.put(volume, "jobs/old/blob").parent
        mark(self.tmp / "outside")
        self.assertEqual(core.reap_marker_above(str(path)), ("customer", str(self.tmp / "outside")))   # one volume: read
        with self.boundary(volume):
            self.assertIsNone(core.reap_marker_above(str(path)))
            self.assertIsNone(core.reap_marker_above(str(path / "gone" / "x"), missing_ok=True))
            mark(volume)
            self.assertEqual(core.reap_marker_above(str(path)), ("customer", str(volume)))

    def test_inside_home_a_mounted_volume_does_not_end_the_reading(self):
        mount = self.home / "mnt"
        path = self.put(mount, "old/blob").parent
        mark(self.home)
        with self.boundary(mount):
            self.assertEqual(core.reap_marker_above(str(path)), ("customer", str(self.home)))


@unittest.skipUnless(sys.platform == "darwin", "APFS clones")
class SharedData(Home):
    """A clone shared by several items stays in each item's own size and counts once in the totals."""
    core_disk_percent = 50

    def size(self, path: Path) -> int:
        return core.reap_metadata_size(str(path))["bytes"]

    def twins(self, job: str) -> tuple[Path, Path, Path]:
        repo = self.clone(f"app-{job.lower().replace('-', '')}")
        lib = self.put(repo, "node_modules/pkg/lib.node", os.urandom(MIB))
        clonefile(lib, repo / "packages" / "web" / "node_modules" / "pkg" / "lib.node")
        self.add_job(job, repo)
        return repo, repo / "node_modules", repo / "packages" / "web" / "node_modules"

    def test_a_reap_and_an_audit_of_two_items_count_their_shared_clone_once(self):
        repo, one, two = self.twins("J-0931")
        sizes = self.size(one), self.size(two)
        seen = core.reap_audit("J-0931", 40, True, 60)
        self.assertEqual(sorted(i["bytes"] for i in seen["jobs"][0]["detail"]), sorted(sizes))
        self.assertEqual({seen["jobs"][0]["bytes"], seen["summary"]["unreapedBytes"], seen["summary"]["reapableBytes"],
                          seen["summary"]["categories"]["job-clone-regenerable"]["bytes"]}, {sum(sizes) - MIB})
        out = self.cli("reap", "--job", "J-0931")   # the first one's files are gone when the second is sized
        self.assertEqual((out["deleted"], sorted(i["bytes"] for i in out["items"])), (2, sorted(sizes)), out)
        self.assertEqual(out["reclaimedBytes"], sum(sizes) - MIB)

    def test_a_clean_pass_counts_a_clone_of_two_entries_once(self):
        root = self.home / "caches"
        lib = self.put(root, "a/lib", os.urandom(MIB))
        clonefile(lib, root / "b" / "lib")
        sizes = self.size(root / "a") + self.size(root / "b")
        def plan(*args):
            return [{"name": "dev-tool-caches", "kind": "debris", "path": str(root / n), "root": str(root), "paths": [str(root / n)], "tier": "safe"}
                    for n in "ab" if (root / n).exists()]
        with mock.patch.object(clean, "clean_plan", side_effect=plan), mock.patch.object(clean, "clean_extra_gates"), \
                mock.patch.object(clean, "clean_occupancy", return_value={"usedPercent": 90, "remainingBytes": 1, "goalMet": False}):
            dry = clean.clean_pass(True, only=["dev-tool-caches"], report=False, policy={}, escalate=False)
            out = clean.clean_pass(False, only=["dev-tool-caches"], report=False, policy={}, escalate=False)
        self.assertEqual(sum(i["bytes"] for i in dry["items"]), sizes)
        self.assertEqual({dry["summary"]["candidateBytes"], dry["rungs"][0]["candidateBytes"], dry["byRule"]["dev-tool-caches"]["candidateBytes"]},
                         {sizes - MIB})
        self.assertEqual((out["summary"]["done"], out["summary"]["removedBytes"], out["rungs"][0]["removedBytes"]), (2, sizes - MIB, sizes - MIB), out)

    def test_several_paths_of_one_cache_count_a_shared_clone_once(self):
        lib = self.put(self.home / "one", "lib", os.urandom(MIB))
        clonefile(lib, self.home / "two" / "lib")
        os.link(lib, self.put(self.home / "three", "own").parent / "lib")
        paths = [self.home / n for n in ("one", "two", "three")]
        unique = sum(self.size(p) for p in paths) - 2 * MIB
        self.assertEqual(clean.clean_measure_paths([str(p) for p in paths]), (unique, True))
        entry = {"name": "pnpm", "command": "x", "paths": [str(p) for p in paths]}
        clean.clean_size_all([entry])
        self.assertEqual(entry["bytes"], unique)

    def test_the_disk_audit_total_counts_shared_data_once(self):
        lib = self.put(self.home / "one", "lib", os.urandom(MIB))
        clonefile(lib, self.home / "two" / "lib")
        targets = [(str(self.home / n), "Home") for n in ("one", "two")]
        with mock.patch.object(audit, "_candidate_targets", return_value=targets):
            out = audit.run_audit(min_mb=0, budget_seconds=20)
        self.assertEqual(out["accounting"]["measuredBytes"], self.size(self.home / "one") + self.size(self.home / "two") - MIB)
        self.assertEqual(sorted(h["bytes"] for h in out["topHogs"]), sorted(self.size(self.home / n) for n in ("one", "two")))

    def test_totals_of_any_selection_and_of_nested_items(self):
        ids = {"a/x": 1, "b/x": 1, "c/x": 1, "c/y": 2, "b/y": 2}
        with mock.patch.object(core, "reap_clone_id", lambda path, ino: ids[path]):
            for eager in (False, True):
                report = core.ReapReport(eager)
                for ino, name in enumerate(ids):
                    core.ReapClones(report, name[0]).counted(8192 if name[-1] == "x" else 9000, ino, name[0], name[2:], 100, 1)
                self.assertEqual(report.total({"a": 100, "b": 200, "c": 200}), 200)
                self.assertEqual(report.total({"a": 100}), 100)
                self.assertEqual(report.total({"a": 100, "c": 200}), 200)
                report.inside("c", "b")   # c's own bytes no longer hold what b counts
                self.assertEqual(report.total({"b": 200, "c": 0}), 200)
                self.assertEqual(report.total({"a": 100, "b": 200, "c": 0}), 200)

    def test_the_same_id_on_another_volume_is_other_data(self):
        with mock.patch.object(core, "reap_clone_id", lambda path, ino: 7):
            report = core.ReapReport()
            for device in (1, 2):
                core.ReapClones(report, str(device)).counted(8192, 7, "x", "y", 100, device)
            self.assertEqual(report.total({"1": 100, "2": 100}), 200)

    def test_threads_that_size_one_report_agree(self):
        with mock.patch.object(core, "reap_clone_id", lambda path, ino: ino % 50):
            report = core.ReapReport()
            def size(item):
                clones = core.ReapClones(report, item)
                for ino in range(50):
                    clones.counted(8192 + ino, ino, item, str(ino), 10, 1)
            threads = [threading.Thread(target=size, args=(str(n),)) for n in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(report.total({str(n): 500 for n in range(8)}), 500)


class CachedChild(_CachedAudit):
    def test_a_marker_above_a_cached_reapable_folder_holds_it(self):
        for folder in (self.dev, self.home, self.repo):   # last the clone itself: its own entry changes, its target's does not
            marker = mark(folder)
            with self.subTest(folder.name):
                out = self.audit()
                target = self.entry(out, self.repo / "target")
                self.assertTrue(target["cached"])
                self.assertEqual((target["state"], target["blocking"], target["retentionFrom"]),
                                 ("blocked", "retention-preserved:customer", str(folder)), target)
                self.assertEqual(out["summary"]["reapableBytes"], 0)
            marker.unlink()

    def test_an_evidence_marker_on_the_owners_cache_folder_holds_its_cached_children(self):
        folder = core.reap_canon(core.reap_cache_root() / "J-0940")
        path = self.put(Path(folder), "build/blob").parent
        info = path.lstat()
        entry = {"path": str(path), "class": "job-cache-subdir", "kind": "cache", "owner": "J-0940", "root": folder, "state": "reapable",
                 "blocking": None, "bytes": 1, "dev": info.st_dev, "ino": info.st_ino, "mtime": core.iso(info.st_mtime)}
        self.assertEqual(core.reap_audit_revalidate(entry), entry)
        mark(Path(folder), ".ut-retention-evidence")
        self.assertEqual(core.reap_audit_revalidate(entry)["blocking"], "retention-preserved:evidence")


for _name in [n for n in dir(_CachedAudit) if n.startswith("test_")]:
    setattr(CachedChild, _name, None)
del _CachedAudit, _MergedWorktrees, DedupeBase


if __name__ == "__main__":
    unittest.main()
