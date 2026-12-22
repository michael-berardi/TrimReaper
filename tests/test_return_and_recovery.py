"""Moving a folder to the overflow volume and back never loses a change, nor anything when the run is killed between two steps."""
import os
import signal
import socket
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_in_use_and_swap import Swap as _Swap
from test_removal_rechecks import CUSTOMER, NOBODY, mark
from trimreaper import core, host, offload

LIVE = {"J-0001": "running"}


def set_xattr(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.run(["xattr", "-w", "user.note", "new", str(path)], check=True, timeout=20)
    else:
        try:
            os.setxattr(path, "user.note", b"new")
        except OSError as error:
            raise unittest.SkipTest(f"no extended attributes here: {error}")


class Tree(_Swap):
    """A folder with a file, a nested file, a link, an empty folder, a read-only folder and a pair of hard links."""

    def item(self, name: str = "app-j0001") -> dict:
        item = super().item(name)
        path = item["path"]
        self.put(path, "top.txt", b"TOP")
        self.put(path, "locked/kept.txt", b"KEPT").parent.chmod(0o555)
        os.link(self.put(path, "pair/one", b"PAIR"), path / "pair" / "two")
        item["stats"] = offload.tree_stats(path)
        return item

    def moved(self, name: str = "app-j0001") -> tuple[Path, Path]:
        item = self.item(name)
        offload.move_one(item, False)
        return item["path"], item["dest"]

    def view(self, path: Path) -> list:
        """Names, modes, contents and attributes of a tree, read through a link at its top."""
        path = Path(os.path.realpath(path))
        return [(str(p.relative_to(path)), stat.S_IMODE(p.lstat().st_mode), os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None,
                 offload.xattrs(p)) for p in sorted([path, *path.rglob("*")])]

    def leftovers(self) -> list:
        return sorted(p.name for folder in (self.real, self.mirror) for p in folder.iterdir() if p.name.startswith(".offload-"))

    def rename_file(self, path: Path) -> None:
        os.rename(path / "sub" / "data.txt", path / "sub" / "other.txt")

    CHANGES = {
        **_Swap.CHANGES,
        "file added": lambda self, p: (p / "sub" / "added.txt").write_bytes(b"ADDED"),
        "file removed": lambda self, p: (p / "sub" / "data.txt").unlink(),
        "file renamed": lambda self, p: self.rename_file(p),
        "file attribute": lambda self, p: set_xattr(p / "sub" / "data.txt"),
        "attribute of the folder itself": lambda self, p: set_xattr(p),
        "mode of the folder itself": lambda self, p: p.chmod(0o700),
        "file replaced by a link": lambda self, p: ((p / "sub" / "data.txt").unlink(), (p / "sub" / "data.txt").symlink_to("/nonexistent/x")),
    }

    def at_probe(self, number: int, change):
        """Run `change` while the processes are listed for the `number`th time."""
        calls = []
        def probe():
            calls.append(None)
            if len(calls) == number:
                change()
            return NOBODY
        return mock.patch.object(core, "reap_process_table", side_effect=probe)


class Return(Tree):
    def test_a_change_to_the_overflow_copy_before_the_swap_keeps_it(self):
        real = offload.copy_tree
        for number, (label, change) in enumerate(self.CHANGES.items()):
            for stage in ("copy", "probe"):
                path, dest = self.moved(f"cold{number}{stage}")
                now = []
                def act():
                    change(self, dest)
                    now.append(self.look(dest))
                def copy(*args, **kw):
                    real(*args, **kw)
                    act()
                during = mock.patch.object(offload, "copy_tree", side_effect=copy) if stage == "copy" else self.at_probe(2, act)
                with self.subTest(label, stage=stage):
                    # "marker above" marks the home folder, which does not hold the overflow copy: nothing changed for a return
                    if label == "marker above":
                        with during:
                            self.assertEqual(offload.restore(str(path)), {"restored": str(path)})
                    else:
                        with during, self.assertRaisesRegex(host.HostError, "nothing was removed|link was left in place"):
                            offload.restore(str(path))
                        self.assertEqual((os.readlink(path), self.look(dest), self.leftovers()), (str(dest), now[0], []))
                (self.real / CUSTOMER).unlink(missing_ok=True)

    def test_a_change_during_the_swap_puts_the_link_back(self):
        for number, (label, change) in enumerate(self.CHANGES.items()):
            path, dest = self.moved(f"cold{number}")
            now = []
            def act():
                aside = offload.beside(dest, "returning")
                self.assertTrue(aside.is_dir() and path.is_dir() and not path.is_symlink())
                (mark(self.mirror) if label == "marker above" else change(self, aside))
                now.append(self.look(aside))
            with self.subTest(label), self.at_probe(3, act):
                with self.assertRaisesRegex(host.HostError, "changed during the swap; the link was put back"):
                    offload.restore(str(path))
                self.assertEqual((os.readlink(path), self.look(dest), self.leftovers()), (str(dest), now[0], []))
            (self.mirror / CUSTOMER).unlink(missing_ok=True)

    def test_a_write_through_an_open_file_during_the_swap_is_kept(self):
        for through_path in (False, True):
            path, dest = self.moved(f"cold{through_path}")
            with open(path / "sub" / "data.txt", "r+b") as handle:
                def write():
                    handle.write(b"NEW_DATA")
                    handle.flush()
                    if through_path:
                        (path / "written.txt").write_text("in the folder at home")
                with self.at_probe(3, write), self.assertRaisesRegex(host.HostError, "the link was put back"):
                    offload.restore(str(path))
            self.assertEqual((os.readlink(path), (dest / "sub" / "data.txt").read_bytes()), (str(dest), b"NEW_DATA"))
            aside = list(self.real.glob(f".offload-{path.name}.superseded-*"))
            self.assertEqual([(a / "written.txt").read_text() for a in aside], ["in the folder at home"] if through_path else [])

    def test_an_overflow_copy_in_use_stays(self):
        path, dest = self.moved()
        mock.patch.stopall()
        for arguments, extra in ((["-c", "import sys; h=open(sys.stdin.readline().strip()); print(flush=True); sys.stdin.read()"], {}),
                                 (["-c", "import sys; sys.stdin.readline(); print(flush=True); sys.stdin.read()"], {"cwd": path / "sub"})):
            child = subprocess.Popen([sys.executable, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **{"cwd": "/", **extra})
            try:
                child.stdin.write(f"{path}/sub/data.txt\n")
                child.stdin.flush()
                child.stdout.readline()
                with mock.patch.object(core, "reap_process_table", core._REAP_PROCESS_TABLE_ORIG), \
                        self.assertRaisesRegex(host.HostError, f"stays on the overflow volume while it is in use there: in-use:.*:{child.pid}"):
                    offload.copy_back(path, dest)
            finally:
                child.stdin.close()
                child.wait(20)
                child.stdout.close()
            self.assertEqual((os.readlink(path), dest.is_dir(), self.leftovers()), (str(dest), True, []))

    def test_an_opened_copy_during_the_swap_is_not_deleted(self):
        path, dest = self.moved()
        tables = [NOBODY, NOBODY, {**NOBODY, "filesFolded": [("7", "tail", "4", core.reap_fold(f"{offload.beside(dest, 'returning')}/top.txt"))]}, NOBODY]
        with mock.patch.object(core, "reap_process_table", side_effect=tables), self.assertRaisesRegex(host.HostError, "in-use:open-handle:7"):
            offload.restore(str(path))
        self.assertEqual((os.readlink(path), self.leftovers()), (str(dest), []))

    def test_the_automatic_return_follows_the_same_rule(self):
        cfg = {**offload.settings(), "sources": [{"path": "~/jobs", "children": True, "jobs": True}]}
        path, dest = self.moved()
        real = offload.copy_tree
        def copy(*args, **kw):
            real(*args, **kw)
            self.rewrite(dest / "sub" / "data.txt", True)
        with mock.patch.object(offload, "copy_tree", side_effect=copy):
            [back] = offload.bring_back_live(cfg, LIVE, False)
        self.assertIn("changed during the copy", back["error"])
        self.assertEqual((path / "sub" / "data.txt").read_bytes(), b"NEW_DATA")
        self.assertTrue(path.is_symlink())
        before = self.view(path)
        self.assertEqual(offload.bring_back_live(cfg, LIVE, False), [{"path": str(path), "job": "J-0001", "status": "running"}])
        self.assertEqual((path.is_symlink(), self.view(path), dest.exists(), self.leftovers()), (False, before, False, []))

    def test_a_linked_file_comes_back_under_the_same_rule(self):
        cfg, folder = offload.settings(), self.real / "J-0001"
        target = self.put(self.mirror, "J-0001/notes.md", b"OLD_DATA")
        target.chmod(0o640)
        set_xattr(target)
        folder.mkdir()
        link = folder / "notes.md"
        link.symlink_to(target)
        real = offload.copy_tree
        def copy(*args, **kw):
            real(*args, **kw)
            self.rewrite(target, True)
        notes = []
        with mock.patch.object(offload, "copy_tree", side_effect=copy):
            offload.heal_file_links(folder, cfg, notes)
        self.assertIn("changed during the copy", notes[0]["error"])
        self.assertEqual((link.is_symlink(), link.read_bytes()), (True, b"NEW_DATA"))
        with self.at_probe(3, lambda: self.rewrite(offload.beside(target, "returning"), True)):
            target.write_bytes(b"OLD_DATA")
            offload.heal_file_links(folder, cfg, notes)
        self.assertIn("the link was put back", notes[1]["error"])
        self.assertEqual((link.is_symlink(), link.read_bytes()), (True, b"NEW_DATA"))
        attributes = offload.xattrs(target)
        offload.heal_file_links(folder, cfg)
        self.assertEqual((link.is_symlink(), link.read_bytes(), stat.S_IMODE(link.stat().st_mode), offload.xattrs(link), target.exists()),
                         (False, b"NEW_DATA", 0o640, attributes, False))
        self.assertTrue(attributes)
        self.assertEqual([p.name for p in folder.iterdir()], ["notes.md"])

    def test_undoing_a_return_overwrites_nothing(self):
        folder, target = self.real / "J-0001", self.put(self.mirror, "J-0001/notes.md", b"OLD_DATA")
        folder.mkdir()
        (folder / "notes.md").symlink_to(target)
        def act():
            self.rewrite(offload.beside(target, "returning"))
            target.write_bytes(b"BRAND_NEW")
        with self.at_probe(3, act), self.assertRaisesRegex(host.HostError, "something else has its place by now, the overflow copy is kept at"):
            offload.copy_back(folder / "notes.md", target)
        [kept] = target.parent.glob(".offload-*.superseded-*")
        self.assertEqual((target.read_bytes(), kept.read_bytes(), (folder / "notes.md").is_symlink()), (b"BRAND_NEW", b"NEW_DATA", True))

    def test_a_split_keeps_the_link_when_an_entry_appears(self):
        target = self.put(self.mirror, "J-0001/notes.md", b"OLD_DATA")
        link, real = self.real / "J-0001", offload.copy_tree
        link.symlink_to(target.parent)
        def copy(*args, **kw):
            real(*args, **kw)
            (target.parent / "new.md").write_bytes(b"NEW")
        with mock.patch.object(offload, "copy_tree", side_effect=copy), self.assertRaisesRegex(host.HostError, "changed while its files were copied"):
            offload.split_link(link, offload.settings())
        self.assertEqual((os.readlink(link), self.leftovers()), (str(target.parent), []))

    def test_a_split_keeps_the_link_when_a_file_changes(self):
        target = self.put(self.mirror, "J-0001/notes.md", b"OLD_DATA")
        link = self.real / "J-0001"
        link.symlink_to(target.parent)
        real = offload.copy_tree
        def copy(*args, **kw):
            real(*args, **kw)
            self.rewrite(target, True)
        with mock.patch.object(offload, "copy_tree", side_effect=copy), self.assertRaisesRegex(host.HostError, "changed while its files were copied"):
            offload.split_link(link, offload.settings())
        self.assertEqual((os.readlink(link), self.leftovers()), (str(target.parent), []))

    def test_a_dry_run_repairs_nothing(self):
        cfg = {**offload.settings(), "sources": [{"path": "~/jobs", "children": True, "keepFolder": True}]}
        target = self.put(self.mirror, "J-0001/notes.md")
        self.put(self.mirror, "J-0002/a/b")
        (self.real / "J-0001").mkdir()
        (self.real / "J-0001" / "notes.md").symlink_to(target)
        (self.real / "J-0002").symlink_to(self.mirror / "J-0002")
        offload.candidates(cfg, False)
        self.assertTrue((self.real / "J-0001" / "notes.md").is_symlink() and (self.real / "J-0002").is_symlink())
        offload.candidates(cfg)
        self.assertFalse((self.real / "J-0001" / "notes.md").is_symlink() or (self.real / "J-0002").is_symlink())

    def test_a_return_waits_for_a_running_pass(self):
        path, _ = self.moved()
        with offload.offload_lock(), self.assertRaisesRegex(host.HostError, "offload-busy"):
            offload.restore(str(path))
        self.assertTrue(path.is_symlink())

    def test_a_volume_with_coarse_times_is_given_time(self):
        rows = [(".", stat.S_IFDIR, 0, None, 0o755, 1, 1, 50_000_000_000, (), 50_000_000_000)]
        with mock.patch.object(offload, "tree_state", return_value=rows), mock.patch.object(offload.time, "sleep") as sleep, \
                mock.patch.object(offload.time, "time_ns", side_effect=[51_000_000_000, 53_000_000_000]):
            self.assertEqual(offload.state_before(Path("/x")), rows)
        self.assertEqual(sleep.call_count, 1)


class Move(Tree):
    def test_a_change_after_the_original_was_set_aside_puts_it_back(self):
        for number, (label, change) in enumerate(self.CHANGES.items()):
            item = self.item(f"cold{number}")
            path, now = item["path"], []
            def act():
                aside = offload.beside(path, "old")
                self.assertTrue(aside.is_dir() and path.is_symlink())
                (mark(self.real) if label == "marker above" else change(self, aside))
                now.append(self.look(aside))
            with self.subTest(label), self.at_probe(2, act):
                with self.assertRaisesRegex(host.HostError, "changed during the swap; the original was put back"):
                    offload.move_one(item, False)
                self.assertEqual((path.is_symlink(), self.look(path), self.leftovers(), item["dest"].exists()), (False, now[0], [], False))
            (self.real / CUSTOMER).unlink(missing_ok=True)

    def test_an_original_still_open_after_the_swap_is_put_back(self):
        item = self.item()
        opened = {**NOBODY, "filesFolded": [("7", "tail", "4", core.reap_fold(f"{offload.beside(item['path'], 'old')}/top.txt"))]}
        with mock.patch.object(core, "reap_process_table", side_effect=[NOBODY, opened, NOBODY]), \
                self.assertRaisesRegex(host.HostError, "the original was put back .in-use:open-handle:7"):
            offload.move_one(item, False)
        self.assertEqual((item["path"].is_symlink(), self.leftovers()), (False, []))

    def test_a_change_while_the_original_is_removed_stops_the_removal(self):
        for number, (label, change) in enumerate({"edit": lambda p: self.rewrite(p / "sub" / "data.txt", True), "new": lambda p: (p / "sub" / "new.txt").write_bytes(b"NEW_DATA"),
                                                  "attribute": lambda p: set_xattr(p / "sub" / "data.txt")}.items()):
            item, real, done = self.item(f"cold{number}"), os.unlink, []
            self.put(item["path"], "zz/goes-first")
            item["stats"] = offload.tree_stats(item["path"])
            aside = offload.beside(item["path"], "old")
            def unlink(name, *args, **kw):
                if str(name).startswith(str(aside)) and not done:
                    done.append(change(aside))
                return real(name, *args, **kw)
            with self.subTest(label), mock.patch.object(offload.os, "unlink", side_effect=unlink), self.assertRaisesRegex(host.HostError, "what was left of it is kept at"):
                offload.move_one(item, False)
            [kept] = self.real.glob(f".offload-cold{number}.superseded-*")
            left = {p.name: (p.read_bytes(), offload.xattrs(p)) for p in (kept / "sub").iterdir()}
            self.assertEqual({"edit": left.get("data.txt", (0,))[0] == b"NEW_DATA", "new": "new.txt" in left, "attribute": bool(left.get("data.txt", (0, ()))[1])}[label], True, left)
            self.assertEqual((item["path"] / "sub" / "data.txt").read_bytes(), b"OLD_DATA")

    def test_sockets_go_with_the_original(self):
        item, here = self.item(), os.getcwd()
        item["skipSockets"] = True
        with socket.socket(socket.AF_UNIX) as server:
            try:
                os.chdir(item["path"] / "sub")
                server.bind("s.sock")
            finally:
                os.chdir(here)
        if sys.platform == "darwin":
            set_xattr(item["path"] / "sub" / "data.txt")
        attributes = offload.xattrs(item["path"] / "sub" / "data.txt")
        item["stats"] = offload.tree_stats(item["path"])
        self.assertTrue(offload.move_one(item, False)["moved"])
        moved = item["path"] / "sub" / "data.txt"
        self.assertEqual((self.leftovers(), moved.read_bytes(), offload.xattrs(moved)), ([], b"OLD_DATA", attributes))

    def test_a_copy_that_changed_before_the_swap_never_becomes_the_only_one(self):
        for number, (label, change) in enumerate(self.CHANGES.items()):
            if label == "marker above":
                continue
            item = self.item(f"cold{number}")
            path, before = item["path"], self.view(item["path"])
            def act():
                [partial] = self.mirror.glob(".offload-*.partial")
                change(self, partial)
            with self.subTest(label), self.at_probe(1, act), self.assertRaisesRegex(host.HostError, "changed before the swap; nothing was moved"):
                offload.move_one(item, False)
            self.assertEqual((path.is_symlink(), self.view(path), self.leftovers(), item["dest"].exists()), (False, before, [], False), label)

    def test_a_copy_that_someone_has_open_is_not_swapped_in(self):
        item, real = self.item(), core.reap_process_table
        def probe():
            [partial] = self.mirror.glob(".offload-*.partial")
            return {**NOBODY, "filesFolded": [("7", "tail", "4", core.reap_fold(f"{partial}/top.txt"))]}
        with mock.patch.object(core, "reap_process_table", side_effect=probe), self.assertRaisesRegex(core.ReapRefused, "in-use:open-handle:7"):
            offload.move_one(item, False)
        self.assertEqual((item["path"].is_symlink(), self.leftovers()), (False, []))

    def test_an_overflow_root_that_is_a_link_hides_nobody_who_has_the_copy_open(self):
        """The system lists an open file by its resolved path, the configured root may be a link to it."""
        item, linked = self.item(), self.home / "overflow-link"
        linked.symlink_to(self.root)
        item["dest"] = linked / item["dest"].relative_to(self.root)
        def probe():
            [partial] = self.mirror.glob(".offload-*.partial")
            return {**NOBODY, "filesFolded": [("7", "tail", "4", core.reap_fold(f"{os.path.realpath(partial)}/top.txt"))]}
        with mock.patch.object(core, "reap_process_table", side_effect=probe), self.assertRaisesRegex(core.ReapRefused, "in-use:open-handle:7"):
            offload.move_one(item, False)
        self.assertEqual((item["path"].is_symlink(), self.leftovers()), (False, []))

    def test_a_slash_at_the_end_hides_nobody_who_works_there(self):
        folder = self.home / "a folder"
        folder.mkdir()
        table = {**NOBODY, "filesFolded": [("7", "zsh", "cwd", core.reap_fold(os.path.realpath(folder)))]}
        for name in (folder, str(folder), f"{folder}/"):
            with self.subTest(name=name), self.assertRaisesRegex(core.ReapRefused, "in-use:"):
                offload.nobody_has(name, table)

    def test_every_check_for_someone_using_a_folder_knows_both_its_names(self):
        source = Path(offload.__file__).read_text()
        self.assertEqual(source.count("core.reap_holders("), 1, "only nobody_has asks, and it asks for the name used and the resolved one")

    def test_undoing_a_move_overwrites_nothing(self):
        item = self.item()
        path, dest, real = item["path"], item["dest"], os.unlink
        def unlink(name, *args, **kw):
            real(name, *args, **kw)
            if str(name) == str(path) and not path.exists():
                path.write_bytes(b"BRAND_NEW")
        with self.at_probe(2, lambda: self.rewrite(offload.beside(path, "old") / "sub" / "data.txt")), \
                mock.patch.object(offload.os, "unlink", side_effect=unlink), mock.patch.object(Path, "unlink", lambda p, missing_ok=False: unlink(p)), \
                self.assertRaisesRegex(host.HostError, "something else took the place"):
            offload.move_one(item, False)
        [kept] = self.real.glob(".offload-*.superseded-*")
        self.assertEqual((path.read_bytes(), (kept / "sub" / "data.txt").read_bytes(), (dest / "sub" / "data.txt").read_bytes()), (b"BRAND_NEW", b"NEW_DATA", b"OLD_DATA"))

    def test_a_folder_that_was_set_aside_is_never_entered(self):
        self.write_config({"offload": {"root": str(self.root), "minFreeGB": 0, "quietMinutes": 0, "sources": [{"path": "~/jobs", "children": True, "keepFolder": True, "minMB": 0}]}})
        aside = self.real / ".offload-J-0001.superseded-1"
        for name in ("repo/keep.txt", "repo/package.json", "repo/package-lock.json", "repo/node_modules/p/index.js"):
            self.put(aside, name)
        (aside / "gone").symlink_to(self.mirror / "J-0001" / "gone")
        (aside / "notes.md").symlink_to(self.put(self.mirror, "J-0001/notes.md"))
        self.age(aside, 5)
        before = self.view(aside)
        cfg = offload.settings()
        self.assertEqual((offload.candidates(cfg), list(offload.links_of(cfg))), ([], []))
        self.assertEqual((offload.prune_dangling()["pruned"], offload.offload_pass(everything=True)["moved"], self.view(aside)), ([], [], before))
        self.assertTrue((self.mirror / "J-0001" / "notes.md").exists())

    def test_our_own_folders_are_never_candidates(self):
        self.put(self.real, ".offload-a.superseded-1/x")
        self.put(self.real, ".offload-a.old/x")
        self.put(self.real, "b/x")
        self.assertEqual([i["path"].name for i in offload.candidates(offload.settings())], ["b"])


class Killed(Tree):
    """The run is killed before each change it makes to the disk, one after the other; the next run recovers and nothing is lost."""

    STEPS = ("rename", "unlink", "symlink", "rmdir", "chmod", "mkdir")

    def killed_at(self, number: int, action) -> bool:
        """Run `action` in a child that kills itself right before its `number`th change; False when it ended before that."""
        pid = os.fork()
        if not pid:
            try:
                left = [number]
                def deadly(real):
                    def call(*args, **kw):
                        left[0] -= 1
                        if left[0] < 0:
                            os.kill(os.getpid(), signal.SIGKILL)
                        return real(*args, **kw)
                    return call
                for name in self.STEPS:
                    setattr(os, name, deadly(getattr(os, name)))
                offload.copy_tree = deadly(offload.copy_tree)
                offload.shutil.rmtree = deadly(offload.shutil.rmtree)
                offload.rename_new = deadly(offload.rename_new)
                action()
                os._exit(0)
            except BaseException as error:
                os.write(2, f"{type(error).__name__}: {error}\n".encode())
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status) or os.WEXITSTATUS(status) == 0, "the run failed instead of being killed")
        return os.WIFSIGNALED(status)

    def recover(self) -> list:
        cfg = offload.settings()
        found = offload.recover_all(cfg, False)
        self.assertEqual([r for r in found if "error" in r], [])
        self.assertEqual(offload.recover_all(cfg, False), [], "a second look finds nothing to do")
        return found

    def swept(self, path: Path) -> None:
        """The pruners, run before anything is recovered."""
        cfg = offload.settings()
        for out in (offload.prune_orphans(cfg, {}, False), offload.prune_dangling()):
            self.assertEqual((out["pruned"], out["errors"]), ([], []))

    def every_kill(self, prepare, action, check):
        number = 0
        while True:
            path, dest, whole = prepare(f"app{number}-j0001")
            if not self.killed_at(number, lambda: action(path, dest)):
                break
            with self.subTest(killed_before=number):
                self.swept(path)
                again = 0
                while again < 40 and self.killed_at(again, lambda: offload.recover_all(offload.settings(), False)):
                    self.swept(path)
                    again += 1   # the recovery is killed too, one step later each time
                self.recover()
                self.assertEqual(self.view(path), whole)
                check(path, dest, whole)
                self.assertEqual([n for n in self.leftovers() if "superseded" not in n and "partial" not in n], [])
            number += 1
        self.assertGreater(number, 10)

    def test_a_move(self):
        def prepare(name):
            item = self.item(name)
            self.items = {item["path"]: item}
            return item["path"], item["dest"], self.view(item["path"])
        def check(path, dest, whole):
            if not path.is_symlink():
                offload.move_one(self.items[path], False)
            self.assertEqual((os.readlink(path), self.view(path)), (str(dest), whole))
        self.every_kill(prepare, lambda path, dest: offload.move_one(self.items[path], False), check)

    def test_a_return(self):
        def prepare(name):
            path, dest = self.moved(name)
            return path, dest, self.view(path)
        def check(path, dest, whole):
            if path.is_symlink():
                offload.restore(str(path))
            self.assertEqual((path.is_symlink(), dest.exists(), self.view(path)), (False, False, whole))
            self.assertEqual(self.leftovers(), [])
        self.every_kill(prepare, lambda path, dest: offload.restore(str(path)), check)

    def test_a_linked_file(self):
        self.write_config({"offload": {"root": str(self.root), "minFreeGB": 0, "sources": [{"path": "~/jobs", "children": True, "keepFolder": True}]}})
        number, killed = 0, True
        while killed:
            folder, target = self.real / f"J-{number:04}", self.put(self.mirror, f"J-{number:04}/notes.md", b"NOTES")
            folder.mkdir()
            link = folder / "notes.md"
            link.symlink_to(target)
            killed = self.killed_at(number, lambda: offload.heal_file_links(folder, offload.settings()))
            with self.subTest(killed_before=number):
                self.swept(link)
                self.recover()
                self.assertEqual(link.read_bytes(), b"NOTES")
                offload.heal_file_links(folder, offload.settings())
                self.assertEqual((link.is_symlink(), link.read_bytes(), [p.name for p in folder.iterdir()], list(target.parent.iterdir())),
                                 (False, b"NOTES", ["notes.md"], []))
            number += 1
        self.assertGreater(number, 4)

    def test_a_return_that_is_undone(self):
        def change(path, dest):
            with self.at_probe(3, lambda: self.rewrite(offload.beside(dest, "returning") / "sub" / "data.txt", True)):
                try:
                    offload.restore(str(path))
                except host.HostError:
                    pass
        number = 0
        while True:
            path, dest = self.moved(f"app{number}-j0001")
            old = self.view(path)
            killed = self.killed_at(number, lambda: change(path, dest))
            with self.subTest(killed_before=number):
                self.recover()
                found = [p for folder in (self.real, self.mirror) for p in folder.glob(f"*app{number}-j0001*") if not p.is_symlink()]
                late = [p for p in found if (p / "sub" / "data.txt").read_bytes() == b"NEW_DATA"]
                self.assertTrue(late or self.view(path) == old, found)   # the late write is there, or the kill came before it
                self.assertTrue(path.is_dir())
            if not killed:
                break
            number += 1
        self.assertGreater(number, 10)
        self.assertEqual((path / "sub" / "data.txt").read_bytes(), b"NEW_DATA")

    def test_a_command_line_restore_finishes_an_interrupted_one(self):
        for number in range(1, 9):
            path, dest = self.moved(f"app{number}-j0001")
            whole = self.view(path)
            self.assertTrue(self.killed_at(number, lambda: offload.restore(str(path))))
            with self.subTest(killed_before=number):
                self.assertEqual(offload.restore(str(path))["restored"], str(path))
                self.assertEqual((path.is_symlink(), self.view(path), self.leftovers()), (False, whole, []))

    def test_what_was_written_after_the_kill_keeps_both_sides(self):
        path, dest = self.moved()
        aside = offload.beside(dest, "returning")
        os.rename(dest, aside)
        path.unlink()
        offload.copy_tree(aside, path)
        self.rewrite(path / "sub" / "data.txt")
        [found] = self.recover()
        self.assertIn("both sides are kept", found["what"][0])
        [kept] = self.mirror.glob(".offload-*.superseded-*")
        self.assertEqual(((path / "sub" / "data.txt").read_bytes(), (kept / "sub" / "data.txt").read_bytes()), (b"NEW_DATA", b"OLD_DATA"))

    def test_an_interrupted_split_gets_its_link_back(self):
        target = self.put(self.mirror, "J-0001/notes.md").parent
        offload.beside(self.real / "J-0001", "splitting").mkdir()
        self.recover()
        self.assertEqual((os.readlink(self.real / "J-0001"), self.leftovers()), (str(target), []))

    def test_what_an_interrupted_split_refers_to_is_no_orphan(self):
        self.write_config({"offload": {"root": str(self.root), "minFreeGB": 0, "sources": [{"path": "~/jobs", "children": True, "keepFolder": True}]}})
        repo = self.put(self.mirror, "J-0001/repo/blob").parent
        splitting = offload.beside(self.real / "J-0001", "splitting")
        splitting.mkdir()
        (splitting / "repo").symlink_to(repo)
        out = offload.prune_orphans(offload.settings(), {}, False)
        self.assertEqual((out["pruned"], [k["why"] for k in out["kept"]], repo.exists()), ([], ["swap-unfinished"], True))

    def test_an_original_still_in_use_after_a_kill_takes_its_place_again(self):
        item = self.item()
        path, dest = item["path"], item["dest"]
        whole, old = self.view(path), offload.beside(path, "old")
        offload.copy_tree(path, dest)
        os.rename(path, old)
        opened = {**NOBODY, "filesFolded": [("7", "tail", "4", core.reap_fold(f"{old}/top.txt"))]}
        with mock.patch.object(core, "reap_process_table", return_value=opened):
            [found] = offload.recover_all(offload.settings(), False)
        self.assertEqual((found["what"], path.is_symlink(), self.view(path), dest.exists()), (["the original took its place again"], False, whole, True))

    def test_only_a_folder_made_writable_by_the_removal_counts_as_the_same(self):
        part, whole = self.put(self.real, "part/sub/x").parent, self.put(self.real, "whole/sub/x").parent
        os.utime(whole / "x", ns=(os.stat(part / "x").st_atime_ns, os.stat(part / "x").st_mtime_ns))
        for here, there, same in ((0o555, 0o555, True), (0o755, 0o555, True), (0o555, 0o755, False)):
            part.chmod(here), whole.chmod(there)
            self.assertEqual(offload.not_covered(part.parent, whole.parent) is None, same, (oct(here), oct(there)))
        part.chmod(0o755), whole.chmod(0o755)

    def test_a_marker_in_an_original_that_waits_for_recovery_keeps_its_partial_copy(self):
        mark(self.put(self.real, ".offload-app.old/blob").parent)
        partial = self.put(self.mirror, ".offload-app.99999999.partial/blob").parent
        self.kept(self.partials, partial, f"retention:{CUSTOMER[len('.ut-retention-'):]}")

    def test_the_only_copy_left_is_never_discarded(self):
        self.put(self.real, ".offload-app.restoring/blob", b"LAST")
        self.recover()
        self.assertEqual((self.real / "app" / "blob").read_bytes(), b"LAST")

    def test_a_copy_that_is_still_written_to_waits(self):
        path, _ = self.moved()
        partial = self.put(offload.beside(path, "restoring"), "blob").parent
        copier = {**NOBODY, "commandsFolded": [("9", f"cp -pPR /v/x {partial}", core.reap_fold(f"cp -pPR /v/x {partial}"))]}
        with mock.patch.object(core, "reap_process_table", return_value=copier):
            [found] = offload.recover_all(offload.settings(), False)
            self.assertIn("still being written", found["error"])
            with self.assertRaisesRegex(host.HostError, "still being written"):
                offload.restore(str(path))
        self.assertTrue(partial.is_dir() and path.is_symlink())
        self.recover()
        self.assertEqual(self.leftovers(), [])

    def test_a_pass_recovers_first_and_a_dry_run_only_says_so(self):
        path, dest = self.moved()
        whole = self.view(path)
        os.rename(dest, offload.beside(dest, "returning"))
        path.unlink()
        dry = offload.offload_pass(dry_run=True)
        self.assertEqual(([r["path"] for r in dry["recovered"]], os.path.lexists(path)), ([str(path)], False))
        out = offload.offload_pass()
        self.assertEqual((out["errors"], out["recovered"]), ([], [{"path": str(path), "what": ["the interrupted return was undone"]}]))
        self.assertEqual((os.readlink(path), self.view(path)), (str(dest), whole))


class NamedWithoutSeparator(unittest.TestCase):
    PATH = "/srv/x/LLVM-18"

    def names(self, line: str, path: str = PATH) -> bool:
        try:
            core.reap_holders(path, path, {"files": [], "commands": [("5", line)]})
        except core.ReapRefused as refused:
            self.assertRegex(str(refused), "^in-use:command-line:5")
            return True
        return False

    def test_a_path_glued_to_what_stands_before_or_after_it_is_found(self):
        p = self.PATH
        for line in (f"cc -I{p} a.c", f"cc -I{p}/include a.c", f"ld -L{p}", f"cc -isystem{p}/include", f"tar -xzf{p}/a.tgz", f"tool --dir{p}", f"sh -c (cd {p})",
                     f"sh -c (cd {p}) && make", f"sh -c echo x >{p}/file", f"sh -c echo x 2>>{p}/file", f"sh -c echo `ls {p}`", f"sh -c echo `{p}/run`",
                     f"sh -c $({p}/run)", f"cc -Wl,-rpath,{p}/lib", f"tool a,{p},b", f"sh -c cat <{p}/in", f"sh -c a|{p}/run", f"sh -c a&&{p}/run;b", f"tool {{{p},/y}}",
                     f"tool [{p}]", f"cc @{p}/args.rsp", f"open file://{p}/index.html", f"cc -fdebug-prefix-map={p}=/src", f"sh -c rm {p}*", f"sh -c cd {p}&",
                     f"sh -c cd {p}|cat", f'tool {{"dir":"{p}"}}', f'tool "{{\\"dir\\":\\"{p}\\"}}"', f"sh -c x=${{D:-{p}}}", f"CC -I{p.upper()}", f"-I{p}"):
            with self.subTest(line):
                self.assertTrue(self.names(line))
        self.assertTrue(self.names("cc -I/x/LLVM-18-cafM-CM-)/include", "/x/LLVM-18-caf\u00e9"))

    def test_another_folder_is_still_not_taken_for_it(self):
        p = self.PATH
        for line in (f"cc -I{p}1", f"cc -I{p}.old", f"cc -I{p}-b/x", f"cc -I{p}_2", f"tool {p}@1", f"tool {p}~", f"tool /backup{p}", f"tool ./sub{p}", f"tool a-b{p}",
                     f"tool -I/backup{p}", f"tool /y.d{p}/z", "cc -I/srv/x"):
            with self.subTest(line):
                self.assertFalse(self.names(line))


for _class in (Return, Move, Killed):   # the base classes run their own tests in their own files
    for _name in [n for n in dir(_Swap) if n.startswith("test_") and n not in vars(_class)]:
        setattr(_class, _name, None)
del _Swap, Tree


if __name__ == "__main__":
    unittest.main()
