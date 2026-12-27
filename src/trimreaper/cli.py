"""trimreaper: the command line.

Every command prints one JSON document. Exit status: 0 done; 2 refused or failed (a JSON `error` naming the cause goes
to stderr); 3 the pass ran but reported errors (`tick`, a sweep that stopped: the JSON on stdout names them).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, audit as audit_mod, clean, core, host, offload, update

BEGIN, END = "# >>> trimreaper core >>>\n", "# <<< trimreaper core <<<\n"
CLEAN_BEGIN, CLEAN_END = "# >>> trimreaper clean >>>\n", "# <<< trimreaper clean <<<\n"
# lsof lives in /usr/sbin, which cron and launchd leave off PATH; without it every item is kept as probe-unavailable.
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
# Local state only: the launchd error log is capped, and dated receipts age out after settled runs.
SCHEDULE_LOG_BYTES = 1024 * 1024
RECEIPT_RETENTION_DAYS = 30


class Parser(argparse.ArgumentParser):
    """Usage errors are JSON on stderr with exit 2, like every other refusal."""

    def error(self, message):
        print(json.dumps({"error": f"usage: {message}", "hint": f"{self.prog} --help"}), file=sys.stderr)
        raise SystemExit(2)


def section(module, begin: str, end: str) -> str:
    text = Path(module.__file__).read_text(encoding="utf-8")
    return text[text.index(begin) + len(begin):text.index(end)]


def core_body() -> str:
    """The engine exactly as an embedding host vendors it: the text between the markers of core.py."""
    return section(core, BEGIN, END)


def clean_body() -> str:
    """The clean pass as an embedding host vendors it, after the engine: the text between the markers of clean.py."""
    return section(clean, CLEAN_BEGIN, CLEAN_END)


def core_digest() -> str:
    return hashlib.sha256(core_body().encode("utf-8")).hexdigest()


def job_id(value: str) -> str:
    if not host.JOB_ID.match(value):
        raise argparse.ArgumentTypeError(f"job ids look like J-0042 (four digits, or five without a leading zero), not {value!r}")
    return value


def absolute(value: str) -> str:
    """A path given on the command line; `~` is the reap home, like in the config file."""
    if value == "~" or value.startswith("~/"):
        path = host.reap_home() / value[2:]
    else:
        path = Path(value)
        if not path.is_absolute():
            path = Path.cwd() / path
    return os.path.realpath(path)


def find_job(conn, job: str) -> dict:
    found = host.row(conn, "SELECT * FROM jobs WHERE id=?", (job,))
    if not found:
        raise host.HostError(f"no job {job}", "`trimreaper job list` shows the recorded jobs")
    return found


def cmd_job_add(args) -> dict:
    meta = {}
    if args.worktree:
        meta["worktrees"] = [absolute(p) for p in args.worktree]
    if args.waits_on:
        meta["waitingOn"] = {"job": args.waits_on}
    stamp = host.now()
    with host.db() as conn:
        finished = stamp if args.status in core.REAP_TERMINAL else None
        try:
            conn.execute("INSERT INTO jobs(id,title,status,cwd,created_at,started_at,finished_at,meta) VALUES(?,?,?,?,?,?,?,?)",
                         (args.id, args.title or "", args.status, absolute(args.cwd) if args.cwd else None, stamp, stamp, finished,
                          json.dumps(meta, sort_keys=True) if meta else None))
        except sqlite3.IntegrityError:
            raise host.HostError(f"job {args.id} already exists", "use `trimreaper job status` to change it")
        host.log_event(conn, "job.added", args.id, host.actor_of({}), {"status": args.status})
        return find_job(conn, args.id)


def cmd_job_status(args) -> dict:
    with host.db() as conn:
        job = find_job(conn, args.id)
        finished = (job["finished_at"] or host.now()) if args.status in core.REAP_TERMINAL else None
        with host.txn(conn):
            conn.execute("UPDATE jobs SET status=?, finished_at=? WHERE id=?", (args.status, finished, args.id))
            if finished is None and job["status"] in core.REAP_TERMINAL:
                # a reopened job starts over: the reaper's pacing state and last note for it no longer apply
                conn.execute("DELETE FROM meta WHERE key IN (?,?,?)",
                             ("reaper:" + args.id, "evidence-expiry:" + args.id, "reap:pressure:" + args.id))
                meta = host.job_meta(job)
                if meta.pop("reap", None) is not None:
                    conn.execute("UPDATE jobs SET meta=? WHERE id=?", (json.dumps(meta, sort_keys=True) if meta else None, args.id))
            host.log_event(conn, "job.status", args.id, host.actor_of({}), {"from": job["status"], "to": args.status})
        return find_job(conn, args.id)


def cmd_job_list(args) -> dict:
    with host.db() as conn:
        return {"jobs": host.rows(conn, "SELECT * FROM jobs ORDER BY id")}


def cmd_status(args) -> dict:
    params = {"items": args.items, "budgetSeconds": args.budget, "limit": args.limit}
    if args.job:
        with host.db() as conn:
            find_job(conn, args.job)
        params["job"] = args.job
    if args.after:
        params["after"] = args.after
    return core.tool_reap_status(params)


def cmd_reap(args) -> dict:
    if args.expire_evidence and not args.job:
        raise host.HostError("--expire-evidence works on one job: add --job J-NNNN")
    params = {"dryRun": args.dry_run, "actor": host.actor_of({})}
    if args.job:
        params["job"] = args.job
    for flag, key in (("releases", "releases"), ("scratch", "agentScratch"), ("scratch_regen", "scratchRegen"), ("release_evidence", "releaseEvidence"), ("archives", "archives")):
        if getattr(args, flag):
            params[key] = True
    if args.expire_evidence:
        params["expireEvidence"] = True
    return core.tool_reap(params)


def _is_owner_busy(entry) -> bool:
    if isinstance(entry, dict):
        text = str(entry.get("error") or "")
    else:
        text = str(entry or "")
    return "cleanup-owner-busy:" in text


def cmd_tick(args) -> dict:
    actions, errors, deferred = [], [], []
    with host.db() as conn:
        policy = host.load_policy()
        core.reap_tick(conn, policy, [], actions, errors)
        core.evidence_expiry_tick(conn, policy, [], actions, errors)
        clean.clean_auto(conn, policy, actions, errors, event=host.clean_release_event_token(conn))
    try:
        regen = core.reap_scratch_regen(False)  # only at cleanAtPercent: merged scratch worktrees, then regenerable folders of clean pushed checkouts
        if regen["pressure"] or regen["items"]:
            actions.append({"kind": "scratch-regenerable", "deleted": regen["deleted"], "reclaimedBytes": regen["reclaimedBytes"],
                            **({"waiting": regen["waiting"]} if regen.get("waiting") else {})})
        if regen.get("stopped"):
            errors.append("scratch-regen: sweep stopped: " + str(regen["stopped"]))
        errors.extend("scratch-regen: " + str(n) for n in regen.get("notes", [])[:5])
    except (host.HostError, core.ReapRefused, OSError) as error:
        errors.append(f"scratch-regen: {error}")
    try:
        moved = offload.offload_pass()
        if moved.get("moved") or moved.get("errors"):
            actions.append({"kind": "offload", "movedBytes": moved.get("movedBytes"), "count": len(moved["moved"])})
        errors.extend(moved.get("errors", []))
    except (host.HostError, core.ReapRefused, OSError) as error:
        errors.append(f"offload: {error}")
    remaining = []
    for err in errors:
        if _is_owner_busy(err):
            deferred.append(err)
        else:
            remaining.append(err)
    out = {"at": host.iso(), "actions": actions, "errors": remaining}
    if deferred:
        out["deferred"] = deferred
    if args.record:
        private_schedule_log()
        out["receiptsPruned"] = prune_old_receipts()
        write_private(host.state_dir() / "last-tick.json", json.dumps(out, indent=2, sort_keys=True, default=str) + "\n")
    return out


def cmd_clean(args) -> dict:
    only = None if args.only is None else [name.strip() for part in args.only for name in part.split(",") if name.strip()]
    policy = host.load_policy()
    if getattr(args, "clean_at_percent", None) is not None:
        policy["cleanAtPercent"] = args.clean_at_percent
    if getattr(args, "clean_to_percent", None) is not None:
        policy["cleanToPercent"] = args.clean_to_percent
    if getattr(args, "budget", None) is not None:
        if not args.dry_run:
            raise host.HostError("--budget requires --dry-run")
        if args.budget <= 0:
            raise host.HostError("--budget must be a positive number of seconds")
        policy["_dryRunSeconds"] = args.budget
    exact = getattr(args, "exact_path", None)
    if exact is not None and getattr(args, "trim_vm", False):
        raise host.HostError("--exact-path cannot be combined with --trim-vm")
    out = clean.clean_pass(args.dry_run, args.deep, only, report=not args.no_report, policy=policy,
                           escalate=False if getattr(args, "no_escalate", False) else None, steady=bool(getattr(args, "steady", False)),
                           **({"exact_path": exact} if exact is not None else {}))
    if getattr(args, "trim_vm", False):   # the guided VM steps run only when asked for, and only for a VM that was stopped
        if args.dry_run:
            out["vmTrim"] = clean.clean_vm_trim(True)
        else:
            with core.reap_cleanup_owner("clean"):
                out["vmTrim"] = clean.clean_vm_trim(False)
    return out


def cmd_offload(args) -> dict:
    if args.action == "status":
        return offload.status()
    if args.action == "prune-dangling":
        return offload.prune_dangling(args.dry_run)
    if args.action == "restore":
        if not args.path:
            raise host.HostError("restore needs the original path")
        return offload.restore(args.path)
    limit = None if args.limit_gb is None else int(args.limit_gb * 1024 ** 3)
    return offload.offload_pass(args.dry_run, limit, args.path, args.all)


def cmd_audit(args) -> dict:
    return audit_mod.run_audit(min_mb=args.min_mb, budget_seconds=args.budget, top=args.top)


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Replace a file atomically: a reader sees the old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + "-")
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def private_schedule_log() -> None:
    """launchd opens StandardErrorPath itself. Create it owner-only before it does, and cap what it can grow to."""
    path = host.state_dir() / "schedule-errors.log"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return
    try:
        info = os.fstat(fd)
        if info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        if info.st_size > SCHEDULE_LOG_BYTES:
            os.ftruncate(fd, 0)
    except OSError:
        pass
    finally:
        os.close(fd)


def prune_old_receipts(days: int = RECEIPT_RETENTION_DAYS) -> int:
    """Age out dated receipts only after the owner journal is settled: an unfinished run still needs its receipts."""
    if days < 1:
        return 0
    try:
        owner = core.tool_reap_owner_status({})
    except (core.ReapRefused, host.HostError, OSError):
        return 0
    if owner.get("phase") not in ("none", "finished", "acknowledged"):
        return 0
    cutoff = time.time() - days * 86400
    directory = host.reap_receipt_dir()
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    pruned = 0
    for entry in entries:
        if not (entry.name.startswith("receipts-") and entry.name.endswith(".jsonl")):
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            continue
        if info.st_mtime >= cutoff:
            continue
        try:
            os.unlink(entry.path)
            pruned += 1
        except OSError:
            pass
    return pruned


SCHEDULE_LABEL = "io.github.trimreaper.tick"


def launchctl(*args: str) -> tuple[int, str]:
    done = subprocess.run(["launchctl", *args], capture_output=True, text=True, errors="replace", timeout=60)
    return done.returncode, (done.stderr or done.stdout).strip()


def cmd_schedule(args) -> dict:
    """A launchd agent that runs `trimreaper tick` every few minutes: due jobs, scratch, evidence, and `clean` at cleanAtPercent (a quiet steady pass below it)."""
    plist = Path.home() / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"  # where launchd looks at login
    domain = f"gui/{os.getuid()}"
    tick = [sys.executable, "-m", "trimreaper", "tick", "--record"]
    if sys.platform != "darwin":
        when = f"*/{args.minutes} * * * *" if args.minutes < 60 else f"0 */{max(1, args.minutes // 60)} * * *"
        raise host.HostError("schedule uses launchd, which is macOS only", f"run it from cron instead: {when} {' '.join(tick)}")
    if args.action == "install":
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
        env.update({k: os.environ[k] for k in ("TRIMREAPER_CONFIG", "TRIMREAPER_HOME") if os.environ.get(k)})
        spec = {"Label": SCHEDULE_LABEL, "ProgramArguments": tick, "StartInterval": args.minutes * 60, "RunAtLoad": True,
                "ProcessType": "Background", "LowPriorityIO": True, "Nice": 10, "EnvironmentVariables": env,
                "StandardOutPath": os.devnull, "StandardErrorPath": str(host.state_dir() / "schedule-errors.log")}
        host.state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)  # launchd does not create the error log's folder
        private_schedule_log()  # launchd writes its own stderr, so create the file 0600 before it does
        write_private(plist, plistlib.dumps(spec).decode(), 0o644)
        launchctl("bootout", f"{domain}/{SCHEDULE_LABEL}")  # an older copy, if any; absent is fine
        code, text = launchctl("bootstrap", domain, str(plist))
        if code != 0:
            raise host.HostError(f"launchctl bootstrap failed ({code}): {text}", f"the agent file is {plist}; `trimreaper schedule remove` undoes it")
    elif args.action == "remove":
        code, text = launchctl("bootout", f"{domain}/{SCHEDULE_LABEL}")
        if plist.exists():
            plist.unlink()
    private_schedule_log()
    loaded = launchctl("print", f"{domain}/{SCHEDULE_LABEL}")[0] == 0
    last = host.state_dir() / "last-tick.json"
    try:
        last_tick = json.loads(last.read_text())
    except (OSError, ValueError):
        last_tick = None
    return {"label": SCHEDULE_LABEL, "agentFile": str(plist), "installed": plist.exists(), "loaded": loaded,
            "every": f"{plistlib.loads(plist.read_bytes()).get('StartInterval', 0) // 60} min" if plist.exists() else None,
            "lastTick": last_tick, "errorsLog": str(host.state_dir() / "schedule-errors.log")}


def cmd_owner_status(args) -> dict:
    return core.tool_reap_owner_status({})


def cmd_owner_compact(args) -> dict:
    return core.tool_reap_owner_compact({"run": args.run})


def cmd_owner_acknowledge(args) -> dict:
    return core.tool_reap_acknowledge({"run": args.run, "evidence": args.evidence, "actor": host.actor_of({})})


def cmd_mark(args) -> dict:
    """Give a folder its retention class: one marker file at its top level. `disposable` lets every other gate decide; any
    other class keeps the folder whatever else is true."""
    folder = Path(absolute(args.path))
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode):
        raise host.HostError(f"{folder} is not a directory")
    present = [entry.name for entry in os.scandir(folder) if entry.name.casefold().startswith(core.REAP_MARKER_PREFIX)]
    name = core.REAP_MARKER_PREFIX + args.retention
    if present and present != [name]:
        raise host.HostError(f"{folder} already carries {', '.join(present)}", "remove the other marker first: one marker per folder")
    if not present:
        fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    return {"path": str(folder), "retention": args.retention, "marker": name}


def cmd_policy_set(args) -> dict:
    """Set policy keys in the config file: `trimreaper policy-set evidenceExpiryDays=14 autoReap=false`."""
    path = host.config_path()
    if path.is_symlink():
        raise host.HostError(f"{path} is a symlink; policy-set writes a regular file", "edit the file it points to by hand")
    stored = {}
    if path.exists():
        stored = json.loads(path.read_text())
        if not isinstance(stored, dict):
            raise host.HostError(f"{path} must hold a JSON object")
    policy = dict(stored.get("policy") or {})
    for pair in args.pairs:
        key, sep, raw = pair.partition("=")
        if not sep:
            raise host.HostError(f"{pair!r} is not KEY=VALUE")
        try:
            policy[key] = json.loads(raw)
        except ValueError:
            policy[key] = raw
    stored["policy"] = policy
    unknown = sorted(set(stored) - set(host.DEFAULT_CONFIG))
    if unknown:
        raise host.HostError(f"{path} has unknown keys: {', '.join(unknown)}", "fix the file before changing the policy")
    host.check_config({**json.loads(json.dumps(host.DEFAULT_CONFIG)), **stored}, path)  # the whole result, before anything is written
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".json")
    with os.fdopen(fd, "w") as handle:
        json.dump(stored, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)
    return {"configFile": str(path), "policy": host.load_policy()}


def cmd_config(args) -> dict:
    def root(key, value):
        return str(value) if host.config().get(key) is not None else None
    return {"configFile": str(host.config_path()), "config": host.config(), "policy": host.load_policy(),
            "home": str(host.reap_home()), "stateDir": str(host.state_dir()), "receipts": str(host.reap_receipt_dir()),
            "ownerJournal": str(Path(host.reap_home(), *host.REAP_OWNER_DIRS)),
            "cloneBases": [{"path": str(path), "prefix": prefix} for path, prefix in host.reap_clone_bases()],
            "cacheRoot": str(host.reap_cache_root()), "archiveRoot": str(host.reap_archive_root()),
            "scratchRoot": root("scratchRoot", host.reap_agent_scratch_root()),
            "releaseRoot": root("releaseRoot", host.reap_release_root()),
            "releaseEvidenceRoot": root("releaseEvidenceRoot", host.reap_release_evidence_root()),
            "buildQueueStateDir": str(host.reap_queue_state()), "disk": host.disk_state(), "release": host.reap_release_marks(),
            "worktreeHomes": clean.clean_worktree_homes()}


def cmd_update(args) -> dict:
    """Check now and install a newer release, or: report only, skip it, roll back, or set automatic installation."""
    if args.check:
        return update.cmd_check(args)
    if args.skip:
        return update.cmd_skip(args)
    if args.rollback:
        return update.rollback()
    if args.auto:
        return update.cmd_auto(args)
    return update.cmd_update(args)


def cmd_core_digest(args) -> dict:
    body = clean_body()
    return {"version": __version__, "sha256": core_digest(), "lines": core_body().count("\n"),
            "clean": {"sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "lines": body.count("\n")}}


def parser() -> argparse.ArgumentParser:
    top = Parser(prog="trimreaper", description="Reclaim the disk that agent jobs left behind, removing only what it can prove is disposable.")
    top.add_argument("--version", action="version", version=f"trimreaper {__version__}")
    sub = top.add_subparsers(dest="command", required=True)

    job = sub.add_parser("job", help="record the jobs whose folders TrimReaper may reap").add_subparsers(dest="job_command", required=True)
    add = job.add_parser("add", help="record a job (status running unless --status says otherwise)")
    add.add_argument("id", type=job_id)
    add.add_argument("--title")
    add.add_argument("--cwd", help="the job's working folder")
    add.add_argument("--worktree", action="append", help="a linked git worktree the job owns (repeatable)")
    add.add_argument("--waits-on", type=job_id, help="a job whose artifacts this one still needs")
    add.add_argument("--status", choices=host.JOB_STATUSES, default="running")
    add.set_defaults(func=cmd_job_add)
    status = job.add_parser("status", help="change a job's status (done/failed/cancelled finish it)")
    status.add_argument("id", type=job_id)
    status.add_argument("status", choices=host.JOB_STATUSES)
    status.set_defaults(func=cmd_job_status)
    job.add_parser("list", help="every recorded job").set_defaults(func=cmd_job_list)

    for name in ("status", "reap-status"):
        audit = sub.add_parser(name, help="metadata-only audit: what is reapable, what is kept and why (deletes nothing)")
        audit.add_argument("--job", type=job_id)
        audit.add_argument("--items", action="store_true", help="list every item")
        audit.add_argument("--budget", type=int, default=None, help="seconds the audit may take (default: policy reapAuditSeconds, 60)")
        audit.add_argument("--limit", type=int, default=40)
        audit.add_argument("--after", type=job_id, help="resume after this job (the previous call's cursorAfter)")
        audit.set_defaults(func=cmd_status)

    reap = sub.add_parser("reap", help="run the guarded reaper once")
    target = reap.add_mutually_exclusive_group(required=True)
    target.add_argument("--job", type=job_id, help="one finished job's clones and cache folders")
    target.add_argument("--scratch", "--agentScratch", action="store_true", help="idle agent scratch folders")
    target.add_argument("--scratch-regen", "--scratchRegen", action="store_true",
                        help="at cleanAtPercent: regenerable folders of clean pushed scratch checkouts and merged scratch worktrees")
    target.add_argument("--archives", action="store_true", help="archives past archiveExpiryDays")
    target.add_argument("--release-evidence", "--releaseEvidence", action="store_true", help="superseded release evidence")
    target.add_argument("--releases", action="store_true", help="build targets of superseded release candidates")
    reap.add_argument("--expire-evidence", action="store_true", help="with --job: expire old screenshots, recordings and logs instead")
    reap.add_argument("--dry-run", action="store_true", help="run every gate, remove and write nothing")
    reap.set_defaults(func=cmd_reap)

    tick = sub.add_parser("tick", help="one scheduled pass: due jobs, scratch, archives, evidence expiry, clean at cleanAtPercent (and a quiet steady clean below it)")
    tick.add_argument("--record", action="store_true", help="also write the result to <stateDir>/last-tick.json")
    tick.set_defaults(func=cmd_tick)

    tidy = sub.add_parser("clean", help="free space outside jobs: tool caches, idle agent worktrees, idle repositories' output, finished jobs' folders; reports models and the rest")
    tidy.add_argument("--dry-run", action="store_true", help="plan, size and report; remove nothing")
    tidy.add_argument("--budget", type=int, default=None, help=f"wall-clock seconds budget for --dry-run (default {clean.CLEAN_DRY_RUN_SECONDS})")
    tidy.add_argument("--deep", action="store_true", help="also the deep tier (Go module cache, unused Docker images)")
    tidy.add_argument("--only", action="append", metavar="NAMES", help="comma-separated targets: " + ",".join(clean.CLEAN_NAMES))
    tidy.add_argument("--exact-path", metavar="ABSOLUTE_PATH", help="narrow one --only output rule to one discovered directory; never its parent or siblings")
    tidy.add_argument("--no-report", action="store_true", help="skip the models/browsers/disk-image report")
    tidy.add_argument("--clean-at-percent", "--high-watermark", type=float, help="high-water trigger percent (default 75)")
    tidy.add_argument("--clean-to-percent", "--low-watermark", type=float, help="stop at this measured occupancy (default 60)")
    tidy.add_argument("--no-escalate", action="store_true", help="routine rules only: do not climb the ladder when the goal is unmet")
    tidy.add_argument("--steady", action="store_true", help="the quiet pass: only long-idle repository output and old finished-job artifacts, whatever the disk level")
    tidy.add_argument("--trim-vm", action="store_true", help="also run the guided steps that shrink a stopped Colima VM's disk file "
                      "(start, prune unused images, volumes and build cache, fstrim, stop)")
    tidy.set_defaults(func=cmd_clean)

    move = sub.add_parser("offload", help="move cold folders to the external overflow volume (config key `offload`), leaving symlinks")
    move.add_argument("action", choices=("run", "status", "restore", "prune-dangling"))
    move.add_argument("path", nargs="?", help="restore: the original path; run: only this source folder")
    move.add_argument("--dry-run", action="store_true", help="plan and size; copy and remove nothing")
    move.add_argument("--all", action="store_true", help="move everything that qualifies, not only until the disk reaches cleanToPercent")
    move.add_argument("--limit-gb", type=float, help="stop after about this many GB")
    move.set_defaults(func=cmd_offload)

    disk_audit = sub.add_parser("audit", help="bounded, metadata-only top-down disk hog diagnostic (APFS purgeable, snapshots, VM disks, coverage)")
    disk_audit.add_argument("--min-mb", type=int, default=audit_mod.DEFAULT_MIN_MB, help=f"minimum size in MiB to list in topHogs (default {audit_mod.DEFAULT_MIN_MB})")
    disk_audit.add_argument("--budget", type=int, default=audit_mod.DEFAULT_BUDGET_SECONDS, help=f"wall-clock seconds budget (default {audit_mod.DEFAULT_BUDGET_SECONDS})")
    disk_audit.add_argument("--top", type=int, default=audit_mod.DEFAULT_TOP, help=f"maximum topHogs entries (default {audit_mod.DEFAULT_TOP})")
    disk_audit.set_defaults(func=cmd_audit)

    schedule = sub.add_parser("schedule", help="run `tick` on a schedule with launchd (macOS)")
    schedule.add_argument("action", choices=("install", "remove", "status"))
    schedule.add_argument("--minutes", type=int, default=30, choices=range(5, 1441), metavar="5-1440", help="interval (default 30)")
    schedule.set_defaults(func=cmd_schedule)

    owner = sub.add_parser("owner", help="the single-owner cleanup handoff").add_subparsers(dest="owner_command", required=True)
    owner.add_parser("status", help="the last run's phase and its token (expectedRun)").set_defaults(func=cmd_owner_status)
    compact = owner.add_parser("compact", help="archive and shrink a settled journal")
    compact.add_argument("--run", required=True, help="expectedRun from `owner status`")
    compact.set_defaults(func=cmd_owner_compact)
    acknowledge = owner.add_parser("acknowledge", help="settle a stopped run after reviewing its receipts")
    acknowledge.add_argument("--run", required=True, help="expectedRun from `owner status`")
    acknowledge.add_argument("--evidence", required=True, help="the absolute path of your 0600 handoff report (docs/SAFETY.md)")
    acknowledge.set_defaults(func=cmd_owner_acknowledge)
    # the names the engine's own hints use
    sub.add_parser("reap-owner-status", help="same as `owner status`").set_defaults(func=cmd_owner_status)

    mark = sub.add_parser("mark", help="give a folder a retention class")
    mark.add_argument("path")
    mark.add_argument("retention", choices=core.REAP_RETENTION_CLASSES)
    mark.set_defaults(func=cmd_mark)

    policy = sub.add_parser("policy-set", help="set policy keys in the config file (KEY=VALUE, values as JSON)")
    policy.add_argument("pairs", nargs="+", metavar="KEY=VALUE")
    policy.set_defaults(func=cmd_policy_set)

    updater = sub.add_parser("update", help="check for, install, skip or opt into a newer release")
    action = updater.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="report only: exit 0 current, 10 available, 1 check failed")
    action.add_argument("--skip", action="store_true", help="hide this version's notice until a newer one appears")
    action.add_argument("--rollback", action="store_true", help="restore the previous installer-managed version")
    action.add_argument("--auto", choices=("on", "off", "status"), metavar="on|off|status",
                        help="turn automatic installation on/off, or report the setting")
    updater.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    updater.set_defaults(func=cmd_update)

    sub.add_parser("mcp", help="serve these commands as MCP tools over stdio (for agent clients)").set_defaults(func=None)
    sub.add_parser("config", help="the effective configuration and folder layout").set_defaults(func=cmd_config)
    sub.add_parser("core-digest", help="SHA-256 of the engine (and of the clean pass) an embedding host must vendor byte for byte").set_defaults(func=cmd_core_digest)
    return top


def system_path() -> None:
    present = os.environ.get("PATH", "").split(os.pathsep)
    missing = [p for p in SYSTEM_PATH if p not in present]
    if missing:
        os.environ["PATH"] = os.pathsep.join([p for p in present if p] + missing)


def fail(message: str, hint: str | None = None) -> int:
    print(json.dumps({"error": message, "hint": hint}), file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    system_path()
    if args.command == "mcp":
        from . import mcp
        return mcp.serve()
    try:
        out = args.func(args)
    except host.HostError as error:
        return fail(str(error), error.hint)
    except core.ReapRefused as refusal:
        return fail(f"refused: {refusal}")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
        return fail(f"{error.__class__.__name__}: {error}", "nothing further was attempted; the receipts say what ran")
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    sys.stdout.flush()
    if args.command == "update":
        return update.check_exit(out) if args.check else 0
    code = 3 if out.get("errors") or out.get("stopped") else 0
    try:
        update.prune(code == 0)  # the rollback copy goes after the new version's first successful run
        update.after_command()  # after the command's own JSON: the notice on stderr, then a detached daily check
    except (host.HostError, OSError, ValueError):
        pass  # an update check or notice is never a reason to fail the user's command
    return code
