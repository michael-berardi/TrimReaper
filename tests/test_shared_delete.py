"""Different embedded hosts share deletion authority, not journal activity."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from trimreaper import core


class SharedDeletion(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        env = patch.dict(os.environ, {'HOME': str(self.home), 'TRIMREAPER_HOME': str(self.home),
                                      'TRIMREAPER_CONFIG': str(self.home / 'config.json')})
        env.start()
        self.addCleanup(env.stop)
        self.other = ('.independent', 'cleanup')
        with core.reap_cleanup_owner('seed'):
            pass
        with patch.object(core, 'REAP_OWNER_DIRS', self.other), core.reap_cleanup_owner('seed'):
            pass

    def child(self, other=False, inspect=False):
        program = f'''from trimreaper import core
if {other!r}: core.REAP_OWNER_DIRS = {self.other!r}
try:
    with core.reap_cleanup_owner('inspect' if {inspect!r} else 'clean', inspect={inspect!r}, wait=0.08):
        print('admitted')
except core.ReapRefused as exc:
    print(str(exc).split(':')[0])'''
        return subprocess.check_output([sys.executable, '-B', '-c', program], text=True, timeout=10).strip()

    def test_standalone_first(self):
        journal = self.home.joinpath(*self.other, 'disk-cleanup.lock')
        before = journal.read_bytes()
        with core.reap_cleanup_owner('clean') as outer:
            with core.reap_cleanup_owner('item') as inner:
                self.assertIs(inner, outer)
            self.assertEqual(self.child(True, True), 'admitted')
            self.assertEqual(self.child(True), 'cleanup-owner-busy')
            self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(self.child(True), 'admitted')

    def test_host_first(self):
        with patch.object(core, 'REAP_OWNER_DIRS', self.other), core.reap_cleanup_owner('agent-scratch'):
            self.assertEqual(self.child(inspect=True), 'admitted')
            self.assertEqual(self.child(), 'cleanup-owner-busy')
        self.assertEqual(self.child(), 'admitted')

    def test_local_inspection_does_not_take_shared_gate(self):
        with patch.object(core, 'REAP_OWNER_DIRS', self.other), core.reap_cleanup_owner('inspect', inspect=True):
            self.assertEqual(self.child(), 'admitted')

    def test_unsafe_shared_file_refused(self):
        lock = self.home / '.local/state/trimreaper/cleanup/deletion.lock'
        lock.touch(exist_ok=True)
        lock.chmod(0o644)
        self.assertEqual(self.child(True), 'cleanup-owner-unavailable')
        self.assertEqual(self.child(True, True), 'admitted')

    def test_different_home(self):
        second = self.home / 'second'
        second.mkdir()
        with core.reap_cleanup_owner('clean'), patch.dict(os.environ, {'TRIMREAPER_HOME': str(second)}):
            self.assertEqual(self.child(True), 'admitted')
