"""Only synthetic files, a simulated deadline and an in-memory scheduler database."""
import ctypes
import json
import os
import sqlite3
import unittest
from contextlib import nullcontext
from unittest import mock

import test_dedupe_clones as fixtures
from trimreaper import clean


class PressureDedupe(fixtures.Base):
    def pair(self, folder, value=b'a'):
        return [fixtures.write(self.tmp / folder / name, value * clean.CLEAN_DEDUPE_MIN_BYTES) for name in ('a', 'b')]

    def run_pair(self, **kwargs):
        return clean.clean_dedupe_run([str(self.tmp)], False, at=self.now, **kwargs)

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(clean.os, 'uname', return_value=mock.Mock(sysname='Darwin'))
        patch.start()
        self.addCleanup(patch.stop)

    def test_exclusive_collision_does_not_clean_someone_elses_file(self):
        _, target = self.pair('job')
        old = target.with_name(target.name + clean.CLEAN_DEDUPE_TEMP)
        old.write_bytes(b'old')
        collisions = []

        def collision(_, path):
            other = target.parent / os.path.basename(path)
            collisions.append(other)
            if not other.exists():
                other.write_bytes(b'other')
            raise FileExistsError('occupied')

        inode = target.stat().st_ino
        result = self.run_pair(clone=collision)
        self.assertEqual((result['files'], target.stat().st_ino), (0, inode))
        self.assertTrue(result['errors'])
        self.assertEqual(old.read_bytes(), b'old')
        self.assertEqual(collisions[0].read_bytes(), b'other')

    def test_unavailable_native_clone_never_copies_over_a_destination(self):
        source, target = self.pair('job')
        target.write_bytes(b'existing')
        with mock.patch.object(clean, 'clean_dedupe_clonefile', return_value=False), \
                mock.patch.object(clean.subprocess, 'run') as cp:
            with self.assertRaisesRegex(OSError, 'unavailable'):
                clean.clean_dedupe_clone(str(source), str(target))
            cp.assert_not_called()
        self.assertEqual(target.read_bytes(), b'existing')

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'APFS')
    def test_temp_replaced_during_holder_check_is_not_unlinked_or_published(self):
        _, target = self.pair('job')
        inode = target.stat().st_ino
        intruder = []

        def exchange(_):
            temp, = target.parent.glob('*' + clean.CLEAN_DEDUPE_TEMP)
            temp.rename(target.parent / 'borrowed')
            temp.write_bytes(b'not our clone')
            intruder.append(temp)
            return False

        out = self.run_pair(held=exchange)
        self.assertEqual((out['files'], target.stat().st_ino), (0, inode))
        self.assertEqual(intruder[0].read_bytes(), b'not our clone')
        self.assertTrue(out['errors'])

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'APFS')
    def test_metadata_mismatch_keeps_original_and_removes_only_owned_temp(self):
        _, target = self.pair('job')
        inode = target.stat().st_ino
        libc = ctypes.CDLL(None, use_errno=True)
        self.assertEqual(libc.setxattr(os.fsencode(target), b'org.example.fixture', b'v', 1, 0, 0), 0)
        out = self.run_pair(held=lambda _: False)
        self.assertEqual((out['files'], target.stat().st_ino), (0, inode))
        self.assertEqual(out['metadataKept'], 1)
        plan = clean.clean_dedupe_run([str(self.tmp)], True, at=self.now)
        self.assertEqual((plan['files'], plan['metadataKept']), (0, 1))
        self.assertEqual(list(target.parent.glob('*' + clean.CLEAN_DEDUPE_TEMP)), [])

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'APFS')
    def test_expiry_during_final_check_cannot_publish_even_a_verified_clone(self):
        _, target = self.pair('job')
        inode = target.stat().st_ino
        clock = [0]

        def held(_):
            clock[0] = 2
            return False

        with mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]):
            out = self.run_pair(held=held, deadline=1)
        self.assertEqual(out['incomplete'], 'dedupe-time-limit')
        self.assertEqual((out['files'], target.stat().st_ino), (0, inode))
        self.assertEqual(list(target.parent.glob('*' + clean.CLEAN_DEDUPE_TEMP)), [])

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'APFS')
    def test_real_native_collision_and_unavailable_clone_preserve_other_file(self):
        source, target = self.pair('job')
        inode = target.stat().st_ino
        with self.assertRaises(FileExistsError):
            clean.clean_dedupe_clone(str(source), str(target))
        with mock.patch.object(clean, 'clean_dedupe_clonefile', return_value=False), \
                mock.patch.object(clean.subprocess, 'run') as cp:
            out = self.run_pair()
            self.assertIn('unavailable', out['errors'][0]['error'])
            cp.assert_not_called()
        self.assertEqual(target.stat().st_ino, inode)
        self.assertFalse(list(target.parent.glob('*' + clean.CLEAN_DEDUPE_TEMP)))

    def test_hash_cutoff_stops_before_a_new_clone_and_advances_cursor(self):
        self.pair('one')
        later = self.pair('two')
        cursor, clock = [], [0]
        real = clean.clean_dedupe_hash

        def hash_then_expire(path):
            clock[0] += 1
            return real(path)

        with mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(clean, 'clean_dedupe_hash', side_effect=hash_then_expire), \
                mock.patch.object(clean, 'clean_dedupe_clone') as clone:
            out = self.run_pair(deadline=1, cursor=cursor)
            self.assertEqual(out['incomplete'], 'dedupe-time-limit')
            clone.assert_not_called()
        self.assertEqual([path for path, _ in clean.clean_dedupe_walk([str(self.tmp)], self.now, cursor=cursor)],
                         list(map(str, later)))

    def discovery_passes(self, bases, slow, seconds=46):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript('CREATE TABLE jobs(id TEXT,status TEXT); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);')
        clock, visited, handed = [0], [], []
        scan = os.scandir
        open_dir = os.open
        pinned = {}

        def remember(folder, *args, **kwargs):
            fd = open_dir(folder, *args, **kwargs)
            pinned[fd] = str(folder)
            return fd

        def delayed(folder):
            path = pinned.get(folder, str(folder))
            visited.append(path)
            if path == str(slow):
                clock[0] += seconds
            return scan(folder)

        def process(roots, *args, **kwargs):
            handed.extend(roots)
            return {'errors': [], 'files': 0, 'bytes': 0}

        def run(dry=False, dedicated=False):
            clock[0] = 0
            visited.clear()
            handed.clear()
            chosen = {clean.CLEAN_DEDUPE_NAME} if dedicated else {clean.CLEAN_DEDUPE_NAME, 'npm'}
            with mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
                 mock.patch.object(clean.os, 'open', side_effect=remember), \
                 mock.patch.object(clean.os, 'scandir', side_effect=delayed), \
                 mock.patch.object(clean, 'db', side_effect=lambda: nullcontext(db)), \
                 mock.patch.object(clean, 'reap_clone_bases', return_value=[(b, None) for b in bases]), \
                 mock.patch.object(clean, 'reap_cache_root', return_value=self.tmp / 'missing'), \
                 mock.patch.object(clean, 'reap_agent_scratch_root', return_value=None), \
                 mock.patch.object(clean, 'reap_home', return_value=self.tmp), \
                 mock.patch.object(clean, 'clean_dedupe_coord_roots', return_value=[]), \
                 mock.patch.object(clean, 'clean_dedupe_run', side_effect=process), \
                 mock.patch.object(clean, 'clean_free', return_value=0), \
                 mock.patch.object(clean, 'reap_cleanup_owner', side_effect=lambda _: nullcontext()) as owner:
                out = clean.clean_dedupe(chosen, dry, {'coordinatorRoots': []})
                if dry or clock[0] >= clean.CLEAN_DEDUPE_PASS_SECONDS:
                    owner.assert_not_called()
                return out
        return run, db, visited, handed

    def test_mixed_discovery_reaches_later_base_without_extending_deadline(self):
        early, late = self.tmp / 'early', self.tmp / 'late'
        (early / 'other').mkdir(parents=True)
        dep = late / 'node_modules'
        dep.mkdir(parents=True)
        run, db, visited, handed = self.discovery_passes([early, late], early)
        first = run()
        self.assertEqual(first.get('incomplete'), 'dedupe-discovery-limit')
        self.assertTrue(first['errors'][0]['error'].startswith('discovery-incomplete:'))
        self.assertNotIn(str(late), visited)
        saved = db.execute('SELECT value FROM meta').fetchall()
        run(dry=True)
        run(dedicated=True)
        self.assertIn(str(dep), handed)
        self.assertEqual(db.execute('SELECT value FROM meta').fetchall(), saved)
        run()
        self.assertIn(str(dep), handed)
        self.assertNotIn(str(early), visited)
        self.assertTrue(saved)
        self.assertTrue(all(type(i) is int for i in json.loads(saved[0][0])))
        self.assertIsNone(db.execute('SELECT value FROM meta').fetchone())
        self.assertEqual(run()['incomplete'], 'dedupe-discovery-limit')  # wraps to the first base

    def test_discovery_resumes_inside_one_base_and_rechecks_boundaries(self):
        base = self.tmp / 'dev'
        for name in ('a', 'b', 'c'):
            (base / name / 'node_modules').mkdir(parents=True)
        with os.scandir(base) as entries:
            first, middle, last = [base / e.name for e in entries]
        run, db, visited, handed = self.discovery_passes([base], first)
        self.assertEqual(run()['incomplete'], 'dedupe-discovery-limit')
        outside = self.tmp / 'outside'
        middle.rename(outside)
        middle.symlink_to(outside, target_is_directory=True)
        (base / 'fixtures' / 'node_modules').mkdir(parents=True)
        (base / 'foreign' / 'node_modules').mkdir(parents=True)
        local = clean.clean_local_root
        with mock.patch.object(clean, 'clean_local_root', side_effect=lambda p: 'foreign' not in str(p) and local(p)):
            run()
        self.assertIn(str(last / 'node_modules'), handed)
        self.assertNotIn(str(first), visited)
        for denied in (middle, outside, base / 'fixtures', base / 'foreign'):
            self.assertNotIn(str(denied), visited)
            self.assertNotIn(str(denied / 'node_modules'), handed)

    def test_overdue_last_directory_reports_cutoff_and_advances_before_owner(self):
        early, late = self.tmp / 'empty', self.tmp / 'late'
        early.mkdir()
        (late / '.pnpm-store').mkdir(parents=True)
        run, db, visited, handed = self.discovery_passes([early, late], early, seconds=91)
        out = run()
        self.assertEqual(out.get('incomplete'), 'dedupe-time-limit')
        self.assertTrue(out['errors'])
        self.assertNotIn(str(late), visited)
        run()
        self.assertIn(str(late / '.pnpm-store'), handed)

    def test_empty_final_directory_overrun_reaches_the_outer_pass_errors(self):
        base = self.tmp / 'empty'
        base.mkdir()
        run, db, visited, handed = self.discovery_passes([base], base)
        partial = run(dry=True)
        self.assertEqual(partial['incomplete'], 'dedupe-discovery-limit')
        self.assertIsNone(db.execute('SELECT value FROM meta').fetchone())
        with mock.patch.object(clean, 'clean_dedupe', return_value=partial), \
             mock.patch.object(clean, 'clean_plan', return_value=[]), \
             mock.patch.object(clean, 'clean_disk', return_value={'usedBytes': 83, 'freeBytes': 17}):
            receipt = clean.clean_pass(True, only=[clean.CLEAN_DEDUPE_NAME], report=False, policy={}, escalate=False)
        self.assertEqual(receipt['incomplete'], partial['incomplete'])
        self.assertIn(partial['errors'][0], receipt['errors'])
        self.assertTrue(clean.clean_pass_incomplete(receipt))

    def test_invalid_discovery_hint_is_not_a_path_or_permission(self):
        late = self.tmp / 'late'
        (late / 'node_modules').mkdir(parents=True)
        run, db, visited, handed = self.discovery_passes([late], None)
        for raw in ('[true]', '[-1]', '[1,2,3,4,5,6,7]', '["/untrusted"]', '0' * 200):
            db.execute('INSERT INTO meta VALUES(?,?)', (clean.CLEAN_DEDUPE_DEP_CURSOR, raw))
            self.assertEqual(run()['errors'][0]['error'], 'invalid-discovery-cursor')
            self.assertEqual(visited, [str(late)])
            self.assertEqual(handed, [str(late / 'node_modules')])
            self.assertIsNone(db.execute('SELECT value FROM meta').fetchone())

    def test_discovery_expiry_propagates_without_new_owner_or_clone(self):
        clock = [0]
        with mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(clean, 'db', return_value=nullcontext(None)), \
             mock.patch.object(clean, 'rows', return_value=[]), \
             mock.patch.object(clean, 'reap_cache_root', return_value=self.tmp), \
             mock.patch.object(clean, 'reap_agent_scratch_root', return_value=None), \
             mock.patch.object(clean, 'clean_dedupe_roots', side_effect=lambda *a, **k: clock.__setitem__(0, 100) or []), \
             mock.patch.object(clean, 'clean_dedupe_coord_roots', return_value=[]) as coord, \
             mock.patch.object(clean, 'clean_dedupe_dep_roots', return_value=[]), \
             mock.patch.object(clean, 'clean_free', return_value=0), \
             mock.patch.object(clean, 'reap_cleanup_owner') as owner:
            out = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {})
        self.assertEqual(out.get('incomplete'), 'dedupe-time-limit')
        coord.assert_not_called()
        owner.assert_not_called()

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'APFS')
    def test_mixed_pass_streams_then_resumes_a_later_subtree_without_reusing_proofs(self):
        first = self.pair('first')
        later = self.pair('later', b'z')
        before = [p.stat().st_ino for p in (first[1], later[1])]
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript('CREATE TABLE jobs(id TEXT,status TEXT); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);')
        clock, visited = [0], []
        real = clean.clean_dedupe_candidate

        def candidate(path, _):
            visited.append(path)
            if len(visited) == 3:
                clock[0] += 100
            return real(path, self.now)

        with mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(clean, 'db', side_effect=lambda: nullcontext(conn)), \
             mock.patch.object(clean, 'reap_cache_root', return_value=self.tmp / 'missing'), \
             mock.patch.object(clean, 'reap_agent_scratch_root', return_value=self.tmp), \
             mock.patch.object(clean, 'clean_dedupe_candidate', side_effect=candidate), \
             mock.patch.object(clean, 'clean_dedupe_coord_roots', return_value=[]), \
             mock.patch.object(clean, 'clean_dedupe_dep_roots', return_value=[]), \
             mock.patch.object(clean, 'clean_dedupe_held', return_value=False), \
             mock.patch.object(clean, 'clean_free', return_value=0), \
             mock.patch.object(clean, 'reap_cleanup_owner', side_effect=lambda _: nullcontext()):
            def mixed():
                return clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {'coordinatorRoots': []})
            out = mixed()
            self.assertEqual(out.get('incomplete'), 'dedupe-time-limit')
            self.assertEqual(out['files'], 1, out)
            self.assertNotEqual(before[0], first[1].stat().st_ino)
            self.assertEqual(before[1], later[1].stat().st_ino)
            saved, = conn.execute('SELECT value FROM meta').fetchone()
            self.assertNotIn(str(self.tmp), saved)
            out = mixed()
            self.assertNotIn('incomplete', out)
            self.assertEqual(out['files'], 1, out)
            self.assertNotEqual(before[1], later[1].stat().st_ino)
            self.assertEqual(visited[3:], list(map(str, later)))
            self.assertIsNone(conn.execute('SELECT value FROM meta').fetchone())

    def test_joint_discovery_and_file_expiry_finishes_early_tail_then_visits_late_files(self):
        # Cover both AID's 100-file (0.5s/hash) and 4-file (45s/hash) joint-expiry variants.
        for label, count, hash_cost, expect_passes in (
            ('hundred-half-second', 100, 0.5, 3),
            ('four-fortyfive-second', 4, 45.0, 4),
        ):
            with self.subTest(variant=label):
                root = self.tmp / label
                early, late = root / 'early', root / 'late'
                early_nm = early / 'node_modules'
                slow = early / 'slow'
                late_nm = late / 'node_modules'
                for d in (early_nm, slow, late_nm):
                    d.mkdir(parents=True)
                for i in range(count):
                    fixtures.write(early_nm / f'f{i:03d}.js', f'{i:06d}'.encode() + b'A' * 20_000)
                for name in ('x.js', 'y.js'):
                    fixtures.write(late_nm / name, b'Z' * 20_000)

                conn = sqlite3.connect(':memory:')
                self.addCleanup(conn.close)
                conn.row_factory = sqlite3.Row
                conn.executescript('CREATE TABLE jobs(id TEXT,status TEXT); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);')

                clock = [0.0]
                seen_candidates, seen_private = [], []
                real_open = os.open
                real_scandir = os.scandir
                real_hash = clean.clean_dedupe_hash
                real_cand = clean.clean_dedupe_candidate
                slow_str, early_str = str(slow), str(early)
                slow_fds = set()

                def wrapped_open(path, flags, *a, **kw):
                    fd = real_open(path, flags, *a, **kw)
                    if str(path) == slow_str:
                        slow_fds.add(fd)
                    return fd

                def wrapped_scandir(path):
                    if isinstance(path, int) and path in slow_fds:
                        slow_fds.discard(path)
                        clock[0] += 46.0
                        return real_scandir(path)
                    if isinstance(path, int):
                        entries = list(real_scandir(path))
                        names = {e.name for e in entries}
                        if {'node_modules', 'slow'} <= names:
                            entries.sort(key=lambda e: (0 if e.name == 'node_modules' else 1, e.name))
                            class _Ctx:
                                def __enter__(self): return iter(entries)
                                def __exit__(self, *a): return False
                            return _Ctx()
                    return real_scandir(path)

                def wrapped_cand(path, at):
                    seen_candidates.append(os.path.basename(path))
                    return real_cand(path, self.now)

                def wrapped_hash(path):
                    if str(path).startswith(early_str):
                        clock[0] += hash_cost
                    return real_hash(path)

                def wrapped_private(path):
                    seen_private.append(os.path.basename(path))
                    return 0  # stop before APFS clone

                def meta_map():
                    return {r['key']: json.loads(r['value']) for r in conn.execute('SELECT key, value FROM meta')}

                with mock.patch.object(clean.os, 'uname', return_value=mock.Mock(sysname='Darwin')), \
                     mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
                     mock.patch.object(clean, 'db', side_effect=lambda: nullcontext(conn)), \
                     mock.patch.object(clean, 'reap_cache_root', return_value=root / 'missing'), \
                     mock.patch.object(clean, 'reap_agent_scratch_root', return_value=None), \
                     mock.patch.object(clean, 'clean_dedupe_coord_roots', return_value=[]), \
                     mock.patch.object(clean, 'reap_clone_bases', return_value=[(early, 'early'), (late, 'late')]), \
                     mock.patch.object(clean, 'clean_home_device', return_value=early.stat().st_dev), \
                     mock.patch.object(clean, 'clean_local_root', return_value=True), \
                     mock.patch.object(clean, 'clean_free', return_value=0), \
                     mock.patch.object(clean, 'reap_cleanup_owner', side_effect=lambda _: nullcontext()), \
                     mock.patch.object(os, 'open', side_effect=wrapped_open), \
                     mock.patch.object(os, 'scandir', side_effect=wrapped_scandir), \
                     mock.patch.object(clean, 'clean_dedupe_candidate', side_effect=wrapped_cand), \
                     mock.patch.object(clean, 'clean_dedupe_hash', side_effect=wrapped_hash), \
                     mock.patch.object(clean, 'clean_dedupe_private_bytes', side_effect=wrapped_private):
                    all_seen = []
                    outcomes = []
                    for _ in range(expect_passes):
                        clock[0] = 0.0
                        seen_candidates.clear()
                        seen_private.clear()
                        out = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {'coordinatorRoots': []})
                        all_seen.append(list(seen_candidates))
                        outcomes.append((out.get('incomplete'), clean.clean_pass_incomplete({'dedupe': out}), meta_map(), list(seen_private)))

                    # Every pre-final pass stays incomplete (never grants a quiet period); final pass completes on /late.
                    for inc, is_inc, _, _ in outcomes[:-1]:
                        self.assertIsNotNone(inc)
                        self.assertTrue(is_inc)
                    self.assertEqual(outcomes[-2][0], 'dedupe-discovery-limit')
                    self.assertNotIn(clean.CLEAN_DEDUPE_CURSOR, outcomes[-2][2])
                    self.assertEqual(outcomes[-2][2].get(clean.CLEAN_DEDUPE_DEP_CURSOR), [0, 2])
                    self.assertIsNone(outcomes[-1][0])
                    self.assertFalse(outcomes[-1][1])
                    self.assertEqual(outcomes[-1][2], {})
                    self.assertEqual(all_seen[-1], ['x.js', 'y.js'])
                    self.assertEqual(outcomes[-1][3], ['y.js'])
                    early_visited = [n for batch in all_seen[:-1] for n in batch]
                    self.assertEqual(early_visited, [f'f{i:03d}.js' for i in range(count)])

    def test_resumed_discovery_with_file_expiry_preserves_discovery_slice_and_owner_refusal(self):
        early, late = self.tmp / 'early', self.tmp / 'late'
        (early / 'node_modules').mkdir(parents=True)
        late_nm = late / 'node_modules'
        late_nm.mkdir(parents=True)
        for name in ('e0.js', 'e1.js'):
            fixtures.write(early / 'node_modules' / name, b'E' * 20_000)
        for i in range(4):
            fixtures.write(late_nm / f'l{i}.js', bytes([70 + i]) * 20_000)

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript('CREATE TABLE jobs(id TEXT,status TEXT); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);')
        conn.execute('INSERT INTO meta VALUES(?, ?)', (clean.CLEAN_DEDUPE_DEP_CURSOR, '[1]'))

        clock, seen, hash_cost = [0.0], [], [95.0]
        real_hash = clean.clean_dedupe_hash
        real_cand = clean.clean_dedupe_candidate

        def wrapped_cand(path, at):
            seen.append(os.path.basename(path))
            return real_cand(path, self.now)

        def wrapped_hash(path):
            clock[0] += hash_cost[0]
            return real_hash(path)

        with mock.patch.object(clean.os, 'uname', return_value=mock.Mock(sysname='Darwin')), \
             mock.patch.object(clean.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(clean, 'db', side_effect=lambda: nullcontext(conn)), \
             mock.patch.object(clean, 'reap_cache_root', return_value=self.tmp / 'missing'), \
             mock.patch.object(clean, 'reap_agent_scratch_root', return_value=None), \
             mock.patch.object(clean, 'clean_dedupe_coord_roots', return_value=[]), \
             mock.patch.object(clean, 'reap_clone_bases', return_value=[(early, 'early'), (late, 'late')]), \
             mock.patch.object(clean, 'clean_home_device', return_value=early.stat().st_dev), \
             mock.patch.object(clean, 'clean_local_root', return_value=True), \
             mock.patch.object(clean, 'clean_free', return_value=0), \
             mock.patch.object(clean, 'clean_dedupe_candidate', side_effect=wrapped_cand), \
             mock.patch.object(clean, 'clean_dedupe_hash', side_effect=wrapped_hash):
            # Owner refused must NOT clear [1]
            with mock.patch.object(clean, 'reap_cleanup_owner', side_effect=clean.ReapRefused('busy')):
                refused = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {'coordinatorRoots': []})
            self.assertEqual(refused.get('skipped'), 'busy')
            self.assertEqual(conn.execute('SELECT value FROM meta WHERE key=?', (clean.CLEAN_DEDUPE_DEP_CURSOR,)).fetchone()[0], '[1]')

            # Resumed slice [1] hits file deadline -> keeps [1] while saving [0, 2]
            with mock.patch.object(clean, 'reap_cleanup_owner', side_effect=lambda _: nullcontext()):
                p1 = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {'coordinatorRoots': []})
                self.assertEqual(p1.get('incomplete'), 'dedupe-time-limit')
                self.assertEqual(seen, ['l0.js', 'l1.js'])
                rows_map = {r['key']: json.loads(r['value']) for r in conn.execute('SELECT key, value FROM meta')}
                self.assertEqual(rows_map, {clean.CLEAN_DEDUPE_DEP_CURSOR: [1], clean.CLEAN_DEDUPE_CURSOR: [0, 2]})

                # Next pass resumes /late at [0, 2] (never /early!) and clears both cursors.
                clock[0] = 0.0
                hash_cost[0] = 5.0
                seen.clear()
                p2 = clean.clean_dedupe({clean.CLEAN_DEDUPE_NAME, 'npm'}, False, {'coordinatorRoots': []})
                self.assertNotIn('incomplete', p2)
                self.assertEqual(seen, ['l2.js', 'l3.js'])
                self.assertEqual(conn.execute('SELECT key, value FROM meta').fetchall(), [])
