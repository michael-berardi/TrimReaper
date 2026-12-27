"""Regression tests for .cloudflare reap consistency, clack/linack tool-cache coverage, and bounded clean --dry-run."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from unittest import mock

from helpers import DAY, Home
from trimreaper import audit, clean, core


REAL_TOOLS = clean.CLEAN_TOOLS


class CloudflareBuildOutputConsistency(Home):
    config_extra = {"scratchRoot": "~/.cache/agent-scratch"}
    core_disk_percent = 90

    def test_cloudflare_is_registered_consistently_in_core_sets(self):
        for collection in (
            core.REAP_REGENERABLE,
            core.REAP_DERIVED_KINDS,
            core.REAP_PRESSURE_KINDS,
            core.REAP_PACKAGE_KINDS,
            core.CLONE_IGNORED_OK,
            core.REAP_ARCHIVE_SKIP,
        ):
            self.assertIn(".cloudflare", collection)

    def test_reap_removes_ignored_untracked_cloudflare_in_finished_job_clone(self):
        repo = self.clone("web-j0201", ignored=(".cloudflare/",), tracked={"package.json": '{"name":"web"}\n'})
        self.put(repo, ".cloudflare/worker.js", b"export default {};\n")
        self.add_job("J-0201", cwd=repo, status="done", finished_ago=DAY)
        out = self.cli("reap", "--job", "J-0201")
        self.assertFalse((repo / ".cloudflare").exists(), out)
        self.assertTrue((repo / "package.json").exists())

    def test_reap_preserves_cloudflare_when_tracked_unignored_or_protected(self):
        # 1. Protected leaf inside .cloudflare -> preserved whole
        prot = self.clone("prot-j0202", ignored=(".cloudflare/", ".env*"), tracked={"package.json": "{}\n"})
        self.put(prot, ".cloudflare/worker.js", b"js")
        leaf = self.put(prot, ".cloudflare/.env", b"fixture")
        digest = hashlib.sha256(leaf.read_bytes()).hexdigest()
        self.put(prot, ".cloudflare/FILES.sha256", f"{digest}  ./.env\n".encode())
        self.add_job("J-0202", cwd=prot, status="done", finished_ago=DAY)
        self.cli("reap", "--job", "J-0202")
        self.assertTrue((prot / ".cloudflare" / ".env").exists())
        self.assertTrue((prot / ".cloudflare" / "worker.js").exists())

        # 2. Protected .wrangler inside .cloudflare -> preserved whole
        wran = self.clone("wran-j0203", ignored=(".cloudflare/", ".wrangler/"), tracked={"package.json": "{}\n"})
        self.put(wran, ".cloudflare/.wrangler/state/v3/d1/db.sqlite", b"sqlite")
        self.add_job("J-0203", cwd=wran, status="done", finished_ago=DAY)
        self.cli("reap", "--job", "J-0203")
        self.assertTrue((wran / ".cloudflare" / ".wrangler" / "state" / "v3" / "d1" / "db.sqlite").exists())

        # 3. Not git-ignored -> preserved
        unig = self.clone("unig-j0204", ignored=(), tracked={"package.json": "{}\n"})
        self.put(unig, ".cloudflare/worker.js", b"js")
        self.add_job("J-0204", cwd=unig, status="done", finished_ago=DAY)
        self.cli("reap", "--job", "J-0204")
        self.assertTrue((unig / ".cloudflare" / "worker.js").exists())

        # 4. Tracked file inside .cloudflare -> preserved
        trkd = self.clone("trkd-j0205", ignored=(".cloudflare/",), tracked={"package.json": "{}\n"})
        self.put(trkd, ".cloudflare/tracked.js", b"tracked")
        self.git(trkd, "add", "-f", ".cloudflare/tracked.js")
        self.git(trkd, "commit", "-q", "-m", "track cloudflare output")
        self.git(trkd, "push", "-q")
        self.add_job("J-0205", cwd=trkd, status="done", finished_ago=DAY)
        self.cli("reap", "--job", "J-0205")
        self.assertTrue((trkd / ".cloudflare" / "tracked.js").exists())

    def test_scratch_regen_removes_clean_cloudflare_and_keeps_protected_or_non_package(self):
        scratch = self.home / ".cache" / "agent-scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        def checkout(name, package=True):
            repo = self.clone(name, ignored=(".cloudflare/",), tracked={"package.json": "{}"} if package else None)
            return repo.rename(scratch / name)

        # Removable checkout with package.json + ignored .cloudflare
        good = checkout("good")
        self.put(good, ".cloudflare/bundle.js", b"bundle")
        self.age(good, 5 / 24)
        # Protected checkout holding .dev.vars inside .cloudflare
        secret = checkout("secret")
        self.put(secret, ".cloudflare/.dev.vars", b"TOKEN=abc\n")
        self.age(secret, 5 / 24)
        state = checkout("state")
        link = self.put(state, ".cloudflare/nested/.vercel/project.json")
        self.age(state, 5 / 24)
        # Non-package checkout (no package.json beside .cloudflare)
        nopkg = checkout("nopkg", package=False)
        self.put(nopkg, ".cloudflare/data.json", b"{}")
        self.age(nopkg, 5 / 24)

        with mock.patch.object(core, "reap_process_table", lambda: {"files": [], "commands": []}):
            out = self.cli("reap", "--scratch-regen")
        self.assertFalse((good / ".cloudflare").exists(), out)
        self.assertTrue((secret / ".cloudflare" / ".dev.vars").exists(), out)
        self.assertTrue(link.exists(), out)
        self.assertTrue((nopkg / ".cloudflare" / "data.json").exists(), out)


class ClackAndLinackToolCacheCoverage(Home):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(clean, "reap_process_table", return_value={"files": [], "commands": []})
        self.table = patch.start()
        self.addCleanup(patch.stop)

    def _fake_bin(self, name: str, script: str) -> Path:
        bindir = self.home / "fake-bin"
        bindir.mkdir(exist_ok=True)
        exe = bindir / name
        exe.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        exe.chmod(0o755)
        return exe

    def test_audit_classifies_clack_and_linack_as_covered_tool_cache(self):
        cfg, policy, sched = {}, {}, {"loaded": True, "supported": True}
        for name in ("clack", "linack"):
            path = self.home / ".cache" / name
            path.mkdir(parents=True, exist_ok=True)
            cls, reason = audit._classify_hog(str(path), str(self.home), cfg, policy, sched)
            self.assertEqual(cls, "covered:tool-cache", (name, cls, reason))

    def tool(self, name, script="exit 0", threshold=1):
        runs = self.home / (name + "-runs")
        exe = self._fake_bin(name, f'echo "$*" >> "{runs}"\n{script}')
        spec = next(t for t in REAL_TOOLS if t["name"] == name)
        patch = mock.patch.dict(os.environ, PATH=str(exe.parent) + os.pathsep + os.environ["PATH"])
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(clean, "CLEAN_TOOLS", ({**spec, "minBytes": threshold},))
        patch.start()
        self.addCleanup(patch.stop)
        self.cache = Path(spec["where"]()[0])
        self.put(self.cache, "entry")
        return runs

    def run_tool(self, name, *options, busy=(), expect=0):
        with mock.patch.object(clean, "clean_running", return_value=set(busy)):
            out = self.cli("clean", "--no-report", "--no-escalate", "--only", name, *options, expect=expect)
        return next(item for item in out["items"] if item["kind"] == "tool-cache")

    def test_linack_respects_dry_run_busy_threshold_and_runs_gc_all(self):
        runs = self.tool("linack")
        self.assertNotIn("keep", self.run_tool("linack", "--dry-run"))
        self.assertEqual(self.run_tool("linack", busy=["linack"])["keep"], "in-use:linack")
        with mock.patch.dict(clean.CLEAN_TOOLS[0], minBytes=256 << 20):
            self.assertTrue(self.run_tool("linack")["keep"].startswith("below-threshold:"))
        self.assertFalse(runs.exists())
        self.assertEqual(self.run_tool("linack")["outcome"], "cleaned")
        self.assertEqual(runs.read_text().splitlines(), ["gc --all"])

    def test_clack_cas_uses_native_gc_even_when_recent_and_never_deletes_the_folder_after_gc(self):
        runs = self.tool("clack")
        self.assertEqual(self.cache, self.home / ".cache/clack/cas")
        self.assertNotIn("keep", self.run_tool("clack", "--dry-run"))
        for name in ("clack", "clackc"):
            self.assertEqual(self.run_tool("clack", busy=[name])["keep"], "in-use:" + name)
        self.assertFalse(runs.exists())
        self.assertEqual(self.run_tool("dev-tool-caches")["outcome"], "cleaned")
        self.assertEqual(runs.read_text().splitlines(), ["cache gc --max-size 1G"])
        self.age(self.cache, 2)
        self.run_tool("dev-tool-caches")
        self.assertTrue((self.cache / "entry").exists())

    legacy = 'case "$*" in *--max-size*) echo "clack: unknown option: --max-size" >&2; exit 2;; esac'

    def test_clack_falls_back_only_for_the_unsupported_flag(self):
        runs = self.tool("clack", self.legacy)
        item = self.run_tool("clack")
        self.assertEqual((item["outcome"], item["command"]), ("cleaned", "clack cache gc"))
        self.assertEqual(runs.read_text().splitlines(), ["cache gc --max-size 1G", "cache gc"])

    def test_clack_does_not_retry_an_unrelated_failure(self):
        runs = self.tool("clack", 'echo "unknown option: --other" >&2; exit 2')
        self.assertTrue(self.run_tool("clack", expect=3)["outcome"].startswith("failed:exit-2:"))
        self.assertEqual(runs.read_text().splitlines(), ["cache gc --max-size 1G"])

    def test_fallback_rechecks_retention(self):
        runs = self.tool("clack", 'touch .cache/clack/cas/.ut-retention-evidence\n' + self.legacy)
        self.assertIn("retention", self.run_tool("clack")["keep"])
        self.assertEqual(runs.read_text().splitlines(), ["cache gc --max-size 1G"])

    def test_tool_cache_holds_are_fail_closed(self):
        runs = self.tool("linack")
        self.table.return_value = {"files": [(99, "builder", "fd", str(self.cache / "entry"))], "commands": []}
        self.assertIn("open-handle", self.run_tool("linack")["keep"])
        self.table.side_effect = clean.ReapRefused("probe-failed:lsof")
        self.assertIn("probe-failed", self.run_tool("linack")["keep"])
        self.table.side_effect = None
        self.put(self.cache, "nested/.dev.vars.test")
        self.assertIn("protected-leaf", self.run_tool("linack")["keep"])
        self.assertFalse(runs.exists())

    def test_missing_tool_never_runs(self):
        runs = self.tool("linack")
        with mock.patch.object(clean, "clean_installed", return_value="tool-missing"):
            self.assertEqual(self.run_tool("linack")["keep"], "tool-missing")
        self.assertFalse(runs.exists())


class BoundedDryRunCleanPass(Home):
    def test_dry_run_reuses_identical_rung_plans_without_rescanning(self):
        extra_calls, wt_calls = [], []
        real_extra = clean.clean_extra_discover
        real_listed = clean.clean_listed

        def count_extra(only, errors, hours=48, rung=None):
            extra_calls.append(rung["name"] if rung else None)
            return real_extra(only, errors, hours, rung)

        def count_wt(repo):
            wt_calls.append(repo)
            return real_listed(repo)

        self.clone("sample")
        disk = {"path": str(self.tmp), "usedBytes": 85 * 10 ** 9, "freeBytes": 15 * 10 ** 9, "usedPercent": 85}
        with mock.patch.object(clean, "clean_extra_discover", side_effect=count_extra), \
                mock.patch.object(clean, "clean_listed", side_effect=count_wt), \
                mock.patch.object(clean, "disk_state", lambda: disk), \
                mock.patch.object(clean, "clean_running", lambda: set()), \
                mock.patch.object(clean, "reap_process_table", lambda: {"files": [], "commands": []}):
            out = clean.clean_pass(True, report=False, policy={"cleanAtPercent": 75, "cleanToPercent": 60})

        self.assertEqual(len(out["rungs"]), 6)
        self.assertNotIn("truncated", out)
        self.assertNotIn("budgetReached", out)
        # Rungs 2..5 share rung 1's extra signature (non-emergency): only routine + idle-repositories scanned.
        self.assertEqual(extra_calls, ["routine", "idle-repositories"])
        # Worktree discovery (`git worktree list`) runs only once per dry-run pass across all 6 rungs.
        self.assertEqual(len(wt_calls), 1)

    def test_dry_run_respects_wall_clock_budget_and_surfaces_truncated_flags(self):
        clock, seen_rungs = [0.0], []

        def slow_plan(names, deep, errors, skipped, days, hours, rung):
            seen_rungs.append(rung["name"])
            clock[0] += 20.0
            return []

        disk = {"path": str(self.tmp), "usedBytes": 92 * 10 ** 9, "freeBytes": 8 * 10 ** 9, "usedPercent": 92}
        with mock.patch.object(clean, "clean_plan", side_effect=slow_plan), \
                mock.patch.object(clean, "disk_state", lambda: disk), \
                mock.patch.object(clean.time, "monotonic", lambda: clock[0]):
            out = clean.clean_pass(True, report=False, policy={"cleanAtPercent": 75, "cleanToPercent": 60, "_dryRunSeconds": 35})

        self.assertEqual(seen_rungs, ["routine", "idle-repositories"])
        self.assertTrue(out.get("truncated"), out)
        self.assertTrue(out.get("budgetReached"), out)
        self.assertEqual(out.get("dryRunBudgetSeconds"), 35)
        self.assertEqual(out.get("nextRung"), "worktrees-and-finished-jobs")
        # Dedupe and compress immediately honor the expired dry-run deadline without walking.
        self.assertEqual((out.get("dedupe") or {}).get("incomplete"), "dedupe-time-limit")
        self.assertEqual((out.get("compress") or {}).get("incomplete"), "dry-run-budget")

    def test_dry_run_default_budget_is_45s_and_cli_budget_flag_works(self):
        self.assertEqual(clean.CLEAN_DRY_RUN_SECONDS, 45)
        out = self.cli("clean", "--dry-run", "--budget", "30", "--no-report", "--only", "project-dependencies")
        self.assertTrue(out["dryRun"])
        self.assertNotIn("truncated", out)
        self.assertIn("positive", self.cli("clean", "--dry-run", "--budget", "0", expect=2)["error"])
        self.assertIn("requires", self.cli("clean", "--budget", "5", expect=2)["error"])

    def test_clean_job_sweep_and_compress_stop_immediately_when_deadline_expired(self):
        rung = clean.clean_profile({}, 2)
        past = time.monotonic() - 1.0
        swept = clean.clean_job_sweep(rung, True, "run-budget", deadline=past)
        self.assertEqual(swept["incomplete"], "dry-run-budget")
        comp = clean.clean_compress({clean.CLEAN_COMPRESS_NAME}, True, {"compressLogsRoots": ["~"], "compressLogsIdleDays": 1}, deadline=past)
        self.assertEqual(comp["incomplete"], "dry-run-budget")


    def test_one_rung_can_hit_the_budget_before_any_other_stage(self):
        clock = [0.0]
        def discover(*args):
            clock[0] += 46
            return [], []
        with mock.patch.object(clean, "clean_extra_discover", side_effect=discover), \
                mock.patch.object(clean, "clean_inventory") as inventory, \
                mock.patch.object(clean.time, "monotonic", lambda: clock[0]):
            out = self.cli("clean", "--dry-run", "--only", "project-dependencies")
        self.assertEqual(out["dryRunBudgetSeconds"], 45)
        self.assertEqual(out["nextRung"], "routine")
        self.assertTrue(out["truncated"])
        self.assertEqual(out["items"], [])
        inventory.assert_not_called()
        self.assertIsNone(getattr(core.REAP_PROBE, "cleanDeadline", None))

    def test_compression_stops_inside_a_single_large_folder_without_counting_unchecked_files(self):
        root = self.home / "logs"
        root.mkdir()
        clock, calls = [0.0], []
        real = os.lstat
        def stat(path, *args, **kwargs):
            if str(path).endswith(".log"):
                calls.append(path)
                clock[0] += 1
            return real(path, *args, **kwargs)
        with mock.patch.object(clean.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(clean.os, "walk", return_value=[(str(root), [], ["a.log", "b.log", "c.log"])]), \
                mock.patch.object(clean.os, "lstat", side_effect=stat):
            out = clean.clean_compress({clean.CLEAN_COMPRESS_NAME}, True, {"compressLogsRoots": ["logs"], "compressLogsMode": "gzip"}, deadline=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["incomplete"], "dry-run-budget")
        self.assertEqual(out["planned"], 0)
