"""Fixtures: a throwaway home, real git repositories with a bare remote, and the CLI run in-process."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from trimreaper import clean, cli, core

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
DAY = 86400
# Every environment variable the source reads as a place on disk. A throwaway home clears them all: inherited from the shell that
# runs the suite, `XDG_DATA_HOME` alone points the `cli-releases` rule at this machine's real `<data home>/<tool>/releases/`, and
# its removals would leave their receipts in the throwaway home. test_isolation.py fails when the source reads one not listed here.
LOCATION_VARIABLES = ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "CARGO_HOME", "CODEX_HOME", "COLIMA_HOME",
                      "UV_CACHE_DIR", "HF_HOME", "HF_HUB_CACHE", "OLLAMA_MODELS", "PLAYWRIGHT_BROWSERS_PATH", "XWIN_CACHE_DIR",
                      "LINACK_CACHE_DIR", "CLACK_CACHE_DIR", "DOCKER_HOST", "TRIMREAPER_UPDATE_CACHE")


class Home(unittest.TestCase):
    """Everything happens below a temporary directory: the reap home, its clones, the remotes and the state."""

    config_extra: dict = {}
    core_disk_percent = None  # a class that needs a known ENGINE disk level sets this; the real disk must never leak into a tick

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="trimreaper-test-")))
        self.home = self.tmp / "home"
        self.dev = self.home / "dev"
        self.remotes = self.tmp / "remotes"
        for path in (self.dev, self.remotes):
            path.mkdir(parents=True)
        self.config_file = self.tmp / "config.json"
        self.write_config({})
        env = mock.patch.dict(os.environ, {"TRIMREAPER_HOME": str(self.home), "TRIMREAPER_CONFIG": str(self.config_file),
                                           "HOME": str(self.home), **GIT_ENV})
        env.start()
        self.addCleanup(env.stop)
        for name in LOCATION_VARIABLES:   # the patch restores them when the test ends
            os.environ.pop(name, None)
        # The clean pass never reaches this machine's tools, caches or disk level from a test: none by default, fakes per test.
        for patch in (mock.patch.object(clean, "CLEAN_TOOLS", ()), mock.patch.object(clean, "CLEAN_FOLDERS", ()),
                      # nor this machine's shared and per-user temp/cache folders (a tick scanned the real /var/folders and failed on macOS-owned EPERM folders)
                      # Session leftovers have their own host roots independent of HOME and clean_temp_roots.
                      mock.patch.object(clean, "clean_leftover_roots", lambda: []),
                      mock.patch.object(clean, "clean_temp_roots", lambda hours=None: []),
                      mock.patch.object(clean, "clean_clone_roots", lambda: []),
                      mock.patch.object(clean, "clean_darwin_cache_dir", lambda: None),
                      mock.patch.object(clean, "clean_swap_report", lambda errors: None),
                      mock.patch.object(clean, "disk_state", lambda: {"path": str(self.tmp), "usedPercent": 50, "freeBytes": 10 ** 12})):
            patch.start()
            self.addCleanup(patch.stop)
        # The engine's tick reads the same machine's disk: on a host at or above the warn watermark the real level
        # leaks extra pressure actions into tests that expect a steady tick (J-3763). Ladder fakes the engine disk
        # with its own fixture bytes instead of this fixed reading.
        if self.core_disk_percent is not None:
            percent = self.core_disk_percent
            patch = mock.patch.object(core, "disk_state",
                                      lambda: {"path": str(self.tmp), "usedPercent": percent, "freeBytes": 10 ** 12})
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.remove_tmp)
        # Synthetic old ctimes: aging cannot rewind ctime, so an aged entry's identity and change stamp are recorded and
        # read back as old. Any later chmod, write, replacement or preserved-time copy keeps its real ctime.
        self.aged_changes = {}

        def changed(info):
            key = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
            return max(info.st_mtime, self.aged_changes.get(key, info.st_ctime))

        for module in (core, clean):  # the clean pass reads the engine's names as its own globals (as when vendored)
            patch = mock.patch.object(module, "reap_scratch_changed", side_effect=changed)
            patch.start()
            self.addCleanup(patch.stop)
        clean.CLEAN_IDLE_CACHE.clear()
        self.addCleanup(clean.CLEAN_IDLE_CACHE.clear)

    def remove_tmp(self):
        subprocess.run(["chmod", "-R", "u+rwx", str(self.tmp)], capture_output=True)
        subprocess.run(["rm", "-rf", str(self.tmp)], capture_output=True)

    def write_config(self, extra: dict):
        config = {"cloneBases": [{"path": "~/dev"}], "worktreeHomes": [], **self.config_extra, **extra}
        self.config_file.write_text(json.dumps(config))

    # ---- the CLI ---------------------------------------------------------------------------------------------------

    def cli(self, *args: str, expect: int = 0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        if code != expect:
            self.fail(f"trimreaper {' '.join(args)} exited {code}, expected {expect}\nstdout: {out.getvalue()}\nstderr: {err.getvalue()}")
        text = out.getvalue() if code in (0, 3) else err.getvalue()  # 3: the pass ran; its JSON (naming the errors) is on stdout
        return json.loads(text) if text.strip() else None

    def state(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.home / ".local" / "state" / "trimreaper" / "state.sqlite3"))
        self.addCleanup(conn.close)  # Also cover callers that keep a connection until fixture teardown.
        return conn

    def add_job(self, job: str, cwd: Path | None = None, status: str = "done", finished_ago: float = 3600):
        args = ["job", "add", job, "--status", "running"]
        if cwd is not None:
            args += ["--cwd", str(cwd)]
        self.cli(*args)
        if status != "running":
            self.cli("job", "status", job, status)
        if status in ("done", "failed", "cancelled"):
            with contextlib.closing(self.state()) as conn, conn:
                conn.execute("UPDATE jobs SET finished_at=? WHERE id=?", (time.time() - finished_ago, job))

    # ---- git -------------------------------------------------------------------------------------------------------

    def git(self, repo: Path, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env={**os.environ, **GIT_ENV})
        if done.returncode:
            self.fail(f"git {' '.join(args)} failed: {done.stderr}")
        return done.stdout

    def clone(self, name: str, ignored=("node_modules/", "target/", "dist/", ".env*"), tracked=None) -> Path:
        """A clone with one pushed commit; `ignored` goes in its .gitignore."""
        remote = self.remotes / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
        repo = self.dev / name
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "remote", "add", "origin", str(remote))
        (repo / ".gitignore").write_text("".join(f"{line}\n" for line in ignored))
        for rel, text in (tracked or {"README.md": "hello\n"}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "first")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        return repo

    @staticmethod
    def put(root: Path, rel: str, data: bytes = b"x" * 4096) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def age(self, path: Path, days: float):
        """Backdate a tree's mtimes (files and folders), and the time written in every git reflog entry inside it: idleness
        reads a reflog's last entry, not its mtime."""
        stamp = time.time() - days * DAY
        for current, dirs, files in os.walk(path, topdown=False):
            for name in files:
                full = os.path.join(current, name)
                if os.path.basename(os.path.dirname(full)) == "logs" or f"{os.sep}logs{os.sep}" in full:
                    Home.backdate_reflog(full, stamp)
            for name in files + dirs:
                os.utime(os.path.join(current, name), (stamp, stamp), follow_symlinks=False)
        os.utime(path, (stamp, stamp))
        aged = getattr(self, "aged_changes", None)
        if aged is not None:
            if path.is_file() or path.is_symlink():
                info = path.lstat()
                aged[(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)] = info.st_mtime
            for current, dirs, files in os.walk(path, followlinks=False):
                for entry in [Path(current), *(Path(current) / name for name in dirs + files)]:
                    info = entry.lstat()
                    aged[(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)] = info.st_mtime

    @staticmethod
    def backdate_reflog(path: str, stamp: float):
        try:
            text = Path(path).read_text()
        except (OSError, UnicodeError):
            return
        lines = []
        for line in text.splitlines():
            head, tab, message = line.partition("\t")
            parts = head.split(" ")
            if len(parts) >= 6 and parts[-2].isdigit() and parts[-1][:1] in "+-":
                parts[-2] = str(int(stamp))
            lines.append(" ".join(parts) + tab + message)
        Path(path).write_text("\n".join(lines) + ("\n" if text.endswith("\n") else ""))


class ScratchHome(Home):
    """Kept for the scratch suites: the synthetic-ctime fixture now lives in Home, so every suite ages folders the same way."""
