"""The test fixtures never reach this machine's own folders: a throwaway home clears every location variable the source reads, so a
suite run from a shell that sets `XDG_DATA_HOME` (or another one) cannot plan, let alone remove, anything outside the test's folder."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import DAY, LOCATION_VARIABLES, Home

from trimreaper import clean

SRC = Path(__file__).resolve().parents[1] / "src" / "trimreaper"
# Read by the source, and not a place the clean pass could remove from: set by the fixture itself, patched by it, or no path at all.
NOT_LOCATIONS = {"TRIMREAPER_HOME", "TRIMREAPER_CONFIG", "TMPDIR", "PATH", "TRIMREAPER_ACTOR", "TRIMREAPER_UPDATE_API", "CI",
                 "TRIMREAPER_NO_UPDATE_CHECK", "NO_COLOR"}


class Isolation(unittest.TestCase):
    def test_every_variable_the_source_reads_is_cleared_or_not_a_location(self):
        read = set()
        for path in SRC.glob("*.py"):
            read |= set(re.findall(r"""environ(?:\.get\(|\.pop\(|\[)\s*["']([A-Z][A-Z0-9_]*)["']""", path.read_text(encoding="utf-8")))
            read |= set(re.findall(r"""getenv\(\s*["']([A-Z][A-Z0-9_]*)["']""", path.read_text(encoding="utf-8")))
        self.assertIn("XDG_DATA_HOME", read)   # the pattern still finds what it is for
        self.assertEqual(sorted(read - set(LOCATION_VARIABLES) - NOT_LOCATIONS), [])

    def test_a_data_home_outside_the_fixture_is_never_planned(self):
        outside = Path(os.path.realpath(tempfile.mkdtemp(prefix="trimreaper-outside-")))   # stands in for this machine's own folders
        self.addCleanup(shutil.rmtree, outside, True)
        canary = outside / "zzz-canary-tool" / "releases"
        for n in range(6):
            (canary / f"1.0.{n}" / "package").mkdir(parents=True)
        old = time.time() - 30 * DAY
        for current, dirs, files in os.walk(outside):
            os.utime(current, (old, old))
        seen, leaked = [], []

        class Probe(Home):
            def test_probe(self):
                leaked.extend(name for name in LOCATION_VARIABLES if name in os.environ)
                for dry in (True, False):
                    out = self.cli("clean", *(["--dry-run"] if dry else []), "--no-report", "--no-escalate", "--only", "cli-releases")
                    seen.extend(i.get("path") for i in out["items"])
                seen.extend(releases for _, releases in clean.clean_release_homes([]))

        with mock.patch.dict(os.environ, {name: str(outside) for name in LOCATION_VARIABLES}):
            result = unittest.TestResult()
            Probe("test_probe").run(result)
            self.assertEqual(os.environ["XDG_DATA_HOME"], str(outside))   # restored for whoever runs next
        self.assertEqual(result.failures + result.errors, [])
        self.assertEqual([p for p in seen if str(outside) in str(p)], [])
        self.assertEqual(leaked, [])
        self.assertEqual(sorted(p.name for p in canary.iterdir()), [f"1.0.{n}" for n in range(6)])


if __name__ == "__main__":
    unittest.main()
