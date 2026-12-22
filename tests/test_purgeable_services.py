"""The audit names who holds the purgeable space: on 2026-12-22 the Spotlight index was 44 to 67 GB of a "full" disk, and nothing said so."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from unittest import mock

from trimreaper import audit


class PurgeableServices(unittest.TestCase):
    def ask(self, returncode=0, stdout="", raises=None):
        done = mock.Mock(returncode=returncode, stdout=stdout)
        with mock.patch.object(audit.subprocess, "run", side_effect=raises, return_value=done), \
                mock.patch.object(audit.os, "uname", return_value=mock.Mock(sysname="Darwin")):
            return audit.purgeable_services("/System/Volumes/Data")

    def test_the_spotlight_index_is_named_with_what_to_do(self):
        out = self.ask(stdout=json.dumps({"com.apple.metadata.mds.cachedelete": {"1": 44 * 10 ** 9, "4": 67 * 10 ** 9}, "com.apple.tiny": {"1": 5},
                                          "com.apple.photolibraryd.cacheDelete": {"4": 10 ** 9}, "CACHE_DELETE_FREESPACE": {"1": 10 ** 12}}))
        self.assertEqual([(s["name"], s["bytes"], s["maxBytes"]) for s in out["services"]],
                         [("Spotlight index", 44 * 10 ** 9, 67 * 10 ** 9), ("Photos", 0, 10 ** 9)])
        self.assertIn("mdutil -E", out["services"][0]["note"])

    def test_a_query_that_fails_or_crashes_is_named_and_harmless(self):
        self.assertEqual(self.ask(returncode=-10), {"error": "query-failed:exit--10"})
        for text in ("no json", '{"com.apple.x": {"1": Infinity}}', '{"com.apple.x": {"1": NaN}}', '{"com.apple.x": 5}', "[]"):
            self.assertEqual(self.ask(stdout=text), {"error": "query-unreadable"}, text)
        self.assertEqual(self.ask(raises=subprocess.TimeoutExpired("x", 1)), {"error": f"timeout-{audit.PURGEABLE_SECONDS}s"})

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_the_query_itself_runs_on_this_mac(self):
        self.assertIn("services", audit.purgeable_services("/System/Volumes/Data"))


if __name__ == "__main__":
    unittest.main()
