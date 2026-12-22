"""The standalone host: configuration, the job store, policy and folder layout for the TrimReaper engine.

The engine (trimreaper.core) never decides where things live or which jobs exist. It asks the host through the names in
core.HOST_NAMES. This module answers from a JSON config file and a private SQLite job store, so TrimReaper runs on its
own; an embedding host such as UltraTerm answers from its own state instead.

Configuration: $TRIMREAPER_CONFIG, else ~/.config/trimreaper/config.json. A missing file means the defaults below. Paths
may start with `~`, which is the configured `home`.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sqlite3
import struct
import time
from contextlib import contextmanager
from pathlib import Path

from . import __version__

VERSION = __version__
REAP_CLI = "trimreaper"
# The single-owner cleanup journal lives below the reap home in these folders (created 0700 when absent).
REAP_OWNER_DIRS = (".local", "state", "trimreaper", "cleanup")

JOB_ID = re.compile(r"^J-(?:\d{4}|[1-9]\d{4})$")  # the form a folder name jNNNN maps to
JOB_STATUSES = ("queued", "approved", "running", "blocked", "parked", "interrupted", "done", "failed", "cancelled")
TITLE_LIMIT = 160

DEFAULT_POLICY = {
    # `trimreaper tick` reaps only while this is on.
    "autoReap": True,
    # A whole clone goes this many days after every job named in it finished (archived first when it holds unsaved work).
    "cloneExpiryDays": 3,
    # Screenshots, recordings, traces and logs of a finished job expire after this many days; 0 turns expiry off.
    "evidenceExpiryDays": 14,
    # Marked bulky job-cache evidence expires separately; reports and receipts remain.
    "markedEvidenceExpiryDays": 5,
    # An archive goes this many days after it became the only copy of its clone.
    "archiveExpiryDays": 30,
    # clean-pass archives of unsaved worktrees no job owned: 0 = kept indefinitely
    "cleanWorktreeArchiveExpiryDays": 0,
    # A scratch folder (or a finished job's folder) quiet this many days whose only blocker is unsaved git work (dirty, unpushed,
    # stash, a linked worktree, a nested bare repository) is archived, then removed, in the routine pass; 0 = such folders are kept.
    "unsavedArchiveDays": 7,
    # An interrupted job with no continuation, successor or resumed job, interrupted this many days ago, ages like a failed one
    # (its folders are reaped by the ordinary windows); 0 = it keeps its folders for good.
    "interruptedExpiryDays": 7,
    # "self-contained": every archive bundle holds the whole history. "thin-local": a linked worktree's bundle holds only the commits its
    # main repository lacks (verified there); restoring needs that repository. Without one it falls back to self-contained.
    "archiveBundleMode": "self-contained",
    # compress-logs: idle (this many days) history files under compressLogsRoots get transparent, lossless APFS compression
    # (afsctool, verified clone renamed over the original); nothing is removed. 0 = off. Roots are folders inside home (relative
    # to home unless absolute or ~-prefixed); none by default: the operator names their own agent history folders.
    "compressLogsIdleDays": 2,
    "compressLogsRoots": [],
    # "apfs" (default): transparent lossless APFS compression via afsctool (filenames unchanged).
    # "gzip": write verified .gz copy and unlink uncompressed original (opt-in for cold archives or when afsctool is absent).
    "compressLogsMode": "apfs",
    "compressLogsMinBytes": 16384,
    # "archive": save work no remote holds before an expired folder goes; anything else keeps such folders.
    "cloneArchive": "archive",
    # A job whose work is conclusively over (finished, settled, its worker's cleanup record closed after verification, no live
    # continuation) loses its worktrees, clones and cache folders at once instead of after cloneExpiryDays/evidenceExpiryDays.
    # Every other gate still applies and unsaved work is archived first. false = the day windows apply to every job.
    "concludedExpiry": True,
    # For a host whose cleanup records say why a worker was closed (a `source` column): only these prefixes make a job concluded,
    # e.g. ["verifier:", "readonly-done:"]. Empty or missing with such a store: nothing is concluded (fail closed). A store without
    # a `source` column (standalone TrimReaper) needs none: a `closed` record of the job's own terminal does.
    "concludedSources": [],
    # "remove": a whole clone's .env*/.dev.vars*/.wrangler/.vercel copies are archived owner-only and go with it.
    # Anything else (the default "keep") keeps every clone that holds one.
    "cloneProtectedCopies": "keep",
    "agentScratchProtectedCopies": "keep",
    # Disk pressure: at or above this used percent, idle (parked/interrupted) jobs lose their derived build output too.
    "diskWarnPercent": 75,
    # `tick` runs `trimreaper clean` when the volume reaches this used percent, then again while pressure remains; 0 = off.
    "cleanAtPercent": 75,
    # A clean pass stops at this low-water mark; manual clean uses 85 as its high mark when auto clean is off.
    "cleanToPercent": 60,
    # When the routine rules cannot reach cleanToPercent, the pass climbs a ladder of wider but still proved rules, one rung at a
    # time, and stops at the first rung that reaches the goal: idle repositories' regenerable output after cleanEscalateRepoHours,
    # worktrees and finished jobs' folders after cleanEscalateWorktreeHours / cleanEscalateJobHours, folders pinned only by
    # finished or long-interrupted jobs after cleanEscalatePinnedHours, then archive-then-remove of unsaved work.
    "cleanEscalate": True,
    "cleanEscalateRepoHours": 2,
    "cleanEscalateWorktreeHours": 24,
    "cleanEscalateJobHours": 24,
    "cleanEscalatePinnedHours": 24,
    # At or above cleanEmergencyPercent measured occupancy (0 = off), rungs 2 and up accept worktrees and finished jobs' folders
    # idle cleanEmergencyHours; every other gate is unchanged.
    "cleanEmergencyPercent": 90,
    "cleanEmergencyHours": 6,
    # tagged-caches: a folder holding a valid CACHEDIR.TAG (build caches such as Rust targets) goes once nothing in it changed
    # for this many hours and nothing holds it; ladder rungs use at most 2. 0 = off.
    "taggedCacheIdleHours": 6,
    # At cleanAtPercent, regenerable folders (node_modules, .next, target ...) of a clean, fully pushed checkout under agent scratch
    # go after this many quiet hours, and a linked worktree merged into its upstream goes after scratchWorktreeIdleHours. 0 = off.
    "scratchRegenIdleHours": 2,
    "scratchWorktreeIdleHours": 6,
    # Below cleanAtPercent a quiet pass still runs every cleanSteadyHours (0 = off): regenerable output of repositories idle for
    # cleanSteadyRepoDays, and the artifacts of jobs finished cleanSteadyJobHours ago.
    "cleanSteadyHours": 6,
    "cleanSteadyRepoDays": 3,
    "cleanSteadyJobHours": 48,
    # New pressure: this many more GB used since the last automatic pass, or free space under cleanFloorGB.
    "cleanGrowthGB": 5,
    "cleanFloorGB": 10,
    # Parked/blocked jobs give up their derived build output after this many hours without a report; 0 = only under pressure.
    "parkedReapHours": 24,
    # Wall-clock seconds one audit (reap-status, and the tick's sizing pass) may spend. The tick's own pass doubles it, up to 8x, while its
    # previous audit ended incomplete; a bare reap-status keeps this value so it returns inside a 120 s shell guard.
    "reapAuditSeconds": 60,
    # A finished job whose worker terminal is still open stops holding that job's folders once the job finished this many
    # hours ago and the terminal has been idle as long; the terminal itself is never closed. 0 = such a job keeps them.
    "reapOpenTerminalGraceHours": 0,
    # A linked git worktree no job owns goes after this many days without a change (and every other check); 0 keeps them all.
    "worktreeIdleDays": 7,
    "projectIdleHours": 48,
    # The budget one agent-scratch folder's idle walk may spend: how many entries it may list, how many bytes it may see
    # and how long it may take. A folder that outgrows its budget is kept, and the receipt names the budget the walk spent.
    # A byte budget of 0 is no byte bound at all: bytes bound no work, so the entry budget is what limits the walk.
    # Reclaim rules (clean targets cli-releases, coordinator-outputs, release-scratch): how many side-by-side releases of a
    # self-updating tool stay (0 = the rule is off), where coordinator job folders live and how to ask a job's status, and
    # where release scratch folders (rel-*) live. Folders are relative to home unless absolute or ~-prefixed.
    "cliReleasesKeep": 3,
    "coordinatorRoots": ["~/.cache/ut-coordinator"],
    "coordinatorJobCommand": ["ut-coordinator", "job-get"],
    "coordinatorJobListCommand": None,
    "releaseScratchRoots": ["~/.cache/agent-scratch"],
    # dedupe-clones also walks these folders (inside home; .git, protected names, executables and files changed in six hours
    # are never touched): checkouts that copy each other's data (corpora, media, seeds) share one copy on APFS. [] = off.
    "dedupeRoots": [],
    "agentScratchIdleMaxEntries": 200000,
    "agentScratchIdleMaxBytes": 0,
    "agentScratchIdleMaxSeconds": 10,
}

DEFAULT_CONFIG = {
    "home": None,                     # the home the reaper may work below; default: this user's home
    "stateDir": "~/.local/state/trimreaper",
    "cloneBases": [{"path": "~/dev"}],  # folders holding job clones named *-jNNNN*, jNNNN-* (a base may require a "prefix")
    "cacheRoot": "~/.cache/trimreaper/jobs",       # per-job scratch folders: <cacheRoot>/J-NNNN/<anything>
    "archiveRoot": "~/.cache/trimreaper/archive",  # where unsaved work is archived before a folder goes
    "scratchRoot": None,              # agent scratch: <scratchRoot>/<task>, removed once idle (off until set)
    "releaseRoot": None,              # superseded release candidates' build targets (off until set)
    "releaseEvidenceRoot": None,      # per-version release evidence (off until set)
    "release": {"installedApp": None, "rollbackApp": None},  # macOS app bundles whose versions are kept
    "buildQueueStateDir": None,       # a build queue's lock folder; default: <stateDir>/build-queue
    "diskVolume": None,               # volume measured for disk pressure; default: /System/Volumes/Data, else /
    "worktreeHomes": None,            # where agent tools keep worktrees; default: the known homes (docs/CONFIGURATION.md)
    "offload": None,                  # overflow to an external volume: {"root", "minFreeGB", "sources"} (off until set)
    # Release checks are anonymous and at most daily; automatic installation is an opt-in (docs/updates.md).
    "updates": {"checkAutomatically": True, "installAutomatically": False, "autoPrompted": False},
    "policy": {},
}


class HostError(Exception):
    """A failure with a named cause; `hint` says what to do about it."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


# ---- configuration -------------------------------------------------------------------------------------------------

def config_path() -> Path:
    override = os.environ.get("TRIMREAPER_CONFIG")
    return Path(override).expanduser() if override else Path.home() / ".config" / "trimreaper" / "config.json"


_CONFIG_CACHE: dict[str, tuple[tuple | None, dict]] = {}


def clear_config_cache() -> None:
    _CONFIG_CACHE.clear()


def config() -> dict:
    """The effective configuration: defaults, then the config file. Stat-checked on every call so a test or long-running
    caller always sees changes immediately without re-reading and re-parsing an unchanged file."""
    path = config_path()
    key = str(path)
    try:
        st = path.stat()
        sig: tuple | None = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = None
    cached = _CONFIG_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        merged = cached[1]
        if merged["diskVolume"] is not None and not os.path.isdir(merged["diskVolume"]):
            raise HostError(f"{path}: diskVolume {merged['diskVolume']} is not a folder that can be measured", "fix diskVolume or remove it")
        return json.loads(json.dumps(merged))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    if sig is not None:
        try:
            stored = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise HostError(f"{path} is not readable JSON: {error}", "fix or delete the file; defaults apply when it is absent")
        if not isinstance(stored, dict):
            raise HostError(f"{path} must hold a JSON object")
        unknown = sorted(set(stored) - set(DEFAULT_CONFIG))
        if unknown:
            raise HostError(f"{path} has unknown keys: {', '.join(unknown)}", "see docs/CONFIGURATION.md for the keys")
        merged.update(stored)
        check_config(merged, path)
    _CONFIG_CACHE[key] = (sig, merged)
    return json.loads(json.dumps(merged))


def check_config(merged: dict, path: Path) -> None:
    """Every value has the type its key needs; a wrong one is named instead of being read as something else."""
    def bad(key, need):
        raise HostError(f"{path}: {key} must be {need}, not {json.dumps(merged.get(key) if '.' not in key else None)}",
                        "see docs/CONFIGURATION.md")
    for key in ("stateDir", "cacheRoot", "archiveRoot"):
        if not isinstance(merged[key], str) or not merged[key].strip():
            bad(key, "a path")
    for key in ("home", "scratchRoot", "releaseRoot", "releaseEvidenceRoot", "buildQueueStateDir", "diskVolume"):
        if merged[key] is not None and (not isinstance(merged[key], str) or not merged[key].strip()):
            bad(key, "a path or null")
    bases = merged["cloneBases"]
    if not isinstance(bases, list) or not all(isinstance(b, dict) for b in bases):
        bad("cloneBases", 'a list of {"path": ..., "prefix": ...} objects')
    for base in bases:
        extra = sorted(set(base) - {"path", "prefix"})
        if extra or not isinstance(base.get("path"), str):
            raise HostError(f"{path}: cloneBases entry {json.dumps(base)} needs a \"path\" and may have a \"prefix\" (unknown: {', '.join(extra) or 'none'})")
        if "prefix" in base and (not isinstance(base["prefix"], str) or not base["prefix"]):
            raise HostError(f"{path}: cloneBases prefix must be a non-empty string, not {json.dumps(base['prefix'])}")
    homes = merged["worktreeHomes"]
    if homes is not None and (not isinstance(homes, list) or not all(isinstance(h, str) for h in homes)):
        bad("worktreeHomes", "a list of paths or null")
    release = merged["release"]
    if not isinstance(release, dict) or set(release) - {"installedApp", "rollbackApp"} \
            or any(v is not None and not isinstance(v, str) for v in release.values()):
        bad("release", '{"installedApp": path or null, "rollbackApp": path or null}')
    if merged["offload"] is not None:
        from . import offload
        offload.check(merged["offload"], path)
    updates = merged["updates"]
    if not isinstance(updates, dict) or set(updates) - set(DEFAULT_CONFIG["updates"]) \
            or not all(isinstance(value, bool) for value in updates.values()):
        bad("updates", "an object of true/false switches (checkAutomatically, installAutomatically, autoPrompted)")
    if not isinstance(merged["policy"], dict):
        bad("policy", "an object")
    check_policy(merged["policy"])
    # Every path is checked now, at load: a bad one found later would fail inside a sweep and stop it.
    paths = [merged[k] for k in ("stateDir", "cacheRoot", "archiveRoot", "scratchRoot", "releaseRoot", "releaseEvidenceRoot",
                                 "buildQueueStateDir", "diskVolume") if merged[k] is not None]
    paths += [b["path"] for b in bases] + [v for v in release.values() if v is not None] + list(homes or ())
    for value in paths:
        path_form(value)
    if merged["home"] is not None and not Path(merged["home"]).expanduser().is_absolute():
        bad("home", "an absolute path")
    if merged["diskVolume"] is not None and not os.path.isdir(merged["diskVolume"]):
        raise HostError(f"{path}: diskVolume {merged['diskVolume']} is not a folder that can be measured", "fix diskVolume or remove it")


def path_form(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise HostError(f"configured path must be a non-empty string, not {value!r}")
    if ".." in Path(value).parts:
        raise HostError(f"configured path {value!r} must not contain '..'", "name the folder directly")
    if not (value == "~" or value.startswith("~/") or Path(value).is_absolute()):
        raise HostError(f"configured path {value!r} must be absolute or start with ~/")


def check_policy(policy: dict) -> None:
    """Policy values, checked before use: a string "false" is not off, "3" is not three days."""
    unknown = sorted(set(policy) - set(DEFAULT_POLICY))
    if unknown:
        raise HostError(f"unknown policy keys: {', '.join(unknown)}", "see docs/CONFIGURATION.md for the policy keys")
    merged = {**DEFAULT_POLICY, **policy}
    if not isinstance(merged["concludedSources"], list) or not all(isinstance(v, str) and v for v in merged["concludedSources"]):
        raise HostError(f"policy concludedSources must be a list of non-empty prefixes, not {json.dumps(merged['concludedSources'])}")
    if not isinstance(merged["concludedExpiry"], bool):
        raise HostError(f"policy concludedExpiry must be true or false, not {json.dumps(merged['concludedExpiry'])}")
    if not isinstance(merged["autoReap"], bool):
        raise HostError(f"policy autoReap must be true or false, not {json.dumps(merged['autoReap'])}")
    if not isinstance(merged["compressLogsRoots"], list) or not all(isinstance(r, str) and r and "\x00" not in r for r in merged["compressLogsRoots"]):
        raise HostError(f"policy compressLogsRoots must be a list of folder paths, not {json.dumps(merged['compressLogsRoots'])}")
    if merged["compressLogsMode"] not in ("apfs", "gzip"):
        raise HostError(f'policy compressLogsMode must be "apfs" or "gzip", not {json.dumps(merged["compressLogsMode"])}')
    min_bytes = merged["compressLogsMinBytes"]
    if not isinstance(min_bytes, int) or isinstance(min_bytes, bool) or min_bytes < 0:
        raise HostError(f"policy compressLogsMinBytes must be a whole number of bytes, not {json.dumps(min_bytes)}")
    for key in ("cloneExpiryDays", "evidenceExpiryDays", "markedEvidenceExpiryDays", "archiveExpiryDays", "cleanWorktreeArchiveExpiryDays",
                "compressLogsIdleDays", "unsavedArchiveDays", "interruptedExpiryDays"):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise HostError(f"policy {key} must be a whole number of days (0 = never), not {json.dumps(value)}")
    value = merged["cliReleasesKeep"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise HostError(f"policy cliReleasesKeep must be a whole number (0 = off), not {json.dumps(value)}")
    for key in ("coordinatorRoots", "releaseScratchRoots", "dedupeRoots"):
        if not isinstance(merged[key], list) or not all(isinstance(r, str) and r.strip() and "\x00" not in r for r in merged[key]):
            raise HostError(f"policy {key} must be a list of folder paths, not {json.dumps(merged[key])}")
    value = merged["coordinatorJobCommand"]
    if not isinstance(value, list) or not value or not all(isinstance(part, str) and part for part in value):
        raise HostError(f"policy coordinatorJobCommand must be a command as a non-empty list of strings, not {json.dumps(value)}")
    list_cmd = merged["coordinatorJobListCommand"]
    if list_cmd is not None and (not isinstance(list_cmd, list) or not list_cmd or not all(isinstance(part, str) and part for part in list_cmd)):
        raise HostError(f"policy coordinatorJobListCommand must be null or a non-empty list of strings, not {json.dumps(list_cmd)}")
    value = merged["agentScratchIdleMaxEntries"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise HostError(f"policy agentScratchIdleMaxEntries must be a whole number of at least 1, not {json.dumps(value)}")
    value = merged["agentScratchIdleMaxBytes"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise HostError(f"policy agentScratchIdleMaxBytes must be a whole number of at least 0, not {json.dumps(value)}")
    value = merged["agentScratchIdleMaxSeconds"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise HostError(f"policy agentScratchIdleMaxSeconds must be a whole number of at least 1, not {json.dumps(value)}")
    value = merged["reapOpenTerminalGraceHours"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise HostError(f"policy reapOpenTerminalGraceHours must be 0 (never) or more hours, not {json.dumps(value)}")
    value = merged["diskWarnPercent"]
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise HostError(f"policy diskWarnPercent must be a whole number from 1 to 100, not {json.dumps(value)}")
    high, low = merged["cleanAtPercent"], merged["cleanToPercent"]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (high, low)):
        raise HostError("clean goals must be finite numbers satisfying 0 < cleanToPercent < cleanAtPercent <= 100 (cleanAtPercent=0 disables auto clean)")
    # Keep 0 in the effective policy so automatic clean remains off. Manual clean's effective high is 85.
    effective_high = 85 if high == 0 else high
    if not 0 < low < effective_high <= 100:
        raise HostError("clean goals must satisfy 0 < cleanToPercent < cleanAtPercent <= 100 (auto off uses a manual high of 85)")
    if not isinstance(merged["cleanEscalate"], bool):
        raise HostError(f"policy cleanEscalate must be true or false, not {json.dumps(merged['cleanEscalate'])}")
    for key, high in (("cleanEscalateRepoHours", 24 * 365), ("cleanEscalateWorktreeHours", 24 * 365), ("cleanEscalateJobHours", 24 * 365),
                      ("cleanEscalatePinnedHours", 24 * 365), ("cleanSteadyHours", 24 * 365), ("cleanSteadyRepoDays", 365),
                      ("cleanSteadyJobHours", 24 * 365), ("cleanEmergencyHours", 24 * 365)):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or not (0 if key == "cleanSteadyHours" else 1) <= value <= high:
            raise HostError(f"policy {key} must be a whole number from {0 if key == 'cleanSteadyHours' else 1} to {high}, not {json.dumps(value)}")
    for key in ("scratchRegenIdleHours", "scratchWorktreeIdleHours"):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 24 * 365:
            raise HostError(f"policy {key} must be a whole number of hours from 0 (off) to 8760, not {json.dumps(value)}")
    value = merged["taggedCacheIdleHours"]
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 24 * 365:
        raise HostError(f"policy taggedCacheIdleHours must be a whole number from 0 (off) to 8760, not {json.dumps(value)}")
    if not isinstance(merged["cleanEmergencyPercent"], int) or isinstance(merged["cleanEmergencyPercent"], bool) \
            or not 0 <= merged["cleanEmergencyPercent"] <= 100:
        raise HostError(f"policy cleanEmergencyPercent must be a whole number from 0 (off) to 100, not {json.dumps(merged['cleanEmergencyPercent'])}")
    for key, high in (("cleanGrowthGB", 1000), ("cleanFloorGB", 1000), ("parkedReapHours", 24 * 365), ("projectIdleHours", 24 * 365)):
        value = merged[key]
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= high:
            raise HostError(f"policy {key} must be a whole number from 0 to {high}, not {json.dumps(value)}")
    value = merged["reapAuditSeconds"]
    if not isinstance(value, int) or isinstance(value, bool) or not 5 <= value <= 3600:
        raise HostError(f"policy reapAuditSeconds must be a whole number of seconds from 5 to 3600, not {json.dumps(value)}")
    value = merged["worktreeIdleDays"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise HostError(f"policy worktreeIdleDays must be a whole number of days (0 = never), not {json.dumps(value)}")
    if merged["archiveBundleMode"] not in ("self-contained", "thin-local"):
        raise HostError(f'policy archiveBundleMode must be "self-contained" or "thin-local", not {json.dumps(merged["archiveBundleMode"])}')
    if merged["cloneArchive"] not in ("archive", "keep"):
        raise HostError(f'policy cloneArchive must be "archive" or "keep", not {json.dumps(merged["cloneArchive"])}')
    if merged["cloneProtectedCopies"] not in ("keep", "remove"):
        raise HostError(f'policy cloneProtectedCopies must be "keep" or "remove", not {json.dumps(merged["cloneProtectedCopies"])}')
    if merged["agentScratchProtectedCopies"] not in ("keep", "archive"):
        raise HostError('policy agentScratchProtectedCopies must be "keep" or "archive"')
    if merged["agentScratchProtectedCopies"] == "archive" and merged["cloneArchive"] != "archive":
        raise HostError('policy agentScratchProtectedCopies "archive" needs cloneArchive "archive"')
    if merged["cloneProtectedCopies"] == "remove" and merged["cloneArchive"] != "archive":
        raise HostError('policy cloneProtectedCopies "remove" needs cloneArchive "archive": secret copies are archived before they go',
                        'set cloneArchive to "archive", or cloneProtectedCopies to "keep"')


def reap_home() -> Path:
    """The home whose folders the reaper may touch. TRIMREAPER_HOME (tests, a second instance) wins over the config file."""
    override = os.environ.get("TRIMREAPER_HOME") or config().get("home")
    if not override:
        return Path.home()
    home = Path(override).expanduser()
    if not home.is_absolute():
        raise HostError(f"the reap home must be an absolute path, not {override!r}", "set TRIMREAPER_HOME or `home` to an absolute path")
    return home


def expand(value: str) -> Path:
    """A configured path: `~` is the reap home, never the HOME variable of whoever runs the command."""
    path_form(value)
    if value == "~" or value.startswith("~/"):
        return reap_home() / value[2:]
    return Path(value)


def configured(key: str) -> Path | None:
    value = config().get(key)
    return expand(value) if value is not None else None


def state_dir() -> Path:
    return configured("stateDir")


def disabled_root(name: str) -> Path:
    """A root that is switched off: a path inside the state folder that is never created, so nothing is ever found there."""
    return state_dir() / "disabled" / name


# ---- folder layout the engine asks for ------------------------------------------------------------------------------

def reap_clone_bases() -> list[tuple[Path, str | None]]:
    return [(expand(base["path"]), base.get("prefix")) for base in config()["cloneBases"]]


def reap_cache_root() -> Path:
    return configured("cacheRoot")


def reap_archive_root() -> Path:
    return configured("archiveRoot")


def reap_offload_root() -> Path | None:
    """The overflow volume's mirror of the reap home (`<offload.root>/home`), or None when offload is not configured. The
    engine treats folders below it as home folders that moved: their retention rules still apply there."""
    cfg = config().get("offload")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("root"), str):
        return None
    return expand(cfg["root"]) / "home"


# getattrlist(2) for the inode and the clone id of one file: ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_FILEID, then ATTR_CMNEXT_CLONEID in the
# extended common group (FSOPT_ATTR_CMN_EXTENDED), never following a link at the path's end (FSOPT_NOFOLLOW).
CLONE_REQUEST = struct.pack("=HHIIIII", 5, 0, 0x80000000 | 0x02000000, 0, 0, 0, 0x100)
CLONE_OPTIONS = 0x1 | 0x20
CLONE_CALL: list = [None]   # resolved on first use; False where the system has none


def reap_clone_id(path: str, ino: int) -> int | None:
    """The id APFS gives a file's data: pure clones of each other have the same one, and a clone that is written to gets a new one.
    None when the system or volume has none, or `path` no longer is inode `ino`. Metadata only; the file is never opened."""
    if CLONE_CALL[0] is None:
        call = False
        if os.uname().sysname == "Darwin":
            try:
                call = ctypes.CDLL(None).getattrlist
                call.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_ulong)
            except (OSError, AttributeError):
                call = False
        CLONE_CALL[0] = call
    if not CLONE_CALL[0]:
        return None
    out = ctypes.create_string_buffer(64)
    if CLONE_CALL[0](os.fsencode(path), CLONE_REQUEST, out, 64, CLONE_OPTIONS) != 0:
        return None
    _, _, _, _, _, returned, found, clone = struct.unpack_from("=I5IQQ", out)
    return clone if returned & 0x100 and found == ino else None


def reap_agent_scratch_root() -> Path:
    return configured("scratchRoot") or disabled_root("scratch")


def reap_release_root() -> Path:
    return configured("releaseRoot") or disabled_root("releases")


def reap_release_evidence_root() -> Path:
    return configured("releaseEvidenceRoot") or disabled_root("release-evidence")


def reap_receipt_dir() -> Path:
    return state_dir() / "reaper"


def reap_queue_state() -> Path:
    return configured("buildQueueStateDir") or state_dir() / "build-queue"


def reap_output_ownership(source: str, output: str) -> dict:
    # Only producer-written, identity-bound records activate the exact-output route.
    # A missing registry keeps legacy/unmanaged outputs on the existing strict route.
    from . import core
    return core.reap_registered_output_ownership(source, output)


def reap_worktree_homes() -> list[Path] | None:
    """Folders where agent tools keep worktrees, as configured; None means the clean pass's built-in list."""
    homes = config().get("worktreeHomes")
    return None if homes is None else [expand(path) for path in homes]


def app_version(app: Path | None) -> str | None:
    if app is None:
        return None
    from . import core
    return core.reap_app_version(app)


def app_identity(app: Path | None) -> dict:
    """The version, the bundle identifier and the bundle name of a macOS app, as the installer reads them."""
    if app is None:
        return {"version": None, "identifier": None, "name": None}
    from . import core
    version, identifier = core.reap_app_plist(app)
    name = app.name[:-4] if app.name.endswith(".app") else app.name
    return {"version": version if isinstance(version, str) and re.match(r"^\d+\.\d+\.\d+", version) else None,
            "identifier": identifier or None, "name": name.strip() or None}


def reap_release_marks() -> dict:
    """The installed version, the single rollback, and the identity of the installed product: its bundle identifier
    and its name. Unknown (unset or unreadable) keeps every release candidate."""
    release = config().get("release") or {}
    installed, rollback = release.get("installedApp"), release.get("rollbackApp")
    identity = app_identity(expand(installed) if installed else None)
    return {"installed": identity["version"],
            "rollback": app_version(expand(rollback) if rollback else None),
            "identifier": identity["identifier"], "name": identity["name"]}


# ---- time, policy, disk ---------------------------------------------------------------------------------------------

def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts if ts is not None else now()))


def load_policy() -> dict:
    """Every key, always: the engine's own fallbacks for a missing key are not this host's defaults."""
    stored = config()["policy"]
    check_policy(stored)
    return {**DEFAULT_POLICY, **stored}


def disk_state() -> dict | None:
    """Read df Used/Available, not APFS shared-container total-minus-free."""
    from . import core
    volume = config().get("diskVolume")
    for path in ((volume,) if volume else ("/System/Volumes/Data", "/")):
        disk = core.reap_disk_state(path)
        if disk:
            return disk
    if volume:
        raise HostError(f"diskVolume {volume} cannot be measured", "fix diskVolume or remove it")
    return None


def disk_level(policy: dict, disk: dict | None) -> str:
    """"warn" at or above diskWarnPercent (the engine treats anything but "ok" as disk pressure), else "ok"."""
    if not disk:
        return "ok"
    return "warn" if disk["usedPercent"] >= policy["diskWarnPercent"] else "ok"


def live_all() -> list[dict]:
    """Live terminals. The standalone host runs no terminals; a job's running processes are caught by the in-use probes."""
    return []


# ---- the job store --------------------------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, cwd TEXT, created_at REAL NOT NULL,
  started_at REAL, finished_at REAL, terminal_id TEXT, meta TEXT
);
CREATE INDEX IF NOT EXISTS jobs_terminal_id ON jobs(terminal_id);
CREATE TABLE IF NOT EXISTS cleanup_records (terminal_id TEXT PRIMARY KEY, status TEXT NOT NULL, recorded_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, subject TEXT, actor TEXT, data TEXT
);
"""


@contextmanager
def db():
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "state.sqlite3"
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        yield conn
    finally:
        conn.close()


def row(conn, sql: str, args=()):
    found = conn.execute(sql, args).fetchone()
    return dict(found) if found else None


def rows(conn, sql: str, args=()):
    return [dict(found) for found in conn.execute(sql, args).fetchall()]


def meta_json(conn, key: str) -> dict:
    """A JSON object stored in the meta table, or {} when absent or unreadable."""
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
    try:
        value = json.loads(stored["value"]) if stored else {}
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


@contextmanager
def txn(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def log_event(conn, kind: str, subject: str | None = None, actor: str | None = None, data: dict | None = None):
    conn.execute("INSERT INTO events(ts,kind,subject,actor,data) VALUES(?,?,?,?,?)",
                 (now(), kind, subject, actor, json.dumps(data or {}, sort_keys=True)))


def clean_release_event_token(conn) -> int:
    """Stable release generation, not a timer or deletion authorization.

    Only an actual transition to a finished job status or an evidenced scope release can retry unresolved clean work.
    Reap results, blocked reports, ordinary job edits and ticks never advance this token. All clean safety gates still run.
    """
    # JSON may have been written by an older/external caller; malformed data cannot create a release or abort a tick.
    found = conn.execute("""
        SELECT COALESCE(MAX(id), 0) FROM events
        WHERE CASE WHEN json_valid(data) THEN
            (kind = 'job.status'
             AND json_extract(data, '$.to') IN ('done', 'failed', 'cancelled')
             AND json_extract(data, '$.from') IN
                 ('queued', 'approved', 'running', 'blocked', 'parked', 'interrupted'))
            OR (kind = 'cleanup.scope_released'
                AND json_type(data, '$.evidence') = 'text'
                AND length(trim(json_extract(data, '$.evidence'))) > 0)
        ELSE 0 END
    """).fetchone()
    return found[0]


def job_meta(job: dict | None) -> dict:
    try:
        meta = json.loads(job["meta"]) if job and job.get("meta") else {}
    except (ValueError, TypeError):
        return {}
    return meta if isinstance(meta, dict) else {}


def job_wait(job: dict | None) -> dict | None:
    """The job this job waits on ({"job": "J-NNNN"}): a job that waits on another keeps the other's artifacts."""
    wait = job_meta(job).get("waitingOn")
    return wait if isinstance(wait, dict) and isinstance(wait.get("job"), str) else None


def whole_title(text, limit: int = TITLE_LIMIT) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut and not text[limit - 1].isspace():
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "…"


def require(params: dict, key: str, kind=str):
    value = params.get(key)
    if value is None or (kind is str and not str(value).strip()):
        raise HostError(f"missing required parameter: {key}")
    if kind is int:
        try:
            return int(value)
        except (TypeError, ValueError):
            raise HostError(f"{key} must be an integer")
    return str(value) if kind is str else value


def actor_of(params: dict) -> str:
    return str(params.get("actor") or os.environ.get("TRIMREAPER_ACTOR") or "cli")[:64]
