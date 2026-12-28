"""`trimreaper clean`: free space outside agent jobs, on any machine, for any user.

Three things, each with its own rule:

* Tool caches go through the tool's own cleaner (`npm cache clean --force`, `uv cache prune`, `brew cleanup` ...), and only
  while that tool is not running. Cargo's registry and Xcode's DerivedData have no cleaner: each of their folders goes
  through the engine's guarded removal instead.
* Agent worktrees: linked git worktrees left by Claude Code, Codex, Cursor, Conductor and the like. One goes when it is idle,
  unlocked, clean, holds nothing git ignores but build output, holds no protected name, no process uses it, and every commit
  its HEAD ever pointed at is still on a branch, tag or remote. It goes through the guarded removal; its branch stays.
* Stale build/session debris and superseded browser builds use guarded removal; models and disk images are report-only.

Planning reads only names, sizes and times; dedupe-clones and compress-logs read a file's bytes to compare and compress it. Space freed is the volume's free space after minus before.
Everything between the `trimreaper clean` markers can be vendored byte for byte after the engine, like the engine itself
(docs/EMBEDDING.md): it reads the engine's names and the host's names as globals, and every name it defines starts with
`clean_` or `CLEAN_`.
"""
from __future__ import annotations

import ctypes
import json
import re
import os
import shutil
import struct
import subprocess
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .core import *  # noqa: F401,F403  (the body reads the engine's and host's names as globals, as it does when vendored)
from .core import ReapRefused
from .host import reap_worktree_homes

# The host names the clean pass reads besides core.HOST_NAMES (checked by tests/test_embedding.py).
CLEAN_HOST_NAMES = ("reap_worktree_homes",)

# >>> trimreaper clean >>>
CLEAN_TOOL_SECONDS = 900       # one native cleaner; longer is a named timeout
CLEAN_SIZE_SECONDS = 20        # one size walk; longer is reported as incomplete
CLEAN_AUTO_SECONDS = 600       # stampede guard: retry sustained pressure at most once per ten minutes
CLEAN_AUTO_QUIET_SECONDS = 3600  # ... and after a pass that removed nothing, once per hour: the windows it waits for are hours long
CLEAN_AUTO_RUNNING_SECONDS = 1800  # a climbing pass can take minutes: no second pass starts while one stamped itself running this recently
CLEAN_AUTO_KEY = "clean:auto"
CLEAN_STEADY_KEY = "clean:steady"
# Every tool this pass starts is local cleanup: no analytics, version-check, update-notice or model-hub telemetry.
CLEAN_TOOL_ENV = {"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_ENV_HINTS": "1", "HOMEBREW_NO_AUTOREMOVE": "1",
                  "HOMEBREW_NO_ANALYTICS": "1", "DO_NOT_TRACK": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
                  "NPM_CONFIG_UPDATE_NOTIFIER": "false", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}  # cleanup never uninstalls a formula
# Tools run from the home folder, so a project's own config (.npmrc, a pinned yarn) never changes which cache they clean.


def clean_home(*rel: str) -> str:
    return str(Path(reap_home(), *rel))


class CLEAN_DRY_LIMIT(Exception):
    """Stop an unfinished preview, never return unvetted candidates from it."""


def clean_budget_check() -> None:
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    if deadline is not None and time.monotonic() >= deadline:
        raise CLEAN_DRY_LIMIT


@contextmanager
def clean_budget_share(share: float):
    """Give one stage of a preview `share` of the time that is left, so that a slow stage leaves time for those after it. A real pass has
    no budget and is not bounded here."""
    whole = getattr(REAP_PROBE, "cleanDeadline", None)
    if whole is None:
        yield
        return
    at = time.monotonic()
    REAP_PROBE.cleanDeadline = min(whole, at + max(0.0, whole - at) * share)
    try:
        yield
    finally:
        REAP_PROBE.cleanDeadline = whole


def clean_budget_spent() -> bool:
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    return deadline is not None and time.monotonic() >= deadline


def clean_unchecked(*names) -> None:
    """Name rules a preview had no time to finish: what it proved before is reported, the rest is never listed."""
    clean_memo_put("unchecked", (clean_memo_get("unchecked") or set()) | set(names))


def clean_unfinished(*names) -> None:
    """Inside an `except`: a stage a preview cut off ends here, with its rules named. Any other refusal is raised again."""
    if not clean_budget_spent():
        raise
    clean_unchecked(*names)


def clean_pool(workers: int):
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    return ThreadPoolExecutor(max_workers=workers, initializer=setattr, initargs=(REAP_PROBE, "cleanDeadline", deadline))


def clean_run(argv: list[str], timeout: float) -> tuple[int, str]:
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return 124, ""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                              timeout=timeout, env={**os.environ, **CLEAN_TOOL_ENV}, cwd=clean_home())
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 127, ""
    return done.returncode, done.stdout


def clean_env_dir(variable: str, default: str, *tail: str):
    def where():
        base = os.environ.get(variable)
        return [os.path.join(os.path.expanduser(base) if base else clean_home(default), *tail)]
    return where


def clean_linack_cache() -> list[str]:
    base = os.environ.get("XDG_CACHE_HOME") or clean_home(".cache")
    return [os.environ.get("LINACK_CACHE_DIR") or os.path.join(base, "linack")]


def clean_asked(*argv: str):
    """The cache folder as the tool itself reports it."""
    def where():
        code, out = clean_run(list(argv), 15)
        line = out.strip().splitlines()[-1].strip() if code == 0 and out.strip() else ""
        return [line] if os.path.isabs(line) else []
    return where


def clean_yarn_classic() -> str | None:
    code, out = clean_run(["yarn", "--version"], 15)
    return None if code == 0 and out.strip().startswith("1.") else "yarn-2-or-later-keeps-its-cache-per-project"


def clean_simctl() -> str | None:
    return None if clean_run(["xcrun", "--find", "simctl"], 15)[0] == 0 else "xcode-missing"  # after clean_installed("xcrun")


def clean_docker_up() -> str | None:
    """Docker is running here: its endpoint is a local unix socket (never DOCKER_HOST or a context naming another machine)."""
    host = os.environ.get("DOCKER_HOST")
    if host is None:
        code, out = clean_run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 15)
        host = out.strip() if code == 0 else ""
    if not host.startswith("unix://"):
        return "docker-endpoint-not-local:" + (host.split("://")[0] or "unknown")
    return None if clean_run(["docker", "info", "--format", "{{.ServerVersion}}"], 15)[0] == 0 else "docker-not-running"


def clean_docker_ready() -> str | None:
    reason = clean_docker_up()
    if reason:
        return reason
    code, out = clean_run(["ps", "-axww", "-o", "pid=,command="], 30)
    if code != 0 or not out.strip():
        return "probe-failed:docker-build-processes"
    for line in out.splitlines():
        tokens = line.split()[1:]
        for index, token in enumerate(tokens):
            program = os.path.basename(token).lower()
            tail = tokens[index + 1:]
            if program in ("docker-buildx", "buildkitd", "buildctl") or (program == "docker" and
                    any(word in ("build", "buildx") for word in tail)):
                return "in-use:docker-build"
    return None


def clean_colima_trim() -> tuple[int, str] | None:
    host = os.environ.get("DOCKER_HOST")
    if host is None:
        code, out = clean_run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 15)
        host = out.strip() if code == 0 else ""
    if host.startswith("unix://") and ".colima" in Path(host[7:]).parts:
        return clean_run(["colima", "ssh", "--", "sudo", "fstrim", "-av"], CLEAN_TOOL_SECONDS)
    return None


def clean_installed(program: str) -> str | None:
    """Why `program` cannot run, or None. On macOS, /usr/bin/pip3, xcrun and the like are stubs that open an "install the
    developer tools" window when the Command Line Tools are missing; such a stub counts as missing."""
    found = shutil.which(program)
    if not found:
        return "tool-missing"
    if found.startswith("/usr/bin/") and os.uname().sysname == "Darwin" and clean_run(["/usr/bin/xcode-select", "-p"], 15)[0] != 0:
        return "tool-missing:command-line-tools-not-installed"
    return None


def clean_cargo_roots() -> list[str]:
    base = os.environ.get("CARGO_HOME")
    base = os.path.expanduser(base) if base else clean_home(".cargo")
    return [os.path.join(base, "registry", "cache"), os.path.join(base, "registry", "src"),
            os.path.join(base, "git", "checkouts")]


# A tool cache is cleaned by its own tool. `busy`: process names that keep it as it is. `deep` runs only when asked for. `minBytes`: a
# cache this small is left alone (each pass ran brew/go/yarn/pnpm/pip cleaners ~50 times a day for ~0 bytes; 2026-12-02).
CLEAN_TOOLS = (
    {"name": "npm", "argv": ["npm", "cache", "clean", "--force"], "busy": (), "gate": "npm", "where": clean_env_dir("npm_config_cache", ".npm", "_cacache"),
     "minBytes": 256 << 20},
    {"name": "pnpm", "argv": ["pnpm", "store", "prune"], "busy": ("pnpm",), "where": clean_asked("pnpm", "store", "path"), "minBytes": 256 << 20},
    {"name": "yarn", "argv": ["yarn", "cache", "clean"], "busy": ("yarn",), "where": clean_asked("yarn", "cache", "dir"), "ready": clean_yarn_classic,
     "minBytes": 256 << 20},
    {"name": "bun", "argv": ["bun", "pm", "cache", "rm"], "busy": ("bun",), "where": clean_env_dir("BUN_INSTALL_CACHE_DIR", ".bun/install/cache"),
     "minBytes": 256 << 20},
    {"name": "uv", "argv": ["uv", "cache", "prune"], "busy": ("uv", "uvx"), "where": clean_asked("uv", "cache", "dir"),
     "argvLarge": ["uv", "cache", "clean"], "largeBytes": 2 << 30, "minBytes": 256 << 20},
    {"name": "pip", "argv": ["pip3", "cache", "purge"], "busy": ("pip", "pip3"), "where": clean_asked("pip3", "cache", "dir"), "minBytes": 256 << 20},
    {"name": "go", "argv": ["go", "clean", "-cache", "-testcache", "-fuzzcache"], "busy": ("go",), "where": clean_asked("go", "env", "GOCACHE"),
     "minBytes": 256 << 20},
    {"name": "homebrew", "argv": ["brew", "cleanup", "--prune=all"], "busy": ("brew",), "where": clean_asked("brew", "--cache"), "minBytes": 256 << 20},
    {"name": "linack", "argv": ["linack", "gc", "--all"], "busy": ("linack",), "gate": "native-cache", "where": clean_linack_cache, "minBytes": 256 << 20},
    {"name": "clack", "argv": ["clack", "cache", "gc", "--max-size", "1G"], "argvFallback": ["clack", "cache", "gc"], "busy": ("clack", "clackc"),
     "gate": "native-cache", "where": lambda: [os.environ.get("CLACK_CACHE_DIR") or clean_home(".cache", "clack", "cas")], "minBytes": 1 << 30},
    {"name": "simulators", "deep": True, "argv": ["xcrun", "simctl", "delete", "unavailable"], "busy": ("simulator",), "ready": clean_simctl},
    {"name": "docker-build-cache", "argv": ["docker", "builder", "prune", "-af"], "busy": (), "ready": clean_docker_ready},
    {"name": "go-modules", "deep": True, "argv": ["go", "clean", "-modcache"], "busy": ("go", "gopls"), "where": clean_asked("go", "env", "GOMODCACHE")},
    {"name": "docker-images", "deep": True, "argv": ["docker", "image", "prune", "-af"], "busy": (), "ready": clean_docker_ready},
)
# Caches with no cleaner of their own: each folder directly inside a root goes through the guarded removal.
CLEAN_FOLDERS = (
    {"name": "cargo-registry", "busy": ("cargo", "rustc", "rust-analyzer", "clippy-driver"), "roots": clean_cargo_roots},
    {"name": "xcode-derived-data", "busy": ("xcode", "xcodebuild", "swift-frontend", "sourcekit-lsp"),
     "roots": lambda: [clean_home("Library", "Developer", "Xcode", "DerivedData")]},
    # cargo-xwin's downloaded Windows SDK and CRT: regenerable, refetched by the next `cargo xwin build`; only when it is this big.
    {"name": "cargo-xwin", "busy": ("cargo", "cargo-xwin", "xwin", "rustc", "clang-cl", "lld-link"), "minBytes": 512 << 20,
     "roots": lambda: [os.path.expanduser(os.environ["XWIN_CACHE_DIR"])] if os.environ.get("XWIN_CACHE_DIR")
     else [clean_home("Library", "Caches", "cargo-xwin"), clean_home(".cache", "cargo-xwin")]},
    # SwiftPM's regenerable download/manifest/repository cache (never touches Library/org.swift.swiftpm security/configuration/SDKs).
    {"name": "swiftpm-cache", "busy": ("swift", "swift-build", "swift-package", "swift-frontend", "xcodebuild", "sourcekit-lsp"),
     "roots": lambda: [clean_home("Library", "Caches", "org.swift.swiftpm"), clean_home(".cache", "org.swift.swiftpm")]},
    # Xcode CoreSimulator download/dyld caches only (never Devices, Runtimes, Archives or DeviceSupport).
    {"name": "core-simulator-caches", "busy": ("simulator", "com.apple.coresimulator.coresimulatorservice", "xcodebuild", "simctl"),
     "roots": lambda: [clean_home("Library", "Developer", "CoreSimulator", "Caches")] if os.uname().sysname == "Darwin" else []},
)
CLEAN_WORKTREES = "worktrees"
CLEAN_EXTRA_NAMES = ("rust-build-output", "project-dependencies", "agent-leftovers", "browser-clones", "chrome-headless", "playwright", "dev-tool-caches",
                     "darwin-user-caches", "finished-jobs", "dedupe-clones", "compress-logs", "tagged-caches", "cli-releases",
                     "coordinator-outputs", "release-scratch", "temp-build-caches", "overflow-retention", "swift-module-caches")
CLEAN_EXACT_RULES = ("project-dependencies", "rust-build-output", "temp-build-caches", "swift-module-caches")
CLEAN_RUST_BUSY = ("cargo", "rustc", "rust-analyzer", "clippy", "clippy-driver", "cargo-clippy")
CLEAN_NAMES = tuple(t["name"] for t in CLEAN_TOOLS) + tuple(f["name"] for f in CLEAN_FOLDERS) + (CLEAN_WORKTREES,) + CLEAN_EXTRA_NAMES

# ---- the ladder -----------------------------------------------------------------------------------------------------------------
# When the routine rules cannot reach the goal, the pass climbs these rungs one at a time and stops at the first that does. A rung
# widens one kind of window and never relaxes a proof that protects work or secrets: a starting or running job's folder, a folder a
# process uses, a protected name (.env*, .dev.vars*, .wrangler, .vercel), a release artifact, a primary clone's own source and
# a folder holding git state nobody proved saved all stay, whatever the rung. Only the last rung touches unsaved work, and only
# after a verified archive of it (bundles for commits, a hashed tar for files).
CLEAN_RUNGS = ("routine", "idle-repositories", "worktrees-and-finished-jobs", "pinned-folders", "unmarked-retention", "archive-then-remove")
CLEAN_STEADY = "steady"
CLEAN_LADDER_SECONDS = 1200                    # an automatic pass begins no further rung after this; the next one goes on with that rung
CLEAN_DRY_RUN_SECONDS = 45                     # default wall-clock budget for a dry-run clean pass across rungs, job sweep, dedupe and compress
CLEAN_DRY_PLAN_SHARE = 0.75                    # of the time left, what planning one rung of a preview may take; the rest sizes what it found
CLEAN_DRY_DISCOVERY_SHARE = 0.5                # ... and of that, what looking for folders may take before the checks begin
CLEAN_OWNER_WAIT_SECONDS = 300                 # how long an automatic pass waits for another worker's sweep (2026-12-28: they took up to 221 s)
CLEAN_LADDER_CURSOR = "clean:ladder-next-v1"   # {"rung", "at"}: where to go on, never a permission; older than CLEAN_LADDER_CURSOR_HOURS it is ignored
CLEAN_LADDER_CURSOR_HOURS = 6
CLEAN_STEADY_NAMES = ("rust-build-output", "project-dependencies", "finished-jobs", "dedupe-clones", "compress-logs", "tagged-caches", "overflow-retention")   # the quiet pass takes nothing else
CLEAN_POLICY = {"cleanEscalate": True, "cleanEscalateRepoHours": 2, "cleanEscalateWorktreeHours": 24, "cleanEscalateJobHours": 24,
                "cleanEscalatePinnedHours": 24, "cleanSteadyHours": 6, "cleanSteadyRepoDays": 3, "cleanSteadyJobHours": 48,
                "worktreeIdleDays": 7, "projectIdleHours": 48, "taggedCacheIdleHours": 6,
                "cleanEmergencyPercent": 90, "cleanEmergencyHours": 6,
                "cliReleasesKeep": 3, "coordinatorRoots": [".cache/ut-coordinator"], "coordinatorJobCommand": ["ut-coordinator", "job-get"],
                "coordinatorJobListCommand": None, "compressLogsMode": "apfs",
                "releaseScratchRoots": [".cache/agent-scratch"]}   # the fallbacks of a host whose policy predates a key
CLEAN_OUTPUT_PROOF = ("clean", "pushed", "ignored", "untracked")
CLEAN_IGNORED_PROOF = ("ignored", "untracked")      # regenerable output needs git to ignore it and track none of it, not a clean tree
CLEAN_REFUSED_SECONDS = 86400    # a removal the filesystem refused is not retried for this long, unless the folder changed
CLEAN_REFUSED_PREFIX = "clean:refused:"
CLEAN_TOOL_PRUNE_PREFIX = "clean:tool-prune:"
CLEAN_TOOL_PRUNE_NOOP_BYTES = 16 << 20      # freeing less than this (and <1% of the cache) counts as ~nothing
CLEAN_TOOL_UNSIZED_HOURS = 6                # a cache too large to size is pruned at most this often: nothing says whether it grew
CLEAN_TOOL_PRUNE_GROWTH_BYTES = 256 << 20   # skip re-running a no-op tool prune until the cache grows by at least this much
CLEAN_REFUSED_CAUSES = ("removal-error:", "removal-stopped:filesystem", "removal-stopped:foreign", "removal-stopped:mountpoint",
                        "filesystem-protected", "foreign-owner", "not-owned-by-user", "mountpoint", "protected-leaf-appeared", "nested-git-appeared")
CLEAN_JOB_REGENERABLE = re.compile(r"(?i)^(?:fixtures?|candidates?|deploy.*|release-?candidates?|.*-candidates?|candidate-.*|.*-fixtures?|fixtures?-.*|"
                                   r"checkouts?|wt|worktrees?|.*-wt|builds?|dist|out|outputs?|native-runs|runs|tmp|temp)$")
CLEAN_JOB_SECONDS = 120          # wall clock one rung's job sweep may spend, dry run or not
CLEAN_SMALL_TEMP_DIR_BYTES = 1 << 20         # tempRoot debris dirs smaller than 1 MiB use batched lsof snapshots + wall-clock cap
CLEAN_SMALL_TEMP_DIR_BATCH_MIN = 5           # only batch when a rung has at least this many eligible tiny temp dirs
CLEAN_SMALL_TEMP_DIR_TABLE_TTL = 2.0         # seconds before refreshing the shared process table during tiny temp-dir sweeps
CLEAN_SMALL_TEMP_DIR_SECONDS = 60.0          # wall clock cap for tiny temp-dir leftovers per rung so offload/ticks never starve
CLEAN_RELEASE_SUFFIXES = (".dmg", ".pkg", ".app", ".zip", ".tgz", ".tar.gz", ".tar.xz", ".xz", ".deb", ".rpm", ".msi", ".exe", ".appimage",
                          ".ipa", ".apk", ".whl", ".crate", ".vsix", ".nupkg")
CLEAN_TAGGED_WALK_SECONDS = 60     # wall clock one tagged cache's idle walk may spend; a walk that runs out keeps the folder
CLEAN_TAGGED_ESCALATED_HOURS = 2   # from the first rung up, a tagged cache may be this quiet at most
CLEAN_WIDE_OUTPUTS = {"dist": ("package.json",), "build": ("package.json",)}   # from the first rung up: ignored, untracked, never a release


def clean_setting(policy: dict, key: str):
    value = policy.get(key, CLEAN_POLICY[key])
    return CLEAN_POLICY[key] if value is None else value


def clean_profile(policy: dict, rung: int | str) -> dict:
    """What one rung of the ladder (or the steady pass) lets the gates accept. Windows an operator turned off (0) stay off."""
    days, hours = clean_setting(policy, "worktreeIdleDays"), clean_setting(policy, "projectIdleHours")
    tagged = clean_setting(policy, "taggedCacheIdleHours")
    if isinstance(tagged, bool) or not isinstance(tagged, (int, float)) or tagged < 0:
        raise HostError(f"policy taggedCacheIdleHours must be 0 (off) or a number of hours, not {json.dumps(tagged)}")
    profile = {"rung": rung, "name": rung if isinstance(rung, str) else CLEAN_RUNGS[rung], "worktreeHours": days * 24, "projectHours": hours,
               "taggedHours": tagged,
               "temp": dict(CLEAN_TEMP_IDLE_HOURS), "outputProof": CLEAN_OUTPUT_PROOF, "wide": False, "archive": False, "job": None, "tools": True,
               "reclaim": clean_reclaim_settings(policy)}
    if rung == CLEAN_STEADY:
        steady = clean_setting(policy, "cleanSteadyRepoDays") * 24
        profile.update(projectHours=max(hours, steady) if hours else 0, tools=False,
                       job={"hours": clean_setting(policy, "cleanSteadyJobHours"), "filter": "all", "pinned": False, "clones": True, "keepUnsaved": False})
        return profile
    if rung >= 1:
        profile.update(taggedHours=min(tagged, CLEAN_TAGGED_ESCALATED_HOURS) if tagged else 0)
        profile.update(projectHours=min(hours, clean_setting(policy, "cleanEscalateRepoHours")) if hours else 0,
                       temp={"shared": CLEAN_TEMP_ESCALATED_HOURS, "user": CLEAN_TEMP_ESCALATED_HOURS}, outputProof=CLEAN_IGNORED_PROOF,
                       wide=True, tools=False)
    if rung >= 2:
        profile["worktreeHours"] = min(profile["worktreeHours"], clean_setting(policy, "cleanEscalateWorktreeHours")) if days else 0
        profile["job"] = {"hours": clean_setting(policy, "cleanEscalateJobHours"), "filter": "regenerable", "pinned": False, "clones": True,
                          "keepUnsaved": True}
    if rung >= 3:
        profile["job"]["pinned"] = clean_setting(policy, "cleanEscalatePinnedHours")
    if rung >= 4:
        profile["job"]["filter"] = "all"
    if rung >= 5:
        profile["job"]["keepUnsaved"] = False
        profile["archive"] = True
    return profile


def clean_emergency(profile: dict, policy: dict, occupancy: dict) -> dict:
    """At or above cleanEmergencyPercent measured occupancy, the worktree and finished-job rungs (2 and up) accept folders idle
    cleanEmergencyHours instead of their normal windows. Every other gate (protected leaves, git proofs, processes, retention
    markers, unsaved work) is unchanged. An unmeasured disk is never an emergency."""
    used = occupancy.get("usedPercent") if occupancy else None
    limit, hours = clean_setting(policy, "cleanEmergencyPercent"), clean_setting(policy, "cleanEmergencyHours")
    if not isinstance(profile.get("rung"), int) or profile["rung"] < 2 or profile.get("archive") or used is None or not limit \
            or not hours or used < limit:
        return profile  # archive-then-remove (unsaved work) keeps its own windows, even in an emergency
    profile = dict(profile, emergency=True)
    if profile.get("worktreeHours"):
        profile["worktreeHours"] = min(profile["worktreeHours"], hours)
    if profile.get("job"):
        profile["job"] = dict(profile["job"], hours=min(profile["job"]["hours"], hours))  # pinned inputs keep their window
    return profile


def clean_ladder(policy: dict, escalate: bool | None) -> list:
    on = clean_setting(policy, "cleanEscalate") if escalate is None else escalate
    return list(range(len(CLEAN_RUNGS))) if on else [0]


def clean_tilde(path: str) -> str:
    for base in {str(reap_home()), str(Path.home())}:
        if reap_inside(path, base):
            return "~" + path[len(base):]
    return path


def clean_free() -> int | None:
    disk = clean_disk()
    return disk["freeBytes"] if disk else None


def clean_os_refusal(error: OSError) -> str:
    """A candidate failure never aborts independent candidates or authorizes a retry."""
    return ("missing:" if isinstance(error, FileNotFoundError) else "unreadable:") + reap_named(error)


def clean_look_failed(errors: list, label: str, path: str, error: OSError) -> None:
    """Record why a file or folder that a listing just named could not be looked at. One that is gone by now is done, not an error: temp
    folders change all the time, and a compiler's `*.o.tmp` that ended between the listing and the look made a whole pass exit 3. Not for
    the place a search starts at: that one missing may be a volume that is not there, and stays an error."""
    if not isinstance(error, FileNotFoundError):
        clean_error_once(errors, {"clean": label, "path": clean_tilde(str(path)), "error": clean_os_refusal(error)})


def clean_scan(path: str, label: str, errors: list, listed: bool = False) -> list:
    """What a folder holds; `listed` when the folder itself comes from a listing, so that it may be gone by now."""
    clean_budget_check()
    try:
        with os.scandir(path) as scan:
            return list(scan)
    except OSError as error:
        if listed:
            clean_look_failed(errors, label, path, error)
        else:
            errors.append({"clean": label, "path": clean_tilde(str(path)), "error": clean_os_refusal(error)})
        return []


def clean_error_once(errors: list, item: dict) -> None:
    if item not in errors:
        errors.append(item)


def clean_directory(entry, label: str, errors: list) -> bool:
    clean_budget_check()
    try:
        if not entry.is_dir(follow_symlinks=False):
            return False
        if label in (CLEAN_WORKTREES, "project-dependencies", "rust-build-output", "tagged-caches", "coordinator-outputs"):
            try:
                return entry.stat(follow_symlinks=False).st_dev == clean_home_device()
            except FileNotFoundError:
                return False  # the enumerated directory vanished before its device probe
        return True
    except OSError as error:
        clean_look_failed(errors, label, entry.path, error)
        return False


def clean_goals(policy: dict) -> tuple[float, float]:
    high, low = policy.get("cleanAtPercent", 85), policy.get("cleanToPercent", 80)  # a host's missing keys read as the engine's historical goals
    if high == 0 and not isinstance(high, bool):
        high = 85  # automatic off is not a refusal of an explicitly requested manual clean
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (high, low)) or not 0 < low < high <= 100:
        raise HostError("clean goals must satisfy 0 < cleanToPercent < cleanAtPercent <= 100")
    return high, low


def clean_disk() -> dict | None:
    try:
        return disk_state()
    except (OSError, HostError):
        return None


def clean_occupancy(disk: dict | None, low: float) -> dict:
    """Never infer exact capacity from the host's rounded df percentage."""
    used, free = (disk.get("usedBytes"), disk.get("freeBytes")) if disk else (None, None)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v < float("inf") for v in (used, free)) or used + free <= 0:
        return {"usedPercent": None, "remainingBytes": None, "goalMet": None}
    total = used + free
    excess = max(0, used * 100 - total * low)
    return {"usedPercent": used * 100 / total, "remainingBytes": int(-(-excess // 100)), "goalMet": excess == 0}


def clean_running() -> set:
    """Names of running programs: the first words of each command line that are not flags, as program names, so a script run
    by an interpreter counts as itself."""
    code, out = clean_run(["ps", "-axww", "-o", "pid=,command="], 30)
    if code != 0 or not out.strip():
        raise ReapRefused(f"probe-failed:ps:{code}")
    names, me = set(), str(os.getpid())
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid == me:
            continue
        for token in command.split()[:4]:  # `bash .../brew.sh`, `ruby -W1 .../brew.rb`, `node .../npm-cli.js`, `python -m pip`
            if not token.startswith("-"):
                names.add(clean_program(token))
    return names


def clean_running_in(table: dict | None, fresh: bool = False) -> set:
    """The running programs a check may go by. A plan passes the process snapshot all its checks share, and one look serves it; a removal
    passes none (or asks for `fresh`) and always looks again. 2026-12-22: one pass ran `ps` 1,316 times, once per folder, for 320 s."""
    if table is None or fresh:
        return clean_running()
    if "programs" not in table:
        table["programs"] = clean_running()
    return table["programs"]


def clean_program(token: str) -> str:
    """The program a command-line word names: no folder, no script suffix, no `-cli`."""
    name = os.path.basename(token).lower()
    for suffix in (".js", ".cjs", ".mjs", ".py", ".sh", ".rb"):
        name = name.removesuffix(suffix)
    return name.removesuffix("-cli")


# ---- npm: an install in progress, not a server that npx started ---------------------------------------------------------------------
# 2026-12-22: the npm cache (2.2 GB) was never cleaned, because any npm or npx process kept it and a server started with npx runs for
# days. What needs the cache is an install or a fetch, so the command decides: a script runner (`npm run`) reads no cache itself (an install
# its script starts is a process of its own), and `npx` or `npm exec` is done fetching once it has run a while and started its program.
# Everything else npm can do, and every command line this cannot read, still counts as an install.
CLEAN_NPM_RUNNERS = frozenset({"run", "run-script", "rum", "urn", "test", "t", "tst", "start", "stop", "restart"})
CLEAN_NPM_EXEC = frozenset({"exec", "x"})
CLEAN_NPM_FLAGS = frozenset({"-s", "--silent", "-q", "--quiet", "-d", "-dd", "-ddd", "--verbose", "-y", "--yes"})   # these take no value
CLEAN_NPM_STARTERS = frozenset({"env", "nice", "nohup", "sudo", "doas", "time", "timeout", "caffeinate", "command", "exec", "node", "sh", "bash", "zsh"})
CLEAN_NPM_FETCH_SECONDS = 600     # an npx younger than this may still be fetching, whatever it has started


def clean_ps_age(text: str) -> float:
    """Seconds from ps's elapsed time, `[[dd-]hh:]mm:ss`; 0 (just started) when it cannot be read."""
    match = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", text)
    if not match:
        return 0.0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return float(((days * 24 + hours) * 60 + minutes) * 60 + seconds)


def clean_ps_rows() -> list[tuple[str, str, float, str]]:
    """(pid, parent, age in seconds, command line) of every process but this one, read fresh. One that has ended and only waits for its
    parent to notice (a zombie) runs nothing and is left out."""
    code, out = clean_run(["ps", "-axww", "-o", "pid=,ppid=,stat=,etime=,command="], 30)
    if code != 0 or not out.strip():
        raise ReapRefused(f"probe-failed:ps:{code}")
    rows, me = [], str(os.getpid())
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[0] != me and not parts[2].startswith("Z"):
            rows.append((parts[0], parts[1], clean_ps_age(parts[3]), parts[4]))
    return rows


def clean_npm_command(command: str) -> str | None:
    """None when the command line runs no npm; else its npm command (`install`, `run`, ...), `exec` for npx, `unknown` when that is not
    certain. `ps` shows no quotes, so `--prefix="/my test" ci` reads as `--prefix=/my test ci`: the word right after npm is its command, and
    behind any option that can hold a value nothing is certain. npm is a path or a script name wherever it stands; the plain word counts
    near the start, behind nothing but options, settings and starters (`env A=1`, `nice -n 10`), and after another npm (`npm test && npm ci`).
    With more than one the most careful answer counts."""
    words, found, lead = command.split(), None, True
    for index, word in enumerate(words):
        program = clean_program(word)
        if program in ("npm", "npx") and not word.startswith("-") and (
                index <= 3 or lead or found or "/" in word or word.lower() != program):
            after = next((w.lower() for w in words[index + 1:] if w not in CLEAN_NPM_FLAGS), "-")
            named = "exec" if program == "npx" or after in CLEAN_NPM_EXEC else "unknown" if after.startswith("-") else after
            careful = {**dict.fromkeys(CLEAN_NPM_RUNNERS, 1), "exec": 2, None: 0}
            if careful.get(named, 3) > careful.get(found, 3):
                found = named
        lead = lead and (word.startswith("-") or "=" in word or word.isdigit() or program in CLEAN_NPM_STARTERS)
    return found


CLEAN_NPX_TITLE = ["npm", "exec"]   # npm gives its process this title as soon as it runs, whether it was started as npx or as npm


# A program that starts one npx and stays until it ends, and can do nothing else: a version manager's shim, which is itself called npx, and
# `timeout` with nothing but the time in front of npx. Whatever is not exactly one of these is none: a shell or npm may have run something
# before that still runs from its folder, and an option may take the next word as its value.
CLEAN_NPX_WRAPPER = re.compile(r"(?:(?:/\S*/)?g?timeout \d+[smhd]? )?(?:/\S*/)?npx(?: |$)")


def clean_npx_wrapper(command: str) -> bool:
    """Whether this only waits for the one npx it started."""
    return CLEAN_NPX_WRAPPER.match(command) is not None


def clean_npm_gate(kind: str) -> None:
    """ReapRefused while an npm install or fetch is, or may be, in progress. `npx` (the folders npx runs programs from) also needs every
    running npx to show, by a path below `_npx`, where its program runs from: a program that hides its path could be running from the folder
    being judged. Any other `node_modules` proves nothing, a server may well start a tool of the project it works in."""
    rows = clean_ps_rows()
    children: dict[str, list] = {}
    for row_ in rows:
        children.setdefault(row_[1], []).append(row_)
    for pid, _, age, command in rows:
        named = clean_npm_command(command)
        if named is None or named in CLEAN_NPM_RUNNERS:
            continue
        if named != "exec":
            raise ReapRefused(f"in-use:npm-{re.sub(r'[^a-z0-9-]', '', named)[:24] or 'unknown'}:pid {pid}")
        started, below, seen = children.get(pid, []), [], {pid}
        if not started or age < CLEAN_NPM_FETCH_SECONDS:
            raise ReapRefused(f"in-use:npx-may-be-fetching:pid {pid}")
        # A wrapper runs nothing of its own from a folder, and each npx it started has its own turn in this loop.
        if kind != "npx" or clean_npx_wrapper(command) and all(child[3].split()[:2] == CLEAN_NPX_TITLE for child in started):
            continue
        pending = list(started)
        while pending:
            child = pending.pop()
            # An npx that the program started has a turn of its own in this loop: its folder is not the one this program runs from.
            if child[0] not in seen and clean_npm_command(child[3]) != "exec":
                seen.add(child[0])
                below.append(child[3])
                pending.extend(children.get(child[0], []))
        if not any("/_npx/" in text for text in below):
            raise ReapRefused(f"in-use:npx-program-unknown:pid {pid}")


def clean_tool_gate(entry: dict) -> str | None:
    """A fresh producer or cache proof, and an open-file check. Neither stands in for the other."""
    gate = (entry.get("spec") or {}).get("gate")
    if not gate:
        return None
    paths = list(dict.fromkeys([*(entry.get("paths") or ()), *(entry.get("sizePaths") or ())]))
    try:
        if gate == "native-cache":
            if not paths:
                return "cache-missing"
            if paths != entry["spec"]["where"]() or str(Path.home()) != clean_home():
                return "cache-location-changed"
            for path in paths:
                clean_folder_gates(path)
        else:
            clean_npm_gate(gate)
        table = reap_process_table()
        for path in paths:
            reap_holders(reap_canon(path), reap_canon(path), table)
    except ReapRefused as refusal:
        return str(refusal)
    except OSError as error:
        return clean_os_refusal(error)
    return None


# ---- agent worktrees ------------------------------------------------------------------------------------------------

def clean_worktree_homes() -> list[str]:
    """Where agent tools keep worktrees outside the repository (worktrees inside it are found through `git worktree list`)."""
    configured = reap_worktree_homes()
    if configured is not None:
        return [str(path) for path in configured]
    codex = os.environ.get("CODEX_HOME")
    return [os.path.join(os.path.expanduser(codex), "worktrees") if codex else clean_home(".codex", "worktrees"),
            clean_home(".cursor", "worktrees"), clean_home("conductor", "workspaces"), clean_home(".superset", "worktrees"),
            clean_home(".claude-squad", "worktrees"), os.path.join(os.path.realpath(os.environ.get("TMPDIR") or "/tmp"), "vibe-kanban", "worktrees")]


def clean_pointer_target(dot_git: str) -> str | None:
    """The git dir a worktree's `.git` file names (`gitdir: <path>`), or None."""
    try:
        text = reap_read_pointer(dot_git)
    except (OSError, UnicodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    target = text[len("gitdir:"):].strip()
    return os.path.realpath(target if os.path.isabs(target) else os.path.join(os.path.dirname(dot_git), target))


def clean_main_repos(errors: list) -> list[str]:
    """Main checkouts: folders in the clone bases with a `.git` folder, and the repository of every worktree in an agent home."""
    found = set()
    for base, prefix in reap_clone_bases():
        if not clean_local_root(base):
            continue
        try:
            entries = list(os.scandir(base))
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append({"clean": CLEAN_WORKTREES, "error": f"{clean_tilde(str(base))}: {reap_named(error)}"})
            continue
        for entry in entries:
            dot_git = os.path.join(entry.path, ".git")
            if not reap_protected(entry.name) and (not prefix or entry.name.startswith(prefix)) and clean_directory(entry, CLEAN_WORKTREES, errors) \
                    and os.path.isdir(dot_git) and not os.path.islink(dot_git):
                found.add(reap_canon(entry.path))
    for top in clean_worktree_homes():
        stack = [(top, 0)]
        while stack:
            clean_budget_check()
            folder, depth = stack.pop()
            if not clean_local_root(folder):
                continue
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue
            dot_git = None
            for entry in entries:
                if entry.name == ".git":
                    try:
                        if entry.is_file(follow_symlinks=False):
                            dot_git = entry
                    except OSError as error:
                        clean_look_failed(errors, CLEAN_WORKTREES, entry.path, error)
            if dot_git is not None:
                gitdir = clean_pointer_target(dot_git.path)
                common = os.path.dirname(os.path.dirname(gitdir)) if gitdir else ""
                if gitdir and os.path.basename(os.path.dirname(gitdir)) == "worktrees" and os.path.basename(common) == ".git":
                    found.add(reap_canon(os.path.dirname(common)))
                continue
            if depth < 3:
                stack.extend((e.path, depth + 1) for e in entries if not reap_protected(e.name) and not clean_swift_parent(e.name)
                             and clean_directory(e, CLEAN_WORKTREES, errors))
    return sorted(found)


def clean_linked_worktrees(repo: str, *, fresh: bool = False) -> list[dict]:
    """`git worktree list --porcelain -z`, without the main checkout. Memoized per clean pass unless `fresh=True`."""
    key = ("linked-worktrees", reap_canon(repo))
    if not fresh:
        cached = clean_memo_get(key)
        if cached is not None:
            return list(cached)
    code, out = reap_git(repo, "worktree", "list", "--porcelain", "-z")
    if code != 0:
        raise ReapRefused(f"git-error:worktree-list:{code}")
    records, current = [], {}
    for field in out.split("\0"):
        if not field:
            if current:
                records.append(current)
            current = {}
            continue
        key_f, _, value = field.partition(" ")
        current[key_f] = value
    if current:
        records.append(current)
    result = [r for r in records[1:] if "worktree" in r and "bare" not in r]
    if not fresh:
        clean_memo_put(key, result)
    return list(result)


def clean_worktree_gitdir(repo: str, path: str) -> str | None:
    """The worktree's entry in its main repository (`.git/worktrees/<name>`), from its own pointer or, when the folder is
    gone, from the entry whose `gitdir` names it."""
    gitdir = clean_pointer_target(os.path.join(path, ".git")) if os.path.lexists(path) else None
    if gitdir:
        return gitdir
    base = os.path.join(repo, ".git", "worktrees")
    try:
        names = os.listdir(base)
    except OSError:
        return None
    for name in names:
        try:
            pointer = reap_read_pointer(os.path.join(base, name, "gitdir"))
        except (OSError, UnicodeError):
            continue
        if os.path.realpath(os.path.dirname(pointer)) == os.path.realpath(path):
            return os.path.join(base, name)
    return None


CLEAN_IDLE_WALK_ENTRIES = 200000  # entries one idle walk may stat
CLEAN_IDLE_PASS_SECONDS = 300.0   # wall clock the planning walks of one pass may spend together at their full budget
CLEAN_IDLE_SPENT_SECONDS = 1.0    # what each further planning walk may take after that: a small folder is still proved, a large one is kept
CLEAN_IDLE_SKIP = {".git", "target", "dist", "build", ".venv", "venv", "__pycache__", ".cache", ".pytest_cache", ".ruff_cache",
                   ".mypy_cache", "coverage", "gen"}
CLEAN_REFLOG_LINE = re.compile(r"^[0-9a-f]{40,64} [0-9a-f]{40,64} [^\t]*> (\d{1,12}) [+-]\d{4}(?:\t.*)?$")
CLEAN_IDLE_CACHE: dict = {}       # (path, gitdir) -> (computed-at monotonic, newest, reason); one pass reuses a walk


class CLEAN_IDLE_UNPROVED(Exception):
    """The idle walk could not prove when the folder last changed (over budget, unreadable, another device)."""


def clean_reflog_last(path: str) -> float | None:
    """The time written in the reflog's last complete entry, not the file's mtime: `git gc`, `reflog expire` and pack
    maintenance rewrite every worktree's reflog file, which made all of a repository's worktrees look worked on at once.
    Only a whole, well-formed last line with an integer timestamp counts; anything else is None (no evidence either way)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            data = handle.read()
    except OSError:
        return None
    if not data.endswith(b"\n"):
        return None  # a partial final write
    lines = data[:-1].split(b"\n")
    if size > 65536 and len(lines) < 2:
        return None  # the last line is longer than the window: never parse a cut-off line
    match = CLEAN_REFLOG_LINE.match(lines[-1].decode("utf-8", "replace"))
    if not match:
        return None
    stamp = int(match.group(1))
    return float(stamp) if 0 < stamp <= now() + 86400 else None


def clean_idle_walk_seconds(fresh: bool = False) -> float:
    """What one idle walk may take: the policy's agentScratchIdleMaxSeconds, read like the scratch idle proof reads it (a value that
    cannot be read is no time at all, so the folder is kept). 2026-12-22: a fixed 5 seconds kept the output of large repositories for good,
    whatever the policy said. The planning walks of one pass share CLEAN_IDLE_PASS_SECONDS; the removal's own last look (`fresh`) does not."""
    seconds = float(reap_scratch_idle_budget()["seconds"])
    if not fresh and (clean_memo_get("idle-walk-spent") or 0.0) >= CLEAN_IDLE_PASS_SECONDS:
        return min(seconds, CLEAN_IDLE_SPENT_SECONDS)
    return seconds


def clean_newest_change(path: str, gitdir: str | None, fresh: bool = False) -> float:
    """When someone last worked here: the newest of the HEAD file, the HEAD reflog's last entry and the later of mtime and
    ctime of every working-tree file and folder (ctime: a copy that preserves mtimes still counts as a change).

    Never the git index: every `git status` (an IDE, an agent, an audit, this reaper's own gates) rewrites it, so reading it
    made a month-old worktree look touched today and it was kept forever (2026-10-24: 117 abandoned worktrees read as
    `recent:0.0d`). Regenerable output folders, caches and protected names are skipped, links are never followed and the
    walk never leaves the folder's device. Raises CLEAN_IDLE_UNPROVED when the walk exceeds its entry or time budget, meets an
    unreadable entry or another device: nothing is proved idle then. A planning pass computes each folder once; `fresh` (the
    removal's own recheck) always walks again, so a change made after planning is never hidden by a cached answer."""
    key = (path, gitdir)
    known = None if fresh else clean_memo_get(("idle-walk", key))   # one walk per pass, however long its earlier rungs took
    cached = known or (None if fresh else CLEAN_IDLE_CACHE.get(key))
    if cached and (known or time.monotonic() - cached[0] < 300):
        if cached[2]:
            raise CLEAN_IDLE_UNPROVED(cached[2])
        return cached[1]
    started = time.monotonic()
    try:
        newest = clean_newest_change_walk(path, gitdir, clean_idle_walk_seconds(fresh))
    except CLEAN_IDLE_UNPROVED as unproved:
        CLEAN_IDLE_CACHE[key] = (time.monotonic(), None, str(unproved))
        if not fresh:
            clean_memo_put(("idle-walk", key), CLEAN_IDLE_CACHE[key])
        raise
    finally:
        if not fresh:
            clean_memo_put("idle-walk-spent", (clean_memo_get("idle-walk-spent") or 0.0) + time.monotonic() - started)
    CLEAN_IDLE_CACHE[key] = (time.monotonic(), newest, None)
    if not fresh:
        clean_memo_put(("idle-walk", key), CLEAN_IDLE_CACHE[key])
    return newest


# Signs of work the tree walk cannot see because it skips node_modules and .git: an install writes node_modules/.package-lock.json
# (and the lockfile), a fetch, merge or rebase writes these git files. 2026-11-03: node_modules of a main project checkout and of an
# active scratch worktree were deleted about two hours after `npm ci`, mid-deploy, because the walk saw only old source files.
CLEAN_INSTALL_MARKERS = ("node_modules/.package-lock.json", "node_modules/.modules.yaml", "node_modules/.yarn-state.yml",
                         "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock")
CLEAN_GIT_ACTIVITY = ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "REBASE_HEAD", "COMMIT_EDITMSG")


def clean_newest_change_walk(path: str, gitdir: str | None, seconds: float) -> float:
    if seconds <= 0:
        raise CLEAN_IDLE_UNPROVED("idle-budget-time-exceeded:0s")
    stamps = []
    for marker in CLEAN_INSTALL_MARKERS:
        try:
            stamps.append(reap_scratch_changed(os.lstat(os.path.join(path, marker))))
        except OSError:
            pass
    if gitdir:
        for name in ("HEAD", *CLEAN_GIT_ACTIVITY):
            try:
                stamps.append(os.lstat(os.path.join(gitdir, name)).st_mtime)
            except OSError:
                pass
        last = clean_reflog_last(os.path.join(gitdir, "logs", "HEAD"))
        if last is not None:
            stamps.append(last)
    try:
        root = os.lstat(path)
    except OSError:
        raise CLEAN_IDLE_UNPROVED("idle-unreadable")
    deadline = time.monotonic() + seconds
    seen, stack = 0, [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if reap_protected(entry.name) or entry.name in CLEAN_PROJECT_OUTPUTS or (entry.name.startswith(".build-") and os.path.isfile(os.path.join(current, "Package.swift"))) or entry.name in CLEAN_IDLE_SKIP:
                        continue
                    seen += 1
                    if seen > CLEAN_IDLE_WALK_ENTRIES:
                        raise CLEAN_IDLE_UNPROVED(f"idle-budget-exceeded:{CLEAN_IDLE_WALK_ENTRIES}-entries")
                    if not seen % 256:
                        clean_budget_check()
                        if time.monotonic() > deadline:
                            raise CLEAN_IDLE_UNPROVED(f"idle-budget-time-exceeded:{seconds:g}s")
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        raise CLEAN_IDLE_UNPROVED("idle-unreadable")
                    if info.st_dev != root.st_dev:
                        raise CLEAN_IDLE_UNPROVED("idle-mountpoint")
                    stamps.append(reap_scratch_changed(info))  # the later of mtime and ctime, as the scratch idle proof
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            raise CLEAN_IDLE_UNPROVED("idle-unreadable")
    return max(stamps) if stamps else root.st_mtime


def clean_idle_days(path: str, gitdir: str | None, fresh: bool = False) -> float:
    """Days since the folder last changed; ReapRefused naming why when that cannot be proved."""
    try:
        return (now() - clean_newest_change(path, gitdir, fresh)) / 86400
    except CLEAN_IDLE_UNPROVED as unproved:
        raise ReapRefused(str(unproved))


def clean_linked_identity(entry: dict) -> None:
    """The folder is still exactly the linked worktree its repository records: `.git` is a file naming
    `<repo>/.git/worktrees/<n>`, that entry's `gitdir` names this folder back, and git agrees its git dir is not the common
    one. A full repository (or anything else) now standing at an old worktree's path is never treated as a worktree."""
    path, gitdir = entry["path"], entry["gitdir"]
    common = os.path.join(entry["repo"], ".git")
    dot_git = os.path.join(path, ".git")
    try:
        is_file = os.path.isfile(dot_git) and not os.path.islink(dot_git)
        back = reap_read_pointer(os.path.join(gitdir, "gitdir")) if gitdir else ""
    except (OSError, UnicodeError):
        raise ReapRefused("not-a-linked-worktree:unreadable-pointer")
    if not is_file or not gitdir or clean_pointer_target(dot_git) != gitdir \
            or os.path.dirname(gitdir) != os.path.join(reap_canon(common), "worktrees") \
            or os.path.realpath(os.path.dirname(os.path.join(gitdir, back))) != path:  # a relative pointer is relative to the entry
        raise ReapRefused("not-a-linked-worktree")
    code, out = reap_git(path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    lines = out.split()
    if code != 0 or len(lines) != 2 or reap_canon(lines[0]) != gitdir or reap_canon(lines[1]) != reap_canon(common):
        raise ReapRefused("not-a-linked-worktree:git-disagrees")
    if os.path.lexists(os.path.join(gitdir, "locked")):
        raise ReapRefused("worktree-locked")


def clean_job_reaper_owns(path: str) -> bool:
    """The job reaper will find this folder: it is a top-level entry of a clone base (with that base's required prefix), the
    only place reap_clone_roots looks. A job-numbered folder anywhere else (`<repo>/.worktrees/J-0042`, `/tmp/j0042-base`, a
    scratch folder) belongs to no job pass, so deferring it to one kept it forever (2026-10-24: 60 such worktrees)."""
    parent, name = reap_canon(os.path.dirname(path)), os.path.basename(path)
    for base, prefix in reap_clone_bases():
        if reap_canon(str(base)) == parent and (not prefix or name.startswith(prefix)):
            return True
    return False


def clean_jobs_finished(ids: list, path: str) -> bool:
    """Every job the folder's own name gives finished cloneExpiryDays ago (the job reaper's clone rule, including later jobs
    that worked in it), and the job reaper's own blocker clears each one (settled, worker terminal gone, no live job sharing
    its terminal, nobody awaiting it), and no successor of it is still live. Read without raising: anything unreadable or
    unknown keeps the full idle window."""
    try:
        if not reap_clone_expired(ids, path):
            return False
        live_ids = reap_live_ids()
        if live_ids is None:
            return False
        with db() as conn:
            for job_id in ids:
                job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
                if not job or reap_job_blocker(conn, job, live_ids) is not None:
                    return False
                if reap_chain_clock(conn, job) is None:  # a live (or unprovable) continuation or accepted successor
                    return False
        return True
    except Exception:
        return False


def clean_jobs_concluded(ids: list) -> bool:
    """Every job named is concluded (reap_job_concluded). Read without raising: anything unreadable is not concluded."""
    try:
        with db() as conn:
            for job_id in ids:
                job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
                if not job or not reap_job_concluded(conn, job):
                    return False
        return True
    except Exception:
        return False


def clean_job_claims(path: str) -> None:
    """No unfinished job declares the folder, a folder inside it, or a folder around it (job add --cwd/--worktree)."""
    with db() as conn:
        for job in rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')"):
            if job.get("status") == "interrupted" and reap_continued_interrupted(conn, job) is not None:
                continue
            for declared in reap_declared_paths(job):
                if reap_inside(declared, path) or reap_inside(path, declared):
                    raise ReapRefused(f"declared-by-unfinished-job:{job['id']}")


def clean_worktree_gates(entry: dict, idle_days: float, table: dict | None, archive: bool = False) -> None:
    """Every reason to keep a worktree, cheapest first, the process probe last; raises ReapRefused naming the first.
    `table` None probes fresh. With `archive` (the ladder's last rung) work no remote holds (uncommitted files, commits only this
    worktree has, ignored data of unknown kind) does not keep the worktree: it is listed in `entry["unsaved"]` for a verified
    archive to save before anything is removed. Every other gate holds."""
    path = entry["path"]
    entry.pop("unsaved", None)
    if "locked" in entry["git"]:
        raise ReapRefused("worktree-locked")
    job_ids = reap_job_ids(*Path(path).parts)
    if job_ids and clean_job_reaper_owns(path):
        raise ReapRefused("job-folder:reaped-with-its-job")
    if any(reap_protected(part) for part in Path(path).parts):
        raise ReapRefused("protected-ancestor")
    reap_vet_root(os.path.dirname(path))  # the removal fences from the parent: never the home folder or a system folder
    clean_marker_gate(path)
    # A worktree whose OWN folder name gives jobs that all finished cloneExpiryDays ago, settled with no open worker, no live
    # successor and nobody awaiting them, is finished work: it waits CLEAN_PROJECT_JOB_IDLE_HOURS of quiet instead of
    # worktreeIdleDays (every other gate below still holds). Ancestor names never shorten a wait; an unknown or live job keeps
    # the full window.
    checked = now()
    idle = clean_idle_days(path, entry["gitdir"], fresh=table is None)  # table None: the removal's fresh recheck
    limit = idle_days
    own_ids = reap_job_ids(os.path.basename(path))
    parent = os.path.dirname(path)
    if not own_ids and reap_canon(os.path.dirname(parent)) == reap_canon(str(reap_cache_root())) and CLEAN_JOB_FOLDER.fullmatch(os.path.basename(parent)):
        # <cache root>/J-NNNN/<worktree>: the job folder it sits in names its job (0.24.4: J-4596/wt, 2.9 GB, was judged by the
        # 1-day window because its own name, "wt", names no job). Only that exact place: never any other ancestor's name.
        own_ids = [os.path.basename(parent)]
    if own_ids and clean_jobs_finished(own_ids, path):
        limit = min(idle_days, CLEAN_PROJECT_JOB_IDLE_HOURS / 24)
        if clean_jobs_concluded(own_ids):
            limit = min(limit, REAP_SETTLE_SECONDS / 86400)  # concluded work: only a short quiet check, no hours-long wait (0.24.0)
    entry["worktreeQuietHours"] = limit * 24
    if idle < limit:
        entry.update(quietGate="worktree", quietUntil=checked + (limit - idle) * 86400)
        elapsed = f"{idle:.1f}"
        if float(elapsed) >= limit or (idle > 0 and float(elapsed) == 0):
            elapsed = f"{int(idle * 10000) / 10000:g}"
        raise ReapRefused(f"recent:{elapsed}d-of-{limit:g}d")
    clean_job_claims(path)
    unsaved = []
    def unsaved_work(refusal: ReapRefused, kinds: tuple) -> None:
        if not archive or not str(refusal).startswith(kinds):
            raise refusal
        unsaved.append(str(refusal))
    repos, git_dirs = [], [] if archive else None  # archive mode: a git directory with no `.git` entry is saved whole, not a reason to keep
    templates = reap_repo_templates(path, False)
    reap_protected_scan(path, allow_git=True, markers=True, repos=repos, git_dirs=git_dirs, nested_disposable=True, templates=templates)
    entry["templates"] = templates
    if {reap_canon(r) for r in repos} != {path}:
        raise ReapRefused("nested-repository")
    if git_dirs:
        unsaved_work(ReapRefused("unproved-git-dir:" + sorted(set(git_dirs))[0]), ("unproved-git-dir:",))
    with reap_git_session(path):
        clean_linked_identity(entry)
        code, out = reap_git_clean_closed(path)  # index flags that hide edits (skip-worktree, assume-unchanged) refuse
        if code != 0:
            raise ReapRefused(f"git-error:status:{code}")
        if out.strip():
            unsaved_work(ReapRefused("dirty"), ("dirty",))
        try:
            reap_git_ignored_known(path)
        except ReapRefused as refusal:
            unsaved_work(refusal, ("ignored-unknown:",))
        try:
            clean_commits_saved(path, "HEAD")
        except ReapRefused as refusal:
            unsaved_work(refusal, ("unsaved-commits",))
    reap_holders(path, path, table)
    if unsaved:
        entry["unsaved"] = unsaved


def clean_commits_saved(repo: str, head: str) -> None:
    """Every commit `head` (a worktree's HEAD) points at or ever pointed at is on a branch, tag or remote, so nothing is lost
    when the worktree and its own HEAD reflog go. Its branch is never removed."""
    code, out = reap_git(repo, "rev-parse", "--verify", "--quiet", head + "^{commit}")
    if code != 0:
        raise ReapRefused(f"git-error:head:{code}")
    tips = [out.strip()]
    code, out = reap_git(repo, "reflog", "show", "--format=%H", head, "--")
    if code != 0:
        raise ReapRefused(f"git-error:reflog:{code}")  # an unreadable reflog may hold the only reference to a commit
    tips = list(dict.fromkeys(tips + out.split()))
    if len(tips) > REAP_ARCHIVE_REFLOG_TIPS:
        raise ReapRefused(f"reflog-too-long:{len(tips)}")
    code, out = reap_git(repo, "rev-list", "--max-count=1", *tips, "--not", "--branches", "--tags", "--remotes")
    if code != 0:
        raise ReapRefused(f"git-error:rev-list:{code}")
    if out.strip():
        raise ReapRefused("unsaved-commits:only-this-worktree-holds-them")


def clean_entry_gates(entry: dict) -> None:
    """A worktree whose folder is gone: the repository forgets it only when, like the engine's rule, the entry is
    REAP_WORKTREE_STALE_DAYS old, unlocked, its folder's parent is there (not an unmounted volume), and its commits are saved."""
    gitdir = entry["gitdir"]
    if os.path.lexists(entry["path"]):
        raise ReapRefused("folder-present")
    if "locked" in entry["git"] or not gitdir or os.path.lexists(os.path.join(gitdir, "locked")):
        raise ReapRefused("worktree-locked" if gitdir else "worktree-entry-unknown")
    clean_marker_gate(gitdir)  # the entry lives in the repository: a marked repository keeps it
    if not os.path.isdir(os.path.dirname(entry["path"])):
        raise ReapRefused("folder-missing:parent-absent-maybe-unmounted")
    age = (now() - os.lstat(os.path.join(gitdir, "gitdir")).st_mtime) / 86400
    if age < REAP_WORKTREE_STALE_DAYS:
        raise ReapRefused(f"folder-missing:entry-{age:.0f}d-of-{REAP_WORKTREE_STALE_DAYS}d")
    clean_commits_saved(entry["repo"], f"worktrees/{os.path.basename(gitdir)}/HEAD")


def clean_marker_above(path: str) -> None:
    """A retention marker on any parent folder keeps everything below it; so does a parent whose marker cannot be read."""
    above = reap_marker_above(path)
    if above:
        raise ReapRefused("retention:" + above[0])


def clean_marker_gate(path: str) -> None:
    """The folder's own marker, then every parent's."""
    retention = reap_cache_retention(path)
    if retention not in ("unmarked", REAP_DISPOSABLE):
        raise ReapRefused("retention:" + retention)
    clean_marker_above(path)


def clean_folder_gates(path: str) -> None:
    """A cache folder: no retention but `disposable`, no protected name, no nested repository."""
    # Check components before reading marker names: never traverse a protected or symlink ancestor.
    absolute = Path(os.path.abspath(path))
    for folder in reversed((absolute, *absolute.parents)):
        if reap_protected(folder.name):
            raise ReapRefused("protected-ancestor")
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            raise ReapRefused("non-directory-ancestor")
    clean_marker_gate(str(absolute))
    reap_protected_scan(path, markers=True)


def clean_listed(repo: str):
    clean_budget_check()
    try:
        return clean_linked_worktrees(repo)
    except ReapRefused as refusal:
        return refusal
    except OSError as error:
        return ReapRefused(clean_os_refusal(error))


def clean_worktree_entries(errors: list, skipped: list) -> list[dict]:
    cached = clean_memo_get("dry-worktree-entries")
    if cached is not None:
        entries, refused = cached
        seen = {item["repo"] for item in skipped}
        skipped.extend(item for item in refused if item["repo"] not in seen)
        return [dict(entry) for entry in entries]
    entries, refused, repos = [], [], clean_main_repos(errors)
    with clean_pool(8) as pool:  # git-bound: one repository per worker
        found = list(pool.map(clean_listed, repos))
    for repo, records in zip(repos, found):
        clean_budget_check()
        if isinstance(records, ReapRefused):
            item = {"repo": clean_tilde(repo), "reason": str(records)}
            refused.append(item)
            skipped.append(item)
            continue
        for record in records:
            entry = {"name": CLEAN_WORKTREES, "kind": "worktree", "path": record["worktree"], "repo": repo, "git": record,
                     "branch": record.get("branch", "").removeprefix("refs/heads/") or None}
            try:
                path = entry["path"] = reap_canon(record["worktree"])
                entry["gitdir"] = clean_worktree_gitdir(repo, path)
                if not os.path.lexists(path):
                    entry["kind"] = "worktree-entry"  # only the repository's stale registration remains
                elif os.lstat(path).st_dev != clean_home_device():
                    # The repository names it, wherever it is. On another volume (the overflow drive, say) removing it frees nothing here,
                    # and the windows of a full home disk do not hold there: like every other rule, this one stays on the home volume.
                    entry["keep"] = "other-volume"
            except OSError as error:
                entry["keep"] = clean_os_refusal(error)
            entries.append(entry)
    if clean_memo_get("dry-run"):
        clean_memo_put("dry-worktree-entries", ([dict(entry) for entry in entries], refused))
    return entries


# ---- regenerable output and stale sessions ---------------------------------------------------------------------------

def clean_leftover_roots() -> list[tuple[str, bool]]:
    roots = [(f"/private/tmp/claude-{os.getuid()}", True)]
    if os.environ.get("TMPDIR"):
        roots.append((os.path.realpath(os.environ["TMPDIR"]), False))
    return roots


# Temp folders any tool may leave behind: a user's own folder in the shared temp folder after a day without a change, one in the per-user
# temp folder after three days. Names the system or a running app manages there are never candidates.
CLEAN_TEMP_IDLE_HOURS = {"shared": 24, "user": 72}
CLEAN_TEMP_COORD_IDLE_HOURS = 48  # idle $TMPDIR/tmp*/coord copies (2 days)
CLEAN_TEMP_ESCALATED_HOURS = 6   # from the first rung up
# jiti is a TypeScript transpile cache that running Node tools import modules from by exact file name; removing it under a live
# process makes the next import fail with ENOENT. It regenerates on demand and stays small, so it is never a candidate.
CLEAN_TEMP_SYSTEM = re.compile(r"(?i)^(?:\.|com\.apple\.|TemporaryItems$|.*\.(?:sock|socket|pid|lock)$|launchd|tmux-|ssh-|powerlog|"
                               r"CoreSimulator|xcrun_db|KSOutOfProcessFetcher|jiti$)")
CLEAN_DARWIN_TEMP_PATTERN = re.compile(r"^/private/var/folders/[a-z0-9]{2}/[a-z0-9_+-]+/T$")


def clean_system_temp_entry(root: str, depth: int, name: str) -> bool:
    """Only under a known temp root. Darwin also reserves T/<service>/TemporaryItems."""
    if depth == 0:
        return bool(CLEAN_TEMP_SYSTEM.match(name))
    return depth == 1 and reap_fold(name) == "temporaryitems" and bool(CLEAN_DARWIN_TEMP_PATTERN.fullmatch(root))


def clean_temp_roots(hours: dict | None = None) -> list[tuple[str, int]]:
    hours = hours or CLEAN_TEMP_IDLE_HOURS
    roots = []
    shared = os.path.realpath("/tmp")
    if os.path.isdir(shared):
        roots.append((shared, hours["shared"]))
    if os.environ.get("TMPDIR") and os.path.realpath(os.environ["TMPDIR"]) != shared:
        roots.append((os.path.realpath(os.environ["TMPDIR"]), hours["user"]))
    return roots


def clean_clone_roots() -> list[str]:
    """macOS code-sign clones: a browser copies its own app bundle into the per-user `X` folder at launch and removes the copy when it
    quits; a browser that is killed (automation, a crash) leaves its copy behind, one per launch, and an updated browser's old copies
    hold the old version's blocks. Every `<bundle id>.code_sign_clone` folder there."""
    tmp = os.environ.get("TMPDIR")
    if not tmp or os.uname().sysname != "Darwin":
        return []
    base = os.path.join(os.path.dirname(os.path.realpath(tmp).rstrip("/")), "X")
    try:
        return sorted(e.path for e in os.scandir(base) if e.name.endswith(".code_sign_clone") and e.is_dir(follow_symlinks=False))
    except OSError:
        return []


CLEAN_CHROME_HEADLESS_IDLE_HOURS = 48
CLEAN_UV_ARCHIVE_IDLE_HOURS = 72


def clean_chrome_headless_roots() -> list[str]:
    """macOS headless Chrome scoped_dir* profile and cache roots under Library/Caches and Library/Application Support."""
    if os.uname().sysname != "Darwin":
        return []
    found = []
    for parts in (("Library", "Caches", "Google", "Chrome-headless"), ("Library", "Application Support", "Google", "Chrome-headless")):
        path = clean_home(*parts)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        try:
            canon = reap_canon(path)
        except OSError:
            continue
        if canon not in found:
            found.append(canon)
    return found


CLEAN_MEMO = threading.local()   # what one pass learned about folders that its next rung would learn again (data: None outside a pass)


def clean_memo_get(key):
    data = getattr(CLEAN_MEMO, "data", None)
    return data.get(key) if data is not None else None


def clean_memo_put(key, value) -> None:
    data = getattr(CLEAN_MEMO, "data", None)
    if data is not None:
        data[key] = value


def clean_once(key, check, fresh: bool) -> None:
    """Run `check()` (which raises ReapRefused to keep a folder) once per pass for a rung-independent proof, and replay its verdict on the
    next rung. The removal's own last look (`fresh`) always runs it again."""
    verdict = None if fresh else clean_memo_get(key)
    if verdict is None:
        try:
            check()
            verdict = ""
        except ReapRefused as refusal:
            verdict = str(refusal)
        if not fresh:
            clean_memo_put(key, verdict)
    if verdict:
        raise ReapRefused(verdict)


def clean_tree_walk(path: str, floor: float, strict: bool = False) -> tuple:
    """Walk a tree once, metadata only, never following a link: ("refused", reason) for what no window changes (another owner, too many
    entries or levels), ("recent", newest) at the first entry changed within `floor` hours, else ("idle", newest, acl) with the newest change
    of the whole tree and the first entry whose ACL denies delete (None when no entry does).
    `strict` (tagged caches) reads the later of mtime and ctime, so a copy that keeps modification times still counts as a change; never
    stats a protected name (it refuses at the name); bounds the walk by time as well as entries and names which budget ran out."""
    cutoff, count, newest = now() - floor * 3600, 0, 0.0
    deadline = time.monotonic() + CLEAN_TAGGED_WALK_SECONDS
    changed = reap_scratch_changed if strict else (lambda info: info.st_mtime)
    stack = [(path, 0)]
    while stack:
        clean_budget_check()
        folder, depth = stack.pop()
        if depth > REAP_MAX_DEPTH:
            return ("refused", "idle-scan-incomplete:depth" if strict else "idle-scan-incomplete")
        info = os.lstat(folder)
        if info.st_uid != os.getuid():
            return ("refused", "not-owned-by-user")
        if changed(info) > cutoff:
            return ("recent", changed(info))
        newest = max(newest, changed(info))
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                if not count % 256:
                    clean_budget_check()
                if count > REAP_WALK_ENTRIES:
                    return ("refused", "idle-scan-incomplete:entries" if strict else "idle-scan-incomplete")
                if strict:
                    if reap_protected(entry.name):
                        return ("refused", "protected-leaf")
                    if not count % 256 and time.monotonic() > deadline:
                        return ("refused", "idle-scan-incomplete:time")
                info = entry.stat(follow_symlinks=False)
                if info.st_uid != os.getuid():
                    return ("refused", "not-owned-by-user")
                if changed(info) > cutoff:
                    return ("recent", changed(info))
                newest = max(newest, changed(info))
                if entry.is_dir(follow_symlinks=False):
                    stack.append((entry.path, depth + 1))
    return ("idle", newest, reap_acl_denies(path))


def clean_stale_tree(path: str, hours: float = 6, fresh: bool = True, strict: bool = False, output: dict | None = None) -> None:
    """Every entry must be `hours` idle; bounded metadata-only walk, never follow links. A tree holding an entry whose ACL denies
    delete is kept and named (`filesystem-protected-acl:<entry>`): it cannot be removed, and trying every pass only fills the receipts.
    A planning pass reuses a completed walk. The removal's own last look (`fresh`) always walks again."""
    key = ("tree", path, strict) if strict else ("tree", path)
    found = None if fresh else clean_memo_get(key)
    # An early exit proves only that one entry was recent. Once it ages out (or the window
    # shortens past it), restart the walk: the unseen remainder can still forbid removal.
    if found is None or (found[0] == "recent" and found[1] <= now() - hours * 3600):
        found = clean_tree_walk(path, hours, True) if strict else clean_tree_walk(path, hours)
        if not fresh:
            clean_memo_put(key, found)
    if found[0] == "refused":
        raise ReapRefused(found[1])
    if found[0] == "recent" or found[1] > now() - hours * 3600:
        if output is not None:
            output.update(quietGate="output", quietNotBefore=found[1] + hours * 3600)
        raise ReapRefused(f"recent:less-than-{hours}h")
    if found[2]:
        raise ReapRefused("filesystem-protected-acl:" + found[2][:80])


def clean_browser_builds(root: str, errors: list | None = None) -> list[tuple[str, str, int]]:
    found = []
    errors = errors if errors is not None else []
    if not os.path.isdir(root) or os.path.islink(root):
        return found
    for entry in clean_scan(root, "playwright", errors):
        match = re.fullmatch(r"([a-zA-Z][a-zA-Z0-9_-]*)-([0-9]+)", entry.name)
        if match and clean_directory(entry, "playwright", errors):
            found.append((entry.path, match[1], int(match[2])))
    return found


def clean_playwright_needed(root: str) -> set[str]:
    """Cache folder names registered by the Playwright installations still present."""
    needed = set()
    try:
        links = list(os.scandir(os.path.join(root, ".links")))
    except OSError:
        return needed
    for link in links:
        try:
            with open(link.path, encoding="utf-8") as f:
                package = f.read().strip()
            if not os.path.isabs(package) or not os.path.isdir(package):
                continue
            with open(os.path.join(package, "browsers.json"), encoding="utf-8") as f:
                data = json.load(f)
            browsers = data.get("browsers", []) if isinstance(data, dict) else []
            if not isinstance(browsers, list):
                continue
            for browser in browsers:
                if not isinstance(browser, dict) or not isinstance(browser.get("name"), str):
                    continue
                name = browser["name"].replace("-", "_")
                overrides = browser.get("revisionOverrides")
                revisions = [browser.get("revision")]
                if isinstance(overrides, dict):
                    revisions.extend(overrides.values())
                for revision in revisions:
                    if isinstance(revision, str) and revision.isascii() and revision.isdigit():
                        needed.add(f"{name}-{revision}")
        except (OSError, UnicodeError, ValueError):
            continue
    return needed


# Folders that never hold a Rust crate's target: dependency stores, virtual environments, generated web output and tool caches.
# (A walk of the dev and .cache homes listed 2.3 million entries, mostly these, and gave up at the 500,000-entry budget.)
CLEAN_RUST_SCAN_SKIP = frozenset({".git", "node_modules", "Library", ".cache", ".local", ".Trash", "dist", "build", ".build", "vendor", ".venv", "venv", "__pycache__",
                            "site-packages", ".next", ".open-next", ".astro", ".turbo", ".wrangler", ".cloudflare", ".svelte-kit", ".vercel", ".output", "coverage", ".pnpm-store",
                            "Pods", "DerivedData", ".gradle", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "screenshots"})
CLEAN_RUST_SCAN_TOOL_CACHES = frozenset({"uv", "pip", "npm", "pnpm", "yarn", "bun", "cargo", "go-build", "clack", "linack", "huggingface", "codex-runtimes", "ms-playwright",
                                   "puppeteer", "node-gyp", "typescript", "prisma", "turbo", "pre-commit", "deno", "electron", "selenium"})
CLEAN_RUST_SCAN_REPO_SEARCH_DEPTH = 4
# Names only (one scandir per folder, no stat of files): about 10 s per million entries. Its own budget, larger than the engine's
# deletion-proof walk (REAP_WALK_ENTRIES), because finding a target deletes nothing; each target is still proved before removal.
CLEAN_RUST_SCAN_ENTRIES = 3_000_000


def clean_rust_targets(errors: list) -> list[tuple[str, str]]:
    """Find targets in repositories, including nested crates, without entering generated trees."""
    return [(path, repo) for path, repo in clean_repo_walk(errors, frozenset({"target"}), "rust-build-output")]


def clean_detached_rust_targets(errors: list) -> list[tuple[str, str]]:
    """Find detached Cargo target directories (CARGO_TARGET_DIR with valid CACHEDIR.TAG, e.g. `*-cargo-target` or `target`
    outside a git repo) under agent scratch and the per-user temp folder, up to 4 levels deep. Only their `debug` and
    `<profile>/incremental` subdirs are candidates; `release` binaries and bundles always stay."""
    key = ("detached-rust-targets",)
    known = clean_memo_get(key)
    if known is not None:
        return [(path, root) for path, root in known if os.path.lexists(path)]
    roots = []
    for candidate in (reap_agent_scratch_root(), *(r for r, _ in clean_temp_roots() if r != os.path.realpath("/tmp"))):
        try:
            canon = reap_canon(candidate)
            if os.path.isdir(canon) and not os.path.islink(str(candidate)) and os.lstat(canon).st_uid == os.getuid() and canon not in roots:
                roots.append(canon)
        except (OSError, HostError):
            continue
    temps = clean_tagged_temp_roots()
    found, seen, count = [], set(), 0
    for root in roots:
        stack = [(root, 0)]
        while stack:
            clean_budget_check()
            folder, depth = stack.pop()
            if folder in seen or not clean_local_root(folder) or clean_swift_parent(os.path.basename(folder)):
                continue
            seen.add(folder)
            try:
                with os.scandir(folder) as scan:
                    entries = list(scan)
            except OSError:
                continue
            count += len(entries)
            if count > CLEAN_RUST_SCAN_ENTRIES:
                errors.append({"clean": "rust-build-output", "path": clean_tilde(root), "error": "discovery-incomplete:detached-targets"})
                break
            if folder != root and any(e.name == CACHEDIR_TAG for e in entries) and reap_cachedir_tagged(folder) and clean_tagged_cargo_target(folder):
                found.append((folder, root))
                continue
            if depth >= 4:
                continue
            for entry in entries:
                if entry.name in CLEAN_TAGGED_SKIP or reap_protected(entry.name):
                    continue
                if root in temps and clean_system_temp_entry(root, depth, entry.name):
                    continue
                if clean_directory(entry, "rust-build-output", errors):
                    stack.append((entry.path, depth + 1))
    found = sorted(set(found))
    clean_memo_put(key, found)
    return found


# Recognized regenerable developer tool caches under the home cache and Library/Caches, each guarded by its own busy processes and idle window.
CLEAN_DEV_CACHE_IDLE_HOURS = 6
CLEAN_DEV_TOOL_CACHES = (
    {"tool": "puppeteer", "busy": ("chrome", "chromium", "node"), "paths": ((".cache", "puppeteer"),)},
    {"tool": "cypress", "busy": ("cypress", "node"), "paths": ((".cache", "Cypress"), ("Library", "Caches", "Cypress"))},
    {"tool": "electron", "busy": ("electron", "node"), "paths": ((".cache", "electron"), ("Library", "Caches", "electron"))},
    {"tool": "ruff", "busy": ("ruff",), "paths": ((".cache", "ruff"),)},
    {"tool": "mypy", "busy": ("mypy",), "paths": ((".cache", "mypy"),)},
    {"tool": "node-gyp", "busy": ("node-gyp", "npm", "pnpm", "yarn", "bun"), "paths": ((".cache", "node-gyp"), ("Library", "Caches", "node-gyp"))},
    {"tool": "typescript", "busy": ("tsc", "tsserver", "node"), "paths": ((".cache", "typescript"), ("Library", "Caches", "typescript"))},
    {"tool": "claude-cli", "busy": ("claude",), "paths": (("Library", "Caches", "claude-cli-nodejs"),)},
    {"tool": "codex-cache", "busy": ("codex",), "paths": ((".codex", "cache"), (".codex", ".tmp"))},
    {"tool": "npm-npx", "busy": (), "gate": "npx", "paths": ((".npm", "_npx"),)},
    {"tool": "gemini-updates", "busy": ("gemini",), "paths": (("Library", "Caches", "com.google.GeminiMacOS", "Updates"),)},
    {"tool": "codex-sparkle", "busy": ("codex",), "paths": (("Library", "Caches", "com.openai.codex", "org.sparkle-project.Sparkle"),)},
    {"tool": "splash-prefix-cache", "busy": ("splash",), "paths": (("Library", "Caches", "Splash", "prefix-cache"),)},
    {"tool": "carl-npm-cache", "busy": (), "gate": "npm", "paths": ((".carl", "spill", "cache", "npm"),)},
    {"tool": "clack-cas", "native": "clack", "busy": ("clack", "clackc"), "paths": ((".cache", "clack"),)},
)
# Recognized regenerable dev/test caches inside macOS per-user Darwin cache dir ($DARWIN_USER_CACHE_DIR, sibling `C` of `TMPDIR`).
CLEAN_DARWIN_USER_CACHES = (
    {"name": "clang", "busy": ("clang", "clang++", "swiftc", "swift-frontend", "xcodebuild", "ld")},
    {"name": "com.google.chrome.for.testing.helper", "busy": ("google chrome for testing", "chrome-headless-shell", "playwright")},
    {"name": "org.swift.swiftpm", "busy": ("swift", "swift-build", "swift-package", "xcodebuild")},
    {"name": "node-compile-cache", "busy": ("node",)},
)
CLEAN_DARWIN_CACHE_PATTERN = re.compile(r"^/private/var/folders/[a-z0-9]{2}/[a-z0-9_+-]+/C$")


def clean_darwin_cache_dir() -> str | None:
    """macOS per-user Darwin cache dir (`/private/var/folders/<xx>/<id>/C` with sibling `T`), queried from
    `_CS_DARWIN_USER_CACHE_DIR` (falling back to TMPDIR only when strictly matching the Darwin per-user layout)."""
    if os.uname().sysname != "Darwin":
        return None
    raw = None
    try:
        raw = os.confstr("CS_DARWIN_USER_CACHE_DIR")
    except (AttributeError, ValueError, OSError):
        try:
            raw = os.confstr(65538)  # _CS_DARWIN_USER_CACHE_DIR on macOS
        except (AttributeError, ValueError, OSError):
            raw = None
    if not raw:
        tmp = os.environ.get("TMPDIR")
        if tmp:
            raw = os.path.join(os.path.dirname(os.path.realpath(tmp).rstrip("/")), "C")
    if not raw:
        return None
    base = os.path.realpath(raw).rstrip("/")
    if not CLEAN_DARWIN_CACHE_PATTERN.fullmatch(base):
        return None
    sibling_t = os.path.join(os.path.dirname(base), "T")
    try:
        info = os.lstat(base)
        t_info = os.lstat(sibling_t)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_ISDIR(t_info.st_mode) and t_info.st_uid == os.getuid():
            return base
    except OSError:
        pass
    return None


# Dependency stores and generated output a project recreates with one install or build. Each is removed only when git ignores it,
# its manifest is beside it, and the project is idle (clean_project_gates). `dist` and `build` are never here: some projects commit them.
CLEAN_PROJECT_OUTPUTS = {"node_modules": ("package.json",), ".next": ("package.json",), ".open-next": ("package.json", "wrangler.toml", "wrangler.json", "wrangler.jsonc"),
                         ".cloudflare": ("package.json", "wrangler.toml", "wrangler.json", "wrangler.jsonc"),
                         ".output": ("package.json", "nuxt.config.ts", "nuxt.config.js", "nitro.config.ts"),
                         ".astro": ("package.json",), ".turbo": ("package.json",), ".svelte-kit": ("package.json",),
                         ".nuxt": ("package.json",), ".parcel-cache": ("package.json",), ".vite": ("package.json",),
                         ".build": ("Package.swift",),
                         ".venv": ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "uv.lock", "Pipfile", "setup.py"),
                         ".pytest_cache": (), ".mypy_cache": (), ".ruff_cache": ()}


CLEAN_PROJECT_JOB_IDLE_HOURS = 6
CLEAN_CODE_HOMES = ("dev", "Developer", "src", "code", "projects", "repos", "work", ".cache")


def clean_output_manifests(name: str, outputs: dict) -> tuple | None:
    """Manifest filenames required beside a regenerable output folder, or None when `name` is not a recognized output."""
    if name in outputs:
        return outputs[name]
    if ".build" in outputs and name.startswith(".build-"):
        return outputs[".build"]
    return None


def clean_project_outputs(errors: list, wide: bool = False) -> list[tuple[str, str]]:
    """Every regenerable dependency or output folder inside a repository in the code homes, with the repository it belongs to.
    `wide` (the ladder's rungs) adds `dist` and `build`, which a project may commit: they go only when git ignores and tracks none
    of them, a manifest sits beside them and they hold no release artifact."""
    outputs = {**CLEAN_PROJECT_OUTPUTS, **(CLEAN_WIDE_OUTPUTS if wide else {})}
    found = []
    for path, repo in clean_repo_walk(errors, frozenset(outputs), "project-dependencies"):
        manifests = clean_output_manifests(os.path.basename(path), outputs)
        if manifests is not None and (not manifests or any(os.path.isfile(os.path.join(os.path.dirname(path), m)) for m in manifests)):
            found.append((path, repo))
    known = {path for path, _ in found}
    found.extend(pair for pair in clean_job_outputs(errors, outputs) if pair[0] not in known)
    return found


CLEAN_RELEASE_SCAN_SECONDS = 10   # wall clock a strict release scan may spend; one that runs out is incomplete


def clean_release_like(path: str, levels: int = 3, limit: int = 20000, strict: bool = False) -> str | None:
    """The first release artifact (an installer, a disk image, a package, an archive) a folder holds within `levels` levels, else None.
    A scan that cannot finish names itself: `dist` and `build` hold releases for some projects, so they stay unless it is shown
    they do not. `strict` (tagged caches) also names a scan that left a folder unentered below the depth limit or ran past
    CLEAN_RELEASE_SCAN_SECONDS: "release-scan-incomplete"."""
    count, stack = 0, [(path, 0)]
    deadline = time.monotonic() + CLEAN_RELEASE_SCAN_SECONDS
    while stack:
        clean_budget_check()
        if strict and time.monotonic() >= deadline:
            return "release-scan-incomplete"
        folder, depth = stack.pop()
        try:
            with os.scandir(folder) as scan:
                for entry in scan:
                    count += 1
                    if count > limit:
                        return "scan-incomplete"
                    if strict and count % 1024 == 0 and time.monotonic() >= deadline:
                        return "release-scan-incomplete"
                    if entry.name.lower().endswith(CLEAN_RELEASE_SUFFIXES):
                        return entry.name[:80]
                    if entry.is_dir(follow_symlinks=False):
                        if depth < levels:
                            stack.append((entry.path, depth + 1))
                        elif strict:
                            return "release-scan-incomplete"
        except OSError:
            return "unreadable"
    return None


def clean_repo_walk(errors: list, wanted: frozenset, label: str) -> list[tuple[str, str]]:
    """Folders named in `wanted` inside repositories, without entering them or any generated tree. One pass discovers them once,
    however many rungs it climbs; a folder that is gone by the next rung drops out."""
    key = ("walk", tuple(sorted(wanted)))
    known = clean_memo_get(key)
    if known is not None:
        return [(path, repo) for path, repo in known if os.path.lexists(path)]
    found = clean_repo_walk_scan(errors, wanted, label)
    if not clean_budget_spent():
        clean_memo_put(key, found)
    return found


def clean_swift_parent(name: str) -> bool:
    folded = reap_fold(name)
    return folded == ".build" or folded.startswith(".build-")


def clean_home_device() -> int:
    device = clean_memo_get("home-device")
    if device is None:
        device = os.stat(reap_home()).st_dev
        clean_memo_put("home-device", device)
    return device


def clean_local_root(path: str) -> bool:
    """Use the home device, never the candidate's own mount, as the local discovery boundary."""
    try:
        info = os.lstat(path)
        return stat.S_ISDIR(info.st_mode) and info.st_dev == clean_home_device()
    except OSError:
        return False


def clean_output_boundary(entry: dict) -> None:
    """Before producer locks and again at last look. Only the explicit Swift leaf rule can enter a build parent."""
    name, path = entry["name"], entry["path"]
    parts = Path(path).parts
    if any(clean_swift_parent(p) for p in (parts[:-3] if name == "swift-module-caches" else parts)):
        raise ReapRefused("swift-build-reserved")
    if name not in CLEAN_REGEN_SCOPED and name not in ("tagged-caches", "coordinator-outputs"):
        return
    if os.stat(reap_home()).st_dev != clean_home_device():
        raise ReapRefused("home-volume-changed")
    root = entry.get("repo") or entry["root"]
    if not reap_inside(path, root):
        raise ReapRefused("outside-root")
    if any(reap_protected(part) for part in Path(root).parts):
        raise ReapRefused("protected-ancestor")
    if reap_canon(root) != root:
        raise ReapRefused("non-directory-ancestor")
    current = Path(root)
    if not clean_local_root(current):
        raise ReapRefused("outside-home-volume")
    for part in Path(path).relative_to(root).parts:
        current /= part
        if reap_protected(part) or not clean_local_root(current):
            raise ReapRefused("outside-home-volume")


def clean_repo_walk_scan(errors: list, wanted: frozenset, label: str) -> list[tuple[str, str]]:
    # The usual code and build homes, never the whole home: a home-wide walk ran out of its entry budget on a real machine
    # (discovery-incomplete) and found nothing. Clone bases and worktree homes add the host's own layout.
    # (Temp-folder build roots are the agent-leftovers target's job: the temp folder holds unreadable system folders.)
    homes = [clean_home(name) for name in CLEAN_CODE_HOMES]
    # Start the same bounded search at the configured scratch root, too: counting from .cache
    # alone lost repositories below task/stage/subproject. No Git boundary, no output.
    roots = {*homes, str(reap_agent_scratch_root()), *(str(base) for base, _ in reap_clone_bases()), *clean_worktree_homes()}
    roots.update(entry["path"] for entry in clean_worktree_entries(errors, []) if entry["kind"] == "worktree")
    roots = {root for root in roots if clean_local_root(root)}
    found, seen, count = set(), set(), 0
    # Breadth-first, so shallow repositories are found before any budget is spent deep inside one tree.
    stack, head = [(root, False, 0, "") for root in sorted(roots)], 0
    while head < len(stack):
        if clean_budget_spent():   # a preview goes on with what it saw: every folder is still proved before it is listed
            clean_unchecked(label)
            break
        folder, in_repo, depth, repo = stack[head]
        head += 1
        if folder in seen or not clean_local_root(folder) or clean_swift_parent(os.path.basename(folder)):
            continue
        seen.add(folder)
        if depth > REAP_MAX_DEPTH or any(reap_protected(part) for part in Path(folder).parts):
            continue
        try:
            with os.scandir(folder) as scan:
                entries = list(scan)
            count += len(entries)
            if count > CLEAN_RUST_SCAN_ENTRIES:
                errors.append({"clean": label, "error": f"discovery-incomplete: more than {CLEAN_RUST_SCAN_ENTRIES} entries"})
                break
            if any(e.name == ".git" and not e.is_symlink() for e in entries):
                in_repo, repo = True, folder
            for entry in entries:
                if reap_protected(entry.name) or not clean_directory(entry, label, errors):
                    continue
                if entry.name in wanted or (".build" in wanted and entry.name.startswith(".build-")):
                    if in_repo and clean_local_root(entry.path):
                        found.add((entry.path, repo))
                    continue
                if entry.name == "target":
                    continue
                if entry.name in CLEAN_RUST_SCAN_SKIP or (in_repo and clean_shipped_part(entry.name)) \
                        or (folder in homes and entry.name in CLEAN_RUST_SCAN_TOOL_CACHES):
                    continue
                # Outside a repository only the first few levels are searched for repositories: a target lives in a repository.
                if in_repo or depth < CLEAN_RUST_SCAN_REPO_SEARCH_DEPTH:
                    stack.append((entry.path, in_repo, depth + 1, repo))
        except OSError as error:
            errors.append({"clean": label, "error": clean_tilde(folder) + ":" + reap_named(error)})
        except CLEAN_DRY_LIMIT:
            clean_unchecked(label)
            break
    return sorted(found)


# ---- nested job outputs -----------------------------------------------------------------------------------------------------------
# A job folder (`cacheRoot/J-0042/...`) may hold repositories at any depth (`J-0042/integration/web`), and only the first few levels
# outside a repository are searched for them. Inside a job folder the search has no level limit but the engine's depth and its own
# entry budget; an output with no repository around it inside that folder has no git proof and is never listed.
CLEAN_JOB_FOLDER = re.compile(r"J-\d{4,5}")
CLEAN_JOB_OUTPUT_SKIP = CLEAN_RUST_SCAN_SKIP | {"target"}
CLEAN_JOB_IDLE_STATES = ("done", "failed", "cancelled", "interrupted", "parked", "blocked")


def clean_job_folder_of(path: str) -> str | None:
    """The job a path's folder belongs to when it lies inside `cacheRoot/<job>/`, else None."""
    try:
        root = reap_canon(reap_cache_root())
    except (HostError, OSError):
        return None
    if path == root or not reap_inside(path, root):
        return None
    first = os.path.relpath(path, root).split(os.sep)[0]
    return first if CLEAN_JOB_FOLDER.fullmatch(first) else None


def clean_job_idle_scope(path: str, entry: dict) -> bool:
    """True for dependency output inside the cache folder of a job in CLEAN_JOB_IDLE_STATES: no worker lives in it, so the repository's
    own quiet window (CLEAN_PROJECT_JOB_IDLE_HOURS), its holder check and git proofs decide, not the job folder's evidence window. A job
    that is unknown, live or unreadable is not such a scope."""
    scope = clean_job_folder_of(path) if entry.get("name") == "project-dependencies" else None
    if not scope:
        return False
    try:
        with db() as conn:
            states = {r["status"] for r in rows(conn, "SELECT status FROM jobs WHERE id=?", (scope,))}
    except (sqlite3.Error, OSError, HostError):
        return False
    return bool(states) and states <= set(CLEAN_JOB_IDLE_STATES)


def clean_job_outputs(errors: list, outputs: dict) -> list[tuple[str, str]]:
    """Dependency or output folders (names in `outputs`, their manifest beside them) nested anywhere inside a job folder of the cache
    root, with the repository inside that job folder they belong to."""
    key = ("job-outputs", tuple(sorted(outputs)))
    known = clean_memo_get(key)
    if known is not None:
        return [(path, repo) for path, repo in known if os.path.lexists(path)]
    found, count = [], 0
    try:
        root = reap_canon(reap_cache_root())
        if not clean_local_root(root):
            return []
        jobs = sorted(e.path for e in os.scandir(root) if CLEAN_JOB_FOLDER.fullmatch(e.name) and e.is_dir(follow_symlinks=False))
    except (HostError, OSError):
        jobs = []
    stack = [(job, 0, "") for job in jobs]
    while stack:
        clean_budget_check()
        folder, depth, repo = stack.pop()
        if depth > REAP_MAX_DEPTH or any(reap_protected(part) for part in Path(folder).parts) or not clean_local_root(folder):
            continue
        if os.path.lexists(folder) and not os.access(folder, os.R_OK | os.X_OK):
            clean_error_once(errors, {"clean": "project-dependencies", "error": clean_tilde(folder) + ":PermissionError:EACCES"})
            continue
        try:
            with os.scandir(folder) as scan:
                entries = list(scan)
        except OSError as error:
            clean_error_once(errors, {"clean": "project-dependencies", "error": clean_tilde(folder) + ":" + reap_named(error)})
            continue
        count += len(entries)
        if count > CLEAN_RUST_SCAN_ENTRIES:
            clean_error_once(errors, {"clean": "project-dependencies", "error": f"discovery-incomplete: more than {CLEAN_RUST_SCAN_ENTRIES} entries in job folders"})
            break
        if any(e.name == ".git" and not e.is_symlink() for e in entries):
            repo = folder
        for entry in entries:
            if reap_protected(entry.name) or not clean_directory(entry, "project-dependencies", errors):
                continue
            manifests = clean_output_manifests(entry.name, outputs)
            if manifests is not None:
                if repo and (not manifests or any(os.path.isfile(os.path.join(folder, m)) for m in manifests)):
                    found.append((entry.path, repo))
            elif entry.name not in CLEAN_JOB_OUTPUT_SKIP and not clean_shipped_part(entry.name):
                stack.append((entry.path, depth + 1, repo))
    found.sort()
    clean_memo_put(key, found)
    return found


# ---- tagged caches ------------------------------------------------------------------------------------------------------------------
# A folder holding a valid CACHEDIR.TAG (the Cache Directory Tagging standard) says it is a cache: Cargo writes one into every target
# folder, and other tools do too, whatever the folder is called and wherever it sits. It goes when nothing has touched it for
# taggedCacheIdleHours, no process has it open or runs a Rust producer, nothing in it is protected or a release, and no live job owns it.
CLEAN_TAGGED_TOTAL_ENTRIES = 12_000_000          # entries listed across all roots in one pass
CLEAN_TAGGED_DEPTH = 10                          # levels below a scan root searched for a tag
CLEAN_TAGGED_SKIP = frozenset({".git", "node_modules", ".Trash", ".venv", "venv", "__pycache__", "site-packages", ".pnpm-store"})
CLEAN_TAGGED_RELEASE_LEVELS = 8
CLEAN_JOB_LIVE = ("starting", "running")


def clean_tagged_roots(errors: list, steady: bool = False) -> list[str]:
    """Where tagged caches are searched: the job cache root, the agent scratch root, the worktree homes, the code homes and clone bases
    (not the home's `.cache`, whose other folders belong to their tools' own cleaners; the job cache and scratch roots inside it are
    searched on their own) and the per-user temp folder. The steady pass searches only the job cache root, agent scratch and the
    user temp folder: it is not a pass over repositories."""
    roots = [reap_cache_root(), reap_agent_scratch_root()]
    if not steady:
        roots.extend([*clean_worktree_homes(), *(base for base, _ in reap_clone_bases()),
                      *(clean_home(name) for name in CLEAN_CODE_HOMES if name != ".cache")])
    roots.extend(root for root, _ in clean_temp_roots() if root != os.path.realpath("/tmp"))
    if not steady:
        roots.extend(entry["path"] for entry in clean_worktree_entries(errors, []) if entry["kind"] == "worktree")
    roots = [root for root in roots if clean_local_root(root)]
    found = []
    for root in roots:
        try:
            canon = reap_canon(root)
            if os.path.isdir(canon) and not os.path.islink(str(root)) and os.lstat(canon).st_uid == os.getuid() and canon not in found:
                found.append(canon)
        except (OSError, HostError):
            continue
    return sorted(found)


def clean_tagged_temp_roots() -> set[str]:
    try:
        return {os.path.realpath(root) for root, _ in clean_temp_roots()}
    except OSError:
        return set()


def clean_tagged_find(errors: list, steady: bool = False) -> list[tuple[str, str]]:
    """(folder, scan root) of every folder holding a valid CACHEDIR.TAG, without entering one, or a repository's `.git`, or a
    dependency store. Names only. Every root has its own share of the entry budget, so one large home cannot starve the others;
    a root that runs out of its share says so, by name."""
    key = ("tagged-find", steady)
    known = clean_memo_get(key)
    if known is not None:
        return [(path, root) for path, root in known if os.path.lexists(path)]
    found, seen = [], set()
    homes = {clean_home(name) for name in CLEAN_CODE_HOMES}
    temps = clean_tagged_temp_roots()
    roots = clean_tagged_roots(errors, steady)
    # Every linked worktree is a root, so dividing the budget by the root count starved the big roots (a code home got 47k entries
    # of 3M): each root gets the whole budget, and the pass as a whole stops at CLEAN_TAGGED_TOTAL_ENTRIES.
    share, scanned = CLEAN_RUST_SCAN_ENTRIES, 0
    for root in roots:
        clean_budget_check()
        if scanned > CLEAN_TAGGED_TOTAL_ENTRIES:
            errors.append({"clean": "tagged-caches", "path": clean_tilde(root),
                           "error": f"discovery-incomplete: more than {CLEAN_TAGGED_TOTAL_ENTRIES} entries in all roots"})
            break
        count, stack = 0, [(root, 0)]
        in_home = root in homes
        while stack:
            clean_budget_check()
            folder, depth = stack.pop()
            if folder in seen or not clean_local_root(folder) or clean_swift_parent(os.path.basename(folder)):
                continue
            seen.add(folder)
            if os.path.lexists(folder) and not os.access(folder, os.R_OK | os.X_OK):
                clean_error_once(errors, {"clean": "tagged-caches", "path": clean_tilde(folder), "error": "unreadable:PermissionError:EACCES"})
                continue
            try:
                with os.scandir(folder) as scan:
                    entries = list(scan)
            except OSError as error:   # one its owner removed since it was listed is no error: nothing to find, nothing refused
                clean_look_failed(errors, "tagged-caches", folder, error)
                continue
            count += len(entries)
            scanned += len(entries)
            if count > share:
                errors.append({"clean": "tagged-caches", "path": clean_tilde(root),
                               "error": f"discovery-incomplete: more than {share} entries in {clean_tilde(root)}"})
                break
            if folder != root and any(e.name == CACHEDIR_TAG for e in entries) and reap_cachedir_tagged(folder):
                found.append((folder, root))
                continue
            if depth >= CLEAN_TAGGED_DEPTH:
                continue
            for entry in entries:
                if entry.name in CLEAN_TAGGED_SKIP or reap_protected(entry.name):
                    continue
                if root in temps and clean_system_temp_entry(root, depth, entry.name):
                    continue   # skip by name before any metadata probe of a system-managed entry
                if folder == root and root in temps and not os.path.lexists(entry.path):
                    continue  # a shared temp root churns: an entry its owner removed since the listing is gone, not refused
                if not clean_directory(entry, "tagged-caches", errors):
                    continue
                if in_home and entry.name in CLEAN_RUST_SCAN_SKIP:
                    continue
                if folder == root and entry.name in CLEAN_RUST_SCAN_TOOL_CACHES and in_home:
                    continue
                stack.append((entry.path, depth + 1))
    found = sorted(set(found))
    clean_memo_put(key, found)
    return found


def clean_tagged_lock_paths(path: str) -> list[Path]:
    """Cargo's own build locks inside a tagged folder, when it is a target folder. Only existing lock files are ever taken."""
    return reap_cargo_locks(path)


def clean_tagged_live_job(path: str) -> None:
    """A tagged folder inside the folders of a starting or running job is that job's: named by it, or declared by it (cwd, worktrees,
    paths; a cwd that is a collection root names no project). Job state that cannot be read keeps the folder."""
    explicit = [f"J-{int(n):04d}" for n in re.findall(r"(?:^|/)J-(\d{3,5})(?=/|$)", path)]
    named = list(dict.fromkeys(reap_job_ids(*Path(path).parts) + explicit))
    collections = {reap_canon(h) for h in [clean_home(), *(clean_home(n) for n in CLEAN_CODE_HOMES), str(reap_cache_root()), str(reap_agent_scratch_root()),
                                           *(str(base) for base, _ in reap_clone_bases()), *clean_worktree_homes()] if os.path.isdir(h)}
    try:
        with db() as conn:
            unfinished = rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')")
        for job in unfinished:
            if job["status"] not in CLEAN_JOB_LIVE:
                continue
            if job["id"] in named:
                raise ReapRefused(f"in-use-by-running-job:{job['id']}")
            claim = dict(job)
            if claim.get("cwd") and reap_canon(Path(claim["cwd"]).expanduser()) in collections:
                claim["cwd"] = None
            for declared in reap_declared_paths(claim):
                if reap_inside(declared, path) or reap_inside(path, declared):
                    raise ReapRefused(f"in-use-by-running-job:{job['id']}")
    except (sqlite3.Error, OSError, HostError, ValueError):
        raise ReapRefused("job-state-unreadable")


def clean_tagged_cargo_target(path: str) -> bool:
    """True for a folder Cargo wrote: `.rustc_info.json`, a tag whose text names Cargo, or a `.fingerprint` folder in a profile (a
    `release` or `debug` child, or any child folder or the child of a target-triple folder). Names and one bounded read of the tag only.
    Such a target is rust-build-output's: it removes the debug profile and incremental caches and keeps `release`."""
    try:
        if os.path.lexists(os.path.join(path, ".rustc_info.json")):
            return True
        fd = os.open(os.path.join(path, CACHEDIR_TAG), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if b"cargo" in os.read(fd, 1024).lower():
                return True
        finally:
            os.close(fd)
    except OSError:
        pass   # a tag that cannot be read is not proof either way; the profile scan below still looks
    try:
        with os.scandir(path) as top:
            children = [e for e in top if e.is_dir(follow_symlinks=False) and not reap_protected(e.name) and not reap_is_git(e.name)]
        for child in children:
            if child.name in ("release", "debug") and os.path.lexists(os.path.join(child.path, ".fingerprint")):
                return True
        for child in children:
            if os.path.lexists(os.path.join(child.path, ".fingerprint")):
                return True
            with os.scandir(child.path) as inner:   # <target>/<triple>/<profile>/.fingerprint
                if any(e.is_dir(follow_symlinks=False) and os.path.lexists(os.path.join(e.path, ".fingerprint")) for e in inner
                       if not reap_protected(e.name) and not reap_is_git(e.name)):
                    return True
    except OSError:
        return True   # unreadable: it could be a target, so it is not this target's to take
    return False


def clean_tagged_identity(path: str, root: str) -> None:
    """What a tag cannot make a cache: the roots themselves, a job's own folder or a scratch task's own folder (their evidence window and
    records are theirs), anything in or inside a kept evidence folder, a system-named entry of the temp folder, and a Cargo target."""
    cache, scratch = reap_canon(reap_cache_root()), reap_canon(reap_agent_scratch_root())
    if path in (cache, scratch, root):
        raise ReapRefused("collection-root")
    parent = os.path.dirname(path)
    if parent == cache and CLEAN_JOB_FOLDER.fullmatch(os.path.basename(path)):
        raise ReapRefused("job-folder")
    if parent == scratch:
        raise ReapRefused("scratch-task-folder")
    if any(reap_fold(part) in EVIDENCE_KEEP_DIRS for part in Path(path).parts):
        raise ReapRefused("evidence-folder")
    for temp in clean_tagged_temp_roots():
        if reap_inside(path, temp):
            parts = os.path.relpath(path, temp).split(os.sep)
            if any(clean_system_temp_entry(temp, i, part) for i, part in enumerate(parts[:2])):
                raise ReapRefused("system-temp-entry")
    if clean_tagged_cargo_target(path):
        raise ReapRefused("cargo-target:left-to-rust-build-output")


def clean_tagged_static(path: str, root: str) -> None:
    """The proofs no window changes: a real directory of this user that still carries a valid tag, below no protected name, holding
    none (names only), no nested repository, no other volume, not in or around a release root, holding no release artifact."""
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ReapRefused("not-a-directory")
    if info.st_uid != os.getuid():
        raise ReapRefused("not-owned-by-user")
    if not reap_cachedir_tagged(path):
        raise ReapRefused("cachedir-tag-missing")
    clean_folder_gates(path)
    for released in (reap_release_root(), reap_release_evidence_root()):
        released = reap_canon(released)
        if reap_inside(path, released) or reap_inside(released, path):
            raise ReapRefused("release-root")
    found = clean_release_like(path, CLEAN_TAGGED_RELEASE_LEVELS, REAP_WALK_ENTRIES, strict=True)
    if found == "release-scan-incomplete":
        raise ReapRefused(found)
    if found:
        raise ReapRefused("release-artifact:" + found)
    if reap_target_release_bearing(path) and not reap_target_release_superseded(path):
        raise ReapRefused("release-artifact:release-bearing")
    if not reap_no_retained_names(path):   # a record, a key, a certificate or an evidence folder anywhere below keeps the whole folder
        raise ReapRefused("retained-names")
    # Inside a repository, git must track nothing in it (a tag is a claim by the folder, not a proof about the repository).
    repo = os.path.dirname(path)
    while reap_inside(repo, root):
        if os.path.lexists(os.path.join(repo, ".git")):
            reap_git_proof(repo, path, ("untracked",))
            break
        if repo == root:
            break
        repo = os.path.dirname(repo)


def clean_tagged_gates(entry: dict, table: dict | None) -> None:
    path, root, hours = entry["path"], entry["root"], entry.get("idleHours")
    if not hours:
        raise ReapRefused("off:taggedCacheIdleHours=0")
    if reap_canon(path) != path or path == root or not reap_inside(path, root):
        raise ReapRefused("outside-root")
    clean_tagged_identity(path, root)
    clean_tagged_live_job(path)
    busy = sorted(set(CLEAN_RUST_BUSY) & clean_running_in(table))
    if busy:
        raise ReapRefused("in-use:" + ",".join(busy))
    clean_stale_tree(path, hours, fresh=table is None, strict=True)   # cheapest first: a recent change stops the walk at once
    reap_holders(path, path, table)
    clean_once(("tagged-static", path), lambda: clean_tagged_static(path, root), table is None)


def clean_plan_git_cache() -> dict | None:
    """Repository verdicts one planning pass shares; None outside a pass, where nothing is remembered."""
    cache = clean_memo_get("plan-git-proofs")
    if cache is None and getattr(CLEAN_MEMO, "data", None) is not None:
        cache = {}
        clean_memo_put("plan-git-proofs", cache)
    return cache


def clean_repository_output_gates(entry: dict, table: dict | None) -> float:
    """Shared repository, ownership and process proof for regenerable project output; return its idle limit."""
    path, repo = entry["path"], entry["repo"]
    if path == repo or not reap_inside(path, repo):
        raise ReapRefused("outside-repository")
    if clean_regen_shipped(path, repo):
        raise ReapRefused("vendored-path")
    if not clean_local_root(path):
        raise ReapRefused("outside-home-volume")
    proof = tuple(entry.get("proof") or CLEAN_OUTPUT_PROOF)
    if table is not None:
        reap_holders(repo, repo, table)   # a plan has the answer at hand: no tree walk and no git for a repository in use. A removal asks last.
    def static():  # nothing here depends on how long the project has been quiet, so one pass proves it once
        clean_folder_gates(path)
        if clean_swift_parent(os.path.basename(path)):
            raise ReapRefused("swift-build-reserved")
        if os.path.basename(path) in CLEAN_WIDE_OUTPUTS:
            found = clean_release_like(path)
            if found:
                raise ReapRefused("release-artifact:" + found)
        # The exception is only for output whose ignored and untracked proofs both run.
        git_proof = proof + ("output-stash-ok",) if {"ignored", "untracked"}.issubset(proof) else proof
        # A plan asks the repository-wide questions (clean, HEAD, stash) once per repository, not once per output folder in it; the
        # removal's own last look (no table) always asks again.
        reap_git_proof(repo, path, git_proof, None if table is None else clean_plan_git_cache())
    clean_once(("output", path, proof), static, table is None)
    # A copy made for a job (site-j0042, .worktrees/J-0042): kept while that job is unfinished, and once it is finished its output
    # needs only CLEAN_PROJECT_JOB_IDLE_HOURS of quiet. Every other project needs the operator's idleHours.
    # Only a job with a live worker (starting or running) protects regenerable output; a parked, blocked or queued job's project still
    # waits the full idleHours. A collection-root cwd names no project; explicit worktree declarations still protect it.
    limit = entry.get("idleHours", 0)
    explicit_named = [f"J-{int(n):04d}" for n in re.findall(r"(?:^|/)J-(\d{3,5})(?=/|$)", repo)]
    named = list(dict.fromkeys(reap_job_ids(*Path(repo).parts) + explicit_named))
    # Ancestor job names protect live work, but do not shorten the existing idle window.
    idle_named = list(dict.fromkeys(reap_job_ids(*Path(repo).parts[-2:]) + explicit_named))
    homes = {reap_canon(h) for h in [clean_home(), *(clean_home(n) for n in CLEAN_CODE_HOMES)] if os.path.isdir(h)}
    with db() as conn:
        unfinished = rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')")
        named_states = {r["status"] for r in rows(conn, "SELECT status FROM jobs WHERE id IN (%s)" % ",".join("?" * len(idle_named)), tuple(idle_named))} if idle_named else set()
    for job in unfinished:
        live = job["status"] in ("starting", "running")
        if job["id"] in named:
            if live:
                raise ReapRefused(f"in-use-by-running-job:{job['id']}")
            continue
        # Only a collection-root cwd is nonspecific. Explicit worktrees remain concrete claims,
        # even when they happen to name a collection root too.
        claim = dict(job)
        if claim.get("cwd") and reap_canon(Path(claim["cwd"]).expanduser()) in homes:
            claim["cwd"] = None
        for declared in reap_declared_paths(claim):
            if live and (reap_inside(declared, repo) or reap_inside(repo, declared)):
                raise ReapRefused(f"in-use-by-running-job:{job['id']}")
    if named_states and not named_states - {"done", "failed", "cancelled"}:
        limit = min(limit, CLEAN_PROJECT_JOB_IDLE_HOURS)
    # Dependency output anywhere inside a job's cache folder: a job that is finished, interrupted, parked or blocked has no worker in
    # it (a live one was refused above), so the output needs only the same short quiet window. The git proofs above still ran.
    if clean_job_idle_scope(path, entry):
        limit = min(limit, CLEAN_PROJECT_JOB_IDLE_HOURS)
    # A linked worktree (a job's copy) may symlink its dependency folder to this one, and it lives outside the repository
    # folder, so the path checks above never see it. Refuse while any such worktree still points at the folder.
    for worktree in clean_linked_worktrees(repo, fresh=(table is None)):
        if os.path.islink(os.path.join(worktree["worktree"], os.path.basename(path))) and \
                reap_canon(os.path.realpath(os.path.join(worktree["worktree"], os.path.basename(path)))) == reap_canon(path):
            raise ReapRefused("linked-worktree-symlink:" + os.path.basename(path))
    if table is None:
        reap_holders(repo, repo, table)
    return limit


def clean_repo_idle_hours(repo: str, fresh: bool) -> float:
    dot_git = os.path.join(repo, ".git")
    gitdir = clean_pointer_target(dot_git) if os.path.isfile(dot_git) else dot_git
    return clean_idle_days(repo, gitdir, fresh=fresh) * 24


def clean_check_repo_idle(entry: dict, limit: float, fresh: bool) -> None:
    checked = now()
    idle = clean_repo_idle_hours(entry["repo"], fresh)
    if idle < limit:
        entry.update(quietGate="repository", quietUntil=checked + (limit - idle) * 3600)
        # Do not round a still-active repository up to the eligibility threshold.
        elapsed = int(idle * 1000) / 1000
        raise ReapRefused(f"recent:{elapsed:g}h-of-{limit}h")


def clean_project_gates(entry: dict, table: dict | None) -> None:
    """Dependency output additionally waits for the existing project idle policy."""
    if "idleHours" not in entry:
        raise ReapRefused("project-idle-policy-unproved")
    limit = clean_repository_output_gates(entry, table)
    clean_check_repo_idle(entry, limit, table is None)


CLEAN_REGEN_SCOPED = ("rust-build-output", "project-dependencies", "swift-module-caches")
CLEAN_REGEN_QUIET_HOURS = 2        # regenerable output in a job or scratch folder: its own quiet window, not the folder's evidence window
CLEAN_REGEN_EMERGENCY_HOURS = 0.5  # at or above cleanEmergencyPercent


def clean_scratch_debris_gates(entry: dict, table: dict | None) -> None:
    """Debris in a job inherits the enclosing job's full evidence-window idle proof."""
    path = reap_canon(entry["path"])
    scope = None
    for root, jobs_only in ((reap_agent_scratch_root(), False), (reap_cache_root(), True)):
        root = reap_canon(root)
        if not reap_inside(path, root) or path == root:
            continue
        parts = os.path.relpath(path, root).split(os.sep)
        if jobs_only and not re.fullmatch(r"J-\d{4,}", parts[0]):
            continue
        scope = os.path.join(root, parts[0])
        break
    if scope is None:
        return
    repo = entry.get("repo")
    try:
        reap_holders(repo or scope, repo or scope, table)
    except ReapRefused as refusal:
        if str(refusal).startswith("in-use:"):
            raise ReapRefused("in-use:worktree-process")
        raise
    if entry["name"] in CLEAN_REGEN_SCOPED:
        # Regenerable output (a Cargo debug/incremental tree, node_modules and the like) is not evidence: the job folder's evidence
        # window does not apply to it. 2026-11-26: 25 GB of idle debug builds and dependencies sat in agent scratch and finished job
        # folders because one note elsewhere in the folder had changed that day. It needs only that no live job claims the folder,
        # nothing holds it (above), and the output itself has been quiet CLEAN_REGEN_QUIET_HOURS; the git proofs still run after.
        clean_tagged_live_job(scope)
        clean_stale_tree(path, entry.get("regenQuietHours", CLEAN_REGEN_QUIET_HOURS), fresh=table is None, strict=True, output=entry)
        return
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    proof = reap_scratch_idle_proof(scope) if deadline is None else reap_scratch_idle_proof(scope, seconds=deadline - time.monotonic())
    if not proof["idle"]:
        raise ReapRefused("idle-" + proof["reason"])
    if not repo:
        return
    # Linked worktrees keep their Git metadata outside the job folder; the idle walk cannot see it.
    dot_git = os.path.join(repo, ".git")
    gitdir = clean_pointer_target(dot_git) if os.path.isfile(dot_git) else dot_git
    if not gitdir or not os.path.isdir(gitdir):
        raise ReapRefused("idle-unreadable")
    cutoff = now() - evidence_expiry_days(reap_policy()) * 86400
    pending = [os.path.join(gitdir, name) for name in ("index", "HEAD", "ORIG_HEAD", "logs")]
    count = 0
    budget = reap_scratch_idle_budget()
    deadline = time.monotonic() + budget["seconds"]
    try:
        while pending:
            clean_budget_check()
            if time.monotonic() >= deadline:
                raise ReapRefused("idle-budget-time-exceeded")
            current = pending.pop()
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                continue
            count += 1
            if count > budget["entries"]:
                raise ReapRefused("idle-budget-exceeded")
            if stat.S_ISLNK(info.st_mode):
                raise ReapRefused("idle-unreadable")
            if info.st_mtime > cutoff:
                raise ReapRefused("idle-recent-change")
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(current) as entries:
                    for child in entries:
                        if count + len(pending) >= budget["entries"]:
                            raise ReapRefused("idle-budget-exceeded")
                        if time.monotonic() >= deadline:
                            raise ReapRefused("idle-budget-time-exceeded")
                        pending.append(child.path)
    except OSError:
        raise ReapRefused("idle-unreadable")


def clean_rust_busy_gate(entry: dict, table: dict | None = None) -> None:
    """Routine pass: any running Cargo/rustc keeps every target. From the first rung up (`perTargetLocks`), a compiler running somewhere
    else no longer keeps this one: the target's own Cargo locks (held through removal by the caller, never created) and the open-handle,
    cwd and command-line probe (reap_holders, run last) decide. 2026-11-26: builds in other jobs kept 13-28 GB of idle targets all day."""
    if entry.get("perTargetLocks"):
        return
    busy = sorted(set(CLEAN_RUST_BUSY) & clean_running_in(table))
    if busy:
        raise ReapRefused("in-use:" + ",".join(busy))


CLEAN_TEMP_FILE_MIN_HOURS = 24
CLEAN_TEMP_FILE_SAMPLE_LIMIT = 25


def clean_temp_root_prefixes(roots: list[str]) -> tuple[str, ...]:
    """Folded path prefixes for temp roots, including both `/private/...` and plain macOS spellings."""
    prefixes = []
    for r in roots:
        clean_r = r.rstrip("/")
        prefixes.append(reap_fold(clean_r + "/"))
        if clean_r.startswith("/private/"):
            prefixes.append(reap_fold(clean_r[len("/private"):] + "/"))
    return tuple(dict.fromkeys(prefixes))


def clean_temp_files_held(table: dict, roots: list[str]) -> tuple[set, list[str]]:
    """Inodes currently open under `roots` plus folded live command lines, for loose temp-file gating.
    Filtering `lsof` paths to `roots` before calling `stat` avoids stalling on unrelated network or removable mounts."""
    prefixes = clean_temp_root_prefixes(roots)
    held = set()
    for _, _, _, name in table.get("files", ()):
        if not name:
            continue
        folded = reap_fold(name)
        if prefixes and not any(folded.startswith(p) for p in prefixes):
            continue
        try:
            got = os.stat(name)
            held.add((got.st_dev, got.st_ino))
        except OSError:
            continue
    cmds = [reap_fold(cmd) for _, cmd in table.get("commands", ()) if cmd]
    return held, cmds


def clean_temp_file_cmd_match(root: str, name: str, cmds: list[str]) -> bool:
    """True when a live process command line references `root/name` under either `/private/...` or plain spelling."""
    full = os.path.join(root, name)
    candidates = [full, *([full[len("/private"):]] if full.startswith("/private/") else ())]
    return any(reap_ps_names(c, cmd) for c in candidates for cmd in cmds)


def clean_temp_linked_worktree(repo: str, path: str) -> tuple[str, str] | None:
    """Return `(common_dir, gitdir)` when `repo` is a verified linked git worktree whose common `.git` directory lives
    outside `path`; else None. Stashes and other local branches live in `common_dir`, not in the linked worktree."""
    dot_git = os.path.join(repo, ".git")
    if not os.path.isfile(dot_git) or os.path.islink(dot_git):
        return None
    code, out = reap_git(repo, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    lines = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if code != 0 or len(lines) != 2:
        return None
    try:
        gitdir, common_dir = reap_canon(lines[0]), reap_canon(lines[1])
        repo_canon, path_canon = reap_canon(repo), reap_canon(path)
    except OSError:
        return None
    if gitdir == common_dir or not os.path.isdir(common_dir) or reap_inside(common_dir, path_canon):
        return None
    try:
        back = reap_read_pointer(os.path.join(gitdir, "gitdir"))
    except (OSError, UnicodeError):
        return None
    if not back:
        return None
    expected = os.path.join(repo_canon, ".git")
    try:
        if reap_canon(back) != reap_canon(expected) and reap_canon(os.path.dirname(back)) != repo_canon:
            return None
    except OSError:
        return None
    return common_dir, gitdir


def clean_temp_nested_git_proof(path: str, original: str) -> list[tuple[str, str, str]]:
    """Prove every git repository inside a temp-root folder is safe to remove:
    - Standalone repos must be clean, stash-free, on a branch with a remote upstream, and have zero unpushed commits
      across HEAD, every local branch, and every tag.
    - Linked worktrees whose common `.git` lives outside `path` must be unlocked, clean, have all HEAD/reflog commits
      saved on a branch/tag/remote, and have HEAD pushed to a remote; main-repo stashes and unrelated branches live in
      the common git dir and are unaffected by removing the linked worktree.
    Returns `[(common_dir, gitdir, repo)]` for any proved linked worktrees so their metadata can be forgotten after removal."""
    repos, git_dirs = [], []
    reap_protected_scan(path, allow_git=True, markers=True, repos=repos, git_dirs=git_dirs)
    if git_dirs or not repos or len(repos) > 16:
        raise ReapRefused(original)
    linked: list[tuple[str, str, str]] = []
    for repo in sorted(repos):
        rel = os.path.relpath(repo, path)
        tag = os.path.basename(path) if rel == "." else rel
        with reap_git_session(repo):
            wt = clean_temp_linked_worktree(repo, path)
            if wt is not None:
                common_dir, gitdir = wt
                if os.path.lexists(os.path.join(gitdir, "locked")):
                    raise ReapRefused(f"nested-git-locked:{tag}")
                code, out = reap_git_clean_closed(repo)
                if code != 0:
                    raise ReapRefused(f"nested-git-unproven:status-exit-{code}:{tag}")
                if out.strip():
                    raise ReapRefused(f"nested-git-dirty:{tag}")
                clean_commits_saved(repo, "HEAD")
                code, ahead = reap_git(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
                if code != 0 or not ahead.strip().isdigit() or int(ahead):
                    raise ReapRefused(f"nested-git-unpushed:{tag}")
                linked.append((common_dir, gitdir, repo))
                continue
            code, out = reap_git_clean_closed(repo)
            if code != 0:
                raise ReapRefused(f"nested-git-unproven:status-exit-{code}:{tag}")
            if out.strip():
                raise ReapRefused(f"nested-git-dirty:{tag}")
            code, stashes = reap_git(repo, "stash", "list")
            if code != 0 or stashes.strip():
                raise ReapRefused(f"nested-git-stash:{tag}")
            code, branch = reap_git(repo, "symbolic-ref", "-q", "HEAD")
            if code != 0:
                raise ReapRefused(f"nested-git-detached:{tag}")
            bname = branch.strip().removeprefix("refs/heads/")
            code, upstream = reap_git(repo, "rev-parse", "--symbolic-full-name", f"{bname}@{{upstream}}")
            upstream = upstream.strip()
            if code != 0 or not upstream.startswith("refs/remotes/"):
                raise ReapRefused(f"nested-git-no-upstream:{bname}")
            code, ahead = reap_git(repo, "rev-list", "--count", "HEAD", "--not", upstream)
            if code != 0 or not ahead.strip().isdigit() or int(ahead):
                raise ReapRefused(f"nested-git-unpushed:{bname}")
            code, ahead_all = reap_git(repo, "rev-list", "--count", "--branches", "--tags", "--not", "--remotes")
            if code != 0 or not ahead_all.strip().isdigit() or int(ahead_all):
                raise ReapRefused(f"nested-git-unpushed:{tag}")
    return linked


def clean_temp_regen_git_proof(parent: str, child_name: str) -> None:
    """When a temp folder kept for `protected-leaf` is itself a git repository, require the regenerable child to be
    git-ignored and completely untracked before reaping it."""
    if not os.path.lexists(os.path.join(parent, ".git")):
        return
    with reap_git_session(parent):
        code, tracked = reap_git(parent, "ls-files", "--", child_name)
        if code != 0 or tracked.strip():
            raise ReapRefused("tracked-in-git:" + child_name)
        code, _ = reap_git(parent, "check-ignore", "-q", "--", child_name)
        if code != 0:
            raise ReapRefused("not-git-ignored:" + child_name)


def clean_temp_folder_gates(path: str, entry: dict) -> None:
    """Temp-root folder gates: normal `clean_folder_gates`, except a `nested-git:` refusal may pass when every nested
    repository is proved clean, stash-free, and fully pushed to its remote (and no protected leaves or bare git dirs exist)."""
    try:
        clean_folder_gates(path)
    except ReapRefused as refusal:
        if not str(refusal).startswith("nested-git:"):
            raise
        linked = clean_temp_nested_git_proof(path, str(refusal))
        entry["allowGit"] = True
        clean_memo_put(("temp-folder-git", path), True)
        if linked:
            entry["linkedWorktrees"] = linked
            clean_memo_put(("temp-folder-worktrees", path), linked)


CLEAN_SWIFT_CACHES = ("SDKExplicitPrecompiledModules", "SDKStatCaches.noindex", "ModuleCache.noindex")
CLEAN_SWIFT_BUSY = ("xcode", "xcodebuild", "swift", "swiftpm", "swift-build", "swift-test", "swift-package", "swiftc",
                    "swift-frontend", "sourcekit-lsp", "clang", "clang++", "xcbuild", "xcbuildservice")


def clean_swift_gates(entry: dict, table: dict | None) -> None:
    """Only compiled SDK module/stat caches. Never sweep the enclosing build, its products or checkouts."""
    path, repo = entry["path"], entry["repo"]
    leaf = Path(path)
    build = leaf.parent.parent
    manifest = build.parent / "Package.swift"
    if leaf.name not in CLEAN_SWIFT_CACHES or leaf.parent.name != "out" or build.name != ".build" \
            or reap_canon(path) != path or not reap_inside(str(build), repo) or not reap_cachedir_tagged(str(build)):
        raise ReapRefused("unproved-swift-build")
    busy = sorted(set(CLEAN_SWIFT_BUSY) & clean_running_in(table))
    if busy:
        raise ReapRefused("in-use:" + ",".join(busy))
    def verify():
        if not stat.S_ISREG(os.lstat(manifest).st_mode) or reap_git(repo, "ls-files", "--error-unmatch", "--", os.path.relpath(manifest, repo))[0]:
            raise ReapRefused("unproved-swift-manifest")
        payload = False
        root_info = os.lstat(path)
        if root_info.st_uid != os.getuid() or getattr(root_info, "st_flags", 0) or not stat.S_ISDIR(root_info.st_mode):
            raise ReapRefused("unsafe-swift-cache-root")
        stamps, children = {"": reap_scratch_entry(root_info)}, {"": set()}
        def visit(rel, name, info, level, device):
            nonlocal payload
            if info is None or info.st_dev != device or info.st_uid != os.getuid() or getattr(info, "st_flags", 0):
                raise ReapRefused("unsafe-swift-cache-member")
            stamps[rel] = reap_scratch_entry(info)
            children[os.path.dirname(rel)].add(name)
            if stat.S_ISDIR(info.st_mode) and leaf.name == "ModuleCache.noindex" and level == 0 and re.fullmatch(r"[A-Z0-9]{4,32}", name):
                children[rel] = set()
                return True
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ReapRefused("unsafe-swift-cache-member")
            if not level and name in ("modules.timestamp", "Session.modulevalidation"):
                return False
            pattern = r"[A-Za-z0-9_.-]+-[a-f0-9]+\.sdkstatcache" if leaf.name == "SDKStatCaches.noindex" else r"[A-Za-z0-9_.-]+-[A-Z0-9]{6,}\.pcm"
            if not re.fullmatch(pattern, name):
                raise ReapRefused("unknown-swift-cache-member")
            payload = True
            return False
        reap_fd_walk(path, visit, REAP_WALK_ENTRIES, time.monotonic() + CLEAN_RELEASE_SCAN_SECONDS)
        if not payload:
            raise ReapRefused("empty-swift-cache")
        if table is None:
            entry["_approved"] = {"stamps": stamps, "children": children}
    clean_once(("swift-cache", path), verify, table is None)
    clean_stale_tree(path, 24, strict=True, fresh=table is None, output=entry)
    clean_project_gates(entry, table)
    if entry.get("_swiftLock") != reap_scratch_entry(os.lstat(build / ".lock")):
        raise ReapRefused("lock-unstable:swift-build")
    if table is None:
        clean_output_boundary(entry)


def clean_exact_identity(path: str) -> tuple:
    if not os.path.isabs(path) or os.path.normpath(path) != path or any(reap_protected(n) or reap_is_git(n) for n in Path(path).parts):
        raise ReapRefused("exact-path:expected-canonical-directory")
    if any(os.path.islink(p) for p in reversed((Path(path), *Path(path).parents))) or not clean_local_root(path):
        raise ReapRefused("exact-path:alias-or-other-volume")
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ReapRefused("exact-path:expected-owned-directory")
    return info.st_dev, info.st_ino, info.st_ctime_ns


CLEAN_CLONE_START_WINDOW_SECONDS = 120


def clean_proc_start_epoch(pid: str) -> float | None:
    """Process start time in Unix seconds via `ps -o lstart=` in UTC, or None if unavailable."""
    code, out = reap_probe(["ps", "-o", "lstart=", "-p", str(pid)], 5, {**os.environ, "TZ": "UTC", "LC_ALL": "C"})
    if code != 0 or not out.strip():
        return None
    try:
        at = time.strptime(out.strip(), "%a %b %d %H:%M:%S %Y")  # UTC: calendar.timegm, which this block may not import
        year = at.tm_year
        days = 365 * (year - 1970) + (year - 1969) // 4 - (year - 1901) // 100 + (year - 1601) // 400 + at.tm_yday - 1
        return float(days * 86400 + at.tm_hour * 3600 + at.tm_min * 60 + at.tm_sec)
    except ValueError:
        return None


def clean_links_inside_tree(root: str, target_dev: int, target_ino: int) -> int:
    """Count regular-file entries inside `root` referencing `(target_dev, target_ino)`."""
    count = 0
    stack = [root]
    while stack:
        clean_budget_check()
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                for de in it:
                    try:
                        st = de.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return count + 10**9  # fail closed if unreadable
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(de.path)
                    elif stat.S_ISREG(st.st_mode) and st.st_dev == target_dev and st.st_ino == target_ino:
                        count += 1
        except OSError:
            return count + 10**9  # fail closed if unreadable
    return count


def clean_browser_clone_holders(path: str, table: dict | None = None) -> None:
    """Holder check for browser code-sign clones.

    macOS hard-links the app binary into every clone, so `lsof` may report a running browser's `txt` handle under
    any sibling clone path. A `txt` handle is ignored only when:
    1. A link to that inode exists outside `path` (`st_nlink > links_inside`).
    2. The process start time is readable and outside ±120 s of the clone's birth/mtime.
    3. No running command line names this clone's suffix.
    Every other handle (`cwd`, data fds, single-link `txt`, unverified start time) keeps the clone.
    """
    if table is None:
        code, out = reap_probe(["lsof", "-n", "-P", "-Fp", "--", path], 30)
        if code not in (0, 1):
            raise ReapRefused(f"probe-failed:lsof:{code}")
        if out.strip():
            raise ReapRefused("in-use:target-open:pid " + ",".join(sorted({line[1:] for line in out.splitlines() if line.startswith("p")})[:5]))
        table = reap_process_table()
    folded = reap_fold(path)
    folded_prefix = folded.rstrip("/") + "/"
    base = os.path.basename(path.rstrip("/"))
    suffix = base.removeprefix("code_sign_clone.") if base.startswith("code_sign_clone.") else ""
    if len(suffix) >= 4:
        suffix_fold = reap_fold(suffix)
        for pid, cmd_text, cmd_fold in table.get("commandsFolded") or [(p, c, reap_fold(c)) for p, c in table.get("commands", ())]:
            if suffix_fold in cmd_fold:
                raise ReapRefused(f"in-use:command-line:{pid}({os.path.basename(cmd_text.split()[0]) if cmd_text.split() else '?'})")
    try:
        clone_st = os.lstat(path)
    except OSError:
        reap_holders(path, path, table)
        return
    clone_birth = getattr(clone_st, "st_birthtime", None) or clone_st.st_mtime
    proc_starts: dict[str, float | None] = {}
    kept_files, kept_folded = [], []
    raw_files = table.get("files") or []
    for pid, command, fd, name in raw_files:
        nf = reap_fold(reap_private_alias(name))
        if (nf == folded or nf.startswith(folded_prefix)) and fd == "txt":
            try:
                st = os.lstat(name)
            except OSError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                if clean_links_inside_tree(path, st.st_dev, st.st_ino) < st.st_nlink:
                    if pid not in proc_starts:
                        proc_starts[pid] = clean_proc_start_epoch(pid)
                    started = proc_starts[pid]
                    if started is not None and abs(started - clone_birth) > CLEAN_CLONE_START_WINDOW_SECONDS:
                        continue  # provably linked outside this clone and process did not launch with it
        kept_files.append((pid, command, fd, name))
        kept_folded.append((pid, command, fd, nf))
    filtered = {**table, "files": kept_files, "filesFolded": kept_folded}
    reap_holders(path, path, filtered)


def clean_extra_gates(entry: dict, table: dict | None = None, *, fresh: bool | None = None) -> None:
    path, kind = entry["path"], entry["name"]
    is_fresh = (table is None) if fresh is None else fresh
    clean_output_boundary(entry)
    clean_once(("above", os.path.dirname(path)), lambda: clean_marker_above(path), is_fresh)  # one look per parent and pass, fresh at removal
    if "exactIdentity" in entry and clean_exact_identity(path) != entry["exactIdentity"]:
        raise ReapRefused("exact-path:identity-changed")
    if kind == "tagged-caches":  # its own window: a job folder's evidence window (clean_scratch_debris_gates) does not apply to a cache
        return clean_tagged_gates(entry, table)
    if kind in CLEAN_RECLAIM_NAMES:   # each with its own windows and proofs (the reclaim rules), not a job folder's evidence window
        return clean_reclaim_gates(entry, table)
    if not clean_job_idle_scope(path, entry) and not (kind == "rust-build-output" and entry.get("detached")):
        clean_scratch_debris_gates(entry, table)
    if kind == "swift-module-caches":
        return clean_swift_gates(entry, table)
    if kind == "project-dependencies":
        clean_project_gates(entry, table)
    elif kind == "agent-leftovers" and entry.get("tempRoot"):
        clean_once(("temp-folder", path), lambda: clean_temp_folder_gates(path, entry), is_fresh)
        if not is_fresh:
            if clean_memo_get(("temp-folder-git", path)):
                entry["allowGit"] = True
            linked = clean_memo_get(("temp-folder-worktrees", path))
            if linked:
                entry["linkedWorktrees"] = linked
    elif kind != "rust-build-output":
        clean_once(("folder", path), lambda: clean_folder_gates(path), is_fresh)
    if kind == "project-dependencies":
        pass
    elif kind == "rust-build-output":
        if entry.get("detached"):
            target = entry["target"]
            if not reap_cachedir_tagged(target) or not clean_tagged_cargo_target(target):
                raise ReapRefused("not-a-cargo-target")
            clean_tagged_live_job(target)
            clean_rust_busy_gate(entry, table)
            if table is not None:
                reap_holders(target, target, table)  # a new holder outranks an archive-only wait in the preview
            clean_stale_tree(path, entry.get("idleHours", CLEAN_POLICY["taggedCacheIdleHours"]), fresh=table is None, strict=True, output=entry)
            if entry.get("checkReleaseLike"):
                found = clean_release_like(path)
                if found:
                    raise ReapRefused("release-artifact:" + found)
            clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
            clean_once(("folder", target), lambda: clean_folder_gates(target), table is None)
            if table is not None:
                return  # already checked this snapshot; the fresh probe below stays last on removal
        else:
            clean_repository_output_gates(entry, table)
            if entry.get("checkReleaseLike"):
                found = clean_release_like(path)
                if found:
                    raise ReapRefused("release-artifact:" + found)
            if not entry.get("scratchTarget") and "clean" not in (entry.get("proof") or CLEAN_OUTPUT_PROOF) and entry.get("idleHours"):  # a dirty or stashed repo: only an idle one
                clean_check_repo_idle(entry, entry["idleHours"], table is None)
            clean_rust_busy_gate(entry, table)
            clean_once(("folder", entry["target"]), lambda: clean_folder_gates(entry["target"]), table is None)
    elif kind in ("dev-tool-caches", "darwin-user-caches"):
        info = os.lstat(path)
        if info.st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        busy = sorted(set(entry.get("busy") or ()) & clean_running_in(table, is_fresh))
        if busy:
            raise ReapRefused("in-use:" + ",".join(busy))
        if entry.get("gate"):
            clean_once(("npm-gate", entry["gate"]), lambda: clean_npm_gate(entry["gate"]), table is None)
        clean_stale_tree(path, entry.get("idleHours", CLEAN_DEV_CACHE_IDLE_HOURS), fresh=table is None)
        clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
    elif kind == "agent-leftovers":
        if os.lstat(path).st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        if entry.get("regenChild"):
            clean_temp_regen_git_proof(entry["root"], os.path.basename(path))
        clean_stale_tree(path, entry.get("idleHours", 6), fresh=is_fresh)
    elif kind == "browser-clones":
        info = os.lstat(path)
        if info.st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        if now() - info.st_mtime < 3600:
            raise ReapRefused("recent:less-than-1h")
    elif kind == "chrome-headless":
        if os.lstat(path).st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        idle = entry.get("idleHours", CLEAN_CHROME_HEADLESS_IDLE_HOURS)
        clean_stale_tree(path, idle, fresh=table is None)
        companion = entry.get("companion")
        if companion and os.path.isdir(companion) and not os.path.islink(companion):
            clean_stale_tree(companion, idle, fresh=table is None)
            reap_holders(companion, companion, table)
    elif kind == "uv" and entry.get("uvArchive"):
        if os.lstat(path).st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        clean_stale_tree(path, entry.get("idleHours", CLEAN_UV_ARCHIVE_IDLE_HOURS), fresh=table is None)
    else:
        if os.path.basename(path) in clean_playwright_needed(entry["root"]):
            raise ReapRefused("needed-by-playwright-install")
        if now() - os.lstat(path).st_mtime < 3600:
            raise ReapRefused("recent:less-than-1h")
        builds = clean_browser_builds(entry["root"])
        if not any(browser == entry["browser"] and build > entry["build"] for _, browser, build in builds):
            raise ReapRefused("newest-browser-build")
    target = entry.get("target", path)
    if kind == "browser-clones":
        clean_browser_clone_holders(target, table)
    else:
        reap_holders(target, target, table)


def clean_extra_discover(only: set, errors: list, idle_hours: int = 48, rung: dict | None = None) -> tuple[list[dict], list]:
    """Discover extra-rule candidate folders (and temp-file batches) before per-rung gate checks. In a preview the rules share the time:
    one slow walk must not leave every later rule unseen."""
    entries, temp_file_candidates = [], []
    if getattr(REAP_PROBE, "cleanDeadline", None) is None:
        clean_extra_find(entries, temp_file_candidates, only, errors, idle_hours, rung)
        return entries, temp_file_candidates
    listed = set().union(*CLEAN_DISCOVERY_ORDER)
    groups = [group for group in (*(only & set(names) for names in CLEAN_DISCOVERY_ORDER), only - listed) if group]
    for position, group in enumerate(groups):
        with clean_budget_share(1 / (len(groups) - position)):
            try:
                clean_extra_find(entries, temp_file_candidates, group, errors, idle_hours, rung)
            except (CLEAN_DRY_LIMIT, ReapRefused):
                clean_unfinished(*group)
    return entries, temp_file_candidates


# The order in which clean_extra_find looks: a later rule skips what an earlier one listed.
CLEAN_DISCOVERY_ORDER = (("rust-build-output",), ("project-dependencies", "swift-module-caches"), ("tagged-caches",), ("cli-releases",),
                         ("coordinator-outputs",), ("release-scratch",), ("temp-build-caches",), ("overflow-retention",), ("agent-leftovers",))


def clean_extra_find(entries: list[dict], temp_file_candidates: list, only: set, errors: list, idle_hours: int, rung: dict | None) -> None:
    proof = tuple(rung["outputProof"]) if rung else CLEAN_OUTPUT_PROOF
    wide = bool(rung and rung["wide"])
    temp_hours = rung["temp"]["user"] if rung and rung["rung"] != 0 and rung["name"] != CLEAN_STEADY else None
    quiet = CLEAN_REGEN_EMERGENCY_HOURS if rung and rung.get("emergency") else CLEAN_REGEN_QUIET_HOURS
    exact = clean_memo_get("exact-path")
    def add(name, path, root, **extra):
        if exact is not None:
            if path != exact[0]:
                return
            extra["exactIdentity"] = exact[1]
            if extra.get("repo"):
                extra["proof"] = CLEAN_OUTPUT_PROOF
        if name in CLEAN_REGEN_SCOPED:
            extra.setdefault("regenQuietHours", quiet)
        if name == "rust-build-output" and rung and rung["rung"] not in (0, CLEAN_STEADY):
            extra.setdefault("perTargetLocks", True)
        entries.append({"name": name, "kind": "debris", "path": path, "root": root, "paths": [path], "tier": "safe", **extra})
    if "rust-build-output" in only:
        relaxed = {"proof": proof, "idleHours": idle_hours} if proof != CLEAN_OUTPUT_PROOF else {}
        scratch_root = reap_canon(reap_agent_scratch_root())
        seen_targets = set()
        for target, repo in clean_rust_targets(errors):
            canon_target = reap_canon(target)
            seen_targets.add(canon_target)
            in_scratch = bool(scratch_root and reap_inside(canon_target, scratch_root))
            target_opts = {"proof": ("ignored", "untracked"), "scratchTarget": True} if in_scratch else relaxed
            debug = os.path.join(target, "debug")
            if os.path.isdir(debug) and not os.path.islink(debug):
                add("rust-build-output", debug, target, target=target, repo=repo, **target_opts)
            for profile in clean_scan(target, "rust-build-output", errors):
                if profile.name == "debug" or not clean_directory(profile, "rust-build-output", errors) or reap_protected(profile.name):
                    continue
                subs = ("incremental", "deps", "build") if in_scratch else ("incremental",)
                for sub in subs:
                    path = os.path.join(profile.path, sub)
                    if os.path.isdir(path) and not os.path.islink(path):
                        extra = {"checkReleaseLike": True} if sub == "build" else {}
                        add("rust-build-output", path, target, target=target, repo=repo, **extra, **target_opts)
        detached_hours = rung["taggedHours"] if rung else CLEAN_POLICY["taggedCacheIdleHours"]
        if detached_hours:
            for target, _ in clean_detached_rust_targets(errors):
                canon_target = reap_canon(target)
                if canon_target in seen_targets:
                    continue
                in_scratch = bool(scratch_root and reap_inside(canon_target, scratch_root))
                entry_hours = quiet if in_scratch else detached_hours
                debug = os.path.join(target, "debug")
                if os.path.isdir(debug) and not os.path.islink(debug):
                    add("rust-build-output", debug, target, target=target, detached=True, idleHours=entry_hours)
                for profile in clean_scan(target, "rust-build-output", errors):
                    if profile.name == "debug" or not clean_directory(profile, "rust-build-output", errors) or reap_protected(profile.name):
                        continue
                    subs = ("incremental", "deps", "build") if in_scratch else ("incremental",)
                    for sub in subs:
                        path = os.path.join(profile.path, sub)
                        if os.path.isdir(path) and not os.path.islink(path):
                            extra = {"checkReleaseLike": True} if sub == "build" else {}
                            add("rust-build-output", path, target, target=target, detached=True, idleHours=entry_hours, **extra)
    if idle_hours and only.intersection(("project-dependencies", "swift-module-caches")):
        for path, repo in clean_project_outputs(errors, wide):
            if "project-dependencies" in only and not clean_swift_parent(os.path.basename(path)):
                add("project-dependencies", path, os.path.dirname(path), repo=repo, idleHours=idle_hours, proof=proof)
            if "swift-module-caches" in only and os.path.basename(path) == ".build":
                out = os.path.join(path, "out")
                if not clean_local_root(path) or not clean_local_root(out):
                    continue
                for name in CLEAN_SWIFT_CACHES:
                    leaf = os.path.join(out, name)
                    if clean_local_root(leaf):
                        add("swift-module-caches", leaf, out, repo=repo, idleHours=idle_hours, proof=CLEAN_OUTPUT_PROOF)
    if "tagged-caches" in only:
        hours = rung["taggedHours"] if rung else CLEAN_POLICY["taggedCacheIdleHours"]
        for path, root in clean_tagged_find(errors, bool(rung and rung["name"] == CLEAN_STEADY)) if hours else ():
            add("tagged-caches", path, root, idleHours=hours)
    reclaim = rung["reclaim"] if rung and rung.get("reclaim") else clean_reclaim_settings(None)
    if "cli-releases" in only:
        clean_cli_release_entries(errors, reclaim["cliReleasesKeep"], add)
    if "coordinator-outputs" in only:
        clean_coord_entries(errors, reclaim, add)
    if "release-scratch" in only:
        clean_release_scratch_entries(errors, reclaim, add)
    if "temp-build-caches" in only:
        clean_temp_build_entries(errors, add)
    if "overflow-retention" in only:
        clean_overflow_entries(errors, reclaim, add)
    if "agent-leftovers" in only:
        for root, sessions in clean_leftover_roots():
            try:
                if not os.path.isdir(root) or os.path.islink(root) or os.lstat(root).st_uid != os.getuid():
                    continue
            except OSError as error:
                errors.append({"clean": "agent-leftovers", "path": clean_tilde(root), "error": clean_os_refusal(error)})
                continue
            for child in clean_scan(root, "agent-leftovers", errors):
                if not sessions and CLEAN_TEMP_SYSTEM.match(child.name):
                    continue
                matches = sessions or bool(re.fullmatch(r"(?:.+-verify-.+|ultraterm-release\..+|.*-rust-target.*)", child.name))
                if not sessions and CLEAN_TEMP_BUILD.match(child.name):
                    continue   # temp-build-caches' own, with its one-hour window
                if matches and clean_directory(child, "agent-leftovers", errors) and not reap_protected(child.name):
                    add("agent-leftovers", child.path, root)
        seen = {e["path"] for e in entries}
        sessions_root = os.path.realpath(f"/private/tmp/claude-{os.getuid()}")
        for root, hours in clean_temp_roots():
            dir_hours = min(hours, temp_hours) if temp_hours else hours
            file_hours = max(CLEAN_TEMP_FILE_MIN_HOURS, dir_hours)
            file_cutoff = now() - file_hours * 3600
            root_files = []
            for child in clean_scan(root, "agent-leftovers", errors):
                if child.path in seen or CLEAN_TEMP_SYSTEM.match(child.name) or reap_protected(child.name) \
                        or os.path.realpath(child.path) == sessions_root:
                    continue
                if child.name == "node-compile-cache" or CLEAN_TEMP_BUILD.match(child.name):
                    continue   # temp-build-caches' own, with its one-hour window
                try:
                    info = child.stat(follow_symlinks=False)
                except OSError as error:
                    clean_look_failed(errors, "agent-leftovers", child.path, error)
                    continue
                if info.st_uid != os.getuid():
                    continue
                if stat.S_ISDIR(info.st_mode):
                    entry_hours = dir_hours
                    if child.name.startswith("tmp"):
                        coord = os.path.join(child.path, "coord")
                        if os.path.isdir(coord) and not os.path.islink(coord):
                            entry_hours = min(dir_hours, CLEAN_TEMP_COORD_IDLE_HOURS)
                    add("agent-leftovers", child.path, root, idleHours=entry_hours, tempRoot=True)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and reap_scratch_changed(info) <= file_cutoff:
                    blk = getattr(info, "st_blocks", 0) * 512 or info.st_size
                    root_files.append((child.name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, blk))
            if root_files:
                temp_file_candidates.append((root, file_hours, root_files))
    if "browser-clones" in only:
        for root in clean_clone_roots():
            for clone in clean_scan(root, "browser-clones", errors):
                if clone.name.startswith("code_sign_clone.") and clean_directory(clone, "browser-clones", errors):
                    add("browser-clones", clone.path, root)
    if "chrome-headless" in only:
        headless_roots = clean_chrome_headless_roots()
        for root in headless_roots:
            others = [r for r in headless_roots if r != root]
            for child in sorted(clean_scan(root, "chrome-headless", errors), key=lambda c: c.name):
                if child.name.startswith("scoped_dir") and not reap_protected(child.name) \
                        and clean_directory(child, "chrome-headless", errors):
                    companions = [os.path.join(r, child.name) for r in others
                                  if os.path.isdir(os.path.join(r, child.name)) and not os.path.islink(os.path.join(r, child.name))]
                    extra = {"companion": companions[0]} if companions else {}
                    add("chrome-headless", child.path, root, idleHours=CLEAN_CHROME_HEADLESS_IDLE_HOURS, **extra)
    if "playwright" in only:
        root = clean_home("Library", "Caches", "ms-playwright")
        needed = clean_playwright_needed(root)
        for path, browser, build in clean_browser_builds(root, errors):
            if os.path.basename(path) not in needed:
                add("playwright", path, root, browser=browser, build=build)
    if "dev-tool-caches" in only:
        dev_hours = min(CLEAN_DEV_CACHE_IDLE_HOURS, 2) if (rung and isinstance(rung.get("rung"), int) and rung["rung"] >= 1) else CLEAN_DEV_CACHE_IDLE_HOURS
        for spec in CLEAN_DEV_TOOL_CACHES:
            # Never follow native GC (even a refusal) with whole-folder removal on a later rung.
            if spec.get("native") and not clean_installed(spec["native"]):
                continue
            for rel in spec["paths"]:
                if rel[0] == "Library" and os.uname().sysname != "Darwin":
                    continue
                cache_root = clean_home(*rel)
                if not os.path.isdir(cache_root) or os.path.islink(cache_root):
                    continue
                try:
                    cache_root = reap_canon(cache_root)
                except OSError as error:
                    errors.append({"clean": "dev-tool-caches", "path": clean_tilde(cache_root), "error": clean_os_refusal(error)})
                    continue
                for child in sorted(clean_scan(cache_root, "dev-tool-caches", errors), key=lambda c: c.name):
                    if not reap_protected(child.name) and clean_directory(child, "dev-tool-caches", errors):
                        add("dev-tool-caches", child.path, cache_root, tool=spec["tool"], busy=spec["busy"], idleHours=dev_hours,
                            **({"gate": spec["gate"]} if spec.get("gate") else {}))
    if "darwin-user-caches" in only:
        darwin_root = clean_darwin_cache_dir()
        if darwin_root:
            darwin_hours = 1 if (rung and isinstance(rung.get("rung"), int) and rung["rung"] >= 1) else CLEAN_DEV_CACHE_IDLE_HOURS
            for spec in CLEAN_DARWIN_USER_CACHES:
                target = os.path.join(darwin_root, spec["name"])
                if os.path.isdir(target) and not os.path.islink(target):
                    add("darwin-user-caches", target, darwin_root, tool=spec["name"], busy=spec["busy"], idleHours=darwin_hours)


def clean_extra_entries(only: set, errors: list, idle_hours: int = 48, rung: dict | None = None) -> list[dict]:
    """`rung` is a ladder profile (clean_profile); without one the routine rules apply."""
    # Within a dry pass targets and policy are fixed. Only the window, wider output set and emergency
    # quiet period change discovery. Re-run gates on fresh copies: a new holder or claim must still win.
    key = ("dry-extra", idle_hours, bool(rung and rung["wide"]), bool(rung and rung.get("emergency")))
    cached = clean_memo_get(key)
    if cached is not None:
        entries, temp_file_candidates = cached
        entries = [dict(entry) for entry in entries]
    else:
        with clean_budget_share(CLEAN_DRY_DISCOVERY_SHARE):
            entries, temp_file_candidates = clean_extra_discover(only, errors, idle_hours, rung)
        if clean_memo_get("dry-run") and not clean_memo_get("unchecked"):
            clean_memo_put(key, ([dict(entry) for entry in entries], temp_file_candidates))
    clean_budget_check()
    # this plan's own copy: clean_running_in keeps its one look at the running programs in it
    table = dict(reap_process_table()) if (entries or ("agent-leftovers" in only and temp_file_candidates)) else None
    pending = [entry for entry in entries if "keep" not in entry]   # kept at discovery (the newest releases or outputs, an unproved reference search): nothing to probe
    if getattr(REAP_PROBE, "cleanDeadline", None) is not None:   # a preview asks each rule in turn, so that one rule's folders do not use up the time of all
        turns = Counter()
        def turn(entry):
            turns[entry["name"]] += 1
            return turns[entry["name"]]
        pending.sort(key=turn)
    for position, entry in enumerate(pending):
        try:
            clean_budget_check()
            with ExitStack() as stack:
                clean_output_locks(stack, entry, False)
                clean_extra_gates(entry, table)
        except (CLEAN_DRY_LIMIT, ReapRefused, OSError) as error:
            if clean_budget_spent():   # a refusal at the deadline may be the deadline's own: neither a candidate nor kept, only not checked
                late = {id(e) for e in pending[position:]}
                clean_unchecked(*(e["name"] for e in pending[position:]), *({"agent-leftovers"} & only))
                return [e for e in entries if id(e) not in late]
            entry["keep"] = str(error) if isinstance(error, ReapRefused) else clean_os_refusal(error)
    try:
        clean_extra_follow(entries, only, errors, table, temp_file_candidates)
    except CLEAN_DRY_LIMIT:
        clean_unchecked(*({"agent-leftovers", "temp-build-caches"} & only))
    return entries


def clean_extra_follow(entries: list[dict], only: set, errors: list, table: dict | None, temp_file_candidates: list) -> None:
    """What the verdicts on the folders make possible: single old files and rebuildable children of folders that stay."""
    if "temp-build-caches" in only:
        entries.extend(clean_compile_cache_batches(entries, table))
    if "agent-leftovers" in only:
        # Temp-root folders kept only because they contain a protected leaf (such as `.wrangler` or `.env`) stay intact,
        # while their direct regenerable children (such as `node_modules`) may still be reaped if they hold no protected names.
        regen_children = []
        for entry in entries:
            if entry["name"] != "agent-leftovers" or not entry.get("tempRoot"):
                continue
            if not str(entry.get("keep") or "").startswith("protected-leaf:"):
                continue
            parent = entry["path"]
            for child in clean_scan(parent, "agent-leftovers", errors, listed=True):
                if reap_protected(child.name) or clean_swift_parent(child.name) or not clean_directory(child, "agent-leftovers", errors):
                    continue
                manifests = clean_output_manifests(child.name, CLEAN_PROJECT_OUTPUTS)
                if manifests is None:
                    continue
                if manifests and not any(os.path.isfile(os.path.join(parent, m)) for m in manifests):
                    continue
                try:
                    if child.stat(follow_symlinks=False).st_uid != os.getuid():
                        continue
                except OSError:
                    continue
                child_entry = {"name": "agent-leftovers", "kind": "debris", "path": child.path, "root": parent,
                               "paths": [child.path], "tier": "safe", "idleHours": entry["idleHours"], "regenChild": True}
                try:
                    clean_extra_gates(child_entry, table)
                except (ReapRefused, OSError) as error:
                    clean_budget_check()
                    child_entry["keep"] = str(error) if isinstance(error, ReapRefused) else clean_os_refusal(error)
                regen_children.append(child_entry)
        entries.extend(regen_children)
        if temp_file_candidates:
            held_inodes, cmds = clean_temp_files_held(table or {}, [r for r, _, _ in temp_file_candidates])
            for root, file_hours, root_files in temp_file_candidates:
                try:
                    clean_marker_gate(root)
                    keep = {}
                except ReapRefused as refusal:
                    keep = {"keep": str(refusal)}
                kept_files = [f for f in root_files
                              if (f[1], f[2]) not in held_inodes and not clean_temp_file_cmd_match(root, f[0], cmds)]
                if kept_files:
                    entries.append({"name": "agent-leftovers", "kind": "temp-file-batch", "path": root, "root": root,
                                    "paths": [], "tier": "safe", "idleHours": file_hours, "files": kept_files,
                                    "fileCount": len(kept_files), "bytes": sum(f[6] for f in kept_files), "sizeComplete": True, **keep})


# ---- reclaim rules (0.20.0) ----------------------------------------------------------------------------------------------------------
# Space that a manual reclaim found and no rule reached: superseded side-by-side releases of self-updating command-line tools, build
# output inside finished coordinator jobs, release scratch, temp build caches. Each goes through the guarded removal (fence, receipt,
# last look) behind the usual proofs: retention markers and protected names (clean_folder_gates), no process holding it (open files,
# working directories and command lines), an age threshold, and git ignore/untracked proofs wherever a repository is involved.
CLEAN_RECLAIM_NAMES = ("cli-releases", "coordinator-outputs", "release-scratch", "temp-build-caches", "overflow-retention")
CLEAN_SEMVER = re.compile(r"v?(\d{1,9})\.(\d{1,9})\.(\d{1,9})(?:-([0-9A-Za-z.-]{1,64}))?(?:\+[0-9A-Za-z.-]{1,64})?")
CLEAN_RELEASES_QUIET_HOURS = 1        # a release installed less than this long ago may still be unpacking
CLEAN_RELEASES_SELF_MANAGED = (".retired-at", ".ran-at")   # markers a tool writes when it prunes its own releases (first wins the reason)
CLEAN_RELEASES_MARKER_VERSIONS = 512  # version folders one marker search may look into; more proves nothing and every version stays
CLEAN_REF_FILE_BYTES = 1 << 20        # a settings file or wrapper larger than this is not read (and names nothing)
CLEAN_REF_CELLAR = 60000               # separate allowance for the Homebrew Cellar's tops: a big Cellar must not starve the proof of the tool's own places
CLEAN_REF_FILES = 5000                # files and links one tool's reference search may look at; more proves nothing
CLEAN_REF_SUFFIXES = (".json", ".jsonc", ".json5", ".toml", ".yaml", ".yml", ".ini", ".conf", ".cfg", ".sh", ".zsh", ".bash", ".plist")
CLEAN_REF_SKIP = frozenset({"sessions", "logs", "log", "cache", "caches", "tmp", "history", "node_modules", ".git", "releases"})
CLEAN_REF_NEVER_HOMES = frozenset({"local", "config", "cache", "share", "ssh", "gnupg", "trash", "git", "npm", "cargo"})
CLEAN_BREW_PREFIXES = ("/opt/homebrew", "/usr/local")
CLEAN_COORD_OUTPUT = re.compile(r"^(?:target|.+-target|node_modules|dist|\.cloudflare)$")
CLEAN_COORD_NEVER = frozenset({"notes", "reports", "evidence", "handoffs", "handoff", ".git"})   # never entered, never a candidate's ancestor
CLEAN_COORD_FINISHED = ("done", "failed", "cancelled")
CLEAN_COORD_IDLE = ("parked", "blocked")
CLEAN_COORD_IDLE_HOURS = 24           # a parked or blocked job's output goes once its folder is untouched this long
CLEAN_COORD_QUIET_HOURS = 1           # a finished job's output: nothing in it changed this long
CLEAN_COORD_DEPTH = 8
CLEAN_COORD_ENTRIES = 2_000_000
CLEAN_COORD_STATUS_SECONDS = 20
CLEAN_COORD_MANIFESTS = {"node_modules": ("package.json",), "dist": ("package.json", "vite.config.ts", "vite.config.js", "tsconfig.json"),
                         ".cloudflare": ("package.json", "wrangler.toml", "wrangler.json", "wrangler.jsonc")}
CLEAN_RELEASE_SCRATCH = re.compile(r"^rel(?:ease)?[-_.].+")
CLEAN_RELEASE_OUT = re.compile(r"^out(?:\d+|[-_.].+)?$")
CLEAN_RELEASE_UNZ = re.compile(r"^unz(?:\d+|[-_.].+)?$")
CLEAN_RELEASE_OUTS_KEEP = 2           # staged release outputs: the newest this many stay
CLEAN_RELEASE_QUIET_HOURS = 1
CLEAN_TEMP_BUILD = re.compile(r"^(?:.+-publish-check\..+|oss-leaks-.+|tsx-\d+)$")
CLEAN_TEMP_BUILD_HOURS = 1


def clean_reclaim_settings(policy: dict | None) -> dict:
    policy = policy or {}
    return {key: clean_setting(policy, key) for key in ("cliReleasesKeep", "coordinatorRoots", "coordinatorJobCommand",
                                                        "coordinatorJobListCommand", "releaseScratchRoots")}


def clean_semver(name: str):
    """A sortable key for a semantic version folder name (`1.2.3`, `v1.2.3-rc.1`), else None. A prerelease sorts before its release."""
    match = CLEAN_SEMVER.fullmatch(name)
    if not match:
        return None
    pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in (match[4] or "").split(".") if p)
    return (int(match[1]), int(match[2]), int(match[3]), 0 if match[4] else 1, pre)


def clean_expand(path: str) -> str:
    """A configured folder: absolute, `~`-prefixed, or relative to the home folder."""
    if path == "~" or path[:2] == "~" + os.sep:
        return clean_home(path[2:])
    return path if os.path.isabs(path) else clean_home(path)


def clean_release_homes(errors: list) -> list[tuple[str, str]]:
    """(tool, releases folder) for every `<data home>/<tool>/releases/` ($XDG_DATA_HOME, else `.local/share` in the home folder)."""
    base = os.environ.get("XDG_DATA_HOME")
    base = os.path.expanduser(base) if base else clean_home(".local", "share")
    if not os.path.isdir(base) or os.path.islink(base):
        return []
    found = []
    for tool in clean_scan(base, "cli-releases", errors):
        releases = os.path.join(tool.path, "releases")
        if not reap_protected(tool.name) and clean_directory(tool, "cli-releases", errors) and os.path.isdir(releases) \
                and not os.path.islink(releases):
            found.append((tool.name, reap_canon(releases)))
    return sorted(found)


def clean_release_versions(releases: str) -> list[tuple[tuple, str]]:
    """The semantic-version release folders, newest first. Other names (a `current` link, `tmp`) are never candidates."""
    found = []
    with os.scandir(releases) as scan:
        for entry in scan:
            key = clean_semver(entry.name)
            if key is not None and entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                found.append((key, entry.name))
    return sorted(found, reverse=True)


def clean_release_self_managed(releases: str, versions: list[str]) -> str | None:
    """`self-managed:<marker>` when the tool prunes its own releases, `self-managed-unproved:<why>` when that cannot be told, else
    None; either reason keeps every version. A tool that writes `.retired-at` (a release stopped being pinned) or `.ran-at` (a
    session first ran it) into a version folder decides itself when an old release may go: its sessions load a release by path,
    so no process table, link or settings file proves which one is still in use. Bounded: no listing of its own, at most
    CLEAN_RELEASES_MARKER_VERSIONS version folders and one lstat per marker each; a folder whose marker cannot be looked up
    (no search permission) proves nothing."""
    if len(versions) > CLEAN_RELEASES_MARKER_VERSIONS:
        return f"self-managed-unproved:more-than-{CLEAN_RELEASES_MARKER_VERSIONS}-versions"
    found, unproved = set(), None
    for version in versions:
        for marker in CLEAN_RELEASES_SELF_MANAGED:
            try:
                os.lstat(os.path.join(releases, version, marker))
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                unproved = unproved or "self-managed-unproved:unreadable:" + clean_tilde(os.path.join(releases, version))[:120]
                continue
            found.add(marker)
            if marker == CLEAN_RELEASES_SELF_MANAGED[0]:   # nothing outranks it: stop looking
                return "self-managed:" + marker
    marker = next((m for m in CLEAN_RELEASES_SELF_MANAGED if m in found), None)
    return "self-managed:" + marker if marker else unproved


def clean_release_refs(tool: str, releases: str, versions: list[str]) -> dict:
    """{version: where it is referenced} for the versions something other than a process still points at: a link (the tool's own
    `current`, a command in a bin folder, a Homebrew Cellar link) that resolves into the release, or a settings file or wrapper
    script that names `<tool>/releases/<version>`. Looked at: the tool's own folder, its settings folders in the home folder (`.<name>` and
    `.config/<name>` for the tool's name and for each name after one of its hyphens: `acme-cli` also reads `.cli`), two levels
    deep, settings-like names only; the bin folders (`.local/bin`, Homebrew's); and each Homebrew Cellar keg's top, `bin` and
    `libexec`. A file that cannot be read, or more than CLEAN_REF_FILES entries, proves nothing: ReapRefused, and every version stays."""
    names = sorted(versions, key=len, reverse=True)
    if not names:
        return {}
    named = re.compile(re.escape(tool) + r"/releases/(" + "|".join(map(re.escape, names)) + r")(?=$|[/\s\"'`;:,)\]}<>|&\\])")
    used, budget = {}, [CLEAN_REF_FILES]
    cellar_budget = [CLEAN_REF_CELLAR]
    def note(version: str, source: str) -> None:
        used.setdefault(version, clean_tilde(source))
    def link(path: str) -> None:
        target = os.path.realpath(path)
        if target != releases and reap_inside(target, releases):
            note(os.path.relpath(target, releases).split(os.sep)[0], path)
    def read(path: str, info) -> None:
        if info.st_size > CLEAN_REF_FILE_BYTES or info.st_uid not in (os.getuid(), 0):
            return
        try:
            with open(path, "rb") as handle:
                text = handle.read(CLEAN_REF_FILE_BYTES).decode("utf-8", "replace")
        except PermissionError:
            raise ReapRefused("references-unproved:unreadable:" + clean_tilde(path)[:120])
        for match in named.finditer(text):
            note(match[1], path)
    def visit(folder: str, depth: int, suffixes, read_files: bool = True, spend=None) -> None:
        spend = spend or budget
        try:
            entries = list(os.scandir(folder))
        except FileNotFoundError:
            return
        except PermissionError:
            raise ReapRefused("references-unproved:unreadable:" + clean_tilde(folder)[:120])
        for entry in entries:
            spend[0] -= 1
            if spend[0] < 0:
                raise ReapRefused(f"references-unproved:more-than-{CLEAN_REF_FILES if spend is budget else CLEAN_REF_CELLAR}-entries")
            if reap_protected(entry.name) or entry.name.endswith((".bak", ".orig")) or ".before-" in entry.name:
                continue   # secrets are never opened; backups name what was, not what is
            try:
                if entry.is_symlink():
                    link(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    if read_files and (suffixes is None or entry.name.endswith(suffixes)):
                        read(entry.path, entry.stat(follow_symlinks=False))
                elif entry.is_dir(follow_symlinks=False) and depth > 0 and entry.name.lower() not in CLEAN_REF_SKIP:
                    visit(entry.path, depth - 1, suffixes, read_files, spend)
            except FileNotFoundError:
                continue
    visit(os.path.dirname(releases), 0, None)
    homes = {tool, *("-".join(tool.split("-")[i:]) for i in range(1, tool.count("-") + 1))}
    for name in sorted(h for h in homes if h and h.lower() not in CLEAN_REF_NEVER_HOMES):
        for folder in (clean_home("." + name), clean_home(".config", name)):
            if os.path.isdir(folder) and not os.path.islink(folder):
                visit(folder, 2, CLEAN_REF_SUFFIXES)
    for folder in (clean_home(".local", "bin"), *(os.path.join(p, "bin") for p in CLEAN_BREW_PREFIXES)):
        visit(folder, 0, None)
    for prefix in CLEAN_BREW_PREFIXES:
        cellar = os.path.join(prefix, "Cellar")
        if not os.path.isdir(cellar):
            continue
        for formula in os.scandir(cellar):
            if not formula.is_dir(follow_symlinks=False):
                continue
            for keg in os.scandir(formula.path):
                if keg.is_dir(follow_symlinks=False):
                    visit(keg.path, 0, None, read_files=False, spend=cellar_budget)
                    visit(os.path.join(keg.path, "bin"), 0, None, spend=cellar_budget)
                    visit(os.path.join(keg.path, "libexec"), 0, None, read_files=False, spend=cellar_budget)
    return used


def clean_cli_release_gates(entry: dict, table: dict | None) -> None:
    """Fresh at removal: still past the newest `keep`, the tool still does not prune its own releases, referenced by nothing, an
    hour old, held by no process. The last look reads the markers before and again after every other proof, so a marker written
    after the plan, or while the holders were probed, keeps every version."""
    path, root, version = entry["path"], entry["root"], entry["version"]
    if os.path.islink(path) or reap_canon(path) != path or os.path.dirname(path) != root:
        raise ReapRefused("outside-root")
    keep = entry["keepNewest"]
    if not keep:
        raise ReapRefused("off:cliReleasesKeep=0")
    names, listed = None, None
    if table is None:   # the plan ranked, looked for markers and searched once per tool; the last look does all three again
        listed = os.stat(root).st_mtime_ns
        names = [name for _, name in clean_release_versions(root)]
        if version in names[:keep] or version not in names:
            raise ReapRefused(f"newest-{keep}")
        self_managed = clean_release_self_managed(root, names)
        if self_managed:
            raise ReapRefused(self_managed)
        refs = clean_release_refs(entry["tool"], root, names)
        if version in refs:
            raise ReapRefused("referenced-by:" + refs[version])
    info = os.lstat(path)
    if info.st_uid != os.getuid():
        raise ReapRefused("not-owned-by-user")
    if max(info.st_mtime, reap_scratch_changed(info)) > now() - CLEAN_RELEASES_QUIET_HOURS * 3600:
        raise ReapRefused(f"recent:less-than-{CLEAN_RELEASES_QUIET_HOURS}h")
    clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
    reap_holders(path, path, table)
    if names is not None:   # a release added meanwhile changes the folder: list again, then look for markers once more
        if os.stat(root).st_mtime_ns != listed:
            names = [name for _, name in clean_release_versions(root)]
        self_managed = clean_release_self_managed(root, names)
        if self_managed:
            raise ReapRefused(self_managed)


def clean_cli_release_entries(errors: list, keep: int, add) -> None:
    for tool, releases in clean_release_homes(errors):
        if not keep:
            continue
        try:
            versions = clean_release_versions(releases)
        except OSError as error:
            errors.append({"clean": "cli-releases", "path": clean_tilde(releases), "error": clean_os_refusal(error)})
            continue
        self_managed = clean_release_self_managed(releases, [name for _, name in versions])
        if self_managed:   # the tool prunes its own releases (or that cannot be told): every version stays, and the plan says so
            for _, name in versions:
                add("cli-releases", os.path.join(releases, name), releases, tool=tool, version=name, keepNewest=keep, keep=self_managed)
            continue
        if len(versions) <= keep:
            continue
        try:
            refs, unproved = clean_release_refs(tool, releases, [name for _, name in versions]), None
        except (ReapRefused, OSError) as error:
            refs, unproved = {}, str(error) if isinstance(error, ReapRefused) else "references-unproved:" + clean_os_refusal(error)
        newest = [name for _, name in versions[:keep]]
        for _, name in versions[keep:]:
            extra = {"tool": tool, "version": name, "keepNewest": keep, "newest": newest}
            if unproved:
                extra["keep"] = unproved
            elif name in refs:
                extra["keep"] = "referenced-by:" + refs[name]
            add("cli-releases", os.path.join(releases, name), releases, **extra)


CLEAN_COORD_FALLBACK_LIMIT = 20


def clean_coord_batch(list_command: list | None, fresh: bool) -> dict | None:
    """Batch-fetch coordinator job statuses in one subprocess call (`coordinatorJobListCommand`), returning
    `{job_id: (status, active_epoch)}` or None when unconfigured/failed. Avoids N+1 per-job spawns across thousands of dirs."""
    if not list_command:
        return None
    key = ("coord-batch", tuple(list_command))
    if not fresh:
        known = clean_memo_get(key)
        if known is not None:
            return known if known else None
    argv = [os.path.expanduser(part) if not index else part for index, part in enumerate(list_command)]
    program = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
    parsed: dict = {}
    if program:
        code, out = clean_run([program, *argv[1:]], CLEAN_COORD_STATUS_SECONDS * 3)
        try:
            data = json.loads(out) if code == 0 else None
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            for record in data["jobs"]:
                if isinstance(record, dict) and isinstance(record.get("id"), str) and isinstance(record.get("status"), str):
                    stamps = [reap_note_epoch(v) for f, v in record.items() if f.endswith(("_at", "At")) and isinstance(v, str)]
                    stamps = [s for s in stamps if s]
                    parsed[record["id"].upper()] = (record["status"], max(stamps) if stamps else None)
        elif isinstance(data, dict):
            for k, val in data.items():
                if not isinstance(k, str):
                    continue
                if isinstance(val, str):
                    parsed[k.upper()] = (val, None)
                elif isinstance(val, dict) and isinstance(val.get("status"), str):
                    stamps = [reap_note_epoch(v) for f, v in val.items() if f.endswith(("_at", "At")) and isinstance(v, str)]
                    stamps = [s for s in stamps if s]
                    parsed[k.upper()] = (val["status"], max(stamps) if stamps else None)
    if not fresh:
        clean_memo_put(key, parsed)
    return parsed or None


def clean_coord_status(command: list, job: str, fresh: bool, list_command: list | None = None) -> tuple[str | None, float | None, str | None]:
    """(status, newest activity time, why unknown) of one coordinator job. Uses `list_command` in one batch call during
    planning when configured, falling back to `<command> <job>` only for misses (bounded per pass) and for fresh pre-removal
    verification. Anything but a clean answer is unknown, and keeps."""
    key = ("coord-status", job)
    known = None if fresh else clean_memo_get(key)
    if known is not None:
        return tuple(known)
    if list_command and not fresh:
        batch = clean_coord_batch(list_command, False)
        if batch is None:
            # Fail closed when the configured batch list failed or timed out: never fall through to an
            # unbounded N+1 storm of per-job `job-get` calls that stalls ticks for an hour.
            found = (None, None, "job-status-unknown:batch-unavailable")
            clean_memo_put(key, list(found))
            return found
        hit = batch.get(job.upper())
        if hit is not None:
            found = (hit[0], hit[1], None)
            clean_memo_put(key, list(found))
            return found
        misses = clean_memo_get(("coord-batch-misses",)) or 0
        if misses >= CLEAN_COORD_FALLBACK_LIMIT:
            found = (None, None, "job-status-unknown:not-in-list")
            clean_memo_put(key, list(found))
            return found
        clean_memo_put(("coord-batch-misses",), misses + 1)
    argv = [os.path.expanduser(part) if not index else part for index, part in enumerate(command)] + [job]
    program = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0])
    found: tuple = (None, None, "job-status-unknown:command-missing")
    if program:
        code, out = clean_run([program, *argv[1:]], CLEAN_COORD_STATUS_SECONDS)
        try:
            data = json.loads(out) if code == 0 else None
        except ValueError:
            data = None
        record = data.get("job") if isinstance(data, dict) and isinstance(data.get("job"), dict) else data
        status = record.get("status") if isinstance(record, dict) else None
        if code != 0 or not isinstance(status, str) or (isinstance(record.get("id"), str) and record["id"] != job):
            found = (None, None, f"job-status-unknown:exit-{code}")
        else:
            stamps = [reap_note_epoch(value) for field, value in record.items() if field.endswith(("_at", "At")) and isinstance(value, str)]
            stamps = [s for s in stamps if s]
            found = (status, max(stamps) if stamps else None, None)
    if not fresh:
        clean_memo_put(key, list(found))
    return found


def clean_coord_repo(path: str, job_dir: str) -> tuple[str | None, bool]:
    """The repository or worktree enclosing `path` inside its job folder, and whether its git link is broken (a `.git` file naming a
    git dir that is gone, or a `.git` folder without HEAD)."""
    current = os.path.dirname(path)
    while reap_inside(current, job_dir):
        dot_git = os.path.join(current, ".git")
        if os.path.lexists(dot_git):
            if os.path.islink(dot_git):
                return current, True
            if os.path.isfile(dot_git):
                gitdir = clean_pointer_target(dot_git)
                return current, not (gitdir and os.path.isfile(os.path.join(gitdir, "HEAD")))
            return current, not os.path.isfile(os.path.join(dot_git, "HEAD"))
        if current == job_dir:
            break
        current = os.path.dirname(current)
    return None, False


def clean_coord_regenerable(path: str) -> str | None:
    """Why `path` is not plainly regenerable build output of its name, or None: a Rust target Cargo wrote, a `node_modules` /
    `dist` / `.cloudflare` beside its project's manifest, and a `dist` holding no release artifact."""
    name, parent = os.path.basename(path), os.path.dirname(path)
    if name == "target" or name.endswith("-target"):
        if not clean_tagged_cargo_target(path):
            return "not-a-cargo-target"
        return "release-artifact:cargo-target" if reap_target_release_bearing(path) else None
    if not any(os.path.isfile(os.path.join(parent, m)) for m in CLEAN_COORD_MANIFESTS.get(name, ())):
        return "no-manifest-beside"
    if name == "dist":
        found = clean_release_like(path)
        if found:
            return "release-artifact:" + found
    return None


def clean_coord_gates(entry: dict, table: dict | None) -> None:
    path, job_dir, job = entry["path"], entry["root"], entry["job"]
    if reap_canon(path) != path or path == job_dir or not reap_inside(path, job_dir):
        raise ReapRefused("outside-root")
    rel = os.path.relpath(path, job_dir).split(os.sep)
    if any(part.lower() in CLEAN_COORD_NEVER or reap_protected(part) for part in rel):
        raise ReapRefused("protected-ancestor")
    if clean_regen_shipped(path, job_dir):
        raise ReapRefused("vendored-path")
    why = clean_coord_regenerable(path)
    if why:
        raise ReapRefused(why)
    status, active, unknown = clean_coord_status(entry["command"], job, table is None, entry.get("listCommand"))
    if unknown:
        raise ReapRefused(unknown)
    if status in CLEAN_COORD_IDLE:
        if active and active > now() - CLEAN_COORD_IDLE_HOURS * 3600:
            raise ReapRefused(f"job-{status}:active-within-{CLEAN_COORD_IDLE_HOURS}h")
        quiet = CLEAN_COORD_IDLE_HOURS
    elif status in CLEAN_COORD_FINISHED:
        quiet = CLEAN_COORD_QUIET_HOURS
    elif status == "interrupted":
        expiry = reap_policy_days("interruptedExpiryDays", INTERRUPTED_EXPIRY_DAYS)
        if not expiry or not active or active > now() - expiry * 86400:
            raise ReapRefused("job-live:interrupted")
        quiet = CLEAN_COORD_IDLE_HOURS
    else:
        raise ReapRefused("job-live:" + status[:40])
    repo, broken = clean_coord_repo(path, job_dir)
    if broken:
        raise ReapRefused("git-error:broken-worktree")
    if repo:   # in a worktree: only output git ignores and tracks nothing of
        clean_once(("coord-git", path), lambda: reap_git_proof(repo, path, CLEAN_IGNORED_PROOF), table is None)
    if status in CLEAN_COORD_IDLE or status == "interrupted":   # untouched: the project around the output (its files and git state), then the output itself
        if repo and not broken:
            idle = clean_repo_idle_hours(repo, table is None)
            if idle < quiet:
                raise ReapRefused(f"recent:{idle:.0f}h-of-{quiet}h")
        elif os.lstat(os.path.dirname(path)).st_mtime > now() - quiet * 3600:
            raise ReapRefused(f"recent:less-than-{quiet}h")
    clean_stale_tree(path, quiet, fresh=table is None)
    clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
    reap_holders(repo or os.path.dirname(path), repo or os.path.dirname(path), table)


def clean_coord_entries(errors: list, settings: dict, add) -> None:
    """Build output inside coordinator job folders (`<root>/J-NNNN/...`): Rust `target` and `*-target`, `node_modules`, `dist` and
    `.cloudflare`, at most CLEAN_COORD_DEPTH levels down, never inside notes, reports, evidence or handoffs, never below a match."""
    count = 0
    for configured_root in settings["coordinatorRoots"]:
        root = clean_expand(configured_root)
        if not clean_local_root(root):
            continue
        root = reap_canon(root)
        jobs = [e for e in clean_scan(root, "coordinator-outputs", errors) if CLEAN_JOB_FOLDER.fullmatch(e.name)
                and clean_directory(e, "coordinator-outputs", errors)]
        for job in sorted(jobs, key=lambda e: e.name):
            stack = [(job.path, 0)]
            while stack:
                folder, depth = stack.pop()
                if not clean_local_root(folder) or clean_swift_parent(os.path.basename(folder)):
                    continue
                # A job's own folder that cannot be listed is an error; a folder inside it that its job made unreadable (private
                # material) is simply not entered: nothing in it becomes a candidate.
                entries = clean_scan(folder, "coordinator-outputs", errors if not depth else [])
                count += len(entries)
                if count > CLEAN_COORD_ENTRIES:
                    errors.append({"clean": "coordinator-outputs", "error": f"discovery-incomplete: more than {CLEAN_COORD_ENTRIES} entries"})
                    return
                for entry in entries:
                    if reap_protected(entry.name) or entry.name.lower() in CLEAN_COORD_NEVER or clean_shipped_part(entry.name) or entry.is_symlink() \
                            or not clean_directory(entry, "coordinator-outputs", errors):
                        continue
                    if CLEAN_COORD_OUTPUT.match(entry.name):
                        list_cmd = list(settings["coordinatorJobListCommand"]) if settings.get("coordinatorJobListCommand") else None
                        add("coordinator-outputs", entry.path, job.path, job=job.name, command=list(settings["coordinatorJobCommand"]),
                            listCommand=list_cmd)
                    elif depth < CLEAN_COORD_DEPTH and entry.name not in CLEAN_JOB_OUTPUT_SKIP:
                        stack.append((entry.path, depth + 1))


def clean_release_merged(repo: str) -> None:
    """The release worktree's HEAD is on the remote's main branch (origin/main, else origin/master)."""
    with reap_git_session(repo):
        for branch in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
            code, _ = reap_git(repo, "rev-parse", "--verify", "-q", branch)
            if code == 0:
                code, _ = reap_git(repo, "merge-base", "--is-ancestor", "HEAD", branch)
                if code == 0:
                    return
                raise ReapRefused("release-head-not-merged" if code == 1 else f"git-error:merge-base:{code}")
    raise ReapRefused("release-head-unproved:no-origin-main")


def clean_release_scratch_gates(entry: dict, table: dict | None) -> None:
    path, root = entry["path"], entry["root"]
    if reap_canon(path) != path or path == root or not reap_inside(path, root):
        raise ReapRefused("outside-root")
    info = os.lstat(root)
    if info.st_uid != os.getuid():
        raise ReapRefused("not-owned-by-user")
    part = entry["part"]
    if part == "target":
        if not clean_tagged_cargo_target(path):
            raise ReapRefused("not-a-cargo-target")
        clean_once(("release-merged", entry["repo"]), lambda: clean_release_merged(entry["repo"]), table is None)
        clean_once(("release-git", path), lambda: reap_git_proof(entry["repo"], path, CLEAN_IGNORED_PROOF), table is None)
    elif part == "out" and table is None:
        newest = clean_release_outs(entry["scratchRoots"])[:CLEAN_RELEASE_OUTS_KEEP]
        if path in [p for _, p in newest]:
            raise ReapRefused(f"newest-{CLEAN_RELEASE_OUTS_KEEP}-staged-outputs")
    clean_stale_tree(path, CLEAN_RELEASE_QUIET_HOURS, fresh=table is None)
    clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
    reap_holders(root, root, table)   # nothing uses the release folder: a build, a packaging step, a shell in it


def clean_release_folders(roots: list) -> list[str]:
    found = []
    for configured_root in roots:
        base = clean_expand(configured_root)
        if not os.path.isdir(base) or os.path.islink(base):
            continue
        try:
            found.extend(e.path for e in os.scandir(reap_canon(base)) if CLEAN_RELEASE_SCRATCH.match(e.name)
                         and e.is_dir(follow_symlinks=False) and not e.is_symlink())
        except OSError:
            continue
    return sorted(set(found))


def clean_release_outs(roots: list) -> list[tuple[float, str]]:
    """Every staged output folder (`out`, `out-2`, `out.x` ...; real folders, never links) directly in a release folder, newest first by
    the later of its own and its entries' change times."""
    outs = []
    for folder in clean_release_folders(roots):
        try:
            children = [e for e in os.scandir(folder) if CLEAN_RELEASE_OUT.match(e.name) and e.is_dir(follow_symlinks=False) and not e.is_symlink()]
        except OSError:
            continue
        for child in children:
            try:
                stamps = [child.stat(follow_symlinks=False).st_mtime] + [e.stat(follow_symlinks=False).st_mtime for e in os.scandir(child.path)]
            except OSError:
                stamps = [now()]   # unreadable: counted as new, so it is never what makes room for another
            outs.append((max(stamps), child.path))
    return sorted(outs, reverse=True)


def clean_release_scratch_entries(errors: list, settings: dict, add) -> None:
    """In each release folder (`rel-*` in the release scratch roots): the `src-tauri/target` of a release worktree, `unz` folders,
    and staged `out*` folders but the newest CLEAN_RELEASE_OUTS_KEEP across all release folders."""
    roots = list(settings["releaseScratchRoots"])
    for folder in clean_release_folders(roots):
        for child in clean_scan(folder, "release-scratch", errors):
            if reap_protected(child.name) or child.is_symlink() or not clean_directory(child, "release-scratch", errors):
                continue
            target = os.path.join(child.path, "src-tauri", "target")
            if os.path.lexists(os.path.join(child.path, ".git")) and os.path.isdir(target) and not os.path.islink(target) \
                    and not os.path.islink(os.path.dirname(target)):
                add("release-scratch", target, folder, part="target", repo=child.path)
            elif CLEAN_RELEASE_UNZ.match(child.name):
                add("release-scratch", child.path, folder, part="unz")
    for position, (_, path) in enumerate(clean_release_outs(roots)):
        extra = {"keep": f"newest-{CLEAN_RELEASE_OUTS_KEEP}-staged-outputs"} if position < CLEAN_RELEASE_OUTS_KEEP else {}
        add("release-scratch", path, os.path.dirname(path), part="out", scratchRoots=roots, **extra)


def clean_temp_build_gates(entry: dict, table: dict | None) -> None:
    path = entry["path"]
    if os.lstat(path).st_uid != os.getuid():
        raise ReapRefused("not-owned-by-user")
    clean_once(("folder", path), lambda: clean_folder_gates(path), table is None)
    clean_stale_tree(path, entry.get("idleHours", CLEAN_TEMP_BUILD_HOURS), fresh=table is None)
    reap_holders(path, path, table)


def clean_temp_build_entries(errors: list, add) -> None:
    """Node's compile cache (each version folder), `*-publish-check.*` and `oss-leaks-*` folders in the shared and per-user temp
    folders: idle CLEAN_TEMP_BUILD_HOURS and held by no process."""
    seen = set()
    for root, _ in clean_temp_roots():
        for child in clean_scan(root, "temp-build-caches", errors):
            # The temp root also contains macOS-owned directories that deny even lstat.
            # Only these names belong to this rule. Errors on them still fail discovery.
            if CLEAN_TEMP_SYSTEM.match(child.name) or (child.name != "node-compile-cache" and not CLEAN_TEMP_BUILD.match(child.name)):
                continue
            if child.path in seen or reap_protected(child.name) or not clean_directory(child, "temp-build-caches", errors):
                continue
            seen.add(child.path)
            try:
                if child.stat(follow_symlinks=False).st_uid != os.getuid():
                    continue
            except OSError as error:
                clean_look_failed(errors, "temp-build-caches", child.path, error)
                continue
            if child.name == "node-compile-cache":
                for version in clean_scan(child.path, "temp-build-caches", errors, listed=True):
                    if not reap_protected(version.name) and clean_directory(version, "temp-build-caches", errors):
                        add("temp-build-caches", version.path, child.path, idleHours=CLEAN_TEMP_BUILD_HOURS)
            elif CLEAN_TEMP_BUILD.match(child.name):
                add("temp-build-caches", child.path, root, idleHours=CLEAN_TEMP_BUILD_HOURS)


def clean_compile_cache_root(path: str) -> bool:
    """A version folder of Node's compile cache directly in one of the temp folders."""
    cache = os.path.dirname(path)
    return os.path.basename(cache) == "node-compile-cache" and os.path.dirname(cache) in {os.path.realpath(r) for r, _ in clean_temp_roots()}


def clean_compile_cache_batches(entries: list[dict], table: dict | None) -> list[dict]:
    """The old files of a compile cache in use. While any Node program runs the folder is never quiet as a whole: 2026-12-28 one had
    grown to 4.5 GB in two hours. Node writes each entry once, under its own name, and compiles again what it does not find, so each
    file waits CLEAN_TEMP_BUILD_HOURS by itself. Only a folder that passed every other check of its rule is looked into."""
    batches = []
    for entry in entries:
        if entry["name"] != "temp-build-caches" or not str(entry.get("keep") or "").startswith(("recent:", "in-use:")) \
                or not clean_compile_cache_root(entry["path"]):
            continue
        root, hours = entry["path"], entry["idleHours"]
        cutoff, files = now() - hours * 3600, []
        held, cmds = clean_temp_files_held(table or {}, [root])
        cmds = [cmd for cmd in cmds if "node-compile-cache" in cmd]
        try:
            with os.scandir(root) as scan:
                for child in scan:
                    clean_budget_check()
                    try:
                        info = child.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1 and reap_scratch_changed(info) <= cutoff
                            and (info.st_dev, info.st_ino) not in held and not clean_temp_file_cmd_match(root, child.name, cmds)):
                        files.append((child.name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_blocks * 512))
        except OSError:
            continue   # the folder's own entry says why it stays
        if files:
            batches.append({"name": "temp-build-caches", "kind": "temp-file-batch", "path": root, "root": root, "paths": [], "tier": "safe",
                            "idleHours": hours, "files": files, "fileCount": len(files), "bytes": sum(f[6] for f in files), "sizeComplete": True})
    return batches


def clean_reclaim_gates(entry: dict, table: dict | None) -> None:
    kind = entry["name"]
    if kind == "cli-releases":
        return clean_cli_release_gates(entry, table)
    if kind == "coordinator-outputs":
        return clean_coord_gates(entry, table)
    if kind == "release-scratch":
        return clean_release_scratch_gates(entry, table)
    if kind == "overflow-retention":
        os.lstat(entry["path"])   # gone since an earlier rung: "missing", not that rung's verdict
        # No rung changes these rules, and the volume is a slow external one: 455 s of a pass went into asking again for every rung.
        return clean_once(("overflow", entry["path"], entry.get("regen")), lambda: clean_overflow_gates(entry, table), table is None)
    return clean_temp_build_gates(entry, table)


# ---- regenerable output and retention on the overflow volume (0.22.0) ------------------------------------------------------------------
# Output a build recreates (node_modules, .next, .open-next, .astro, .turbo, __pycache__, and a Cargo target's debug, incremental and
# release/{deps,build}) is never worth moving to the overflow volume: `offload` removes it first through the guarded removal below, and
# the clean pass sweeps whatever reached the overflow anyway. Folders of jobs finished more than archiveExpiryDays ago are deleted there:
# the overflow volume is not exempt from retention.
CLEAN_REGEN_NAMES = frozenset({"node_modules", ".next", ".open-next", ".astro", ".turbo", "__pycache__"})
CLEAN_REGEN_MANIFESTS = {"node_modules": ("package.json",), ".next": ("package.json",), ".astro": ("package.json",), ".turbo": ("package.json",),
                         ".open-next": ("package.json", "wrangler.toml", "wrangler.json", "wrangler.jsonc")}
CLEAN_REGEN_SECONDS = 60
CLEAN_REGEN_ENTRIES = 1_000_000


def clean_regen_cargo(target: str) -> list[str]:
    """The removable parts of a Cargo target: every `debug`, every `incremental`, and `release/deps` and `release/build`; the release
    bundles beside them stay. Empty for a folder Cargo did not write."""
    if not clean_tagged_cargo_target(target):
        return []
    found = []
    def real(path):
        return os.path.isdir(path) and not os.path.islink(path)
    def profile(path):
        name = os.path.basename(path)
        if name == "debug":
            return [path] if real(path) else []
        wanted = ("incremental", "deps", "build") if name == "release" else ("incremental",)
        return [os.path.join(path, w) for w in wanted if real(os.path.join(path, w))]
    try:
        with os.scandir(target) as top:
            children = [e for e in top if e.is_dir(follow_symlinks=False) and not reap_protected(e.name) and not reap_is_git(e.name)]
        for child in children:
            if child.name in ("debug", "release") or os.path.lexists(os.path.join(child.path, ".fingerprint")):
                found += profile(child.path)
                continue
            with os.scandir(child.path) as inner:   # <target>/<triple>/<profile>
                for entry in inner:
                    if entry.is_dir(follow_symlinks=False) and not reap_protected(entry.name) and not reap_is_git(entry.name) \
                            and (entry.name in ("debug", "release") or os.path.lexists(os.path.join(entry.path, ".fingerprint"))):
                        found += profile(entry.path)
    except OSError:
        return []
    return found


def clean_shipped_part(name: str) -> bool:
    folded = reap_fold(name)
    return folded.endswith(REAP_BUNDLE_SUFFIXES) or folded == "contents" or folded in REAP_VENDORED_NAMES


def clean_regen_shipped(path: str, root: str | None = None) -> str | None:
    """The path component that makes this a shipped copy rather than build output: a macOS bundle (`.app`, `.framework`, …), its
    `Contents` folder, or a vendored tree. Everything below one of those is shipped, not built here (core's REAP_BUNDLE_SUFFIXES rule),
    so a `node_modules` or `__pycache__` inside it is never swept. Only the components BELOW `root` (the folder being swept) decide:
    the same rule as the derived sweep (core's reap_derived_placement reads the parts below the item's root), so a folder that merely
    sits under an ancestor named like a bundle or a vendored tree is judged by its own path, not by where the volume happens to be."""
    parts = Path(path).parts[:-1]   # the candidate's own name is never the evidence: it is the folder that would be swept
    if root is not None:
        try:
            parts = Path(path).relative_to(root).parts[:-1]
        except ValueError:   # outside the root being swept there is no narrower path to read than the absolute one
            pass
    for part in parts:
        if clean_shipped_part(part):
            return reap_fold(part)
    return None


def clean_regen_walk(top: str, errors: list, start: tuple = ()) -> tuple[list[tuple[str, str]], tuple | None]:
    """(path, kind) of every regenerable folder below `top`, names only, never entering one, a repository's .git, a protected name, a
    vendored copy, a shipped bundle's Contents tree or a link; and where the walk stopped, None when it reached the end. Folders are visited
    in name order, so a walk that starts at `start` (the parts below `top` where an earlier one stopped) skips exactly what that one visited.
    Bounded by entries and time, but it always reads one folder further than the last one: the folders above `start`, read again on the way
    there, do not count, or one with more entries than the bound would stop every walk at the same place."""
    found, count, further, deadline = [], 0, False, time.monotonic() + CLEAN_REGEN_SECONDS
    stack = [((), top)]
    while stack:
        parts, folder = stack.pop()
        if len(parts) > REAP_MAX_DEPTH:
            continue
        above = len(parts) < len(start) and parts == start[:len(parts)]
        if further and (count > CLEAN_REGEN_ENTRIES or time.monotonic() > deadline):
            return found, parts
        entries = clean_scan(folder, "regenerable-output", errors)
        if not above:
            count, further = count + len(entries), True
        below = []
        for entry in sorted(entries, key=lambda e: e.name):
            name, at = entry.name, (*parts, entry.name)
            if at < start[:len(at)]:   # an earlier walk was here
                continue
            if reap_protected(name) or reap_is_git(name) or clean_shipped_part(name) \
                    or entry.is_symlink() or not clean_directory(entry, "regenerable-output", errors):
                continue
            if name == "target":
                found += [(path, "target") for path in clean_regen_cargo(entry.path)]
            elif name in CLEAN_REGEN_NAMES:
                found.append((entry.path, name))
            else:
                below.append((at, entry.path))
        stack.extend(reversed(below))
    return found, None


def clean_regen_find(top: str, errors: list) -> list[tuple[str, str]]:
    """clean_regen_walk from the start; a bound hit is named in `errors` and what was found stays."""
    found, stopped = clean_regen_walk(top, errors)
    if stopped is not None:
        errors.append({"clean": "regenerable-output", "error": f"discovery-incomplete: {clean_tilde(top)}"})
    return found


CLEAN_REGEN_CURSOR = "clean:overflow-next-v1"   # where the last walk of the overflow volume stopped: a hint for where to look, never a permission


def clean_overflow_find(overflow: str, errors: list, save: bool) -> list[tuple[str, str]]:
    """The regenerable folders on the overflow volume, one bounded walk per pass (every rung judges the same list). A walk that runs out
    goes on from there in the next pass. 2026-12-22: each walk began at the top and stopped after the same 60 seconds, so whatever sorted
    later was never looked at, and one pass repeated that walk for every rung. Every folder found still passes all of its own gates."""
    known = clean_memo_get("overflow-found")
    if known is not None:
        return known
    start: tuple = ()
    try:
        with db() as conn:
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_REGEN_CURSOR,))
        hint = json.loads(stored["value"]) if stored else None
        if isinstance(hint, dict) and hint.get("top") == overflow and isinstance(hint.get("at"), list) \
                and len(hint["at"]) <= REAP_MAX_DEPTH + 1 and all(isinstance(part, str) for part in hint["at"]):
            start = tuple(hint["at"])
    except (ValueError, TypeError, RecursionError, sqlite3.Error, OSError, HostError):
        start = ()
    found, stopped = clean_regen_walk(overflow, errors, start)
    if stopped is not None and not save:   # a dry run keeps no place to go on from
        errors.append({"clean": "regenerable-output", "error": f"discovery-incomplete: {clean_tilde(overflow)}"})
    clean_memo_put("overflow-found", found)
    if save and (stopped is not None or start):
        try:
            with db() as conn:
                if stopped is None:
                    conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_REGEN_CURSOR,))
                else:
                    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                                 (CLEAN_REGEN_CURSOR, json.dumps({"top": overflow, "at": list(stopped)})))
        except (sqlite3.Error, OSError, HostError) as error:
            errors.append({"clean": "regenerable-output", "error": f"discovery-cursor-write: {error}"})
    return found


def clean_repo_above(path: str, stop: str) -> tuple[str | None, bool]:
    """The repository enclosing `path` below `stop` (the folder's whole ancestry, not only a job folder), and whether its `.git` file
    names a git dir that is gone."""
    current = os.path.dirname(path)
    while reap_inside(current, stop) and current != stop:
        dot_git = os.path.join(current, ".git")
        if os.path.lexists(dot_git):
            if os.path.isfile(dot_git) and not os.path.islink(dot_git):
                gitdir = clean_pointer_target(dot_git)
                return current, not (gitdir and os.path.isfile(os.path.join(gitdir, "HEAD")))
            return current, False
        current = os.path.dirname(current)
    return None, False


def clean_regen_gates(path: str, kind: str, table: dict | None, repo: str | None = None, root: str | None = None) -> None:
    """Why one regenerable folder stays, as ReapRefused: protected names and retention markers (clean_folder_gates), the manifest that
    makes a `node_modules` an install, no release artifact, git ignoring it and tracking none of it (a repository whose git dir is gone
    proves nothing and is skipped), no build tool running and no process holding it."""
    if reap_canon(path) != path:
        raise ReapRefused("not-canonical")
    if clean_regen_shipped(path, root):   # a shipped bundle or vendored tree holds copies nothing rebuilds, whatever its owner's state
        raise ReapRefused("vendored-path")
    clean_folder_gates(path)
    manifests = CLEAN_REGEN_MANIFESTS.get(kind)
    if manifests and not any(os.path.isfile(os.path.join(os.path.dirname(path), m)) for m in manifests):
        raise ReapRefused("no-manifest-beside")
    if kind == "target":
        found = clean_release_like(path)
        if found:
            raise ReapRefused("release-artifact:" + found)
        busy = sorted(set(CLEAN_RUST_BUSY) & clean_running_in(table))
        if busy:
            raise ReapRefused("in-use:" + ",".join(busy))
    if repo:
        reap_git_proof(repo, path, ("untracked",) if kind == "__pycache__" else CLEAN_IGNORED_PROOF)
    reap_holders(path, path, table)


def clean_overflow_home_side(path: str, overflow: str) -> tuple[str | None, bool]:
    """What stayed behind in home for a moved folder: the folders above its home path (a source inside a repository moves only its children,
    so the repository and any retention marker above it are still in home). A retention marker there keeps it; returns the repository
    there (if any) and whether its git dir is gone."""
    home = reap_canon(reap_home())
    original = os.path.join(home, os.path.relpath(path, overflow))
    current, repo, broken = original, None, False   # the home folder itself too: a keepFolder job root stays a real folder in home
    steps = os.path.relpath(original, home).split(os.sep)
    for index in range(len(steps)):   # a link in home holds nothing here: below it is the overflow copy, so the probe starts above the first link
        if os.path.islink(os.path.join(home, *steps[:index + 1])):
            link, mirror = os.path.join(home, *steps[:index + 1]), os.path.join(overflow, *steps[:index + 1])
            if os.path.realpath(link) != os.path.realpath(mirror):   # a link that points somewhere else says nothing about this item
                raise ReapRefused("home-link-not-overflow")
            current = os.path.join(home, *steps[:index])
            break
    while reap_inside(current, home) and current != home:
        if os.path.isdir(current) and not os.path.islink(current):
            retention = reap_cache_retention(current)
            if retention not in ("unmarked", REAP_DISPOSABLE):
                raise ReapRefused("retention:" + retention)
            if repo is None and os.path.lexists(os.path.join(current, ".git")):
                repo = current
                dot_git = os.path.join(current, ".git")
                if os.path.isfile(dot_git):
                    gitdir = clean_pointer_target(dot_git)
                    broken = not (gitdir and os.path.isfile(os.path.join(gitdir, "HEAD")))
        current = os.path.dirname(current)
    retention = reap_cache_retention(home)
    if retention not in ("unmarked", REAP_DISPOSABLE):
        raise ReapRefused("retention:" + retention)
    return repo, broken


def clean_overflow_gates(entry: dict, table: dict | None) -> None:
    path = entry["path"]
    overflow = reap_overflow_home()
    if not overflow or path == overflow or not reap_inside(path, overflow) or reap_canon(path) != path:
        raise ReapRefused("outside-overflow")
    home_repo, home_broken = clean_overflow_home_side(path, overflow)
    if home_repo:   # the repository that stayed in home cannot be asked about a folder that is not under it: keep what it may track
        raise ReapRefused("repository-in-home-above" + (":git-dir-gone" if home_broken else ""))
    if entry.get("regen"):
        for job in entry["jobs"]:   # a folder of a job that is not finished (it may be coming back) is never swept
            status, _, unknown = clean_coord_status(entry["command"], job, table is None, entry.get("listCommand"))
            if unknown:
                raise ReapRefused(unknown)
            if status not in CLEAN_COORD_FINISHED:
                raise ReapRefused("job-live:" + status[:40])
        repo, broken = clean_repo_above(path, overflow)
        if broken:
            raise ReapRefused("git-dir-gone:cannot-prove-untracked")
        clean_regen_gates(path, entry["regen"], table, repo, root=overflow)
        clean_marker_above(path)
        clean_stale_tree(path, CLEAN_COORD_QUIET_HOURS, fresh=table is None)
        return
    for job in entry["jobs"]:
        status, active, unknown = clean_coord_status(entry["command"], job, table is None, entry.get("listCommand"))
        if unknown:
            raise ReapRefused(unknown)
        if status not in CLEAN_COORD_FINISHED:
            raise ReapRefused("job-live:" + status[:40])
        if not active or active > now() - entry["days"] * 86400:
            raise ReapRefused(f"within-archiveExpiryDays:{entry['days']}")
    retention = reap_cache_retention(path)
    if retention not in ("unmarked", REAP_DISPOSABLE, "evidence"):
        raise ReapRefused("retention:" + retention)
    clean_marker_above(path)  # on the overflow volume: a plan says so too, not only the removal
    found = clean_release_like(path, levels=6)
    if found:
        raise ReapRefused("release-artifact:" + found)
    reap_protected_scan(path, expiring_evidence=True)   # a protected name or a preserving marker below keeps it
    clean_stale_tree(path, CLEAN_COORD_QUIET_HOURS, fresh=table is None)
    reap_holders(path, path, table)


def clean_overflow_entries(errors: list, settings: dict, add) -> None:
    """Candidates on the overflow volume: regenerable folders anywhere, and the folders of jobs finished more than archiveExpiryDays ago."""
    overflow = reap_overflow_home()
    if not overflow:
        return
    # Planning asks the job list once, like coordinator-outputs; only a miss and the fresh pre-removal check ask per job
    # (156 per-job status calls cost ~55 s of one pass on 2026-12-02).
    list_cmd = list(settings["coordinatorJobListCommand"]) if settings.get("coordinatorJobListCommand") else None
    for path, kind in clean_overflow_find(overflow, errors, save=not clean_memo_get("dry-run")):
        jobs = reap_job_ids(*Path(os.path.relpath(path, overflow)).parts)
        add("overflow-retention", path, os.path.dirname(path), regen=kind, idleHours=CLEAN_COORD_QUIET_HOURS, jobs=jobs,
            command=list(settings["coordinatorJobCommand"]), listCommand=list_cmd)
    days = reap_policy_days("archiveExpiryDays", 30)
    if days <= 0:
        return
    home = reap_canon(reap_home())
    for configured in [*settings["coordinatorRoots"], *settings["releaseScratchRoots"]]:
        base = clean_expand(configured)
        try:
            mirror = os.path.join(overflow, os.path.relpath(reap_canon(base), home))
        except ValueError:
            continue
        if os.path.islink(mirror) or not os.path.isdir(mirror):
            continue
        for child in clean_scan(mirror, "overflow-retention", errors):
            jobs = reap_job_ids(child.name)
            if jobs and not reap_protected(child.name) and clean_directory(child, "overflow-retention", errors):
                add("overflow-retention", child.path, mirror, job=jobs[0], jobs=jobs, days=days, command=list(settings["coordinatorJobCommand"]),
                    listCommand=list_cmd)


def clean_overflow_unlink(entry: dict) -> None:
    """The overflow folder is gone: its link in home dangles. Only a link that still names exactly the removed folder is removed, and
    only while no retention marker in home keeps it."""
    overflow, home = reap_overflow_home(), reap_canon(reap_home())
    if not overflow:
        return
    link = os.path.join(home, os.path.relpath(entry["path"], overflow))
    try:   # a keepFolder job: the real folder in home holds one link per moved child, all into the folder that was just removed
        real = os.path.isdir(link) and not os.path.islink(link)
        kept = reap_marker_keeps(link) if real else reap_marker_above(link)
        if kept:
            entry["linkKept"] = "retention:" + kept[0]
            return
        if real:
            for name in os.listdir(link):
                inner = os.path.join(link, name)
                if not os.path.islink(inner):
                    continue
                target = os.readlink(inner)
                if target.startswith(entry["path"] + os.sep) and not os.path.lexists(target):
                    os.unlink(inner)
                    reap_receipt({"phase": "link", "path": inner, "to": target, "outcome": "unlinked", "class": "clean-overflow-retention"})
            return
    except OSError:
        return
    try:
        if not stat.S_ISLNK(os.lstat(link).st_mode) or os.path.lexists(entry["path"]) or os.path.realpath(link) != entry["path"]:
            return
        os.unlink(link)
        reap_receipt({"phase": "link", "path": link, "to": entry["path"], "outcome": "unlinked", "class": "clean-overflow-retention"})
    except OSError:
        pass


def clean_total(entries, shared: ReapReport | None = None) -> int:
    """The bytes of these entries together; data they share by clones or hard links counts once."""
    return (shared or ReapReport()).total({clean_entry_key(e): e.get("bytes") or 0 for e in entries})


def clean_by_rule(entries: list[dict], names=(), shared: ReapReport | None = None) -> dict:
    """Per rule: what it would reclaim (candidates and their bytes) and what it keeps. Every rule in `names` is listed, with zeros
    when it found nothing."""
    groups: dict = {}
    out: dict = {name: {"candidates": 0, "candidateBytes": 0, "kept": 0, "keptBytes": 0} for name in names
                 if name not in (CLEAN_DEDUPE_NAME, CLEAN_COMPRESS_NAME, "finished-jobs")}
    for entry in entries:
        rule = out.setdefault(entry["name"], {"candidates": 0, "candidateBytes": 0, "kept": 0, "keptBytes": 0})
        rule["kept" if "keep" in entry else "candidates"] += 1
        groups.setdefault((entry["name"], "keptBytes" if "keep" in entry else "candidateBytes"), []).append(entry)
    for (name, field), found in groups.items():
        out[name][field] = clean_total(found, shared)
    return dict(sorted(out.items(), key=lambda item: (-item[1]["candidateBytes"], item[0])))


# ---- package caches over a size threshold ------------------------------------------------------------------------------------------

def clean_tool_prune_key(name: str) -> str:
    return CLEAN_TOOL_PRUNE_PREFIX + name


def clean_measure_paths(paths: list[str]) -> tuple[int, bool]:
    """Allocated bytes across existing cache paths, clones they share counted once; a path removed by the cleaner counts as 0."""
    total, complete, clones = 0, True, ReapClones()
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            size = reap_metadata_size(path, CLEAN_SIZE_SECONDS, clones=clones)
        except FileNotFoundError:
            continue
        except OSError:
            return total, False
        if not size["complete"] and not os.path.exists(path):
            continue
        total += size["bytes"] or 0
        complete = complete and bool(size["complete"])
    return total, complete


def clean_remember_tool_prune(entry: dict, before_bytes: int, after_bytes: int, reduced: int) -> None:
    """Remember when a tool-cache prune freed ~nothing so later passes skip it until the cache grows; clear on real reduction."""
    noop = after_bytes > 0 and (reduced == 0 or (reduced < CLEAN_TOOL_PRUNE_NOOP_BYTES and reduced * 100 < before_bytes))
    key = clean_tool_prune_key(entry["name"])
    try:
        with db() as conn:
            if noop:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps(
                    {"at": now(), "afterBytes": after_bytes, "command": entry.get("command")})))
            else:
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
    except (sqlite3.Error, OSError, HostError):
        pass


def clean_remember_unsized_prune(entry: dict) -> None:
    """Remember when a cache whose size could not be finished was pruned, so the next passes do not prune it again at once."""
    try:
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (clean_tool_prune_key(entry["name"]), json.dumps(
                {"at": now(), "unsized": True, "command": entry.get("command")})))
    except (sqlite3.Error, OSError, HostError):
        pass


def clean_apply_tool_prune_skips(entries: list[dict]) -> None:
    """Skip a tool-cache prune whose last pass freed ~nothing until the cache has grown by at least CLEAN_TOOL_PRUNE_GROWTH_BYTES, and one
    whose cache is too large to size for CLEAN_TOOL_UNSIZED_HOURS."""
    candidates = [e for e in entries if e.get("kind") == "tool-cache" and "keep" not in e and (e.get("paths") or e.get("sizePaths"))]
    if not candidates:
        return
    try:
        with db() as conn:
            stored = conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (CLEAN_TOOL_PRUNE_PREFIX + "%",)).fetchall()
    except (sqlite3.Error, OSError, HostError):
        return
    known = {}
    for key, value in stored:
        try:
            known[key] = json.loads(value)
        except ValueError:
            continue
    for entry in candidates:
        value = known.get(clean_tool_prune_key(entry["name"]))
        if not isinstance(value, dict) or value.get("command") != entry.get("command"):
            continue
        if not entry.get("sizeComplete", True):
            at = value.get("at")
            if value.get("unsized") and isinstance(at, (int, float)) and 0 <= now() - at < CLEAN_TOOL_UNSIZED_HOURS * 3600:
                entry["keep"] = f"pruned-within-{CLEAN_TOOL_UNSIZED_HOURS}h:size-unknown"
            continue
        last_after = value.get("afterBytes")
        if not isinstance(last_after, (int, float)) or isinstance(last_after, bool):
            continue
        size = entry.get("bytes") or 0
        if last_after - CLEAN_TOOL_PRUNE_NOOP_BYTES <= size < last_after + CLEAN_TOOL_PRUNE_GROWTH_BYTES:
            entry["keep"] = f"prune-freed-nothing-last-pass:{size >> 20}MB-since-{int(last_after) >> 20}MB"


def clean_tool_thresholds(entries: list[dict]) -> None:
    """A tool's cache under its `minBytes` is left alone this pass; one at or over `largeBytes` gets the tool's full cleaner
    (`uv cache clean`) instead of its routine one (`uv cache prune`). Sizes are the pass's own measurement."""
    for entry in entries:
        spec = entry.get("spec") or {}
        if entry.get("kind") != "tool-cache" or "keep" in entry or not entry.get("sizeComplete", True):
            continue
        size = entry.get("bytes") or 0
        if spec.get("minBytes") and size < spec["minBytes"]:
            entry["keep"] = f"below-threshold:{size >> 20}MB-of-{spec['minBytes'] >> 20}MB"
        elif spec.get("largeBytes") and spec.get("argvLarge") and size >= spec["largeBytes"]:
            entry["argv"], entry["command"] = list(spec["argvLarge"]), " ".join(spec["argvLarge"])


# ---- a VM disk that outgrew its data: a guided action --------------------------------------------------------------------------------
# A Colima/Lima VM's disk file only grows: images, volumes and build cache deleted inside the VM leave their blocks allocated in the file
# until the guest trims them. 2026-11-15: a 17 GB disk file held 0.7 GB of data; pruning inside the VM freed nothing on the Mac, the
# guest's `fstrim` of the data disk did. The clean pass reports such a disk with the steps; `clean --trim-vm` runs them, only for a VM
# that was stopped before (it is started, pruned, trimmed and stopped again), never for a running one.
CLEAN_VM_TRIM_MIN_BYTES = 2 << 30     # a disk file occupying at least this much is worth the steps
CLEAN_VM_STEP_SECONDS = 900


def clean_colima_home() -> str:
    base = os.environ.get("COLIMA_HOME")
    return os.path.expanduser(base) if base else clean_home(".colima")


def clean_vm_disks() -> list[dict]:
    """Every Colima profile's VM with the disk files it occupies (allocated blocks, not the sparse logical size) and whether it runs."""
    lima = os.path.join(clean_colima_home(), "_lima")
    found = []
    try:
        instances = [e for e in os.scandir(lima) if e.is_dir(follow_symlinks=False) and not e.name.startswith("_")
                     and (e.name == "colima" or e.name.startswith("colima-"))]
    except OSError:
        return found
    for instance in sorted(instances, key=lambda e: e.name):
        profile = "default" if instance.name == "colima" else instance.name[len("colima-"):]
        disks, allocated, logical = [], 0, 0
        for path in (os.path.join(instance.path, "disk"), os.path.join(instance.path, "diffdisk"),
                     os.path.join(lima, "_disks", instance.name, "datadisk")):
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                disks.append(path)
                allocated += info.st_blocks * 512
                logical += info.st_size
        if disks:
            found.append({"profile": profile, "instance": instance.path, "disks": disks, "bytes": allocated, "logicalBytes": logical,
                          "running": os.path.lexists(os.path.join(instance.path, "ha.pid"))})
    return found


def clean_vm_steps(profile: str) -> list[list[str]]:
    flag = [] if profile == "default" else ["--profile", profile]
    inside = ["colima", "ssh", *flag, "--"]
    return [["colima", "start", *flag], [*inside, "docker", "image", "prune", "-a", "-f"], [*inside, "docker", "volume", "prune", "-a", "-f"],
            [*inside, "docker", "builder", "prune", "-a", "-f"], [*inside, "sudo", "fstrim", "-v", "/mnt/lima-colima"], ["colima", "stop", *flag]]


def clean_vm_status(profile: str) -> str | None:
    """The VM's status as Colima reports it (`Stopped`, `Running` ...), or None when Colima cannot say."""
    code, out = clean_run(["colima", "list", "--json"], 30)
    if code != 0:
        return None
    for line in out.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("name") == profile and isinstance(record.get("status"), str):
            return record["status"]
    return None


def clean_vm_orphan_disks() -> list[dict]:
    """Colima `_disks/colima*` directories whose matching instance folder under `_lima/` no longer exists."""
    lima = os.path.join(clean_colima_home(), "_lima")
    disks_root = os.path.join(lima, "_disks")
    found = []
    if os.path.islink(lima) or os.path.islink(disks_root):
        return found
    try:
        entries = [e for e in os.scandir(disks_root) if e.is_dir(follow_symlinks=False)
                   and (e.name == "colima" or e.name.startswith("colima-"))]
    except OSError:
        return found
    for entry in sorted(entries, key=lambda e: e.name):
        if os.path.lexists(os.path.join(lima, entry.name)) or os.path.lexists(os.path.join(entry.path, "in_use_by")):
            continue
        allocated, logical, disk_paths = 0, 0, []
        try:
            with os.scandir(entry.path) as files:
                for f in files:
                    try:
                        info = f.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        disk_paths.append(f.path)
                        allocated += info.st_blocks * 512
                        logical += info.st_size
        except OSError:
            continue
        if disk_paths:
            profile = "default" if entry.name == "colima" else entry.name[len("colima-"):]
            found.append({"profile": profile, "path": entry.path, "disks": disk_paths, "bytes": allocated, "logicalBytes": logical})
    return found


def clean_vm_inventory() -> list[dict]:
    found = []
    for vm in clean_vm_disks():
        steps = [" ".join(step) for step in clean_vm_steps(vm["profile"])]
        found.append({"kind": "vm-disk", "name": "colima:" + vm["profile"], "path": vm["disks"][-1], "bytes": vm["bytes"],
                      "logicalBytes": vm["logicalBytes"], "sizeComplete": True, "running": vm["running"],
                      "trimSuggested": vm["bytes"] >= CLEAN_VM_TRIM_MIN_BYTES,
                      "guidedAction": {"run": "trimreaper clean --trim-vm", "steps": steps,
                                       "note": "only for a VM that is stopped: it is started, pruned (unused images, unused volumes "
                                               "and their data, build cache), trimmed (the step that returns the blocks to the Mac) and stopped"},
                      "note": "the disk file keeps blocks the VM freed until the guest trims them"})
    for orphan in clean_vm_orphan_disks():
        found.append({"kind": "vm-disk-orphan", "name": "colima:" + orphan["profile"], "path": orphan["path"], "bytes": orphan["bytes"],
                      "logicalBytes": orphan["logicalBytes"], "sizeComplete": True, "running": False, "orphaned": True,
                      "note": "orphaned Colima disk with no matching VM instance under _lima/; verify no profile needs it before removing"})
    return found


def clean_vm_trim(dry_run: bool) -> list[dict]:
    """`clean --trim-vm`: the guided steps, for each Colima VM whose disk occupies CLEAN_VM_TRIM_MIN_BYTES or more and that was stopped
    before. A VM that is running (or whose state Colima cannot give) is left alone. Once started, the VM is stopped again whatever
    a step returned. Each run writes a receipt with the steps' exit codes and the disk's size before and after."""
    results = []
    for vm in clean_vm_disks():
        out = {"name": "colima:" + vm["profile"], "bytesBefore": vm["bytes"], "steps": [" ".join(s) for s in clean_vm_steps(vm["profile"])]}
        results.append(out)
        if vm["bytes"] < CLEAN_VM_TRIM_MIN_BYTES:
            out["skipped"] = f"below-threshold:{vm['bytes'] >> 20}MB-of-{CLEAN_VM_TRIM_MIN_BYTES >> 20}MB"
            continue
        missing = clean_installed("colima")
        status = None if missing else clean_vm_status(vm["profile"])
        if missing or vm["running"] or status != "Stopped":
            out["skipped"] = missing or ("vm-not-stopped:" + (status or ("running" if vm["running"] else "unknown")))
            continue
        if dry_run:
            out["skipped"] = "dry-run"
            continue
        entry = {"kind": "vm-disk", "name": out["name"], "path": vm["disks"][-1], "command": "; ".join(out["steps"])}
        run_id = uuid.uuid4().hex[:12]
        clean_receipt("plan", entry, run_id, bytes=vm["bytes"])
        codes, steps = [], clean_vm_steps(vm["profile"])
        try:
            for step in steps[:-1]:
                code, _ = clean_run(step, CLEAN_VM_STEP_SECONDS)
                codes.append(code)
                if code != 0:
                    break
        finally:
            codes.append(clean_run(steps[-1], CLEAN_VM_STEP_SECONDS)[0])   # stopped again, as it was found
        after = next((v["bytes"] for v in clean_vm_disks() if v["profile"] == vm["profile"]), None)
        out.update(exitCodes=codes, bytesAfter=after, outcome="trimmed" if all(c == 0 for c in codes) and len(codes) == len(steps) else "failed")
        clean_receipt("result", entry, run_id, outcome=out["outcome"], exitCodes=codes, bytesBefore=vm["bytes"], bytesAfter=after)
    return results


# ---- refusals the filesystem makes -------------------------------------------------------------------------------------------------
# A folder whose removal the filesystem refuses (an ACL that denies delete, immutable flags, another owner) is not retried every pass:
# the refusal is remembered for CLEAN_REFUSED_SECONDS, or until the folder is a different object, and the folder is listed as kept with
# the cause. Before this, 60 such temp folders were attempted, receipted and logged as a bare "refused" error on every tick.

def clean_refusal_key(path: str) -> str:
    return CLEAN_REFUSED_PREFIX + hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def clean_identity(path: str) -> list | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


def clean_apply_refusals(entries: list[dict]) -> None:
    """Keep every candidate whose removal the filesystem refused recently, naming the cause. Memory that cannot be read changes nothing."""
    try:
        with db() as conn:
            stored = conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (CLEAN_REFUSED_PREFIX + "%",)).fetchall()
    except (sqlite3.Error, OSError, HostError):
        return
    known = {}
    for key, value in stored:
        try:
            known[key] = json.loads(value)
        except ValueError:
            continue
    for entry in entries:
        value = known.get(clean_refusal_key(entry["path"])) if entry.get("path") and "keep" not in entry else None
        if isinstance(value, dict) and now() - float(value.get("at") or 0) < CLEAN_REFUSED_SECONDS and value.get("identity") == clean_identity(entry["path"]):
            entry["keep"] = "refused-before:" + str(value.get("reason"))[:160]


def clean_remember_refusal(entry: dict, reason: str) -> None:
    if not entry.get("path") or not reason.startswith(CLEAN_REFUSED_CAUSES):
        return
    try:
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (clean_refusal_key(entry["path"]), json.dumps(
                {"at": now(), "reason": reason[:200], "identity": clean_identity(entry["path"]), "path": entry["path"]})))
    except (sqlite3.Error, OSError, HostError):
        pass


def clean_forget_refusals() -> None:
    """Drop memory older than CLEAN_REFUSED_SECONDS, so the table does not grow with every folder that ever refused."""
    try:
        with db() as conn:
            for key, value in conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (CLEAN_REFUSED_PREFIX + "%",)).fetchall():
                try:
                    at = float(json.loads(value).get("at") or 0)
                except (ValueError, AttributeError, TypeError):
                    at = 0
                if now() - at >= CLEAN_REFUSED_SECONDS:
                    conn.execute("DELETE FROM meta WHERE key=?", (key,))
    except (sqlite3.Error, OSError, HostError):
        pass


# ---- the plan -------------------------------------------------------------------------------------------------------

def clean_uv_archive_entries(uv_entry: dict, errors: list) -> list[dict]:
    """When `uv cache prune` is blocked by a long-running uv/uvx process, clean unused `archive-v0` entries idle for
    CLEAN_UV_ARCHIVE_IDLE_HOURS (3 days) and held by no process."""
    candidates = list(uv_entry.get("paths") or ())
    if not candidates:
        env_dir = os.environ.get("UV_CACHE_DIR")
        fallback = os.path.expanduser(env_dir) if env_dir else clean_home(".cache", "uv")
        if os.path.isdir(fallback) and not os.path.islink(fallback):
            candidates = [fallback]
    found, seen_roots = [], set()
    for base in candidates:
        if not os.path.isdir(base) or os.path.islink(base):
            continue
        archive = os.path.join(base, "archive-v0")
        if not os.path.isdir(archive) or os.path.islink(archive):
            continue
        try:
            archive = reap_canon(archive)
            if archive in seen_roots:
                continue
            seen_roots.add(archive)
            if os.lstat(archive).st_uid != os.getuid():
                continue
        except OSError as error:
            errors.append({"clean": "uv", "path": clean_tilde(archive), "error": clean_os_refusal(error)})
            continue
        for child in sorted(clean_scan(archive, "uv", errors), key=lambda c: c.name):
            if child.name.startswith(".") or reap_protected(child.name) or not clean_directory(child, "uv", errors):
                continue
            found.append({"name": "uv", "kind": "debris", "path": child.path, "root": archive, "paths": [child.path],
                          "tier": "safe", "idleHours": CLEAN_UV_ARCHIVE_IDLE_HOURS, "uvArchive": True})
    if not found:
        return []
    table = dict(reap_process_table())
    for entry in found:
        clean_budget_check()
        try:
            clean_extra_gates(entry, table)
        except (ReapRefused, OSError) as error:
            clean_budget_check()
            entry["keep"] = str(error) if isinstance(error, ReapRefused) else clean_os_refusal(error)
    return found


def clean_plan(only: set, deep: bool, errors: list, skipped: list, days: float, hours: int = 48, rung: dict | None = None) -> list[dict]:
    """The candidates of one rung (`rung`: a clean_profile; none means the routine rules with `days` and `hours`). A preview that runs out
    of time returns what it had proved by then."""
    entries: list[dict] = []
    try:
        clean_plan_fill(entries, only, deep, errors, skipped, days, hours, rung)
    except (CLEAN_DRY_LIMIT, ReapRefused):
        clean_unfinished(*only)
    clean_apply_refusals(entries)
    return entries


def clean_plan_fill(entries: list[dict], only: set, deep: bool, errors: list, skipped: list, days: float, hours: int, rung: dict | None) -> None:
    needs_running = any(spec["name"] in only for spec in CLEAN_TOOLS) or any(spec["name"] in only for spec in CLEAN_FOLDERS)
    names = clean_running() if needs_running else set()
    def probe_tool(spec):
        clean_budget_check()
        entry = {"name": spec["name"], "kind": "tool-cache", "command": " ".join(spec["argv"]), "spec": spec,
                 "paths": [], "tier": "deep" if spec.get("deep") else "safe"}
        busy = sorted(set(spec["busy"]) & names)
        missing = clean_installed(spec["argv"][0])
        if spec.get("deep") and not deep:
            entry["keep"] = "deep-only:add---deep"
        elif missing:
            entry["keep"] = missing
        elif busy:
            entry["keep"] = "in-use:" + ",".join(busy)
        elif spec.get("ready"):
            not_ready = spec["ready"]()
            if not_ready:
                entry["keep"] = not_ready
        if not missing and spec.get("where"):
            paths = spec["where"]()
            if spec.get("gate") == "native-cache" and any(not os.path.isabs(p) or not reap_inside(p, clean_home())
                    or p == clean_home() or any(reap_protected(part) for part in Path(p).parts) or reap_canon(p) != p for p in paths):
                entry.setdefault("keep", "unsafe-cache-root")
                return entry
            entry["paths"] = [p for p in paths if os.path.isdir(p)]
        if "keep" not in entry:
            held = clean_tool_marked(entry) or clean_tool_gate(entry)
            if held:
                entry["keep"] = held
        return entry
    def tool_entry(spec):
        try:
            return probe_tool(spec)
        except OSError as error:
            return {"name": spec["name"], "kind": "tool-cache", "paths": [], "tier": "deep" if spec.get("deep") else "safe",
                    "keep": clean_os_refusal(error)}
    with clean_pool(8) as pool:  # each probe runs the tool once (`uv cache dir` ...)
        entries.extend(pool.map(tool_entry, [spec for spec in CLEAN_TOOLS if spec["name"] in only]))
    for uv_entry in [e for e in entries if e["name"] == "uv" and e["kind"] == "tool-cache"
                     and str(e.get("keep") or "").startswith("in-use:")]:
        entries.extend(clean_uv_archive_entries(uv_entry, errors))
    for spec in CLEAN_FOLDERS:
        clean_budget_check()
        if spec["name"] not in only:
            continue
        busy = sorted(set(spec["busy"]) & names)
        for root in spec["roots"]():
            if not os.path.isdir(root) or os.path.islink(root):
                continue
            try:
                root = reap_canon(root)
            except OSError as error:
                errors.append({"clean": spec["name"], "path": clean_tilde(root), "error": clean_os_refusal(error)})
                continue
            small = None
            threshold = spec.get("minBytes")
            if spec["name"] == "cargo-registry" and Path(root).parent.name == "registry":
                threshold = 256 << 20  # avoid repeatedly downloading a small registry between builds
            if threshold:
                size = reap_metadata_size(root, CLEAN_SIZE_SECONDS)
                if not size["complete"] or (size["bytes"] or 0) < threshold:
                    small = f"below-threshold:{(size['bytes'] or 0) >> 20}MB-of-{threshold >> 20}MB" if size["complete"] \
                        else "size-incomplete:" + str(size.get("reason"))
            for child in sorted(clean_scan(root, spec["name"], errors), key=lambda c: c.name):
                clean_budget_check()
                entry = {"name": spec["name"], "kind": "folder-cache", "path": child.path, "root": root, "paths": [child.path], "tier": "safe"}
                try:
                    if not child.is_dir(follow_symlinks=False):
                        continue
                    if small:
                        raise ReapRefused(small)
                    if busy:
                        raise ReapRefused("in-use:" + ",".join(busy))
                    if spec["name"] == "cargo-registry":
                        with reap_locks(clean_package_locks(root), create=False):
                            clean_folder_gates(child.path)
                    else:
                        clean_folder_gates(child.path)
                except ReapRefused as refusal:
                    clean_budget_check()
                    entry["keep"] = str(refusal)
                except OSError as error:
                    entry["keep"] = clean_os_refusal(error)
                entries.append(entry)
    if CLEAN_WORKTREES in only:
        table = None
        for entry in clean_worktree_entries(errors, skipped):
            clean_budget_check()
            entry["tier"], entry["paths"] = "safe", [entry["path"]] if entry["kind"] == "worktree" else []
            entry["idleDays"], entry["archiveMode"] = days, bool(rung and rung["archive"])
            try:
                if "keep" in entry:
                    entries.append(entry)
                    continue
                if not days:
                    raise ReapRefused("off:worktreeIdleDays=0")
                if entry["kind"] == "worktree-entry":
                    clean_entry_gates(entry)
                else:
                    table = table or reap_process_table()  # one snapshot for the plan; removal probes fresh
                    clean_worktree_gates(entry, days, table, entry["archiveMode"])
            except ReapRefused as refusal:
                clean_budget_check()
                entry["keep"] = str(refusal)
            except OSError as error:
                entry["keep"] = clean_os_refusal(error)
            entries.append(entry)
    entries.extend(clean_extra_entries(only, errors, hours, rung))


def clean_clone_private_size(path: str, seconds: float) -> dict | None:
    """Conservative lower bound on private bytes unique to one macOS code-sign clone directory.

    Skips hard-linked files and excludes extents shared with the live app bundle or sibling clones (so two siblings
    sharing data only with each other report 0 individually). Returns None on non-Darwin or when private-extent
    accounting is unavailable so callers fall back to standard metadata sizing.
    """
    if os.uname().sysname != "Darwin":
        return None
    try:
        root_dev = os.lstat(path).st_dev
    except OSError as error:
        return {"bytes": None, "complete": False, "reason": clean_os_refusal(error)}
    deadline = time.monotonic() + seconds
    total = 0
    seen_any = False
    stack = [path]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                for de in it:
                    if time.monotonic() >= deadline:
                        return {"bytes": total, "complete": False, "reason": "size-time-limit"}
                    try:
                        info = de.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        return {"bytes": total if seen_any else None, "complete": False, "reason": clean_os_refusal(error)}
                    if info.st_dev != root_dev:
                        return {"bytes": total if seen_any else None, "complete": False, "reason": "cross-device"}
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(de.path)
                    elif stat.S_ISREG(info.st_mode):
                        if info.st_nlink > 1:
                            continue  # hard-linked into the live app bundle or sibling clone
                        priv = clean_dedupe_private_bytes(de.path)
                        if priv is None:
                            return None  # fall back to standard metadata sizing
                        seen_any = True
                        total += max(0, priv)
        except OSError as error:
            return {"bytes": total if seen_any else None, "complete": False, "reason": clean_os_refusal(error)}
    return {"bytes": total, "complete": True, "reason": None}


def clean_size_all(entries: list[dict], shared: ReapReport | None = None, *, deadline: float | None = None) -> None:
    """Size every entry; what its own paths share counts once in it, and `shared` learns what the entries share with each other."""
    jobs = [(entry, path, clones) for entry in entries for clones in (ReapClones(shared, clean_entry_key(entry)) if shared else ReapClones(),) for path in entry["paths"]]
    def size_one(job):
        try:
            budget = CLEAN_SIZE_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"bytes": None, "complete": False, "reason": "size-time-limit"}
                budget = min(CLEAN_SIZE_SECONDS, remaining)
            if job[0].get("name") == "browser-clones":
                priv = clean_clone_private_size(job[1], budget)
                if priv is not None:
                    return priv
            return reap_metadata_size(job[1], budget, templates=job[0].get("templates") or frozenset(), clones=job[2])
        except OSError as error:
            return {"bytes": None, "complete": False, "reason": clean_os_refusal(error)}
    with clean_pool(16) as pool:
        sized = list(pool.map(size_one, jobs))
    for entry in entries:
        entry["bytes"], entry["sizeComplete"] = 0, True
    for (entry, _, _), size in zip(jobs, sized):
        entry["bytes"] += size["bytes"] or 0
        entry["sizeComplete"] = entry["sizeComplete"] and size["complete"]
        if not size["complete"]:
            reason = size.get("reason") or "size-incomplete"
            if reason.startswith("size-error:"):
                reason = ("missing:" if "FileNotFoundError" in reason else "unreadable:") + reason
            if entry.get("kind") == "tool-cache" and reason in ("size-time-limit", "size-entry-limit"):
                entry["sizeReason"] = reason   # the tool decides what goes, not the size: its routine cleaner runs, never the `argvLarge` one
                continue
            entry.setdefault("keep", reason)


# ---- removal --------------------------------------------------------------------------------------------------------

def clean_receipt(phase: str, entry: dict, run_id: str, **extra) -> None:
    reap_receipt({"phase": phase, "run": run_id, "class": "clean-" + entry["kind"], "name": entry["name"],
                       "path": entry.get("path"), "command": entry.get("command"), **extra})


def clean_tool_marked(entry: dict) -> str | None:
    """Why a tool may not prune its cache: a marker on the cache folder or any folder above it, or on the home folder, which also
    speaks for a tool whose cache has no path of its own here (Docker, simulators)."""
    for path in dict.fromkeys([clean_home(), *(entry.get("paths") or ()), *(entry.get("sizePaths") or ())]):
        try:
            clean_marker_gate(reap_canon(path))
        except ReapRefused as refusal:
            return str(refusal)
    return None


def clean_max_size_unsupported(done) -> bool:
    """Retry only a diagnostic rejecting this exact option, not a failed GC or an unrelated usage error."""
    return done.returncode in (1, 2) and any(
        "--max-size" in line and re.search(r"(unknown|unrecognized|unexpected|unsupported|invalid) (option|argument|flag)", line)
        for line in (done.stderr + "\n" + done.stdout).lower().splitlines())


def clean_run_tool(entry: dict, run_id: str) -> None:
    def in_use() -> bool:
        busy = sorted(set(entry["spec"]["busy"]) & clean_running())
        if busy:
            entry["keep"] = "in-use:" + ",".join(busy)
        return bool(busy)
    if in_use():
        return
    if entry["name"].startswith("docker-"):
        reason = clean_docker_ready()
        if reason:
            entry["keep"] = reason
            return
    paths = list(entry.get("paths") or entry.get("sizePaths") or [])
    places = [reap_canon(p) for p in (clean_home(), *(entry.get("paths") or ()), *(entry.get("sizePaths") or ()))]
    allowed_by = reap_marker_state(*places)
    before_size = clean_measure_paths(paths) if paths and entry.get("sizeComplete", True) else None   # the plan could not size it: nor can this
    before = clean_free()
    argv = entry.get("argv") or entry["spec"]["argv"]
    fallback = entry["spec"].get("argvFallback")
    while True:
        # Recheck after measuring, and again before a legacy cleaner can remove anything.
        held = clean_tool_marked(entry) or ("retention-changed" if reap_marker_state(*places) != allowed_by else None) or clean_tool_gate(entry)
        if held:
            entry["keep"] = held
            return
        if in_use():
            return
        clean_receipt("plan", entry, run_id)
        try:
            done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                                  timeout=CLEAN_TOOL_SECONDS, env={**os.environ, **CLEAN_TOOL_ENV}, cwd=clean_home())
            if fallback and clean_max_size_unsupported(done):
                clean_receipt("result", entry, run_id, outcome="unsupported:--max-size")
                argv, fallback = fallback, None
                entry["argv"], entry["command"] = argv, " ".join(argv)
                continue
            last = (done.stderr.strip() or done.stdout.strip()).splitlines()[-1:] or [""]
            outcome = "cleaned" if done.returncode == 0 else f"failed:exit-{done.returncode}:{last[0][:200]}"
        except subprocess.TimeoutExpired:
            outcome = f"failed:timeout-{CLEAN_TOOL_SECONDS}s"
        except OSError as error:
            outcome = "failed:" + reap_named(error)
        break
    if entry["name"] == "docker-build-cache" and outcome == "cleaned":
        trim = clean_colima_trim()
        if trim is not None:
            entry["colimaTrim"] = "trimmed" if trim[0] == 0 else f"failed:exit-{trim[0]}"
    after = clean_free()
    entry["outcome"], entry["dfDeltaBytes"] = outcome, (after - before) if None not in (before, after) else None
    if outcome == "cleaned" and paths:
        after_size = clean_measure_paths(paths) if before_size and before_size[1] else None
        if after_size and after_size[1]:
            reduced = max(0, before_size[0] - after_size[0])
            entry["removedBytes"] = reduced
            clean_remember_tool_prune(entry, before_size[0], after_size[0], reduced)
        else:
            entry["removedBytes"] = 0
            clean_remember_unsized_prune(entry)
    clean_receipt("result", entry, run_id, outcome=outcome, dfDeltaBytes=entry["dfDeltaBytes"],
                  **({"removedBytes": entry["removedBytes"]} if "removedBytes" in entry else {}),
                  colimaTrim=entry.get("colimaTrim"))


def clean_vet_root(entry: dict, root: str, path: str) -> None:
    """Vet the removal root. System parents (including `/tmp` and `/private/tmp`) stay refused by `reap_vet_root` for
    every general rule, config root, and worktree; the sole exception is a direct, user-owned child of the shared system
    temp directory planned by `agent-leftovers` or `temp-build-caches`, which still passes the full inode fence,
    protected-leaf check, stale-tree gate, and open-handle probe."""
    shared = os.path.realpath("/tmp")
    name = entry.get("name")
    base = os.path.basename(path)
    if (entry.get("kind") == "debris"
            and name in ("agent-leftovers", "temp-build-caches")
            and root == shared
            and reap_canon(root) == root
            and reap_canon(path) == path
            and os.path.dirname(path) == root
            and not reap_protected(base)
            and not CLEAN_TEMP_SYSTEM.match(base)):
        if name == "temp-build-caches" and not CLEAN_TEMP_BUILD.match(base):
            raise ReapRefused("allowed-root-encloses-system-root")
        if name == "agent-leftovers" and reap_fold(path) == reap_fold(os.path.join(shared, f"claude-{os.getuid()}")):
            raise ReapRefused("claude-sessions-root")
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReapRefused("not-a-real-directory")
        if info.st_uid != os.getuid():
            raise ReapRefused("not-owned-by-user")
        return
    reap_vet_root(root)


def clean_remove_folder(entry: dict, run_id: str, root: str, allow_git: bool, last_look) -> None:
    """The engine's guarded removal of one folder below `root`: fence, identities of the protected names beside it, a durable
    plan, the last look, the descriptor-relative removal, and a result receipt. Raises ReapRefused before the plan."""
    path = entry["path"]
    clean_vet_root(entry, root, path)
    if path == root or not reap_inside(path, root):
        raise ReapRefused("outside-root")
    fence = reap_fence(path, root)
    before = [reap_identity(leaf) for leaf in reap_preserved_leaves(path, root)]
    clean_receipt("plan", entry, run_id, bytes=entry.get("bytes"))
    result = {"checks": []}
    free_before = clean_free()
    expiring = entry["name"] == "overflow-retention" and not entry.get("regen")  # past its archive window: its evidence marker does not keep it
    try:
        entry.pop("_approved", None)
        REAP_PROBE.spared = None
        allowed_by = reap_marker_state(path)
        last_look()
        spared = reap_spared(path)
        # Whatever the rule's own last look asked before its probes: a marker on the folder or above it keeps it, and so does any marker
        # that came, went or was replaced since that look began.
        if not (expiring and reap_cache_retention(path) == "evidence"):
            clean_marker_gate(path)
        clean_marker_above(path)
        if reap_marker_state(path) != allowed_by or reap_spared_gone(path, spared):
            raise ReapRefused("retention-changed")
        approved = entry.pop("_approved", None)
        if entry["name"] == "swift-module-caches" and not approved:
            raise ReapRefused("swift-member-proof-missing")
    except (ReapRefused, OSError) as refusal:
        reason = str(refusal) if isinstance(refusal, ReapRefused) else clean_os_refusal(refusal)
        clean_receipt("result", entry, run_id, outcome="refused", reason=reason)
        raise ReapRefused(reason)
    reap_remove_and_verify(fence, path, before, result, allow_git, templates=entry.get("templates") or frozenset(),
                           **({"approved": approved} if approved is not None else {}),
                           **({"evidence": True} if expiring else {}), spared=spared)
    if result["outcome"] == "deleted" and entry["kind"] == "worktree":
        result["checks"].append(reap_worktree_forget(os.path.join(entry["repo"], ".git"), entry["gitdir"], path))
    elif result["outcome"] == "deleted" and entry.get("linkedWorktrees"):
        for common_dir, gitdir, repo_path in entry["linkedWorktrees"]:
            result["checks"].append(reap_worktree_forget(common_dir, gitdir, repo_path))
    after = clean_free()
    entry["outcome"] = result["outcome"] if result["outcome"] != "deleted" else "removed"
    entry["dfDeltaBytes"] = (after - free_before) if None not in (after, free_before) else None
    entry["removedCount"] = result.get("removed")
    if result.get("reason"):
        entry["reason"] = result["reason"]
    if result.get("stopped"):
        entry["stopped"] = result["stopped"]
    clean_receipt("result", entry, run_id, outcome=result["outcome"], reason=result.get("reason"), removed=result.get("removed"),
            checks=result["checks"], dfDeltaBytes=entry["dfDeltaBytes"])


def clean_remove_temp_files(entry: dict, run_id: str) -> None:
    """Descriptor-relative removal of loose idle regular files directly inside a live `clean_temp_roots()` folder.
    Re-verifies every file's identity (dev, inode, size, mtime, ctime), ownership, link count, idle window, and
    open-handle status right before `unlinkat`, and writes one summary receipt per root."""
    root = entry["path"]
    allowed_roots = {os.path.realpath(r) for r, _ in clean_temp_roots()}
    compiled = entry["name"] == "temp-build-caches" and clean_compile_cache_root(root)
    if reap_canon(root) != root or not (compiled or root in allowed_roots):
        raise ReapRefused("outside-temp-roots")
    files = entry.get("files") or []
    if not files:
        entry["keep"] = "no-files"
        return
    expected_root = os.lstat(root)
    if stat.S_ISLNK(expected_root.st_mode) or not stat.S_ISDIR(expected_root.st_mode):
        raise ReapRefused("root-not-a-real-directory")
    allowed_by = reap_marker_state(root)
    clean_marker_gate(root)
    clean_receipt("plan", entry, run_id, bytes=entry.get("bytes"), fileCount=len(files))
    free_before = clean_free()
    root_fd = None
    removed_count, removed_bytes, skipped_count, samples = 0, 0, 0, []
    try:
        table = reap_process_table()
        held_inodes, cmds = clean_temp_files_held(table, [root])
        shortest = CLEAN_TEMP_BUILD_HOURS if compiled else CLEAN_TEMP_FILE_MIN_HOURS
        cutoff = now() - max(shortest, entry.get("idleHours", shortest)) * 3600
        if compiled:
            cmds = [cmd for cmd in cmds if "node-compile-cache" in cmd]   # tens of thousands of files, each compared with every command line
        uid = os.getuid()
        root_fd = os.open(root, REAP_ROOT_FLAGS)
        opened = os.fstat(root_fd)
        if (opened.st_dev, opened.st_ino) != (expected_root.st_dev, expected_root.st_ino):
            raise ReapRefused("root-changed")
        clean_marker_gate(root)  # again: the process probe took time
        if reap_marker_state(root) != allowed_by:
            raise ReapRefused("retention-changed")
        for name, dev, ino, size, mtime_ns, ctime_ns, blk in files:
            if not name or "/" in name or name in (".", "..") or CLEAN_TEMP_SYSTEM.match(name) or reap_protected(name):
                skipped_count += 1
                continue
            try:
                cur = os.lstat(name, dir_fd=root_fd)
            except FileNotFoundError:
                skipped_count += 1
                continue
            if (not stat.S_ISREG(cur.st_mode) or cur.st_uid != uid or cur.st_nlink != 1
                    or (cur.st_dev, cur.st_ino, cur.st_size, cur.st_mtime_ns, cur.st_ctime_ns) != (dev, ino, size, mtime_ns, ctime_ns)
                    or reap_scratch_changed(cur) > cutoff
                    or (cur.st_dev, cur.st_ino) in held_inodes
                    or clean_temp_file_cmd_match(root, name, cmds)):
                skipped_count += 1
                continue
            try:
                os.unlink(name, dir_fd=root_fd)
            except FileNotFoundError:
                skipped_count += 1
                continue
            except OSError:
                skipped_count += 1
                continue
            removed_count += 1
            removed_bytes += blk
            if len(samples) < CLEAN_TEMP_FILE_SAMPLE_LIMIT:
                samples.append(name)
    except (ReapRefused, OSError) as refusal:
        reason = str(refusal) if isinstance(refusal, ReapRefused) else clean_os_refusal(refusal)
        clean_receipt("result", entry, run_id, outcome="refused", reason=reason, removed=removed_count, skipped=skipped_count)
        raise ReapRefused(reason)
    finally:
        if root_fd is not None:
            os.close(root_fd)
    after = clean_free()
    df_delta = (after - free_before) if None not in (after, free_before) else None
    entry["dfDeltaBytes"] = df_delta
    entry["removedCount"] = removed_count
    entry["skippedCount"] = skipped_count
    entry["bytes"] = removed_bytes
    if removed_count:
        entry["outcome"] = "removed"
        clean_receipt("result", entry, run_id, outcome="deleted", removed=removed_count, removedBytes=removed_bytes,
                      skipped=skipped_count, sampleNames=samples, dfDeltaBytes=df_delta)
    else:
        entry["outcome"] = "refused"
        entry["reason"] = "all-skipped-at-recheck"
        clean_receipt("result", entry, run_id, outcome="refused", reason="all-skipped-at-recheck",
                      removed=0, skipped=skipped_count, dfDeltaBytes=df_delta)


def clean_package_locks(root: str) -> list[Path]:
    return [Path(root).parent.parent / name for name in (".package-cache", ".package-cache-mutate")]


def clean_output_locks(stack: ExitStack, entry: dict, apply: bool) -> None:
    """Probe the same producer locks on preview; hold them through the result receipt on apply."""
    name, path = entry["name"], entry["path"]
    clean_output_boundary(entry)
    if name == "tagged-caches":
        stack.enter_context(reap_locks(clean_tagged_lock_paths(path), create=False))
        return
    if name not in CLEAN_REGEN_SCOPED and name != "coordinator-outputs":
        return
    repo, target = entry.get("repo"), entry.get("target")
    if name == "coordinator-outputs":
        repo, broken = clean_coord_repo(path, entry["root"])
        if broken:
            raise ReapRefused(clean_coord_regenerable(path) or "git-error:broken-worktree")
        if os.path.basename(path) == "target" or path.endswith("-target"):
            target = path
    parent = os.path.dirname(target or path)
    projects = {parent}
    if repo:
        projects.add(repo)
    if target:
        projects.add(target)
    if name == "swift-module-caches":
        build = Path(path).parent.parent
        projects = {repo, str(build.parent)}
    locks = sorted({reap_queue_lock(p) for p in projects})
    held = stack.enter_context(reap_locks(locks, create=apply))
    if apply and held != len(locks):
        raise ReapRefused("lock-unavailable:project-queue")
    if target:
        stack.enter_context(reap_locks(reap_cargo_locks(target), create=False))
    if name == "swift-module-caches":
        lock = build / ".lock"
        if reap_canon(str(build)) != str(build) or lock.is_symlink():
            raise ReapRefused("lock-unavailable:swift-build")
        info = os.lstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ReapRefused("lock-unavailable:swift-build")
        held = stack.enter_context(reap_locks([lock], create=False))
        if held != 1 or reap_scratch_entry(info) != reap_scratch_entry(os.lstat(lock)):
            raise ReapRefused("lock-unavailable:swift-build")
        entry["_swiftLock"] = reap_scratch_entry(info)


def clean_is_small_temp_dir(entry: dict) -> bool:
    """True for tiny (<1 MiB) `agent-leftovers` tempRoot directories whose per-item `lsof` overhead would otherwise
    turn thousands of 4 KiB scratch folders into a multi-hour tick stall."""
    return (entry.get("name") == "agent-leftovers" and entry.get("kind") == "debris"
            and bool(entry.get("tempRoot")) and (entry.get("bytes") or 0) < CLEAN_SMALL_TEMP_DIR_BYTES)


def clean_act(entry: dict, run_id: str, days: int) -> None:
    if entry["kind"] == "tool-cache":
        return clean_run_tool(entry, run_id)
    if entry["kind"] == "temp-file-batch":
        return clean_remove_temp_files(entry, run_id)
    if entry["kind"] == "debris":
        temp_table = entry.pop("_tempTable", None)
        last_look = (lambda: clean_extra_gates(entry, temp_table, fresh=True)) if temp_table is not None else (lambda: clean_extra_gates(entry))
        with ExitStack() as stack:
            clean_output_locks(stack, entry, True)
            clean_remove_folder(entry, run_id, entry["root"], bool(entry.get("allowGit")), last_look)
            if entry["name"] == "overflow-retention" and entry.get("outcome") == "removed":
                clean_overflow_unlink(entry)
        return
    if entry["kind"] == "worktree-entry":
        clean_entry_gates(entry)  # fresh
        clean_receipt("plan", entry, run_id)
        entry["outcome"] = reap_worktree_forget(os.path.join(entry["repo"], ".git"), entry["gitdir"], entry["path"])
        clean_receipt("result", entry, run_id, outcome=entry["outcome"])
        return
    path = entry["path"]
    if entry["kind"] == "worktree":
        idle, archive = entry.get("idleDays", days), entry.get("archiveMode", False)
        if not entry.get("unsaved"):
            clean_remove_folder(entry, run_id, os.path.dirname(path), True, lambda: clean_worktree_gates(entry, idle, None, archive))
        else:
            clean_archive_then_remove(entry, run_id, idle)
        return
    def last_look():
        busy = sorted(set(next(f for f in CLEAN_FOLDERS if f["name"] == entry["name"])["busy"]) & clean_running())
        if busy:
            raise ReapRefused("in-use:" + ",".join(busy))
        clean_folder_gates(path)
        reap_holders(path, path)
    with ExitStack() as stack:
        if entry["name"] == "cargo-registry":
            stack.enter_context(reap_locks(clean_package_locks(entry["root"]), create=False))
        clean_remove_folder(entry, run_id, entry["root"], False, last_look)


# ---- archive, then remove (the ladder's last rung) ------------------------------------------------------------------------------------

CLEAN_ARCHIVE_OWNER = "clean-worktrees"   # <archiveRoot>/clean-worktrees/<folder>-<time>-<run>/ ; kept unless cleanWorktreeArchiveExpiryDays is set


def clean_worktree_last_look(entry: dict, idle: float, archive: bool) -> None:
    """The gates again, right before the removal. Unsaved work that appeared since planning is never removed unarchived."""
    clean_worktree_gates(entry, idle, None, archive)
    if entry.get("unsaved") and not entry.get("archived"):
        raise ReapRefused("unsaved-work-appeared:" + entry["unsaved"][0][:80])


def clean_archive_item(entry: dict) -> dict:
    return {"path": entry["path"], "root": os.path.dirname(entry["path"]), "repo": entry["path"], "owner": CLEAN_ARCHIVE_OWNER,
            "jobs": [CLEAN_ARCHIVE_OWNER], "class": "job-clone-root", "kind": "clone", "ownership": "clean-worktree"}


def clean_archive_then_remove(entry: dict, run_id: str, idle: float) -> None:
    """A worktree holding work no remote has: commits go in a verified git bundle, files in a hashed tar (the engine's archive: verified
    in an empty repository and by reading the tar back), the archive is stamped as the only copy before the first byte goes, and the
    folder is compared with the archive once more before and during removal. Any difference, any archive failure and any protected
    name keeps the worktree. The branch stays either way."""
    path = entry["path"]
    clean_worktree_gates(entry, idle, None, True)  # fresh: still removable apart from the work the archive will save
    if not entry.get("unsaved"):
        entry["archived"] = False
        return clean_remove_folder(entry, run_id, os.path.dirname(path), True, lambda: clean_worktree_last_look(entry, idle, True))
    item = clean_archive_item(entry)
    repos, git_dirs = [], []
    reap_protected_scan(path, allow_git=True, markers=True, repos=repos, git_dirs=git_dirs)  # a protected name keeps the worktree whole
    if {reap_canon(r) for r in repos} != {path}:
        raise ReapRefused("nested-repository")
    clean_receipt("plan", entry, run_id, archive=entry["unsaved"])
    made = reap_archive_create(item, {"reason": entry["unsaved"][0]}, repos, git_dirs, run_id)
    entry["archive"] = {k: made.get(k) for k in ("path", "bytes", "files", "inputBytes", "bundles", "manifestSha256", "reused")}
    entry["archived"] = True
    clean_receipt("archive", entry, run_id, archive=entry["archive"])
    def last_look():
        clean_worktree_last_look(entry, idle, True)
        again, again_dirs = [], []
        reap_protected_scan(path, allow_git=True, markers=True, repos=again, git_dirs=again_dirs)
        units, collected = reap_archive_state(item, again, again_dirs)
        if reap_archive_fingerprint(units, collected) != made["fingerprint"] or collected["stamp"] != made["stamp"]:
            raise ReapRefused("archive-stale:folder-changed-after-archive")
        had_stamp = reap_archive_sole_since(made["path"]) is not None
        if not reap_archive_mark_sole(made["path"], path, run_id):
            raise ReapRefused("archive-sole-copy-unrecorded")  # no stamp, no removal
        entry["stamped"] = not had_stamp
    try:
        clean_remove_folder(entry, run_id, os.path.dirname(path), True, last_look)
    finally:
        if entry.get("stamped") and not entry.get("removedCount"):
            try:
                os.unlink(os.path.join(made["path"], "sole-copy-since.json"))  # nothing was removed: the worktree is still the primary copy
            except OSError:
                pass


# ---- report-only inventory ------------------------------------------------------------------------------------------

CLEAN_SWAP_WARN_BYTES = 16 * 1024 ** 3   # swap this large is disk the clean pass cannot free: name the process behind it
CLEAN_SWAP_PROCESSES = 5


def clean_swap_inventory() -> dict | None:
    """Swap is disk space too, and no folder rule frees it (0.24.4: a leaking system daemon, fseventsd, held 78 GB of memory, which put
    66 GB of swap on the system disk while every clean pass removed folders). Read-only: `sysctl vm.swapusage` and `top` (no root).
    Above CLEAN_SWAP_WARN_BYTES the entry names the processes holding the most compressed memory and what frees it."""
    if os.uname().sysname != "Darwin":
        return None
    code, out = clean_run(["sysctl", "-n", "vm.swapusage"], 10)
    match = re.search(r"used = ([0-9.]+)M", out or "") if code == 0 else None
    if not match:
        return None
    used = int(float(match[1]) * 1024 * 1024)
    entry = {"kind": "swap", "name": "swap", "path": "/System/Volumes/VM", "bytes": used, "sizeComplete": True,
             "note": "memory pushed to disk; it shrinks when the processes holding it free memory or restart"}
    if used < CLEAN_SWAP_WARN_BYTES:
        return entry
    code, out = clean_run(["top", "-l", "1", "-o", "cmprs", "-n", str(CLEAN_SWAP_PROCESSES), "-stats", "pid,command,mem,cmprs"], 30)
    holders = []
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].isdigit():
            holders.append({"pid": int(parts[0]), "command": " ".join(parts[1:-2]), "memory": parts[-2], "compressed": parts[-1]})
    entry["holders"] = holders
    entry["warning"] = "swap-large"
    top = holders[0] if holders else None
    entry["note"] = ("swap is large; " + (f"{top['command']} (pid {top['pid']}) holds {top['compressed']} of compressed memory: "
                     "restarting it frees the swap it caused (a system daemon needs an administrator; launchd restarts it)" if top
                     else "the process holding it could not be read"))
    return entry


def clean_apfs_purgeable(volume: str = "/System/Volumes/Data") -> dict | None:
    """macOS APFS purgeable capacity via CoreFoundation NSURLResourceValues (stdlib ctypes only; read-only).
    Returns {availableBytes, importantAvailableBytes, opportunisticAvailableBytes, purgeableBytes} or None."""
    if os.uname().sysname != "Darwin":
        return None
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFURLCopyResourcePropertyForKey.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
        cf.CFURLCopyResourcePropertyForKey.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(ctypes.c_int64)]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        raw_path = os.fsencode(volume)
        url = cf.CFURLCreateFromFileSystemRepresentation(None, raw_path, len(raw_path), True)
        if not url:
            return None
        try:
            values = {}
            keys = (("availableBytes", b"NSURLVolumeAvailableCapacityKey"),
                    ("importantAvailableBytes", b"NSURLVolumeAvailableCapacityForImportantUsageKey"),
                    ("opportunisticAvailableBytes", b"NSURLVolumeAvailableCapacityForOpportunisticUsageKey"))
            for field, key_bytes in keys:
                key = cf.CFStringCreateWithCString(None, key_bytes, 0x08000100)
                if not key:
                    continue
                val, err = ctypes.c_void_p(), ctypes.c_void_p()
                try:
                    ok = cf.CFURLCopyResourcePropertyForKey(url, key, ctypes.byref(val), ctypes.byref(err))
                    if ok and val.value:
                        num = ctypes.c_int64(0)
                        if cf.CFNumberGetValue(val, 4, ctypes.byref(num)):
                            values[field] = int(num.value)
                finally:
                    if val.value:
                        cf.CFRelease(val)
                    if err.value:
                        cf.CFRelease(err)
                    cf.CFRelease(key)
        finally:
            cf.CFRelease(url)
        if "availableBytes" in values and "importantAvailableBytes" in values:
            values["purgeableBytes"] = max(0, values["importantAvailableBytes"] - values["availableBytes"])
            return values
    except (OSError, AttributeError, ValueError):
        return None
    return None


def clean_inventory() -> list[dict]:
    """Read-only size report; older browser builds have a separate cleanup target, models and disk images do not."""
    found = []
    def children(kind: str, root: str | None, note: str, rename=lambda n: n, depth: int = 1):
        if not root or not os.path.isdir(root) or os.path.islink(root):
            return
        level = [root]
        for _ in range(depth):
            level = [e.path for folder in level for e in clean_scan(folder, kind, []) if clean_directory(e, kind, []) and not e.name.startswith(".")]
        for path in sorted(level):
            found.append({"kind": kind, "name": rename(os.path.relpath(path, root)), "path": path, "note": note})
    hub = os.environ.get("HF_HUB_CACHE") or (os.path.join(os.environ["HF_HOME"], "hub") if os.environ.get("HF_HOME") else None) \
        or os.path.join(os.environ.get("XDG_CACHE_HOME") or clean_home(".cache"), "huggingface", "hub")
    redownload = "removing it means downloading it again"
    children("model", clean_home("Models"), redownload)
    children("model", hub, redownload, lambda n: n.split("--", 1)[-1].replace("--", "/"))
    children("model", clean_home(".lmstudio", "models"), redownload, depth=2)
    ollama = os.environ.get("OLLAMA_MODELS") or clean_home(".ollama", "models")
    if os.path.isdir(ollama):
        found.append({"kind": "model", "name": "ollama", "path": ollama, "note": "`ollama rm <model>` removes one"})
    browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (clean_home("Library", "Caches", "ms-playwright") if os.uname().sysname == "Darwin"
                                                              else clean_home(".cache", "ms-playwright"))
    children("browser", browsers, "cleanup keeps builds needed by registered Playwright installs, the newest per browser, and builds less than one hour old")
    raw = clean_home("Library", "Containers", "com.docker.docker", "Data", "vms", "0", "data", "Docker.raw")
    try:
        info = os.lstat(raw)
        found.append({"kind": "disk-image", "name": "docker", "path": raw, "bytes": info.st_blocks * 512, "logicalBytes": info.st_size,
                      "sizeComplete": True, "note": "`docker system prune` frees space inside it; the file is sparse, so bytes is what it occupies"})
    except OSError:
        pass
    if shutil.which("tmutil"):
        code, out = clean_run(["tmutil", "listlocalsnapshots", "/"], 30)
        snaps = [line.strip() for line in out.splitlines() if line.strip() and not line.lower().startswith("snapshots for ")] if code == 0 else []
        if snaps:
            found.append({"kind": "snapshots", "name": "local snapshots", "count": len(snaps), "snapshots": snaps[:20], "bytes": None,
                          "note": "macOS frees them when space runs low; `sudo tmutil deletelocalsnapshots /` removes them now"})
    purgeable = clean_apfs_purgeable()
    if purgeable and purgeable.get("purgeableBytes", 0) > 0:
        found.append({"kind": "purgeable", "name": "macOS APFS purgeable", "path": "/System/Volumes/Data",
                      "bytes": purgeable["purgeableBytes"], "sizeComplete": True, **purgeable,
                      "note": "space macOS marks reclaimable on demand; reported separately from strict free bytes"})
    found.extend(clean_vm_inventory())
    swap = clean_swap_inventory()
    if swap:
        found.append(swap)
    for entry in found:
        entry.setdefault("paths", [entry["path"]] if "bytes" not in entry and entry.get("path") else [])
    clean_size_all([e for e in found if e["paths"]], deadline=getattr(REAP_PROBE, "cleanDeadline", None))
    for entry in found:
        entry.pop("paths", None)
        if entry.get("path"):
            entry["path"] = clean_tilde(entry["path"])
    return sorted(found, key=lambda e: -(e.get("bytes") or 0))


# ---- entry points ---------------------------------------------------------------------------------------------------

def clean_shown(entry: dict) -> dict:
    out = {k: v for k, v in entry.items()
           if k not in ("spec", "git", "gitdir", "paths", "sizePaths", "root", "repo", "templates", "listCommand", "_approved", "_swiftLock",
                        "files", "tempRoot", "allowGit", "regenChild", "uvArchive", "companion")}
    for key in ("path",):
        if out.get(key):
            out[key] = clean_tilde(out[key])
    if entry.get("repo"):
        out["repo"] = clean_tilde(entry["repo"])
    return out


def clean_numeric(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def clean_job_sweep(rung: dict, dry_run: bool, run_id: str, goal_met=None, shared: ReapReport | None = None, *, deadline: float | None = None) -> dict:
    """One rung's pass over finished jobs' folders, through the job reaper's own guarded removal (`reap_sweep`: every gate, lock, handle
    probe, archive and receipt of a tick) but without the tick's two-jobs-per-run cap, and with the rung's shorter windows: a job
    counts once it finished `hours` ago; unmarked folders age out after that long (`evidenceExpiryDays`); with `clones`, whole clones
    too (`cloneExpiryDays`, dirty or unpushed work archived and verified first); with `pinned`, a folder another job lists as an input
    or waits on is released once that job finished or was interrupted that many hours ago. A window the operator set to 0 stays off.
    Jobs are read from the host's job store; a job the host calls live, a running worker and every claim keep their folders."""
    spec = rung["job"]
    days = max(1, -(-int(spec["hours"]) // 24))
    windows = {"evidenceExpiryDays": days, **({"cloneExpiryDays": days} if spec["clones"] else {})}
    out = {"jobs": 0, "items": 0, "removedBytes": 0, "candidateBytes": 0, "candidatePaths": {}, "removedPaths": {},
           "kept": {}, "errors": [], "incomplete": None, "stopped": None}
    shared, kept_paths = shared or ReapReport(eager=not dry_run), {}
    started = time.monotonic()
    def kept(reason: str, items: int, size: int, path: str | None = None) -> None:
        head = reason.split(":")[0].split(";")[0]
        found = out["kept"].setdefault(head, {"items": 0, "bytes": 0})
        found["items"] += items
        if path is None:
            found["bytes"] += size
        else:
            kept_paths.setdefault(head, {})[path] = size
    def keep(item: dict) -> bool:
        if spec["filter"] == "all":
            return True
        if item["class"] == "job-cache-subdir":
            return bool(CLEAN_JOB_REGENERABLE.match(os.path.basename(item["path"])))
        return item["class"] in ("job-clone-regenerable", "job-clone-root")  # a clone is listed only once its (shortened) window passed
    if deadline is not None and time.monotonic() >= deadline:
        out["incomplete"] = "dry-run-budget"
        return out
    try:
        clones = reap_clone_roots()
        live_ids, live_idle = reap_live_snapshot()
        table = reap_process_table() if dry_run else None
    except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
        out["incomplete"] = "job-sweep-unavailable:" + reap_named(error)
        return out
    ctx = {"run": run_id, "clones": shared, **({"table": table, "git": {}, "sizeBudget": 20} if dry_run else {})}  # a removal sizes with the engine's own budget
    if dry_run and deadline is not None:
        ctx["hardDeadline"] = deadline
    with db() as conn:
        jobs = rows(conn, "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled','interrupted') ORDER BY finished_at")
        # One snapshot of what unfinished jobs claim, for this rung's whole sweep: each job's blocker check re-scanned every
        # unfinished job (~2,400 scans, ~145 s, so a dry rung ran out of time before looking at one job; 2026-12-02). A claim
        # made after this snapshot is still refused: removal asks reap_authority, on fresh records, before anything goes.
        try:
            with reap_escalated(windows, spec["pinned"] or None, spec["keepUnsaved"]):  # the rung's own pin window, as each check had
                blockers = reap_blocker_index(conn)
        except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
            out["incomplete"] = "job-sweep-unavailable:" + reap_named(error)
            return out
    # Only jobs that still hold something: a cache folder, a named clone, or a declared worktree on disk. Thousands of finished jobs
    # hold nothing; walking them oldest first spent the whole time budget before reaching the recent jobs that hold the space
    # (0.24.4: 4,600 jobs, `job-sweep-time-limit` with 0 jobs looked at, 10 GB of concluded jobs' folders kept).
    holding = {job_id for _, ids in clones for job_id in ids}
    try:
        cached = {e.name for e in os.scandir(reap_cache_root()) if e.is_dir(follow_symlinks=False) or e.is_symlink()}
    except OSError:
        cached = None  # unreadable: look at every job, as before
    if cached is not None:
        present = []
        for job in jobs:
            if deadline is not None and time.monotonic() >= deadline:
                out["incomplete"] = "dry-run-budget"
                return out
            if job["id"] in cached or job["id"] in holding or any(os.path.lexists(p) for p in reap_declared_paths(job) if p):
                present.append(job)
        jobs = present
    jobs.sort(key=lambda j: -(clean_numeric(j.get("finished_at")) or 0))  # newest first: the recent jobs hold the space
    limit = CLEAN_JOB_SECONDS // 3 if dry_run else CLEAN_JOB_SECONDS   # a dry run only estimates
    for job in jobs:
        now_mono = time.monotonic()
        if deadline is not None and now_mono >= deadline:
            out["incomplete"] = "dry-run-budget"
            break
        if now_mono - started > limit:
            out["incomplete"] = f"job-sweep-time-limit:{limit}s"
            break
        if goal_met is not None and goal_met():
            break
        lock = None
        try:
            with reap_escalated(windows, spec["pinned"] or None, spec["keepUnsaved"]), db() as conn, reap_blocker_scope(conn, blockers):
                clock = reap_job_finished_clock(conn, job)
                if not clock or (now() - clock < spec["hours"] * 3600 and not reap_job_concluded(conn, job)):
                    continue
                blocker = reap_job_blocker(conn, job, live_ids, live_idle)
                if blocker:  # sized from the audit the tick last made (an estimate, never a walk): this is what the job holds back
                    cached = reap_audit_cached(conn, job)
                    kept(blocker, 1, sum(e.get("bytes") or 0 for e in (cached or {}).get("entries", []) if e.get("state") != "gone"))
                    continue
                items, notes = reap_job_items(job, clones, deadline=deadline, include_offloaded=False)
                for note in notes:
                    if note.startswith("scan incomplete:"):
                        out["incomplete"] = out["incomplete"] or f"job-scan-incomplete:{job['id']}"
                        kept("job-scan-incomplete", 1, 0)
                    elif note.startswith("unreadable:"):
                        out["incomplete"] = out["incomplete"] or f"job-cache-unreadable:{job['id']}"
                        kept("job-cache-unreadable", 1, 0)
                # Recompute each disposition on every rung. Only an identical, still non-disposable
                # listing may repeat a previous hold; never reuse a deletion proof or a live check.
                pending = []
                for item in items:
                    if item.get("ownership") == "job-cache-dir-offloaded" or not keep(item):
                        continue
                    key = ("job-hold", job["id"], item["path"], item.get("class"), item.get("retention"))
                    held_reason = clean_memo_get(key)
                    if held_reason and item.get("retention") != REAP_DISPOSABLE:
                        kept(held_reason, 1, 0)
                        out["repeatedHolds"] = out.get("repeatedHolds", 0) + 1
                    else:
                        pending.append(item)
                items = reap_output_order(pending)
                if not items:
                    continue
                if not dry_run:
                    lock = reap_job_lock(job["id"])
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        kept("reap-already-running", len(items), 0)
                        continue
                before = None if dry_run else clean_free()
                results, stopped = reap_sweep(items, "audit" if dry_run else "delete", ctx)
                after = None if dry_run else clean_free()
                out["jobs"] += 1
                out["changedJobs"] = out.get("changedJobs", 0) + int(any(r["outcome"] == "deleted" for r in results))
                out["items"] += len(results)
                for result in results:
                    if result.get("outcome") == "refused" and str(result.get("reason")).startswith("retention-preserved:") \
                            and result.get("retention") not in (None, REAP_DISPOSABLE):
                        key = ("job-hold", job["id"], result["path"], result["class"], result["retention"])
                        clean_memo_put(key, result["reason"])
                    size = result["bytes"] or 0
                    if result["outcome"] == "deleted":
                        out["removedPaths"][result["path"]] = size
                    elif result["outcome"] == "would-delete":
                        if result.get("ownership") != "job-cache-dir-offloaded":
                            out["candidatePaths"][result["path"]] = size
                    else:
                        kept(result["reason"] or result["outcome"], 1, size, result["path"])
                if not dry_run and any(r["outcome"] == "deleted" for r in results):
                    log_event(conn, "job.reaped_under_pressure", job["id"], "clean", {
                        "reclaimedBytes": shared.total({r["path"]: r["bytes"] for r in results if r["outcome"] == "deleted"}), "deleted": sum(1 for r in results if r["outcome"] == "deleted"),
                        "dfDeltaBytes": (after - before) if None not in (before, after) else None, "run": run_id, "rung": rung["name"]})
                if stopped:
                    out["stopped"] = stopped
                    break
        except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
            out["errors"].append({"clean": "finished-jobs", "job": job["id"], "error": str(error)[:200]})
        finally:
            if lock is not None:
                os.close(lock)
    out["removedBytes"] = shared.total(out["removedPaths"])
    for head, sizes in kept_paths.items():
        out["kept"][head]["bytes"] += shared.total(sizes)
    if dry_run:
        if deadline is not None and time.monotonic() >= deadline:
            out["incomplete"] = "dry-run-budget"
        out["candidateBytes"] = clean_preview_bytes([], out["candidatePaths"], shared=shared)
    return out


def clean_blockers(entries: list[dict], jobs: dict | None = None, *, include_overflow: bool = True, shared: ReapReport | None = None) -> list[dict]:
    """What keeps the most bytes, by reason: the top ten, so a pass that frees nothing says why. `jobs` is the job sweep's own view
    ({reason: {"items", "bytes"}}): a job it could not touch counts once, with the bytes its last audit sized. Overflow-volume
    entries (`overflow-retention`) live on the external overflow drive, not the system disk, so full/steady passes exclude them
    from internal-disk blockers while `--only overflow-retention` keeps them."""
    totals, groups = {}, {}
    for entry in entries:
        if "keep" in entry:
            if not include_overflow and entry.get("name") == "overflow-retention":
                continue
            head = entry["keep"].split(":")[0].split(";")[0]
            found = totals.setdefault(head, {"reason": head, "items": 0, "bytes": 0})
            found["items"] += 1
            groups.setdefault(head, []).append(entry)
    for head, found in groups.items():
        totals[head]["bytes"] = clean_total(found, shared)
    for head, held in (jobs or {}).items():
        found = totals.setdefault("job:" + head, {"reason": "job:" + head, "items": 0, "bytes": 0})
        found["items"] += held["items"]
        found["bytes"] += held["bytes"]
    return sorted(totals.values(), key=lambda b: (-b["bytes"], -b["items"]))[:10]


CLEAN_DONE = ("cleaned", "removed", "worktree-entry-forgotten")


def clean_entry_key(entry: dict) -> str:
    if entry.get("kind") == "temp-file-batch":
        return f"temp-file-batch:{entry.get('path')}:{entry.get('idleHours')}"
    return entry.get("path") or (entry["name"] + ":" + str(entry.get("command")))


def clean_archive_window_reset(previous: dict, entry: dict) -> bool:
    """The unsaved-work rung restores longer waits. Its age check alone cannot undo an
    earlier emergency decision. A new safety refusal always supersedes a preview."""
    if previous["name"] != entry["name"]:
        return False
    if entry.get("quietGate") == "output":
        field = "idleHours" if entry.get("detached") else "regenQuietHours"
    elif entry.get("quietGate") == "worktree":
        field = "worktreeQuietHours"
    else:
        return False
    return field in previous and field in entry and previous[field] < entry[field]


def clean_preview_bytes(entries, job_paths: dict, include_overflow: bool = False, shared: ReapReport | None = None) -> int:
    """An eligible job or worktree already includes its output. Count each outermost folder once, and once what they share
    (`shared`), without treating a loose-file batch as the entire temp directory."""
    paths, batches, total = dict(job_paths), {}, 0
    for entry in entries:
        if entry["name"] == "overflow-retention" and not include_overflow:
            continue
        path = entry.get("path")
        if entry["kind"] == "temp-file-batch":
            batches[path] = max(batches.get(path, 0), entry["bytes"])  # overlapping idle windows at one temp root
        elif path:
            paths[path] = entry["bytes"]
        else:
            total += entry["bytes"]
    return total + sum(batches.values()) + (shared or ReapReport()).total(
        {path: size for path, size in paths.items() if not any(str(p) in paths for p in Path(path).parents)})


def clean_ladder_start(rungs: list) -> int:
    """The position in `rungs` where the last automatic pass ran out of time, else 0."""
    try:
        with db() as conn:
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_LADDER_CURSOR,))
        value = json.loads(stored["value"]) if stored else {}
        fresh = 0 <= now() - float(value["at"]) < CLEAN_LADDER_CURSOR_HOURS * 3600
        return rungs.index(value["rung"]) if fresh and type(value["rung"]) in (int, str) else 0   # `true` and 2.0 equal a rung, and are none
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, sqlite3.Error, OSError, HostError):
        return 0


def clean_ladder_save(rung, errors: list) -> None:
    try:
        with db() as conn:
            if rung is None:
                conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_LADDER_CURSOR,))
            else:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_LADDER_CURSOR, json.dumps({"rung": rung, "at": now()})))
    except (sqlite3.Error, OSError, HostError) as error:
        errors.append({"clean": "auto", "error": f"ladder-cursor-write: {error}"})


def clean_pass(dry_run: bool, deep: bool = False, only: list | None = None, report: bool = True, policy: dict | None = None,
               escalate: bool | None = None, steady: bool = False, *, exact_path: str | None = None) -> dict:
    CLEAN_MEMO.data = {}
    try:
        if exact_path is not None:
            if not only or len(only) != 1 or only[0] not in CLEAN_EXACT_RULES or steady or deep:
                raise HostError("--exact-path requires a single --only rule: " + ", ".join(CLEAN_EXACT_RULES))
            clean_memo_put("exact-path", (exact_path, clean_exact_identity(exact_path)))
        clean_memo_put("dry-run", dry_run)
        out = clean_pass_run(dry_run, deep, only, report, policy, escalate, steady)
        if exact_path is not None and not out["items"]:
            raise HostError("exact-path:not-discovered-by-rule")
        return out
    finally:
        CLEAN_MEMO.data = None


def clean_pass_run(dry_run: bool, deep: bool, only: list | None, report: bool, policy: dict | None, escalate: bool | None, steady: bool) -> dict:
    if not dry_run:
        return clean_ladder_run(False, deep, only, report, policy, escalate, steady)
    policy = policy if policy is not None else load_policy()
    budget = clean_numeric(policy.get("_dryRunSeconds", CLEAN_DRY_RUN_SECONDS))
    if not budget or not 0 < budget < float("inf"):
        raise HostError("dry-run budget must be positive")
    previous = getattr(REAP_PROBE, "cleanDeadline", None)
    try:
        deadline = REAP_PROBE.cleanDeadline = time.monotonic() + budget
        out = clean_ladder_run(True, deep, only, report, policy, escalate, steady)
        if time.monotonic() >= deadline or out.get("uncheckedRules"):
            out.update(truncated=True, budgetReached=True, dryRunBudgetSeconds=budget)
        return out
    finally:
        REAP_PROBE.cleanDeadline = previous


def clean_ladder_run(dry_run: bool, deep: bool, only: list | None, report: bool, policy: dict | None, escalate: bool | None, steady: bool) -> dict:
    """Free space until the measured low watermark is reached. The routine rules run first, largest candidate first; when they cannot
    reach the goal the pass climbs the ladder (CLEAN_RUNGS), re-planning with each rung's wider windows, and stops at the first rung that
    reaches it. A dry run shares one budget across all stages and removes nothing. `steady` is the quiet pass below the high watermark: it ignores the goal
    and removes only what is long idle (CLEAN_STEADY_NAMES). The policy key `_ladderSeconds` (set by the automatic pass only) bounds the climb: no further rung is begun
    after it, and the next such pass goes on with that rung. The result says what each rung found and freed, what was really removed,
    the net change of free space and the folders that keep the most bytes, by reason."""
    if only is not None and not only:
        raise HostError("no clean targets named", "omit the target list for all of them: " + ", ".join(CLEAN_NAMES))
    unknown = sorted(set(only or ()) - set(CLEAN_NAMES))
    if unknown:
        raise HostError(f"unknown clean targets: {', '.join(unknown)}", "targets: " + ", ".join(CLEAN_NAMES))
    chosen, errors, skipped = set(only or CLEAN_NAMES), [], []
    if "dev-tool-caches" in chosen:
        chosen.update(spec["native"] for spec in CLEAN_DEV_TOOL_CACHES if spec.get("native"))
    policy = policy if policy is not None else load_policy()
    high, low = clean_goals(policy)
    started, waiting, seconds = time.monotonic(), None, policy.get("_ladderSeconds")
    dry_deadline = getattr(REAP_PROBE, "cleanDeadline", None) if dry_run else None
    disk = clean_disk()
    initial = clean_occupancy(disk, low)
    rungs = [CLEAN_STEADY] if steady else clean_ladder(policy, escalate)
    if seconds is not None and not steady and initial["goalMet"] is False:   # a goal that is met or unknown never begins above the routine rules
        rungs = rungs[clean_ladder_start(rungs):]
    tools = {t["name"] for t in CLEAN_TOOLS} | {f["name"] for f in CLEAN_FOLDERS}
    run_id = uuid.uuid4().hex[:12]
    merged, decisions, first_eligible = {}, {}, {}  # reporting only, never inputs to clean_act
    reports, attempted, jobs_kept, stopped = [], {}, {}, None
    preview, job_paths, preview_bytes = [], {}, 0
    include_overflow = chosen == {"overflow-retention"}
    removed_total, current, sizes, last_entries = 0, initial, {}, []
    shared = ReapReport(eager=not dry_run)  # every total of this pass counts data that several items share once
    removed_paths, removed_other = {}, 0
    for position, rung_id in enumerate(rungs):
        if position and not steady and (current["goalMet"] is not False or stopped):
            break  # the goal is reached (or cannot be measured: then nothing is escalated on a guess): the rest of the ladder is not planned
        if dry_deadline is not None and time.monotonic() >= dry_deadline:
            waiting = rung_id
            break
        if position and seconds is not None and time.monotonic() - started >= seconds:
            waiting = rung_id
            break
        rung = clean_emergency(clean_profile(policy, rung_id), policy, current)
        names = chosen if rung["tools"] else {n for n in chosen if n not in tools}
        if steady:
            names &= set(CLEAN_STEADY_NAMES)
        days = rung["worktreeHours"] / 24
        try:
            with clean_budget_share(CLEAN_DRY_PLAN_SHARE):
                entries = clean_plan(names, deep, errors, skipped, days, rung["projectHours"], rung)
        except (CLEAN_DRY_LIMIT, ReapRefused):
            if dry_deadline is None or time.monotonic() < dry_deadline:
                raise
            waiting = rung_id   # no unfinished proof from this rung is counted as eligible
            break
        exact = clean_memo_get("exact-path")
        if exact is not None:
            entries = [e for e in entries if e.get("path") == exact[0] and e.get("exactIdentity") == exact[1] and e["kind"] == "debris"]
            if errors:
                raise HostError("exact-path:discovery-incomplete: " + str(errors[0])[:200])
        for entry in entries:
            prior = attempted.get(clean_entry_key(entry))
            if prior is not None and "keep" not in entry:
                entry["keep"] = prior.get("keep") or "attempted-earlier-this-pass"
            entry["sizePaths"] = list(entry.get("paths") or [])
            if (not dry_run and "keep" in entry) or str(entry.get("keep")).startswith("job-folder"):
                entry["paths"] = []  # never size job folders, or retained candidates during an actual removal
        to_size = []
        for entry in entries:  # a folder sized for an earlier rung is not walked again
            known = sizes.get(clean_entry_key(entry))
            if known and entry["paths"]:
                entry["paths"], (entry["bytes"], entry["sizeComplete"]) = [], known
                if not known[1] and entry.get("kind") != "tool-cache":
                    entry.setdefault("keep", "size-incomplete")
            elif entry["paths"]:
                to_size.append(entry)
            elif entry.get("kind") == "temp-file-batch":
                entry["sizeComplete"] = True
            else:
                entry["bytes"], entry["sizeComplete"] = known or (0, True)
        if dry_run:
            to_size.sort(key=lambda e: "keep" in e)   # when the time runs out, know what would go before what stays
        clean_size_all(to_size, shared, deadline=dry_deadline)
        sizes.update({clean_entry_key(e): (e["bytes"], e["sizeComplete"]) for e in to_size})
        clean_tool_thresholds(entries)
        clean_apply_tool_prune_skips(entries)
        entries.sort(key=lambda e: ("keep" in e, -e["bytes"]))
        last_entries = entries
        found = []
        for entry in entries:
            key = clean_entry_key(entry)
            decision = {k: entry[k] for k in ("name", "keep", "idleHours", "idleDays", "regenQuietHours", "worktreeQuietHours",
                                               "quietGate", "quietUntil", "quietNotBefore") if k in entry}
            decisions.setdefault(key, []).append({"rung": rung_id, **decision})
            if "keep" not in entry and key not in first_eligible:
                first_eligible[key] = rung_id
                found.append(entry)
            if key in attempted:
                continue  # a real refusal or failure is as definitive as a success
            previous = merged.get(key)
            if previous and rung["archive"] and clean_archive_window_reset(previous, entry):
                continue
            merged[key] = entry
        report_rung = {"rung": rung_id, "name": rung["name"], "candidates": len(found),
                       "candidateBytes": clean_total(found, shared), "done": 0, "removedBytes": 0, "freedBytes": None, "goalMet": None}
        free_before, rung_paths, rung_other = None if dry_run else clean_free(), {}, 0
        sweeps = rung["job"] is not None and "finished-jobs" in chosen
        act = not dry_run and (steady or (initial["goalMet"] is not True and current["goalMet"] is not True))
        if act and (sweeps or any("keep" not in e for e in entries)):
            # An automatic pass planned for minutes: it waits for another worker's sweep instead of throwing that plan away. Every folder is
            # proved again right before it goes, however long this took.
            with reap_cleanup_owner("clean", **({"wait": CLEAN_OWNER_WAIT_SECONDS} if seconds is not None else {})):
                if not steady:
                    current = clean_occupancy(clean_disk(), low)
                small_temp_eligible = sum(1 for e in entries if "keep" not in e and clean_entry_key(e) not in attempted and clean_is_small_temp_dir(e))
                batch_small_temp = small_temp_eligible >= CLEAN_SMALL_TEMP_DIR_BATCH_MIN
                small_temp_started = None
                small_temp_table = None
                small_temp_table_at = 0.0
                for entry in entries:
                    key = clean_entry_key(entry)
                    if (not steady and current["goalMet"] is True) or "keep" in entry or key in attempted:
                        continue
                    is_small_temp = batch_small_temp and clean_is_small_temp_dir(entry)
                    if is_small_temp:
                        mono = time.monotonic()
                        if small_temp_started is None:
                            small_temp_started = mono
                        elif mono - small_temp_started >= CLEAN_SMALL_TEMP_DIR_SECONDS:
                            entry["keep"] = "deferred:temp-dir-budget"
                            continue
                        if small_temp_table is None or mono - small_temp_table_at >= CLEAN_SMALL_TEMP_DIR_TABLE_TTL:
                            small_temp_table = reap_process_table()
                            small_temp_table_at = mono
                        entry["_tempTable"] = small_temp_table
                    attempted[key] = merged[key] = entry
                    entry["attemptedRung"] = rung_id
                    try:
                        clean_act(entry, run_id, days)
                    except ReapRefused as refusal:
                        entry["keep"] = str(refusal)
                        clean_remember_refusal(entry, entry["keep"])
                    except OSError as error:
                        entry["keep"] = clean_os_refusal(error)
                    if entry.get("outcome") == "refused" and entry.get("reason"):
                        entry["keep"] = entry["reason"]  # the filesystem or a last look said no: kept, with the cause, not an error
                        clean_remember_refusal(entry, entry["keep"])
                    if entry.get("outcome") in CLEAN_DONE:
                        report_rung["done"] += 1
                        if "removedBytes" in entry:
                            rung_other += entry["removedBytes"]  # a tool's own prune: what its cache shrank by
                        else:
                            rung_paths[key] = entry.get("bytes") or 0
                    if entry.get("stopped"):
                        stopped = entry["stopped"]
                        held = getattr(REAP_CLEANUP_OWNER, "held", None)
                        if held:
                            held["stopped"] = stopped
                        break
                    if not steady:
                        current = clean_occupancy(clean_disk(), low)
                if sweeps and not stopped and (steady or current["goalMet"] is not True):
                    swept = clean_job_sweep(rung, False, run_id, None if steady else (lambda: clean_occupancy(clean_disk(), low)["goalMet"] is True), shared)
                    report_rung["done"] += swept.get("changedJobs", 0)
                    rung_paths.update(swept["removedPaths"])
                    report_rung["jobs"] = {k: swept[k] for k in ("jobs", "items", "removedBytes", "incomplete")}
                    errors.extend(swept["errors"])
                    jobs_kept = swept["kept"]
                    stopped = swept["stopped"] or stopped
                    if not steady:
                        current = clean_occupancy(clean_disk(), low)
        elif dry_run and sweeps:
            swept = clean_job_sweep(rung, True, run_id, shared=shared, deadline=dry_deadline)
            report_rung["jobs"] = {k: swept[k] for k in ("jobs", "items", "candidateBytes", "incomplete")}
            job_paths.update(swept["candidatePaths"])
            errors.extend(swept["errors"])
            jobs_kept = swept["kept"]
        if "jobs" in report_rung and swept.get("repeatedHolds"):
            report_rung["jobs"]["repeatedHolds"] = swept["repeatedHolds"]
        if dry_run:
            preview.extend(found)
            cumulative = clean_preview_bytes(preview, job_paths, include_overflow, shared)
            report_rung["candidateBytes"] = max(0, cumulative - preview_bytes)
            preview_bytes = max(preview_bytes, cumulative)
        free_after = None if dry_run else clean_free()
        report_rung["freedBytes"] = None if dry_run or None in (free_before, free_after) else free_after - free_before
        report_rung["removedBytes"] = shared.total(rung_paths) + rung_other
        removed_paths.update(rung_paths)
        removed_other += rung_other
        removed_total = shared.total(removed_paths) + removed_other
        report_rung["goalMet"] = None if steady else (initial["goalMet"] if dry_run else clean_occupancy(clean_disk(), low)["goalMet"])
        reports.append(report_rung)
        if dry_run and clean_memo_get("unchecked"):
            waiting = rung_id   # a partial plan: the wider rungs would only repeat it
            break
    if seconds is not None and not dry_run and not steady:
        clean_ladder_save(waiting, errors)
    if not dry_run and not steady and waiting is None and clean_occupancy(clean_disk(), low)["goalMet"] is not True:
        last_keys = {clean_entry_key(e) for e in last_entries}
        sized = [e for key, e in merged.items() if key in last_keys and key not in sizes and "keep" in e and e.get("sizePaths")
                 and not str(e["keep"]).startswith("job-folder")]
        for entry in sized:
            entry["paths"] = entry["sizePaths"]
        clean_size_all(sized, shared)  # size only reported blockers still present on the last rung
        for entry in sized:
            entry["paths"] = []
    dedupe_out = compress_out = None
    if CLEAN_DEDUPE_NAME in chosen and not stopped and (dry_run or steady or current["goalMet"] is not True):
        try:
            dedupe_out = clean_dedupe(chosen, dry_run, policy, deadline=dry_deadline)
        except CLEAN_DRY_LIMIT:
            dedupe_out = {"name": CLEAN_DEDUPE_NAME, "incomplete": "dry-run-budget", "files": 0, "bytes": 0, "errors": []}
    if CLEAN_COMPRESS_NAME in chosen and not stopped:
        compress_out = clean_compress(chosen, dry_run, policy, deadline=dry_deadline)
    if not dry_run:
        clean_forget_refusals()
    for key, entry in merged.items():
        entry["firstEligibleRung"] = first_eligible.get(key)
        entry["rungDecisions"] = decisions[key]
    all_entries = sorted(merged.values(), key=lambda e: ("keep" in e, -(e.get("bytes") or 0)))
    after = disk if dry_run else clean_disk()
    final = clean_occupancy(after, low)
    done = [e for e in all_entries if e.get("outcome") in CLEAN_DONE]
    failed = [e for e in all_entries if e.get("outcome") and e not in done and "keep" not in e]
    candidates = [e for e in all_entries if "keep" not in e]
    candidate_bytes = clean_preview_bytes(candidates, job_paths, include_overflow, shared) if dry_run else clean_total(candidates, shared)
    freed = None if dry_run or not (disk and after) else after["freeBytes"] - disk["freeBytes"]
    out = {"dryRun": dry_run, "deep": deep, "mode": CLEAN_STEADY if steady else ("ladder" if len(rungs) > 1 else "routine"), "disk": disk,
           "cleanAtPercent": high, "cleanToPercent": low,
           "initialOccupancy": initial, "finalOccupancy": final,
           "remainingBytes": final["remainingBytes"], "goalMet": final["goalMet"],
           "summary": {"candidates": len(candidates), "candidateBytes": candidate_bytes,
                       "kept": len(all_entries) - len(candidates), "done": len(done), "failed": len(failed),
                       "keptReasons": dict(sorted(Counter(e["keep"].split(":")[0] for e in all_entries if "keep" in e).items())),
                       "removedBytes": None if dry_run else removed_total, "freedBytes": freed,
                       "freedNote": ("removed more than the volume gained: other writers used the space meanwhile" if freed is not None and removed_total > 0 and freed < removed_total * 0.5
                                     else "nothing was removed; free space fell because other programs wrote" if freed is not None and freed < 0 and not removed_total else None)},
           "rungs": reports, "topBlockers": clean_blockers(all_entries, jobs_kept, include_overflow=(only is not None and "overflow-retention" in chosen), shared=shared),
           "byRule": clean_by_rule(all_entries, sorted(chosen), shared),
           "items": [clean_shown(e) for e in all_entries], "skippedRepos": skipped,
           "errors": errors + [{"clean": e["name"], "path": clean_tilde(e.get("path") or ""), "error": e["outcome"], "reason": e.get("reason")} for e in failed]}
    if dedupe_out is not None:
        out["dedupe"] = dedupe_out
        if dedupe_out.get("incomplete"):
            out["incomplete"] = dedupe_out["incomplete"]
        # The automatic receipt reads top-level errors. Keep discovery failures visible there too.
        out["errors"].extend(e for e in dedupe_out.get("errors", []) if e.get("error", "").startswith(
            ("discovery-incomplete:", "discovery-cursor-", "invalid-discovery-cursor")))
    if compress_out is not None:
        out["compress"] = compress_out
    if not dry_run:
        out["diskAfter"] = after
    if stopped:
        out["stopped"] = stopped
    if dry_run and clean_memo_get("unchecked"):
        out["uncheckedRules"] = sorted(clean_memo_get("unchecked"))
        out.setdefault("incomplete", "dry-run-budget")
    if waiting is not None:
        out["nextRung"] = CLEAN_RUNGS[waiting] if isinstance(waiting, int) else str(waiting)
    if report:
        try:
            clean_budget_check()
            out["report"] = clean_inventory()
        except CLEAN_DRY_LIMIT:
            out["report"] = []
    return out


# ---- clone-dedupe ---------------------------------------------------------------------------------------------------------------
# Agent jobs often check out the same repository again and again; each copy holds the same large tracked files. On APFS a clone
# shares the blocks of its source until either is written, so replacing a duplicate with a clone of its twin frees the space while
# every path keeps its exact bytes, mode and times and stays independently writable. Nothing is deleted. Executables and Mach-O
# files are never touched (rewriting code changes how macOS validates it; 2026-10-30 compressed binaries were SIGKILLed), nor
# anything under .git, a symlink, a hard-linked file, or a file changed in the last six hours. A running job's folder is never
# entered. macOS only: require an exclusive native clone, never an overwriting copy.
CLEAN_DEDUPE_NAME = "dedupe-clones"
CLEAN_DEDUPE_MIN_BYTES = 256 * 1024
CLEAN_DEDUPE_MIN_AGE_SECONDS = 6 * 3600
CLEAN_DEDUPE_LIVE = ("running", "starting")
CLEAN_DEDUPE_TEMP = ".trimreaper-clone"
CLEAN_DEDUPE_MACHO = frozenset({b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
                                b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xbe\xba\xfe\xca"})


CLEAN_DEDUPE_DEP_NAMES = frozenset({"node_modules", ".pnpm-store"})
CLEAN_DEDUPE_DEP_MIN_BYTES = 16 * 1024          # dependency trees are mostly small files: 7 of 17 GB of duplicates were under 256 KB (2026-11-26)
CLEAN_DEDUPE_DEP_MAX_NLINK = 8                  # npm postinstall hardlink pairs inside node_modules (e.g. workerd/bin/workerd <-> @cloudflare/workerd-*/bin/workerd)
CLEAN_DEDUPE_DEP_MIN_AGE_SECONDS = 30 * 60      # an installer finishes writing long before this; the swap re-checks inode, size, mtime and hash
CLEAN_DEDUPE_COORD_IDLE = ("done", "failed", "cancelled", "interrupted", "parked", "blocked")
CLEAN_DEDUPE_DEP_SECONDS = 60
CLEAN_DEDUPE_PASS_SECONDS = 90  # mixed passes yield the cleanup lease between files; a dedicated run remains exhaustive
CLEAN_DEDUPE_CURSOR = "clean:dedupe-next-v1"  # one bounded list of numeric offsets, never a path or permission
CLEAN_DEDUPE_DEP_CURSOR = "clean:dedupe-discovery-v1"  # base and at most five directory ordinals
CLEAN_DEDUPE_READ = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW_ANY", os.O_NOFOLLOW)


def clean_dedupe_in_deps(path: str) -> bool:
    """True when the file sits inside a package-manager dependency tree (`node_modules`)."""
    return any(part in CLEAN_DEDUPE_DEP_NAMES for part in Path(path).parts[:-1])


def clean_dedupe_clonefile(source, target: str, parent=None) -> bool:
    """Both native calls fail on EEXIST. Dedupe pins the source and target directory; compression passes paths."""
    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        fn = libc.clonefile if parent is None else libc.fclonefileat
    except (OSError, AttributeError):
        return False
    args = (os.fsencode(source), os.fsencode(target), 0x0001) if parent is None else (source, parent, os.fsencode(target), 0)
    if fn(*args) != 0:
        error = ctypes.get_errno()
        raise OSError(error, f"clonefile failed: {os.strerror(error)}")
    return True


def clean_dedupe_clone(source, target: str, parent=None) -> None:
    """No cp fallback: it can overwrite an unrelated file or silently make a physical copy."""
    if os.uname().sysname != "Darwin":
        raise OSError("APFS clones need macOS")
    if not clean_dedupe_clonefile(source, target, parent):
        raise OSError("exclusive APFS clone unavailable")


def clean_dedupe_candidate(path: str, at: float):
    """The file's lstat when it may be cloned over, else None."""
    base = os.path.basename(path)
    if reap_is_git(base) or reap_protected(base) or path.endswith(CLEAN_DEDUPE_TEMP):
        return None
    if path.lower().endswith(CLEAN_COMPRESS_DB_SUFFIXES) and any(
            os.path.lexists(path + side) for side in CLEAN_COMPRESS_DB_SIDECARS):
        return None  # a database with a live write-ahead log or journal is still in use
    try:
        info = os.lstat(path)
    except OSError:
        return None
    deps = clean_dedupe_in_deps(path)
    floor = CLEAN_DEDUPE_DEP_MIN_BYTES if deps else CLEAN_DEDUPE_MIN_BYTES
    quiet = CLEAN_DEDUPE_DEP_MIN_AGE_SECONDS if deps else CLEAN_DEDUPE_MIN_AGE_SECONDS
    # Inside package-manager dependency trees (`node_modules`), APFS clonefile preserves Mach-O code signatures
    # and execution (unlike transparent compression); allow plain executable/Mach-O binaries and co-located
    # hardlink pairs (e.g. Cloudflare `workerd`), while still forbidding setuid/setgid/sticky bits and keeping
    # the stricter non-code / nlink==1 contract everywhere outside dependency trees.
    mode_bad = bool(info.st_mode & 0o7000) if deps else bool(info.st_mode & 0o7111)
    nlink_bad = not (1 <= info.st_nlink <= CLEAN_DEDUPE_DEP_MAX_NLINK) if deps else (info.st_nlink != 1)
    if (not stat.S_ISREG(info.st_mode) or info.st_size < floor or nlink_bad or mode_bad
            or info.st_uid != os.getuid() or getattr(info, "st_flags", 0) or at - max(info.st_mtime, info.st_ctime) < quiet):
        return None
    try:
        with os.fdopen(os.open(path, CLEAN_DEDUPE_READ), "rb") as handle:
            if not os.path.samestat(info, os.fstat(handle.fileno())) or (not deps and handle.read(4) in CLEAN_DEDUPE_MACHO):
                return None
    except OSError:
        return None
    return info


def clean_dedupe_held(path: str) -> bool:
    """True when any process holds `path` open, or when the open-handle probe cannot prove it closed (fail closed)."""
    try:
        return clean_compress_held(path)
    except ReapRefused:
        return True


def clean_dedupe_private_bytes(path: str):
    """Bytes of this file that no other file shares (APFS ATTR_CMNEXT_PRIVATESIZE), or None when it cannot be read. A file that is
    already a clone of its twin has 0 private bytes: cloning it again frees nothing (2026-10-30: re-cloning shared files reported
    30 GB saved while the disk gained 3.8 GB)."""
    if os.uname().sysname != "Darwin":
        return None
    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        # struct attrlist {u_short bitmapcount; u_int16_t reserved; attrgroup_t common, vol, dir, file, fork}: ATTR_BIT_MAP_COUNT 5,
        # the extended common group (FSOPT_ATTR_CMN_EXTENDED) asks for ATTR_CMNEXT_PRIVATESIZE (0x8) in the fork slot.
        attrs = ctypes.create_string_buffer(struct.pack("<HHIIIII", 5, 0, 0, 0, 0, 0, 0x00000008))
        buf = ctypes.create_string_buffer(64)
        if libc.getattrlist(os.fsencode(path), attrs, buf, 64, 0x1 | 0x20) != 0:  # FSOPT_NOFOLLOW | FSOPT_ATTR_CMN_EXTENDED
            return None
        return struct.unpack_from("<Iq", buf.raw, 0)[1]
    except (OSError, AttributeError, struct.error):
        return None


def clean_dedupe_walk(roots: list, at: float, skip_roots=(), expired=None, cursor=None):
    """Preorder traversal. Resume by ordinal, not path: even a stale hint can only skip work, never admit it."""
    skips = {reap_fold(reap_canon(r)) for r in skip_roots if r}
    start = tuple(cursor or ())
    position = cursor if cursor is not None else []

    def walk(folder, device, prefix):
        if len(prefix) > REAP_MAX_DEPTH or (expired and expired()):
            return
        try:
            fd = os.open(folder, REAP_ROOT_FLAGS)
            try:
                if os.fstat(fd).st_dev != device:
                    return
                names = sorted(os.listdir(fd))
            finally:
                os.close(fd)
        except OSError:
            return
        offset = start[len(prefix)] if len(start) > len(prefix) and start[:len(prefix)] == prefix else 0
        for i in range(offset, len(names)):
            if expired and expired():
                return
            name = names[i]
            if reap_is_git(name) or reap_protected(name):
                continue
            full = os.path.join(folder, name)
            if reap_fold(full) in skips:
                continue
            position[:] = (*prefix, i)
            try:
                info = os.lstat(full)
            except OSError:
                continue
            if info.st_dev != device:
                continue
            if stat.S_ISDIR(info.st_mode):
                yield from walk(full, device, (*prefix, i))
            elif stat.S_ISREG(info.st_mode):
                candidate = clean_dedupe_candidate(full, at)
                if expired and expired():
                    return
                if candidate is not None and candidate.st_dev == device:
                    position[:] = (*prefix, i + 1)
                    yield full, candidate

    for index, root in enumerate(sorted(roots)):
        if start and index < start[0]:
            continue
        if expired and expired():
            return
        if reap_fold(root) in skips or reap_canon(root) != root or any(reap_protected(p) or reap_is_git(p) for p in Path(root).parts):
            continue
        try:
            device = os.lstat(root).st_dev
        except OSError:
            continue
        yield from walk(root, device, (index,))


def clean_dedupe_hash(path) -> str:
    digest = hashlib.blake2b(digest_size=20)
    fd = os.dup(path) if isinstance(path, int) else os.open(path, CLEAN_DEDUPE_READ)
    with os.fdopen(fd, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            clean_budget_check()
            digest.update(block)
    return digest.hexdigest()


def clean_dedupe_roots(cache_root, scratch_root, statuses: dict, expired=None) -> list:
    """Job folders whose job is not live (a folder no job names is skipped), plus agent scratch."""
    roots = []
    if cache_root and os.path.isdir(cache_root) and not os.path.islink(cache_root):
        for name in sorted(os.listdir(cache_root)):
            if expired and expired():
                break
            full = os.path.join(cache_root, name)
            status = statuses.get(name)
            if status and status not in CLEAN_DEDUPE_LIVE and os.path.isdir(full) and not os.path.islink(full):
                roots.append(full)
    if scratch_root and os.path.isdir(scratch_root) and not os.path.islink(scratch_root):
        roots.append(scratch_root)
    return roots


def clean_dedupe_coord_roots(policy: dict | None, errors: list, expired=None) -> list:
    """Coordinator job folders (policy coordinatorRoots, `J-NNNN`) whose job the batch list command reports idle. A folder the list
    does not name, or an unreadable list, adds nothing: a live job's folder is never guessed at."""
    settings = clean_reclaim_settings(policy)
    command = settings.get("coordinatorJobListCommand")
    if not command:
        return []
    statuses = clean_coord_batch(list(command), True)
    if statuses is None:
        errors.append({"clean": CLEAN_DEDUPE_NAME, "error": "coordinator-job-list-unreadable"})
        return []
    roots = []
    for configured in settings["coordinatorRoots"]:
        base = clean_expand(configured)
        if not os.path.isdir(base) or os.path.islink(base):
            continue
        for entry in clean_scan(reap_canon(base), CLEAN_DEDUPE_NAME, errors):
            if expired and expired():
                return roots
            hit = statuses.get(entry.name.upper())
            if CLEAN_JOB_FOLDER.fullmatch(entry.name) and hit and hit[0] in CLEAN_DEDUPE_COORD_IDLE \
                    and entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                roots.append(entry.path)
    return roots


def clean_dedupe_dep_roots(errors: list, deadline=None, cursor=None, skip_roots=()) -> list:
    """Bounded dependency discovery. Revisit ancestors by ordinal, never by a saved path or eligibility decision."""
    found = []
    start = tuple(cursor or ())
    position = cursor if cursor is not None else []
    limit = time.monotonic() + CLEAN_DEDUPE_DEP_SECONDS
    deadline = limit if deadline is None else min(limit, deadline)

    def excluded(name):
        return reap_protected(name) or reap_is_git(name) or reap_fold(name) in ("fixture", "fixtures", "__fixtures__")

    def walk(folder, prefix):
        offset = start[len(prefix)] if len(start) > len(prefix) and start[:len(prefix)] == prefix else 0
        if time.monotonic() >= deadline:
            return False
        fd = None
        try:
            fd = os.open(folder, REAP_ROOT_FLAGS)
            if os.fstat(fd).st_dev != clean_home_device():
                return True
            if time.monotonic() >= deadline:
                return False
            with os.scandir(fd) as entries:
                for i, entry in enumerate(entries):
                    if time.monotonic() >= deadline:
                        return False
                    if i < offset:
                        continue
                    # If opening a single subtree consumes the slice, its next sibling still gets a turn.
                    position[:] = (*prefix, i + 1)
                    if excluded(entry.name) or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    path = os.path.join(folder, entry.name)
                    if not clean_local_root(path) or any(reap_inside_folded(path, s) for s in skip_roots):
                        continue
                    if entry.name in CLEAN_DEDUPE_DEP_NAMES:
                        found.append(path)
                    elif len(prefix) < 5 and entry.name not in ("target", "dist", ".next", ".open-next", "build"):
                        if not walk(path, (*prefix, i)):
                            return False
                        position[:] = (*prefix, i + 1)
        except OSError as error:
            clean_error_once(errors, {"clean": CLEAN_DEDUPE_NAME, "error": f"discovery-incomplete: base {prefix[0]}: {reap_named(error)}"})
        finally:
            if fd is not None:
                os.close(fd)
        return time.monotonic() < deadline  # even an empty final scandir may have overrun

    bases = reap_clone_bases()
    for index, (base, _) in enumerate(bases):
        if start and index < start[0]:
            continue
        folder = str(base)
        if time.monotonic() >= deadline:
            position[:] = [index]
            errors.append({"clean": CLEAN_DEDUPE_NAME, "error": f"discovery-incomplete: deadline at base {index}"})
            return found
        position[:] = [index + 1] if index + 1 < len(bases) else []
        if (any(excluded(p) for p in Path(folder).parts) or reap_canon(folder) != folder or not clean_local_root(folder)
                or any(reap_inside_folded(folder, s) for s in skip_roots)):
            continue
        if not walk(folder, (index,)):
            errors.append({"clean": CLEAN_DEDUPE_NAME, "error": f"discovery-incomplete: deadline at base {index}"})
            return found
    position.clear()
    return found


def clean_dedupe_metadata(fd: int, *, expected_nlink: int = 1):
    """Only plain files. Darwin may attach identical provenance to both; never discard a different attribute or ACL."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != expected_nlink or getattr(info, "st_flags", 0):
        return None
    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        ctypes.set_errno(0)
        acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
        if acl:
            libc.acl_free(ctypes.c_void_p(acl))
            return None
        if ctypes.get_errno() != errno.ENOENT:
            return None
        buf = ctypes.create_string_buffer(128)
        n = libc.flistxattr(fd, buf, len(buf), 0)
        if n == 0:
            return info.st_gid, None
        key = b"com.apple.provenance"
        if n != len(key) + 1 or buf.value != key:
            return None
        n = libc.fgetxattr(fd, key, buf, len(buf), 0, 0)
        return (info.st_gid, buf.raw[:n]) if 0 <= n <= len(buf) else None
    except (OSError, AttributeError):
        return None


def clean_dedupe_identity(info, nlink: int | None = None):
    """Full file identity against the scan. With `nlink`, a hard link whose siblings this pass is replacing one by one: each replacement
    lowers the link count and moves ctime, so the count expected now is compared and ctime left out."""
    if nlink is not None:
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode, nlink)
    return (*clean_compress_identity(info), info.st_mode)


def clean_dedupe_swap(source, target, scanned, digest, clone, held, expired, *, expected_nlink: int | None = None):
    """Pin the destination directory through exclusive creation, validation, rename and any cleanup."""
    folder, name = os.path.split(target)
    temp = '.' + uuid.uuid4().hex + CLEAN_DEDUPE_TEMP
    path = os.path.join(folder, temp)
    parent = reap_open_nofollow(folder)
    temp_fd = None
    published = False
    created = None
    nlink = 1 if expected_nlink is None else expected_nlink
    try:
        with os.fdopen(os.open(name, CLEAN_DEDUPE_READ, dir_fd=parent), 'rb') as old:
            info = os.fstat(old.fileno())
            if info.st_nlink != nlink or clean_dedupe_identity(info, expected_nlink) != clean_dedupe_identity(scanned, expected_nlink):
                return 'changed'
            # Nothing of this pass touches the file from here to the rename: any later content, mode, owner or xattr change moves its ctime.
            live = clean_dedupe_identity(info)
            metadata = clean_dedupe_metadata(old.fileno(), expected_nlink=nlink)
        if metadata is None:
            return 'metadataKept'
        if expired():
            return 'deferred'
        if clone is None:
            with os.fdopen(os.open(source, CLEAN_DEDUPE_READ), 'rb') as src:
                clean_dedupe_clone(src.fileno(), temp, parent)
        else:
            clone(source, path)  # injected test double follows the same exclusive-create contract
        # A failed create (including EEXIST) conveys no ownership, even if a file is now visible.
        created = os.lstat(temp, dir_fd=parent)
        temp_fd = os.open(temp, CLEAN_DEDUPE_READ, dir_fd=parent)
        if not os.path.samestat(created, os.fstat(temp_fd)):
            raise OSError('dedupe-temp-identity-changed')
        if clean_dedupe_metadata(temp_fd, expected_nlink=1) != metadata:
            return 'metadataKept'
        if expired() or clean_dedupe_hash(target) != digest or expired() or clean_dedupe_hash(temp_fd) != digest:
            return 'changed'
        if clean_compress_identity(os.fstat(temp_fd)) != clean_compress_identity(created):
            raise OSError('dedupe-temp-changed')
        os.fchmod(temp_fd, stat.S_IMODE(info.st_mode))
        os.utime(temp_fd, ns=(scanned.st_atime_ns, scanned.st_mtime_ns))
        ready = clean_compress_identity(os.fstat(temp_fd))
        if expired():
            return 'deferred'
        if held(target):
            return 'held'
        if expired():
            return 'deferred'
        if (not os.path.samestat(os.fstat(parent), os.lstat(folder)) or reap_canon(folder) != folder
                or clean_dedupe_identity(os.lstat(name, dir_fd=parent)) != live
                or clean_compress_identity(os.lstat(temp, dir_fd=parent)) != ready):
            return 'changed'
        os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        published = True
        return None
    finally:
        try:
            if temp_fd is not None and not published:
                if not os.path.samestat(created, os.fstat(temp_fd)) or not os.path.samestat(os.lstat(temp, dir_fd=parent), created):
                    raise OSError('dedupe-temp-identity-changed')
                os.unlink(temp, dir_fd=parent)
        finally:
            if temp_fd is not None:
                os.close(temp_fd)
            os.close(parent)


def clean_dedupe_run(roots: list, dry_run: bool, at: float | None = None, clone=None, held=None, skip_roots=(), deadline=None, cursor=None) -> dict:
    """Process matches as they arrive; keep one source per digest and never cache a verification between passes."""
    held = held or clean_dedupe_held
    result = {"name": CLEAN_DEDUPE_NAME, "dryRun": dry_run, "roots": len(roots), "files": 0, "bytes": 0, "errors": []}
    if os.uname().sysname != "Darwin":
        result["skipped"] = "APFS clones need macOS"
        return result
    at = time.time() if at is None else at
    def expired():
        if deadline is not None and time.monotonic() >= deadline:
            result["incomplete"] = "dedupe-time-limit"
            return True
        return False
    first, sources, pending_links = {}, {}, {}

    def process_inode(items):
        rep_target, rep_scanned = items[0]
        size = (rep_scanned.st_dev, rep_scanned.st_size)
        # Do not hash unique sizes. The second distinct inode promotes the first to a digest source.
        if size not in sources and size not in first:
            first[size] = (rep_target, rep_scanned.st_nlink)
            return
        group = sources.setdefault(size, {})
        if size in first:
            src_path, src_nlink = first.pop(size)
            try:
                group[clean_dedupe_hash(src_path)] = (src_path, src_nlink)
            except OSError as error:
                result['errors'].append({'path': clean_tilde(src_path), 'error': str(error)})
        if expired():
            return
        try:
            digest = clean_dedupe_hash(rep_target)
            if expired():
                return
            source, src_nlink = group.setdefault(digest, (rep_target, rep_scanned.st_nlink))
            if source == rep_target:
                return
            private = clean_dedupe_private_bytes(rep_target)
            if private == 0:
                result['alreadyShared'] = result.get('alreadyShared', 0) + 1
                return
            if expired():
                return
            if dry_run:
                with os.fdopen(os.open(source, CLEAN_DEDUPE_READ), 'rb') as src:
                    src_meta = clean_dedupe_metadata(src.fileno(), expected_nlink=src_nlink)
                if src_meta is None:
                    result['metadataKept'] = result.get('metadataKept', 0) + 1
                    return
                for link_path, link_stat in items:
                    with os.fdopen(os.open(link_path, CLEAN_DEDUPE_READ), 'rb') as dst:
                        if clean_dedupe_metadata(dst.fileno(), expected_nlink=link_stat.st_nlink) != src_meta:
                            result['metadataKept'] = result.get('metadataKept', 0) + 1
                            return
                result['files'] += len(items)
                result['bytes'] += rep_scanned.st_size if private is None else private
                return
            multi = len(items) > 1
            if multi:
                for link_path, _ in items:
                    if expired():
                        result['deferred'] = result.get('deferred', 0) + 1
                        return
                    if held(link_path):
                        result['held'] = result.get('held', 0) + 1
                        return
            swapped = 0
            for idx, (link_path, link_stat) in enumerate(items):
                expected_nlink = (rep_scanned.st_nlink - idx) if multi else None
                reason = clean_dedupe_swap(source, link_path, link_stat, digest, clone, held, expired, expected_nlink=expected_nlink)
                if reason:
                    result[reason] = result.get(reason, 0) + 1
                    break
                swapped += 1
            if swapped:
                result['files'] += swapped
                if swapped == len(items):
                    result['bytes'] += rep_scanned.st_size if private is None else private
        except (OSError, ReapRefused) as error:
            result['errors'].append({'path': clean_tilde(rep_target), 'error': str(error)})

    for target, scanned in clean_dedupe_walk(roots, at, skip_roots=skip_roots, expired=expired, cursor=cursor):
        if expired():
            break
        if scanned.st_nlink > 1:
            ino_key = (scanned.st_dev, scanned.st_ino)
            bucket = pending_links.setdefault(ino_key, [])
            bucket.append((target, scanned))
            # Only deduplicate a hardlinked dependency inode once every one of its links has been seen inside the walked roots.
            if len(bucket) == scanned.st_nlink:
                process_inode(pending_links.pop(ino_key))
            continue
        process_inode([(target, scanned)])
    expired()  # include exhaustion in the last file, an empty walk or root enumeration
    return result


def clean_dedupe_job_cache_roots(policy: dict | None, cache_root: str | None = None) -> tuple[str, ...]:
    """Canonical paths of job-cache roots whose live job folders may only be entered via status-checked roots."""
    roots = set()
    if cache_root:
        roots.add(reap_canon(os.path.expanduser(cache_root)))
    else:
        try:
            cache = reap_cache_root()
            if cache:
                roots.add(reap_canon(os.path.expanduser(str(cache))))
        except HostError:
            raise
        except Exception:
            pass
    effective = policy if policy is not None else load_policy()
    coord_roots = clean_reclaim_settings(effective).get("coordinatorRoots")
    if isinstance(coord_roots, list):
        for configured in coord_roots:
            if isinstance(configured, str) and configured.strip() and "\x00" not in configured:
                roots.add(reap_canon(clean_expand(configured)))
    return tuple(sorted(roots))


def clean_dedupe(chosen: set, dry_run: bool, policy: dict | None = None, *, deadline: float | None = None) -> dict:
    """Clone byte-identical data files in job folders whose job is not running, and in agent scratch (dedupe.py). Removes nothing;
    the receipt says how many files and bytes were shared and how much the volume gained."""
    if chosen != {CLEAN_DEDUPE_NAME}:
        limit = time.monotonic() + CLEAN_DEDUPE_PASS_SECONDS
        deadline = limit if deadline is None else min(limit, deadline)
    extra_errors = []
    def expired():
        return deadline is not None and time.monotonic() >= deadline
    def cutoff():
        return {"name": CLEAN_DEDUPE_NAME, "dryRun": dry_run, "incomplete": "dedupe-time-limit",
                "files": 0, "bytes": 0, "errors": extra_errors}
    if expired():
        return cutoff()
    effective_policy = policy if policy is not None else load_policy()
    try:
        with db() as conn:
            statuses = {r["id"]: r["status"] for r in rows(conn, "SELECT id, status FROM jobs")}
        cache = str(reap_cache_root())
    except HostError:
        raise
    except Exception as error:  # an unreadable job table plans nothing: a live job's folder is never guessed at
        return {"name": CLEAN_DEDUPE_NAME, "dryRun": dry_run, "skipped": f"job states unreadable: {error}", "files": 0, "bytes": 0, "errors": []}
    try:
        scratch = str(reap_agent_scratch_root())
    except HostError:
        raise
    except Exception:
        scratch = None
    try:
        if expired():
            return cutoff()
        roots = clean_dedupe_roots(cache, scratch, statuses, expired=expired)
        if expired():
            return cutoff()
        job_cache_roots = clean_dedupe_job_cache_roots(effective_policy, cache)
        roots += clean_dedupe_coord_roots(effective_policy, extra_errors, expired=expired)
        if expired():
            return cutoff()
        # Discovery can expire before the file walker sees any roots. Keep discovery and file-walk
        # cursors aligned to the same rediscovered batch: only advance discovery once the batch's
        # file walk finishes (or if discovery itself overran the whole pass before the walk).
        discovery, saved = None, None
        start_discovery = []
        if deadline is not None and not dry_run:
            try:
                with db() as conn:
                    saved = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_DEDUPE_DEP_CURSOR,))
            except (sqlite3.Error, OSError) as error:
                extra_errors.append({"clean": CLEAN_DEDUPE_NAME, "error": f"discovery-cursor-read: {error}"})
            discovery = []
            if saved:
                try:
                    hint = json.loads(saved["value"]) if len(saved["value"]) <= 128 else None
                    if not isinstance(hint, list) or not 1 <= len(hint) <= 6 or not all(type(i) is int and 0 <= i < 2 ** 63 for i in hint):
                        raise ValueError('invalid-discovery-cursor')
                    discovery = hint
                    start_discovery = list(hint)
                except (TypeError, ValueError, RecursionError):
                    extra_errors.append({"clean": CLEAN_DEDUPE_NAME, "error": "invalid-discovery-cursor"})
        def persist_discovery(target, clear_file: bool = False):
            if discovery is None or not (target or saved or clear_file):
                return
            try:
                with db() as conn:
                    if target:
                        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_DEDUPE_DEP_CURSOR, json.dumps(target)))
                    elif saved:
                        conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_DEDUPE_DEP_CURSOR,))
                    if clear_file:
                        conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_DEDUPE_CURSOR,))
            except (sqlite3.Error, OSError, HostError) as error:
                extra_errors.append({"clean": CLEAN_DEDUPE_NAME, "error": f"discovery-cursor-write: {error}"})
        # Reserve half the remaining mixed-pass window for processing the discovered files.
        limit = None if deadline is None else (time.monotonic() + deadline) / 2
        roots += clean_dedupe_dep_roots(extra_errors, deadline=limit, cursor=discovery, skip_roots=job_cache_roots)
        if expired():
            persist_discovery(discovery, clear_file=(discovery != start_discovery))
            return cutoff()
        roots += clean_dedupe_policy_roots(effective_policy, extra_errors, job_cache_roots=job_cache_roots)
        roots = clean_dedupe_unnested(roots, skip_roots=job_cache_roots, expired=expired)
        if expired():
            persist_discovery(discovery, clear_file=(discovery != start_discovery))
            return cutoff()
    except OSError as error:  # an unreadable dedupe root defers dedupe without aborting the rest of clean_pass
        return {"name": CLEAN_DEDUPE_NAME, "dryRun": dry_run, "skipped": f"dedupe roots unreadable: {error}", "files": 0, "bytes": 0, "errors": extra_errors}
    before = None if dry_run else clean_free()
    if dry_run:
        result = clean_dedupe_run(roots, True, skip_roots=job_cache_roots, deadline=deadline)
    else:
        try:
            with reap_cleanup_owner("clean"):
                cursor, stored = [], None
                if deadline is not None:
                    with db() as conn:
                        stored = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_DEDUPE_CURSOR,))
                    if stored:
                        try:
                            hint = json.loads(stored["value"])
                            if not isinstance(hint, list) or len(hint) > REAP_MAX_DEPTH + 1 or not all(type(v) is int and v >= 0 for v in hint):
                                raise ValueError('invalid-dedupe-cursor')
                            cursor = hint
                        except (TypeError, ValueError, RecursionError):
                            extra_errors.append({"clean": CLEAN_DEDUPE_NAME, "error": "invalid-dedupe-cursor"})
                result = clean_dedupe_run(roots, False, skip_roots=job_cache_roots, deadline=deadline, cursor=cursor)
                if deadline is not None:
                    file_unfinished = bool(result.get("incomplete") and cursor)
                    next_discovery = start_discovery if file_unfinished else discovery
                    if file_unfinished or stored or (discovery is not None and (next_discovery or saved)):
                        try:
                            with db() as conn:
                                if file_unfinished:
                                    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_DEDUPE_CURSOR, json.dumps(cursor)))
                                elif stored:
                                    conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_DEDUPE_CURSOR,))
                                if discovery is not None and (next_discovery or saved):
                                    if next_discovery:
                                        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_DEDUPE_DEP_CURSOR, json.dumps(next_discovery)))
                                    else:
                                        conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_DEDUPE_DEP_CURSOR,))
                        except (sqlite3.Error, OSError, HostError) as error:
                            extra_errors.append({"clean": CLEAN_DEDUPE_NAME, "error": f"dedupe-cursor-write: {error}"})
        except (ReapRefused, sqlite3.Error, OSError) as error:
            return {"name": CLEAN_DEDUPE_NAME, "dryRun": False, "skipped": str(error), "files": 0, "bytes": 0, "errors": extra_errors}
        after = clean_free()
        result["freedBytes"] = None if None in (before, after) else after - before
    result["errors"] = extra_errors + result["errors"]
    if discovery or any(e.get("error", "").startswith("discovery-incomplete:") for e in extra_errors):
        result.setdefault("incomplete", "dedupe-discovery-limit")
    return result


def clean_dedupe_policy_roots(policy: dict | None, errors: list, job_cache_roots=None) -> list:
    """The operator's extra dedupe folders (policy dedupeRoots): folders inside home, never home itself, `/`, `.git`,
    a protected name, or any job-cache root (nor a folder inside or containing one). The walk keeps every rule of the
    target (no .git, protected names, executables, Mach-O, links, open files, or files changed in six hours)."""
    effective = policy if policy is not None else load_policy()
    raw = effective.get("dedupeRoots")
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append({"clean": CLEAN_DEDUPE_NAME, "error": "dedupeRoots must be a list of folder paths"})
        return []
    home = os.path.realpath(clean_home())
    job_roots = clean_dedupe_job_cache_roots(effective) if job_cache_roots is None \
        else tuple(reap_canon(r) for r in job_cache_roots if r)
    found = []
    for root in raw:
        if not isinstance(root, str) or not root.strip() or "\x00" in root:
            errors.append({"clean": CLEAN_DEDUPE_NAME, "error": "root-refused:invalid-path"})
            continue
        path = os.path.realpath(clean_expand(root))
        parts = Path(path).parts
        if path in (home, "/") or not path.startswith(home + os.sep) or any(reap_protected(p) or reap_is_git(p) for p in parts):
            errors.append({"clean": CLEAN_DEDUPE_NAME, "path": clean_tilde(path), "error": "root-refused:must-be-a-folder-inside-home"})
            continue
        if any(reap_inside_folded(path, jr) or reap_inside_folded(jr, path) for jr in job_roots):
            errors.append({"clean": CLEAN_DEDUPE_NAME, "path": clean_tilde(path), "error": "root-refused:job-cache-root"})
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            found.append(path)
    return found


def clean_dedupe_unnested(roots: list, skip_roots=(), expired=None) -> list:
    """Each root once, and none inside another (a file walked twice would be compared with itself), except a root below a
    skipped job-cache root stays independent of any ancestor above that skipped root."""
    skips = tuple(reap_canon(r) for r in skip_roots if r)
    kept = []
    for root in sorted({reap_canon(r) for r in roots}):
        if expired and expired():
            break
        def covered_by(parent: str) -> bool:
            if not (root == parent or root.startswith(parent.rstrip(os.sep) + os.sep)):
                return False
            return not any(root != s and reap_inside_folded(root, s) and s != parent and reap_inside_folded(s, parent)
                           for s in skips)
        if not any(covered_by(k) for k in kept):
            kept.append(root)
    return kept


# ---- compress-logs --------------------------------------------------------------------------------------------------------------
# Agent transcripts, run receipts and logs are kept for history, are written once and are mostly text. APFS can store a file
# compressed (decmpfs, the same transparent compression macOS uses for its own files): every reader sees the exact same bytes,
# nothing is removed, and a later write simply stores the file uncompressed again. The target compresses text-like files that
# have not changed for compressLogsIdleDays in the operator's history folders (compressLogsRoots; none by default), with
# `afsctool` (macOS only; elsewhere, or without the tool, the target says why it was skipped).
# The original is never rewritten in place: each file is APFS-cloned to a private temporary name next to it, the CLONE is
# compressed and verified by afsctool, its bytes are compared with the original's, the original's identity (inode, size,
# mtime, ctime) is checked unchanged, and only then is the clone renamed over it. A writer that appended meanwhile, a kill or
# a timeout leaves the original untouched (the temporary is removed). Open files, links, hard links, executables, protected
# names, other devices and files under 128 KiB are skipped. Each batch takes the cleanup-owner lock on its own, and a pass
# spends at most CLEAN_COMPRESS_SECONDS; the rest waits for the next pass.
CLEAN_COMPRESS_NAME = "compress-logs"
CLEAN_COMPRESS_SUFFIXES = (".jsonl", ".json", ".log", ".md", ".txt")
# Closed SQLite stores (some agent CLIs keep one per conversation) compress about 2:1. A database
# is a candidate only when idle and with no -wal, -shm or -journal beside it; the per-file open-handle probe still runs before the swap.
CLEAN_COMPRESS_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
CLEAN_COMPRESS_DB_SIDECARS = ("-wal", "-shm", "-journal")
CLEAN_COMPRESS_MIN_BYTES = 16 * 1024
CLEAN_COMPRESS_BATCH = 25
CLEAN_COMPRESS_SECONDS = 300
CLEAN_COMPRESS_TEMP = ".trimreaper-compress"
CLEAN_UF_COMPRESSED = 0x20
CLEAN_LOCKED_FLAGS = 0x02 | 0x04 | 0x20000 | 0x40000   # UF_IMMUTABLE, UF_APPEND, SF_IMMUTABLE, SF_APPEND


def clean_compress_tool() -> str | None:
    if os.uname().sysname != "Darwin":
        return None
    return shutil.which("afsctool")


def clean_compress_roots(policy: dict, errors: list) -> list[str]:
    roots = policy.get("compressLogsRoots") or []
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        errors.append({"clean": CLEAN_COMPRESS_NAME, "error": "compressLogsRoots must be a list of folder paths"})
        return []
    home = os.path.realpath(clean_home())
    found = []
    for root in roots:
        path = os.path.realpath(os.path.expanduser(root) if root.startswith("~") or os.path.isabs(root) else clean_home(root))
        parts = Path(path).parts
        if path in (home, "/") or not path.startswith(home + os.sep) or any(reap_protected(p) or p == ".git" for p in parts):
            errors.append({"clean": CLEAN_COMPRESS_NAME, "path": clean_tilde(path), "error": "root-refused:must-be-a-folder-inside-home"})
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            found.append(path)
    return found


def clean_compress_candidates(roots: list[str], idle_days: float, at: float, min_bytes: int | None = None, dry_run: bool = False,
                              deadline: float | None = None):
    cutoff = at - idle_days * 86400
    floor = CLEAN_COMPRESS_MIN_BYTES if min_bytes is None else min_bytes
    for root in roots:
        if deadline is not None and time.monotonic() >= deadline:
            return
        try:
            device = os.lstat(root).st_dev
        except OSError:
            continue
        for folder, dirs, files in os.walk(root):
            if deadline is not None and time.monotonic() >= deadline:
                return
            kept = []
            for d in dirs:
                if deadline is not None and time.monotonic() >= deadline:
                    return
                try:
                    info = os.lstat(os.path.join(folder, d))
                except OSError:
                    continue
                if d != ".git" and not reap_protected(d) and stat.S_ISDIR(info.st_mode) and info.st_dev == device:
                    kept.append(d)
            dirs[:] = kept
            for name in files:
                if deadline is not None and time.monotonic() >= deadline:
                    return
                if CLEAN_COMPRESS_TEMP in name:
                    if not dry_run:  # a plan removes nothing
                        clean_compress_stale_temp(os.path.join(folder, name))
                    continue
                if not name.endswith(CLEAN_COMPRESS_SUFFIXES + CLEAN_COMPRESS_DB_SUFFIXES) or reap_protected(name):
                    continue
                full = os.path.join(folder, name)
                if name.endswith(CLEAN_COMPRESS_DB_SUFFIXES) and any(
                        os.path.lexists(full + side) for side in CLEAN_COMPRESS_DB_SIDECARS):
                    continue  # a database with a live write-ahead log or journal is still in use
                try:
                    info = os.lstat(full)
                except OSError:
                    continue
                flags = getattr(info, "st_flags", 0)
                if (not stat.S_ISREG(info.st_mode) or info.st_dev != device or info.st_nlink != 1 or info.st_mode & 0o111
                        or info.st_uid != os.getuid() or info.st_size < floor
                        or flags & (CLEAN_UF_COMPRESSED | CLEAN_LOCKED_FLAGS) or reap_scratch_changed(info) > cutoff):
                    continue
                allocated = getattr(info, "st_blocks", 0) * 512
                if allocated > 0 and os.uname().sysname == "Darwin":
                    priv = clean_dedupe_private_bytes(full)
                    if isinstance(priv, int) and priv < allocated:
                        continue  # compressing a shared APFS clone allocates new blocks instead of freeing them
                yield full, info


def clean_compress_stale_temp(path: str) -> None:
    """A temporary clone left by a compress-logs run that was killed: its writer's pid is in its name; once that process is gone the
    clone (never the original) goes, unless a retention marker keeps its folder."""
    pid = path.rpartition(f".{CLEAN_COMPRESS_TEMP}-")[2].removesuffix(".gz")
    if not pid.isdigit() or int(pid) == os.getpid():
        return
    try:
        os.kill(int(pid), 0)
        return  # still running: its own finally removes it
    except ProcessLookupError:
        pass
    except OSError:
        return
    try:
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not clean_compress_marked(os.path.dirname(path)):
            os.unlink(path)
    except OSError:
        pass


def clean_compress_held(path: str) -> bool:
    """A fresh per-file open-handle probe right before the rename: a process that opened the file after the pass's snapshot would
    otherwise keep writing to the replaced inode. A probe that fails counts as held."""
    code, out = reap_probe(["lsof", "-n", "-P", "-Fp", "--", path], 30)
    return code not in (0, 1) or bool(out.strip())


def clean_compress_identity(info) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def clean_compress_same_bytes(a: str, b: str) -> bool:
    with open(a, "rb") as one, open(b, "rb") as two:
        while True:
            x, y = one.read(1 << 20), two.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def clean_compress_one(tool: str, path: str, info, deadline: float) -> str | None:
    """Compress `path` through a verified clone renamed over it. None when done, else the reason it was left as it was."""
    temp = f"{path}.{CLEAN_COMPRESS_TEMP}-{os.getpid()}"
    try:
        if clean_compress_identity(os.lstat(path)) != clean_compress_identity(info):
            return "changed-before-compression"
        try:
            clean_dedupe_clone(path, temp)
        except subprocess.TimeoutExpired:
            return "timeout"
        left = max(5.0, deadline - time.monotonic())
        try:
            done = subprocess.run([tool, "-c", "-T", "LZFSE", temp], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  errors="replace", timeout=left)
        except subprocess.TimeoutExpired:
            return "timeout"
        if done.returncode != 0:
            return f"afsctool-exit-{done.returncode}:{(done.stderr or done.stdout).strip()[:160]}"
        if not os.lstat(temp).st_flags & CLEAN_UF_COMPRESSED:
            return "not-compressible"
        if not clean_compress_same_bytes(path, temp):
            return "bytes-differ"
        os.utime(temp, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)  # after the compare: reading resets atime
        os.chmod(temp, stat.S_IMODE(info.st_mode))
        if clean_compress_held(path):
            return "held"
        if clean_compress_identity(os.lstat(path)) != clean_compress_identity(info):
            return "changed-during-compression"
        # Nothing runs between this check and the rename. A writer that atomically replaces the file in those microseconds would
        # lose its version (only a swap-and-recheck closes that); accepted for history files idle for days.
        os.rename(temp, path)
        return None
    except OSError as error:
        return "os-error:" + clean_os_refusal(error)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def clean_compress_marked(folder: str) -> str | None:
    try:
        clean_marker_gate(folder)
    except ReapRefused as refusal:
        return str(refusal)
    return None


def clean_compress_gzip_one(tool: str, path: str, info, deadline: float) -> str | None:
    """Losslessly gzip `path` to `path + '.gz'`, verified byte-for-byte by decompressing before unlinking the original."""
    dest = path + ".gz"
    if os.path.lexists(dest):
        return "gzip-target-exists"
    allowed_by = reap_marker_state(os.path.dirname(path))
    temp = f"{path}.{CLEAN_COMPRESS_TEMP}-{os.getpid()}.gz"
    try:
        if clean_compress_identity(os.lstat(path)) != clean_compress_identity(info):
            return "changed-before-compression"
        left = max(5.0, deadline - time.monotonic())
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as out_handle:
            try:
                done = subprocess.run([tool, "-c", path], stdin=subprocess.DEVNULL, stdout=out_handle, stderr=subprocess.PIPE, timeout=left)
            except subprocess.TimeoutExpired:
                return "timeout"
        if done.returncode != 0:
            return f"gzip-exit-{done.returncode}:{(done.stderr or b'').decode('utf-8', 'replace').strip()[:160]}"
        left = max(5.0, deadline - time.monotonic())
        try:
            orig_hash, orig_len = hashlib.sha256(), 0
            with open(path, "rb") as orig:
                for chunk in iter(lambda: orig.read(1 << 20), b""):
                    orig_hash.update(chunk)
                    orig_len += len(chunk)
            proc = subprocess.Popen([tool, "-dc", temp], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            dec_hash, dec_len = hashlib.sha256(), 0
            try:
                assert proc.stdout is not None
                for chunk in iter(lambda: proc.stdout.read(1 << 20), b""):
                    dec_hash.update(chunk)
                    dec_len += len(chunk)
                if proc.wait(timeout=max(5.0, deadline - time.monotonic())) != 0:
                    return f"gzip-verify-exit-{proc.returncode}"
            finally:
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            if dec_len != orig_len or dec_hash.digest() != orig_hash.digest():
                return "bytes-differ"
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            return "timeout"
        os.utime(temp, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)
        os.chmod(temp, stat.S_IMODE(info.st_mode))
        if clean_compress_held(path):
            return "held"
        if clean_compress_identity(os.lstat(path)) != clean_compress_identity(info):
            return "changed-during-compression"
        held = clean_compress_marked(os.path.dirname(path))
        if held:
            return held
        if reap_marker_state(os.path.dirname(path)) != allowed_by:
            return "retention-changed"
        try:
            os.link(temp, dest)
        except FileExistsError:
            return "gzip-target-exists"
        os.unlink(temp)
        os.unlink(path)
        return None
    except OSError as error:
        return "os-error:" + clean_os_refusal(error)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def clean_compress_saved(path: str, info, mode: str) -> int:
    """Allocated bytes one compressed file gave back; 0 when that cannot be read."""
    try:
        after = os.lstat(path + ".gz" if mode == "gzip" else path)
    except OSError:
        return 0
    return (info.st_blocks - after.st_blocks) * 512


def clean_compress(chosen: set, dry_run: bool, policy: dict | None = None, *, deadline: float | None = None) -> dict:
    """Transparent, lossless APFS compression (default `apfs`) or opt-in verified `.gz` compression (`gzip`) of idle history files."""
    policy = policy if policy is not None else load_policy()
    mode = policy.get("compressLogsMode", "apfs")
    result = {"name": CLEAN_COMPRESS_NAME, "mode": mode, "dryRun": dry_run, "planned": 0, "files": 0, "bytes": 0, "kept": {}, "errors": []}
    if dry_run and deadline is not None and time.monotonic() >= deadline:
        result["incomplete"] = "dry-run-budget"
        return result
    days = policy.get("compressLogsIdleDays", 2)
    if not isinstance(days, (int, float)) or isinstance(days, bool) or days <= 0:
        result["skipped"] = "compressLogsIdleDays is 0 (off)"
        return result
    roots = clean_compress_roots(policy, result["errors"])
    if not roots:
        result["skipped"] = "no compressLogsRoots configured"
        return result
    if mode == "gzip":
        tool = shutil.which("gzip")
        if not tool:
            result["skipped"] = "needs gzip"
            return result
    else:
        tool = clean_compress_tool()
        if not tool:
            result["skipped"] = "needs macOS and afsctool (brew install afsctool)"
            return result
    result["roots"] = len(roots)
    min_bytes = policy.get("compressLogsMinBytes", CLEAN_COMPRESS_MIN_BYTES)
    if not isinstance(min_bytes, int) or isinstance(min_bytes, bool) or min_bytes < 0:
        min_bytes = CLEAN_COMPRESS_MIN_BYTES
    planned = list(clean_compress_candidates(roots, days, now(), min_bytes=min_bytes, dry_run=dry_run, deadline=deadline))
    if dry_run and deadline is not None and time.monotonic() >= deadline:
        result["incomplete"] = "dry-run-budget"  # never count files before checking holders and retention
        return result
    if not planned:
        return result
    try:
        table = reap_process_table()
    except ReapRefused as error:  # no open-file proof, no compression
        result["skipped"] = str(error)
        return result
    held = set()
    for _, _, _, name in table.get("files", ()):
        if deadline is not None and time.monotonic() >= deadline:
            result["incomplete"] = "dry-run-budget"
            return result
        try:
            got = os.stat(name)
            held.add((got.st_dev, got.st_ino))
        except OSError:
            continue
    planned = [(p, i) for p, i in planned if (i.st_dev, i.st_ino) not in held]
    if mode == "gzip":  # the original goes once its .gz is verified: a marked folder keeps the file itself
        marks = {}
        for folder in {os.path.dirname(p) for p, _ in planned}:
            if deadline is not None and time.monotonic() >= deadline:
                result["incomplete"] = "dry-run-budget"
                return result
            marks[folder] = clean_compress_marked(folder)
        marked = sum(1 for p, _ in planned if marks[os.path.dirname(p)])
        if marked:
            result["kept"]["retention"] = marked
        planned = [(p, i) for p, i in planned if not marks[os.path.dirname(p)]]
    planned.sort(key=lambda pair: (-pair[1].st_size, pair[0]))
    result["planned"] = len(planned)
    result["plannedBytes"] = sum(i.st_size for _, i in planned)
    if dry_run:
        return result
    before, saved, deadline = clean_free(), 0, time.monotonic() + CLEAN_COMPRESS_SECONDS
    worker = clean_compress_gzip_one if mode == "gzip" else clean_compress_one
    for start in range(0, len(planned), CLEAN_COMPRESS_BATCH):
        if time.monotonic() >= deadline:
            result["deferred"] = len(planned) - start
            break
        try:
            with reap_cleanup_owner("clean"):
                for offset, (path, info) in enumerate(planned[start:start + CLEAN_COMPRESS_BATCH]):
                    if time.monotonic() >= deadline:
                        result["deferred"] = len(planned) - (start + offset)
                        break
                    reason = worker(tool, path, info, deadline)
                    if reason is None:
                        result["files"] += 1
                        result["bytes"] += info.st_size
                        saved += clean_compress_saved(path, info, mode)
                    else:
                        key = reason.split(":", 1)[0]
                        result["kept"][key] = result["kept"].get(key, 0) + 1
                        if key == "timeout":
                            result["incomplete"] = result.get("incomplete") or "compress-timeout"
                        if key.startswith(("afsctool-exit", "gzip-exit", "gzip-verify-exit", "os-error", "bytes-differ")):
                            result["errors"].append({"clean": CLEAN_COMPRESS_NAME, "path": clean_tilde(path), "error": reason})
                if result.get("deferred"):
                    break
        except ReapRefused as error:  # the reaper is busy: the rest waits for the next pass
            result["skipped"] = str(error)
            result["deferred"] = len(planned) - start
            break
    after = clean_free()
    result["freedBytes"] = saved   # these files' own blocks; the volume also moves with every other writer (-2.3 GB beside 5 MB of logs)
    result["volumeFreeDeltaBytes"] = None if None in (before, after) else after - before
    return result


CLEAN_PASS = clean_pass  # the pass itself, whatever a host later binds the name clean_pass to (UltraTerm wraps it to watch pressure passes)


def clean_pass_incomplete(out: dict) -> bool:
    """Partial work cannot earn an extended quiet period, even if the measured removal was zero."""
    def partial(record):
        return any(record.get(key) for key in ("stopped", "incomplete", "errors", "deferred", "nextRung", "truncated"))
    if partial(out) or (out.get("summary") or {}).get("failed"):
        return True
    for rung in out.get("rungs") or ():
        if partial(rung) or partial(rung.get("jobs") or {}):
            return True
    for name in ("dedupe", "compress"):
        result = out.get(name) or {}
        if partial(result):
            return True
        if name == "compress" and (result.get("kept") or {}).get("timeout"):
            return True
        skipped = result.get("skipped")
        if skipped and not (name == "compress" and skipped in ("compressLogsIdleDays is 0 (off)", "no compressLogsRoots configured")):
            return True
    return False


def clean_auto_state(conn) -> dict:
    """The last automatic pass: {"at", "freeBytes"}; a legacy bare timestamp reads as {"at"}. Empty when armed (no pass pending)."""
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_AUTO_KEY,))
    if not stored:
        return {}
    try:
        value = json.loads(stored["value"])
    except ValueError:
        return {}
    if isinstance(value, (int, float)):
        return {"at": float(value)}
    return value if isinstance(value, dict) else {}


def clean_auto_observe(conn, policy: dict, disk: dict | None, event=None) -> str | None:
    """Start at high and retry sustained pressure until low, bounded by the stampede cooldown.

    `event` is an opaque release-generation token. A changed release can retry unresolved work too.
    A pre-pass stamp prevents unchanged or failed ticks from spinning inside the cooldown.
    """
    if policy.get("cleanAtPercent") == 0:
        return None
    high, low = clean_goals(policy)
    occupancy = clean_occupancy(disk, low)
    percent = occupancy["usedPercent"]
    if percent is None:
        return None
    state = clean_auto_state(conn)
    if percent <= low:
        if state:
            conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_AUTO_KEY,))
        conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_LADDER_CURSOR,))   # recovered: the next pressure begins at the routine rules
        return None
    event = policy.get("cleanEventToken") if event is None else event
    # A pass that removed nothing found nothing to wait out in ten minutes: retrying every tick only refills the log. A changed release
    # event (a job finished) is the exception, and so is new pressure below.
    if state.get("running") and now() - float(state.get("at") or 0) < CLEAN_AUTO_RUNNING_SECONDS:
        return None
    previous = state.get("freeBytes")
    floor = float(policy.get("cleanFloorGB", 10)) * 1024 ** 3
    growth = float(policy.get("cleanGrowthGB", 5)) * 1024 ** 3
    urgent = previous is not None and disk["freeBytes"] < previous and (disk["freeBytes"] < floor or previous - disk["freeBytes"] >= growth)
    last_percent = clean_numeric(state.get("usedPercent"))
    crossed = percent >= high and (state.get("goalMet") is True or (last_percent is not None and last_percent < high))
    released = event is not None and event != state.get("event")
    quiet = state.get("removedBytes") == 0 and not (state.get("incomplete") or urgent or crossed or released)
    if state and now() - float(state.get("at") or 0) < (CLEAN_AUTO_QUIET_SECONDS if quiet else CLEAN_AUTO_SECONDS):
        return None
    if crossed or not state:   # new pressure never goes on with the strong rung an earlier one had reached
        conn.execute("DELETE FROM meta WHERE key=?", (CLEAN_LADDER_CURSOR,))
    if not state:
        return "crossed" if percent >= high else None
    if state.get("goalMet") is not True and event is not None and event != state.get("event"):
        return "release"
    if percent < high:
        return "unfinished" if state.get("goalMet") is not True else None
    if previous is None:
        return "pressure"
    if disk["freeBytes"] < floor and disk["freeBytes"] < previous:
        return "floor"
    if disk["freeBytes"] < previous and previous - disk["freeBytes"] >= growth:
        return "growth"
    return "pressure"


def clean_swap_report(errors: list) -> None:
    """Surface large macOS swap holders in automatic passes too, not only report-only inventory."""
    try:
        swap = clean_swap_inventory()
    except (OSError, HostError, ReapRefused):
        return
    if swap and swap.get("warning") == "swap-large":
        errors.append({
            "clean": "swap",
            "warning": swap["warning"],
            "bytes": swap["bytes"],
            "holders": swap.get("holders", []),
            "error": swap.get("note") or "swap is large",
        })


def clean_auto(conn, policy: dict, actions: list, errors: list, event=None) -> None:
    """One bounded pass, with a pre-pass stamp and post-pass measured goal state: at the high watermark the ladder (until the goal is
    measured), below it the steady pass when one is due."""
    disk = clean_disk()
    reason = clean_auto_observe(conn, policy, disk, event)
    if not reason:
        return clean_steady_tick(conn, policy, actions, errors)
    event = policy.get("cleanEventToken") if event is None else event
    def save(measurement, goal_met, removed=None, running=False, incomplete=False):
        state = {"at": now(), "freeBytes": measurement.get("freeBytes") if measurement else None,
                 "usedPercent": clean_occupancy(measurement, clean_goals(policy)[1])["usedPercent"],
                 "goalMet": goal_met, "event": event, "removedBytes": removed, **({"running": True} if running else {})}
        if incomplete:
            state["incomplete"] = True
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_AUTO_KEY, json.dumps(state)))
    save(disk, False, running=True)
    try:
        out = clean_pass(False, report=False, policy={**policy, "_ladderSeconds": CLEAN_LADDER_SECONDS})
    except (HostError, ReapRefused, OSError) as error:
        save(disk, False, incomplete=True)
        errors.append({"clean": "auto", "error": str(error)})
        return
    after = out.get("diskAfter")
    freed = after["freeBytes"] - disk["freeBytes"] if after and disk else None
    removed = out["summary"].get("removedBytes")  # None: the pass did not say, which is not "nothing" (no quiet wait)
    incomplete = clean_pass_incomplete(out)
    goal_unreachable_now = (not incomplete) and (out["goalMet"] is False) and (removed == 0) and (not out["summary"].get("done"))
    save(after, out["goalMet"], removed, incomplete=incomplete)
    actions.append({"did": "cleaned-at-disk-pressure", "reason": reason, "usedPercent": clean_occupancy(disk, policy.get("cleanToPercent", 80))["usedPercent"],
                    "atPercent": policy.get("cleanAtPercent", 85), "toPercent": policy.get("cleanToPercent", 80),
                    "goalMet": out["goalMet"], "remainingBytes": out["remainingBytes"],
                    "done": out["summary"]["done"], "freedBytes": freed, "volumeFreeDeltaBytes": freed, "removedBytes": removed or 0,
                    **({"goalUnreachableNow": True} if goal_unreachable_now else {}),
                    "rungs": [{k: r[k] for k in ("name", "done", "removedBytes", "goalMet")} for r in out.get("rungs", [])],
                    "topBlockers": out.get("topBlockers", [])[:5],
                    "largestKept": [{k: i.get(k) for k in ("path", "name", "bytes", "keep")} for i in sorted(
                        (i for i in out.get("items", []) if i.get("keep") and i.get("bytes") and i.get("name") != "overflow-retention"),
                        key=lambda i: -i["bytes"])[:5]], **({"nextRung": out["nextRung"]} if "nextRung" in out else {})})
    errors.extend(out["errors"])
    clean_compress_report(out, actions, errors)
    clean_swap_report(errors)
    if out.get("stopped"):
        errors.append({"clean": "auto", "stopped": out["stopped"]})


def clean_compress_report(out: dict, actions: list, errors: list) -> None:
    """compress-logs results reach the automatic passes' receipts: what it compressed and saved, and every error it named."""
    compressed = out.get("compress") or {}
    errors.extend(compressed.get("errors") or [])
    if compressed.get("skipped") and compressed.get("planned"):
        errors.append({"clean": CLEAN_COMPRESS_NAME, "error": "deferred:" + compressed["skipped"], "deferred": compressed.get("deferred", 0)})
    if compressed.get("files"):
        actions.append({"did": "compressed-history", "files": compressed["files"], "bytes": compressed["bytes"],
                        "freedBytes": compressed.get("freedBytes"), "volumeFreeDeltaBytes": compressed.get("volumeFreeDeltaBytes"),
                        "deferred": compressed.get("deferred", 0)})


def clean_steady_due(conn, policy: dict) -> bool:
    """A steady pass is due: automatic cleaning and cleanSteadyHours are on and that long has passed since the last one. Starts
    nothing; a host that runs the pass in a child process asks this to decide whether to start one."""
    hours = policy.get("cleanSteadyHours")  # a host whose policy has no such key has not opted in: no surprise removals from a partial policy
    if not isinstance(hours, int) or isinstance(hours, bool) or hours <= 0 or policy.get("cleanAtPercent") == 0:
        return False
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (CLEAN_STEADY_KEY,))
    try:
        last = float(stored["value"]) if stored else 0.0
    except (ValueError, TypeError, KeyError):
        last = 0.0
    return now() - last >= hours * 3600


def clean_steady_tick(conn, policy: dict, actions: list, errors: list) -> None:
    """Below the high watermark a quiet pass still runs every cleanSteadyHours: regenerable output of repositories idle for
    cleanSteadyRepoDays and the artifacts of jobs finished cleanSteadyJobHours ago, so the disk never has to reach the watermark to be kept
    tidy. Nothing else (no tool cache, no young worktree) is touched. Off when automatic cleaning is."""
    if not clean_steady_due(conn, policy):
        return
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (CLEAN_STEADY_KEY, str(now())))  # a failed pass is not retried every tick
    before = clean_disk()
    try:
        out = CLEAN_PASS(False, report=False, policy=policy, steady=True)
    except (HostError, ReapRefused, OSError) as error:
        errors.append({"clean": "steady", "error": str(error)})
        return
    after = out.get("diskAfter")
    if out["summary"].get("removedBytes") or out["summary"]["done"]:
        actions.append({"did": "cleaned-steady", "done": out["summary"]["done"], "removedBytes": out["summary"].get("removedBytes") or 0,
                        "freedBytes": after["freeBytes"] - before["freeBytes"] if after and before else None})
    errors.extend(out["errors"])
    clean_compress_report(out, actions, errors)
    clean_swap_report(errors)
    if out.get("stopped"):
        errors.append({"clean": "steady", "stopped": out["stopped"]})
# <<< trimreaper clean <<<
