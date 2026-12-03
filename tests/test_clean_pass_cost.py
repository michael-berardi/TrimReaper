"""One clean pass must not repeat work whose answer cannot have changed (2026-12-02: a 10-minute pass re-asked Git about the same
configs ~1,900 times, re-scanned every unfinished job per blocker check and started one status command per overflow job)."""
import os
import tempfile
import unittest
from unittest import mock

import trimreaper.clean as clean
import trimreaper.core as core


class ConfigKeysAreRememberedByExactText(unittest.TestCase):
    def setUp(self):
        core._REAP_CONFIG_KEYS.clear()
        self.addCleanup(core._REAP_CONFIG_KEYS.clear)

    def test_same_text_asks_git_once_changed_text_asks_again(self):
        calls = []
        def keys(path):
            calls.append(path)
            return ["core.bare"] if "bare" in open(path).read() else ["core.filemode"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(core, "reap_config_keys", keys):
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            for p in (a, b):
                with open(p, "w") as f:
                    f.write("[core]\n\tfilemode = true\n")
            text = open(a).read()
            core.reap_config_gate(a, text)
            core.reap_config_gate(b, text)            # a sibling worktree sharing the same bytes
            self.assertEqual(len(calls), 1)
            with open(a, "w") as f:
                f.write("[core]\n\tbare = false\n")
            with open(a) as f:
                core.reap_config_gate(a, f.read())  # changed bytes: Git is asked again
            self.assertEqual(len(calls), 2)

    def test_an_unsafe_key_is_still_refused_every_time(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(core, "reap_config_keys", lambda p: ["include.path"]):
            p = os.path.join(tmp, "config")
            with open(p, "w") as f:
                f.write("[include]\n\tpath = x\n")
            for _ in range(2):
                with self.assertRaises(core.ReapRefused):
                    core.reap_config_gate(p, open(p).read())

    def test_a_git_refusal_is_not_remembered(self):
        calls = []
        def refuse(path):
            calls.append(path)
            raise core.ReapRefused("git-error:unsafe-metadata:config-unparsable")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(core, "reap_config_keys", refuse):
            p = os.path.join(tmp, "config")
            with open(p, "w") as f:
                f.write("[core]\n")
            for _ in range(2):
                with self.assertRaises(core.ReapRefused):
                    core.reap_config_gate(p, open(p).read())
            self.assertEqual(len(calls), 2)


class OverflowJobsUseTheBatchList(unittest.TestCase):
    def test_overflow_entries_carry_the_list_command_and_gates_pass_it(self):
        seen = []
        def status(command, job, fresh, list_command=None):
            seen.append((job, fresh, list_command))
            return ("done", 1.0, None)
        entry = {"path": "/x", "jobs": ["J-1"], "command": ["coord", "job"], "listCommand": ["coord", "list"], "regen": "node_modules"}
        with mock.patch.object(clean, "reap_overflow_home", lambda: "/"), \
                mock.patch.object(clean, "reap_inside", lambda a, b: True), mock.patch.object(clean, "reap_canon", lambda p: p), \
                mock.patch.object(clean, "clean_overflow_home_side", lambda p, o: (None, False)), \
                mock.patch.object(clean, "clean_coord_status", status), \
                mock.patch.object(clean, "clean_repo_above", lambda p, o: (None, False)), \
                mock.patch.object(clean, "clean_regen_gates", lambda *a, **k: None), \
                mock.patch.object(clean, "clean_stale_tree", lambda *a, **k: None):
            clean.clean_overflow_gates(entry, table={})     # planning: the batch list
            clean.clean_overflow_gates(entry, table=None)   # pre-removal: fresh per-job check
        self.assertEqual(seen, [("J-1", False, ["coord", "list"]), ("J-1", True, ["coord", "list"])])


class BlockerChecksShareOneSnapshotPerConnection(unittest.TestCase):
    def test_authority_and_job_sweep_open_the_blocker_scope(self):
        import inspect
        self.assertIn("reap_blocker_scope(conn)", inspect.getsource(core.reap_authority))
        self.assertIn("reap_blocker_scope(conn, blockers)", inspect.getsource(clean.clean_job_sweep))
        self.assertEqual(inspect.getsource(clean.clean_job_sweep).count("reap_blocker_index(conn)"), 1)  # once per rung, not per job


if __name__ == "__main__":
    unittest.main()


class SmallToolCachesAreLeftAlone(unittest.TestCase):
    def test_every_routine_package_cleaner_has_a_size_threshold(self):
        routine = [t for t in clean.CLEAN_TOOLS if not t.get("deep") and t.get("where")]
        self.assertEqual([t["name"] for t in routine if not t.get("minBytes")], [])

    def test_a_cache_under_the_threshold_is_kept_with_its_reason(self):
        spec = next(t for t in clean.CLEAN_TOOLS if t["name"] == "homebrew")
        small = {"kind": "tool-cache", "spec": spec, "bytes": 42 << 20, "sizeComplete": True}
        big = {"kind": "tool-cache", "spec": spec, "bytes": 2 << 30, "sizeComplete": True}
        clean.clean_tool_thresholds([small, big])
        self.assertTrue(small["keep"].startswith("below-threshold:42MB"))
        self.assertNotIn("keep", big)
