"""A removal needs the exact markers that allowed it, right up to its first byte; a folder in use is found whatever its name; what stays
is left as it was."""
import contextlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import DAY, Home
from test_marked_evidence_expiry import MarkedEvidence as _MarkedEvidence
from test_removal_rechecks import CUSTOMER, DISPOSABLE, NOBODY, OffloadMarkers as _OffloadMarkers, VolumeBoundary as _VolumeBoundary, mark
from test_scratch_regen import MergedWorktrees as _MergedWorktrees
from trimreaper import clean, core, offload

EVIDENCE = ".ut-retention-evidence"
ODD = {"newline": "a\nb", "return": "a\rb", "tab": "a\tb", "backspace": "a\bb", "form feed": "a\fb", "control": "a\x01b", "escape": "a\x1bb",
       "delete": "a\x7fb", "backslash": "a\\b", "typed escape": "a\\nb", "typed hex": "a\\x41b", "typed caret": "a^Ab", "carets": "a^^Ab",
       "accent": "caf\u00e9", "decomposed": "cafe\u0301", "japanese": "\u65e5\u672c", "emoji": "\U0001f600", "zero width": "a\u200bb",
       "next line": "a\u0085b", "line separator": "a\u2028b", "spaces": " a b "}


def last_probe(act, name: str = "reap_item_holders", nth: int = 2):
    """`act` runs during the `nth` process probe of an item: the last one before its removal."""
    real, calls = getattr(core, name), []
    def probe(*args):
        calls.append(args)
        if len(calls) == nth:
            act()
        return real(*args)
    return mock.patch.object(core, name, side_effect=probe)


class StateAtRemoval(Home):
    def job_cache(self, job: str = "J-0951") -> tuple[Path, Path]:
        root = self.home / ".cache" / "trimreaper" / "jobs" / job
        child = self.put(root, "data/important.bin").parent
        self.add_job(job, finished_ago=2 * DAY)
        return root, child

    def outcome(self, out: dict, path: Path) -> tuple:
        return next((i["outcome"], i["reason"]) for i in out["items"] if i["path"] == str(path))

    def test_a_folder_that_lost_its_disposable_marker_during_the_last_probe_stays(self):
        _, child = self.job_cache()
        marker = mark(child, DISPOSABLE)
        with last_probe(marker.unlink):
            out = self.cli("reap", "--job", "J-0951")
        self.assertEqual(self.outcome(out, child), ("refused", "retention-changed"))
        self.assertTrue((child / "important.bin").exists())
        mark(child, DISPOSABLE)
        self.assertEqual(self.cli("reap", "--job", "J-0951")["deleted"], 1)

    def test_a_replaced_marker_and_a_marker_that_came_on_a_parent_keep_the_folder(self):
        root, child = self.job_cache()
        marker = mark(child, DISPOSABLE)
        def replace():
            mark(child, "other")
            os.replace(child / "other", marker)
        for act in (replace, lambda: mark(root, DISPOSABLE)):
            with last_probe(act):
                self.assertEqual(self.outcome(self.cli("reap", "--job", "J-0951"), child), ("refused", "retention-changed"))
            self.assertTrue((child / "important.bin").exists())

    def test_a_nested_target_that_lost_its_disposable_marker_after_the_scan_stays(self):
        _, child = self.job_cache()
        mark(child, DISPOSABLE)
        release = self.put(child, "app/target/release/app")
        marker = mark(child / "app" / "target", DISPOSABLE)
        core.reap_protected_scan(str(child))
        spared = core.reap_spared(str(child))
        self.assertEqual(spared, {"", "app/target"})
        self.assertFalse(core.reap_spared_gone(str(child), spared))
        marker.unlink()
        self.assertTrue(core.reap_spared_gone(str(child), spared))   # asked right before the removal, and at the folder itself
        result = {"checks": []}
        core.reap_remove_and_verify(core.reap_fence(str(child), str(child.parent)), str(child), [], result, False, spared=spared)
        self.assertEqual(result["reason"], "removal-stopped:disposable-marker-gone:app/target")
        self.assertTrue(release.exists())

    def test_clean_keeps_a_folder_whose_markers_changed_during_its_last_look(self):
        root = self.home / "caches"
        item = self.put(root, "item/blob").parent
        entry = {"name": "dev-tool-caches", "kind": "debris", "path": str(item), "root": str(root), "paths": [str(item)], "bytes": 0}
        marker = mark(item, DISPOSABLE)
        for reason, act in (("retention-changed", marker.unlink), ("retention:customer", lambda: mark(item))):
            with self.assertRaisesRegex(core.ReapRefused, f"^{reason}$"):
                clean.clean_remove_folder(entry, "run", str(root), False, act)
            self.assertTrue((item / "blob").exists())

    def test_a_tool_a_gzip_original_and_loose_temp_files_need_the_same_markers_too(self):
        store = self.home / "store"
        marker, ran = mark(store, DISPOSABLE), self.tmp / "ran"
        entry = {"name": "pnpm", "kind": "tool-cache", "spec": {"busy": set(), "argv": ["/usr/bin/touch", str(ran)]}, "paths": [str(store)]}
        with mock.patch.object(clean, "clean_measure_paths", side_effect=lambda paths: (marker.unlink(), (1, True))[1]):
            clean.clean_run_tool(entry, "run")
        self.assertEqual((entry["keep"], ran.exists()), ("retention-changed", False))
        log = self.put(self.home / "history", "one.jsonl", b"line\n" * 9000)
        marker = mark(log.parent, DISPOSABLE)
        with mock.patch.object(clean, "clean_compress_held", side_effect=lambda path: marker.unlink()):
            self.assertEqual(clean.clean_compress_gzip_one("/usr/bin/gzip", str(log), log.stat(), time.monotonic() + 60), "retention-changed")
        self.assertEqual([p.name for p in log.parent.iterdir()], ["one.jsonl"])
        blob = self.put(self.home / "temp", "old.bin")
        marker, info = mark(blob.parent, DISPOSABLE), blob.stat()
        entry = {"name": "agent-leftovers", "kind": "temp-file-batch", "path": str(blob.parent), "idleHours": 0,
                 "files": [("old.bin", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 4096)]}
        with mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(blob.parent), 24)]), \
                mock.patch.object(clean, "now", lambda: time.time() + 30 * DAY), \
                mock.patch.object(clean, "reap_process_table", side_effect=lambda: (marker.unlink(), NOBODY)[1]):
            with self.assertRaisesRegex(core.ReapRefused, "^retention-changed$"):
                clean.clean_remove_temp_files(entry, "run")
        self.assertTrue(blob.exists())


class EvidenceAtRemoval(_MarkedEvidence):
    def test_a_report_that_goes_during_the_last_probe_keeps_the_marked_folder(self):
        root, child = self.setup_evidence(parent=True)
        with last_probe((root / "report.md").unlink):
            out = self.reap()
        self.assertEqual([(i["outcome"], i["reason"]) for i in out["items"] if i["path"] == str(child)], [("refused", "retention-changed")], out)
        self.assertTrue((child / "frame.png").exists())

    def test_a_marker_above_stops_the_expiry_of_evidence_files_between_two_files(self):
        root = self.home / ".cache" / "trimreaper" / "jobs"
        for n in range(4):
            self.put(root, f"J-0952/screens/{n}.png", b"0" * 2000)
        self.age(root / "J-0952", 20)
        self.add_job("J-0952", finished_ago=20 * DAY)
        real = os.unlink
        def unlink(path, *args, **kwargs):
            real(path, *args, **kwargs)
            if str(path).endswith(".png"):
                mark(root)
        with mock.patch.object(core.os, "unlink", side_effect=unlink):
            out = self.cli("reap", "--job", "J-0952", "--expire-evidence", expect=3)
        self.assertEqual((out["expired"], out.get("stopped")), (1, "retention-changed"), out)
        self.assertEqual(len(list((root / "J-0952" / "screens").iterdir())), 3)


class WorktreeAtRemoval(_MergedWorktrees):
    def test_an_ignored_marker_written_inside_during_the_last_probe_keeps_the_worktree(self):
        main, wt = self.worktree()
        with open(main / ".git" / "info" / "exclude", "a") as handle:
            handle.write(".ut-retention-*\n")
        inner = next(p for p in wt.iterdir() if p.is_dir()) if any(p.is_dir() for p in wt.iterdir()) else wt
        self.quiet()
        with last_probe(lambda: mark(inner / "node_modules"), "reap_holders"), \
                mock.patch.object(core, "reap_scratch_regen_items", return_value=([], [])):
            (item,) = self.mine(self.regen())
        self.assertEqual(item["outcome"], "refused", item)
        self.assertTrue((inner / "node_modules" / CUSTOMER).exists())


class InUse(Home):
    @contextlib.contextmanager
    def holder(self, folder: Path, cwd: bool):
        """A real process with a file open in `folder`, or its working directory there; the folder is not on its command line."""
        code = "import os,sys; p=sys.stdin.readline(); p=bytes.fromhex(p.strip()); " + \
               ("os.chdir(p); " if cwd else "f=open(p+b'/live','rb'); ") + "print('ready',flush=True); sys.stdin.read()"
        with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd="/") as child:
            try:
                child.stdin.write(os.fsencode(folder).hex() + "\n")
                child.stdin.flush()
                self.assertEqual(child.stdout.readline().strip(), "ready")
                yield str(child.pid)
            finally:
                child.stdin.close()
                child.wait(10)

    def test_real_lsof_finds_an_open_file_and_a_working_directory_below_any_name(self):
        for locale in ("C", "en_US.UTF-8"):
            with mock.patch.dict(os.environ, {"LC_ALL": locale}), contextlib.ExitStack() as stack:
                pids = {}
                for index, (label, name) in enumerate(ODD.items()):
                    folder = self.put(self.home / "odd", f"{name}/live").parent
                    pids[label] = (folder, stack.enter_context(self.holder(folder, bool(index % 2))))
                    if label in ("newline", "accent"):
                        pids[label + " other"] = (folder, stack.enter_context(self.holder(folder, not index % 2)))
                table = core.reap_process_table()
                for label, (folder, pid) in pids.items():
                    with self.subTest(name=label, locale=locale), self.assertRaisesRegex(core.ReapRefused, rf"^in-use:.*:{pid}\("):
                        core.reap_holders(str(folder), str(folder), table)

    def test_a_scratch_folder_with_a_newline_in_its_name_stays_while_a_process_uses_it(self):
        folder = self.put(self.home / ".cache" / "agent-scratch", "task\nline2/live").parent
        mark(folder, DISPOSABLE)
        self.age(folder, 30)
        item = {"path": str(folder), "class": "agent-scratch", "kind": "scratch", "owner": None, "root": str(folder.parent), "jobs": [],
                "ownership": "agent-scratch", "retention": "disposable"}
        for cwd in (False, True):
            with self.holder(folder, cwd):
                with self.assertRaisesRegex(core.ReapRefused, "^in-use:"):
                    core.reap_item_holders(item, None)

    def test_every_escape_is_undone_and_a_caret_is_read_both_ways(self):
        for printed, name in {r"/a\nb": "/a\nb", r"/a\rb": "/a\rb", r"/a\tb": "/a\tb", r"/a\bb": "/a\bb", r"/a\fb": "/a\fb", r"/a\\b": "/a\\b",
                              r"/a\\nb": "/a\\nb", r"/a\x7fb": "/a\x7fb", r"/caf\xc3\xa9": "/caf\u00e9", r"/a\xffb": "/a\udcffb",
                              "/a^Ab": "/a\x01b", "/a^[b": "/a\x1bb", "/a^?b": "/a\x7fb", "/plain name": "/plain name"}.items():
            with self.subTest(printed):
                self.assertEqual(set(core.reap_lsof_names(printed)), {printed, name})
        self.assertEqual(set(core.reap_lsof_names("/a^^Ab")), {"/a^^Ab", "/a\x1eAb", "/a^\x01b"})
        self.assertEqual(core.reap_lsof_names("/a^@b"), ["/a^@b"])   # no path holds a NUL

    def test_a_name_with_too_many_readings_refuses_the_probe(self):
        with self.assertRaisesRegex(core.ReapRefused, "^probe-failed:lsof-name-undecodable$"):
            core.reap_lsof_names("/" + "^A" * 40)

    def test_a_folder_named_on_a_command_line_is_found_whatever_its_name(self):
        for label in ("newline", "tab", "control", "accent"):
            folder = self.home / "odd" / ODD[label]
            with mock.patch.dict(os.environ, {"LC_ALL": "C"}), \
                    subprocess.Popen([sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()", str(folder)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd="/") as child:
                child.stdout.readline()
                try:
                    with self.subTest(label), self.assertRaisesRegex(core.ReapRefused, f"^in-use:command-line:{child.pid}"):
                        core.reap_holders(str(folder), str(folder), core.reap_process_table())
                finally:
                    child.stdin.close()
                    child.wait(10)


class LeftAsItWas(Home):
    def test_a_read_only_folder_that_stays_keeps_its_mode(self):
        for label, make in {"marker": lambda p: mark(p), "protected": lambda p: self.put(p, ".env.local"), "repository": lambda p: (p / ".git").mkdir(),
                            "nested marker": lambda p: mark(p / "zz"), "unreadable marker": lambda p: mark(p)}.items():
            for rel in ("", "sub"):
                with self.subTest(label, folder=rel or "."):
                    root = Path(tempfile.mkdtemp(dir=self.home))
                    item = self.put(root, "item/sub/keep").parent.parent
                    folder = item / rel
                    make(folder)
                    mode = 0o444 if label == "unreadable marker" else 0o555
                    folder.chmod(mode)
                    result = {"checks": []}
                    fence = core.reap_fence(str(item), str(root))
                    core.reap_remove_and_verify(fence, str(item), [], result, False)
                    try:
                        self.assertNotEqual(result["outcome"], "deleted")
                        self.assertEqual(folder.stat().st_mode & 0o777, mode)
                    finally:
                        folder.chmod(0o755)

    def test_a_read_only_folder_without_a_marker_still_goes(self):
        item = self.put(self.home / "caches", "item/sub/blob").parent.parent
        (item / "empty").mkdir()
        for folder in (item / "empty", item / "sub", item):
            folder.chmod(0o555)
        result = {"checks": []}
        core.reap_remove_and_verify(core.reap_fence(str(item), str(item.parent)), str(item), [], result, False)
        self.assertEqual((result["outcome"], item.exists()), ("deleted", False), result)

    def test_a_clean_target_marked_during_its_last_look_keeps_its_mode(self):
        item = self.put(self.home / "app", "node_modules/pkg.js").parent
        item.chmod(0o555)
        def look():
            item.chmod(0o755)
            mark(item)
            item.chmod(0o555)
        entry = {"name": "regenerable-output", "kind": "folder", "path": str(item), "bytes": 1}
        with self.assertRaisesRegex(core.ReapRefused, "^retention:customer$"):
            clean.clean_remove_folder(entry, "run", str(item.parent), False, look)
        self.assertEqual(item.stat().st_mode & 0o777, 0o555)
        item.chmod(0o755)


class UndecodableNames(Home):
    BAD = "/tmp/bad\udcff/item"

    def test_a_path_that_is_not_utf8_never_raises_an_encoding_error(self):
        self.assertTrue(core.reap_queue_lock(self.BAD).name.endswith(".lock"))
        self.assertNotEqual(core.reap_queue_lock(self.BAD), core.reap_queue_lock(self.BAD.replace("\udcff", "\udcfe")))
        self.assertIsNone(clean.clean_dedupe_private_bytes(self.BAD))
        self.assertFalse(core.reap_output_registry_present(self.BAD))
        with self.assertRaises((core.ReapRefused, OSError)):
            core.reap_registered_output_ownership("/tmp/source", self.BAD)
        self.assertEqual(core.reap_run(["/bin/cat"], 10, None, "a\udcff\n").returncode, 0)
        core.reap_marker_state(self.BAD)

    def test_ascii_and_utf8_lock_names_did_not_change(self):
        import hashlib
        for path in ("/nowhere/app", "/nowhere/caf\u00e9"):
            self.assertIn(hashlib.sha256(path.encode("utf-8")).hexdigest()[:16], core.reap_queue_lock(path).name)


class ReviewNotes(Home):
    def test_an_archive_staging_folder_with_a_marker_further_down_stays(self):
        partial = self.put(core.reap_archive_root(), "J-0953/.partial-old/files/deep/blob").parents[2]
        marker = mark(partial / "files" / "deep")
        os.utime(partial, (time.time() - 3 * DAY,) * 2)
        self.assertEqual((core.reap_archive_clean_partials(), marker.exists()), (0, True))
        marker.unlink()
        self.assertEqual((core.reap_archive_clean_partials(), partial.exists()), (1, False))

    def test_a_plan_of_the_overflow_rule_names_the_marker_above_the_folder(self):
        overflow = self.tmp / "volume" / "home"
        path = self.put(overflow, "jobs/J-0954/blob").parent
        self.age(path, 40)
        mark(path.parent)
        entry = {"name": "overflow-retention", "path": str(path), "jobs": ["J-0954"], "days": 30, "command": ["true"]}
        with mock.patch.object(clean, "reap_overflow_home", lambda: str(overflow)), \
                mock.patch.object(clean, "clean_coord_status", return_value=("done", time.time() - 40 * DAY, None)):
            with self.assertRaisesRegex(core.ReapRefused, "^retention:customer$"):
                clean.clean_overflow_gates(entry, NOBODY)

    def test_a_compression_plan_removes_no_temporary_file(self):
        done = subprocess.Popen(["/usr/bin/true"])
        done.wait()
        copy = self.put(self.home / "history", f"one.jsonl.{clean.CLEAN_COMPRESS_TEMP}-{done.pid}")
        policy = {"compressLogsRoots": [str(copy.parent)], "compressLogsMode": "gzip", "compressLogsIdleDays": 2}
        clean.clean_compress(set(), True, policy)
        self.assertTrue(copy.exists())
        clean.clean_compress(set(), False, policy)
        self.assertFalse(copy.exists())

    def test_a_cached_folder_marked_within_the_same_second_is_held(self):
        path = self.put(self.home / "dev", "app/target/blob").parent
        info = path.lstat()
        entry = {"path": str(path), "class": "job-clone-regenerable", "kind": "target", "owner": "J-0955", "root": str(path.parent),
                 "state": "reapable", "blocking": None, "bytes": 1, "dev": info.st_dev, "ino": info.st_ino, "mtime": core.iso(info.st_mtime)}
        self.assertEqual(core.reap_audit_revalidate(entry), entry)
        mark(path)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(core.reap_audit_revalidate(entry)["blocking"], "retention-preserved:customer")

    def test_no_total_is_negative_and_a_folder_keeps_the_bytes_that_are_its_own(self):
        with mock.patch.object(core, "reap_clone_id", lambda path, ino: 1):
            report = core.ReapReport()
            for ino, item in enumerate(("/j", "/j/a", "/j/b", "/k")):
                core.ReapClones(report, item).counted(8192, ino, item, "x", 1000, 1)
        for sizes, total in (({"/j/a": 0, "/j/b": 0}, 0), ({"/j/a": None, "/j/b": 1500}, 1500), ({"/j/a": 1200, "/j/b": 0, "/k": 1300}, 1500),
                             ({"/j/a": 1000, "/j/b": 400}, 1000)):
            self.assertEqual(report.total(sizes), total, sizes)
        entries = [{"class": "job-cache-subdir", "path": "/j", "bytes": 1500}] + \
                  [{"class": "job-clone-regenerable", "path": p, "bytes": 1000} for p in ("/j/a", "/j/b")]
        core.reap_audit_net(entries, report)
        self.assertEqual((entries[0]["bytes"], report.total({e["path"]: e["bytes"] for e in entries})), (500, 1500))


class PartialOriginals(_OffloadMarkers):
    def test_a_marker_on_the_original_keeps_its_partial_copy(self):
        partial = self.put(self.mirror, ".offload-task.999999.partial/blob").parent
        marker = mark(self.real / "task")
        self.kept(self.partials, partial, "retention:customer")
        marker.unlink()
        moved = self.put(self.mirror, "task/blob").parent   # moved since: the home path is a link to the overflow copy
        (self.real / "task").rmdir()
        os.symlink(moved, self.real / "task")
        marker = mark(moved)
        self.kept(self.partials, partial, "retention:customer")
        marker.unlink()
        self.assertEqual(len(self.partials()["pruned"]), 1)

    def test_digits_at_the_end_of_a_folder_name_are_not_taken_for_a_dead_process(self):
        partial = self.put(self.mirror, ".offload-release.999999.partial/blob").parent
        marker = mark(self.real / "release.999999")
        self.kept(self.partials, partial, "retention:customer")
        marker.unlink()
        prune = lambda: offload.prune_stale_partials(offload.settings(), False)
        self.assertEqual([k["why"] for k in prune()["kept"]], ["recent-partial"])   # it may be a copy that runs right now
        (self.real / "release.999999").rmdir()
        self.assertEqual([k["why"] for k in prune()["kept"]], ["recent-partial"])
        (self.real / "release").mkdir()
        self.assertEqual(len(prune()["pruned"]), 1)   # the original of a dead copier is there: nothing to wait for

    def test_an_orphan_and_a_partial_need_the_same_markers_at_the_end(self):
        orphan = self.put(self.mirror, "old/blob").parent
        partial = self.put(self.mirror, ".offload-task.partial/blob").parent
        for prune, tree in ((self.orphans, orphan), (self.partials, partial)):
            marker = mark(tree, DISPOSABLE)
            with self.subTest(tree.name), mock.patch.object(core, "reap_holders", side_effect=lambda *a: marker.unlink(missing_ok=True)):
                self.assertEqual([k["why"] for k in prune()["kept"]], ["retention-changed"])
                self.assertTrue((tree / "blob").exists())


    def test_a_marker_written_after_the_copy_keeps_the_original_in_place(self):
        path = self.put(self.real, "cold/blob").parent
        self.age(path, 5)
        item = {"path": path, "dest": self.mirror / "cold", "bytes": 1, "quiet": 0, "stats": offload.tree_stats(path)}
        with mock.patch.object(offload, "parent_active", side_effect=lambda *a: mark(path) and None):
            with self.assertRaisesRegex(offload.host.HostError, "changed after the copy; nothing was removed"):
                offload.move_one(item, False)
        self.assertEqual((path.is_symlink(), (path / CUSTOMER).exists(), list(self.mirror.iterdir())), (False, True, []))


class MountRoot(_VolumeBoundary):
    def test_the_root_of_a_volume_has_no_parent_that_counts(self):
        volume = self.put(self.tmp / "outside" / "Drive", "blob").parent
        mark(volume.parent)
        self.assertEqual(core.reap_marker_above(str(volume)), ("customer", str(volume.parent)))   # an ordinary folder
        with self.boundary(volume):
            self.assertIsNone(core.reap_marker_above(str(volume)))


for _case, _base in ((EvidenceAtRemoval, _MarkedEvidence), (WorktreeAtRemoval, _MergedWorktrees), (PartialOriginals, _OffloadMarkers), (MountRoot, _VolumeBoundary)):
    for _name in [n for n in dir(_base) if n.startswith("test_")]:
        setattr(_case, _name, None)
del _case, _base, _MarkedEvidence, _MergedWorktrees, _OffloadMarkers, _VolumeBoundary


if __name__ == "__main__":
    unittest.main()
