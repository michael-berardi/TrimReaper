"""0.31.4: what kept a 460 GB disk at 88% on 2026-12-22, while every tick ran for an hour and a half and removed 92 MB."""
from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import DAY, Home
from trimreaper import clean, core

EMPTY_TABLE = {"files": [], "commands": []}
HOUR = 3600.0


def ps(*rows) -> list:
    """(pid, parent, age in seconds, command line) of the processes a fake `ps` shows; a fifth value is the process state."""
    return list(rows)


def fake_ps(looks: list):
    """clean_run answering `ps` in the columns it is asked for; each look gets the next of `looks`, the last one repeats."""
    def run(argv, *args, **kwargs):
        rows = looks.pop(0) if len(looks) > 1 else looks[0]
        lines = []
        for pid, parent, age, command, *state in rows:
            age = int(age)
            if "etime" in argv[-1]:
                lines.append(f"{pid} {parent} {(state or ['S+'])[0]} {age // 86400}-{age % 86400 // 3600:02}:{age % 3600 // 60:02}:{age % 60:02} {command}")
            else:
                lines.append(f"{pid} {command}")
        return 0, "\n".join(lines) + "\n"
    return run


class IdleWalkBudget(Home):
    def folder(self, files: int = 600) -> Path:
        path = self.home / "big"
        for index in range(files):
            self.put(path, f"d{index % 7}/f{index}.txt", b"x")
        self.age(path, 30)
        return path

    def walk_taking(self, seconds: float):
        """A clock that says each look at it costs `seconds`."""
        ticks = iter(range(10 ** 9))
        return mock.patch.object(clean.time, "monotonic", lambda: next(ticks) * seconds)

    def test_the_policy_decides_how_long_a_walk_may_take(self):
        path = self.folder()
        self.write_config({"policy": {"agentScratchIdleMaxSeconds": 40}})
        with self.walk_taking(3.0):   # about 10 s in all: over the old fixed 5 s, within the policy's 40 s
            newest = clean.clean_newest_change(str(path), None)
        self.assertLess(newest, time.time() - 29 * DAY)

    def test_an_unfinished_walk_keeps_the_folder_and_names_the_policy_limit(self):
        path = self.folder()
        self.write_config({"policy": {"agentScratchIdleMaxSeconds": 2}})
        with self.walk_taking(3.0), self.assertRaisesRegex(clean.ReapRefused, r"^idle-budget-time-exceeded:2s$"):
            clean.clean_idle_days(str(path), None)

    def test_no_time_at_all_keeps_even_a_tiny_folder(self):
        path = self.folder(3)
        with mock.patch.object(clean, "reap_scratch_idle_budget", return_value={"entries": 1, "bytes": 0, "seconds": 0}), \
                self.assertRaisesRegex(clean.ReapRefused, "idle-budget-time-exceeded:0s"):
            clean.clean_idle_days(str(path), None)

    def test_the_walks_of_one_pass_share_a_budget_but_the_last_look_does_not(self):
        self.write_config({"policy": {"agentScratchIdleMaxSeconds": 40}})
        clean.CLEAN_MEMO.data = {"idle-walk-spent": clean.CLEAN_IDLE_PASS_SECONDS}
        self.addCleanup(setattr, clean.CLEAN_MEMO, "data", None)
        self.assertEqual(clean.clean_idle_walk_seconds(), clean.CLEAN_IDLE_SPENT_SECONDS)
        self.assertEqual(clean.clean_idle_walk_seconds(fresh=True), 40)

    def test_a_change_during_the_last_look_is_seen(self):
        path = self.folder(20)
        self.assertGreater(clean.clean_idle_days(str(path), None), 29)   # the planning answer is cached
        (path / "d0" / "f0.txt").write_bytes(b"new")
        self.assertLess(clean.clean_idle_days(str(path), None, fresh=True), 1)


class NpmInUse(Home):
    def setUp(self):
        super().setUp()
        self.cache = self.home / ".npm" / "_cacache"
        self.put(self.cache, "content-v2/blob", b"x" * 8192)
        self.tool = self.home / "fake-npm"
        self.tool.write_text(f"#!/bin/sh\nrm -rf '{self.cache}'\n")
        self.tool.chmod(0o755)
        spec = next(dict(t) for t in REAL_TOOLS if t["name"] == "npm")
        spec.update(argv=[str(self.tool)], where=lambda: [str(self.cache)], minBytes=0)
        self.table = dict(EMPTY_TABLE)
        for patch in (mock.patch.object(clean, "CLEAN_TOOLS", (spec,)),
                      mock.patch.object(clean, "reap_process_table", lambda: self.table)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_npm(self, *looks) -> dict:
        """One real pass; each look at the processes gets the next of `looks` (the last one repeats)."""
        with mock.patch.object(clean, "clean_run", fake_ps(list(looks))), mock.patch.object(clean, "clean_installed", return_value=None):
            out = self.cli("clean", "--only", "npm", "--no-escalate", "--no-report")
        return next(i for i in out["items"] if i["name"] == "npm")

    SERVER = ps((10, 1, 5 * HOUR, "npm exec some-server --port 1"), (11, 10, 5 * HOUR, "node /h/.npm/_npx/ab12/node_modules/.bin/some-server"),
                (12, 1, 9 * HOUR, "npm run dev"), (13, 12, 9 * HOUR, "node server.js"))

    def test_a_server_that_npx_started_does_not_keep_the_cache(self):
        self.assertEqual(self.run_npm(self.SERVER).get("outcome"), "cleaned")
        self.assertFalse(self.cache.exists())

    def test_an_install_in_progress_keeps_it(self):
        for command in ("npm install", "npm ci --prefix site", "node /opt/bin/npm-cli.js i left-pad", "npm --prefix site run build", "npm"):
            item = self.run_npm(ps((20, 1, 5 * HOUR, command), (21, 20, 5 * HOUR, "sh -c node install.js")))
            self.assertRegex(item.get("keep", ""), r"^in-use:npm-", command)
        self.assertTrue(self.cache.exists())

    def test_what_is_not_certainly_a_runner_counts_as_an_install(self):
        """An option may take the next word as its value: `npm --prefix test ci` installs in a folder called test."""
        for command, named in (("npm --prefix test ci", "unknown"), ("npm -C run install", "unknown"), ("npm -w test i foo", "unknown"),
                               ("npm --prefix=/my test ci", "unknown"), ("node /p/npm-cli.js --prefix=/my test ci", "unknown"),
                               ("/My Node/node --no-warnings /My Node/npm-cli.js ci", "ci"), ("/My Tools/npm run/npm-cli.js ci", "run/npm-cli.js"),
                               ("env A=1 B=2 C=3 D=4 npm install", "install"), ("nice -n 10 node /p/npm-cli.js ci", "ci"),
                               ("caffeinate -i -s -t 90 npm ci", "ci"), ("sh -c npm run build && npm ci", "ci"), ("sh -c npm test && npx tool", "exec"),
                               ("npm run a && npm run b", "run"), ("npm --silent run build", "run"), ("npm -s test", "test"), ("npm -y exec x", "exec"),
                               ("node --no-warnings --max-old-space-size=4096 --disable-proto=delete /p/npm-cli.js ci", "ci"),
                               ("node -r /p/a.js --require /p/b.js --title x /p/npm-cli.js install", "install"),
                               ("node --a --b --c --d /p/npx-cli.js tool", "exec"), ("npm", "unknown"), ("npm --version", "unknown"),
                               ("node /srv/server.js --tool x --manager npm", None), ("agent --model m write a note on npm install", None),
                               ("node server.js", None), ("vim npm.md", None)):
            self.assertEqual(clean.clean_npm_command(command), named, command)
        for command in ("npm --prefix test ci", "npm -C run install", "npm -w test i foo",
                        "node --no-warnings --max-old-space-size=4096 --disable-proto=delete /p/npm-cli.js ci"):
            item = self.run_npm(ps((20, 1, 5 * HOUR, command), (21, 20, 5 * HOUR, "sh -c node install.js")))
            self.assertRegex(item.get("keep", ""), "^in-use:npm-", command)
        self.assertTrue(self.cache.exists())

    def test_an_npx_that_may_still_be_fetching_keeps_it(self):
        young = ps((30, 1, 60, "npx some-server"), (31, 30, 50, "sh -c node postinstall.js"))
        childless = ps((30, 1, 5 * HOUR, "npm exec some-server"))
        ended = ps((30, 1, 5 * HOUR, "npm exec some-server"), (31, 30, 5 * HOUR, "(node)", "Z+"))   # its only program is a zombie
        for rows in (young, childless, ended):
            self.assertRegex(self.run_npm(rows).get("keep", ""), "^in-use:npx-may-be-fetching")
        self.assertTrue(self.cache.exists())

    def test_an_open_cache_file_keeps_it(self):
        self.table = {"files": [("40", "node", "7", str(self.cache / "content-v2" / "blob"))], "commands": []}
        self.assertRegex(self.run_npm(self.SERVER).get("keep", ""), "^in-use:open-handle:40")
        self.assertTrue(self.cache.exists())

    def test_an_install_that_starts_after_the_plan_keeps_it(self):
        item = self.run_npm(self.SERVER, self.SERVER, self.SERVER, ps((50, 1, 0, "npm install")))   # looks: the plan's two, the run's first
        self.assertRegex(item.get("keep", ""), "^in-use:npm-install")
        self.assertTrue(self.cache.exists())

    def test_an_npx_folder_stays_while_a_running_npx_hides_where_its_program_is(self):
        with mock.patch.object(clean, "clean_run", fake_ps([self.SERVER])):
            clean.clean_npm_gate("npx")   # its program names its folder: the open-handle probe protects that one, the others may go
        hidden = ps((10, 1, 5 * HOUR, "npm exec some-server"), (11, 10, 5 * HOUR, "some-server"))
        with mock.patch.object(clean, "clean_run", fake_ps([hidden])):
            clean.clean_npm_gate("npm")
            with self.assertRaisesRegex(clean.ReapRefused, "in-use:npx-program-unknown"):
                clean.clean_npm_gate("npx")
        # the server hides its path and started a tool of some project: that `node_modules` says nothing about the server's own folder
        elsewhere = ps(*hidden, (12, 11, HOUR, "node /work/site/node_modules/esbuild/bin/esbuild"))
        # or it started another npx, whose folder is the other one's own
        another = ps(*hidden, (12, 11, HOUR, "npm exec helper"), (13, 12, HOUR, "node /h/.npm/_npx/cd34/node_modules/.bin/helper"))
        for rows in (elsewhere, another):
            with self.subTest(rows=rows), mock.patch.object(clean, "clean_run", fake_ps([rows])), \
                    self.assertRaisesRegex(clean.ReapRefused, "in-use:npx-program-unknown"):
                clean.clean_npm_gate("npx")

    def test_an_npx_behind_a_wrapper_that_stays_is_judged_by_its_own_program(self):
        shows, hides = "node /h/.npm/_npx/ab12/node_modules/.bin/server", "some-server"
        for wrapper in ("/a/.volta/bin/npx -y server", "caffeinate -i npx server", "sh -c npx server 2>log"):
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

    def test_a_process_list_that_cannot_be_read_keeps_everything(self):
        with mock.patch.object(clean, "clean_run", return_value=(1, "")), self.assertRaisesRegex(clean.ReapRefused, "probe-failed:ps"):
            clean.clean_npm_gate("npm")

    def test_elapsed_times(self):
        for text, seconds in (("00:07", 7), ("12:01", 721), ("02:00:00", 7200), ("3-01:00:00", 262800), ("?", 0)):
            self.assertEqual(clean.clean_ps_age(text), seconds, text)


REAL_TOOLS = clean.CLEAN_TOOLS   # before a fixture empties it


class UnsizedToolCache(Home):
    def setUp(self):
        super().setUp()
        self.cache = self.home / "uv-cache"
        self.put(self.cache, "blob", b"x" * 8192)
        self.runs = self.home / "runs"
        self.tool = self.home / "fake-uv"
        self.tool.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.runs}'\n")
        self.tool.chmod(0o755)
        spec = {"name": "uv", "argv": [str(self.tool), "prune"], "argvLarge": [str(self.tool), "wipe"], "largeBytes": 1, "minBytes": 1 << 30,
                "busy": ("fake-busy",), "where": lambda: [str(self.cache)]}
        for patch in (mock.patch.object(clean, "CLEAN_TOOLS", (spec,)), mock.patch.object(clean, "clean_running", return_value=set()),
                      mock.patch.object(clean, "reap_metadata_size", return_value={"bytes": 4096, "complete": False, "reason": "size-time-limit"})):
            patch.start()
            self.addCleanup(patch.stop)

    def one(self) -> dict:
        return next(i for i in self.cli("clean", "--only", "uv", "--no-report")["items"] if i["name"] == "uv")

    def test_a_cache_too_large_to_size_gets_the_routine_cleaner_and_not_every_pass(self):
        self.assertEqual(self.one().get("outcome"), "cleaned")
        self.assertEqual(self.runs.read_text().splitlines(), ["prune"])   # never the full cleaner on a size nobody knows
        self.assertEqual(self.one().get("keep"), "pruned-within-6h:size-unknown")
        with mock.patch.object(clean, "now", lambda: time.time() + 7 * HOUR):
            self.assertEqual(self.one().get("outcome"), "cleaned")
        self.assertEqual(self.one().get("outcome"), "cleaned")   # that run is stamped hours ahead of this clock: it cannot hold for ever

    def test_a_tool_that_starts_while_its_cache_is_measured_keeps_it(self):
        started = []
        def measure(paths):
            started.append(1)
            return 4096, True
        def running():
            return {"fake-busy"} if started else set()
        entry = {"name": "uv", "kind": "tool-cache", "command": "uv", "spec": clean.CLEAN_TOOLS[0], "paths": [str(self.cache)]}
        with mock.patch.object(clean, "clean_measure_paths", measure), mock.patch.object(clean, "clean_running", running):
            clean.clean_run_tool(entry, "run")
        self.assertEqual((entry.get("keep"), entry.get("outcome"), started), ("in-use:fake-busy", None, [1]))
        self.assertFalse(self.runs.exists())

    def test_a_cache_the_plan_could_not_size_is_not_measured_again(self):
        entry = {"name": "uv", "kind": "tool-cache", "command": "uv", "spec": clean.CLEAN_TOOLS[0], "paths": [str(self.cache)], "sizeComplete": False}
        with mock.patch.object(clean, "clean_measure_paths", side_effect=AssertionError("measured")):
            clean.clean_run_tool(entry, "run")
        self.assertEqual(entry.get("outcome"), "cleaned")

    def test_an_unreadable_cache_is_still_kept(self):
        with mock.patch.object(clean, "reap_metadata_size", return_value={"bytes": 0, "complete": False, "reason": "size-error:PermissionError"}):
            self.assertRegex(self.one().get("keep", ""), "^unreadable:")
        self.assertFalse(self.runs.exists())


class OverflowCursor(Home):
    def setUp(self):
        super().setUp()
        self.top = self.tmp / "overflow"
        for name in ("a", "b", "c"):
            self.put(self.top, f"{name}/package.json", b"{}")
            self.put(self.top, f"{name}/node_modules/x.js", b"x")
        self.visits = []

    def one_pass(self, folders: int | None, save: bool = True):
        """One pass whose walk runs out of time after `folders` folders."""
        self.visits, errors = [], []
        real = clean.clean_scan
        def scan(path, label, found_errors):
            self.visits.append(os.path.relpath(path, self.top))
            return real(path, label, found_errors)
        def clock():
            return 0.0 if folders is None or len(self.visits) < folders else 10.0 ** 6
        clean.CLEAN_MEMO.data = {"dry-run": not save}
        settings = {"coordinatorJobCommand": ["true"], "coordinatorRoots": [], "releaseScratchRoots": []}
        try:
            with mock.patch.object(clean, "clean_scan", scan), mock.patch.object(clean.time, "monotonic", clock), \
                    mock.patch.object(clean, "reap_overflow_home", return_value=str(self.top)), \
                    mock.patch.object(clean, "CLEAN_REGEN_SECONDS", -1 if folders == 0 else 60):
                rungs = []
                for _ in range(2):   # two rungs of the same pass
                    found = []
                    clean.clean_overflow_entries(errors, settings, lambda name, path, root, **extra: found.append(path))
                    rungs.append(sorted(os.path.relpath(path, self.top) for path in found))
        finally:
            clean.CLEAN_MEMO.data = None
        self.assertEqual(rungs[0], rungs[1], "every rung of a pass judges the same folders")
        self.assertEqual(len(self.visits), len(set(self.visits)), "and one walk found them")
        return rungs[0], errors

    def test_the_next_pass_goes_on_where_this_one_stopped(self):
        self.assertEqual(self.one_pass(2), (["a/node_modules"], []))
        self.assertEqual(self.one_pass(2), (["b/node_modules"], []))
        self.assertEqual(self.one_pass(2), (["c/node_modules"], []))
        self.assertEqual(self.one_pass(None), (["a/node_modules", "b/node_modules", "c/node_modules"], []))   # and then from the top again

    def test_a_dry_run_moves_nothing_on_and_says_that_it_saw_a_part(self):
        found, errors = self.one_pass(2, save=False)
        self.assertEqual(found, ["a/node_modules"])
        self.assertIn("discovery-incomplete", errors[0]["error"])
        self.assertEqual(self.one_pass(2)[0], ["a/node_modules"])

    def test_every_walk_reads_at_least_one_folder_further(self):
        """Even one with no time at all: it reads the folders above its place again, which must not use up what it may spend."""
        found = [self.one_pass(0)[0] for _ in range(4)]
        self.assertEqual(found, [[], ["a/node_modules"], ["b/node_modules"], ["c/node_modules"]])
        self.assertEqual(len(self.one_pass(None)[0]), 3)

    def test_a_folder_with_more_entries_than_the_bound_does_not_stop_every_later_walk(self):
        for index in range(12):
            (self.top / "a" / f"sub{index:02}").mkdir()
        found = []
        with mock.patch.object(clean, "CLEAN_REGEN_ENTRIES", 5):
            for _ in range(6):
                found += self.one_pass(None)[0]
        self.assertIn("b/node_modules", found)
        self.assertIn("c/node_modules", found)

    def test_a_cursor_that_is_damaged_starts_from_the_top(self):
        for value in ("nonsense", json.dumps({"top": str(self.top), "at": [7]}), json.dumps({"top": "/elsewhere", "at": ["c"]})):
            with clean.db() as conn:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (clean.CLEAN_REGEN_CURSOR, value))
            self.assertEqual(len(self.one_pass(None)[0]), 3, value)


class OncePerPass(Home):
    """What no rung changes is judged once per pass; the look right before a removal is always a new one."""

    def setUp(self):
        super().setUp()
        clean.CLEAN_MEMO.data = {}
        self.addCleanup(setattr, clean.CLEAN_MEMO, "data", None)

    def test_an_overflow_folder_is_judged_once_and_again_before_it_goes(self):
        path = self.put(self.tmp, "overflow/a/node_modules/x.js").parent
        entry, looks, verdict = {"name": "overflow-retention", "path": str(path), "regen": "node_modules"}, [], [None]
        def gates(entry, table):
            looks.append(table)
            if verdict[0]:
                raise core.ReapRefused(verdict[0])
        with mock.patch.object(clean, "clean_overflow_gates", gates):
            for _ in range(6):
                clean.clean_reclaim_gates(entry, EMPTY_TABLE)
            self.assertEqual(len(looks), 1)
            verdict[0] = "in-use:cwd:7(node)"   # a process came after the plan
            with self.assertRaisesRegex(core.ReapRefused, "in-use:cwd"):
                clean.clean_reclaim_gates(entry, None)
            self.assertEqual(looks, [EMPTY_TABLE, None])
            clean.CLEAN_MEMO.data = {}
            for _ in range(2):
                with self.assertRaisesRegex(core.ReapRefused, "in-use:cwd"):
                    clean.clean_reclaim_gates(entry, EMPTY_TABLE)
            self.assertEqual(len(looks), 3)
            (path / "x.js").unlink()
            path.rmdir()
            with self.assertRaises(FileNotFoundError):   # removed by an earlier rung: no longer a candidate
                clean.clean_reclaim_gates(entry, EMPTY_TABLE)

    def test_an_idle_walk_is_taken_once_however_long_the_pass_lasts(self):
        folder = self.put(self.home / "work", "a.txt").parent
        self.age(folder, 9)
        clock, walks, real = [0.0], [], clean.clean_newest_change_walk
        def walk(*args):
            walks.append(1)
            return real(*args)
        with mock.patch.object(clean.time, "monotonic", lambda: clock[0]), mock.patch.object(clean, "clean_newest_change_walk", walk):
            first = clean.clean_newest_change(str(folder), None)
            clock[0] = 900.0   # the third rung, long after the 300 s the answer lives between passes
            self.assertEqual(clean.clean_newest_change(str(folder), None), first)
            self.assertEqual(len(walks), 1)
            self.put(folder, "b.txt")
            self.assertGreater(clean.clean_newest_change(str(folder), None, fresh=True), first)
            clean.CLEAN_MEMO.data, clock[0] = {}, 9000.0   # the next pass
            self.assertGreater(clean.clean_newest_change(str(folder), None), first)


class BoundedSweeps(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}

    def sweep(self, seconds_each: float) -> tuple[list, dict]:
        clock, seen = [0.0], []
        def worktree(root, mode, ctx):
            seen.append(os.path.basename(root))
            clock[0] += seconds_each
            return {"path": root, "outcome": "refused", "reason": "busy", "class": "scratch-worktree", "bytes": None}
        with mock.patch.object(core, "reap_scratch_worktree_roots", return_value=(["/s/a", "/s/b", "/s/c"], [])), \
                mock.patch.object(core, "reap_scratch_regen_items", return_value=([], [])), \
                mock.patch.object(core, "reap_scratch_pressure_on", return_value=True), \
                mock.patch.object(core, "disk_state", return_value={"usedPercent": 95}), \
                mock.patch.object(core, "reap_scratch_worktree", worktree), \
                mock.patch.object(core.time, "monotonic", lambda: clock[0]):
            return seen, core.reap_scratch_regen(False)

    def test_the_scratch_sweep_stops_at_its_budget_and_goes_on_next_time(self):
        first, out = self.sweep(400)
        self.assertEqual((first, out.get("waiting")), (["a", "b"], 1))
        second, out = self.sweep(1)
        self.assertEqual(second, ["c", "a", "b"])
        self.assertNotIn("waiting", out)
        self.assertEqual(self.sweep(1)[0], ["a", "b", "c"])

    def climb(self, seconds_each: float, used: int = 95, policy: dict | None = None) -> tuple[list, dict]:
        clock, seen = [0.0], []
        def plan(names, deep, errors, skipped, days, hours, rung):
            seen.append(rung["name"])
            clock[0] += seconds_each
            return []
        disk = {"path": str(self.tmp), "usedBytes": used * 10 ** 9, "freeBytes": (100 - used) * 10 ** 9, "usedPercent": used}
        with mock.patch.object(clean, "clean_plan", plan), mock.patch.object(clean, "disk_state", lambda: disk), \
                mock.patch.object(clean, "clean_job_sweep", return_value={"jobs": 0, "items": 0, "candidateBytes": 0, "incomplete": None, "candidatePaths": {},
                                                                           "errors": [], "kept": {}, "done": 0, "removedBytes": 0}), \
                mock.patch.object(clean, "clean_dedupe", return_value=None), mock.patch.object(clean, "clean_compress", return_value=None), \
                mock.patch.object(clean.time, "monotonic", lambda: clock[0]):
            out = clean.clean_pass(False, only=["project-dependencies"], report=False,
                                   policy={"cleanAtPercent": 80, "cleanToPercent": 60, **({"_ladderSeconds": 1200} if policy is None else policy)})
        return seen, out

    def test_the_automatic_ladder_stops_at_its_budget_and_goes_on_with_the_next_rung(self):
        rungs = list(clean.CLEAN_RUNGS)
        first, out = self.climb(700)
        self.assertEqual((first, out["nextRung"]), (rungs[:2], rungs[2]))
        second, out = self.climb(1)
        self.assertEqual(second, rungs[2:])
        self.assertNotIn("nextRung", out)
        self.assertEqual(self.climb(1)[0], rungs)

    def test_a_goal_that_is_met_never_begins_above_the_routine_rules(self):
        self.climb(700)
        self.assertEqual(self.climb(1, used=50)[0], [clean.CLEAN_RUNGS[0]])

    def observe(self, used: float, state: dict | None = None) -> str | None:
        with clean.db() as conn:
            if state is not None:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (clean.CLEAN_AUTO_KEY, json.dumps(state)))
            disk = {"path": str(self.tmp), "usedBytes": int(used * 10 ** 9), "freeBytes": int((100 - used) * 10 ** 9), "usedPercent": used}
            return clean.clean_auto_observe(conn, {"cleanAtPercent": 80, "cleanToPercent": 60}, disk)

    def test_new_pressure_begins_at_the_routine_rules(self):
        """The strong rungs are for pressure that lasts, not for the next one after the disk recovered."""
        rungs, hours_ago = list(clean.CLEAN_RUNGS), time.time() - 2 * HOUR
        unmet = {"at": hours_ago, "freeBytes": 12 * 10 ** 9, "usedPercent": 88, "goalMet": False, "removedBytes": 5}
        self.climb(700)
        self.assertEqual(self.observe(88, unmet), "pressure")   # the same pressure goes on ...
        self.assertEqual(self.climb(700)[0], rungs[2:4])         # ... and so does the ladder
        self.assertIsNone(self.observe(50, unmet))               # recovered
        self.assertEqual(self.observe(86), "crossed")
        self.assertEqual(self.climb(700)[0], rungs[:2])
        self.assertTrue(self.observe(86, {**unmet, "usedPercent": 70}))   # it fell below the high mark, not to the low one, and rose again
        self.assertEqual(self.climb(700)[0], rungs[:2])
        self.assertTrue(self.observe(86, {**unmet, "goalMet": True}))
        self.assertEqual(self.climb(1)[0], rungs)

    def test_a_value_that_only_equals_a_rung_is_none(self):
        with clean.db() as conn:
            for value in ("true", "2.0", '"routine"', "99", "null"):
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                             (clean.CLEAN_LADDER_CURSOR, f'{{"rung": {value}, "at": {time.time()}}}'))
                conn.commit()
                self.assertEqual(clean.clean_ladder_start([0, 1, 2]), 0, value)

    def test_a_pass_that_ran_out_of_time_earns_no_quiet_hour(self):
        out = self.climb(700)[1]
        self.assertIn("nextRung", out)
        self.assertTrue(clean.clean_pass_incomplete({"nextRung": out["nextRung"], "summary": {}, "rungs": []}))
        self.assertFalse(clean.clean_pass_incomplete({"summary": {}, "rungs": []}))

    def test_a_pass_someone_asked_for_climbs_the_whole_ladder(self):
        self.climb(700)
        self.assertEqual(self.climb(700, policy={})[0], list(clean.CLEAN_RUNGS))


class OneLookPerPlan(Home):
    """A plan judges every folder against one look at the running programs; each removal looks again."""

    def caches(self, count: int = 4) -> list[Path]:
        folders = []
        for index in range(count):
            repo = self.clone(f"crate{index}", tracked={"Cargo.toml": "[package]\n", ".gitignore": "target/\n"})
            self.put(repo / "target", "CACHEDIR.TAG", b"Signature: 8a477f597d28d172789f06886806bc55\n")
            self.put(repo / "target" / "debug", "deps/lib.rlib", b"r" * 4096)
            self.age(repo / "target", 30)
            folders.append(repo / "target" / "debug")
        return folders

    def entries(self, looks: list) -> list[dict]:
        def running():
            looks.append(1)
            return set()
        with mock.patch.object(clean, "clean_running", running), mock.patch.object(clean, "clean_repo_idle_hours", lambda repo, fresh: 900.0):
            return clean.clean_extra_entries({"rust-build-output"}, [])

    def test_a_plan_looks_once_however_many_folders_it_judges(self):
        folders, looks = self.caches(), []
        found = {e["path"]: e.get("keep") for e in self.entries(looks)}
        self.assertEqual(found, {str(core.reap_canon(str(f))): None for f in folders})
        self.assertEqual(len(looks), 1)

    def test_a_compiler_that_starts_after_the_plan_keeps_every_folder(self):
        folders, looks = self.caches(2), []
        answers = iter([set()])   # the plan sees none; every later look sees cargo
        with mock.patch.object(clean, "clean_running", lambda: (looks.append(1), next(answers, {"cargo"}))[1]), \
                mock.patch.object(clean, "clean_repo_idle_hours", lambda repo, fresh: 900.0):
            planned = clean.clean_extra_entries({"rust-build-output"}, [])
            self.assertEqual([e.get("keep") for e in planned], [None, None])
            for entry in planned:
                with self.assertRaisesRegex(core.ReapRefused, "in-use:cargo"):
                    clean.clean_extra_gates(entry)
        self.assertEqual(len(looks), 1 + len(folders))

    def test_the_next_plan_looks_again_even_with_the_same_process_snapshot(self):
        self.caches(2)
        snapshot = {"files": [], "commands": []}
        with mock.patch.object(clean, "reap_process_table", lambda: snapshot), \
                mock.patch.object(clean, "clean_repo_idle_hours", lambda repo, fresh: 900.0):
            for name in ("cargo", "rustc"):
                with mock.patch.object(clean, "clean_running", lambda: {name}):
                    found = clean.clean_extra_entries({"rust-build-output"}, [])
                self.assertEqual([e["keep"] for e in found], ["in-use:" + name] * 2)
        self.assertEqual(sorted(snapshot), ["commands", "files"])

    def test_a_fresh_look_ignores_the_shared_one(self):
        table = {"files": [], "commands": [], "programs": set()}
        with mock.patch.object(clean, "clean_running", lambda: {"cargo"}):
            self.assertEqual(clean.clean_running_in(table), set())
            self.assertEqual(clean.clean_running_in(table, fresh=True), {"cargo"})
            self.assertEqual(clean.clean_running_in(None), {"cargo"})


if __name__ == "__main__":
    unittest.main()
