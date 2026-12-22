"""Regression tests for TrimReaper disk-cleanup coverage & scheduler fixes."""
import os
import time
import unittest
from unittest import mock

from helpers import Home
from trimreaper import clean, core


class V0313Fixes(Home):
    def test_dev_tool_caches_include_splash_carl_clack(self):
        tools = {spec["tool"]: spec for spec in clean.CLEAN_DEV_TOOL_CACHES}
        self.assertIn("splash-prefix-cache", tools)
        self.assertIn("splash", tools["splash-prefix-cache"]["busy"])
        self.assertIn(("Library", "Caches", "Splash", "prefix-cache"), tools["splash-prefix-cache"]["paths"])
        self.assertIn("carl-npm-cache", tools)
        for spec in clean.CLEAN_DEV_TOOL_CACHES:  # installed plugins live there; it is no cache
            self.assertNotIn((".codex", "plugins", "cache"), spec["paths"])
        self.assertIn("clack-cas", tools)

    def test_vm_trim_threshold_covers_under_4gb_colima(self):
        self.assertEqual(clean.CLEAN_VM_TRIM_MIN_BYTES, 2 << 30)

    def test_tool_prune_noop_latch_resets_when_cache_shrank(self):
        store = self.home / "pnpm-store"
        self.put(store, "blob", b"x" * (128 << 10))
        runs = self.home / "runs.log"
        bindir = self.home / "fake-bin"
        bindir.mkdir()
        noop = bindir / "fake-pnpm"
        noop.write_text(f"#!/bin/sh\necho run >> '{runs}'\n")
        noop.chmod(0o755)
        tools = ({"name": "pnpm", "argv": [str(noop), "store", "prune"], "busy": ("fake-pnpm-busy",),
                  "where": lambda: [str(store)]},)
        with mock.patch.object(clean, "CLEAN_TOOLS", tools), \
                mock.patch.object(clean, "CLEAN_TOOL_PRUNE_NOOP_BYTES", 32 << 10), \
                mock.patch.object(clean, "CLEAN_TOOL_PRUNE_GROWTH_BYTES", 256 << 10):
            self.cli("clean", "--only", "pnpm")
            self.assertEqual(len(runs.read_text().splitlines()), 1)
            out2 = self.cli("clean", "--only", "pnpm")
            self.assertTrue(next(i for i in out2["items"] if i["name"] == "pnpm").get("keep", "").startswith("prune-freed-nothing-last-pass:"))
            self.assertEqual(len(runs.read_text().splitlines()), 1)
            (store / "blob").write_bytes(b"x" * (16 << 10))
            out3 = self.cli("clean", "--only", "pnpm")
            self.assertEqual(next(i for i in out3["items"] if i["name"] == "pnpm")["outcome"], "cleaned", out3)
            self.assertEqual(len(runs.read_text().splitlines()), 2)

    def test_compress_logs_min_bytes_default_and_policy_override(self):
        logs = self.home / ".agent-history"
        medium = self.put(logs, "medium.jsonl", b"a" * (24 * 1024))
        tiny = self.put(logs, "tiny.jsonl", b"b" * 1000)
        future = time.time() + 5 * 86400
        self.write_config({"policy": {"compressLogsRoots": ["~/.agent-history"], "compressLogsIdleDays": 1, "compressLogsMode": "gzip"}})
        with mock.patch.object(clean, "now", lambda: future), \
                mock.patch.object(clean, "clean_compress_held", lambda p: False):
            out = self.cli("clean", "--dry-run", "--only", "compress-logs")
        self.assertEqual(out["compress"]["planned"], 1, out)

        self.write_config({"policy": {"compressLogsRoots": ["~/.agent-history"], "compressLogsIdleDays": 1, "compressLogsMode": "gzip", "compressLogsMinBytes": 65536}})
        with mock.patch.object(clean, "now", lambda: future), \
                mock.patch.object(clean, "clean_compress_held", lambda p: False):
            out2 = self.cli("clean", "--dry-run", "--only", "compress-logs")
        self.assertEqual(out2["compress"]["planned"], 0, out2)

    def test_tick_defers_cleanup_owner_busy_without_exit_3(self):
        def fake_auto(conn, policy, actions, errors, event=None):
            errors.append({"clean": "auto", "error": "cleanup-owner-busy:another deletion pass is active"})

        with mock.patch.object(clean, "clean_auto", side_effect=fake_auto), \
                mock.patch.object(core, "reap_scratch_regen", side_effect=core.ReapRefused("cleanup-owner-busy:busy")):
            out = self.cli("tick", expect=0)
        self.assertEqual(out["errors"], [])
        self.assertEqual(len(out.get("deferred", [])), 2, out)


if __name__ == "__main__":
    unittest.main()
