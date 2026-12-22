"""Data that APFS clones share is counted once, like a hard link; anything that is not a pure clone counts in full."""
import ctypes
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import Home
from trimreaper import audit, core

MIB = 1 << 20


def clonefile(source: Path, target: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.clonefile(os.fsencode(source), os.fsencode(target), 0) != 0:
        raise unittest.SkipTest(f"no clones on this volume: errno {ctypes.get_errno()}")


def blocks(*paths: Path) -> int:
    return sum(p.lstat().st_blocks * 512 for p in paths)


@unittest.skipUnless(sys.platform == "darwin", "APFS clones")
class CloneAccounting(Home):
    core_disk_percent = 50

    def tree(self) -> tuple[Path, int]:
        """A target with one file cloned twice, one hard-linked, two of the same size and one clone that was written to since."""
        repo = self.clone("app-j0901")
        target = repo / "target"
        lib = self.put(target, "debug/deps/libapp.rlib", os.urandom(MIB))
        clonefile(lib, target / "debug" / "libapp.rlib")
        clonefile(lib, target / "libapp-copy.rlib")
        os.link(lib, target / "debug" / "linked.rlib")
        same = self.put(target, "debug/other.rlib", os.urandom(MIB))
        clonefile(lib, target / "changed.rlib")
        with open(target / "changed.rlib", "r+b") as handle:
            handle.write(b"changed")
        self.put(target, "CACHEDIR.TAG", b"Signature: 8a477f597d28d172789f06886806bc55\n")
        self.add_job("J-0901", repo)
        folders = [target, target / "debug", target / "debug" / "deps"]
        return target, blocks(lib, same, target / "changed.rlib", target / "CACHEDIR.TAG", *folders)

    def test_every_measure_counts_shared_data_once(self):
        target, unique = self.tree()
        sized = core.reap_metadata_size(str(target))
        self.assertEqual((sized["bytes"], sized["complete"]), (unique, True))
        scanned: dict = {}
        core.reap_protected_scan(str(target), size_out=scanned)
        self.assertEqual(scanned["bytes"], unique)
        self.assertEqual(audit._bounded_size(str(target), float("inf"))["bytes"], unique)
        self.age(target, 30)
        proof = core.reap_scratch_idle_proof(str(target))
        self.assertEqual((proof["idle"], proof["bytes"]), (True, unique), proof)

    def test_reclaimed_bytes_of_a_dry_run_and_a_real_run_match_the_unique_data(self):
        target, unique = self.tree()
        dry = self.cli("reap", "--job", "J-0901", "--dry-run")
        self.assertEqual([i["bytes"] for i in dry["items"]], [unique])
        out = self.cli("reap", "--job", "J-0901")
        self.assertEqual((out["deleted"], out["reclaimedBytes"]), (1, unique))
        self.assertFalse(target.exists())

    def test_without_clone_ids_every_file_counts_in_full(self):
        target, unique = self.tree()
        with mock.patch.object(core, "reap_clone_id", None):
            self.assertEqual(core.reap_metadata_size(str(target))["bytes"], unique + 2 * MIB)

    def test_only_files_of_an_already_seen_size_are_looked_up(self):
        folder = self.home / "sizes"
        for n in range(20):
            self.put(folder, f"f{n}", b"x" * (100_000 + n))
        with mock.patch.object(core, "reap_clone_id", side_effect=AssertionError("looked up")):
            self.assertTrue(core.reap_metadata_size(str(folder))["complete"])
            self.put(folder, "one-block-a", b"y" * 4096)
            self.put(folder, "one-block-b", b"z" * 4096)
            self.assertTrue(core.reap_metadata_size(str(folder))["complete"])

    def test_a_file_replaced_since_it_was_listed_has_no_clone_id(self):
        blob = self.put(self.home / "swap", "blob")
        self.assertIsNotNone(core.reap_clone_id(str(blob), blob.lstat().st_ino))
        self.assertIsNone(core.reap_clone_id(str(blob), blob.lstat().st_ino + 1))
        os.symlink(blob, blob.parent / "link")
        self.assertIsNone(core.reap_clone_id(str(blob.parent / "link"), blob.lstat().st_ino))


if __name__ == "__main__":
    unittest.main()
