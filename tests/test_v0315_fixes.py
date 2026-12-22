"""0.31.5: a pass on a busy Mac exited 3 for four compiler files that had ended between the listing of the temp folder and the look at them."""
from __future__ import annotations

import errno
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from test_v0314_fixes import HOUR, fake_ps, ps
from trimreaper import clean


class NpxBehindAWrapper(unittest.TestCase):
    def test_an_npx_behind_a_wrapper_that_stays_is_judged_by_its_own_program(self):
        shows, hides = "node /h/.npm/_npx/ab12/node_modules/.bin/server", "some-server"
        for wrapper in ("/a/.volta/bin/npx -y server", "npx server", "caffeinate -i npx server", "/usr/bin/caffeinate -dims -t 90 /a/bin/npx server",
                        "timeout 90m npx server"):
            wrapped = ((10, 1, 5 * HOUR, wrapper), (11, 10, 5 * HOUR, "npm exec server"))
            with self.subTest(wrapper=wrapper):
                with mock.patch.object(clean, "clean_run", fake_ps([ps(*wrapped, (12, 11, 5 * HOUR, shows))])):
                    clean.clean_npm_gate("npx")
                # the npx inside hides its program, is still fetching, or the wrapper runs something of its own beside it: everything stays
                for rows, why in ((ps(*wrapped, (12, 11, 5 * HOUR, hides)), "npx-program-unknown:pid 11"),
                                  (ps(wrapped[0], (11, 10, 60, "npm exec server"), (12, 11, 50, shows)), "npx-may-be-fetching:pid 11"),
                                  (ps(*wrapped, (12, 11, 5 * HOUR, shows), (13, 10, 5 * HOUR, hides)), "npx-program-unknown:pid 10")):
                    with mock.patch.object(clean, "clean_run", fake_ps([rows])), self.assertRaisesRegex(clean.ReapRefused, why):
                        clean.clean_npm_gate("npx")

    def test_an_npx_that_became_another_or_a_program_that_names_npx_is_no_wrapper(self):
        """What the review of this rule found: each of these let the folder of a running program go."""
        shows = "node /h/.npm/_npx/cd34/node_modules/.bin/pkgb"
        trees = {
            "a program with npx among its arguments": ps((10, 1, 5 * HOUR, "npm exec pkga npx pkgb"), (11, 10, 5 * HOUR, "pkga npx pkgb"),
                                                         (12, 11, 5 * HOUR, "npm exec pkgb"), (13, 12, 5 * HOUR, shows)),
            "that program without its npx": ps((11, 1, 5 * HOUR, "pkga npx pkgb"), (12, 11, 5 * HOUR, "npm exec pkgb"), (13, 12, 5 * HOUR, shows)),
            "exec npx, and a hidden worker left behind": ps((10, 1, 5 * HOUR, "npm exec pkga"), (11, 10, 5 * HOUR, "npm exec pkgb"),
                                                           (12, 11, 5 * HOUR, "worker"), (13, 11, 5 * HOUR, shows)),
            "npm x, the same under another name": ps((10, 1, 5 * HOUR, "npm x pkga"), (11, 10, 5 * HOUR, "npm exec pkgb"),
                                                     (12, 11, 5 * HOUR, "worker"), (13, 11, 5 * HOUR, shows)),
            "npx as a script of node": ps((10, 1, 5 * HOUR, "node /l/npm/bin/npx-cli.js pkga"), (11, 10, 5 * HOUR, "npm exec pkgb"),
                                          (12, 11, 5 * HOUR, shows)),
            "a child that only looks like npx": ps((10, 1, 5 * HOUR, "caffeinate -i npx pkga"), (11, 10, 5 * HOUR, "pkga npx pkgb")),
            **{f"a shell, which may have run another npx before: {shell}": ps((10, 1, 5 * HOUR, shell), (11, 10, 5 * HOUR, "npm exec pkgb"),
                                                                              (12, 11, 5 * HOUR, shows))
               for shell in ("sh -c npx pkga && npx pkgb", "/bin/zsh -c npx pkga; (worker & exec npx pkgb)", "bash /h/bin/npx pkgb", "sh npx.sh",
                             "nohup bash -c npx pkgb", "sudo sh -c npx pkgb", "-zsh -c npx pkga; npx pkgb", "-sh -c npx pkgb", "/a=b/sh -c npx pkgb",
                             "/usr/bin/time -o /h/npx /bin/sh -c npx pkgb", "time npx pkgb", "sudo -u npx sh -c npx pkgb", "sudo -s npx pkgb", "env A=1 npx pkgb",
                             "timeout -s npx 9 sh -c npx pkgb", "caffeinate -w 12 npx pkgb", "caffeinate -i sh -c npx pkgb", "./npx pkgb", "npx.sh pkgb", "caffeinate -i nice npx pkgb")},
        }
        for name, rows in trees.items():
            with self.subTest(name), mock.patch.object(clean, "clean_run", fake_ps([rows])), \
                    self.assertRaisesRegex(clean.ReapRefused, "in-use:npx-program-unknown"):
                clean.clean_npm_gate("npx")


class GoneBetweenListingAndLook(Home):
    def setUp(self):
        super().setUp()
        self.tmp = Path(os.path.realpath(self.home)) / "tmp"
        self.tmp.mkdir()
        self.put(self.tmp, "old.log", b"x" * 4096)
        self.age(self.tmp / "old.log", 30)

    def plan(self, act) -> tuple[list, list]:
        """The temp folder's plan, with `act` done right after each listing of it."""
        real = os.scandir

        def scandir(path="."):
            listed = real(path)
            if str(path) != str(self.tmp):
                return listed
            with listed:
                entries = list(listed)
            act()
            return mock.MagicMock(__enter__=lambda _: iter(entries), __exit__=lambda *_: False)

        errors: list = []
        with mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(self.tmp), 24)]), \
                mock.patch.object(clean.os, "scandir", scandir):
            entries = clean.clean_extra_entries({"agent-leftovers", "temp-build-caches"}, errors)
        return entries, errors

    def test_what_is_gone_by_then_is_done_and_no_error(self):
        for name in ("program-1.o", "program-1.o.tmp"):
            self.put(self.tmp, name, b"x")
        for name in ("gauss-claude-1", "node-compile-cache", "x-publish-check.1"):
            (self.tmp / name).mkdir()

        def ended():
            for path in (self.tmp / name for name in os.listdir(self.tmp)):
                if path.name != "old.log":
                    shutil.rmtree(path) if path.is_dir() else path.unlink()

        entries, errors = self.plan(ended)
        self.assertEqual(errors, [])
        batches = [e for e in entries if e.get("kind") == "temp-file-batch"]
        self.assertEqual([[f[0] for f in e["files"]] for e in batches], [["old.log"]])   # the rest of the folder is still judged

    def test_what_is_there_and_cannot_be_read_stays_an_error(self):
        locked = mock.Mock(path=str(self.tmp / "locked"))
        locked.is_dir.side_effect = PermissionError(errno.EACCES, "synthetic")
        errors: list = []
        self.assertFalse(clean.clean_directory(locked, "agent-leftovers", errors))
        with mock.patch.object(clean.os, "scandir", side_effect=PermissionError(errno.EACCES, "synthetic")):
            self.assertEqual(clean.clean_scan(str(self.tmp), "agent-leftovers", errors, listed=True), [])
        self.assertEqual([e["error"] for e in errors], ["unreadable:PermissionError:EACCES"] * 2)

    def test_a_missing_place_a_search_starts_at_stays_an_error(self):
        """A temp folder that is a dangling link, or a volume that went away: that is a fault to name, not a file that ended."""
        for missing in (self.tmp / "gone", self.tmp / "dangling"):
            (self.tmp / "dangling").unlink(missing_ok=True)
            (self.tmp / "dangling").symlink_to(self.tmp / "nowhere")
            errors: list = []
            with mock.patch.object(clean, "clean_temp_roots", lambda hours=None: [(str(missing), 24)]):
                clean.clean_extra_entries({"agent-leftovers"}, errors)
            self.assertEqual([e["error"] for e in errors], ["missing:FileNotFoundError:ENOENT"], missing)


if __name__ == "__main__":
    unittest.main()
