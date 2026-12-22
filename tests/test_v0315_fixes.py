"""0.31.5: a pass on a busy Mac exited 3 for four compiler files that had ended between the listing of the temp folder and the look at them."""
from __future__ import annotations

import errno
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import clean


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
            self.assertEqual(clean.clean_scan(str(self.tmp), "agent-leftovers", errors), [])
        self.assertEqual([e["error"] for e in errors], ["unreadable:PermissionError:EACCES"] * 2)


if __name__ == "__main__":
    unittest.main()
