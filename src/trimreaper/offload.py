"""Overflow to an external volume: move cold folders there, leave a symlink behind.

Regenerable output inside a candidate (node_modules, .next, .open-next, .astro, .turbo, __pycache__, a Cargo target's debug,
incremental and release/{deps,build}) is deleted first through the cleaner's guarded removal and never copied. Nothing else is
deleted before the copy is proved. A folder moves only when it is idle (nothing changed inside for
`quietMinutes` or its job finished), no process has it open, and the volume is mounted with room to spare. The original path becomes a symlink
into the overflow root, so every tool keeps working; `restore` brings a folder back. Every step writes a receipt first.

There is no fixed age. A folder is judged by whether anything is using it:
  - a folder of a finished job (done, failed, cancelled) moves as soon as no process has it open;
  - a folder of a job that is still live never moves, and a moved one is copied back once its job is live again;
  - any other folder moves when no process has it open and nothing in it changed for `quietMinutes`.
Whatever its job says, a folder in use for work stays, judged from the folder itself and not from a marker someone must
remember to leave:
  - a git repository or worktree inside it with uncommitted changes (`git-dirty`), or whose checked-out branch has commits
    its upstream lacks or has no upstream on a remote (`git-unpushed`); a clean, fully pushed one may move;
  - a file inside it that was read within the quiet time (`read-within-Nmin`), where the volume records access times;
    where it does not, only changes count and the receipt says so (`reads`);
  - release artifacts: a folder named like a release (`releaseNamePattern`) or holding a `releaseMarkers` entry (`wt`)
    that holds a non-empty `releaseArtifacts` child (`out`, `dist`, `release`, `unz`): neither it nor, with keepFolder,
    any of its children moves (`release-artifacts`).
The biggest qualifying folders go first, and the pass stops once the disk is back under `cleanToPercent`
(`--all` ignores that goal and moves everything that qualifies).

Configuration (config.json, key `offload`):
    {"root": "/Volumes/Disk/Overflow", "minFreeGB": 20, "quietMinutes": 60,
     "jobStatusCommand": ["/path/to/tool", "list-jobs"],
     "sources": [{"path": "~/.cache/jobs", "children": true, "jobs": true}]}
`children: true` moves each direct child separately; otherwise the source folder itself moves. `keepFolder: true` (with
`children`) keeps every child a real directory holding real files and moves only that child's subfolders (and none of them while a sibling in that child changed within the quiet time or a process
has its working directory or a file open under it: `parent-active` in `kept`), so a tool that
refuses symlinks (a job store reading `J-0042/coordination.jsonl`) still works; links made by an earlier version are split
or copied back the same way. `jobs: true` reads a job
number (J-0042) from each child's name and asks `jobStatusCommand`, which prints JSON: {"J-0042": "done"} or
{"jobs": [{"id": "J-0042", "status": "done"}]}.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import clean, core, host

DAY = 86400
WALK_ENTRIES = 400_000
WALK_SECONDS = 20
MODEL_WEIGHT_EXTS = (".gguf", ".safetensors")
PARTIAL_RE = re.compile(r"^\.offload-(?P<name>.+?)(?:\.(?P<pid>\d+))?\.partial$")
# What a killed run can leave: the original of a move, the copy of a return, the overflow folder of a return, a link being split.
UNFINISHED_RE = re.compile(r"^\.offload-(?P<name>.+)\.(?:old|restoring|returning|splitting)$")
PARTIAL_QUIET_SECONDS = 3600
PARTIAL_SCAN_DEPTH = 4
COARSE_TIME_NS = 2_000_000_000
JOB_NAME = re.compile(r"[Jj]-?(\d{4,5})")
FINISHED = {"done", "failed", "cancelled"}
LIVE = {"queued", "approved", "running", "blocked"}  # parked and interrupted jobs are idle: the quiet rule decides
SETTLE_SECONDS = 300  # a finished job's folder must still have been quiet this long (late writes, a closing process)
README = ("This folder is TrimReaper's overflow: cold folders moved off the Mac's internal disk.\n"
          "Each folder keeps its home-relative path below here, and the original location is a symlink to it.\n"
          "Bring one back with `trimreaper offload restore <original path>`.\n")


RELEASE_ARTIFACTS = ["out", "dist", "release", "unz"]  # children holding built release output awaiting publication
RELEASE_MARKERS = ["wt"]  # a sibling that marks a folder as a release workspace (its worktree)
RELEASE_NAME = r"(?i)^(rel|release)([-_.\d]|$)|^v\d+\.\d+"  # folder names that read as a release
MAX_REPOS = 50  # more git repositories than this inside one folder cannot all be proved idle in a pass: it stays
SETTING_KEYS = {"root", "minFreeGB", "toPercent", "quietMinutes", "jobStatusCommand", "sources", "releaseArtifacts", "releaseMarkers", "releaseNamePattern"}


def settings() -> dict | None:
    cfg = host.config().get("offload")
    if not cfg:
        return None
    return {"root": host.expand(cfg["root"]), "minFreeGB": cfg.get("minFreeGB", 20), "quietMinutes": cfg.get("quietMinutes", 60),
            "toPercent": cfg.get("toPercent"),
            "jobStatusCommand": cfg.get("jobStatusCommand"), "sources": cfg.get("sources", []),
            "release": {"artifacts": [n.lower() for n in cfg.get("releaseArtifacts", RELEASE_ARTIFACTS)],
                        "markers": [n.lower() for n in cfg.get("releaseMarkers", RELEASE_MARKERS)],
                        "pattern": re.compile(cfg.get("releaseNamePattern", RELEASE_NAME))}}


def job_statuses(cfg: dict) -> dict:
    """{"J-0042": "done"} from the configured command; raises HostError naming the cause when it fails."""
    command = cfg.get("jobStatusCommand")
    if not command:
        return {}
    argv = [str(host.expand(part)) if part.startswith("~/") else part for part in command]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise host.HostError(f"jobStatusCommand failed to run: {error}")
    if result.returncode:
        raise host.HostError(f"jobStatusCommand exited {result.returncode}: {result.stderr.strip()[:200]}")
    try:
        data = json.loads(result.stdout)
    except ValueError as error:
        raise host.HostError(f"jobStatusCommand did not print JSON: {error}")
    rows = data.get("jobs") if isinstance(data, dict) and isinstance(data.get("jobs"), list) else None
    if rows is not None:
        data = {row["id"]: row["status"] for row in rows if isinstance(row, dict) and "id" in row and "status" in row}
    if not isinstance(data, dict) or not data:
        raise host.HostError("jobStatusCommand printed no jobs; refusing to guess which are finished")
    return {str(k).upper(): str(v) for k, v in data.items()}


def job_of(name: str) -> str | None:
    match = JOB_NAME.search(name)
    return f"J-{match.group(1)}" if match else None


def check(cfg: dict, path: Path) -> None:
    """Config shape, named failures."""
    if not isinstance(cfg, dict) or set(cfg) - SETTING_KEYS:
        raise host.HostError(f"{path}: offload takes root, minFreeGB, toPercent, quietMinutes, jobStatusCommand, sources, releaseArtifacts, "
                             "releaseMarkers and releaseNamePattern only")
    for key in ("releaseArtifacts", "releaseMarkers"):
        names = cfg.get(key, [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n and "/" not in n for n in names):
            raise host.HostError(f"{path}: offload.{key} must be a list of folder names")
    pattern = cfg.get("releaseNamePattern", RELEASE_NAME)
    try:
        re.compile(pattern)
    except (re.error, TypeError) as error:
        raise host.HostError(f"{path}: offload.releaseNamePattern must be a regular expression ({error})")
    command = cfg.get("jobStatusCommand")
    if command is not None and (not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command)):
        raise host.HostError(f"{path}: offload.jobStatusCommand must be a command as a list of strings")
    minutes = cfg.get("quietMinutes", 60)
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes < 0:
        raise host.HostError(f"{path}: offload.quietMinutes must be a number of minutes, not {json.dumps(minutes)}")
    if not isinstance(cfg.get("root"), str):
        raise host.HostError(f"{path}: offload.root must be a path")
    host.path_form(cfg["root"])
    goal = cfg.get("toPercent")
    if goal is not None and (isinstance(goal, bool) or not isinstance(goal, (int, float)) or not 0 < goal <= 100):
        raise host.HostError(f"{path}: offload.toPercent must be a used percent above 0 and at most 100, not {json.dumps(goal)}")
    free = cfg.get("minFreeGB", 20)
    if isinstance(free, bool) or not isinstance(free, (int, float)) or free < 0:
        raise host.HostError(f"{path}: offload.minFreeGB must be a number of at least 0")
    sources = cfg.get("sources", [])
    if not isinstance(sources, list):
        raise host.HostError(f"{path}: offload.sources must be a list")
    for source in sources:
        if not isinstance(source, dict) or set(source) - {"path", "quietMinutes", "children", "minMB", "jobs", "keepFolder"} or not isinstance(source.get("path"), str):
            raise host.HostError(f"{path}: offload source {json.dumps(source)} needs a path and may have quietMinutes, children, minMB, jobs, keepFolder")
        host.path_form(source["path"])
        if source.get("keepFolder") and not source.get("children"):
            raise host.HostError(f"{path}: offload source keepFolder needs children")
        if source.get("jobs") and not command:
            raise host.HostError(f"{path}: a source with jobs needs offload.jobStatusCommand")
        minutes = source.get("quietMinutes", 0)
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes < 0:
            raise host.HostError(f"{path}: offload source quietMinutes must be a number of minutes, not {json.dumps(minutes)}")


def mount_of(path: Path) -> Path:
    path = Path(os.path.realpath(path))
    while not os.path.ismount(path) and path != path.parent:
        path = path.parent
    return path


def volume_ready(root: Path) -> str | None:
    """None when the overflow volume is mounted, separate from the home disk, and writable; else the cause."""
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    mount = mount_of(probe)
    if mount == Path("/"):
        return f"the volume under {root} is not mounted (plug in the drive)"
    if os.stat(mount).st_dev == os.stat(host.reap_home()).st_dev:
        return f"{root} is on the same disk as the home folder"
    if not os.access(probe, os.W_OK):
        return f"{probe} is not writable"
    return None


def tree_stats(path: Path) -> dict:
    """Entries, bytes, newest change (mtime/ctime), newest read (atime of a regular file outside `.git` metadata, which
    this tool's own git probes read), the git repositories (folders holding a `.git` entry) and any non-copyable special
    file (socket, FIFO, device node) of a tree; never follows links. `complete` False when a bound hit."""
    start, entries, size, newest, read = time.time(), 0, 0, 0.0, 0.0
    stack, complete, repos, special, model_weight = [(str(path), False)], True, [], None, None
    while stack:
        current, metadata = stack.pop()
        try:
            info = os.lstat(current)
            if not (metadata and git_fetch_noise(current, info)):
                newest = max(newest, changed_entry(info))
            entries += 1
            if stat.S_ISREG(info.st_mode):
                size += info.st_blocks * 512
                if not metadata:
                    read = max(read, info.st_atime)
                if model_weight is None:
                    lower_name = os.path.basename(current).lower()
                    for ext in MODEL_WEIGHT_EXTS:
                        if lower_name.endswith(ext):
                            model_weight = ext
                            break
            elif stat.S_ISDIR(info.st_mode):
                with os.scandir(current) as it:
                    for entry in it:
                        git = core.reap_is_git(entry.name)
                        if git and not metadata:
                            repos.append(current)
                        stack.append((entry.path, metadata or git))
            elif stat.S_ISSOCK(info.st_mode):
                special = special or "socket"
            elif stat.S_ISFIFO(info.st_mode):
                special = "fifo" if special in (None, "socket") else special
            elif stat.S_ISBLK(info.st_mode) or stat.S_ISCHR(info.st_mode):
                special = "device" if special in (None, "socket") else special
        except OSError:
            complete = False
        if entries > WALK_ENTRIES or time.time() - start > WALK_SECONDS:
            complete = False
            break
    return {"entries": entries, "bytes": size, "newest": newest, "read": read, "repos": repos, "special": special,
            "modelWeight": model_weight, "complete": complete}


def changed_entry(info: os.stat_result) -> float:
    return max(info.st_mtime, info.st_ctime)


GIT_FETCH_NOISE = (os.sep + "objects" + os.sep, os.sep + "refs" + os.sep + "remotes" + os.sep,
                   os.sep + "logs" + os.sep + "refs" + os.sep + "remotes" + os.sep)


def git_fetch_noise(current: str, info: os.stat_result) -> bool:
    """Inside `.git` metadata, what a background `git fetch` rewrites without anyone working in the repository: folder
    entries, FETCH_HEAD, objects and remote-tracking refs. Real local work (commit, checkout, stage, rebase) always rewrites
    a regular file outside these (index, HEAD, refs/heads, logs/HEAD), so it is still seen. Before 0.28.6 a daily fetch of
    every repository made all of ~/dev look changed within 14 days and nothing there was ever offloaded."""
    if stat.S_ISDIR(info.st_mode) or os.path.basename(current) == "FETCH_HEAD":
        return True
    return any(part in current for part in GIT_FETCH_NOISE)


def recent_change(path: str, cutoff: float, scan: dict | None = None, reads: bool = False) -> tuple[float | None, bool]:
    """(newest change time, complete) of a tree, stopping at the first change after `cutoff`; never follows links.
    With `reads`, a read (atime) of a regular file outside `.git` metadata after `cutoff` counts too and comes back
    negative (-time), so the caller can name it. `scan` carries one clock and one entry count shared by every tree of a
    kept folder; a bound hit is incomplete."""
    scan = scan if scan is not None else {}
    scan.setdefault("start", time.time())
    scan.setdefault("entries", 0)
    stack = [(path, False)]
    while stack:
        current, metadata = stack.pop()
        try:
            info = os.lstat(current)
            if changed_entry(info) > cutoff and not (metadata and git_fetch_noise(current, info)):
                return changed_entry(info), True
            if reads and not metadata and stat.S_ISREG(info.st_mode) and info.st_atime > cutoff:
                return -info.st_atime, True
            scan["entries"] += 1
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(current) as it:
                    stack.extend((entry.path, metadata or core.reap_is_git(entry.name)) for entry in it)
        except OSError:
            return None, False
        if scan["entries"] > WALK_ENTRIES or time.time() - scan["start"] > WALK_SECONDS:
            return None, False
    return None, True


_MOUNTS: dict = {}


def mount_table() -> list[tuple[str, set]]:
    """(mount point, options) of every mounted volume, from `mount`; empty when it cannot be read."""
    try:
        result = subprocess.run(["mount"], capture_output=True, text=True, errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        match = re.match(r"^.+? on (.+?) (?:type \S+ )?\(([^()]*)\)$", line)
        if match:
            rows.append((match.group(1), {o.strip().lower() for o in match.group(2).split(",")}))
    return rows


def reads_recorded(path: Path) -> str | None:
    """None when the volume holding `path` records file access times, else why not. Read from the mount options of the
    volume with the same device (`noatime` turns them off; macOS APFS otherwise records the first read after each write)."""
    try:
        device = os.lstat(path).st_dev
    except OSError as error:
        return f"unknown ({error.__class__.__name__})"
    if device not in _MOUNTS:
        verdict = "unknown (no mount entry for the volume)"
        for point, options in mount_table():
            try:
                if os.stat(point).st_dev != device:
                    continue
            except OSError:
                continue
            verdict = "the volume is mounted noatime" if "noatime" in options else None
            break
        _MOUNTS[device] = verdict
    return _MOUNTS[device]


def git_dir_gone(repo: str) -> str | None:
    """The missing git dir a worktree's `.git` file names (its repository was deleted), else None. Such a folder has no history left to
    lose or to prove: its files are all there is, and moving them keeps them whole."""
    dot_git = os.path.join(repo, ".git")
    if not os.path.isfile(dot_git) or os.path.islink(dot_git):
        return None
    target = clean.clean_pointer_target(dot_git)
    return target if target and not os.path.isfile(os.path.join(target, "HEAD")) else None


def git_in_use(repo: str, gone_ok: bool = False) -> str | None:
    """None when a repository or worktree is clean with its checked-out branch fully on its remote upstream; else
    `git-dirty:...` (uncommitted changes, or cleanliness that cannot be proved) or `git-unpushed:...`. Uses the
    cleaner's fenced git probes (core.reap_git*), which never take optional locks or rewrite the index. With `gone_ok` (a finished
    job's worktree) a git dir that no longer exists is not work in progress."""
    if gone_ok and git_dir_gone(repo):
        return None
    try:
        with core.reap_git_session(repo):
            code, out = core.reap_git_clean_closed(repo, protected_ok=True)
            if code:
                return f"git-dirty:unproven:status-exit-{code}"
            if out.strip():
                return "git-dirty:" + ",".join(sorted({line[:2].strip() or "?" for line in out.splitlines()}))
            code, branch = core.reap_git(repo, "symbolic-ref", "-q", "HEAD")
            if code == 0:
                name = branch.strip().removeprefix("refs/heads/")
                code, upstream = core.reap_git(repo, "rev-parse", "--symbolic-full-name", f"{name}@{{upstream}}")
                upstream = upstream.strip()
                if code != 0 or not upstream.startswith("refs/remotes/"):
                    return f"git-unpushed:no-upstream:{name}"
                code, ahead = core.reap_git(repo, "rev-list", "--count", "HEAD", "--not", upstream)
                if code != 0 or not ahead.strip().isdigit():
                    return f"git-unpushed:unproven:rev-list-exit-{code}"
                if int(ahead):
                    return f"git-unpushed:{int(ahead)}:{name}"
            code, ahead = core.reap_git(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
            if code != 0 or not ahead.strip().isdigit():
                return f"git-unpushed:unproven:rev-list-exit-{code}"
            if int(ahead):
                return f"git-unpushed:{int(ahead)}:detached"
    except core.ReapRefused as refused:
        return f"git-dirty:unproven:{refused}"
    return None


def git_refusal(path: Path, stats: dict, gone_ok: bool = False) -> str | None:
    """The first repository at or under `path` that is work in progress, named with its place in the folder.
    A directory that carries a valid CACHEDIR.TAG (and is not itself a git repository) is a tool-managed cache: clean
    nested upstream checkouts without a tracking upstream (such as package-manager caches) are not user work in
    progress, while uncommitted local edits (`git-dirty:`) are still honoured."""
    tagged_cache = not os.path.lexists(path / ".git") and core.reap_cachedir_tagged(str(path))
    repos = stats.get("repos")
    if repos is None:  # stats from elsewhere: look for repositories now
        repos = [str(path)] if os.path.lexists(path / ".git") else []
    if len(repos) > MAX_REPOS:
        return f"git-dirty:unproven:{len(repos)}-repositories"
    for repo in sorted(repos):
        why = git_in_use(repo, gone_ok)
        if why:
            if tagged_cache and why.startswith("git-unpushed:"):
                continue
            place = os.path.relpath(repo, path)
            return why if place == "." else f"{why} ({place})"
    return None


def release_refusal(folder: Path, rules: dict | None) -> str | None:
    """`release-artifacts:<names>` when `folder` reads as a release workspace (its name matches the pattern, or it holds a
    marker such as `wt`) and holds a non-empty artifact child (`out`, `dist`, `release`, `unz`) or one already moved."""
    if not rules or not rules["artifacts"]:
        return None
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    folded = {name.lower(): name for name in names}
    held = []
    for key in rules["artifacts"]:
        child = folder / folded[key] if key in folded else None
        if child is None:
            continue
        try:
            if child.is_symlink():
                held.append(folded[key])
            elif child.is_dir():
                with os.scandir(child) as it:
                    if any(True for _ in it):
                        held.append(folded[key])
        except OSError:
            held.append(folded[key])
    if held and (rules["pattern"].search(folder.name) or any(m in folded for m in rules["markers"])):
        return "release-artifacts:" + ",".join(sorted(held))
    return None


def parent_active(item: dict, quiet: float, table: dict, now: float, shared: dict | None = None) -> str | None:
    """With keepFolder the kept folder is used as a whole: a cold subfolder stays while a sibling changed within
    `quiet` or a process has its cwd or a file open anywhere under the kept folder, including inside a sibling an earlier
    pass moved to the overflow volume (now a link, whose process paths are the real ones there). `shared` holds one scan
    budget and the sibling results for every item of the folder; None scans afresh."""
    parent = item.get("parent")
    if parent is None:
        return None
    shared = item["siblings"] if shared is None else shared
    found, scan, peers = shared.setdefault("found", {}), shared.setdefault("scan", {}), shared.get("peers", {})
    try:
        names = sorted(os.listdir(parent))
    except OSError as error:
        return f"parent-active: unreadable {error.__class__.__name__}"
    linked, reads = [], item.get("reads") == "recorded" and item.get("readQuiet", True)
    for name in names:
        if name == item["path"].name or name.startswith(".offload-"):
            continue
        if os.path.islink(parent / name):
            linked.append(name)
            continue
        if name not in found:
            seen = peers.get(name, {}).get("stats")
            if seen and seen["complete"] and seen["newest"] <= now - quiet and (not reads or seen.get("read", 0) <= now - quiet):
                found[name] = (None, True)  # the pass already walked this sibling as a candidate
            else:
                found[name] = recent_change(str(parent / name), max(now - quiet, shared.get("regen", {}).get(name, peers.get(name, {}).get("regenDone", 0))), scan, reads)
        newest, complete = found[name]
        if newest is not None and newest < 0:
            return f"parent-active: {name} read {max(0, int((now + newest) // 60))} min ago"
        if newest is not None:
            return f"parent-active: {name} changed {max(0, int((now - newest) // 60))} min ago"
        if not complete:
            return f"parent-active: {name} scan incomplete"
    watched = [str(parent)]
    root = item.get("root")
    root_real = os.path.realpath(root) if root is not None else None
    for name in linked:
        link_path = parent / name
        try:
            target = os.path.realpath(link_path, strict=True)
        except FileNotFoundError as error:
            try:
                unresolved = os.path.realpath(link_path, strict=False)
            except OSError:
                return f"parent-active: {name} link cannot be resolved ({error.__class__.__name__})"
            if root_real is not None and not core.reap_inside(unresolved, root_real):
                continue
            return f"parent-active: {name} link cannot be resolved ({error.__class__.__name__})"
        except OSError as error:
            return f"parent-active: {name} link cannot be resolved ({error.__class__.__name__})"
        if root_real is not None and core.reap_inside(target, root_real):
            watched.append(target)
    try:
        for place in watched:
            nobody_has(place, table)
    except core.ReapRefused as refused:
        return f"parent-active: {refused}"
    return None


def candidates(cfg: dict, repair: bool = True, notes: list | None = None) -> list[dict]:
    """Every folder the sources name. With `repair`, links made by an earlier version are split or copied back on the way."""
    home = host.reap_home()
    items = []
    for source in cfg["sources"]:
        base = host.expand(source["path"])
        if base.is_symlink() or not base.is_dir():
            continue
        quiet = max(source.get("quietMinutes", 0), cfg["quietMinutes"]) * 60
        common = {"quiet": quiet, "root": cfg["root"], "jobs": bool(source.get("jobs")), "minBytes": int(source.get("minMB", 0)) * 1024 * 1024,
                  "release": cfg.get("release")}
        if not source.get("children"):
            items.append({"path": base, "owner": base.name, **common})
        elif not source.get("keepFolder"):
            items += [{"path": p, "owner": p.name, **common} for p in sorted(base.iterdir())]
        else:
            for folder in sorted(base.iterdir()):
                if folder.name.startswith(".offload-"):
                    continue  # kept because it differs, or an unfinished swap: nothing in it is moved, linked or removed
                if repair and folder.is_symlink():
                    try:
                        split_link(folder, cfg)
                    except (host.HostError, OSError) as error:
                        if notes is None:
                            raise
                        notes.append({"path": str(folder), "error": str(error)})
                if folder.is_symlink() or not folder.is_dir():
                    continue
                if repair:
                    heal_file_links(folder, cfg, notes)
                shared = {"peers": {}}
                made = [{"path": p, "owner": folder.name, "parent": folder, "siblings": shared, **common}
                        for p in sorted(folder.iterdir()) if p.is_dir() and not p.is_symlink()]
                shared["peers"].update({m["path"].name: m for m in made})
                items += made
    out = []
    for item in items:
        if item["path"].name.startswith(".offload-"):
            continue  # ours: an unfinished swap, or a folder set aside because it differs
        try:
            item["rel"] = item["path"].relative_to(home)
        except ValueError:
            continue
        out.append(item)
    return out


def heal_file_links(folder: Path, cfg: dict, notes: list | None = None) -> None:
    """A link to a single file inside a kept folder (made by an earlier version) is replaced by the file itself, under the rule of
    `restore`. A file that cannot come back now stays a link, and `notes` says why."""
    for entry in sorted(folder.iterdir()):
        if entry.is_symlink() and entry.is_file() and in_root(cfg, os.readlink(entry)):
            try:
                copy_back(entry, Path(os.readlink(entry)))
            except (host.HostError, core.ReapRefused, OSError) as error:
                if notes is None:
                    raise
                notes.append({"path": str(entry), "error": str(error)})


def split_link(folder: Path, cfg: dict) -> None:
    """A whole-folder link from an earlier version becomes a real folder holding one link per entry; nothing is removed from the
    overflow volume. A file that changes while it is copied leaves the link as it was."""
    dest = Path(os.readlink(folder))
    if not in_root(cfg, dest) or not dest.is_dir():
        return
    holding = beside(folder, "splitting")
    holding.mkdir()
    def entries() -> list:
        return sorted((entry.name, stat.S_IFMT(os.lstat(entry).st_mode), os.readlink(entry) if entry.is_symlink() else None) for entry in dest.iterdir())
    try:
        copied, listed = {}, entries()
        for entry in sorted(dest.iterdir()):
            if entry.is_symlink():
                os.symlink(os.readlink(entry), holding / entry.name)
            elif entry.is_dir():
                os.symlink(entry, holding / entry.name)
            elif entry.is_file():
                copied[entry] = tree_state(entry)
                copy_tree(entry, holding / entry.name)
        if entries() != listed or any(tree_state(entry) != before for entry, before in copied.items()):
            raise host.HostError(f"{dest} changed while its files were copied; the link was left in place")
        folder.unlink()
        os.rename(holding, folder)
    except (OSError, host.HostError):
        if not os.path.lexists(folder):
            os.symlink(dest, folder)
        shutil.rmtree(holding, ignore_errors=True)
        raise
    core.reap_receipt({"kind": "offload-split", "path": str(folder), "from": str(dest)})


def scaffolding_fixtures(folder: Path) -> bool:
    """A `fixtures` folder is job test scaffolding (the coordinator's fixture tools own it) when it sits directly in a job folder
    or holds a `ut-fixture-*` folder. A repository's own `tests/fixtures` (source test data, tracked by git) is neither: it moves
    with its repository (0.23.9: 35 GB of repositories and worktrees were kept for holding their source test data)."""
    if folder.name.lower() != "fixtures" or not folder.is_dir() or folder.is_symlink():
        return False
    if JOB_NAME.fullmatch(folder.parent.name):
        return True
    with os.scandir(folder) as entries:
        return any(e.name.startswith("ut-fixture-") for e in entries)


def fixture_refusal(path: Path) -> str | None:
    """A fixture folder is delete-or-keep, never moved: test scaffolding the reaper expires, and a moved copy only hid it from
    the fixture tools (J-4302: 14.7 GB of model weights moved to the overflow disk, then `path-not-canonical`)."""
    if path.name.startswith("ut-fixture-"):
        return "fixture-never-moved"
    try:
        if scaffolding_fixtures(path):
            return "fixture-never-moved"
        children = [c for c in path.iterdir() if c.is_dir() and not c.is_symlink()]
        if len(children) > 2000:
            return "fixtures-unreadable"  # too many children to prove none holds fixtures: keep
        for child in [path, *children]:  # the folder and its children
            if child is not path and (child.name.startswith("ut-fixture-") or scaffolding_fixtures(child)):
                return "holds-fixtures-never-moved"
            if scaffolding_fixtures(child / "fixtures"):
                return "holds-fixtures-never-moved"
    except FileNotFoundError:
        return None
    except OSError:
        return "fixtures-unreadable"
    return None


def enclosing_checkout_refusal(path: Path, parent: Path | None) -> str | None:
    """`tracked-in-checkout:<repo>` when `path` sits inside a git checkout (a `.git` entry in the kept folder or an
    ancestor up to it) and holds files that checkout tracks. Moving such a folder replaces tracked content with a symlink,
    which git reads as every file deleted (`beyond a symbolic link`): a live worktree's corpus was offloaded that way on
    2026-11-30. Only a child whose content git does not track (ignored build output, dependencies) may move; when the
    check cannot be proved the folder stays."""
    if parent is None:
        return None
    repo = None
    for folder in [path.parent, *path.parent.parents]:
        if os.path.lexists(folder / ".git"):
            repo = folder
            break
        if folder == parent or folder == parent.parent:
            break
    if repo is None:
        return None
    rel = os.path.relpath(path, repo)
    try:
        code, out = core.reap_git(str(repo), "ls-files", "-z", "--", rel)
    except core.ReapRefused as refused:
        return f"tracked-in-checkout:unproven:{refused}"
    if code != 0:
        return f"tracked-in-checkout:unproven:ls-files-exit-{code}"
    return f"tracked-in-checkout:{repo.name}" if out.strip("\0").strip() else None


def model_weight_refusal(path: Path, stats: dict) -> str | None:
    """Refuse to offload local model weights (`~/Models` or any folder holding `.gguf`/`.safetensors` weights) so a
    local inference server is never silently served over a symlink from a slow external disk."""
    models_root = host.expand("~/Models")
    try:
        canon_path = Path(os.path.realpath(path))
        canon_models = Path(os.path.realpath(models_root))
        if canon_path == canon_models or canon_models in canon_path.parents:
            return "local-model-weights:models-dir"
    except OSError:
        pass
    if path == models_root or models_root in path.parents:
        return "local-model-weights:models-dir"
    weight = stats.get("modelWeight")
    if weight:
        return f"local-model-weights:{weight}"
    return None


def refusal(item: dict, stats: dict, table: dict, now: float, statuses: dict) -> str | None:
    path = item["path"]
    if path.is_symlink():
        return "already-offloaded" if os.path.realpath(path).startswith(str(item["dest"].parent.parent)) else "symlink"
    if not path.is_dir() or path.name.startswith(".offload-"):
        return "not-a-folder"
    if core.reap_protected(path.name):
        return "protected"
    model_kept = model_weight_refusal(path, stats)
    if model_kept:
        return model_kept
    kept = fixture_refusal(path)
    if kept:
        return kept
    for folder in ([item["parent"]] if item.get("parent") is not None else []) + [path]:
        held = release_refusal(folder, item.get("release"))
        if held:
            return held
    if not stats["complete"]:
        return "walk-incomplete"
    tracked = enclosing_checkout_refusal(path, item.get("parent"))
    if tracked:
        return tracked
    job = job_of(item["owner"]) if item["jobs"] else None
    state = statuses.get(job) if job else None
    if job and state is None:
        return f"job-unknown:{job}"
    if state in LIVE:
        return f"job-live:{job}:{state}"
    if stats.get("special"):
        if stats["special"] == "socket" and state in FINISHED:
            item["skipSockets"] = True
        else:
            return f"special-file:{stats['special']}"
    quiet = SETTLE_SECONDS if state in FINISHED else item["quiet"]
    item["readQuiet"] = not job  # a job's folder is judged by changes and open handles: TrimReaper's and the job tool's own scans reset atime
    if now - stats["newest"] < quiet:
        return f"changed-within-{int(quiet // 60)}min"
    if item.get("reads") == "recorded" and item.get("readQuiet", True) and now - stats.get("read", 0) < quiet:
        return f"read-within-{int(quiet // 60)}min"
    if stats["bytes"] < item["minBytes"]:
        return "below-minimum-size"
    in_use = git_refusal(path, stats, state in FINISHED)
    if in_use:
        return in_use
    item["settled"] = quiet
    active = parent_active(item, quiet, table, now)
    if active:
        return active
    try:
        nobody_has(path, table)
    except core.ReapRefused as refused:
        return str(refused)
    return None


def remove_copy(copy: Path, ignore_errors: bool = True) -> None:
    """Remove a copy of ours that never got a name anyone uses, read-only folders in it included."""
    try:
        if copy.is_symlink() or copy.is_file():
            os.unlink(copy)
        elif copy.is_dir():
            os.chmod(copy, 0o700)
            for current, dirs, _ in os.walk(copy):   # top-down: a folder is opened up before it is listed
                for name in dirs:
                    if not os.path.islink(os.path.join(current, name)):
                        os.chmod(os.path.join(current, name), 0o700)
            shutil.rmtree(copy)
    except OSError:
        if not ignore_errors:
            raise


def copy_tree(source: Path, partial: Path, *, skip_sockets: bool = False) -> None:
    remove_copy(partial, ignore_errors=False)
    partial.parent.mkdir(parents=True, exist_ok=True)
    if skip_sockets and sys.platform != "darwin":   # cp leaves sockets out on macOS, and keeps the extended attributes rsync drops
        partial.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["rsync", "-a", "--no-specials", "--no-devices", f"{source}/", f"{partial}/"],
            capture_output=True, text=True, errors="replace",
        )
        if result.returncode:
            remove_copy(partial)
            raise host.HostError(f"copy of {source} failed: {result.stderr.strip()[:300]}")
        return
    # `cp -pPR`, not `ditto`: ditto folds AppleDouble `._name` files into the copy's metadata, so a tree holding one (an
    # unpacked zip's __MACOSX) never matched its signature and was re-planned every pass and never moved (0.23.9). cp keeps
    # every name, extended attributes (resource forks included), modes, times and symlinks as links.
    result = subprocess.run(["cp", "-pPR", str(source), str(partial)], capture_output=True, text=True, errors="replace")
    if result.returncode:
        remove_copy(partial)
        raise host.HostError(f"copy of {source} failed: {result.stderr.strip()[:300]}")


def xattrs(path) -> tuple:
    """The extended attributes of one entry, never of a link's target. macOS stamps `com.apple.provenance` on its own: left out."""
    if hasattr(os, "listxattr"):
        try:
            return tuple((name, os.getxattr(path, name, follow_symlinks=False)) for name in sorted(os.listxattr(path, follow_symlinks=False)))
        except OSError as error:
            if error.errno in (errno.ENOTSUP, errno.EPERM):
                return ()
            raise
    if sys.platform != "darwin":
        return ()
    libc, target, nofollow = ctypes.CDLL(None, use_errno=True), os.fsencode(path), 1
    libc.listxattr.restype = libc.getxattr.restype = ctypes.c_ssize_t
    libc.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    libc.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    def read(call, *head, tail=()) -> bytes:
        size = call(target, *head, None, 0, *tail, nofollow)
        buffer = ctypes.create_string_buffer(max(size, 1))
        size = size if size <= 0 else call(target, *head, buffer, size, *tail, nofollow)
        if size < 0:
            code = ctypes.get_errno()
            if code in (errno.ENOTSUP, errno.EPERM):
                return b""
            raise OSError(code, os.strerror(code), str(path))
        return buffer.raw[:size]
    names = [name for name in read(libc.listxattr).split(b"\0") if name and name != b"com.apple.provenance"]
    return tuple((os.fsdecode(name), read(libc.getxattr, name, tail=(0,))) for name in sorted(names))


def tree_state(path: Path, *, skip_sockets: bool = False) -> list:
    """Every entry of a tree (or one file), folders and the top (`.`) included, exactly as it is now: relative path, type, size, link
    target, mode, device, inode, mtime and ctime in nanoseconds; the top also with its extended attributes, because our own rename moves
    its ctime. Any change made to the tree changes it. An entry that cannot be read raises."""
    def refuse(error):
        raise error
    rows = []
    def add(rel: str, full: str, *more) -> None:
        info = os.lstat(full)
        kind = stat.S_IFMT(info.st_mode)
        if skip_sockets and kind == stat.S_IFSOCK:
            return
        rows.append((rel, kind, info.st_size if kind == stat.S_IFREG else 0, os.readlink(full) if kind == stat.S_IFLNK else None,
                     info.st_mode, info.st_dev, info.st_ino, info.st_mtime_ns, *more, info.st_ctime_ns))
    add(".", str(path), xattrs(path))
    if rows and rows[0][1] == stat.S_IFDIR:
        for current, dirs, files in os.walk(path, followlinks=False, onerror=refuse):
            dirs.sort()
            for name in sorted(files + dirs):
                full = os.path.join(current, name)
                add(os.path.relpath(full, path), full)
    return rows


def state_before(path: Path, *, skip_sockets: bool = False) -> list:
    """`tree_state` for the start of a copy. A volume that keeps time in steps (HFS+ one second, exFAT ten milliseconds) cannot tell a
    change made in the same step from none, so there the tree must be older than the step first."""
    for _ in range(4):
        rows = tree_state(path, skip_sockets=skip_sockets)
        stamps = [stamp for row in rows for stamp in (row[7], row[-1])]
        if any(stamp % 10_000_000 for stamp in stamps) or max(stamps) < time.time_ns() - COARSE_TIME_NS:
            return rows
        time.sleep(COARSE_TIME_NS / 1e9)
    raise host.HostError(f"{path} keeps changing; nothing was copied")


def state_changed(before: list, after: list, *, renamed: bool = False) -> bool:
    """Whether a tree is no longer what it was. With `renamed`, the ctime of its top is left out: our own rename sets it."""
    return before[1:] != after[1:] or (before[0][:-1] != after[0][:-1] if renamed else before[0] != after[0])


def signature(path: Path, *, skip_sockets: bool = False, state: list | None = None) -> list:
    """What a copy shares with its original: relative path, type, size and link target of every entry, folders included."""
    return [row[:4] for row in (tree_state(path, skip_sockets=skip_sockets) if state is None else state)]


@contextmanager
def offload_lock():
    """Non-blocking exclusive flock serializing live `offload_pass` runs so two concurrent offload processes
    (e.g. a manual run and a scheduled coordinator run) can never race on `.partial` or `.superseded-*` swaps."""
    lock_dir = host.state_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "offload.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def in_root(cfg: dict, place) -> bool:
    """Whether a link's target lies below the overflow root."""
    return Path(cfg["root"]) in Path(os.path.normpath(place)).parents


def rename_new(source: Path, target: Path) -> None:
    """Rename, but never over something that took the name meanwhile: a plain rename replaces a file without a word."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.renamex_np(os.fsencode(source), os.fsencode(target), 4) == 0:   # RENAME_EXCL
            return
        code = ctypes.get_errno()
        if code not in (errno.ENOTSUP, errno.EINVAL, errno.ENOSYS):
            raise OSError(code, os.strerror(code), str(source), None, str(target))
    if os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
    os.rename(source, target)


def beside(path: Path, state: str) -> Path:
    """The name a folder has while it is being swapped, next to its place."""
    return path.parent / f".offload-{path.name}.{state}"


def nobody_has(tree: Path | str, table: dict) -> None:
    """ReapRefused while a process has `tree` open, works in it or names it. A process is listed with the resolved path, and a command line may
    say either: with a link on the way (an overflow root that is one, say) the name used here alone finds nobody."""
    tree = os.fspath(Path(tree))   # without a slash at the end, which no process is listed with
    real = os.path.join(os.path.realpath(os.path.dirname(tree)), os.path.basename(tree))
    for root in dict.fromkeys((str(tree), real)):
        core.reap_holders(root, root, table)


def in_use(*trees: Path) -> str | None:
    """Who has one of these trees open, works in it or names it on a command line, by a fresh probe; None when nobody does."""
    table = core.reap_process_table()
    try:
        for tree in trees:
            nobody_has(tree, table)
    except core.ReapRefused as refused:
        return str(refused)
    return None


def not_settled(tree: Path, before: list, skip_sockets: bool = False) -> str | None:
    """Why a tree that was moved aside must stay, None when it may go. No path leads to it any more, so once nobody has it open it cannot
    change: the processes are asked first, and what they wrote until then shows in the comparison."""
    held = in_use(tree)
    if held:
        return held
    try:
        return "changed" if state_changed(before, tree_state(tree, skip_sockets=skip_sockets), renamed=True) else None
    except OSError as error:
        return f"unreadable ({error})"


def remove_unchanged(tree: Path, before: list, skip_sockets: bool = False) -> None:
    """Delete a tree entry by entry, each one only while it is still what `before` says. The first difference stops it: a file that
    changed or is new is never deleted."""
    gone, opened = set(), {}
    def drop(call, full: Path) -> None:
        try:
            call(full)
        except PermissionError:   # a read-only folder: made writable only now
            parent = full.parent
            if full == tree or parent in opened:
                raise
            opened[parent] = stat.S_IMODE(os.lstat(parent).st_mode)
            os.chmod(parent, opened[parent] | 0o700)
            call(full)
    try:
        for row in reversed(before):
            full = tree if row[0] == "." else tree / row[0]
            info = os.lstat(full)
            same = (stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino) == (row[1], row[5], row[6])
            if row[1] == stat.S_IFDIR:
                if not same:
                    raise host.HostError(f"{full} was replaced")
                try:
                    drop(os.rmdir, full)
                except OSError as error:
                    left = [entry for entry in full.iterdir()] if error.errno in (errno.ENOTEMPTY, errno.EEXIST) else []
                    if not left or not skip_sockets or not all(stat.S_ISSOCK(os.lstat(entry).st_mode) for entry in left):
                        raise
                    for entry in left:
                        drop(os.unlink, entry)
                    drop(os.rmdir, full)
                opened.pop(full, None)
                continue
            now = (info.st_size if row[1] == stat.S_IFREG else 0, os.readlink(full) if row[1] == stat.S_IFLNK else None, info.st_mode, info.st_mtime_ns)
            moved_ctime = row[0] == "." or (info.st_dev, info.st_ino) in gone   # our rename, or our unlink of another hard link to it
            if not same or now != (row[2], row[3], row[4], row[7]) or (info.st_ctime_ns != row[-1] and not moved_ctime):
                raise host.HostError(f"{full} changed")
            drop(os.unlink, full)
            gone.add((info.st_dev, info.st_ino))
    finally:
        for folder, mode in opened.items():
            if os.path.lexists(folder):
                os.chmod(folder, mode)


def set_aside(tree: Path, place: Path, why: str) -> Path:
    """Keep a tree for good under a dot name next to its place. No rule prunes `.offload-*.superseded-*`; the receipt says where it is."""
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    names = (place.parent / f".offload-{place.name}.superseded-{stamp}{more}" for more in ("", *(f"-{n}" for n in range(1, 1000))))
    aside = next(name for name in names if not os.path.lexists(name))
    os.rename(tree, aside)
    core.reap_receipt({"kind": "offload-superseded", "path": str(tree), "to": str(aside), "for": str(place), "why": why})
    return aside


def remove_original(tree: Path, before: list, place: Path, skip_sockets: bool = False) -> None:
    """The last step of a swap: the side that was moved aside goes. Whatever differs by now is kept and named."""
    os.sync()   # the copy goes to its disk before the original goes from its own
    try:
        remove_unchanged(tree, before, skip_sockets)
    except (OSError, host.HostError) as error:
        aside = set_aside(tree, place, str(error))
        raise host.HostError(f"{place} was swapped, but its original changed while it was removed ({error}); what was left of it is kept at {aside}")


def drop_copy(copy: Path, place: Path, scrap: Path, copied: list, skip_sockets: bool = False) -> str:
    """Undoing a swap: the copy that stood at `place` for a moment goes when nobody wrote to it or has it open; else it is kept. It is
    removed under the name `scrap` of an unfinished copy, so that a later run removes the rest of it after a kill."""
    aside = set_aside(copy, place, "the swap was undone")
    try:
        why = not_settled(aside, copied, skip_sockets)
        if why is None:
            os.rename(aside, scrap)
            remove_copy(scrap)
            core.reap_receipt({"kind": "offload-copy-removed", "path": str(aside), "for": str(place)})
            return ""
    except (OSError, host.HostError, core.ReapRefused) as error:
        why = str(error)
    return f"; the copy was used in that moment ({why}) and is kept at {aside}"


def put_back(path: Path, holding: Path, dest: Path, copied: list, skip_sockets: bool) -> str:
    """Undo a move: the original takes its place in home again and the copy goes. A copy that was written to through the new link is
    set aside instead, as an older copy at the destination is."""
    if not path.is_symlink() or os.readlink(path) != str(dest):
        raise host.HostError(f"{path} changed during the swap and is no longer our link; the original is kept at {holding}, the copy at {dest}")
    path.unlink()
    try:
        rename_new(holding, path)
    except FileExistsError:
        raise host.HostError(f"something else took the place of {path} during the swap; the original is kept at "
                             f"{set_aside(holding, path, 'something else has its place')}, the copy at {dest}")
    return drop_copy(dest, dest, beside(dest, f"{os.getpid()}.partial"), copied, skip_sockets)


def not_covered(part: Path, whole: Path) -> str | None:
    """The first entry of `part` that `whole` does not hold with the same bytes, mode, extended attributes, time and link target. A killed
    removal leaves only some entries, so what `whole` has more does not count. Sockets hold no data."""
    for row in tree_state(part):
        one, two = (part, whole) if row[0] == "." else (part / row[0], whole / row[0])
        if row[1] == stat.S_IFSOCK:
            continue
        try:
            info = os.lstat(two)
        except (FileNotFoundError, NotADirectoryError):
            return f"{row[0]} is missing there"
        if stat.S_IFMT(info.st_mode) != row[1]:
            return f"{row[0]} differs"
        if row[1] == stat.S_IFLNK:
            same = os.readlink(two) == row[3]
        elif row[1] == stat.S_IFDIR:
            same = row[4] in (info.st_mode, info.st_mode | 0o700) and xattrs(one) == xattrs(two)   # a killed removal can leave a folder of `part` writable
        else:
            same = info.st_mode == row[4] and abs(info.st_mtime_ns - row[7]) <= COARSE_TIME_NS and xattrs(one) == xattrs(two)
        if same and row[1] == stat.S_IFREG:
            same = info.st_size == row[2]
            if same:
                with open(one, "rb") as left, open(two, "rb") as right:
                    while same and (data := left.read(1 << 20)):
                        same = data == right.read(1 << 20)
        if not same:
            return f"{row[0]} differs"
    return None


def discard_copy(copy: Path) -> None:
    """Remove an unfinished copy that never had a name anyone uses. A copy tool that outlived its killed parent may still write to it."""
    if not os.path.lexists(copy):
        return
    held = in_use(copy)
    if held:
        raise host.HostError(f"{copy} is still being written ({held}); left for the next run")
    remove_copy(copy, ignore_errors=False)


def finish_removal(part: Path, whole: Path, place: Path) -> str:
    """After a kill: the side that was moved aside goes when the other side holds all of it, else both are kept."""
    held = in_use(part)
    if held:
        raise host.HostError(f"{part} is left from an interrupted swap and in use ({held}); left for the next run")
    state = tree_state(part)
    why = not_covered(part, whole) or not_settled(part, state)
    if why is None:
        remove_original(part, state, place)
        return "the interrupted swap was finished"
    return f"both sides are kept, they differ ({why}): {set_aside(part, place, why)}"


def recover(path: Path, dest: Path) -> list[str]:
    """Bring a swap that was killed between two steps back to a state with nothing lost; what was done, [] when there was nothing to do.
    Only with the volume mounted. Every step here can be interrupted too: the next run goes on from there."""
    old, restoring, splitting, returning = beside(path, "old"), beside(path, "restoring"), beside(path, "splitting"), beside(dest, "returning")
    exists, done = os.path.lexists, []
    def is_ours() -> bool:
        return path.is_symlink() and os.readlink(path) == str(dest)
    if exists(returning):
        if exists(dest):
            done.append(f"two overflow copies: one is kept at {set_aside(returning, dest, 'the other one has its place')}")
        elif exists(restoring) or not exists(path) or path.is_symlink():   # the copy never got its place
            if not exists(path):
                os.symlink(dest, path)
            os.rename(returning, dest)
            done.append("the interrupted return was undone")
        else:
            done.append(finish_removal(returning, path, dest))
    for copy in (restoring, splitting):
        if not exists(copy):
            continue
        if exists(dest):
            if not exists(path):
                os.symlink(dest, path)
            discard_copy(copy)
            done.append("an unfinished copy was removed")
        elif not exists(path):
            os.rename(copy, path)
            done.append("the overflow copy is gone; the copy made from it took its place and may be incomplete")
        else:
            done.append(f"the overflow copy is gone; an unfinished copy of it is kept at {set_aside(copy, path, 'the overflow copy is gone')}")
    if exists(old):
        if not exists(path) and exists(dest) and not in_use(old) and not_covered(old, dest) is None:
            os.symlink(dest, path)   # killed right before the link was made; an original that is still in use takes its place again
        if is_ours() and exists(dest):
            done.append(finish_removal(old, dest, path))
        elif not exists(path) or is_ours():
            if exists(path):
                path.unlink()
            os.rename(old, path)
            done.append("the original took its place again")
        else:
            done.append(f"something else has its place; the original is kept at {set_aside(old, path, 'something else has its place')}")
    for text in done:
        core.reap_receipt({"kind": "offload-recovered", "path": str(path), "to": str(dest), "what": text})
    return done


def swap_unfinished(path: Path, dest: Path) -> bool:
    return any(os.path.lexists(place) for place in (beside(path, "old"), beside(path, "restoring"), beside(path, "splitting"), beside(dest, "returning")))


def overflow_place(path: Path, cfg: dict) -> Path | None:
    """Where the overflow copy of a home path is: what its link names, else its mirror below the root."""
    if path.is_symlink() and in_root(cfg, os.readlink(path)):
        return Path(os.readlink(path))
    try:
        return cfg["root"] / "home" / path.relative_to(host.reap_home())
    except ValueError:
        return None


def recover_all(cfg: dict, dry_run: bool, only: str | None = None) -> list[dict]:
    """Look for what a killed run left, in home and on the volume, at every place the sources move, and recover each."""
    home, root, found, out = host.reap_home(), cfg["root"] / "home", {}, []
    def listing(folder: Path) -> list[Path]:
        try:
            return [] if folder.is_symlink() else sorted(folder.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return []
    for source in cfg["sources"]:
        base = host.expand(source["path"])
        try:
            rel = base.relative_to(home)
        except ValueError:
            continue
        whole = not source.get("children")
        folders = {rel.parent if whole else rel}
        if source.get("keepFolder"):
            folders |= {rel / entry.name for top in (base, root / rel) for entry in listing(top)
                        if not entry.name.startswith(".offload-") and entry.is_dir() and not entry.is_symlink()}
        for folder in sorted(folders):
            for entry in [*listing(home / folder), *listing(root / folder)]:
                match = UNFINISHED_RE.match(entry.name)
                if match and (not whole or match.group("name") == base.name):
                    found[home / folder / match.group("name")] = None
    for path in found:
        if only and str(path) != str(Path(only)):
            continue
        if dry_run:
            out.append({"path": str(path), "what": ["an interrupted swap will be recovered"]})
            continue
        try:
            out.append({"path": str(path), "what": recover(path, overflow_place(path, cfg))})
        except (host.HostError, core.ReapRefused, OSError) as error:
            out.append({"path": str(path), "error": str(error)})
    return out


def move_one(item: dict, dry_run: bool, cfg: dict | None = None) -> dict:
    path, dest = item["path"], item["dest"]
    if dry_run:
        return {"path": str(path), "to": str(dest), "bytes": item["bytes"], "moved": False, "reads": item.get("reads")}
    if swap_unfinished(path, dest):
        raise host.HostError(f"{path} has an interrupted swap that is not recovered yet; nothing was moved")
    partial = dest.parent / f".offload-{dest.name}.{os.getpid()}.partial"
    core.reap_receipt({"kind": "offload-plan", "path": str(path), "to": str(dest), "bytes": item["bytes"], "reads": item.get("reads")})
    skip_sockets = bool(item.get("skipSockets"))
    before = state_before(path, skip_sockets=skip_sockets)  # before the first byte is copied: the original must still be this at the end
    marks = core.reap_marker_state(str(path))
    try:
        copy_tree(path, partial, **({"skip_sockets": True} if skip_sockets else {}))
        copied = tree_state(partial, skip_sockets=skip_sockets)
        matches = signature(path, state=before) == signature(partial, state=copied)
    except OSError:
        remove_copy(partial)
        raise
    if not matches:
        remove_copy(partial)
        raise host.HostError(f"copy of {path} does not match the original; nothing was removed")
    if tree_stats(path)["newest"] > item["stats"]["newest"]:
        remove_copy(partial)
        raise host.HostError(f"{path} changed during the copy; nothing was removed")
    if cfg is not None and item.get("jobs"):
        job = job_of(item["owner"])
        if job:
            try:
                fresh_state = job_statuses(cfg).get(job)
            except Exception:
                remove_copy(partial)
                raise
            if fresh_state is None or fresh_state in LIVE:
                remove_copy(partial)
                raise host.HostError(f"{path} was not moved, job {job} became {fresh_state or 'unknown'} during the copy")
    table = core.reap_process_table()
    # The copy can take minutes: a process may have opened the folder since `refusal` checked it, whether or not our own
    # regeneration touched it. Never swap in that case.
    try:
        for tree in (path, partial):
            nobody_has(tree, table)
    except core.ReapRefused:
        remove_copy(partial)
        raise
    active = parent_active(item, item.get("settled", item["quiet"]), table, time.time(),
                         {"regen": {n: p["regenDone"] for n, p in item.get("siblings", {}).get("peers", {}).items() if p.get("regenDone")}})
    if active:  # the copy can take minutes: look at the kept folder again before the original is swapped
        remove_copy(partial)
        raise host.HostError(f"{path} was not moved, the kept folder became active during the copy ({active})")
    if not os.path.islink(path):
        # anything written, marked, retargeted or touched since the copy began, the process probe included, may not be in the copy
        try:
            stats = tree_stats(path)
            changed = (state_changed(before, tree_state(path, skip_sockets=skip_sockets)) or core.reap_marker_state(str(path)) != marks
                       or not stats["complete"] or stats["newest"] > item["stats"]["newest"])
        except OSError:
            changed = True
        if changed:
            remove_copy(partial)
            raise host.HostError(f"{path} changed after the copy; nothing was removed")
    if os.path.islink(path):
        remove_copy(partial)
        raise host.HostError(f"{path} was already offloaded concurrently; nothing was moved")
    if not os.path.lexists(partial):
        raise host.HostError(f"partial copy {partial} missing before swap; nothing was moved")
    try:   # the copy becomes the only one: it must still be what was compared with the original
        damaged = state_changed(copied, tree_state(partial, skip_sockets=skip_sockets))
    except OSError:
        damaged = True
    if damaged:
        remove_copy(partial)
        raise host.HostError(f"the copy {partial} changed before the swap; nothing was moved")
    if os.path.lexists(dest):
        # A home symlink can be replaced by a real folder of the same name. That folder is the only copy left in home;
        # the overflow folder is the older copy. Never delete it: set it aside under a dot name (mirrors_of skips
        # `.offload-*`, so no rule prunes it) and record where it went. Refusing instead left the folder planned and
        # never moved on every pass (0.23.9).
        aside = dest.parent / f".offload-{dest.name}.superseded-{time.strftime('%Y%m%d-%H%M%S')}"
        if os.path.lexists(aside):
            remove_copy(partial)
            raise host.HostError(f"offload-destination-exists:{dest}: {aside} is taken too; nothing was moved")
        os.rename(dest, aside)
        core.reap_receipt({"kind": "offload-superseded", "path": str(dest), "to": str(aside), "for": str(path)})
    os.rename(partial, dest)
    holding = beside(path, "old")
    os.rename(path, holding)
    try:
        os.symlink(dest, path)
    except OSError as sym_err:
        # Roll back immediately so the original folder is never stranded at `.offload-<name>.old`
        # and no orphaned copy is left behind at `dest` to become `.superseded-*` on the next pass.
        restored = False
        try:
            if not os.path.lexists(path) and os.path.lexists(holding):
                os.rename(holding, path)
                restored = True
        except OSError as rb_err:
            core.reap_receipt({
                "kind": "offload-rollback-failed",
                "path": str(path),
                "holding": str(holding),
                "dest": str(dest),
                "error": f"symlink: {sym_err}; rollback: {rb_err}",
            })
        if restored:
            remove_copy(dest)
        raise
    # Once more, now that no path leads to the original: only a file that was already open can still change it.
    try:
        why = not_settled(holding, before, skip_sockets)
        if why is None and core.reap_marker_state(str(path.parent)) != marks[1:]:
            why = "a retention marker changed"
    except (OSError, core.ReapRefused) as error:
        why = str(error)
    if why:
        kept = put_back(path, holding, dest, copied, skip_sockets)
        raise host.HostError(f"{path} changed during the swap; the original was put back ({why}){kept}")
    remove_original(holding, before, path, skip_sockets)
    core.reap_receipt({"kind": "offload-done", "path": str(path), "to": str(dest), "bytes": item["bytes"], "reads": item.get("reads")})
    return {"path": str(path), "to": str(dest), "bytes": item["bytes"], "moved": True, "reads": item.get("reads")}


def repo_above(path: str) -> tuple[str | None, bool]:
    """The repository enclosing `path`, searched up to the home folder (never only to the candidate folder: a source whose children sit
    inside a repository is still that repository's work), and whether its `.git` file names a git dir that is gone."""
    home = core.reap_canon(host.reap_home())
    current = os.path.dirname(path)
    while core.reap_inside(current, home) and current != home:
        if os.path.lexists(os.path.join(current, ".git")):
            return current, bool(git_dir_gone(current))
        current = os.path.dirname(current)
    return None, False


def regen_first(items: list, statuses: dict, dry_run: bool, now: float, only: str | None) -> dict:  # items: folders `refusal` already passed
    """Regenerable output inside each candidate folder (node_modules, .next, .open-next, .astro, .turbo, __pycache__, a Cargo target's debug,
    incremental and release deps/build) is deleted, never copied: it goes through the cleaner's guarded removal with its gates (protected
    leaves never entered, git ignoring it, no process holding it, quiet), and only what remains is moved. A folder of a live or unknown job
    is not touched. A dry run lists what would go."""
    out = {"deleted": [], "deletedBytes": 0, "kept": [], "errors": [], "touched": set()}
    shared, sizes = core.ReapReport(eager=not dry_run), {}
    table, run_id = None, uuid.uuid4().hex[:12]
    for item in items:
        path = item["path"]
        if only and str(path) != str(Path(only)):
            continue
        if path.is_symlink() or not path.is_dir() or path.name.startswith(".offload-") or core.reap_protected(path.name):
            continue
        job = job_of(item["owner"]) if item["jobs"] else None
        state = statuses.get(job) if job else None
        if job and (state is None or state in LIVE):
            continue
        errors: list = []
        found = clean.clean_regen_find(str(path), errors)
        out["errors"] += [f"{path}: {e.get('error')}" for e in errors]
        if not found:
            continue
        window = (SETTLE_SECONDS if state in FINISHED else item["quiet"]) / 3600
        for target, kind in found:
            entry = {"name": "offload-regenerable", "kind": "debris", "path": target, "root": os.path.dirname(target), "paths": [target]}
            repo, broken = repo_above(target)
            if broken:  # nothing can prove what git tracks there: the folder moves whole instead
                out["kept"].append({"path": target, "why": "git-dir-gone:cannot-prove-untracked"})
                continue
            def gates(fresh: bool):
                nonlocal table
                if not fresh and table is None:
                    table = core.reap_process_table()
                clean.clean_regen_gates(target, kind, None if fresh else table, repo, root=str(path))
                clean.clean_stale_tree(target, window, fresh=True)
            try:
                gates(False)
                size = core.reap_metadata_size(target, 60, clones=core.ReapClones(shared, target))
                entry["bytes"] = size["bytes"] or 0
                if dry_run:
                    out["deleted"].append({"path": target, "bytes": entry["bytes"], "kind": kind, "deleted": False})
                    sizes[target] = entry["bytes"]
                    continue
                with core.reap_cleanup_owner("clean"):
                    clean.clean_remove_folder(entry, run_id, entry["root"], False, lambda: gates(True))
                if entry.get("outcome") != "removed":
                    out["kept"].append({"path": target, "why": str(entry.get("reason") or entry.get("outcome"))})
                    continue
                out["touched"].add(path)
                out["deleted"].append({"path": target, "bytes": entry["bytes"], "kind": kind, "deleted": True})
                sizes[target] = entry["bytes"]
            except (core.ReapRefused, OSError, host.HostError) as refused:
                out["kept"].append({"path": target, "why": str(refused) if not isinstance(refused, OSError) else clean.clean_os_refusal(refused)})
    out["deletedBytes"] = shared.total(sizes)
    return out


def offload_pass(dry_run: bool = False, limit_bytes: int | None = None, only: str | None = None, everything: bool = False) -> dict:
    if dry_run:
        return _offload_pass_body(True, limit_bytes, only, everything)
    with offload_lock() as acquired:
        if not acquired:
            return {"skipped": "offload-busy: another trimreaper offload pass is running", "moved": [], "kept": [], "errors": []}
        return _offload_pass_body(False, limit_bytes, only, everything)


def _offload_pass_body(dry_run: bool, limit_bytes: int | None, only: str | None, everything: bool) -> dict:
    cfg = settings()
    if not cfg:
        return {"skipped": "offload is not configured (config key `offload`)", "moved": [], "kept": [], "errors": []}
    root = cfg["root"]
    cause = volume_ready(root)
    if cause:
        return {"skipped": cause, "moved": [], "kept": [], "errors": []}
    recovered = recover_all(cfg, dry_run, only)  # first: an unfinished swap looks like an orphan or a dangling link to the rules below
    statuses = job_statuses(cfg)
    returned = bring_back_live(cfg, statuses, dry_run)
    orphans = prune_orphans(cfg, statuses, dry_run) if not only else {"pruned": [], "prunedBytes": 0, "kept": [], "keptCount": 0, "errors": []}
    partials = prune_stale_partials(cfg, dry_run) if not only else {"pruned": [], "prunedBytes": 0, "kept": [], "keptCount": 0, "errors": []}
    free = shutil.disk_usage(mount_of(root)).free
    floor = int(cfg["minFreeGB"] * 1024 ** 3)
    table = core.reap_process_table()
    now = time.time()
    moved, kept, errors, planned_bytes = [], [], [], 0
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        readme = root / "README.txt"
        if not readme.exists():
            readme.write_text(README)
    items = candidates(cfg, not dry_run, returned)
    for item in items:
        item["dest"] = root / "home" / item["rel"]
    sized = []
    for item in items:
        if only and str(item["path"]) != str(Path(only)):
            continue
        real = item["path"].is_dir() and not item["path"].is_symlink()
        item["stats"] = tree_stats(item["path"]) if real else {"complete": True, "newest": now, "bytes": 0, "entries": 0}
        item["bytes"] = item["stats"]["bytes"]
        off = reads_recorded(item["path"]) if real else None
        item["reads"] = "recorded" if off is None else f"not-recorded: {off}; only changes count as use"
        sized.append(item)
    judged = {item["path"]: refusal(item, item["stats"], table, now, statuses) for item in sized}
    # Plan first: the folders that will really move (size, goal and limit rules applied to the sizes before any deletion).
    plan, planned = [], 0
    for item in sorted(sized, key=lambda i: -i["bytes"]):
        if judged[item["path"]]:
            continue
        if free - planned - item["bytes"] < floor:
            judged[item["path"]] = "overflow-volume-would-drop-below-minFreeGB"
        elif not everything and goal_met(planned, cfg.get("toPercent")):
            judged[item["path"]] = "disk-goal-met"
        elif limit_bytes is not None and planned >= limit_bytes:
            judged[item["path"]] = "pass-limit-reached"
        else:
            plan.append(item)
            planned += item["bytes"]
    regen = regen_first(plan, statuses, dry_run, now, only)
    for item in plan:  # after our own deletions: the quiet verdict stands, the size is what is left, and our own writes are not "activity"
        if not dry_run and item["path"] in regen["touched"] and item["path"].is_dir():
            item["stats"] = tree_stats(item["path"])
            item["bytes"] = item["stats"]["bytes"]
            item["regenDone"] = time.time()
            if item["bytes"] < item["minBytes"]:
                judged[item["path"]] = "below-minimum-size"
    for item in sorted(sized, key=lambda i: -i["bytes"]):
        why = judged[item["path"]]
        if why:
            if why != "already-offloaded":
                entry = {"path": str(item["path"]), "why": why, "bytes": item["bytes"]}
                if item["reads"] != "recorded":
                    entry["reads"] = item["reads"]  # the quiet judgement could not see reads on this volume
                kept.append(entry)
            continue
        try:
            moved.append(move_one(item, dry_run, cfg=cfg))
            planned_bytes += item["bytes"]
        except (host.HostError, core.ReapRefused, OSError) as error:
            errors.append(f"{item['path']}: {error}")
    errors = [f"{r['path']}: {r['error']}" for r in recovered if "error" in r] + orphans["errors"] + partials["errors"] + regen["errors"] + errors
    return {"root": str(root), "dryRun": dry_run, "movedBytes": planned_bytes, "moved": moved,
            "regenerable": {"dryRun": dry_run, "count": len(regen["deleted"]), "bytes": regen["deletedBytes"], "deleted": regen["deleted"][:200],
                            "kept": regen["kept"][:60], "keptCount": len(regen["kept"])}, "returned": returned, "recovered": recovered, "kept": kept[:60],
            "keptCount": len(kept), "errors": errors, "disk": host.disk_state(),
            "orphans": {k: orphans[k] for k in ("pruned", "prunedBytes", "kept", "keptCount")},
            "partials": {k: partials[k] for k in ("pruned", "prunedBytes", "kept", "keptCount")}}


def mirrors_of(cfg: dict):
    """(mirror folder on the overflow volume, the home path it was moved from, the owner folder that must hold it or None, source) for
    every moved folder the configured sources can have left there, at the depth that source moves."""
    root, home = cfg["root"] / "home", host.reap_home()
    for source in cfg["sources"]:
        base = host.expand(source["path"])
        try:
            mirror = root / base.relative_to(home)
        except ValueError:
            continue
        if not mirror.is_dir() or mirror.is_symlink():
            continue
        if not source.get("children"):
            yield mirror, base, base.parent, source
            continue
        for child in sorted(mirror.iterdir()):
            if child.is_symlink() or not child.is_dir() or child.name.startswith(".offload-"):
                continue
            if source.get("keepFolder"):
                for inner in sorted(child.iterdir()):
                    if not inner.is_symlink() and inner.is_dir() and not inner.name.startswith(".offload-"):
                        yield inner, base / child.name / inner.name, base / child.name, source
            else:
                yield child, base / child.name, None, source  # the moved child was its own owner: its link going is its expiry


def kept_by_marker(path: Path) -> str | None:
    """The first preserving retention marker in a tree, `walk-incomplete` when the bounded walk could not see all of it, else None."""
    return core.reap_marker_inside(str(path), WALK_ENTRIES, WALK_SECONDS)


def marker_above(*paths) -> str | None:
    """Why a folder or link on the overflow volume stays: a marker on (or an unreadable) folder above it, there or in home."""
    for path in paths:
        above = core.reap_marker_above(str(path), missing_ok=True)
        if above:
            return f"retention:{above[0]}"
    return None


def marker_kept(tree: Path, *also) -> str | None:
    """Why a tree on the overflow volume stays: a marker anywhere in it, above it, or above `also` (its place in home)."""
    marker = kept_by_marker(tree)
    return f"retention:{marker}" if marker else marker_above(tree, *also)


def prune_orphans(cfg: dict, statuses: dict, dry_run: bool) -> dict:
    """Moved folders whose home owner is gone (the reaper expired the scratch or job folder that held the link) are orphans: no
    path in home reaches them and no rule would ever look at them again, so the overflow volume only grew. Such a folder goes
    unless it holds a preserving retention marker, its job is live, or a process holds it. A folder whose owner is still there
    but whose link is missing is kept and reported: that is not the reaper's doing."""
    pruned, kept, errors, freed = [], [], [], 0
    table = None
    for mirror, original, owner, source in mirrors_of(cfg):
        if os.path.lexists(original):
            continue  # still linked (or restored): not an orphan
        if swap_unfinished(original, mirror) or (owner is not None and swap_unfinished(owner, mirror.parent)):
            kept.append({"path": str(mirror), "why": "swap-unfinished"})
            continue
        if owner is not None and owner.exists():
            kept.append({"path": str(mirror), "why": "owner-present-link-missing"})
            continue
        job = job_of(owner.name if owner is not None and source.get("keepFolder") else original.name) if source.get("jobs") else None
        if job and statuses.get(job) in LIVE:
            kept.append({"path": str(mirror), "why": f"job-live:{job}"})
            continue
        allowed_by = core.reap_marker_state(str(mirror))
        marked = marker_kept(mirror, original)
        if marked:
            kept.append({"path": str(mirror), "why": marked})
            continue
        stats = tree_stats(mirror)
        try:
            table = table or core.reap_process_table()
            nobody_has(mirror, table)
        except core.ReapRefused as refused:
            kept.append({"path": str(mirror), "why": str(refused)})
            continue
        if dry_run:
            pruned.append({"path": str(mirror), "from": str(original), "bytes": stats["bytes"], "pruned": False})
            continue
        holding = mirror.parent / f".offload-{mirror.name}.pruning"
        try:
            core.reap_receipt({"kind": "offload-prune-plan", "path": str(mirror), "from": str(original), "bytes": stats["bytes"]})
            marked = marker_kept(mirror, original)  # again: the scan and the process probe took time
            if not marked and core.reap_marker_state(str(mirror)) != allowed_by:
                marked = "retention-changed"
            if marked:
                kept.append({"path": str(mirror), "why": marked})
                core.reap_receipt({"kind": "offload-prune-kept", "path": str(mirror), "why": marked})
                continue
            os.rename(mirror, holding)
            remove_copy(holding, ignore_errors=False)
            core.reap_receipt({"kind": "offload-prune-done", "path": str(mirror), "from": str(original), "bytes": stats["bytes"]})
        except (OSError, core.ReapRefused) as error:
            errors.append(f"{mirror}: {error}")
            continue
        freed += stats["bytes"]
        pruned.append({"path": str(mirror), "from": str(original), "bytes": stats["bytes"], "pruned": True})
    return {"pruned": pruned, "prunedBytes": freed, "kept": kept[:60], "keptCount": len(kept), "errors": errors}


def goal_met(planned_bytes: int, to_percent: float | None = None) -> bool:
    """True once the home disk is at or under the offload goal, counting what this pass already planned to move. The goal is
    `offload.toPercent` when set, else cleanToPercent. Deleting comes first (the clean pass runs before offload and goes to
    cleanToPercent); a higher toPercent makes offload a fallback that only moves what deletion could not free (0.23.10)."""
    disk = host.disk_state()
    if not disk or not disk.get("usedBytes") or disk.get("freeBytes") is None:
        return False
    goal = to_percent if to_percent is not None else host.load_policy()["cleanToPercent"]
    return (disk["usedBytes"] - planned_bytes) / (disk["usedBytes"] + disk["freeBytes"]) * 100 <= goal


def links_of(cfg: dict):
    """(owner name, link path) for every offloaded link under the sources, whole-folder or per-entry."""
    root = str(cfg["root"])
    for source in cfg["sources"]:
        base = host.expand(source["path"])
        if base.is_symlink():
            if os.readlink(base).startswith(root):
                yield base.name, base, source
            continue
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if path.name.startswith(".offload-"):
                continue
            if path.is_symlink():
                if os.readlink(path).startswith(root):
                    yield path.name, path, source
            elif source.get("children") and source.get("keepFolder") and path.is_dir():
                for inner in sorted(path.iterdir()):
                    if inner.is_symlink() and os.readlink(inner).startswith(root):
                        yield path.name, inner, source


def bring_back_live(cfg: dict, statuses: dict, dry_run: bool) -> list:
    """A moved folder whose job is live again returns to the internal disk before its work needs the speed."""
    back = []
    for owner, path, source in links_of(cfg):
        job = job_of(owner) if source.get("jobs") else None
        if not job or statuses.get(job) not in LIVE:
            continue
        if not dry_run:
            try:
                copy_back(path, Path(os.readlink(path)))
            except (host.HostError, core.ReapRefused, OSError) as error:
                back.append({"path": str(path), "error": str(error)})
                continue
        back.append({"path": str(path), "job": job, "status": statuses[job]})
    return back


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def partials_of(cfg: dict) -> list[Path]:
    """Bounded discovery of `.offload-*.partial` entries left under `offload.root/home` by crashed or interrupted passes."""
    mirror_home = cfg["root"] / "home"
    if mirror_home.is_symlink() or not mirror_home.is_dir():
        return []
    found, stack, count = [], [(mirror_home, 0)], 0
    while stack:
        folder, depth = stack.pop()
        if depth >= PARTIAL_SCAN_DEPTH:
            continue
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            count += 1
            if count > WALK_ENTRIES:
                return sorted(found)
            name = entry.name
            if PARTIAL_RE.match(name):
                found.append(Path(entry.path))
                continue
            if name.startswith(".offload-") or core.reap_protected(name) or core.reap_is_git(name):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append((Path(entry.path), depth + 1))
            except OSError:
                continue
    return sorted(found)


def prune_stale_partials(cfg: dict, dry_run: bool, now: float | None = None, quiet_seconds: float = PARTIAL_QUIET_SECONDS) -> dict:
    """Remove stale `.offload-*.partial` staging folders/symlinks under `offload.root/home` left behind by interrupted
    copies. Keeps any partial whose embedded PID is still alive, any recent non-PID partial, any partial held open by a
    process, any partial containing a protected leaf (`.wrangler`, `.vercel`, `.env*`, `.dev.vars*`), and any partial with a preserving
    retention marker in it, above it, above the home path it was being copied from or anywhere inside that original."""
    now = time.time() if now is None else now
    pruned, kept, errors, freed = [], [], [], 0
    table = None
    for partial in partials_of(cfg):
        match = PARTIAL_RE.match(partial.name)
        if not match:
            continue
        pid_str = match.group("pid")
        if pid_str is not None and _pid_alive(int(pid_str)):
            kept.append({"path": str(partial), "why": f"live-pid:{pid_str}"})
            continue
        try:
            info = os.lstat(partial)
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(f"{partial}: {error}")
            continue
        is_link = stat.S_ISLNK(info.st_mode)
        is_dir = stat.S_ISDIR(info.st_mode)
        if not is_link and not is_dir:
            continue
        # `.offload-release.1234.partial` is the copy of `release` by process 1234, or the copy of `release.1234` by an older version that
        # wrote no pid. Only an original of the first name, and none of the second, settles it; otherwise the partial waits like one without a pid.
        place = host.reap_home() / partial.relative_to(cfg["root"] / "home")
        originals = [place.with_name(match.group("name")), *([place.with_name(f"{match.group('name')}.{pid_str}")] if pid_str else ())]
        pid_known = pid_str is not None and os.path.lexists(originals[0]) and not os.path.lexists(originals[1])
        allowed_by = None if is_link else core.reap_marker_state(str(partial))
        def marked() -> str | None:
            why = marker_above(partial, *originals) if is_link else marker_kept(partial, *originals)
            for original in map(os.path.realpath, [*originals, *(beside(original, "old") for original in originals)]):  # a moved folder is read where its link leads
                if why or not os.path.isdir(original):
                    continue
                own = core.reap_cache_retention(original)
                nested = kept_by_marker(Path(original)) if own in ("unmarked", core.REAP_DISPOSABLE) else own
                why = f"retention:{nested}" if nested else None
            return why
        size = 0
        if is_dir:
            stats = tree_stats(partial)
            if not stats["complete"]:
                kept.append({"path": str(partial), "why": "walk-incomplete"})
                continue
            if not pid_known and now - stats["newest"] < quiet_seconds:
                kept.append({"path": str(partial), "why": "recent-partial"})
                continue
            try:
                core.reap_protected_scan(str(partial), allow_git=True)
            except core.ReapRefused as refused:
                kept.append({"path": str(partial), "why": str(refused)})
                continue
            try:
                table = table or core.reap_process_table()
                nobody_has(partial, table)
            except core.ReapRefused as refused:
                kept.append({"path": str(partial), "why": str(refused)})
                continue
            size = stats["bytes"]
        elif not pid_known and now - changed_entry(info) < quiet_seconds:
            kept.append({"path": str(partial), "why": "recent-partial"})
            continue
        why = marked()
        if why:
            kept.append({"path": str(partial), "why": why})
            continue
        if dry_run:
            pruned.append({"path": str(partial), "bytes": size, "pruned": False})
            continue
        try:
            core.reap_receipt({"kind": "offload-partial-prune-plan", "path": str(partial), "bytes": size})
            why = marked()  # again, right before the first byte
            if not why and not is_link and core.reap_marker_state(str(partial)) != allowed_by:
                why = "retention-changed"
            if why:
                kept.append({"path": str(partial), "why": why})
                core.reap_receipt({"kind": "offload-partial-prune-kept", "path": str(partial), "why": why})
                continue
            if is_link:
                os.unlink(partial)
            else:
                remove_copy(partial, ignore_errors=False)
            core.reap_receipt({"kind": "offload-partial-prune-done", "path": str(partial), "bytes": size})
        except (OSError, core.ReapRefused) as error:
            errors.append(f"{partial}: {error}")
            continue
        freed += size
        pruned.append({"path": str(partial), "bytes": size, "pruned": True})
    return {"pruned": pruned, "prunedBytes": freed, "kept": kept[:60], "keptCount": len(kept), "errors": errors}


def prune_dangling(dry_run: bool = False) -> dict:
    """Remove broken offload symlinks in home whose leaf target inside a verified, initialized `offload.root/home`
    no longer exists. Fails closed if the overflow volume is unmounted, `offload.root` (or its `home/` mirror and
    `README.txt` marker) is missing/renamed, the target's parent directory is absent, or the link target is relative/`..`."""
    cfg = settings()
    if not cfg:
        return {"skipped": "offload is not configured (config key `offload`)", "dryRun": dry_run, "pruned": [], "kept": [], "errors": []}
    root = cfg["root"]
    cause = volume_ready(root)
    if cause:
        return {"skipped": cause, "dryRun": dry_run, "pruned": [], "kept": [], "errors": []}
    mirror_home = root / "home"
    if root.is_symlink() or not root.is_dir() or mirror_home.is_symlink() or not mirror_home.is_dir() or not (root / "README.txt").is_file():
        return {"skipped": f"overflow root {root} is missing or uninitialized (refusing to prune links)", "dryRun": dry_run,
                "pruned": [], "kept": [], "errors": []}
    table = core.reap_process_table()
    home_prefix = os.path.normpath(str(mirror_home)).rstrip(os.sep) + os.sep
    pruned, kept, errors = [], [], []
    try:
        discovered = list(links_of(cfg))
    except OSError as error:
        return {"root": str(root), "dryRun": dry_run, "prunedCount": 0, "pruned": [], "keptCount": 0, "kept": [],
                "errors": [f"scan failed: {error}"]}
    for _, link, _ in discovered:
        try:
            if not link.is_symlink():
                continue
            target = os.readlink(link)
        except OSError:
            continue
        if not os.path.isabs(target) or ".." in Path(target).parts:
            kept.append({"path": str(link), "to": target, "why": "unsafe-link-target"})
            continue
        norm = os.path.normpath(target)
        if not norm.startswith(home_prefix):
            kept.append({"path": str(link), "to": target, "why": "outside-overflow-home"})
            continue
        if os.path.lexists(norm):
            continue  # target exists: live offload link
        if swap_unfinished(link, Path(norm)):
            kept.append({"path": str(link), "to": target, "why": "swap-unfinished"})
            continue
        parent = os.path.dirname(norm)
        if os.path.islink(parent) or not os.path.isdir(parent):
            kept.append({"path": str(link), "to": target, "why": "target-parent-missing"})
            continue
        try:
            nobody_has(link, table)
        except core.ReapRefused as refused:
            kept.append({"path": str(link), "to": target, "why": str(refused)})
            continue
        above = marker_above(link, norm)
        if above:
            kept.append({"path": str(link), "to": target, "why": above})
            continue
        if dry_run:
            pruned.append({"path": str(link), "to": target, "pruned": False})
            continue
        try:
            if not link.is_symlink() or os.readlink(link) != target or os.path.lexists(norm) or not os.path.isdir(parent) or swap_unfinished(link, Path(norm)):
                kept.append({"path": str(link), "to": target, "why": "link-changed-or-target-appeared"})
                continue
            os.unlink(link)
            core.reap_receipt({"kind": "offload-dangling-unlink", "path": str(link), "to": target})
            pruned.append({"path": str(link), "to": target, "pruned": True})
        except OSError as error:
            errors.append(f"{link}: {error}")
    if dry_run:
        partials = prune_stale_partials(cfg, True)
    else:
        with offload_lock() as acquired:
            partials = prune_stale_partials(cfg, False) if acquired else {"pruned": [], "prunedBytes": 0, "kept": [], "keptCount": 0, "errors": ["offload-busy: skipped partial pruning"]}
    errors = errors + partials["errors"]
    return {"root": str(root), "dryRun": dry_run, "prunedCount": len(pruned), "pruned": pruned, "keptCount": len(kept), "kept": kept[:60],
            "partials": {k: partials[k] for k in ("pruned", "prunedBytes", "kept", "keptCount")}, "errors": errors}


def status() -> dict:
    cfg = settings()
    if not cfg:
        return {"configured": False}
    root = cfg["root"]
    cause = volume_ready(root)
    links = [{"path": str(path), "to": os.readlink(path), "present": os.path.exists(path)} for _, path, _ in links_of(cfg)]
    out = {"configured": True, "root": str(root), "ready": cause is None, "cause": cause, "offloaded": len(links),
           "dangling": [l["path"] for l in links if not l["present"]]}
    if cause is None:
        usage = shutil.disk_usage(mount_of(root))
        out["volumeFreeGB"] = round(usage.free / 1024 ** 3, 1)
    return out


def copy_back(target: Path, dest: Path) -> dict:
    """Bring one folder or file back from the overflow volume, under the rule of `move_one`: the overflow copy goes only when it is what it
    was before the copy, right before the swap and again after it was moved aside with nobody having it open. Any difference keeps
    both sides. The caller holds the offload lock."""
    if not dest.is_dir() and not dest.is_file():
        raise host.HostError(f"{dest} is missing; is the drive mounted?")
    partial, aside = beside(target, "restoring"), beside(dest, "returning")
    if os.path.lexists(aside):
        raise host.HostError(f"{target} has an interrupted return that is not recovered yet; the link was left in place")
    held = in_use(dest)
    if held:
        raise host.HostError(f"{target} stays on the overflow volume while it is in use there: {held}")
    core.reap_receipt({"kind": "offload-restore-plan", "path": str(target), "from": str(dest)})
    before, marks = state_before(dest), core.reap_marker_state(str(dest))
    discard_copy(partial)
    try:
        copy_tree(dest, partial)
        copied = tree_state(partial)
        if signature(dest, state=before) != signature(partial, state=copied):
            raise host.HostError("restored copy does not match; the link was left in place")
        held = in_use(dest, partial)
        if held:
            raise host.HostError(f"{target} stays on the overflow volume while it is in use there: {held}")
        if state_changed(before, tree_state(dest)) or state_changed(copied, tree_state(partial)) or core.reap_marker_state(str(dest)) != marks:
            raise host.HostError(f"{dest} changed during the copy; the link was left in place and nothing was removed")
        if not target.is_symlink() or os.readlink(target) != str(dest):
            raise host.HostError(f"{target} is no longer our link; nothing was removed")
    except (OSError, host.HostError, core.ReapRefused):
        remove_copy(partial)
        raise
    try:
        os.rename(dest, aside)
        os.unlink(target)
        rename_new(partial, target)
    except OSError:
        recover(target, dest)
        raise
    try:
        why = not_settled(aside, before) or (not_covered(aside, target) if aside.is_file() else None)
        if why is None and core.reap_marker_state(str(dest.parent)) != marks[1:]:
            why = "a retention marker changed"
    except (OSError, core.ReapRefused) as error:
        why = str(error)
    if why:
        undone = beside(target, f"superseded-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}")
        os.rename(target, undone)
        os.symlink(dest, target)
        try:
            rename_new(aside, dest)
            other = ""
        except FileExistsError:
            other = f"; something else has its place by now, the overflow copy is kept at {set_aside(aside, dest, 'something else has its place')}"
        raise host.HostError(f"{dest} changed during the swap; the link was put back ({why}){other}{drop_copy(undone, target, partial, copied)}")
    remove_original(aside, before, dest)
    core.reap_receipt({"kind": "offload-restore-done", "path": str(target), "from": str(dest)})
    return {"restored": str(target)}


def restore(path: str) -> dict:
    target = Path(os.path.abspath(Path(path).expanduser()))
    cfg = settings()
    with offload_lock() as acquired:
        if not acquired:
            raise host.HostError("offload-busy: another trimreaper offload pass is running")
        dest = overflow_place(target, cfg) if cfg else None
        cause = volume_ready(cfg["root"]) if cfg else None
        recovered = recover(target, dest) if dest and not cause and swap_unfinished(target, dest) else []
        more = {"recovered": recovered} if recovered else {}
        if recovered and os.path.lexists(target) and not target.is_symlink():
            return {"restored": str(target), **more}
        if not target.is_symlink():
            raise host.HostError(f"{target} is not an offloaded link")
        if not cfg or not in_root(cfg, os.readlink(target)):
            raise host.HostError(f"{target} does not point into the overflow root")
        if cause:
            raise host.HostError(f"{target} was not copied back: {cause}")
        return {**copy_back(target, Path(os.readlink(target))), **more}
