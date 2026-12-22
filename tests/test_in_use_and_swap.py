"""A folder named on a command line is in use however `ps` prints it, and a move to the overflow volume never loses a change made while it runs."""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from test_removal_rechecks import CUSTOMER, DISPOSABLE, NOBODY, OffloadMarkers as _OffloadMarkers, mark
from trimreaper import clean, core, offload

LOCALES = {"launchd": {}, "C": {"LC_ALL": "C"}, "UTF-8": {"LC_ALL": "en_US.UTF-8"}, "Latin-1": {"LC_ALL": "en_US.ISO8859-1"}}
# What `ps` escapes next to text that only looks like an escape.
NAMES = {"accent": "LLVM-18-caf\u00e9", "decomposed": "LLVM-18-cafe\u0301", "newline": "LLVM-18\npart2", "dash before accent": "ARM-\u00e9",
         "tab": "NPM-cache\tx", "typed escape": "M-CM-)\nx", "typed octal": "a\\303\\251\nb", "typed caret": "a^Jb\nc", "M before control": "LLVM\x01x",
         "joined emoji": "ARM-64 \U0001f468\u200d\U0001f4bb", "new emoji": "ARM-64 \U0001fae9", "zero width": "NPM-cache\u200bx", "byte order mark": "\ufeffLLVM-18",
         "soft hyphen": "LLVM\u00ad18", "line separator": "LLVM-18\u2028part2", "next line": "LLVM-18\u0085part2", "no-break space": "LLVM-18\u00a0x",
         "ellipsis": "LLVM-18\u2026", "space at the end": "LLVM-18 ", "dash at the end": "a\nARM-"}


class CommandLines(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def folder(self, name: str) -> tuple[Path, dict]:
        folder = self.put(self.home / ".cache" / "agent-scratch", f"{name}/blob").parent
        mark(folder, DISPOSABLE)
        self.age(folder, 30)
        return folder, {"path": str(folder), "class": "agent-scratch", "kind": "agent-scratch", "owner": core.AGENT_SCRATCH_OWNER, "root": str(folder.parent),
                        "ownership": "agent-scratch", "retention": "disposable"}

    def locale(self, extra: dict):
        kept = {k: v for k, v in os.environ.items() if not k.startswith("LC_") and k != "LANG"}
        return mock.patch.dict(os.environ, {**kept, **extra}, clear=True)

    def named(self, *arguments):
        """A real process that names a folder on its command line only."""
        child = subprocess.Popen([sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()", *map(str, arguments)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd="/")
        child.stdout.readline()
        def stop():
            child.stdin.close()
            child.wait(10)
            child.stdout.close()
        self.addCleanup(stop)
        return str(child.pid)

    def test_a_folder_named_on_a_command_line_is_never_removed(self):
        for label in ("accent", "newline", "joined emoji"):
            folder, item = self.folder(NAMES[label])
            self.named(folder)
            for place, extra in LOCALES.items():
                with self.subTest(label, locale=place), self.locale(extra):
                    result = core.reap_item_strict(item, mode="delete", ctx={"run": "r"})
                    self.assertEqual((result["outcome"], result["reason"].split(":")[0], folder.exists()), ("refused", "in-use", True), result)

    def test_every_name_is_found_in_every_locale(self):
        pids = {}
        for label, name in NAMES.items():
            folder = self.home / "odd" / name
            pids[label] = (folder, self.named(folder), self.named(f"--dir={folder}/sub"))
        for place, extra in LOCALES.items():
            with self.locale(extra):
                table = core.reap_process_table()
            for label, (folder, *named) in pids.items():
                with self.subTest(label, locale=place), self.assertRaises(core.ReapRefused) as refused:
                    core.reap_holders(str(folder), str(folder), table)
                for pid in named:
                    self.assertIn(f"command-line:{pid}(", str(refused.exception), (label, place))

    def test_every_way_ps_prints_a_name_is_read(self):
        for name, printed in {"LLVM-18-caf\u00e9": (r"LLVM-18-cafM-CM-)", "LLVM-18-caf\u00e9", "LLVM-18-CAFE\u0301", r"LLVM-18-CAFM-CM^I"),
                              "ARM-\u00e9": ("ARM-M-CM-)",), "a\nARM-": (r"a\012ARM-", "a^JARM-"), "NPM-\U0001fae9": ("NPM-^AM-zM-i", "NPM-M-pM^_M-+M-)"),
                              "a\u200bM-1": (r"a\040^KM-1", "aM-bM^@M^KM-1"), "bad\udcffM-1": ("badM^?M-1", "bad\ufffdM-1"), "LLVM": (r"LLVM\012make", "LLVM^Jmake")}.items():
            for text in printed:
                for line in (f"tool /x/{text}/f", f"tool '/x/{text}'", rf"sh -c cd\012/x/{text}"):
                    with self.subTest(name=name, line=line), self.assertRaisesRegex(core.ReapRefused, "^in-use:command-line:5"):
                        core.reap_holders(f"/x/{name}", f"/x/{name}", {"files": [], "commands": [("5", line)]})
                self.assertTrue(clean.clean_temp_file_cmd_match("/private/x", name, [core.reap_fold(f"tool /x/{text}")]), (name, text))

    def test_only_valid_characters_are_decoded(self):
        for printed, text in {"/a/LLVM-18": "/a/LLVM-18", "ARM-64 NPM-cache": "ARM-64 NPM-cache", "LLVM-18-cafM-CM-)": "LLVM-18-caf\u00e9",
                              "ARM-M-CM-)": "ARM-\u00e9", r"M-B\240x": "\u00a0x", r"a\012b^Ac": "a\nb\x01c", "M-C": "M-C", "M^A": "M^A", "^@": "^@",
                              "M-pM^_M^ZM^@": "\U0001f680"}.items():
            with self.subTest(printed):
                self.assertEqual(core.reap_ps_text(printed), text)

    def test_another_folder_is_not_taken_for_the_one_named(self):
        for path, line in {"/x/LLVM-17": "tool /x/LLVM-18", "/x/caf\u00e9": "tool /x/cafe", "/x/LLVM-18": "tool /x/LLVM-181 /y/x/LLVM-18",
                           "/x/a\nb": "tool /x/a /x/b", "/x/ARM-\u00e9": "tool /x/ARM-M-CM-("}.items():
            with self.subTest(path):
                core.reap_holders(path, path, {"files": [], "commands": [("5", line), ("5", core.reap_ps_text(line))]})


class Swap(_OffloadMarkers):
    def item(self, name: str) -> dict:
        path = self.put(self.real, f"{name}/sub/data.txt", b"OLD_DATA").parent.parent
        (path / "link").symlink_to("/nonexistent/old")
        (path / "empty").mkdir()
        self.age(path, 5)
        return {"path": path, "dest": self.mirror / name, "bytes": 1, "quiet": 0, "stats": offload.tree_stats(path)}

    def rewrite(self, path: Path, quietly: bool = False) -> None:
        info = path.stat()
        path.write_bytes(b"NEW_DATA")
        if quietly:
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def retarget(self, link: Path) -> None:
        link.unlink()
        link.symlink_to("/nonexistent/new")

    def look(self, path: Path) -> list:
        """The names, modes, times and contents of a tree."""
        return [(str(p.relative_to(path)), p.lstat().st_mode, p.lstat().st_mtime_ns, os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
                for p in sorted([path, *path.rglob("*")])]

    CHANGES = {
        "same-size edit": lambda self, p: self.rewrite(p / "sub" / "data.txt"),
        "same-size edit with the old mtime": lambda self, p: self.rewrite(p / "sub" / "data.txt", True),
        "marker folder": lambda self, p: (p / CUSTOMER).mkdir(),
        "marker file further down": lambda self, p: mark(p / "sub"),
        "marker above": lambda self, p: mark(self.real),
        "new empty folder": lambda self, p: (p / "sub" / "new").mkdir(),
        "folder gone": lambda self, p: (p / "empty").rmdir(),
        "link retargeted": lambda self, p: self.retarget(p / "link"),
        "mode": lambda self, p: (p / "sub" / "data.txt").chmod(0o600),
        "folder mode": lambda self, p: (p / "sub").chmod(0o700),
    }

    def test_a_change_made_during_the_process_probe_keeps_the_original(self):
        for number, (label, change) in enumerate(self.CHANGES.items()):
            for newest in (None, float("inf")):   # with the newest-time check, and by the state of the tree alone
                item = self.item(f"cold{number}{newest}")
                path, now = item["path"], []
                item["stats"]["newest"] = newest or item["stats"]["newest"]
                def probe():
                    change(self, path)
                    now.append(self.look(path))
                    return NOBODY
                with self.subTest(label, newest=newest), mock.patch.object(core, "reap_process_table", side_effect=probe):
                    with self.assertRaisesRegex(offload.host.HostError, "changed after the copy; nothing was removed"):
                        offload.move_one(item, False)
                    self.assertFalse(path.is_symlink())
                    self.assertEqual((self.look(path), list(self.mirror.iterdir())), (now[0], []))
                (self.real / CUSTOMER).unlink(missing_ok=True)

    def test_a_same_size_edit_during_the_copy_keeps_the_original(self):
        item, real = self.item("cold"), offload.copy_tree
        item["stats"]["newest"] = float("inf")
        def copy(*args, **kw):
            real(*args, **kw)
            self.rewrite(item["path"] / "sub" / "data.txt")
        with mock.patch.object(offload, "copy_tree", side_effect=copy), self.assertRaisesRegex(offload.host.HostError, "nothing was removed"):
            offload.move_one(item, False)
        self.assertEqual((item["path"] / "sub" / "data.txt").read_bytes(), b"NEW_DATA")

    def test_a_write_through_an_open_file_during_the_swap_puts_the_original_back(self):
        for through_link in (False, True):
            item, real = self.item(f"cold{through_link}"), os.symlink
            path = item["path"]
            with open(path / "sub" / "data.txt", "r+b") as handle:
                def link(target, name, *args, **kw):
                    real(target, name, *args, **kw)
                    handle.write(b"NEW_DATA")
                    handle.flush()
                    if through_link:
                        (path / "written.txt").write_text("through the new link")
                with mock.patch.object(offload.os, "symlink", side_effect=link), self.assertRaisesRegex(offload.host.HostError, "the original was put back"):
                    offload.move_one(item, False)
            self.assertFalse(path.is_symlink())
            self.assertEqual((path / "sub" / "data.txt").read_bytes(), b"NEW_DATA")
            aside = list(self.mirror.glob(f".offload-{path.name}.superseded-*"))
            self.assertEqual([(a / "written.txt").read_text() for a in aside], ["through the new link"] if through_link else [])
            self.assertFalse(item["dest"].exists())
            self.assertEqual([p.name for p in self.real.iterdir() if p.name.startswith(".offload-")], [])

    def test_an_unchanged_folder_still_moves(self):
        item = self.item("cold")
        self.assertTrue(offload.move_one(item, False)["moved"])
        self.assertTrue(item["path"].is_symlink())
        self.assertEqual(((item["path"] / "sub" / "data.txt").read_bytes(), os.readlink(item["path"] / "link"), (item["path"] / "empty").is_dir()),
                         (b"OLD_DATA", "/nonexistent/old", True))
        self.assertEqual([p.name for p in self.real.iterdir()], ["cold"])

    def test_a_marker_anywhere_in_the_original_keeps_its_partial_copy(self):
        partial = self.put(self.mirror, ".offload-task.999999.partial/blob").parent
        deep = self.put(self.real, "task/a/b/blob").parent
        marker = mark(deep)
        self.kept(self.partials, partial, "retention:" + CUSTOMER)
        marker.unlink()
        self.assertEqual(len(self.partials()["pruned"]), 1)


class EmptiedFolder(Home):
    def test_an_emptied_read_only_folder_that_cannot_go_gets_its_mode_back(self):
        real = os.rmdir
        for rel in ("", "sub"):
            item = self.put(self.home / "caches", f"item{rel}/sub/blob").parent.parent
            folder = item / rel
            for each in (item / "sub", item):
                each.chmod(0o555)
            def rmdir(name, *args, **kw):
                if name == folder.name:
                    raise OSError(66, "Directory not empty")
                return real(name, *args, **kw)
            result = {"checks": []}
            with self.subTest(folder=rel or "."), mock.patch.object(os, "rmdir", side_effect=rmdir):
                core.reap_remove_and_verify(core.reap_fence(str(item), str(item.parent)), str(item), [], result, False)
                self.assertNotEqual(result["outcome"], "deleted")
                self.assertEqual((list(folder.iterdir()), folder.stat().st_mode & 0o777, item.stat().st_mode & 0o777), ([], 0o555, 0o555))
            item.chmod(0o755)


for _name in [n for n in dir(_OffloadMarkers) if n.startswith("test_")]:
    setattr(Swap, _name, None)


if __name__ == "__main__":
    unittest.main()
