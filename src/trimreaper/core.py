"""TrimReaper core: the guarded reaper engine.

Everything between the `trimreaper core` markers below is the engine itself. A host runs it in one of two ways:

  * as this module, with the standalone host (`trimreaper.host`) supplying the names listed in HOST_NAMES;
  * embedded byte for byte in the host's own source, after the host has defined those names itself
    (see docs/EMBEDDING.md), the way UltraTerm vendors it.

Do not edit the engine in an embedding host: change it here, release, and re-vendor. `trimreaper core-digest`
prints the SHA-256 an embedded copy must match.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import plistlib
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .host import (  # noqa: F401  (the engine reads these as module globals)
    REAP_CLI, REAP_OWNER_DIRS, VERSION, HostError, actor_of, db, disk_level, disk_state, iso, job_meta, job_wait, live_all,
    load_policy, log_event, meta_json, now, reap_agent_scratch_root, reap_archive_root, reap_cache_root, reap_clone_bases,
    reap_home, reap_queue_state, reap_receipt_dir, reap_release_evidence_root, reap_release_marks, reap_release_root, require,
    row, rows, txn, whole_title, reap_output_ownership, reap_offload_root, reap_clone_id,
)

# The names an embedding host must define before the engine runs (checked by tests/test_embedding.py).
HOST_NAMES = (
    "REAP_CLI", "REAP_OWNER_DIRS", "VERSION", "HostError", "actor_of", "db", "disk_level", "disk_state", "iso", "job_meta",
    "job_wait", "live_all", "load_policy", "log_event", "meta_json", "now", "reap_agent_scratch_root", "reap_archive_root", "reap_cache_root",
    "reap_clone_bases", "reap_home", "reap_queue_state", "reap_receipt_dir", "reap_release_evidence_root",
    "reap_release_marks", "reap_release_root", "require", "row", "rows", "txn", "whole_title",
)

# >>> trimreaper core >>>
REAP_TERMINAL = ("done", "failed", "cancelled")
# Interrupted is terminal ONLY for the separately guarded, exact-output route.
REAP_OUTPUT_TERMINAL = REAP_TERMINAL + ("interrupted",)
REAP_OUTPUT_KINDS = ("target", "node_modules")
REAP_OUTPUT_SCHEDULE_ITEMS = 16
REAP_OUTPUT_SCHEDULE_SECONDS = 5
REAP_SETTLE_SECONDS = 900             # a job that just finished may still be corrected or resumed
REAP_CLOSED_SETTLE_SECONDS = 30       # ... unless its worker is already closed through the guarded cleanup: nothing can resume it
REAP_RETRY_SECONDS = (900, 3600, 6 * 3600)   # wait after a pass that preserved something, by attempt
REAP_TICK_JOBS = 2                    # jobs with artifacts one tick may reap
REAP_TICK_JOBS_PRESSURE = 8           # ... while the disk is at or above diskWarnPercent (the disk filled in a day)
REAP_SIZE_TTL = 6 * 3600              # a job folder's recorded size is re-measured after this long
REAP_SIZE_MEASURE_SECONDS = 20        # wall-clock budget for measuring unmeasured job folders in one tick
REAP_TICK_SECONDS = 60                # wall-clock budget of one tick's reaping
REAP_REGENERABLE = ("node_modules", ".next", ".open-next", ".cloudflare", "target", ".turbo", ".astro", "dist")
# Protected names are leaves the reaper NEVER enters (discovery, checks or removal): there is no carve-out below them (not
# .wrangler/tmp, not .vercel/output). An output that holds one anywhere is preserved whole.
REAP_PROTECTED_ROOTS = (".wrangler", ".vercel")        # local D1/KV/R2 state, the Vercel project link, env copies
REAP_PROTECTED_PREFIXES = (".env", ".dev.vars")        # secret-bearing files
REAP_RETENTION_CLASSES = ("disposable", "evidence", "customer", "release-runtime-rollback")
REAP_DISPOSABLE = "disposable"                         # the only retention class that may be removed; every other one, and any gap, is kept
REAP_MARKER_PREFIX = ".ut-retention-"                  # every candidate is disposable only through the marker file .ut-retention-disposable
# Self-cleaning: when only a build queue writes the disposable marker, installs, tests and private builds leave output that no
# gate can ever pass. Without a marker the reaper therefore DERIVES `disposable` in exactly three cases, and every other gate (git proofs, locks, protected scan,
# open handles, authority, receipts) still runs per item: (1) a dependency or compiler output of these names in a finished
# job's clone (dist is excluded: it can hold a release); (2) a job cache folder tagged as a tool cache by a valid CACHEDIR.TAG
# (Cargo, uv and ruff write one); (3) an unmarked job cache folder once its job finished evidenceExpiryDays ago, the same window
# the operator set for screenshots and logs. Any retention marker (evidence, customer, release...) still wins, a marker in
# the job folder preserves the whole job unless it is disposable, and `protected-archive` is never derived.
REAP_DERIVED_KINDS = ("node_modules", ".next", ".open-next", ".cloudflare", ".turbo", ".astro", "target")
# Astro writes these into .astro/ before any build output exists; an unignored .astro holding none of them is not its cache.
REAP_ASTRO_FILES = ("data-store.json", "content-assets.mjs", "content-modules.mjs", "types.d.ts")
# Disk pressure: clones of jobs that are parked or interrupted can hold a full disk while nothing runs in them. At or above
# diskWarnPercent, the regenerable build output of a job
# that is not starting or running is reapable too: such a job rebuilds it when it runs. Every per-item gate still applies (protected
# leaves, git proofs, locks, open handles, cwd), and nothing else of an unfinished job is touched.
# Parked/blocked jobs also surrender only derived output after parkedReapHours without a report; zero means pressure only.
# Nothing of a running, approved or queued job is touched, even under pressure.
REAP_PRESSURE_IDLE = ("parked", "blocked", "interrupted")
REAP_PRESSURE = threading.local()
# Where derived output of an unfinished job or an idle scratch checkout is found beyond the named clones (0.20.2): a git worktree or clone
# inside a job's cache folder (ownership "cache-worktree") and a checkout under agent scratch ("scratch-checkout"). There `dist` is derived
# output too (it is git-ignored, untracked and rebuilt by the build), and a Cargo `target` counts only when Cargo tagged it
# (CACHEDIR.TAG or .rustc_info.json): a folder merely named `target` could be source. Named job clones keep REAP_DERIVED_KINDS (never dist).
REAP_PRESSURE_KINDS = REAP_DERIVED_KINDS + ("dist",)
REAP_CACHE_WORKTREE = "cache-worktree"
REAP_SCRATCH_CHECKOUT = "scratch-checkout"
REAP_SCOPED_OWNERSHIP = (REAP_CACHE_WORKTREE, REAP_SCRATCH_CHECKOUT)
REAP_RUSTC_INFO = ".rustc_info.json"
REAP_VENDORED_NAMES = ("vendor", ".vendor", "vendored", "third_party", "third-party", "runtime", "runtimes", "bundled")  # a derived name below one of these is a vendored copy, not build output
REAP_BUNDLE_SUFFIXES = (".app", ".framework", ".xcframework", ".appex", ".bundle")   # a macOS bundle's folder: everything below it is shipped, not built here
REAP_PACKAGE_KINDS = ("node_modules", ".next", ".open-next", ".cloudflare", ".turbo", ".astro", "dist")   # output of a JS package: it sits beside that package's package.json
REAP_BUILD_CONFIGS = ("vite.config.", "webpack.config.", "rollup.config.", "tsup.config.", "esbuild.config.", "svelte.config.", "astro.config.",
                      "next.config.", "nuxt.config.", "tsconfig", "tauri.conf.json")
# A `dist` is build output only when EVERYTHING in it is recognisable web/build output (an allowlist of file types); anything else keeps it:
# an installer, an archive of any format, a channel manifest, an app bundle, a file of a type nobody listed. Beside it, the same release shapes
# keep it (the folder that holds `dist` may hold the installer a build wrote there).
REAP_DIST_WEB_SUFFIXES = (".js", ".mjs", ".cjs", ".map", ".css", ".html", ".htm", ".json", ".wasm", ".d.ts", ".d.mts", ".d.cts", ".tsbuildinfo",
                          ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".eot",
                          ".webmanifest")
REAP_DIST_TEXT_NAMES = ("robots.txt",)   # the only plain text a build writes by itself; LICENSE* and *.LICENSE.txt are accepted by prefix/suffix (0.20.2 R4)
REAP_DIST_BUILD_CONFIGS = ("vite.config.", "webpack.config.", "rollup.config.", "esbuild.config.", "astro.config.", "next.config.", "tsup.config.",
                           "parcel.config.", ".parcelrc", "svelte.config.")   # a bundler/build config beside `dist` is a positive build signal
REAP_DIST_VERSION_DIR = re.compile(r"v?\d+(?:\.\d+)+(?:[-+][\w.+-]*)?")   # v1.2.0, 1.2.0, 2.0.0-rc.1: a versioned folder is a release shape
REAP_DIST_RELEASE_SUFFIXES = (".app", ".dmg", ".pkg", ".ipa", ".msix", ".msixbundle", ".appx", ".appxbundle", ".sig", ".asc", ".tgz", ".txz", ".tbz2",
                              ".tar", ".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst", ".tar.lz", ".zip", ".gz", ".xz", ".bz2", ".zst", ".7z", ".rar", ".lz",
                              ".lzma", ".z", ".cab", ".iso", ".img", ".exe", ".msi", ".deb", ".rpm", ".appimage", ".apk", ".aab", ".whl", ".egg", ".gem",
                              ".snap", ".flatpak", ".vsix", ".crx", ".xpi", ".jar", ".war", ".nupkg", ".blockmap", ".sha256", ".sha512", ".framework")
REAP_DIST_RELEASE_NAMES = ("releases", "release", "appcast.xml", "sha256sums", "sha256sums.txt", "checksums.txt", "sha512sums", "sha512sums.txt")
# a channel manifest an updater reads: latest.yml, latest-mac.yml, latest-linux-arm64.yml, beta-mac.yml, alpha.yml, release.json, release-manifest.json ...
REAP_DIST_CHANNEL = re.compile(r"(?:latest|beta|alpha|stable|canary|nightly|release|releases|appcast|update|updates)(?:[-_.][\w.-]*)?\.(?:ya?ml|json|xml|plist)")
REAP_AUDIT_SHELL_SECONDS = 90         # the ceiling of a non-tick audit's budget (a bare or explicit reap-status): x REAP_AUDIT_OVERRUN is 112.5 s, under the 120 s shell guard
REAP_AUDIT_MAX_SECONDS = 480          # absolute ceiling of any audit budget, escalated or not on the tick, whatever the policy says
REAP_AUDIT_FLOOR_SECONDS = 0.05       # a size taken after the deadline still sees a little of the folder (a directory's own blocks are 0 on APFS); the hard ceiling below still caps the sum
REAP_AUDIT_OVERRUN = 1.25             # hard ceiling of a whole audit: budget x this; past it a size is a lower bound taken in no time
REAP_AUDIT_JOB_SHARE = 0.4            # the share of the budget the job audits keep for themselves, whatever agent scratch spent first
REAP_PIN_HOLDER = re.compile(r"(?:input-pinned-by|awaited-by):(J-\d{4,5})\((\w+)\)$")   # the blocker text of a pinned producer
REAP_PROBE = threading.local()   # an audit's hard ceiling (monotonic): no git probe of that audit starts after it or runs past it
REAP_PIN_ITEM = threading.local()   # the item the engine is deciding on right now: a host's input pin consults it through reap_pin_released
# Escalation: the clean pass climbs a ladder when its goal is unmet and, for one rung, widens the windows that decide when a finished
# job's artifacts age out. An override only ever SHORTENS a window the operator set to a positive number (0 means off, and
# stays off), it is thread-local, and no gate other than a window changes: git proofs, locks, handles, secrets, claims and
# receipts all still run. `pinnedHours` also releases the pin a stale interrupted job puts on the folders it waits on.
REAP_ESCALATION = threading.local()
REAP_ESCALATION_WINDOWS = ("cloneExpiryDays", "evidenceExpiryDays")


@contextmanager
def reap_escalated(windows: dict | None = None, pinned_hours: float | None = None, keep_unsaved: bool = False):
    """For the calls inside: shorter job windows, a shorter pin, and with `keep_unsaved` no archiving, so a clone holding work no remote
    has is kept as it was instead of being archived at a window the operator did not set (only the ladder's last rung archives)."""
    previous = getattr(REAP_ESCALATION, "rung", None)
    REAP_ESCALATION.rung = {"windows": dict(windows or {}), "pinnedHours": pinned_hours, "keepUnsaved": bool(keep_unsaved)}
    try:
        yield
    finally:
        REAP_ESCALATION.rung = previous


def reap_policy() -> dict:
    """The host's policy with the running escalation rung's shorter windows applied (a window of 0 is off and is never turned on)."""
    policy = dict(load_policy())
    rung = getattr(REAP_ESCALATION, "rung", None)
    for key, days in ((rung or {}).get("windows") or {}).items():
        value = policy.get(key)
        if key in REAP_ESCALATION_WINDOWS and isinstance(value, int) and not isinstance(value, bool) and value > 0 \
                and isinstance(days, int) and not isinstance(days, bool) and 0 < days < value:
            policy[key] = days
    if (rung or {}).get("keepUnsaved"):
        policy["cloneArchive"] = "keep"  # the more conservative value: such a clone's refusal stands
    return policy


def reap_policy_days(key: str, default: int, policy: dict | None = None) -> int:
    """A whole-number day count from the policy: the default when the key is absent, 0 (off) when the value cannot be read."""
    policy = policy if policy is not None else reap_policy()
    if key not in policy:
        return default
    value = policy[key]
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def reap_unsaved_days(policy: dict | None = None) -> int:
    """`unsavedArchiveDays`: idle days after which a scratch or job folder whose only blocker is unsaved git work is archived, then
    removed. 0 (and cloneArchive other than "archive") turns it off: such a folder is kept, exactly as before."""
    policy = policy if policy is not None else reap_policy()
    if policy.get("cloneArchive", "archive") != "archive":
        return 0
    return reap_policy_days("unsavedArchiveDays", UNSAVED_ARCHIVE_DAYS, policy)


def reap_pin_released(conn, other: dict, item: dict | None = None, pressure: bool | None = None) -> bool:
    """A job that waits on, or names as an input, another job's folders no longer pins them: it finished (done, failed,
    cancelled), or, while an escalation rung runs, it was interrupted longer than the rung's `pinnedHours` ago on a verified
    interruption clock. An unproved clock, a parked, blocked, queued or running job keeps the pin."""
    if other.get("status") in REAP_TERMINAL:
        return True
    # A parked or interrupted pinner stops holding PURE derived output under disk pressure only when the output is provably regenerable by
    # that pinner itself (reap_pin_regenerable). The item is the argument, or the one the engine is deciding on (REAP_PIN_ITEM), so a host's
    # own pin check reaches the same answer through this function. Every other pinner of the same output is asked separately by the caller.
    if other.get("status") in ("parked", "interrupted"):
        target = item if item is not None else getattr(REAP_PIN_ITEM, "item", None)
        if target is not None and reap_pin_regenerable(conn, other, target):
            if item is None:
                # a host asks this once per job record for every item it decides on: the disk reading is taken once per item
                if getattr(REAP_PIN_ITEM, "verdict", None) is None:
                    REAP_PIN_ITEM.verdict = reap_pressure_item(target) and reap_pressure_now()
                if REAP_PIN_ITEM.verdict:
                    return True
            elif reap_pressure_item(item) and (pressure if pressure is not None else reap_pressure_now()):
                return True
    rung = getattr(REAP_ESCALATION, "rung", None)
    hours = (rung or {}).get("pinnedHours")
    if other.get("status") != "interrupted" or isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
        return False
    stamp = reap_interruption_clock(conn, other)
    return stamp is not None and now() - stamp >= hours * 3600


def reap_idle_expired(job: dict, policy: dict) -> bool:
    """No report/activity for the parked window; absent timestamps fail closed."""
    hours = policy.get("parkedReapHours", 24)
    if job.get("status") not in ("parked", "blocked") or isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
        return False
    meta = job_meta(job)
    clocks = [source.get(key) for source in (job, meta) for key in
              ("created_at", "started_at", "updated_at", "last_reported_at", "last_report_at", "lastReportAt", "parked_at", "blocked_at")]
    for nested in ("parked", "resume", "waitingOn", "needsOperator"):  # the host records park/resume/wait/ask times inside meta
        value = meta.get(nested)
        if isinstance(value, dict):
            clocks += [value.get(key) for key in ("at", "since", "parkedAt")]
    clocks = [stamp for stamp in clocks if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)]
    return bool(clocks) and now() - max(clocks) >= hours * 3600


def reap_pin_regenerable(conn, pinner: dict, item: dict) -> bool:
    """True only when the pinner itself rebuilds this output: it is parked or interrupted, works INSIDE the checkout the output sits in (its cwd
    is below the item's root), and, if interrupted, no continuation of it is live or unreadable. A producer's output that a consumer merely
    reads (the pin the host records for an input) is not regenerable by the consumer: the producer is done and will not rebuild it, and the
    consumer would resume to a missing input. Nothing proves it then, so the pin holds."""
    if pinner.get("status") not in ("parked", "interrupted") or not item.get("root"):
        return False
    cwd = pinner.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    try:
        if not reap_inside(reap_canon(cwd), reap_canon(item["root"])):
            return False
    except (OSError, ValueError, ReapRefused):
        return False
    if pinner["status"] == "interrupted":
        successors = reap_continuation_ids(conn, pinner["id"])
        if successors is None:
            return False
        for successor_id in successors:
            successor = row(conn, "SELECT status FROM jobs WHERE id=?", (successor_id,))
            if not successor or successor["status"] not in REAP_TERMINAL:
                return False
    return True


def reap_pinners(conn, job_id: str, blocker: str | None = None, table: list | None = None) -> list[dict]:
    """EVERY unfinished job that pins this job's folders: the ones that wait on it, and the one the blocker text names (a host's input pin has
    no wait record, the text is all the engine has of it). The audit and the removal ask this same question. `table` is the jobs table read once."""
    named = REAP_PIN_HOLDER.match(blocker or "")
    return [other for other in (table if table is not None else rows(conn, "SELECT * FROM jobs")) if other["status"] not in REAP_TERMINAL
            and ((job_wait(other) or {}).get("job") == job_id or (named is not None and other["id"] == named.group(1)))]


def reap_pressure_now() -> bool:
    """The disk is at or above diskWarnPercent. No reading is not pressure."""
    try:
        return disk_level(reap_policy(), disk_state()) != "ok"
    except (OSError, HostError):
        return False


def reap_pressure_item(item: dict) -> bool:
    """True for pure derived output, the only thing disk pressure ever releases from an unfinished job: a derived dir of a named
    clone (REAP_DERIVED_KINDS), of a worktree in a job's cache folder (those and `dist`), or a job cache folder that is itself a Cargo
    target dir (tagged by Cargo, never one that holds a release). Every per-item gate still runs for it."""
    path = str(item.get("path") or "")
    if item.get("class") == "job-clone-regenerable":
        kinds = REAP_PRESSURE_KINDS if item.get("ownership") == REAP_CACHE_WORKTREE else REAP_DERIVED_KINDS
        return item.get("kind") in kinds and os.path.basename(path) == item.get("kind")
    return reap_standalone_target(item)


def reap_standalone_target(item: dict) -> bool:
    """A job cache folder (<cache>/J-NNNN/target-*) that Cargo wrote as a whole: tagged, or holding Cargo's own .rustc_info.json."""
    path = str(item.get("path") or "")
    return item.get("class") == "job-cache-subdir" and item.get("kind") == "cache-subdir" and item.get("ownership") == "job-cache-dir" \
        and reap_fold(os.path.basename(path)).startswith("target") and reap_cargo_target_recognised(path)


def reap_pressure_allows(item: dict, job: dict) -> bool:
    """Only derived output of idle jobs, under pressure or after their quiet window."""
    return reap_pressure_item(item) \
        and job["status"] in REAP_PRESSURE_IDLE \
        and (bool(getattr(REAP_PRESSURE, "on", False)) or (item.get("kind") != "dist" and reap_idle_expired(job, reap_policy()))) \
        and reap_idle_terminal_allows(job)


def reap_idle_terminal_allows(job: dict) -> bool:
    terminal = job.get("terminal_id")
    if not terminal:
        return True
    live = reap_live_ids()
    if live is None or terminal in live:
        return False
    with db() as conn:
        record = row(conn, "SELECT status FROM cleanup_records WHERE terminal_id=?", (terminal,))
        siblings = rows(conn, "SELECT id,status FROM jobs WHERE terminal_id=? AND id!=?", (terminal, job["id"]))
    return not (record and record["status"] in ("verified", "closing", "awaiting-final-reply", "unknown")) \
        and not any(j["status"] not in REAP_TERMINAL for j in siblings)
CACHEDIR_TAG = "CACHEDIR.TAG"
CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"   # bford.net/cachedir: the first 43 bytes of a valid tag
REAP_SCAN_DEPTH = 4                   # directory levels searched for regenerable dirs inside one clone
REAP_DIST_DEPTH = 8                   # levels below `dist` the allowlist scan enters; deeper keeps it
REAP_SCAN_ENTRIES = 100000            # entries one bounded walk may list before it reports itself incomplete
# A release artifact a cargo target can hold: a bundle, a disk image, a package. Its version decides whether the target
# may go, so the scan below has to find all of them and read their versions. The class counts the engine's own set (the
# one reap_target_release_bearing uses); the scan looks wider, because an archive or an installer of the product is a
# release artifact too. It records a file when its suffix is a release artifact or an installer of one, when its name
# names the installed product and carries a version, or when its name mentions the installed product in any spelling and
# carries a version. A file of the product whose version cannot be read keeps the folder: what it holds is not a release
# the rule may compare. A Cargo package archive (".crate") is the library's version, not the app's release, so it is not
# recorded at all. A release file that neither carries one of those suffixes nor names or mentions the installed product
# is not recorded, even when it carries a clear version: the class's names-only check never saw it either.
REAP_RELEASE_ARTIFACTS = (".app", ".dmg", ".pkg", ".ipa", ".msix")
REAP_RELEASE_SIGNATURES = (".sig", ".asc")
# The scan looks wider than the class: an archive or an installer of the same product is a release artifact as well, and
# the class's names-only check never sees it. The class itself keeps its own set: widening it would hold more targets
# than today, which is a retention change this rule does not ask for.
REAP_RELEASE_SCAN_ARTIFACTS = REAP_RELEASE_ARTIFACTS + REAP_RELEASE_SIGNATURES + (
    ".zip", ".tar.gz", ".msi", ".exe", ".appimage", ".deb", ".rpm", ".mpkg", ".xip", ".appx", ".appxbundle",
    ".msixbundle")
# The characters that may follow the product's name in a file name: a release is published as "UltraTerm_3.8.4.dmg",
# as "UltraTerm.app.tgz" or as "ultraterm-3.8.4.tgz".
REAP_RELEASE_SEPARATORS = " _.+-"
# A file that names the product is a release when it carries one of these extensions, or a bundle inside it, or a version.
REAP_RELEASE_SHAPES = (".zip", ".tar", ".tar.gz", ".tar.xz", ".tar.zst", ".tar.bz2", ".tgz", ".txz", ".7z", ".xip", ".gz",
                        ".bz2", ".xz", ".zst", ".lz", ".lzma", ".lzh", ".cab", ".msu", ".rar", ".iso", ".img", ".snap",
                        ".flatpak", ".msi", ".exe", ".appimage", ".deb", ".rpm", ".appx", ".appxbundle", ".msixbundle",
                        ".mpkg", ".app", ".dmg", ".pkg", ".ipa", ".msix")
REAP_RELEASE_SCAN_ENTRIES = 500000     # entries one release-artifact scan may list before it gives up
REAP_RELEASE_SCAN_DEPTH = 32           # levels below the target the release-artifact scan may enter
REAP_RELEASE_VERSION_BYTES = 1 << 20  # a bundle's Info.plist is small; a bigger one is not read
# No directory is skipped because of its name: a folder that happens to be called "deps" or "examples" may hold a
# distributable, and a scan that skipped it could not prove that the target holds no other release. A protected name
# and a git directory are never entered (the engine's own rules everywhere), and a release artifact is read, not
# entered. The entry budget and the depth cap keep the folder when they are reached.
REAP_RELEASE_VERSION = re.compile(r"(\d+\.\d+\.\d+)")
REAP_WALK_ENTRIES = 500000            # entries the names-only protected scan may list before it refuses
REAP_MAX_DEPTH = 128                  # directory levels a scan or the removal descends; deeper fails closed
REAP_AUDIT_SECONDS = 60               # default wall-clock budget of one reap-status sizing pass (policy key reapAuditSeconds); under the 120 s shell guard so a bare reap-status returns
REAP_AUDIT_SCRATCH_SHARE = 0.4        # the share of the budget agent scratch (157 folders, 35 GB) is audited within, first: it was starved by 70 GB of worktrees
REAP_AUDIT_ESCALATE = 8               # the tick's own audit may grow its budget up to this many times while the previous audit ended incomplete
REAP_RECEIPT_LOCK_SECONDS = 10        # bounded blocking wait for the receipt file lock; a longer wait is receipt-unavailable:lock-timeout
REAP_UNSAFE_CONFIG_SECTIONS = ("include", "includeif", "filter")   # Git config sections that read another file or run a command
REAP_JOB_NUMBER = re.compile(r"(?:^|[-_.])(?:[jJ]|J-)(\d{4,5})(?!\d)")  # foo-j0349, j0349-foo, .j0349, foo-J-0349, J-0349 (dashed: uppercase only)
REAP_JOB_ID = re.compile(r"J-\d{4,5}")
# An allowed root may not be, enclose or sit inside a system root, and may not be or enclose a system parent.
REAP_SYSTEM_ROOTS = ("/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/opt",
                     "/cores", "/dev", "/Volumes", "/var/db", "/private/var/db")
REAP_SYSTEM_PARENTS = ("/Users", "/private", "/var", "/private/var", "/tmp", "/private/tmp")
REAP_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# macOS: no symlink in any component of the root path. The kernel rejects it combined with O_NOFOLLOW (EINVAL).
REAP_ROOT_FLAGS = (REAP_DIR_FLAGS & ~os.O_NOFOLLOW) | os.O_NOFOLLOW_ANY if hasattr(os, "O_NOFOLLOW_ANY") else REAP_DIR_FLAGS
# A protected leaf's identity is its own lstat and nothing below it (the leaf is never entered): see reap_identity.
REAP_IDENTITY_SCOPE = "root-lstat-only"
REAP_IDENTITY_KEYS = ("kind", "dev", "ino", "mode", "nlink", "size", "mtimeNs", "ctimeNs", "scope", "entries", "bytes", "unverified", "rootMetaDigest")
# The retention class fixes which proofs an item needs; a caller can add none and remove none. "retention" says where the
# class gets its retention from: ALL classes require an explicit owner marker freshly found on the item itself.
# A build name, gitignore or a superseded release is not evidence that customer/QA/rollback bytes may go.
REAP_CLASSES = {
    "job-derived-output": {"git": (), "lock": True, "retention": "marker"},
    # A finished job's regenerable output rebuilds from the source that stays in the clone, so the clone's own uncommitted
    # or stashed tracked work is not the output's business: derived kinds need derivedGit instead of clean/pushed. The
    # output is still proved git-ignored and untracked, and every protected leaf, lock, handle and retention gate stands.
    "job-clone-regenerable": {"git": ("ignored", "clean", "pushed", "untracked"), "derivedGit": ("ignored", "untracked"),
                              "lock": True, "retention": "marker"},
    "job-cache-subdir": {"git": (), "lock": False, "retention": "marker"},
    # Regenerable dirs of a git checkout under agent scratch (the derived rule of 2026-11-09): disposable only at disk pressure, once the
    # checkout is clean with every commit pushed and no stash, and nothing in it changed or opened for scratchRegenIdleHours.
    # (0.20.2) The checkout's own unpushed commits, edits and stash are not the derived dir's business: it needs only to be git-ignored and
    # untracked, and the quiet proof. The checkout itself is never touched.
    "scratch-regenerable": {"git": ("clean", "pushed", "ignored", "untracked"), "derivedGit": ("ignored", "untracked"),
                            "lock": True, "retention": "marker"},
    "release-target": {"git": ("ignored", "untracked"), "lock": True, "retention": "marker"},
    # <scratch root>/<task>: the one home for agent scratch outside a job (delegation staging, ad-hoc audits).
    # Each folder goes once nothing in it changed for evidenceExpiryDays; nested repos are proved like job cache folders.
    "agent-scratch": {"git": (), "lock": False, "retention": "marker"},
    "release-evidence": {"git": (), "lock": False, "retention": "marker"},
    # The whole clone of finished jobs: "clone-root" adds the whole-repository proof (standalone clone) or the worktree's own
    # HEAD reflog proof (linked worktree), and the known-build-output proof for every ignored entry.
    "job-clone-root": {"git": ("clean", "pushed", "clone-root"), "lock": True, "retention": "marker"},
    # <archive root>/<job>/<archive>: what the reaper saved before it removed an expired clone (cloneArchive). Each
    # archive goes archiveExpiryDays after it was written; a retention marker in it keeps it.
    "job-archive": {"git": (), "lock": False, "retention": "marker"},
}
# Ignored entries a removable clone may hold: regenerable build and tool output only. Anything else ignored (local data,
# downloads, logs, databases, notes) keeps the whole clone.
CLONE_IGNORED_OK = frozenset(REAP_REGENERABLE + ("build", "out", ".svelte-kit", "coverage", ".cache", ".parcel-cache", ".vite",
                                                 ".output", ".nuxt", "test-results", "playwright-report", "__pycache__", ".pytest_cache",
                                                 ".ruff_cache", ".mypy_cache", ".eslintcache", "storybook-static", ".venv", "venv",
                                                 ".DS_Store", ".ut-retention-disposable", ".build"))
CLONE_IGNORED_SUFFIXES = (".tsbuildinfo", ".pyc")
# ---- archive before removal (policy cloneArchive) -------------------------------------------------------------------------------
# Folders an archive never copies, by name, at any depth: dependency, compiler and tool output that a checkout regenerates
# (SwiftPM's .build holds its own bare package repositories). Protected names (.env*, .dev.vars*, .wrangler, .vercel) are never
# copied either, unless the clone goes whole under cloneProtectedCopies=remove: then they are saved owner-only (protected.tar.gz).
REAP_ARCHIVE_SKIP = frozenset(REAP_REGENERABLE + (".build", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
                                                  ".parcel-cache", ".svelte-kit", ".nuxt", ".output", ".vite", ".cache", "coverage",
                                                  "test-results", "playwright-report", "storybook-static", ".gradle",
                                                  "DerivedData", "Pods", ".dart_tool", ".expo", ".DS_Store"))
REAP_ARCHIVE_MAX_BYTES = 4 * 2 ** 30   # input bytes one archive may copy; more is `archive-too-large` (named, never a silent skip)
REAP_ARCHIVE_MAX_FILES = 200000        # files one archive may copy
REAP_ARCHIVE_REFLOG_TIPS = 5000        # reflog commits one linked worktree may name for its bundle
REAP_NONGIT_GRACE_DAYS = 2             # a git error is retried (tick backoff) this many days past cloneExpiryDays; then the folder is non-git
# Folders whose untracked or ignored screenshots, recordings and logs are genuine evidence (they expire past evidenceExpiryDays). A
# file git tracks, or an untracked file outside these folders that no .gitignore rule covers, is source: archived whatever its age.
REAP_EVIDENCE_DIRS = frozenset(("screenshots", "screenshot", "evidence", "logs", "log", "traces", "playwright-report", "test-results",
                                "test-artifacts", "e2e-results"))
REAP_WORKTREE_STALE_DAYS = 30          # a linked worktree whose folder is missing counts as moved (unknown) until its entry is this old
REAP_REVISIT_SECONDS = 6 * 3600        # a job that finished clean but still has a clone is looked at again this often (clone expiry)
REAP_LFS_DIR = os.path.join("lfs", "objects")   # below the git dir: Git LFS content that may exist nowhere else
# Refusals that mean "work no remote holds, or git cannot say": with cloneArchive=archive an expired folder is archived, then removed.
REAP_ARCHIVABLE = ("dirty", "unpushed", "stash-present", "unproved-tags", "unproved-refs", "unproved-git-objects", "ignored-unknown",
                   "unproved-git-dir", "nested-git-in-clone", "nested-git-boundary", "git-error", "git-unsafe-index", "git-untracked",
                   "protected-copies", "linked-worktree")   # linked-worktree: a worktree INSIDE the folder (its HEAD is bundled, its entry forgotten)
# ...of which these say git itself cannot be trusted or read here: retried, then archived as plain files (non-git).
REAP_NONGIT = ("git-error", "git-unsafe-index", "git-untracked")
AGENT_SCRATCH_OWNER = "agent-scratch"
# <release-evidence root>/<version>: the host app keeps the installed version, the single rollback and anything newer than
# installed; each component (component-1.2.3 ...) keeps its newest RELEASE_EVIDENCE_KEEP versions.
RELEASE_EVIDENCE_OWNER = "release-evidence"
RELEASE_EVIDENCE_KEEP = 2
RELEASE_EVIDENCE_NAME = re.compile(r"^(?:(?P<product>[a-z][a-z-]*?)-)?(?P<version>\d+\.\d+\.\d+)(?P<suffix>-[A-Za-z0-9.-]+)?$")
AGENT_SCRATCH_IDLE_MAX_ENTRIES = 3000000  # entries one folder's idle walk may list; past it the walk stops and says so
AGENT_SCRATCH_IDLE_MAX_BYTES = 0          # bytes one folder's idle walk may see; 0 = no byte bound (bytes bound no work)
AGENT_SCRATCH_IDLE_SECONDS = 60           # wall-clock budget of one folder's idle walk; past it the walk stops and says so
AGENT_SCRATCH_LIST_SECONDS = 20           # the whole listing of the agent-scratch root may spend this long proving folders
AGENT_SCRATCH_FILES_BATCH = 100       # loose files of the root judged against one fresh look at the running programs
AGENT_SCRATCH_FILES_SECONDS = 60      # no further batch begins after this
AGENT_SCRATCH_TICK_SECONDS = 3600     # the tick sweeps agent scratch at most hourly
AGENT_SCRATCH_CURSOR = "reaper:agent-scratch-cursor"   # meta: the last folder the listing proved; the next pass starts after it and wraps
AGENT_SCRATCH_PROOFS = "reaper:agent-scratch-proofs"   # meta: per-folder idle proofs keyed by (device, inode, ctime) of the folder
AGENT_SCRATCH_PROOF_SECONDS = 3 * 86400                # a remembered proof older than this is taken again, whatever the folder's ctime says
AGENT_SCRATCH_PROOF_KEPT = 5000                        # folders whose proofs one listing remembers
# Proofs worth remembering: a walk that finished or stopped on a property of the folder itself. A walk that ran out of TIME or
# could not read an entry says nothing lasting about the folder, so it is taken again at the folder's next turn.
AGENT_SCRATCH_PROOF_FINAL = ("idle", "recent-change", "protected-leaf", "budget-exceeded", "budget-bytes-exceeded", "too-deep", "mountpoint")
UNSAVED_ARCHIVE_DAYS = 7              # default `unsavedArchiveDays`: idle scratch holding only unsaved git work is archived, then removed
INTERRUPTED_EXPIRY_DAYS = 7           # default `interruptedExpiryDays`: an interrupted job with no continuation ages like a failed one
ARCHIVE_BUNDLE_MODES = ("self-contained", "thin-local")   # `archiveBundleMode`
REAP_ARCHIVE_UNSAVED_OWNER = "scratch-unsaved"            # <archive root>/<this>/<folder-stamp>: unsaved work of agent scratch; follows archiveExpiryDays


class ReapRefused(Exception):
    """An item is preserved. The message is the blocking reason that reap-status shows and the receipt records."""


def reap_fold(name: str) -> str:
    """The comparison form of a name or path: APFS and HFS+ ignore case and normalisation, so `.Wrangler`, `.VERCEL` and
    `.ENV.local` are the protected entries too."""
    if name.isascii():
        return name.lower()
    return unicodedata.normalize("NFKC", name).casefold()


# Committed env TEMPLATES (.env.example, .env.local.template, .dev.vars.sample ...) carry no secret by convention and, once the
# clone is proved clean and pushed, an exact copy lives on the remote. Only for a whole clone, and only when git tracks the
# file, is such a plain file allowed through the protected scan and removed with the clone (otherwise a committed
# .env.example alone would keep a clone forever). .envrc, .env, .env.local, .dev.vars, .wrangler and .vercel stay protected.
REAP_ENV_TEMPLATE = re.compile(r"^\.(?:env|dev\.vars)(?:\.[a-z0-9_-]+)*\.(?:example|sample|template)$")


def reap_env_template(rel: str) -> bool:
    """A tracked-path name whose ONLY protected component is its last one, and that one is an env template."""
    parts = [p for p in rel.split("/") if p]
    return bool(parts) and not any(reap_protected(p) for p in parts[:-1]) and bool(REAP_ENV_TEMPLATE.match(reap_fold(parts[-1])))


def reap_tracked_templates(repo: str) -> frozenset:
    """Absolute paths of env templates the clone's index tracks (index listing only: the working tree is not read)."""
    code, out = reap_git(repo, "ls-files", "-z")
    if code != 0:
        raise ReapRefused(f"git-error:ls-files:{code}")
    return frozenset(os.path.join(repo, rel) for rel in out.split("\0") if rel and reap_env_template(rel))


def reap_repo_templates(path: str, whole_clone: bool = False) -> frozenset:
    """Tracked env templates for a git repository at `path` (or direct child repositories of a scratch/job folder).
    For a whole clone, git errors refuse; elsewhere any unreadable or unsafe repository contributes nothing (fail closed)."""
    if whole_clone:
        return reap_tracked_templates(path)
    found = set()
    candidates = []
    if os.path.lexists(os.path.join(path, ".git")):
        candidates.append(path)
    else:
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if not reap_protected(entry.name) and not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                        if os.path.lexists(os.path.join(entry.path, ".git")):
                            candidates.append(entry.path)
        except OSError:
            return frozenset()
    for repo in candidates:
        try:
            found.update(reap_tracked_templates(repo))
        except (ReapRefused, OSError):
            continue
    return frozenset(found)


def reap_protected(name: str) -> bool:
    """Names the reaper never enters or deletes: local secrets, the Vercel project link/config and Wrangler state."""
    if name.isascii():
        if not name or name[0] != ".":
            return False
        low = name.lower()
        return low in REAP_PROTECTED_ROOTS or low.startswith(REAP_PROTECTED_PREFIXES)
    name = unicodedata.normalize("NFKC", name).casefold()
    return name in REAP_PROTECTED_ROOTS or name.startswith(REAP_PROTECTED_PREFIXES)


def reap_is_git(name: str) -> bool:
    if name == ".git":
        return True
    if name.isascii():
        return len(name) == 4 and name.lower() == ".git"
    return unicodedata.normalize("NFKC", name).casefold() == ".git"


REAP_GIT_SCOPE = threading.local()  # .scope: a recorded fixture's proven Git folders; set only while fixture_remove_and_verify runs


def reap_git_scoped(rel: str, scope=None) -> bool:
    """Whether a Git entry at `rel` (relative to the scanned folder) sits below one of the proven top-level folders `scope`. The
    fixture root itself never qualifies, and the caller must have proved the scope (fixture_git_scope) before passing it."""
    scope = getattr(REAP_GIT_SCOPE, "scope", frozenset()) if scope is None else scope
    parts = rel.split("/") if rel else []
    return (len(parts) >= 2 and parts[0] in scope and not reap_protected(parts[-1])
            and not any(reap_protected(part) or reap_is_git(part) for part in parts[1:-1]))


def reap_refuse_git_layout(rel: str, names: list) -> None:
    """A directory that lists HEAD, objects and refs is a Git directory whatever it is called: a bare repository, a
    `--separate-git-dir` target, a moved `.git`. Names only (nothing is stat'ed, opened or run, and the directory is refused
    before any entry in it is visited), so Git metadata this code did not name is never entered and never trusted. A
    Only `.git` itself is left to that repository's proof; nested metadata stores such as `.git/modules/*` remain independently protected."""
    if reap_is_git(rel.rpartition("/")[2]):
        return
    folded = {reap_fold(name) for name in names}
    if "objects" in folded and folded.intersection({"head", "refs", "packed-refs", "reftable"}):
        # Partial and reftable Git stores can still hold the only copy of local work.
        raise ReapRefused(f"unproved-git-dir:{rel or '.'}")


def reap_named(error: BaseException) -> str:
    code = getattr(error, "errno", None)
    return f"{error.__class__.__name__}:{errno.errorcode.get(code, code)}" if code else error.__class__.__name__


def reap_canon(path) -> str:
    return os.path.realpath(str(path))


def reap_inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def reap_inside_folded(path: str, root: str) -> bool:
    return reap_inside(reap_fold(path), reap_fold(root))


def reap_job_ids(*names: str) -> list[str]:
    """Job ids named by directory names: foo-j0349, j0349-foo, .j0349-foo, foo-J-0349, J-0349."""
    found = []
    for name in names:
        for number in REAP_JOB_NUMBER.findall(name):
            job_id = f"J-{int(number):04d}"
            if job_id not in found:
                found.append(job_id)
    return found


def reap_free_bytes() -> int | None:
    for volume in ("/System/Volumes/Data", str(Path.home())):
        try:
            usage = os.statvfs(volume)
        except OSError:
            continue
        return usage.f_bavail * usage.f_frsize
    return None


def reap_disk_state(volume: str) -> dict | None:
    """APFS df Used is not shutil's total-minus-free (which includes shared container allocation).
    Exact goals use df's used/available columns. A failed probe keeps only a named conservative
    admission fallback; usedBytes is unknown, so cleanup never reports a met goal from it.
    """
    reason = "df-malformed-output"
    try:
        code, text = reap_probe(["df", "-kP", volume], 5, env={**os.environ, "LC_ALL": "C"})
        if code == 0:
            lines = text.strip().splitlines()
            fields = lines[-1].split(None, 5) if len(lines) == 2 else []
            if len(fields) == 6 and all(v.isdecimal() for v in fields[1:4]):
                used, free = int(fields[2]) * 1024, int(fields[3]) * 1024
                total = used + free
                if total > 0:
                    return {"path": volume, "usedPercent": -(-used * 100 // total), "usedBytes": used,
                            "freeBytes": free, "measurement": "df-kP"}
        else:
            reason = "df-exit:" + str(code)
    except (OSError, subprocess.SubprocessError, ReapRefused) as error:
        reason = "df-probe:" + reap_named(error)
    try:
        usage = shutil.disk_usage(volume)
    except OSError:
        return None
    total = usage.used + usage.free
    if total <= 0:
        return None
    return {"path": volume, "usedPercent": -(-usage.used * 100 // total), "usedBytes": None,
            "freeBytes": usage.free, "measurement": "statvfs-fallback", "measurementError": reason}


def reap_run(argv: list[str], timeout: float, env: dict | None = None, data: str | None = None):
    """Every external probe of the reaper goes through here."""
    deadline = getattr(REAP_PROBE, "cleanDeadline", None)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise ReapRefused("dry-run-budget")
    if data is None:
        return subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
    with tempfile.TemporaryFile() as handle:  # an anonymous private file as stdin: no pipe to fill, no writer thread to stall
        handle.write(data.encode("utf-8", "surrogateescape"))
        handle.seek(0)
        return subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, stdin=handle)


def reap_probe(argv: list[str], timeout: float = 60, env: dict | None = None, data: str | None = None) -> tuple[int, str]:
    name = os.path.basename(argv[0])
    try:
        done = reap_run(argv, timeout, env) if data is None else reap_run(argv, timeout, env, data)
    except subprocess.TimeoutExpired:
        raise ReapRefused(f"probe-timeout:{name}")
    except OSError:
        raise ReapRefused(f"probe-unavailable:{name}")
    return done.returncode, done.stdout


def reap_fd_walk(top: str, visit, limit: int, deadline: float | None = None, incomplete: str = "walk-incomplete",
                 too_deep: str = "walk-too-deep", soft: list | None = None, blind=None, listing=None,
                 scratch: bool = False) -> int:
    """Names-only walk below `top`, descriptor-relative end to end: the top is opened with no symlink in any component and
    every child directory with O_NOFOLLOW, then compared by device and inode with the lstat that chose it, so a directory
    swapped for a symlink between the listing and the entry is never listed. `visit(rel, name, info, level, device)` gets
    each entry's lstat (None for a protected name, which is never stat'ed) and returns True to enter a directory; it raises
    ReapRefused to refuse. More than `limit` entries, a
    passed `deadline`, a tree deeper than REAP_MAX_DEPTH, a changed identity or an unreadable directory refuse; with `soft`
    an unreadable entry is noted there and skipped instead; `blind(name)` names more entries the visit sees by name only; `listing(rel, names)` sees every
    directory's entry names (still no stat) before any of them is visited or entered, and raises to refuse. Returns the number of entries listed."""
    ceiling = getattr(REAP_PROBE, "cleanDeadline", None)
    if ceiling is not None:
        deadline = ceiling if deadline is None else min(ceiling, deadline)
    if scratch:
        reap_scratch_scope(top)  # exact configured task only, never a caller's protected_ok assertion
    top_info = os.lstat(top)
    if not stat.S_ISDIR(top_info.st_mode):
        raise ReapRefused("walk-root-not-a-directory")
    device, listed = top_info.st_dev, 0
    use_entry_stat = os.stat is _REAP_ORIG_STAT
    def walk(fd, rel, level):
        nonlocal listed
        subdirs = []
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise ReapRefused(incomplete)
            with os.scandir(fd) as entries:
                if listing is not None:
                    raw = []
                    for entry in entries:
                        if deadline is not None and time.monotonic() >= deadline:
                            raise ReapRefused(incomplete)
                        raw.append(entry)
                    listing(rel, [entry.name for entry in raw])
                    it = raw
                else:
                    it = entries
                for entry in it:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ReapRefused(incomplete)
                    listed += 1
                    if listed > limit:
                        raise ReapRefused(incomplete)
                    name = entry.name
                    sub = rel + "/" + name if rel else name
                    if (reap_protected(name) and not scratch) or (blind is not None and blind(name)):
                        visit(sub, name, None, level, device)  # named only: a protected (or blind) entry is never stat'ed, opened or entered
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False) if use_entry_stat else os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError:
                        if soft is None:
                            raise
                        soft.append(sub)
                        continue
                    if not visit(sub, name, info, level, device) or not stat.S_ISDIR(info.st_mode):
                        continue
                    if level + 1 > REAP_MAX_DEPTH:
                        raise ReapRefused(too_deep)
                    subdirs.append((name, sub, info))
        except OSError:
            if soft is None:
                raise
            soft.append(rel or ".")
            return
        for name, sub, info in subdirs:
            try:
                child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            except OSError:
                if soft is None:
                    raise
                soft.append(sub)
                continue
            try:
                opened = os.fstat(child)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ReapRefused("walk-identity-changed")
                walk(child, sub, level + 1)
            finally:
                os.close(child)
    fd = reap_open_nofollow(top) if scratch else os.open(top, REAP_ROOT_FLAGS)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (top_info.st_dev, top_info.st_ino):
            raise ReapRefused("walk-identity-changed")
        walk(fd, "", 0)
    finally:
        os.close(fd)
    return listed


def reap_git_env() -> dict:
    """The environment of every Git probe: no inherited GIT_* variable, no global or system config (so no home or XDG
    include), no optional locks, no prompts."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})
    return env


def reap_config_headers(text: str) -> None:
    """Every `[section]` header stands alone on its line (a trailing comment is fine). Git also reads several headers, or a
    header and a key, on one line (`[core] [include]`, `[core] [filter "x"]`), which a line-start check never sees."""
    for line in text.splitlines():
        body = line.lstrip()
        if not body.startswith("["):
            continue
        quoted, end = False, -1
        for index, char in enumerate(body):
            if char == '"':
                quoted = not quoted
            elif char == "]" and not quoted:
                end = index
                break
        tail = body[end + 1:].strip() if end >= 0 else None
        if tail is None or (tail and not tail.startswith(("#", ";"))):
            raise ReapRefused("git-error:unsafe-metadata:multiple-headers")


def reap_config_keys(path: str) -> list[str]:
    """The key names Git itself parses from one config file: `--no-includes` (nothing is followed), `--name-only` (no
    value), global/system config neutralised, hooks off, run from `/` so no repository config is read. Git's own parser
    decides what is a section, so the header forms a text check might miss are classified here."""
    argv = ["git", "-C", os.sep, "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "config", "--file", path,
            "--no-includes", "--null", "--name-only", "--list"]
    code, out = reap_probe(argv, reap_probe_limit(30.0), reap_git_env())
    if code != 0:
        raise ReapRefused("git-error:unsafe-metadata:config-unparsable")
    return [key for key in out.split("\0") if key]


# Git's key list for a config file depends only on the file's bytes (`--no-includes`, global and system config neutralised, run
# from `/`). One clean pass asked Git ~1,900 times about the same few hundred configs (sibling worktrees share one config, and
# every rung re-proves every repository): ~140 s of a 10-minute pass on 2026-12-02. Remember the answer per exact text, in this
# process only and bounded; any change to the file is different text and asks Git again. A refusal is never remembered.
_REAP_CONFIG_KEYS: dict[str, list[str]] = {}
_REAP_CONFIG_KEYS_MAX = 4096


def reap_config_keys_for(path: str, text: str) -> list[str]:
    """`reap_config_keys(path)`, remembered by the config's exact text (the text the gate checked, read through the same
    no-follow, size-bounded path). Git is asked again whenever the text differs."""
    digest = hashlib.blake2b(text.encode("utf-8", "surrogateescape"), digest_size=32).hexdigest()
    keys = _REAP_CONFIG_KEYS.get(digest)
    if keys is None:
        keys = reap_config_keys(path)
        if len(_REAP_CONFIG_KEYS) >= _REAP_CONFIG_KEYS_MAX:
            _REAP_CONFIG_KEYS.clear()
        _REAP_CONFIG_KEYS[digest] = keys
    return keys


def reap_config_gate(path: str, text: str) -> None:
    """Refuse a config that can read another file or run a program: any include, includeIf or filter key (case-insensitive,
    at any position, as Git parses them), any fsmonitor key, any fsck skipList key (Git opens the file it names at config
    load), a line continuation, several headers on one line."""
    if "\\" in text or "\0" in text:
        raise ReapRefused("git-error:unsafe-metadata:include-or-filter")
    for key in reap_config_keys_for(path, text):
        folded = key.casefold()
        if folded.partition(".")[0] in REAP_UNSAFE_CONFIG_SECTIONS or "fsmonitor" in folded:
            raise ReapRefused("git-error:unsafe-metadata:include-or-filter")
        if "fsck" in folded.split(".")[:-1] and folded.rpartition(".")[2] == "skiplist":
            raise ReapRefused("git-error:unsafe-metadata:fsck-skiplist")  # fsck.skipList (and receive./fetch.) makes Git read a named file at config load
    reap_config_headers(text)


def reap_config_stamp(roots: list[str]) -> list:
    """Identity and times of every config file Git reads for these roots; a difference means the gate's verdict is stale."""
    stamp = []
    for root in dict.fromkeys(roots):
        for name in ("config", "config.worktree"):
            try:
                info = os.lstat(os.path.join(root, name))
            except FileNotFoundError:
                stamp.append(None)
                continue
            stamp.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return stamp


def reap_path_has_symlink(path: str) -> bool:
    """Whether any existing component of an absolute path is a symlink (lstat, never followed). A missing component
    ends the scan: the caller's nofollow gate still names the absent path itself."""
    current = "/"
    for part in Path(os.path.abspath(path)).parts[1:]:
        current = os.path.join(current, part)
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return True
        except OSError:
            return False
    return False


def reap_offload_hop(path: str) -> str | None:
    """Resolve a path crossing one verified, uid-owned TrimReaper offload symlink anywhere under `reap_home()` to its exact
    mirror path under `reap_overflow_home()`. Any unverified, foreign-owned, or chained symlink returns None so the caller
    refuses it as `git-error:unsafe-metadata:symlink`."""
    try:
        overflow = reap_overflow_home()
        home = reap_canon(reap_home())
        if not overflow:
            return None
        absolute = os.path.abspath(path)
        if not (absolute == home or absolute.startswith(home + os.sep)):
            return None
        current = "/"
        for part in Path(absolute).parts[1:]:
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode):
                if info.st_uid != os.getuid():
                    return None
                mirror = reap_offloaded_mirror(current)
                if not mirror or os.readlink(current) != mirror:
                    return None
                mapped = mirror if absolute == current else os.path.join(mirror, os.path.relpath(absolute, current))
                return None if reap_path_has_symlink(mapped) else mapped
        return None
    except (OSError, ValueError, HostError):
        return None


def reap_offloaded_gitdir(repo: str, pointer: str) -> str | None:
    """The canonical overflow path for a linked-worktree gitdir pointer that crosses this engine's own verified
    offload link, else None. A worktree's metadata may sit inside a folder TrimReaper moved while its `.git` file
    still names the home path. Only the exact, one-hop home link this engine proves can map it; the link's own owner
    must be ours because an overflow mounted with ignored ownership reports every file as ours. Every other symlink
    stays for safe_path to refuse."""
    if not reap_path_has_symlink(pointer):
        return None
    hop = reap_offload_hop(pointer)
    if hop:
        return hop
    try:
        overflow = reap_overflow_home()
        home = reap_canon(reap_home())
        scratch = reap_canon(reap_agent_scratch_root())
        if not overflow or scratch == home or not reap_inside(scratch, home):
            return None
        mirror_scratch = os.path.join(overflow, os.path.relpath(scratch, home))
        absolute = os.path.abspath(pointer)
        repo = os.path.abspath(repo)
        if repo == mirror_scratch or not reap_inside(repo, mirror_scratch):
            return None
        parts = Path(os.path.relpath(repo, mirror_scratch)).parts
        for depth in range(len(parts), 0, -1):
            mirror = os.path.join(mirror_scratch, *parts[:depth])
            link = os.path.join(scratch, *parts[:depth])
            try:
                if os.readlink(link) != mirror or reap_offloaded_mirror(link) != mirror:
                    continue
                if os.lstat(link).st_uid != os.getuid():
                    continue
            except OSError:
                continue
            if absolute == link or absolute.startswith(link + os.sep):
                return os.path.join(mirror, os.path.relpath(absolute, link))
        return None
    except (OSError, ValueError, HostError):
        return None


def reap_git_metadata_gate(repo: str, allow_alternates: bool = False) -> dict:
    """Fence Git's metadata as well as its index: no protected paths, symlink metadata, include configs or executable
    clean filters. Linked worktree pointers are bounded, nofollow reads of safe metadata only; a pointer crossing a
    verified TrimReaper offload link is bound to that exact mirror first, never to an arbitrary symlink. No native
    exemption. The git entry, resolved gitdir and common metadata must belong to our uid: explicit --git-dir bypasses Git's ownership
    check. The metadata tree is walked descriptor-relative; the config files are classified by Git's own parser. Returns the roots and
    the config stamp the verdict holds for. `allow_alternates` (the archive only, which reads objects and never proves a
    removal from them) admits an objects/info/alternates whose every line names a real `objects` directory outside protected state."""
    def safe_path(path):
        absolute = os.path.abspath(path)
        if any(reap_protected(p) for p in Path(absolute).parts):
            raise ReapRefused("git-error:unsafe-metadata:protected-path")
        current = "/"
        for part in Path(absolute).parts[1:]:
            current = os.path.join(current, part)
            if stat.S_ISLNK(os.lstat(current).st_mode):
                raise ReapRefused("git-error:unsafe-metadata:symlink")
        return absolute
    def owned_path(path):
        absolute = safe_path(path)
        if os.lstat(absolute).st_uid != os.getuid():
            raise ReapRefused("git-error:unsafe-metadata:foreign-owner")
        return absolute
    def read_small(path):
        fd = os.open(safe_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ReapRefused("git-error:unsafe-metadata:not-file")
            data = os.read(fd, 65537)
            if len(data) > 65536:
                raise ReapRefused("git-error:unsafe-metadata:oversized")
            return data.decode("utf-8", "strict")
        finally:
            os.close(fd)
    def visit(rel, name, info, level, device):
        if reap_protected(name):
            raise ReapRefused("git-error:unsafe-metadata:protected-name")
        if stat.S_ISLNK(info.st_mode) or info.st_dev != device:
            raise ReapRefused("git-error:unsafe-metadata:link-or-device")
        folded = reap_fold(rel)
        if folded == "objects/info/alternates":
            if not allow_alternates:
                raise ReapRefused("git-error:unsafe-metadata:object-alternates")
            alternates.append(os.path.join(current_root[0], rel))
        if folded == "info/grafts":  # a legacy graft file re-parents commits, so rev-list and fsck would not see the history it hides
            raise ReapRefused("git-error:unsafe-metadata:grafts")
        return True
    repo = os.path.abspath(repo)
    dot_git = os.path.join(repo, ".git")
    dot_git = reap_offload_hop(dot_git) or dot_git
    entry = owned_path(dot_git)
    if stat.S_ISREG(os.lstat(entry).st_mode):
        pointer = read_small(entry).strip()
        if not pointer.startswith("gitdir: ") or "\n" in pointer:
            raise ReapRefused("git-error:unsafe-metadata:gitdir-pointer")
        gitdir_pointer = os.path.abspath(os.path.join(repo, pointer[8:]))
        gitdir_pointer = reap_offloaded_gitdir(repo, gitdir_pointer) or gitdir_pointer
        entry = owned_path(gitdir_pointer)
    roots = [entry]
    common = os.path.join(entry, "commondir")
    if os.path.lexists(common):
        pointer = read_small(owned_path(common)).strip()
        if not pointer or "\n" in pointer:
            raise ReapRefused("git-error:unsafe-metadata:commondir-pointer")
        common_target = os.path.abspath(os.path.join(entry, pointer))
        common_target = reap_offload_hop(common_target) or common_target
        roots.append(owned_path(common_target))
    roots = list(dict.fromkeys(roots))
    listed, deadline, alternates, current_root = 0, time.monotonic() + 120, [], [None]
    for root in roots:
        current_root[0] = root
        listed += reap_fd_walk(root, visit, REAP_WALK_ENTRIES - listed, deadline, "git-error:metadata-scan-incomplete", "git-error:metadata-depth-limit")
    for path in alternates:  # one line per borrowed object store; every one must be a real objects directory, never protected
        objects = os.path.dirname(os.path.dirname(path))
        for line in read_small(path).splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            target = os.path.normpath(line if os.path.isabs(line) else os.path.join(objects, line))
            if os.path.basename(target) != "objects" or not os.path.isdir(target) or reap_canon(target) != target:
                raise ReapRefused("git-error:unsafe-metadata:object-alternates-target")
            safe_path(target)
    stamp = reap_config_stamp(roots)  # taken before the files are read: a later change is a different stamp
    for root in roots:
        for name in ("config", "config.worktree"):
            path = os.path.join(root, name)
            if os.path.lexists(path):
                reap_config_gate(safe_path(path), read_small(path))
    return {"roots": roots, "stamp": stamp}


_REAP_GIT = threading.local()


def reap_git_gate(repo: str, allow_alternates: bool = False) -> dict:
    try:
        return reap_git_metadata_gate(repo, allow_alternates)
    except (OSError, UnicodeError) as error:
        raise ReapRefused("git-error:metadata-unavailable:" + reap_named(error))


@contextmanager
def reap_git_session(repo: str, allow_alternates: bool = False):
    """One metadata gate for all the probes of one proof, and one more when the proof is over. Inside, each probe only
    compares the config files' stamp with the gated one (cheap, and a config rewritten in between refuses), so a clean walk
    over thousands of directories is not thousands of metadata walks. Re-entrant per repository."""
    repo = os.path.abspath(repo)
    held = _REAP_GIT.__dict__.setdefault("held", {})
    if repo in held:
        yield
        return
    held[repo] = reap_git_gate(repo, allow_alternates)
    try:
        yield
    finally:
        held.pop(repo, None)
    reap_git_gate(repo, allow_alternates)


def reap_probe_limit(limit: float) -> float:
    """A git probe's timeout: inside an audit it never outlives the audit's hard ceiling and none starts after it (a timeout refuses, as any
    git failure does)."""
    ceiling = getattr(REAP_PROBE, "ceiling", None)
    if ceiling is None:
        return limit
    limit = min(limit, ceiling - time.monotonic())
    if limit <= 0:
        raise ReapRefused("audit-budget-exhausted")
    return limit


def reap_git(repo: str, *args: str) -> tuple[int, str]:
    return reap_git_input(repo, None, *args)


def reap_git_input(repo: str, data: str | None, *args: str) -> tuple[int, str]:
    """Run one Git probe. Outside a proof session the metadata is gated first; inside one the gated config is re-checked
    before the probe AND after it. That detects, and refuses on, a config rewritten before or during the probe; it cannot stop
    Git from having read a config rewritten inside that window, so it is not an immutability guarantee (see docs/SAFETY.md)."""
    repo = os.path.abspath(repo)
    held = _REAP_GIT.__dict__.setdefault("held", {}).get(repo)
    if held is None:
        gated = reap_git_gate(repo)
    else:
        gated = held
        try:
            if reap_config_stamp(held["roots"]) != held["stamp"]:
                raise ReapRefused("git-error:unsafe-metadata:config-changed")
        except (OSError, UnicodeError) as error:
            raise ReapRefused("git-error:metadata-unavailable:" + reap_named(error))
    # Bind the exact gated metadata, resolving linked-worktree and submodule gitfiles
    # in the gate, never falling back to discovery of an enclosing repository.
    argv = ["git", "--git-dir=" + gated["roots"][0], "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false",
            "-c", "core.excludesFile=" + os.devnull, "-c", "core.attributesFile=" + os.devnull, "-c", "core.worktree=" + repo, "-C", repo, *args]
    limit = reap_probe_limit(120.0)
    outcome = reap_probe(argv, limit, reap_git_env()) if data is None else reap_probe(argv, limit, reap_git_env(), data)
    if held is not None:  # fail closed per probe: a config rewritten while Git ran (a rewrite always moves ctime) discards this answer
        try:
            if reap_config_stamp(held["roots"]) != held["stamp"]:
                raise ReapRefused("git-error:unsafe-metadata:config-changed")
        except (OSError, UnicodeError) as error:
            raise ReapRefused("git-error:metadata-unavailable:" + reap_named(error))
    return outcome


def reap_safe_name(name: str) -> bool:
    """A name that may be handed to Git on stdin: printable, no newline or control character, valid text, and not a
    pathspec magic prefix (`:(...)`)."""
    return bool(name) and name.isprintable() and not name.startswith(":")


def reap_git_ignored(repo: str, names: list[str]) -> set:
    """Which of these repo-relative names Git ignores, from ONE `check-ignore --stdin -z`. Only safe names are asked; an
    unsafe name is never reported ignored, so the caller keeps the repository."""
    asked = [name for name in names if reap_safe_name(name)]
    if not asked:
        return set()
    code, out = reap_git_input(repo, "\0".join(asked) + "\0", "check-ignore", "-z", "--stdin")
    if code not in (0, 1):
        raise ReapRefused(f"git-error:check-ignore:{code}")
    return {name for name in out.split("\0") if name}


def reap_git_clean_closed(repo: str, protected_ok: bool = False) -> tuple[int, str]:
    with reap_git_session(repo):
        return reap_git_clean_walk(repo, protected_ok)


def reap_git_clean_walk(repo: str, protected_ok: bool = False) -> tuple[int, str]:
    """Close Git's traversal surface before status: index-only inventory, no protected/submodule index entries, no
    assume-unchanged / skip-worktree / fsmonitor-valid / unmerged index flag (they hide edits from status) and no
    symlink directory ancestors, then tracked-only status. Untracked proof is our bounded nofollow names walk;
    check-ignore receives ONLY safe names, once per directory (`--stdin -z`), and only for names that could be untracked:
    a tracked file and a directory holding tracked files are never asked. Git never enumerates a working tree or a
    protected subtree."""
    code, index = reap_git(repo, "ls-files", "-v", "-f", "--stage", "-z")
    if code:
        raise ReapRefused(f"git-error:index:{code}")
    tracked, tracked_dirs, checked_ancestors = set(), set(), {}
    for record in index.split("\0"):
        if not record:
            continue
        meta, sep, rel = record.partition("\t")
        if not meta.startswith("H "):  # lowercase = assume-unchanged / fsmonitor-valid, S = skip-worktree, M = unmerged: status would not see an edit
            raise ReapRefused("git-unsafe-index:index-flag")
        meta = meta[2:]
        if not sep or not rel or rel.startswith("/"):
            raise ReapRefused("git-unsafe-index:invalid-path")
        parts = rel.split("/")
        if "" in parts or ".." in parts:
            raise ReapRefused("git-unsafe-index:invalid-path")
        if any(reap_protected(part) for part in parts) and not reap_env_template(rel) and not protected_ok:
            raise ReapRefused("git-unsafe-index:protected-path")
        if meta.startswith("160000 "):
            raise ReapRefused("git-unsafe-index:submodule")
        if len(parts) > 1:
            current = repo
            rel_prefix = ""
            for part in parts[:-1]:
                rel_prefix = rel_prefix + "/" + part if rel_prefix else part
                tracked_dirs.add(rel_prefix)
                current = current + "/" + part
                cached = checked_ancestors.get(current)
                if cached is True:
                    continue
                if cached is False:
                    break
                try:
                    info = os.lstat(current)
                except FileNotFoundError:
                    checked_ancestors[current] = False
                    break  # tracked-only status reports the missing file
                if not stat.S_ISDIR(info.st_mode):
                    if stat.S_ISLNK(info.st_mode) and info.st_uid == os.getuid() and reap_offloaded_mirror(current):
                        checked_ancestors[current] = False
                        break  # verified TrimReaper offload symlink; tracked-only git status still reports any real changes
                    raise ReapRefused("git-unsafe-index:non-directory-ancestor")
                checked_ancestors[current] = True
        tracked.add(rel)
    code, out = reap_git(repo, "status", "--porcelain=v1", "--untracked-files=no", "--ignore-submodules=all")
    if code or out.strip():
        return code, out
    device, listed = os.lstat(repo).st_dev, 0
    deadline = time.monotonic() + 120
    def walk(fd, rel, level):
        nonlocal listed
        enter, asked = [], []
        with os.scandir(fd) as entries:
            for entry in entries:
                listed += 1
                if listed > REAP_WALK_ENTRIES or ((listed & 63) == 0 and time.monotonic() > deadline):
                    raise ReapRefused("git-untracked-scan-incomplete")
                name = entry.name
                if reap_protected(name):
                    continue
                if reap_is_git(name):
                    if rel:
                        return True
                    continue
                sub = rel + "/" + name if rel else name
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise ReapRefused("git-untracked-crosses-device")
                is_dir = stat.S_ISDIR(info.st_mode)
                if not is_dir and sub in tracked:
                    continue
                if is_dir and sub in tracked_dirs:
                    enter.append((name, sub, info))
                else:
                    asked.append((name, sub, info))
        ignored = reap_git_ignored(repo, [sub for _, sub, _ in asked]) if asked else set()
        for name, sub, info in asked:
            if sub in ignored or (name == ".astro" and stat.S_ISDIR(info.st_mode) and sub not in tracked_dirs) \
                    or (sub == ".steak-pi" and stat.S_ISDIR(info.st_mode) and sub not in tracked_dirs):
                continue  # Astro metadata and root .steak-pi agent state are not source even without a per-repo ignore rule.
            if not stat.S_ISDIR(info.st_mode):
                return True
            enter.append((name, sub, info))
        for name, sub, info in enter:
            if level + 1 > REAP_MAX_DEPTH:
                raise ReapRefused("git-untracked-depth-limit")
            child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            try:
                opened = os.fstat(child)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ReapRefused("git-untracked-identity-changed")
                if walk(child, sub, level + 1):
                    return True
            finally:
                os.close(child)
        return False
    fd = os.open(repo, REAP_ROOT_FLAGS)
    try:
        dirty = walk(fd, "", 0)
    finally:
        os.close(fd)
    return 0, "?? safe-untracked-path" if dirty else ""


def reap_git_repo_proof(root: str, needs: tuple) -> list[str]:
    if not os.path.lexists(os.path.join(root, ".git")):
        raise ReapRefused("git-error:no-git-entry")
    with reap_git_session(root):
        return reap_git_repo_checks(root, needs)


def reap_git_repo_checks(root: str, needs: tuple) -> list[str]:
    """Repository-level proofs, by exit code: a git entry exists, it is a git toplevel with its git dir present and HEAD
    resolved, and (as the class needs) its work tree is clean with no stash and HEAD is contained in a remote-tracking
    ref. Any git error, including a broken worktree, a missing git dir or an unresolved HEAD, preserves the item.
    `pushed` proves HEAD only (enough when the clone itself stays); `all-refs` is the whole-repository proof."""
    if not os.path.lexists(os.path.join(root, ".git")):
        raise ReapRefused("git-error:no-git-entry")
    code, out = reap_git(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir", "--verify", "HEAD^{commit}")
    lines = out.splitlines()
    if code == 0 and len(lines) == 4:
        if reap_canon(lines[0].strip()) != reap_canon(root):
            raise ReapRefused("git-error:not-a-git-toplevel")
        dirs = [lines[1], lines[2]]
        if not all(os.path.isdir(d) for d in dirs):
            raise ReapRefused("git-error:git-dir-missing")
    else:
        code, top = reap_git(root, "rev-parse", "--show-toplevel")
        if code != 0 or reap_canon(top.strip()) != reap_canon(root):
            raise ReapRefused("git-error:not-a-git-toplevel")
        code, out = reap_git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
        dirs = out.splitlines()
        if code != 0 or len(dirs) != 2 or not all(os.path.isdir(d) for d in dirs):
            raise ReapRefused("git-error:git-dir-missing")
        code, _ = reap_git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        if code != 0:
            raise ReapRefused("git-error:head-unresolved")
    passed = ["git-toplevel", "git-head"]
    if "clean" in needs:
        code, out = reap_git_clean_closed(root, "protected-ok" in needs)
        if code != 0:
            raise ReapRefused(f"git-error:status:{code}")
        if out.strip():
            raise ReapRefused("dirty:" + ",".join(sorted({line[:2].strip() or "?" for line in out.splitlines()})))
        if "output-stash-ok" not in needs:
            code, _ = reap_git(root, "rev-parse", "--verify", "-q", "refs/stash")
            if code == 0:
                raise ReapRefused("stash-present")
            if code != 1:
                raise ReapRefused(f"git-error:stash:{code}")
        passed.append("git-clean")
    if "pushed" in needs:
        code, out = reap_git(root, "rev-list", "--count", "HEAD", "--not", "--remotes")
        if code != 0 or not out.strip().isdigit():
            raise ReapRefused(f"git-error:rev-list:{code}")
        if int(out) > 0:
            raise ReapRefused(f"unpushed:{int(out)}")
        passed.append("git-pushed")
    if "all-refs" in needs:
        passed.extend(reap_git_whole_repo_checks(root, dirs))
    if "clone-root" in needs:
        if reap_canon(dirs[0]) == reap_canon(dirs[1]):
            passed.extend(reap_git_whole_repo_checks(root, dirs))
        else:
            passed.extend(reap_git_worktree_checks(root))
        passed.extend(reap_git_ignored_known(root, "protected-ok" in needs))
    return passed


def reap_git_worktree_checks(root: str) -> list[str]:
    """A linked worktree takes its own HEAD reflog with it: every commit that reflog names must be on a remote. Branches,
    tags and the stash live in the main repository and stay."""
    code, out = reap_git(root, "reflog", "show", "--format=%H", "HEAD", "--")
    if code != 0:
        raise ReapRefused(f"git-error:worktree-reflog:{code}")
    commits = sorted({line.strip() for line in out.splitlines() if re.fullmatch(r"[0-9a-f]{40,64}", line.strip())})
    if commits:
        code, out = reap_git_input(root, "\n".join(commits) + "\n", "rev-list", "--count", "--stdin", "--not", "--remotes")
        if code != 0 or not out.strip().isdigit():
            raise ReapRefused(f"git-error:worktree-reflog-rev-list:{code}")
        if int(out) > 0:
            raise ReapRefused(f"unpushed:{int(out)}:worktree-reflog")
    return ["git-worktree-reflog-pushed"]


def reap_git_ignored_known(root: str, protected_ok: bool = False) -> list[str]:
    """Every ignored entry is known build or tool output (CLONE_IGNORED_OK). Runs after the protected scan proved the tree
    holds no protected name, so letting git list ignored paths cannot enter protected state."""
    code, out = reap_git(root, "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=normal", "--ignore-submodules=all")
    if code != 0:
        raise ReapRefused(f"git-error:status-ignored:{code}")
    for record in out.split("\0"):
        if not record.startswith("!! "):
            continue
        parts = [part for part in record[3:].split("/") if part]
        if protected_ok and any(reap_protected(part) for part in parts):
            continue  # a secret copy or local state that goes with the clone (cloneProtectedCopies=remove)
        if not any(part in CLONE_IGNORED_OK for part in parts) and not (parts and parts[-1].endswith(CLONE_IGNORED_SUFFIXES)):
            raise ReapRefused("ignored-unknown:" + "/".join(parts)[:80])
    return ["git-ignored-only-build-output"]


def reap_git_whole_repo_checks(root: str, dirs: list[str]) -> list[str]:
    """Extra proofs when the WHOLE repository goes (a nested repository of a `job-cache-subdir`, `.git` included), so HEAD
    alone proves nothing: every local branch must be contained in a remote-tracking ref (HEAD and `refs/heads/*`, counted
    together), no other ref may exist, and no linked worktree may depend on this repository. Offline Git cannot prove a tag
    was pushed (a fetched tag and a local-only one look alike, and an annotated tag object carries its own message that a
    pushed commit does not), and a commit reachable from a remote branch says nothing about it, so ANY tag, and any ref
    that is not a local branch or a remote-tracking ref (notes, replace, stash, ...), keeps the repository. A repository
    that is a linked worktree, or has linked worktrees, is kept whole: removing it would break or strand the other side.
    Reflog-only commits and unreachable objects are local work too: they must be proved remote-reachable or the whole repository stays."""
    if reap_canon(dirs[0]) != reap_canon(dirs[1]):
        raise ReapRefused("linked-worktree")
    try:
        linked = [name for name in os.listdir(os.path.join(dirs[1], "worktrees"))]
    except FileNotFoundError:
        linked = []
    except OSError:
        raise ReapRefused("git-error:worktrees-unreadable")
    if linked:
        raise ReapRefused(f"linked-worktrees:{len(linked)}")
    code, out = reap_git(root, "for-each-ref", "--format=%(refname)")
    if code != 0:
        raise ReapRefused(f"git-error:for-each-ref:{code}")
    refs = out.splitlines()
    tags = [ref for ref in refs if ref.startswith("refs/tags/")]
    others = [ref for ref in refs if not ref.startswith(("refs/heads/", "refs/remotes/", "refs/tags/"))]
    if tags:
        raise ReapRefused(f"unproved-tags:{len(tags)}")
    if others:
        raise ReapRefused(f"unproved-refs:{len(others)}")
    code, out = reap_git(root, "rev-list", "--count", "HEAD", "--branches", "--reflog", "--not", "--remotes")
    if code != 0 or not out.strip().isdigit():
        raise ReapRefused(f"git-error:rev-list:{code}")
    if int(out) > 0:
        raise ReapRefused(f"unpushed:{int(out)}:local-refs-and-reflogs")
    code, out = reap_git(root, "fsck", "--connectivity-only", "--unreachable", "--no-reflogs", "--no-progress")
    if code != 0:
        raise ReapRefused(f"git-error:object-reachability:{code}")
    if out.strip():
        raise ReapRefused("unproved-git-objects")
    return ["git-all-branches-and-reflogs-pushed", "git-no-tags-or-extra-refs", "git-no-linked-worktrees", "git-no-unproved-objects"]


def reap_git_proof(root: str, path: str, needs: tuple, cache: dict | None = None) -> list[str]:
    if not os.path.lexists(os.path.join(root, ".git")):
        raise ReapRefused("git-error:no-git-entry")
    with reap_git_session(root):
        return reap_git_item_checks(root, path, needs, cache)


def reap_git_item_checks(root: str, path: str, needs: tuple, cache: dict | None = None) -> list[str]:
    """All git proofs one class needs for one item. `cache` (audits only) shares the per-repository verdict."""
    key = (root, tuple(n for n in needs if n not in ("ignored", "untracked")))
    if cache is not None and key in cache:
        if isinstance(cache[key], str):
            raise ReapRefused(cache[key])
        passed = list(cache[key])
    else:
        try:
            passed = reap_git_repo_proof(root, needs)
        except ReapRefused as refusal:
            if cache is not None:
                cache[key] = str(refusal)
            raise
        if cache is not None:
            cache[key] = list(passed)
    current = os.path.dirname(path)
    while current != root and reap_inside(current, root):
        if os.path.lexists(os.path.join(current, ".git")):
            raise ReapRefused("nested-git-boundary")
        current = os.path.dirname(current)
    rel = os.path.relpath(path, root)
    if "ignored" in needs:
        code, _ = reap_git(root, "check-ignore", "-q", "--", rel)
        known_astro = os.path.basename(path) == ".astro" and "untracked" in needs \
            and os.path.isdir(path) and not os.path.islink(path) and reap_astro_cache(path)
        if code == 1 and not known_astro:
            raise ReapRefused("not-git-ignored")
        if code not in (0, 1):
            raise ReapRefused(f"git-error:check-ignore:{code}")
        passed.append("known-regenerable-astro" if code == 1 else "git-ignored")
        if code == 0 and os.path.basename(path) in REAP_REGENERABLE:   # a folder INSIDE derived output (target/debug) is ignored through its parent by design
            # The dir's OWN path must be what Git ignores: a derived name inside an ignored tree (a vendored runtime's lib/node_modules, a
            # .vendor copy) passes `check-ignore` only because an ancestor is ignored, and is not build output. Any ignored ancestor
            # between the dir and the repository root refuses it; a name that cannot be asked about safely refuses too.
            parts = Path(rel).parts[:-1]
            ancestors = ["/".join(parts[:level]) for level in range(1, len(parts) + 1)]
            if ancestors:
                if not all(reap_safe_name(name) for name in ancestors):
                    raise ReapRefused("git-error:unsafe-ancestor-name")
                if reap_git_ignored(root, ancestors):
                    raise ReapRefused("ignored-ancestor")
            passed.append("git-no-ignored-ancestor")
    if "untracked" in needs:
        # Case-folded and literal: a case-insensitive filesystem shows the index entry `Node_Modules/x` as `node_modules/x`,
        # and a case-sensitive pathspec would call that folder untracked and remove the tracked work living in it.
        code, out = reap_git(root, "ls-files", "-z", "--", ":(icase,literal)" + rel)
        if code != 0:
            raise ReapRefused(f"git-error:ls-files:{code}")
        if out:
            raise ReapRefused("tracked-files")
        passed.append("git-untracked")
    return passed


def reap_astro_cache(path: str) -> bool:
    """True when Astro's own generated cache files are in the folder: an unignored `.astro` is output only when Astro wrote it.
    A folder of the same name holding anything else is untracked user work and keeps the full proofs."""
    try:
        names = set(os.listdir(path))
    except OSError:
        return False
    return any(name in names for name in REAP_ASTRO_FILES)



def reap_linked_worktree(root: str) -> bool:
    """True for a `git worktree add` checkout: its git dir differs from the common dir. A main checkout never is."""
    code, out = reap_git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    lines = out.split()
    return code == 0 and len(lines) == 2 and reap_canon(lines[0]) != reap_canon(lines[1])


def reap_private_alias(name: str) -> str:
    return "/private" + name if name.startswith(("/var/", "/tmp/", "/etc/")) else name


REAP_LSOF_CONTROL = {"b": b"\b", "f": b"\f", "n": b"\n", "r": b"\r", "t": b"\t", "\\": b"\\"}
REAP_LSOF_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|([bfnrt\\]))")
REAP_LSOF_READINGS = 64


def reap_lsof_names(value: str) -> list[str]:
    """Every path one `n` field of lsof can stand for. lsof prints a byte it calls non-printable as `\\b \\f \\n \\r \\t`, `\\xNN` or
    `^X`, and a backslash as `\\\\`, but a caret of the name itself as it is: `^A` is either the control character or those two
    characters, so both are returned and a folder either one lies in is in use. The text as printed is returned too, for an lsof that
    does not escape a backslash. A name with more readings than REAP_LSOF_READINGS refuses the probe, never the match."""
    if "\\" not in value and "^" not in value:
        return [value]
    found, todo = {value: None}, [(0, b"")]
    while todo:
        at, done = todo.pop()
        while at < len(value):
            char = value[at]
            escape = REAP_LSOF_ESCAPE.match(value, at) if char == "\\" else None
            if escape:
                done += bytes([int(escape[1], 16)]) if escape[1] else REAP_LSOF_CONTROL[escape[2]]
                at = escape.end()
                continue
            if char == "^" and value[at + 1:at + 2] and "?" <= value[at + 1] <= "_" and value[at + 1] != "@":  # no path holds a NUL
                todo.append((at + 2, done + bytes([ord(value[at + 1]) ^ 0x40])))
                if len(todo) + len(found) > REAP_LSOF_READINGS:
                    raise ReapRefused("probe-failed:lsof-name-undecodable")
            done += char.encode("utf-8", "surrogateescape")
            at += 1
        if b"\0" not in done:
            found[os.fsdecode(done)] = None
    return list(found)


REAP_PS_BYTE = re.compile(r"\\([0-3][0-7]{2})|(M-?)?\^([?-_])|M-([!-~])")
# Where a path can start: at a line's start, after a space or quote, after punctuation no folder name is expected to end with (`>/x`, `(/x`,
# `,/x`, a backquote), after `file://`, glued to an option (`-I/x`, `--dir/x`), and after an escaped line break or space.
REAP_PS_BEFORE = r"""(?:^|(?<=[\s!"&'(,:;<=>@\[`{|])|(?<=://)|(?:^|(?<=[\s!"&'(,:;<=>`{|]))-[\w.+-]*|(?<=\\01[1-5])|(?<=\\[02]40)|(?<=\^[i-m]))"""
# Where its name can end: `/`, a space, a quote (also `\"`), or punctuation a longer name is not expected to go on with.
REAP_PS_AFTER = r"""(?=$|[/\s!"$&'),*:;<=>?\[\]`{|}]|\\["'`]|\\01[1-5]|\\[02]40|\^[i-m])"""


def reap_ps_text(text: str) -> str:
    """A `ps` command line with its escapes undone (`\\012`, `^A`, `M-C`, `M^@`): control characters, and bytes above ASCII only where they
    form a valid UTF-8 character. Everything else stays as printed: the `M-1` of `LLVM-18` is text. An escape cannot be told from the
    same characters typed literally, so the caller looks at the line as printed too."""
    def byte(match) -> int:
        octal, meta, control, high = match.groups()
        return int(octal, 8) if octal else (ord(control) ^ 0x40) | (0x80 if meta else 0) if control else ord(high) | 0x80
    out, at = [], 0
    while match := REAP_PS_BYTE.search(text, at):
        out.append(text[at:match.start()])
        at, first, data, end = match.start(), byte(match), b"", match.start()
        kept = text[at:match.end()] if match[3] else text[at]   # `M^A` stays whole; after another one the next escape may start inside it
        char = chr(first) if 0 < first < 0x80 else None
        if char:
            end = match.end()
        while not char and len(data) < 4 and (match := REAP_PS_BYTE.match(text, end)):
            data, end = data + bytes([byte(match)]), match.end()
            try:
                char = data.decode("utf-8") if data[0] >= 0x80 else None
            except UnicodeDecodeError:
                pass
        out.append(char or kept)
        at = end if char else at + len(kept)
    return "".join(out) + text[at:]


def reap_ps_pattern(path: str) -> str:
    """A regular expression for every way `ps` can print `path`, to be searched in a folded command line. A printable ASCII character is
    itself, so the `M-1` of a name is never taken for an escape. Any other one is itself, its UTF-8 bytes escaped (C locale), its code
    point escaped byte by byte (macOS in a UTF-8 locale, for a character it calls non-printable: a zero-width joiner, a new emoji) or
    a stand-in (`?`, U+FFFD)."""
    def escaped(data: bytes) -> str:
        out = ""
        for value in data:
            low, meta = value & 0x7F, value > 0x7F
            shown = re.escape(chr(low ^ 0x40).lower() if low < 0x20 or low == 0x7F else chr(low).lower())
            plain = (r"m-?\^" if meta else r"\^") + shown if low < 0x20 or low == 0x7F else ("m-" if meta else "-?") + shown
            out += rf"(?:\\{value:03o}|{plain})"
        return out
    def spelled(char: str) -> str:
        if " " <= char <= "~":
            return re.escape(char.lower())
        forms = [re.escape(reap_fold(char)), re.escape(char), "\ufffd{1,4}", r"\?{1,4}"]
        for other in dict.fromkeys(unicodedata.normalize(form, case) for case in (char, char.lower(), char.upper()) for form in ("NFC", "NFD")):
            forms.append(escaped(other.encode("utf-8", "surrogateescape")))
            if not any(0xDC80 <= ord(c) <= 0xDCFF for c in other):
                forms.append("".join(escaped(ord(c).to_bytes((ord(c).bit_length() + 7) // 8, "big")) for c in other))
        return "(?:" + "|".join(dict.fromkeys(forms)) + ")"
    return "|".join(dict.fromkeys("".join(map(spelled, name)) for name in (reap_fold(path), path)))


def reap_ps_plain(path: str) -> str:
    """The part of `path` that every spelling of it in a folded command line starts with: up to its last folder of printable ASCII."""
    odd = next((at for at, char in enumerate(path) if not " " <= char <= "~"), None)
    return (path if odd is None else path[:path.rfind("/", 0, odd) + 1]).lower()


def reap_ps_names(path: str, text: str) -> bool:
    """Whether a folded command line holds `path` anywhere, in any way `ps` can print it."""
    plain = reap_ps_plain(path)
    return plain in text and (len(plain) == len(path) or re.search(reap_ps_pattern(path), text) is not None)


def reap_process_table() -> dict:
    """Every open file (cwd included) and every command line, as of now. Names and pids only. The command lines leave out
    this process and its actual ancestors from the same `ps` snapshot (the wrapper that named a path to invoke the reaper);
    cwd and open handles are never skipped except this process's own."""
    ps_box: list = [None, None]
    # A UTF-8 character type, whatever this process has (none under launchd): names come as they are, not as escaped bytes.
    ps_env = {**{k: v for k, v in os.environ.items() if k != "LC_ALL"}, "LC_CTYPE": "UTF-8" if os.uname().sysname == "Darwin" else "C.UTF-8"}
    ceiling = getattr(REAP_PROBE, "cleanDeadline", None)
    def run_ps():
        REAP_PROBE.cleanDeadline = ceiling
        try:
            ps_box[0] = reap_probe(["ps", "-ww", "-axo", "pid=,ppid=,command="], 30, ps_env)
        except BaseException as exc:
            ps_box[1] = exc
    ps_thread = threading.Thread(target=run_ps, daemon=True)
    ps_thread.start()
    try:
        # The C locale: every byte outside ASCII comes escaped, whatever locale this process has, and reap_lsof_names undoes it.
        code, out = reap_probe(["lsof", "-n", "-P", "-Fpcfn"], 60, {**os.environ, "LC_ALL": "C"})
    finally:
        ps_thread.join()
    if code not in (0, 1) or not out.strip():
        raise ReapRefused(f"probe-failed:lsof-scan:{code}")  # an empty listing means lsof is broken, never "nothing open"
    files, pid, command, fd = [], "", "", ""
    my_pid = str(os.getpid())
    for line in out.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            pid, command, fd = value, "", ""
        elif tag == "c":
            command = value
        elif tag == "f":
            fd = value
        elif tag == "n" and value.startswith("/") and pid != my_pid:  # never count this CLI's own scans
            files.extend((pid, command, fd, reap_canon(name) if fd == "cwd" else name) for name in reap_lsof_names(value))
    if ps_box[1] is not None:
        raise ps_box[1]
    code, out = ps_box[0]
    if code != 0 or not out.strip():
        raise ReapRefused(f"probe-failed:ps:{code}")
    table = {}
    for line in out.split("\n"):  # not splitlines: a name may hold U+2028, which ps prints as it is
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = (int(fields[1]), fields[2] if len(fields) > 2 else "")  # a space at the end belongs to the name
    me = os.getpid()
    if me not in table:
        raise ReapRefused("probe-failed:ps:self-missing")
    ancestors, current = set(), me
    while current in table and current not in ancestors:
        ancestors.add(current)
        current = table[current][0]
    commands = [(str(number), spelled) for number, (_, text) in sorted(table.items()) if number not in ancestors
                for spelled in dict.fromkeys((text, reap_ps_text(text)))]
    return {
        "files": files,
        "commands": commands,
        "filesFolded": [(p, c, f, reap_fold(reap_private_alias(n))) for p, c, f, n in files],
        "commandsFolded": [(p, t, reap_fold(t)) for p, t in commands],
    }


_REAP_PROCESS_TABLE_ORIG = reap_process_table


def _reap_ctx_table(ctx: dict) -> dict | None:
    """Resolve an async process-table future on `ctx` once, thread-safely."""
    wait = ctx.get("_table_wait")
    if wait is not None:
        return wait()
    return ctx.get("table")


def reap_holders(path: str, root: str, table: dict | None = None) -> None:
    """Preserve the item while any process has its cwd or an open handle inside the clone/scope, or names it in a
    command line. `lsof +D` is never used. With no table this runs fresh probes (the deletion path); an audit passes
    one shared snapshot instead. Comparisons fold case and see through /var and /tmp."""
    if table is None:
        code, out = reap_probe(["lsof", "-n", "-P", "-Fp", "--", path], 30)
        if code not in (0, 1):
            raise ReapRefused(f"probe-failed:lsof:{code}")
        if out.strip():
            raise ReapRefused("in-use:target-open:pid " + ",".join(sorted({line[1:] for line in out.splitlines() if line.startswith("p")})[:5]))
        table = reap_process_table()
    folded, hits = reap_fold(root), []
    folded_prefix = folded.rstrip("/") + "/"
    files_folded = table.get("filesFolded")
    if files_folded is not None:
        for pid, command, fd, folded_name in files_folded:
            if folded_name == folded or folded_name.startswith(folded_prefix):
                hits.append(f"{'cwd' if fd == 'cwd' else 'open-handle'}:{pid}({command})")
    else:
        for pid, command, fd, name in table["files"]:
            if reap_inside(reap_fold(reap_private_alias(name)), folded):
                hits.append(f"{'cwd' if fd == 'cwd' else 'open-handle'}:{pid}({command})")
    # A command line names a temp folder the way the process was given it (`/var/folders/...`, `/tmp/...`), never the `/private`
    # form this scan resolves to, so both spellings of the root are looked for. The match starts at a path boundary too, so
    # `/var/x` is not found inside `/data/var/x` (and not a second time inside `/private/var/x`).
    plain = root.rstrip("/")
    spellings = tuple({plain, plain[len("/private"):] if reap_fold(plain).startswith("/private/") else reap_private_alias(plain)})
    patterns = tuple((reap_ps_plain(s), re.compile(REAP_PS_BEFORE + "(?:" + reap_ps_pattern(s) + ")" + REAP_PS_AFTER)) for s in spellings)
    commands_folded = table.get("commandsFolded")
    if commands_folded is None:
        commands_folded = [(pid, command, reap_fold(command)) for pid, command in table["commands"]]
    for pid, command, text in commands_folded:
        if any(start in text and pattern.search(text) for start, pattern in patterns):
            hits.append(f"command-line:{pid}({os.path.basename(command.split()[0]) if command.split() else '?'})")
    if hits:
        raise ReapRefused("in-use:" + ";".join(list(dict.fromkeys(hits))[:4]))


_REAP_ORIG_STAT = os.stat
REAP_CLONE_MIN_BYTES = 4096           # a file of one block or less counts in full: most files of a dependency tree, next to none of its bytes


class ReapReport:
    """What the items of one report share, so that a total counts it once: each item keeps its own full `bytes`, and `total` leaves out
    what an earlier item of the same total already counted (an APFS clone, or a second hard link to the same file).

    `eager` is for a pass that removes: an item's clone ids are read while its files are still there. Otherwise the first file of a size
    is only looked up once another item has a file of that size. Safe to share between the threads that size a report."""

    def __init__(self, eager: bool = False):
        self.eager, self.lock = eager, threading.Lock()
        self.sizes, self.owners, self.shared, self.held = {}, {}, {}, {}   # shared: clone -> [bytes, items]; held: item -> its shared clones

    def first(self, clones: "ReapClones", size: int, file: tuple) -> None:
        """The first file of one size in an item: named now when another item has that size too, else only remembered."""
        with self.lock:
            known = self.sizes.get(size, False)
            if not self.eager and (known is False or (known and known[0] == clones.item)):
                self.sizes[size] = (clones.item, file)
                return
            self.sizes[size] = None
        if known:
            self.add(known[0], reap_clone_name(clones.lookup, known[1]), known[1][3])
        self.add(clones.item, reap_clone_name(clones.lookup, file), file[3])

    def add(self, item, clone, allocated: int) -> None:
        if clone is None:
            return
        with self.lock:
            owner = self.owners.setdefault(clone, item)
            if owner == item:
                return
            if clone not in self.shared:
                self.shared[clone] = [allocated, {owner}]
                self.held.setdefault(owner, []).append(clone)
            items = self.shared[clone][1]
            if item not in items:
                items.add(item)
                self.held.setdefault(item, []).append(clone)

    def inside(self, outer, inner) -> None:
        """The bytes of `inner`, a folder below `outer`, were taken out of `outer`'s own: what both hold is `inner`'s alone."""
        for clone in self.held.get(inner, ()):
            if inner in self.shared[clone][1]:
                self.shared[clone][1].discard(outer)

    def total(self, sizes: dict) -> int:
        """The bytes of these items ({item: bytes}) together, shared data once."""
        seen, total = set(), 0
        for item, size in sizes.items():
            if not size:
                continue  # nothing of this item is in the total, so nothing it shares may be taken out of it
            held = {clone for clone in self.held.get(item, ()) if item in self.shared[clone][1]}
            total += max(0, size - sum(self.shared[clone][0] for clone in held & seen))
            seen |= held
        return total


def reap_clone_name(lookup, file: tuple):
    """The host's id of a file's data, distinct per volume, or None. `file` is (inode, folder, name, allocated bytes, device)."""
    clone = lookup(file[1] + "/" + file[2], file[0])
    return None if clone is None else (file[4], clone)


class ReapClones:
    """Counts the data that pure APFS clones share once per item, as a hard link is counted once by its inode. One item is one walk of a
    folder, or several walks (the paths of one cache) that are given the same ReapClones.

    The optional host callback `reap_clone_id(path, ino)` names a file's data; without it every file counts in full. Clones always have
    the same size, so only a file whose size was already seen in the item costs a lookup, and a file of one block (REAP_CLONE_MIN_BYTES)
    none. Anything the host cannot name, and a clone that was written to since (APFS does not say what it still shares), counts in full.
    With a `report` the item's clones are also compared with those of the report's other items (ReapReport)."""
    __slots__ = ("sizes", "ids", "lookup", "report", "item", "lock")

    def __init__(self, report: ReapReport | None = None, item=None):
        lookup = globals().get("reap_clone_id")
        self.sizes, self.ids, self.lookup = {}, set(), lookup if callable(lookup) else None
        self.report, self.item, self.lock = report, item, threading.Lock()

    def counted(self, size: int, ino: int, folder: str, name: str, allocated: int = 0, device: int = 0) -> bool:
        """True when this item already counted a clone of this regular file (an inode this walk has not seen before)."""
        if size <= REAP_CLONE_MIN_BYTES or self.lookup is None:
            return False
        file = (ino, folder, name, allocated, device)
        with self.lock:
            first = self.sizes.setdefault(size, file)
            if first is file:
                if self.report is not None:
                    self.report.first(self, size, file)
                return False
            if first is not None:
                self.sizes[size] = None
                self.ids.add(reap_clone_name(self.lookup, first))
            clone = reap_clone_name(self.lookup, file)
            if clone is None:
                return False
            if clone in self.ids:
                return True
            self.ids.add(clone)
            if self.report is not None:
                self.report.add(self.item, clone, allocated)
            return False


def reap_metadata_size(path: str, seconds: float = 120, entry_limit: int = REAP_WALK_ENTRIES,
                  max_depth: int = REAP_MAX_DEPTH, templates: frozenset = frozenset(), protected_ok: bool = False,
                  scratch: bool = False, vendored_fn=None, clones: ReapClones | None = None) -> dict:
    """Bounded allocated-metadata lower bound. Protected roots are skipped BEFORE any stat/open; no file contents,
    symlink targets or other devices are read. Hard links and APFS clones count once. Incomplete bytes are partial, never an estimate of skipped contents.
    Descriptor-relative directory opens fence replacement/symlink races. Named failures forbid removal."""
    result = {"bytes": None, "complete": False, "reason": None}
    scratch = scratch and reap_scratch_protected(path)
    if any(reap_protected(p) for p in Path(path).parts):
        result["reason"] = "size-protected-ancestor"
        return result
    deadline, listed = time.monotonic() + seconds, 0
    ceiling = getattr(REAP_PROBE, "cleanDeadline", None)
    if ceiling is not None:
        deadline = min(deadline, ceiling)
    vendored_cache: list = [None]
    def is_template(rel: str, name: str) -> bool:
        full = os.path.join(path, rel, name)
        if full in templates:
            return True
        if vendored_fn is not None:
            if vendored_cache[0] is None:
                vendored_cache[0] = vendored_fn()
            return full in vendored_cache[0]
        return False
    use_entry_stat = os.stat is _REAP_ORIG_STAT
    seen_inos: set = set()
    seen_add = seen_inos.add
    counted = (clones or ReapClones()).counted
    total_blocks = 0
    _scandir = os.scandir
    _monotonic = time.monotonic
    _S_IFDIR, _S_IFREG = stat.S_IFDIR, stat.S_IFREG
    check_protected = not scratch
    def walk(fd, level, rel=""):
        nonlocal listed, total_blocks
        subdirs, folder = [], os.path.join(path, rel) if rel else path
        with _scandir(fd) as entries:
            for entry in entries:
                if _monotonic() > deadline:  # every entry, as before 0.28: a bounded pass stops exactly at its deadline
                    raise ReapRefused("size-time-limit")
                listed += 1
                if listed > entry_limit:
                    raise ReapRefused("size-entry-limit")
                name = entry.name
                if check_protected and (not name or name[0] == "." or not name.isascii()) and reap_protected(name):
                    if not protected_ok and not is_template(rel, name):  # not counted: never entered
                        result["reason"] = result["reason"] or "size-protected-skipped"
                    continue
                info = entry.stat(follow_symlinks=False) if use_entry_stat else os.stat(name, dir_fd=fd, follow_symlinks=False)
                if info.st_dev != device:
                    raise ReapRefused("size-crosses-device")
                ino = info.st_ino
                if ino not in seen_inos:
                    seen_add(ino)
                    blocks = info.st_blocks
                    if blocks and not ((info.st_mode & 0o170000) == _S_IFREG and counted(info.st_size, ino, folder, name, blocks * 512, device)):
                        total_blocks += blocks
                if (info.st_mode & 0o170000) == _S_IFDIR:
                    if level + 1 > max_depth:
                        raise ReapRefused("size-depth-limit")
                    subdirs.append((name, ino))
        for name, ino in subdirs:
            child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            try:
                opened = os.fstat(child)
                if opened.st_dev != device or opened.st_ino != ino:
                    raise ReapRefused("size-identity-changed")
                walk(child, level + 1, rel + "/" + name if rel else name)
            finally:
                os.close(child)
    try:
        info = os.lstat(path)
        device = info.st_dev
        if not stat.S_ISDIR(info.st_mode):
            if stat.S_ISLNK(info.st_mode):
                raise ReapRefused("size-root-symlink")
            if not (stat.S_ISREG(info.st_mode) and counted(info.st_size, info.st_ino, *os.path.split(path), info.st_blocks * 512, device)):
                total_blocks = info.st_blocks
            result["bytes"] = total_blocks * 512
        else:
            fd = os.open(path, REAP_ROOT_FLAGS)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ReapRefused("size-identity-changed")
                seen_add(info.st_ino)
                total_blocks = info.st_blocks
                result["bytes"] = total_blocks * 512
                walk(fd, 0)
            finally:
                os.close(fd)
                result["bytes"] = total_blocks * 512
        result["complete"] = result["reason"] is None
    except ReapRefused as refusal:
        if result["bytes"] is not None:
            result["bytes"] = total_blocks * 512
        result["reason"] = str(refusal)
    except OSError as error:
        if result["bytes"] is not None:
            result["bytes"] = total_blocks * 512
        result["reason"] = "size-error:" + reap_named(error)
    return result


_REAP_METADATA_SIZE_ORIG = reap_metadata_size


def reap_size(path: str, budget: float = 120) -> tuple[int | None, bool]:
    result = reap_metadata_size(path, budget)
    return result["bytes"], result["complete"]


def reap_vendored_file(fd: int, name: str, digest: bool = False):
    """Read a bounded, owned regular file without following links; protected bytes are only hashed."""
    leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    try:
        before = os.fstat(leaf)
        limit = 64 * 1024 * 1024 if digest else 4 * 1024 * 1024
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1 or before.st_size > limit:
            raise ReapRefused("vendored-file-unsafe")
        hashed, chunks, total = hashlib.sha256(), [], 0
        while True:
            chunk = os.read(leaf, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ReapRefused("vendored-file-too-large")
            if digest:
                hashed.update(chunk)
            else:
                chunks.append(chunk)
        after = os.fstat(leaf)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != \
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ReapRefused("vendored-file-changed")
        return hashed.hexdigest() if digest else b"".join(chunks)
    finally:
        os.close(leaf)


def reap_vendored_templates(path: str) -> dict:
    """Manifest-verified env files only; a state directory, missing entry or mismatch invalidates its entire manifest."""
    if reap_fold(os.path.basename(path)) == ".cloudflare":
        return {}  # this build output must contain zero protected leaves
    manifests, protected, states = [], [], []
    def visit(rel, name, info, level, device):
        if reap_protected(name):
            (states if reap_fold(name) in REAP_PROTECTED_ROOTS else protected).append(rel)
            return False
        if reap_is_git(name):
            return False
        if name == "FILES.sha256" and stat.S_ISREG(info.st_mode):
            manifests.append(rel)
        if stat.S_ISDIR(info.st_mode) and info.st_dev != device:
            raise ReapRefused("vendored-crosses-filesystem")
        return True
    try:
        reap_fd_walk(path, visit, REAP_WALK_ENTRIES, blind=reap_is_git, listing=reap_refuse_git_layout)
    except (OSError, ReapRefused):
        return {}  # the ordinary protected/git scan still decides; no exception is granted by an incomplete walk
    verified = {}
    def read_relative(rel, digest=False):
        fd = os.open(path, REAP_ROOT_FLAGS)
        try:
            device = os.fstat(fd).st_dev
            for part in rel.split("/")[:-1]:
                child = os.open(part, REAP_DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != device:
                    raise ReapRefused("vendored-crosses-filesystem")
            return reap_vendored_file(fd, rel.rpartition("/")[2], digest)
        finally:
            os.close(fd)
    for manifest in manifests:
        base = manifest.rpartition("/")[0]
        prefix = base + "/" if base else ""
        leaves = [rel for rel in protected if rel.startswith(prefix)]
        if not leaves or any(rel.startswith(prefix) for rel in states):
            continue
        try:
            entries = {}
            for line in read_relative(manifest).decode("utf-8").splitlines():
                match = re.fullmatch(r"([0-9a-fA-F]{64})  \./(.+)", line)
                if not match:
                    raise ValueError("manifest syntax")
                digest, rel = match.groups()
                if rel.startswith("/") or any(part in ("", ".", "..") for part in rel.split("/")) or rel in entries:
                    raise ValueError("manifest path")
                entries[rel] = digest.lower()
            matched = {}
            for rel in leaves:
                expected = entries.get(rel[len(prefix):])
                if expected is None or read_relative(rel, True) != expected:
                    raise ValueError("manifest mismatch")
                matched[os.path.join(path, rel)] = expected
            verified.update(matched)
        except (OSError, ValueError, ReapRefused):
            continue  # leave every protected name blocked, without logging bytes
    return verified


def reap_protected_scan(path: str, allow_git: bool = False, markers: bool = False, budget: int = REAP_WALK_ENTRIES,
                        repos: list | None = None, nested_disposable: bool = False, templates: frozenset = frozenset(),
                        protected_ok: bool = False, git_dirs: list | None = None, secrets: list | None = None,
                        expiring_evidence: bool = False, scratch: bool = False, git_scope: frozenset = frozenset(),
                        size_out: dict | None = None, clones: ReapClones | None = None) -> int:
    """Names only, descriptor-relative (reap_fd_walk). Preserve the item if a protected name (.wrangler, .vercel, .env*,
    .dev.vars*) or, unless `allow_git`, a nested git repository sits anywhere inside it. The walk raises on seeing a
    protected name and never scans it, so it cannot enter the state it protects. Symlinks are named, not followed, and a
    directory swapped for a link is never entered. An unreadable directory, a mountpoint, a tree deeper than REAP_MAX_DEPTH
    or an exhausted budget is a refusal, never a pass. With `markers` a retention marker below the top of the item is
    ambiguous. With `allow_git`, `repos` receives the directory holding EVERY `.git` entry found, at any depth and under any
    name (node_modules and dist included): the caller must prove each of them or refuse. A Git directory with no `.git` name
    (HEAD, objects and refs together: a bare repository, a separate git dir) is refused at any depth, in either mode, as
    `unproved-git-dir:<rel>`; it is never proved, so it is never removed. With `git_dirs` (the archive pass, cloneArchive=archive)
    such a directory is named there instead of refused: the archive saves it whole before anything is removed. With `secrets`
    (a whole clone, protected_ok) every protected name that is not a tracked template is appended: the archive saves those too."""
    scratch = scratch and reap_scratch_protected(path)
    if any(reap_protected(part) for part in Path(path).parts):
        raise ReapRefused("protected-scan-ancestor")
    protected_flags = sum(getattr(stat, flag, 0) for flag in ("SF_NOUNLINK", "SF_IMMUTABLE", "SF_APPEND", "SF_RESTRICTED", "UF_NOUNLINK", "UF_IMMUTABLE", "UF_APPEND"))
    root_info = os.lstat(path)
    if getattr(root_info, "st_flags", 0) & protected_flags:
        raise ReapRefused("filesystem-protected-flags:root")
    vendored_box: list = [None]
    def get_vendored() -> dict:
        if vendored_box[0] is None:
            vendored_box[0] = reap_vendored_templates(path)
        return vendored_box[0]
    size_seen = {(root_info.st_dev, root_info.st_ino)} if size_out is not None else None
    size_state = [root_info.st_blocks * 512, None] if size_out is not None else None
    clones = clones or ReapClones()
    spared: list = []
    REAP_PROBE.spared = (path, spared)  # the folders this scan passed with a `disposable` marker: the removal asks for it again
    def listing(rel, names):
        current = os.path.join(path, rel) if rel else path
        if REAP_MARKER_PREFIX + REAP_DISPOSABLE in names:
            spared.append(rel)
        if expiring_evidence:
            if reap_cache_retention(current) not in ("unmarked", REAP_DISPOSABLE, "evidence"):
                raise ReapRefused("marked-evidence-preserving-marker:" + (rel or "."))
            if any(marked_evidence_keep(n) for n in names):
                raise ReapRefused("marked-evidence-kept-record:" + (rel or "."))
        if (rel or allow_git) and reap_fold(os.path.basename(current)) == "target" and reap_cache_retention(current) != REAP_DISPOSABLE \
                and reap_target_release_bearing(current) and not reap_target_release_superseded(current):
            # Also protect a release-bearing target when an enclosing clone/cache is
            # considered: otherwise whole-clone cleanup would bypass output retention.
            raise ReapRefused("retention-preserved:release-runtime-rollback:" + (rel or "target"))
        try:
            reap_refuse_git_layout(rel, names)
        except ReapRefused as refusal:
            if not str(refusal).startswith("unproved-git-dir:"):
                raise
            if not reap_git_scoped(rel, git_scope):
                if git_dirs is None:
                    raise
                git_dirs.append(rel or ".")
    def visit(rel, name, info, level, device):
        if reap_protected(name) and not scratch:
            if expiring_evidence:
                raise ReapRefused(f"protected-leaf:{rel}")
            if protected_ok:
                if secrets is not None and os.path.join(path, rel) not in templates:
                    secrets.append(rel)  # named for the archive (it copies them owner-only before the clone goes); never opened here
                return False  # a whole clone under cloneProtectedCopies=remove: named, never entered; it goes with the clone
            if os.path.join(path, rel) in templates or os.path.join(path, rel) in get_vendored():  # tracked or manifest-verified template
                try:
                    found = os.lstat(os.path.join(path, rel))  # metadata only: never opened, never followed
                except OSError:
                    raise ReapRefused(f"protected-leaf:{rel}")
                if stat.S_ISREG(found.st_mode) and found.st_nlink == 1 and found.st_uid == os.getuid():
                    return False
            raise ReapRefused(f"protected-leaf:{rel}")
        if size_state is not None and info is not None:
            if info.st_dev != device:
                size_state[1] = size_state[1] or "size-crosses-device"
            else:
                key = (info.st_dev, info.st_ino)
                if key not in size_seen:
                    size_seen.add(key)
                    if info.st_blocks and not (stat.S_ISREG(info.st_mode) and clones.counted(info.st_size, info.st_ino, path, rel, info.st_blocks * 512, device)):
                        size_state[0] += info.st_blocks * 512
        if scratch and any(reap_protected(p) for p in Path(rel).parts):
            if info.st_uid != os.getuid():
                raise ReapRefused("foreign-owner:" + rel)
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise ReapRefused("protected-special-file:" + rel)
            if secrets is not None:
                secrets.append(rel)
        if reap_is_git(name):
            if not allow_git and not reap_git_scoped(rel, git_scope):
                raise ReapRefused(f"nested-git:{rel}")
            if repos is not None:
                parent = rel.rpartition("/")[0]
                repos.append(os.path.join(path, parent) if parent else path)
            if not allow_git:
                return False  # a proven scoped Git store is named, never entered or stat'ed: it goes with its scoped folder
        if info is not None and getattr(info, "st_flags", 0) & protected_flags:
            raise ReapRefused("filesystem-protected-flags:" + rel)
        if markers and level > 0 and reap_fold(name).startswith(REAP_MARKER_PREFIX) \
                and not ((nested_disposable or expiring_evidence) and reap_marker_spares(name, info, expiring_evidence)):
            raise ReapRefused(f"retention-ambiguous:nested-marker:{rel}")  # a whole clone may hold build output a build queue marked
        if stat.S_ISDIR(info.st_mode) and info.st_dev != device:
            raise ReapRefused(f"mountpoint:{rel}")
        return True
    try:
        listed = reap_fd_walk(path, visit, budget, incomplete="protected-scan-incomplete", too_deep="protected-scan-too-deep",
                              blind=None if allow_git else reap_is_git, listing=listing, scratch=scratch)
        if size_out is not None and size_state is not None:
            size_out["bytes"] = size_state[0]
            size_out["reason"] = size_state[1]
            size_out["complete"] = size_state[1] is None
        return listed
    except OSError:
        raise ReapRefused("protected-scan-incomplete")


def reap_kind(rel: tuple) -> str | None:
    """What an item is, from its path below its root alone; None means it is not a regenerable output. Nothing below a
    protected name is ever an item: there is no .wrangler/tmp or .vercel/output carve-out."""
    if rel and rel[-1] in REAP_REGENERABLE:
        if any(reap_fold(c) in REAP_REGENERABLE or reap_is_git(c) or reap_protected(c) for c in rel[:-1]):
            return None
        return rel[-1]
    return None


def reap_scan_clone(root: str, deadline: float | None = None) -> tuple[list[tuple[str, str]], bool]:
    """Regenerable dirs inside one clone: a bounded names-only, descriptor-relative walk that never enters .git, protected
    names, symlinks, other devices or the outputs it finds. Returns (path, kind) pairs and whether the walk was cut short."""
    if any(reap_protected(part) for part in Path(root).parts):
        return [], True
    found, soft = [], []
    def visit(rel, name, info, level, device):
        if reap_is_git(name) or reap_protected(name) or not stat.S_ISDIR(info.st_mode) or info.st_dev != device:
            return False  # a mountpoint is neither walked nor offered
        if name in REAP_REGENERABLE:
            found.append((os.path.join(root, rel), name))
            return False
        return level + 1 < REAP_SCAN_DEPTH
    try:
        reap_fd_walk(root, visit, REAP_SCAN_ENTRIES, deadline=deadline, soft=soft)   # a passed deadline ends the walk: what it found, marked partial
    except (ReapRefused, OSError):
        return found, True
    return found, bool(soft)


def reap_nested_repos(path: str) -> list[str]:
    """Every directory below (or at) `path` that holds a `.git` entry: vault clones in a cache subdirectory carry the clone
    proofs too. The same scan as the protected scan, so it covers every `.git` that scan permits, at any depth up to
    REAP_MAX_DEPTH and inside node_modules, dist and every other regenerable name."""
    repos: list = []
    reap_protected_scan(path, allow_git=True, repos=repos)
    return sorted(set(repos))


def reap_cache_retention(path: str) -> str:
    """The retention of any candidate, from marker NAMES at its top level only (a marker is never opened).
    `disposable` needs exactly one marker, `.ut-retention-disposable`, a plain file of this user. No marker is `unmarked`;
    another class's marker (evidence, customer, ...) is that class; several markers, a marker that is not a plain file of
    this user, a differently-cased disposable marker or an unknown label are `ambiguous`. Only `disposable` is ever removed."""
    found = []
    if any(reap_protected(part) for part in Path(path).parts):
        return "ambiguous"
    try:
        fd = os.open(path, REAP_ROOT_FLAGS)  # no symlink in any component, including a late swapped ancestor
        try:
            with os.scandir(fd) as entries:
                for listed, entry in enumerate(entries, 1):
                    if listed > REAP_WALK_ENTRIES:
                        return "ambiguous"
                    if reap_fold(entry.name).startswith(REAP_MARKER_PREFIX):
                        found.append(entry.name)
            if not found:
                return "unmarked"
            if len(found) > 1:
                return "ambiguous"
            marker = found[0]
            info = os.stat(marker, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except OSError:
        return "ambiguous"
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        return "ambiguous"
    label = reap_fold(marker)[len(REAP_MARKER_PREFIX):]
    if label == REAP_DISPOSABLE:
        return label if marker == REAP_MARKER_PREFIX + label else "ambiguous"
    return label if label in REAP_RETENTION_CLASSES else "ambiguous"


def reap_marker_spares(name: str, info, evidence: bool = False) -> bool:
    """Whether a retention marker lets its folder go: named exactly `.ut-retention-disposable` (with `evidence`, also the evidence
    marker) and a plain file of this user with one link. Every other marker keeps the folder."""
    return info is not None and name in (REAP_MARKER_PREFIX + REAP_DISPOSABLE, *((REAP_MARKER_PREFIX + "evidence",) if evidence else ())) \
        and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1


def reap_marker_parents(path: str, missing_ok: bool = False):
    """The parent folders of `path` whose markers count for it, nearest first: up to and including the home folder, or for a path outside
    home up to its volume's root (none when `path` is that root). `missing_ok` skips parents that no longer exist."""
    home, current = reap_canon(reap_home()), os.path.abspath(path)
    in_home, volume = reap_inside(current, home), None
    if not in_home:
        try:
            volume = os.lstat(current).st_dev
        except OSError:
            pass  # gone or unreadable: the first parent names the volume
    while current != home and os.path.dirname(current) != current:
        current = os.path.dirname(current)
        if missing_ok and not os.path.lexists(current):
            continue
        if not in_home:
            try:
                device = os.lstat(current).st_dev
            except OSError:
                device = volume  # unreadable is not the boundary: the reader judges it
            if volume is not None and device != volume:
                return  # the last folder was the volume's root
            volume = device
        yield current


def reap_marker_above(path: str, missing_ok: bool = False) -> tuple[str, str] | None:
    """(retention, folder) of the nearest parent folder of `path` whose marker keeps everything below it, else None. Every parent is
    read now (reap_marker_parents). A parent that cannot be listed, or whose marker cannot be judged, is `ambiguous` and keeps `path` too."""
    for folder in reap_marker_parents(path, missing_ok):
        found = reap_cache_retention(folder)
        if found not in ("unmarked", REAP_DISPOSABLE):
            return found, folder
    return None


def reap_marker_state(*paths) -> tuple:
    """The retention markers of these folders and of every parent that counts, exactly as they are now. A remover takes it before it asks
    whether an item may go and again after its last probe: any difference, a marker that appeared, went or was replaced, keeps the item.
    Which markers allow a removal is not judged here."""
    state: dict = {}
    for path in filter(None, paths):
        for folder in (path, *reap_marker_parents(path)):
            if folder in state:
                continue
            try:
                if any(reap_protected(part) for part in Path(folder).parts):
                    raise OSError("protected")
                fd = os.open(folder, REAP_ROOT_FLAGS)
                try:
                    with os.scandir(fd) as entries:
                        names = sorted(e.name for e in entries if (e.name[:1] == "." or not e.name.isascii()) and reap_fold(e.name).startswith(REAP_MARKER_PREFIX))
                    infos = [os.stat(name, dir_fd=fd, follow_symlinks=False) for name in names]
                finally:
                    os.close(fd)
                state[folder] = tuple((n, i.st_ino, i.st_mode, i.st_nlink, i.st_uid) for n, i in zip(names, infos))
            except OSError:
                state[folder] = "unreadable"
    return tuple(state.items())


def reap_marker_inside(path: str, entries: int = REAP_WALK_ENTRIES, seconds: float = 20) -> str | None:
    """The first preserving retention marker anywhere in a tree, `walk-incomplete` when the bounded walk could not see all of it, else
    None. Every `.ut-retention-*` name preserves except a `disposable` marker that is a plain file of this user with one link. Nothing
    is opened, no link is followed."""
    until, listed, stack = time.monotonic() + seconds, 0, [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as found:
                for entry in found:
                    listed += 1
                    if reap_fold(entry.name).startswith(REAP_MARKER_PREFIX) and not reap_marker_spares(entry.name, entry.stat(follow_symlinks=False)):
                        return entry.name
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            return "walk-incomplete"
        if listed > entries or time.monotonic() > until:
            return "walk-incomplete"
    return None


def reap_marker_keeps(path: str, inside: bool = False) -> tuple[str, str] | None:
    """(retention, folder) of the marker that keeps `path`: its own, or the nearest one above it. None when neither does. With `inside`,
    for a tree that goes whole without the guarded removal, a marker anywhere in it keeps it too."""
    own = reap_cache_retention(path)
    if own not in ("unmarked", REAP_DISPOSABLE):
        return own, path
    nested = reap_marker_inside(path) if inside else None
    if nested:
        label = reap_fold(nested)[len(REAP_MARKER_PREFIX):] if nested != "walk-incomplete" else ""
        return label if label in REAP_RETENTION_CLASSES and label != REAP_DISPOSABLE else "ambiguous", path
    return reap_marker_above(path)


def reap_item_marker_above(item: dict, windows: bool = True) -> tuple[str, str] | None:
    """The marker above an item that keeps it: above its path, above the link in home that names it once it was offloaded, and above
    the source its output was built from. One marker is left to its own rules: `evidence` on the owner's own job cache folder, which
    reap_item_retention judges by the documented evidence windows (`windows=False` returns it too)."""
    places = [p for p in (item["path"], item.get("link"), item.get("source")) if p]
    owned = None
    if item.get("owner") and (item.get("class") in ("job-cache-subdir", "job-derived-output") or item.get("ownership") == REAP_CACHE_WORKTREE):
        owned = reap_canon(reap_cache_root() / item["owner"])
        if not reap_inside(item.get("link") or item["path"], owned):
            owned = None
    for place in places:
        kept = reap_marker_above(place)
        if windows and kept == ("evidence", owned):
            kept = reap_marker_above(owned)
        if kept:
            return kept
    return None


def reap_retention(item: dict) -> str:
    """The retention the reaper establishes itself, now. The item's own `retention` is only the builder's assertion."""
    spec = REAP_CLASSES.get(item.get("class")) or {}
    if spec.get("retention") == "marker":
        return reap_item_retention(item)
    return "ambiguous"


def reap_target_release_bearing(path: str) -> bool:
    """Names-only check of Cargo's target/release and target/<triple>/release layouts: a release directory, or a
    release artifact at the top of the target or one level below it.
    A target this class holds is kept unless the rule below (reap_target_release_superseded) proves that every
    release artifact it holds is a superseded release of the installed product.
    Unreadable or over-budget inventories preserve; protected directories and symlinks are never entered.
    """
    listed = 0
    artifacts = REAP_RELEASE_ARTIFACTS + REAP_RELEASE_SIGNATURES  # the engine's own release-artifact set
    def scan(fd, depth):
        nonlocal listed
        with os.scandir(fd) as entries:
            for entry in entries:
                listed += 1
                if listed > REAP_SCAN_ENTRIES:
                    return True
                name = reap_fold(entry.name)
                if name == "release" or name.endswith(artifacts):
                    return True
                if depth == 0 and not reap_protected(entry.name) and not reap_is_git(entry.name):
                    info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, REAP_DIR_FLAGS, dir_fd=fd)
                        try:
                            opened = os.fstat(child)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino) or scan(child, 1):
                                return True
                        finally:
                            os.close(child)
        return False
    try:
        fd = os.open(path, REAP_ROOT_FLAGS)
        try:
            return scan(fd, 0)
        finally:
            os.close(fd)
    except OSError:
        return True


# ---- a superseded release candidate's cargo target -------------------------------------------------------------------
# A cargo target that holds a release artifact is kept: the installed version and the single rollback must survive. The
# class never asked WHICH release it holds, so a target that holds a build the host replaced long ago was held for good. The rule below asks what the artifact is and what version it carries: a bundle's own
# CFBundleShortVersionString and CFBundleIdentifier, a disk image or package's version in its file name. The target may
# go only when every artifact it holds is an artifact of the INSTALLED PRODUCT and carries a version older than the
# installed one, and none of them is the installed version or the retained rollback. An unknown installed version,
# rollback version, product identifier or product name, a version that cannot be read, a target whose artifacts cannot
# all be enumerated and a target that holds no release artifact at all are all kept: over-retention is the safe answer.


def reap_release_strict_version(text: str) -> tuple | None:
    """Only a complete three-part release version is proof; prefixes and malformed host marks are unknown."""
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text):
        return None
    try:
        return tuple(int(part) for part in text.split("."))
    except ValueError:  # oversized integer text is unreadable, not a reason to end the pass
        return None


def reap_release_name_version(name: str) -> str | None:
    """One complete version token in a release name; a numeric prefix is not a version."""
    matches = list(REAP_RELEASE_VERSION.finditer(name))
    if len(matches) != 1:
        return None
    match = matches[0]
    tail = name[match.end():]
    if tail and (tail[0].isalnum() or re.match(r"\.[0-9]", tail)):
        return None
    version = match.group(1)
    return version if reap_release_strict_version(version) is not None else None


def reap_release_product_version(name: str, product: str) -> str | None:
    """The version a file name carries when it names the installed product: the product's name, a separator and its
    version. None when the name is not the product's, when it carries no version, or when it carries a second one:
    which version is the release is then not said."""
    match = re.fullmatch(re.escape(reap_fold(product)) + "[" + re.escape(REAP_RELEASE_SEPARATORS) +
                         r"]v?(\d+\.\d+\.\d+)([" + re.escape(REAP_RELEASE_SEPARATORS) + r"].*)?", reap_fold(name))
    if not match or reap_release_name_version(name) != match.group(1):
        return None
    return match.group(1)


def reap_release_mentions_product(name: str, product: str, *, identity: bool = True) -> bool:
    """True when a file name names the installed product, literally or with separators left out. A numeric version,
    an optional v before it, and known packaging suffixes may follow the literal name. A distinct word, even after
    separators ("UltraTerm-Helper_1.0.0.pkg"), is not proof of the installed product's identity. With identity=False,
    retain the broader names-only candidate check for inventory: an ambiguous artifact must not disappear from it."""
    folded, literal = reap_fold(name), reap_fold(product)
    if not literal:
        return False
    def product_tail(tail: str) -> bool:
        # A separator alone is not an identity boundary: it can join words in another product's name. Permit known
        # packaging components (including .app.tgz), but never skip an arbitrary word to reach a later version.
        while tail:
            following = tail.lstrip(REAP_RELEASE_SEPARATORS)
            version = re.match(r"v?([0-9]+\.[0-9]+\.[0-9]+)(?=$|[" +
                               re.escape(REAP_RELEASE_SEPARATORS) + r"])", following)
            if version and (not following.startswith("v") or following != tail):
                return True
            suffix = next((s for s in sorted(REAP_RELEASE_SHAPES + REAP_RELEASE_SIGNATURES, key=len, reverse=True)
                           if tail.startswith(s)), None)
            if suffix is None:
                return False
            tail = tail[len(suffix):]
        return True

    if identity:
        # Match the complete product at the start, allowing the established separator variants of its spelling.
        # Retain offsets into the original name: stripping version dots/punctuation before checking the tail would
        # mistake a foreign product such as UltraTerm-2Pro_1.0.0 for a numeric release of UltraTerm.
        positions = [(char, index) for index, char in enumerate(folded) if char not in REAP_RELEASE_SEPARATORS]
        stem = "".join(char for char in literal if char not in REAP_RELEASE_SEPARATORS)
        stripped = "".join(char for char, _ in positions)
        return bool(stem and stripped.startswith(stem) and
                    product_tail(folded[positions[len(stem) - 1][1] + 1:]))

    start = folded.find(literal)
    while start >= 0:
        end = start + len(literal)
        before = folded[start - 1] if start else ""
        boundary = end == len(folded) or not folded[end].isalpha()
        if (not before or not before.isalpha()) and boundary:
            return True
        start = folded.find(literal, start + 1)
    def bare(text: str) -> str:
        for separator in REAP_RELEASE_SEPARATORS:
            text = text.replace(separator, "")
        return text
    stem, stripped = bare(literal), bare(folded)
    if not stem:
        return False
    start = stripped.find(stem)
    while start >= 0:
        end = start + len(stem)
        before = stripped[start - 1] if start else ""
        if (not before or not before.isalpha()) and (end == len(stripped) or not stripped[end].isalpha()):
            return True
        start = stripped.find(stem, start + 1)
    return False


def reap_release_product_shape(name: str) -> bool:
    """True when a file name looks like a release of the installed product: it carries a compression or installer
    extension, or a bundle inside it. A name that merely carries a version is not a release: a crate archive
    ("ultraterm-0.1.0.crate") is the library's version, not the app's."""
    folded = reap_fold(name)
    if any(folded.endswith(suffix) for suffix in REAP_RELEASE_SHAPES):
        return True
    return any("." + suffix.lstrip(".") in folded for suffix in REAP_RELEASE_ARTIFACTS)


def reap_release_artifact_kind(name: str) -> str | None:
    """What a name is for the release rule: a bundle, disk image, package, archive or installer ('release'), or a
    signature of one ('signature'). None for every other name."""
    folded = reap_fold(name)
    if any(folded.endswith(suffix) for suffix in REAP_RELEASE_SCAN_ARTIFACTS):
        return "signature" if any(folded.endswith(suffix) for suffix in REAP_RELEASE_SIGNATURES) else "release"
    return None


def reap_release_listing(fd: int, budget: list[int]) -> list[tuple[str, str]] | None:
    """The names in one open directory with their kind ('d' a directory, 'f' a file, 'l' a symlink): a symlink is named,
    never followed. None when the directory cannot be read or the scan's budget is gone."""
    try:
        entries = []
        with os.scandir(fd) as scan:
            for entry in scan:
                budget[0] -= 1
                if budget[0] < 0:
                    return None
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    return None
                kind = "l" if stat.S_ISLNK(info.st_mode) else ("d" if stat.S_ISDIR(info.st_mode) else "f")
                entries.append((entry.name, kind))
        return entries
    except OSError:
        return None


def reap_release_bundle_info(fd: int) -> tuple[str | None, str | None]:
    """The version and the bundle identifier of an open .app bundle, read from its own Info.plist: a symlink is never
    followed, a fifo never blocks the read, and only a small regular file this user owns is read. None, None when it
    cannot be read."""
    try:
        contents = os.open("Contents", REAP_DIR_FLAGS, dir_fd=fd)
    except OSError:
        return None, None
    try:
        try:
            plist = os.open("Info.plist", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=contents)
        except OSError:
            return None, None
        try:
            try:
                meta = os.fstat(plist)
                if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1 \
                        or meta.st_size > REAP_RELEASE_VERSION_BYTES:
                    return None, None
                data = os.read(plist, REAP_RELEASE_VERSION_BYTES + 1)
            except OSError:
                return None, None
        finally:
            os.close(plist)
    finally:
        os.close(contents)
    if len(data) > REAP_RELEASE_VERSION_BYTES:
        return None, None
    try:
        values = plistlib.loads(data)
        version, identifier = values.get("CFBundleShortVersionString"), values.get("CFBundleIdentifier")
    except Exception:  # a malformed plist, or one that is not a dictionary, carries no readable version
        return None, None
    return (version if isinstance(version, str) else None,
            identifier.strip() if isinstance(identifier, str) else None)


def reap_target_release_artifacts(path: str, product: str | None = None) -> tuple[list[dict], bool]:
    """Every release artifact a cargo target holds, and whether the scan could enumerate them all.

    Each artifact is a record: its path below the target, the version it carries (None when it carries none that can
    be read), the bundle identifier of a bundle (None for everything else), whether it is a bundle, whether it names the
    installed product, and whether it is opaque (a directory that is named like an artifact but is not a bundle:
    nothing can be read from it). A file is an artifact when its suffix is a release artifact or an installer of one,
    when its name names the installed product and carries a version, or when its name mentions the installed product in
    any spelling and carries a version. A file of the product whose version cannot be read keeps the folder: what it
    holds is not a release the rule may compare. A Cargo package archive (".crate") is the library's version, not the
    app's release, so it is not recorded at all. A release file that neither carries one of those suffixes nor names or
    mentions the installed product is not recorded, even when it carries a clear version.
    The version and the identifier of a bundle are read while the bundle is in hand, descriptor-relative, so no path
    can be swapped in between. The scan walks the whole target and enters every directory except a protected name, a
    git directory and a release artifact itself. A directory that cannot be read, a tree deeper than the cap, a scan
    that ran out of budget and a directory whose identity changed make the scan incomplete: an incomplete scan keeps
    the folder, because the scan is what proves the folder holds no other release."""
    budget = [REAP_RELEASE_SCAN_ENTRIES]
    artifacts: list[dict] = []

    def record(rel: str, version: str | None, identifier: str | None, bundle: bool = False,
               product_artifact: bool = False, opaque: bool = False) -> None:
        artifacts.append({"path": rel, "version": version, "identifier": identifier, "bundle": bundle,
                          "product": product_artifact, "opaque": opaque})

    def scan(fd: int, rel: str, depth: int) -> bool:
        listing = reap_release_listing(fd, budget)
        if listing is None:
            return False
        # Every artifact of this listing is recorded before anything below it is entered: the order inside a listing
        # must not decide what a scan with a tight budget finds.
        for name, kind in listing:
            child = f"{rel}/{name}" if rel else name
            artifact = reap_release_artifact_kind(name)
            named = reap_release_product_version(name, product) if product else None
            # A file is an artifact when its suffix is a known release artifact, or when it names the installed product
            # and looks like a release of it: a name that carries the product's name, a separator and its version, or
            # the product's name and an archive, an installer or a bundle inside it.
            shaped = bool(product and reap_release_product_shape(name))
            mentions = bool(product and reap_release_mentions_product(name, product))
            # Discovery is broader than identity proof: an ambiguous name in an uncommon format still keeps the
            # target, but its later version must never turn a distinct product into the installed one.
            candidate = mentions or bool(product and reap_release_mentions_product(name, product, identity=False))
            versioned = bool(candidate and REAP_RELEASE_VERSION.search(name))
            crate = reap_fold(name).endswith(".crate")
            if kind == "d":
                # A directory is a bundle when it is named like one; any other directory is not an artifact.
                if artifact is None:
                    continue
            elif artifact is None and not candidate and named is None:
                continue  # not a release artifact, and not named for the installed product
            if kind != "d":
                if artifact is not None:
                    # A known release artifact: the product's, when its name says so, and something else's otherwise.
                    version = named
                    product_artifact = version is not None
                    if version is None and mentions:
                        version = reap_release_name_version(name)
                        product_artifact = True
                    record(child, version, None, bundle=False, product_artifact=product_artifact)
                    continue
                if crate:
                    continue  # a Cargo package archive is the library's version, not the app's release
                if named is not None:
                    # The product's name and its version, but not a format the rule knows: what the file holds is not
                    # a release this rule may compare, so its version stays unclear and the folder is kept.
                    record(child, None, None, bundle=False, product_artifact=True)
                    continue
                if candidate and shaped:
                    # A possible product file stays in the inventory, but only proven identity permits a version
                    # comparison. An ambiguous name or a name without a clear version keeps the folder.
                    record(child, reap_release_name_version(name) if mentions else None, None, bundle=False,
                           product_artifact=mentions)
                    continue
                if versioned:
                    # The product's name and a version, but not a format the rule knows: what the file holds is not a
                    # release the rule may compare, so its version stays unclear and the folder is kept.
                    record(child, None, None, bundle=False, product_artifact=mentions)
                    continue
                continue
            if not reap_fold(name).endswith(".app"):
                record(child, named, None, bundle=False, product_artifact=named is not None, opaque=True)
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                bundle = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            except OSError:
                record(child, named, None, bundle=False, product_artifact=named is not None, opaque=True)
                continue
            try:
                try:
                    opened = os.fstat(bundle)
                except OSError:
                    record(child, named, None, bundle=False, product_artifact=named is not None, opaque=True)
                    continue
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    record(child, named, None, bundle=False, product_artifact=named is not None, opaque=True)
                    continue
                version, identifier = reap_release_bundle_info(bundle)
            finally:
                os.close(bundle)
            if REAP_RELEASE_VERSION.search(name) and (named is None or named != version):
                # A versioned name must unambiguously agree with the plist. A second version, a malformed token,
                # or a nonstandard name that cannot be parsed is not permission to ignore the name and trust the plist.
                version = None
            record(child, version, identifier, bundle=True, product_artifact=True)
        for name, kind in listing:
            if kind != "d" or reap_release_artifact_kind(name) is not None:
                continue  # a file, a symlink or an artifact: never entered, and it holds no release of its own
            child = f"{rel}/{name}" if rel else name
            if depth + 1 > REAP_RELEASE_SCAN_DEPTH:
                return False  # deeper than the cap: what is below cannot be proved
            if reap_protected(name) or reap_is_git(name):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                child_fd = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            except OSError:
                return False
            try:
                try:
                    opened = os.fstat(child_fd)
                except OSError:
                    return False
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    return False  # the directory was swapped for another one: what is below cannot be proved
                if not scan(child_fd, child, depth + 1):
                    return False
            finally:
                os.close(child_fd)
        return True

    try:
        root = os.open(path, REAP_ROOT_FLAGS)
    except OSError:
        return [], False
    try:
        complete = scan(root, "", 0)
    finally:
        os.close(root)
    return artifacts, complete


REAP_RELEASE_COPY_BYTES = 256 << 20  # the largest staging copy compared byte for byte


def reap_release_copy_in_bundle(target: str, rel: str, bundles: list[str]) -> bool:
    """True when the file at `rel` below the target is byte-identical (size and SHA-256) to a file of the same name inside
    one of the target's own product bundles: a helper archive the build staged and then copied into the app (UltraTerm's
    release/steak-dsh/steak-dsh.tar.gz sits again in UltraTerm.app/Contents/Resources/steak-dsh). Such a copy is part of
    that bundle, so the bundle's version decides for it. Regular files this user owns only, symlinks never followed,
    bounded size and walk; anything unreadable or different is False, which keeps the target."""
    def digest(file_path: str) -> tuple[int, str] | None:
        try:
            fd = os.open(file_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_size > REAP_RELEASE_COPY_BYTES:
                return None
            sha = hashlib.sha256()
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                sha.update(chunk)
            return meta.st_size, sha.hexdigest()
        except OSError:
            return None
        finally:
            os.close(fd)
    if not bundles or os.path.isabs(rel) or ".." in Path(rel).parts:
        return False
    name = os.path.basename(rel)
    mine = None
    for bundle in bundles:
        if os.path.isabs(bundle) or ".." in Path(bundle).parts:
            continue
        root, seen = os.path.join(target, bundle), 0
        if os.path.islink(root):
            continue
        for folder, dirs, files in os.walk(root, followlinks=False):
            seen += len(dirs) + len(files)
            if seen > REAP_RELEASE_SCAN_ENTRIES:
                break
            dirs[:] = [d for d in dirs if not reap_protected(d) and not reap_is_git(d)]
            if name in files:
                mine = mine or digest(os.path.join(target, rel))
                if mine is None:
                    return False
                if digest(os.path.join(folder, name)) == mine:
                    return True
    return False


def reap_target_release_superseded(path: str) -> bool:
    """True when the target holds release artifacts of the installed product and every one of them carries a version
    older than the installed one, and none of them is the installed version or the retained rollback. An unknown
    installed version, rollback version, product identifier or product name, an unreadable artifact version, an opaque
    artifact, an artifact of another product, an artifact the scan could not enumerate, or no artifact at all: False,
    which keeps the folder."""
    marks = reap_release_marks()
    installed = reap_release_strict_version(marks.get("installed") or "")
    rollback = reap_release_strict_version(marks.get("rollback") or "")
    identifier, product = marks.get("identifier"), marks.get("name")
    if installed is None or rollback is None or not identifier or not product:
        return False
    artifacts, complete = reap_target_release_artifacts(path, product)
    if not complete or not artifacts:
        return False
    bundles = [a["path"] for a in artifacts if a.get("bundle") and not a.get("opaque")]
    for artifact in artifacts:
        if artifact.get("opaque"):
            return False  # a directory named like an artifact: nothing can be read from it
        if artifact.get("bundle"):
            if not artifact.get("identifier") or artifact["identifier"].strip() != identifier.strip():
                return False  # a bundle of another product, or one that does not say which product it is
        elif not artifact.get("product"):
            if artifact.get("version") is None and reap_release_copy_in_bundle(path, artifact["path"], bundles):
                continue  # the staging copy of a file the (superseded) bundle itself carries: not a release of its own
            return False  # not the installed product's artifact: its name says nothing about the installed one
        version = reap_release_strict_version(artifact.get("version") or "")
        if version is None:
            return False
        if version >= installed or version == rollback:
            return False
    return True


def marked_evidence_expiry_days(policy: dict) -> int:
    value = policy.get("markedEvidenceExpiryDays", 5)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def marked_evidence_keep(name: str) -> bool:
    """Durable job records and retained material are never part of marked-evidence expiry."""
    # camelCase is the same class of record as a hyphenated name: "AppleCerts" is "apple certs", and
    # "SubscriptionKey_X.p8" is "subscription key x.p8", so a word boundary exists where the writer put a capital.
    name = reap_fold(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name))
    # Records in any position and any number: "final-report.md", "review-receipt.md" and "handoffs" are one record.
    records = r"reports?|summar(?:y|ies)|outcomes?|handoffs?|receipts?"
    # Retained classes, matched by prefix and after any non-alphanumeric edge so "Old Customer List" and
    # "customerdata" keep their data. Identity and signing material is in the same class (2026-10-19 review).
    retained = (r"release|runtime|rollback|customer|credential|secret|signing|entitlement|notariz|keychain|provisioning|"
                r"authkey|password|passwd|certificate|cert|token|keys?|ssh|gpg|gnupg|id_rsa|id_dsa|id_ecdsa|id_ed25519|"
                r"known_hosts|authorized_keys|netrc|npmrc|pypirc|htpasswd|keystore|kube|aws|service[-_ ]?accounts?|"
                r"adminsdk|gcloud|firebase|oauth")
    edge = r"(?:^|[^a-z0-9])"
    # A key, certificate or profile is never evidence whatever it is called: the extension is the class.
    secret_files = (".app", ".dmg", ".pkg", ".ipa", ".zip", ".tgz", ".xcarchive", ".sig", ".asc", ".p8", ".p12",
                    ".pem", ".pfx", ".cer", ".crt", ".key", ".csr", ".jks", ".keystore", ".p7b", ".p7c", ".srl",
                    ".mobileprovision", ".ovpn", ".ppk")
    return (bool(re.search(rf"{edge}(?:{records})(?:$|[^a-z0-9])", name))
            or name == "evidence-expired.jsonl" or name == "protected-archive"
            or bool(re.search(rf"{edge}(?:{retained})", name))
            or name.endswith(secret_files))


def marked_evidence_job(job_id: str) -> bool:
    """Only terminal jobs strictly older than the separate window, with a private surviving report."""
    days = marked_evidence_expiry_days(reap_policy())
    if not days:
        return False
    with db() as conn:
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        clock = reap_job_finished_clock(conn, job) if job else None
    if not job or not clock or clock >= now() - days * 86400:
        return False
    try:
        fd = os.open(str(reap_cache_root() / job_id), REAP_ROOT_FLAGS)
        try:
            info = os.stat("report.md", dir_fd=fd, follow_symlinks=False)
            # A surviving report is the job's durable record: an empty placeholder is not one.
            return stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_uid == os.getuid() and info.st_nlink == 1
        finally:
            os.close(fd)
    except OSError:
        return False


def reap_marked_evidence_item(item: dict) -> bool:
    """A bounded exception for job-cache children only; all ordinary authority and deletion proofs still apply."""
    if item.get("class") != "job-cache-subdir" or not item.get("owner") or marked_evidence_keep(os.path.basename(item["path"])):
        return False
    root = reap_canon(reap_cache_root() / item["owner"])
    if item.get("root") != root or os.path.dirname(item["path"]) != root or not marked_evidence_job(item["owner"]):
        return False
    parent, own = reap_cache_retention(root), reap_cache_retention(item["path"])
    return "evidence" in (parent, own) and all(c in ("unmarked", REAP_DISPOSABLE, "evidence") for c in (parent, own))


def reap_marked_evidence_locks(path: str) -> tuple[list, list]:
    """Discover cooperating repository/build and Cargo locks without entering Git or protected state."""
    projects, cargo = {path, os.path.dirname(path)}, set()
    def listing(rel, names):
        current = os.path.join(path, rel)
        if any(reap_is_git(n) for n in names):
            projects.add(current)
        for name in names:
            if name in (".cargo-lock", ".cargo-build-lock"):
                cargo.add(Path(current) / name)
    def visit(rel, name, info, level, device):
        if reap_protected(name):
            raise ReapRefused("protected-leaf:" + rel)
        if info is not None and info.st_dev != device:
            raise ReapRefused("mountpoint:" + rel)
        return not reap_is_git(name)
    reap_fd_walk(path, visit, REAP_WALK_ENTRIES, blind=reap_is_git, listing=listing)
    return [reap_queue_lock(p) for p in sorted(projects)], sorted(cargo)


def reap_evidence_marker_void(job_id: str | None) -> bool:
    """A cancelled job's `evidence` marker on its own cache has lost its premise: the acceptance or verification it was
    written for can never complete, so the marker keeps that cache only for the normal evidence window instead of forever.
    A done, failed, parked or running job keeps its marker as written."""
    days = evidence_expiry_days(reap_policy())
    if not job_id or not days:
        return False
    with db() as conn:
        job = row(conn, "SELECT status, finished_at FROM jobs WHERE id=?", (job_id,))
    return (bool(job) and job["status"] == "cancelled" and bool(job["finished_at"])
            and now() - job["finished_at"] >= days * 86400)


REAP_MODEL_WEIGHT_SUFFIXES = (".safetensors", ".gguf", ".pt", ".ckpt", ".bin")
REAP_MODEL_WEIGHT_BYTES = 100 * 2 ** 20


def reap_model_weight(name: str, size: int) -> bool:
    """A model weight file (over 100 MB): bulk data a tool downloads again, never evidence and never worth archiving."""
    return reap_fold(name).endswith(REAP_MODEL_WEIGHT_SUFFIXES) and size > REAP_MODEL_WEIGHT_BYTES


def reap_name_scan_deadline() -> float | None:
    """When the retention this pass (<- `reap_audit_cached_retention`) may spend on a whole-folder name scan runs out, else None.
    The sizing pass sets it for its own listing work; a cached listing exists to be cheap, so it gives each stored hold a few
    seconds to prove itself and keeps the folder when that time is gone."""
    return getattr(REAP_PROBE, "nameScan", None)


def reap_fixture_expired(item: dict) -> bool:
    """The `fixtures` folder directly in a finished job's cache folder, once the job finished evidenceExpiryDays ago."""
    if item.get("class") != "job-cache-subdir" or not item.get("owner") or reap_fold(os.path.basename(item["path"])) != "fixtures":
        return False
    if item.get("root") != reap_canon(reap_cache_root() / item["owner"]) or os.path.dirname(item["path"]) != item["root"]:
        return False
    return reap_scratch_expired(item["owner"])


def reap_no_retained_names(path: str, deadline: float | None = None) -> bool:
    """True only when no retained-class name (a record, signing or credential name, a key or certificate extension, an
    identity file) appears anywhere below a whole-folder candidate. A job-cache subdirectory is removed as a unit, so its
    top-level name alone cannot prove it holds no key material (2026-10-19 review). A walk that cannot complete, or a name
    it cannot judge, or a walk that runs past `deadline` (monotonic; default none), keeps the folder: over-retention is the safe answer, and a stored hold is never turned into a disposable answer on a partial scan."""
    hit = []
    def listing(rel, names):
        kept = [n for n in names if marked_evidence_keep(n)]
        if kept:
            hit.append(kept[0])
    try:
        reap_fd_walk(path, lambda rel, name, info, level, device: True, REAP_WALK_ENTRIES, deadline, listing=listing)
    except (OSError, ReapRefused):
        return False
    return not hit


REAP_PACKAGE_TREES = ("node_modules", "site-packages", "dist-packages", ".venv", "venv", "__pycache__", ".pnpm-store", "bower_components")
REAP_SECRET_SUFFIXES = (".p8", ".p12", ".pem", ".pfx", ".cer", ".crt", ".key", ".csr", ".jks", ".keystore", ".p7b", ".p7c",
                        ".mobileprovision", ".ovpn", ".ppk", ".pkg", ".dmg", ".ipa", ".xcarchive", ".app", ".sig", ".asc")
REAP_SECRET_NAMES = re.compile(r"(?:id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?|known_hosts|authorized_keys|\.?netrc|\.?npmrc|\.?pypirc|"
                               r"\.?htpasswd|auth\.json|credentials?(?:\.[a-z]+)?|.*service[-_ ]?account.*\.json|.*adminsdk.*\.json|"
                               r"\.env.*|\.dev\.vars.*|keychain.*|.*\.keychain(?:-db)?)", re.I)


def reap_no_secret_material(path: str, deadline: float | None = None) -> bool:
    """True when nothing below the folder is key, credential, signing or release material. Unlike reap_no_retained_names
    this ignores words that only sound like a record ("tokenizer", "report.py", "runtime.js") and anything inside an
    installed package tree (a bundled CA file in a virtualenv is public). Used only for a job that finished past its
    expiry window (2026-10-29: 5.7 GB of expired dependency and download folders were kept for names like those).
    A walk that cannot complete, or that runs past `deadline` (monotonic; default none), keeps the folder."""
    hit = []
    def listing(rel, names):
        parts = {reap_fold(p) for p in Path(rel).parts} if rel else set()
        if parts & set(REAP_PACKAGE_TREES):
            return
        for name in names:
            low = name.lower()
            if low.endswith(REAP_SECRET_SUFFIXES) or REAP_SECRET_NAMES.fullmatch(name):
                hit.append(name)
                return
    try:
        reap_fd_walk(path, lambda rel, name, info, level, device: True, REAP_WALK_ENTRIES, deadline, listing=listing)
    except (OSError, ReapRefused):
        return False
    return not hit


def reap_item_retention(item: dict, prove: bool = True) -> str:
    """A marker decides; without one, `disposable` is derived only in the three self-cleaning cases (see REAP_DERIVED_KINDS).

    `prove` is the caller's own budget in one flag: a listing whose budget is spent asks for the retention without the
    idle proof, so an agent-scratch folder is kept unproven (a marker still decides) instead of being walked again."""
    item.pop("retentionFrom", None)
    above = reap_item_marker_above(item)  # before every exception below: no window, tag or marker of its own outranks a marked parent
    if above:
        item["retentionFrom"] = above[1]
        return above[0]
    item.pop("unsavedWindow", None)  # re-derived below, every time: set only while the shorter unsavedArchiveDays window alone allows it
    if item.get("class") == "job-cache-subdir" and marked_evidence_keep(os.path.basename(item["path"])):
        return "evidence"
    if reap_marked_evidence_item(item):
        return REAP_DISPOSABLE
    if reap_fixture_expired(item):
        # A finished job's fixtures folder is disposable test scaffolding, never evidence (J-4302 kept 14.7 GB of model weights
        # under a job-level evidence marker): after evidenceExpiryDays only its own marker keeps it. Every other gate still applies.
        for held in (item["path"], item["root"]):  # the fixtures folder's own marker, or a job marker that is not the evidence class
            own = reap_cache_retention(held)
            if own not in ("unmarked", REAP_DISPOSABLE) and not (held == item["root"] and own == "evidence"):
                return own
        return REAP_DISPOSABLE if reap_no_secret_material(item["path"]) else "ambiguous"
    cache_worktree = item.get("class") == "job-clone-regenerable" and item.get("ownership") == REAP_CACHE_WORKTREE
    if cache_worktree:
        # Derived output of a worktree in a job's cache folder: the worktree's own folder (and the one it sits in) decides first, so a
        # marker or a record-named folder keeps it, exactly as it keeps the folder itself.
        if not item.get("owner") or not reap_inside(item["path"], reap_canon(reap_cache_root() / item["owner"])) \
                or marked_evidence_keep(os.path.basename(item["root"])):
            return "evidence"
        kept = reap_cache_retention(item["root"])
        if kept not in ("unmarked", REAP_DISPOSABLE):
            return kept
    if (item.get("class") in ("job-cache-subdir", "job-derived-output") or cache_worktree) and item.get("owner") \
            and reap_inside(item.get("link") or item["path"], reap_canon(reap_cache_root() / item["owner"])):
        parent = reap_cache_retention(str(reap_cache_root() / item["owner"]))
        if parent not in ("unmarked", REAP_DISPOSABLE):
            if parent == "evidence" and reap_evidence_marker_void(item["owner"]):
                return REAP_DISPOSABLE
            return parent  # an explicit preserving job-folder marker applies to every child
    if item.get("class") == "job-derived-output":
        for parent in (item.get("source"), item["root"]):
            if not parent:
                return "ambiguous"
            kept = reap_cache_retention(parent)
            if kept not in ("unmarked", REAP_DISPOSABLE):
                return kept
        parent = os.path.dirname(item["path"])
        while reap_inside(parent, item["root"]):
            kept = reap_cache_retention(parent)
            if kept not in ("unmarked", REAP_DISPOSABLE):
                return kept
            if parent == item["root"]:
                break
            parent = os.path.dirname(parent)
    found = reap_cache_retention(item["path"])
    if found == REAP_DISPOSABLE and item.get("class") == "job-cache-subdir" and not reap_no_retained_names(item["path"], reap_name_scan_deadline()):
        # A disposable marker never authorizes removing key material: a retained credential, key or record name inside
        # the folder keeps it, exactly as for an unmarked folder.
        return "ambiguous"
    if found == REAP_DISPOSABLE and reap_scoped_derived(item):
        # a disposable marker on the dir decides retention, but never lifts the structural fences of a worktree's or checkout's derived dir:
        # Cargo's own mark, placement, and the dist allowlist and pressure rule (0.20.2 R3: the marker used to return before them)
        fence = reap_scoped_fence(item, deadline=reap_scoped_deadline())
        if fence:
            item["quietReason"] = fence
            return "unmarked"
        item.pop("quietReason", None)
    if found != "unmarked":
        return found
    cls = item.get("class")
    if (os.path.basename(item["path"]) == "target" and cls in ("job-derived-output", "job-clone-regenerable", "job-cache-subdir", "scratch-regenerable")) \
            or reap_standalone_target(item):
        # Cargo's release profile can contain either rebuildable binaries or retained signed releases.
        # Neither the target name, cache tag nor a parent disposable marker resolves that ambiguity.
        if reap_target_release_bearing(item["path"]) and not reap_target_release_superseded(item["path"]):
            return "release-runtime-rollback"
    if cls == "job-derived-output" and item.get("kind") in REAP_OUTPUT_KINDS \
            and os.path.basename(item["path"]) == item["kind"]:
        if item.get("ownership") == "detached-job-output":
            # A sibling's name alone cannot turn arbitrary cache data into compiler output.
            # Explicit disposable markers already returned above; otherwise require the tool's cache tag.
            return REAP_DISPOSABLE if item["kind"] == "target" and reap_cachedir_tagged(item["path"]) else "unmarked"
        return REAP_DISPOSABLE
    if reap_scoped_derived(item) and cls == "job-clone-regenerable":
        item.pop("quietReason", None)
        fence = reap_scoped_fence(item, deadline=reap_scoped_deadline())
        if fence:
            item["quietReason"] = fence
            return "unmarked"
        return REAP_DISPOSABLE
    if cls == "job-clone-regenerable" and item.get("kind") in REAP_DERIVED_KINDS \
            and os.path.basename(item["path"]) == item.get("kind"):
        return REAP_DISPOSABLE
    if cls == "job-cache-subdir" and reap_fold(os.path.basename(item["path"])) not in EVIDENCE_KEEP_DIRS and item.get("owner") \
            and reap_cache_retention(str(reap_cache_root() / item["owner"])) in ("unmarked", REAP_DISPOSABLE):  # only a preserving parent marker keeps it all
        if (reap_cachedir_tagged(item["path"]) or reap_standalone_target(item) or reap_scratch_expired(item["owner"])) and reap_no_retained_names(item["path"], reap_name_scan_deadline()):
            return REAP_DISPOSABLE
        if reap_scratch_expired(item["owner"]) and reap_no_secret_material(item["path"], reap_name_scan_deadline()):
            return REAP_DISPOSABLE
        if reap_job_unsaved_window(item["owner"]) and reap_no_retained_names(item["path"], reap_name_scan_deadline()):
            item["unsavedWindow"] = True  # reap_item_strict keeps the folder unless unsaved git work is what is left (archived first)
            return REAP_DISPOSABLE
    if cls == "scratch-regenerable":
        item.pop("quietReason", None)
        if found != "unmarked" or item.get("kind") not in REAP_PRESSURE_KINDS or os.path.basename(item["path"]) != item.get("kind"):
            return found
        fence = reap_scoped_fence(item, pressure=False, deadline=reap_scoped_deadline())
        if fence:
            item["quietReason"] = fence
            return found
        if not reap_scratch_pressure_on():
            item["quietReason"] = "below-pressure-threshold"
            return found
        if not prove:
            return REAP_DISPOSABLE  # a listing only claims it; the deleting pass re-derives with the quiet proof
        quiet = reap_scratch_regen_quiet(item)
        if quiet is None:
            return REAP_DISPOSABLE
        item["quietReason"] = quiet
        return found
    if cls == "agent-scratch":
        # A marker decides; only an unmarked folder is judged by its own idle proof, and the proof (its reason, its counts
        # and the budget it spent) rides on the item, so the receipt says why the folder stayed instead of naming an
        # unmarked folder and nothing else.
        if found == "unmarked":
            hint = item.pop("idleProofHint", None)  # a remembered proof of the listing, used once: every later look walks afresh
            if isinstance(hint, dict):
                item["idleProof"], proof = hint, hint
            elif not prove:
                item["idleProof"] = {"idle": False, "reason": "budget-time-exceeded", "detail": "listing-budget-exhausted",
                                     "entries": 0, "bytes": 0, "newest": None, "elapsed": 0.0,
                                     "budget": {**reap_scratch_idle_budget(), "seconds": 0.0}}
                return found
            else:
                proof = reap_scratch_idle_proof(item["path"], seconds=reap_scratch_proof_seconds(item))
                item["idleProof"] = proof
            if proof["idle"]:
                return REAP_DISPOSABLE
            if proof.get("unsavedIdle") and reap_unsaved_days():
                item["unsavedWindow"] = True  # quiet for unsavedArchiveDays only: removable solely after its unsaved git work is archived
                return REAP_DISPOSABLE
        else:
            item.pop("idleProof", None)  # a marker decides: the listing's idle proof says nothing about this folder
        return found  # unmarked: no marker; the idle proof in the receipt says what kept it
    if cls == "release-evidence" and reap_release_evidence_superseded(os.path.basename(item["path"])):
        return REAP_DISPOSABLE
    if cls == "job-clone-root" and item.get("kind") == "clone" and reap_clone_expired(item.get("jobs") or [], item["path"]):
        return REAP_DISPOSABLE
    if cls == "job-clone-regenerable" and item.get("kind") == "dist" and os.path.basename(item["path"]) == "dist" \
            and reap_clone_expired(item.get("jobs") or [], item["root"], concluded=False):
        return REAP_DISPOSABLE  # dist can hold a release while its job may still ship; not once every job finished cloneExpiryDays ago
    if cls == "job-archive" and reap_archive_expired(item["path"]):
        return REAP_DISPOSABLE
    if found == "unmarked":
        reap_name_fence(item)  # a structural fence that is the reason it stays is named, never only the bare class
    return found


REAP_ARCHIVE_KIND = "trimreaper-archive"   # the manifest kind this engine writes
REAP_ARCHIVE_KINDS = (REAP_ARCHIVE_KIND, "ut-overseer-reap-archive")  # and every kind it reads: archives written before 0.14.0 keep working
REAP_ARCHIVE_SOLE = "sole-copy-since.json"   # written into an archive the moment its clone starts to be removed (never before)
REAP_ARCHIVE_SCRATCH = "scratch-protected-copy.json"  # permanent retention even if the large manifest becomes unreadable


def reap_archive_read_small(path: str, limit: int) -> bytes | None:
    """One small file of an archive folder, never followed and never larger than `limit` (None when absent, unreadable or larger)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        return os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)


def reap_archive_sole_since(path: str) -> float | None:
    """When this archive became the only copy of its clone (the clone's removal began), from the archive's own record."""
    data = reap_archive_read_small(os.path.join(path, REAP_ARCHIVE_SOLE), 4096)
    try:
        since = json.loads(data).get("soleCopySince") if data else None
    except (ValueError, AttributeError):
        return None
    return float(since) if isinstance(since, (int, float)) and not isinstance(since, bool) else None


def reap_archive_clone_of(path: str) -> str | None:
    """The folder this archive was made from (its manifest's `path`); None when there is no readable manifest to say."""
    data = reap_archive_read_small(os.path.join(path, "manifest.json"), 64 * 2 ** 20)
    try:
        clone = json.loads(data).get("path") if data else None
    except (ValueError, AttributeError):
        return None
    return clone if isinstance(clone, str) and os.path.isabs(clone) else None


def reap_archive_mark_sole(path: str, clone: str, run: str | None, observed: bool = False) -> float | None:
    """Record that the archive at `path` is the only copy of `clone` from now on. A valid record already there stands (the first
    one counts); an empty or corrupt one is as good as none and is replaced. Written to a private temporary file and renamed into
    place, so a crash never leaves a half-written record. `observed` marks a legacy archive found after its clone was already
    gone. Returns the time recorded, None if not written."""
    existing = reap_archive_sole_since(path)
    if existing is not None:
        return existing
    stamp = now()
    data = json.dumps({"soleCopySince": stamp, "at": iso(), "clone": clone, "run": run, "observed": observed}, sort_keys=True).encode()
    final, temporary = os.path.join(path, REAP_ARCHIVE_SOLE), os.path.join(path, f".{REAP_ARCHIVE_SOLE}.tmp-{os.getpid()}")
    try:
        os.unlink(temporary)  # a leftover of a crashed earlier write by this process id
    except OSError:
        pass
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None
    try:
        try:
            if os.write(fd, data) != len(data):
                raise OSError(errno.EIO, "short write")
            reap_durable(fd)
        finally:
            os.close(fd)
        os.rename(temporary, final)
        dfd = os.open(path, REAP_DIR_FLAGS)
        try:
            reap_durable(dfd)
        finally:
            os.close(dfd)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return reap_archive_sole_since(path)
    return stamp


def reap_archive_scratch(path: str) -> bool:
    if os.path.lexists(os.path.join(path, REAP_ARCHIVE_SCRATCH)):
        return True  # presence alone preserves; never follow it or weaken retention on a damaged record
    data = reap_archive_read_small(os.path.join(path, "manifest.json"), 64 * 2 ** 20)
    try:
        manifest = json.loads(data) if data else None
        return isinstance(manifest, dict) and manifest.get("class") == "agent-scratch" and manifest.get("scratchUnsaved") is not True
    except (ValueError, TypeError):
        return False


def reap_archive_expired(path: str) -> bool:
    """The archive has been the only copy of its clone for at least archiveExpiryDays: counted from the clone's removal (its
    `sole-copy-since.json`), never from when the archive was written, so a removal that was refused and retried cannot shorten
    the time. While the clone still exists, or a legacy archive's removal time is not recorded yet (the tick records it), it does
    not expire. Only an archive with no readable manifest to ask falls back to its own folder's mtime."""
    if reap_archive_scratch(path):
        return False  # protected scratch copies have no automatic expiry, including when they are the sole copy
    if os.path.basename(os.path.dirname(path)) == REAP_ARCHIVE_CLEAN_OWNER:
        return reap_clean_archive_expired(path)
    days = reap_policy().get("archiveExpiryDays", 30)
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return False
    try:
        since = reap_archive_sole_since(path)
        if since is None:
            clone = reap_archive_clone_of(path)
            if clone is not None:
                return False
            since = os.lstat(path).st_mtime
        return now() - since >= days * 86400
    except OSError:
        return False


REAP_ARCHIVE_CLEAN_OWNER = "clean-worktrees"   # the clean pass's archive owner folder (clean.CLEAN_ARCHIVE_OWNER)


REAP_ARCHIVE_SEEN = "expiry-clock.json"   # when the reaper first counted a clean-worktrees archive toward cleanWorktreeArchiveExpiryDays


def reap_clean_archive_expired(path: str) -> bool:
    """A clean-pass archive (an unsaved worktree no job owned) expires only when the operator opted in with
    cleanWorktreeArchiveExpiryDays (0 = never, the default), counted from the LATER of its sole-copy time and the first pass
    that counted it, so turning the key on never expires an old archive at once. The clock is written by
    reap_archive_stamp_legacy (deleting passes only); an archive whose clone still exists never expires."""
    days = reap_policy().get("cleanWorktreeArchiveExpiryDays", 0)
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return False
    try:
        since = reap_archive_sole_since(path)
        clone = reap_archive_clone_of(path)
        if since is None or clone is None or os.path.lexists(clone):
            return False
        data = reap_archive_read_small(os.path.join(path, REAP_ARCHIVE_SEEN), 4096)
        seen = json.loads(data).get("since") if data else None
        if not isinstance(seen, (int, float)) or isinstance(seen, bool):
            return False
        return now() - max(since, float(seen)) >= days * 86400
    except (OSError, ValueError, AttributeError):
        return False


def reap_clean_archive_start_clock(path: str) -> bool:
    """While the operator opts in, record once when expiry started counting for a clean-pass archive. While the key is 0 any
    clock is removed, so turning it on again later restarts the count instead of expiring old archives at once."""
    clock = os.path.join(path, REAP_ARCHIVE_SEEN)
    days = reap_policy().get("cleanWorktreeArchiveExpiryDays", 0)
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        try:
            os.unlink(clock)
        except OSError:
            pass
        return False
    if os.path.lexists(clock):
        return False
    data = json.dumps({"since": now(), "at": iso()}).encode()
    temporary = os.path.join(path, f".{REAP_ARCHIVE_SEEN}.tmp-{os.getpid()}")
    try:
        os.unlink(temporary)
    except OSError:
        pass
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            if os.write(fd, data) != len(data):
                raise OSError(errno.EIO, "short write")
            reap_durable(fd)
        finally:
            os.close(fd)
        os.rename(temporary, clock)
        dfd = os.open(path, REAP_DIR_FLAGS)
        try:
            reap_durable(dfd)
        finally:
            os.close(dfd)
        return True
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return False


def reap_archive_owner_name(name: str) -> bool:
    return bool(re.fullmatch(r"J-\d{4,5}", name)) or name in (REAP_ARCHIVE_CLEAN_OWNER, REAP_ARCHIVE_UNSAVED_OWNER)


def reap_archive_items() -> list[dict]:
    """Every archive the reaper wrote: <archive root>/<J-NNNN or clean-worktrees>/<name>. Names only; symlinks are not items.
    The clean pass archives unsaved worktrees under `clean-worktrees`; they expire only with cleanWorktreeArchiveExpiryDays."""
    root, items = reap_archive_root(), []
    try:
        jobs = sorted(os.scandir(root), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    for job in jobs:
        if not reap_archive_owner_name(job.name) or job.is_symlink() or not job.is_dir(follow_symlinks=False):
            continue
        try:
            entries = sorted(os.scandir(job.path), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue  # a staging folder (.partial-*) is the reaper's own unfinished write, never an item
            item = {"path": reap_canon(entry.path), "root": reap_canon(job.path), "owner": job.name, "jobs": [job.name],
                    "class": "job-archive", "kind": "archive", "ownership": "reaper-archive"}
            items.append({**item, "retention": reap_item_retention(item)})
    return items


REAP_PARTIAL_SECONDS = 86400   # a `.partial-*` staging folder this old is the leftover of a crashed archive


def reap_archive_job_dirs() -> list:
    root = reap_archive_root()
    try:
        return [e for e in sorted(os.scandir(root), key=lambda e: e.name)
                if reap_archive_owner_name(e.name) and not e.is_symlink() and e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def reap_archive_clean_partials() -> int:
    """Staging folders (`.partial-*`) older than a day in EVERY job folder of the archive root, whatever job is being reaped: the
    reaper's own unfinished writes of a crashed archive, never an item and never a saved archive. Returns how many went."""
    cleaned = 0
    for job in reap_archive_job_dirs():
        try:
            entries = sorted(os.scandir(job.path), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.name.startswith(".partial-") or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                if now() - os.lstat(entry.path).st_mtime > REAP_PARTIAL_SECONDS and not reap_marker_keeps(entry.path, inside=True):
                    shutil.rmtree(entry.path, ignore_errors=True)
                    cleaned += 0 if os.path.lexists(entry.path) else 1
            except OSError:
                continue
    return cleaned


def reap_archive_supersede(job_dir: str, final: str, clone: str, job: str) -> int:
    """After the archive at `final` verified: the older archives of the SAME clone (same job folder, the manifest names the same job
    and folder) are superseded and go, so a re-run does not leave one archive per attempt that never expires while the clone exists.
    Never `final`, never the only verified archive, never one that already became a clone's sole copy (it holds a removed
    incarnation of that path), never anything whose manifest does not say it is this clone's. Returns how many were removed."""
    manifest = reap_archive_read_small(os.path.join(final, "manifest.json"), 64 * 2 ** 20)
    try:
        newest = os.lstat(final).st_mtime
        current = json.loads(manifest) if manifest else None
    except (OSError, ValueError):
        return 0
    if not isinstance(current, dict) or current.get("kind") not in REAP_ARCHIVE_KINDS or current.get("path") != clone or current.get("job") != job:
        return 0  # the successor must itself be a readable archive of this clone, or nothing is superseded
    removed = 0
    try:
        entries = sorted(os.scandir(job_dir), key=lambda e: e.name)
    except OSError:
        return 0
    for entry in entries:
        if entry.name.startswith(".") or entry.path == final or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            info = os.lstat(entry.path)
            data = reap_archive_read_small(os.path.join(entry.path, "manifest.json"), 64 * 2 ** 20)
            older = json.loads(data) if data else None
            if info.st_uid != os.getuid() or info.st_mtime >= newest or not isinstance(older, dict) \
                    or older.get("kind") not in REAP_ARCHIVE_KINDS or older.get("path") != clone or older.get("job") != job \
                    or older.get("class") == "agent-scratch" or reap_archive_scratch(entry.path) or reap_archive_sole_since(entry.path) is not None \
                    or reap_marker_keeps(entry.path, inside=True):
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
            if not os.path.lexists(entry.path):
                removed += 1
                reap_archive_pins_release(older)  # superseded: its thin pins end with it (the successor holds its own)
        except (OSError, ValueError):
            continue
    return removed


# ---- archive before removal: what it saves and how it is proved ---------------------------------------------------------------
# One archive per refused item: <archive root>/<job>/<name>-<stamp>-<run>/ holding
#   manifest.json   job, folder, the refusal it settles, per repository HEAD, branch, remotes (credentials masked), every saved tip
#                   and where it came from, the bundle and every archived file with its sha256, what was left out and why
#   repo-<n>.bundle per repository whose metadata gate passes: every ref, HEAD, reflog, stash and unreachable commit that no
#                   remote-tracking ref holds (a linked worktree: its own HEAD and HEAD reflog; branches stay in the main repository)
#   files.tar.gz    every file git does not hold unchanged: modified, untracked, ignored data, and the whole of a stray Git
#                   directory or of a repository git cannot be trusted to read (its .git included)
# Left out, named in the manifest: regenerable output (REAP_ARCHIVE_SKIP, and ignored CLONE_IGNORED_OK folders), protected names
# (never entered or copied: they go with the folder under cloneProtectedCopies=remove) and evidence files past evidenceExpiryDays.
# Built in a `.partial-*` folder, verified (`git bundle verify`, every saved tip reachable from the bundle heads or a remote-tracking
# ref, every tar member's sha256 against the manifest) and only then renamed into place; nothing is removed unless that passed.
REAP_ARCHIVE_SPACE_MARGIN = 2 ** 30    # free bytes an archive must leave on the volume besides its own input
REAP_ARCHIVE_LIST_MAX = 5000           # left-out entries the manifest names one by one (the rest are counted)


def reap_archive_on() -> bool:
    return reap_policy().get("cloneArchive", "archive") == "archive"


def reap_jobs_finished_before(ids: list, seconds: float, concluded: bool = True) -> bool:
    """Every job named finished (done/failed/cancelled, or interrupted with a durable continuation) at least `seconds` ago."""
    ids = [i for i in ids if i]
    if not ids:
        return False
    with db() as conn:
        found = [row(conn, "SELECT * FROM jobs WHERE id=?", (i,)) for i in ids]
        for job in found:
            if not job:
                return False
            clock = reap_job_finished_clock(conn, job)
            if not clock or (now() - clock < seconds and not (concluded and reap_job_concluded(conn, job))):
                return False
    return True


def reap_job_concluded(conn, job: dict) -> bool:
    """`concludedExpiry` (default on): a job whose work is conclusively over needs no waiting window. Its folders (worktrees, clones,
    cache subfolders) age out at once instead of after cloneExpiryDays / evidenceExpiryDays, which kept 30 GB of finished jobs'
    worktrees on a 90%-full disk (0.24.0). Concluded means all of: the job is done, failed or cancelled (an interrupted job only through
    its finished continuation chain); it settled (REAP_SETTLE_SECONDS); its worker terminal has a `closed` cleanup record (written once a
    verifier accepted or rejected the job, or the job ended and its worker was closed through the guarded cleanup; a job with no
    terminal never earns this shortcut); and its continuation chain has no live job. Every other gate still runs on every folder
    (holders, claims, pins, retention markers, protected names, git proofs; unsaved work is archived first)."""
    if not reap_policy().get("concludedExpiry", True):
        return False
    clock = reap_job_finished_clock(conn, job)
    if not clock or now() - clock < REAP_SETTLE_SECONDS:
        return False
    terminal = job.get("terminal_id")
    if not terminal:
        return False
    record = row(conn, "SELECT * FROM cleanup_records WHERE terminal_id=?", (terminal,))
    if not record or record.get("status") != "closed":
        return False
    recorded = record.get("recorded_at")
    if not isinstance(recorded, (int, float)) or isinstance(recorded, bool) or now() - recorded < REAP_SETTLE_SECONDS:
        return False  # the close itself must have settled too, not only the finish
    if "job_id" in record and record.get("job_id") != job["id"]:
        return False  # the terminal's record is another job's, or names none: it says nothing about this one
    if "source" in record:
        # A host that records why a worker was closed must name the reasons that mean the work is over and accepted (a verifier's
        # acceptance, a read-only finish). Anything else (a rejection with a finding still open, a deferred review, a parked worker)
        # keeps the ordinary windows, and so does a missing or malformed allowlist: fail closed (0.24.2).
        allowed = reap_policy().get("concludedSources")
        if not isinstance(allowed, list) or not allowed or not all(isinstance(p, str) and p for p in allowed):
            return False
        source = str(record.get("source") or "")
        if not source.startswith(tuple(allowed)):
            return False
        if source.startswith("verifier:") and not reap_verifier_accepted(conn, source, job_id=job["id"]):
            return False
    if reap_chain_clock(conn, job) is None:
        return False
    # A job that is not yet finished and names this one as what it continues, repairs or depends on may still read this job's
    # folders (J-4657 repairing J-4590): the shortcut waits for it. The ordinary windows are unchanged.
    for other in rows(conn, "SELECT id, status, meta FROM jobs WHERE status NOT IN ('done','failed','cancelled')"):
        meta = job_meta(other)
        depends = meta.get("dependsOn")
        named = [meta.get("continuationOf"), meta.get("repairFor"), *(depends if isinstance(depends, list) else [depends])]
        if job["id"] in [n for n in named if isinstance(n, str)]:
            return False
    return True


REAP_RELEASE_OUTPUT_DIRS = ("dist", "out", "build", "release", "releases", "unz")


def reap_release_output_inside(root: str) -> bool:
    """True when a clone holds output that may be a release still to ship: a dist/out/build/release folder (at the top or one level
    down, as in a workspace package) that is not provably plain web output, or a release-bearing Cargo target. Names and metadata
    only; anything unreadable counts as release output (keeps the clone)."""
    try:
        found, incomplete = reap_scan_clone(root)
        if incomplete:
            return True  # a scan that did not finish cannot prove there is no release output
        folders = {path for path, _ in found}
        tops = [root] + [os.path.join(root, n) for n in os.listdir(root) if not n.startswith(".") and os.path.isdir(os.path.join(root, n))
                         and not os.path.islink(os.path.join(root, n))][:200]
        for top in tops:
            for name in REAP_RELEASE_OUTPUT_DIRS + ("target",):
                folder = os.path.join(top, name)
                if os.path.isdir(folder) and not os.path.islink(folder):
                    folders.add(folder)
        for folder in sorted(folders):
            name = os.path.basename(folder)
            if name == "target":
                if reap_target_release_bearing(folder) and not reap_target_release_superseded(folder):
                    return True
            elif name in REAP_RELEASE_OUTPUT_DIRS and reap_dist_keep_reason(folder) is not None:
                return True
    except (OSError, ReapRefused):
        return True
    return False


REAP_VERIFIER_ACCEPTED = re.compile(r"(?i)^\s*(?:verified|accepted)\b")
REAP_JOB_TOKEN = re.compile(r"\bJ-\d{4,6}\b")


def reap_verifier_accepted(conn, source: str, job_id: str | None = None) -> bool:
    """A `verifier:<job> ...` cleanup source counts as acceptance only once that verifier job is done and its own summary leads with
    an acceptance (verified:/accepted:). A verifier records before it reports, so a running one, one that later reported a rejection,
    one bound to a different target job, or one this store does not know proves nothing."""
    parts = source.split(":", 1)[1].split() if ":" in source else []
    if not parts:
        return False
    verifier_id = parts[0]
    try:
        verifier = row(conn, "SELECT * FROM jobs WHERE id=?", (verifier_id,))
    except sqlite3.Error:
        return False
    if not verifier or verifier.get("status") != "done":
        return False
    summary = str(verifier.get("summary") or "")
    if not REAP_VERIFIER_ACCEPTED.match(summary) or re.search(r"(?i)\brejected\b", summary[:200]):
        return False
    if job_id:
        meta = job_meta(verifier)
        for key in ("targetJob", "target_job", "verifies"):
            named = meta.get(key)
            if isinstance(named, str) and named.strip() and named.strip() != job_id:
                return False
        mentioned = {
            tok for tok in REAP_JOB_TOKEN.findall(f"{verifier.get('title') or ''}\n{summary}")
            if tok != verifier_id
        }
        if mentioned and job_id not in mentioned:
            return False
    return True


def reap_recent_unconcluded(conn, scope: str, ids: list, seconds: float) -> list[str]:
    """reap_recent_users, minus the later users that concluded (reap_job_concluded)."""
    out = []
    for job_id in reap_recent_users(scope, ids, seconds):
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job or not reap_job_concluded(conn, job):
            out.append(job_id)
    return out


def reap_scratch_unsaved_ready(item: dict) -> bool:
    """A scratch folder quiet for at least `unsavedArchiveDays` (newest change of its whole tree, from the idle proof, taken afresh
    when none rode along: a folder marked disposable has none) may have its unsaved git work archived. Off with the scratch
    protected-copy route (agentScratchProtectedCopies "archive" keeps its own, protected-only archive), and off while any part
    of the proof is unknown."""
    days = reap_unsaved_days()
    if not days or reap_scratch_protected(item["path"]):
        return False
    proof = item.get("idleProof")
    if not isinstance(proof, dict) or proof.get("newest") is None or not (proof.get("idle") or proof.get("unsavedIdle")):
        proof = reap_scratch_idle_proof(item["path"], seconds=reap_scratch_proof_seconds(item))
    newest = proof.get("newest")
    return bool(proof.get("idle") or proof.get("unsavedIdle")) and isinstance(newest, (int, float)) and now() - newest >= days * 86400


def reap_archive_eligible(item: dict) -> bool:
    """cloneArchive=archive, a whole clone or a job cache folder, and every job it is named for finished cloneExpiryDays ago."""
    if item.get("class") == "agent-scratch":
        return reap_scratch_unsaved_ready(item)
    days = reap_policy().get("cloneExpiryDays", 3)
    if not reap_archive_on() or item.get("class") not in ("job-clone-root", "job-cache-subdir") \
            or not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return False
    ids = item.get("jobs") or [item.get("owner")]
    if not reap_jobs_finished_before(ids, days * 86400):
        return False
    return item.get("class") != "job-clone-root" or not reap_recent_users(item["path"], ids, days * 86400)


def reap_archive_settles(item: dict, refusal: str, eligible: bool) -> dict:
    """The plan when archiving first settles this refusal; otherwise the refusal stands (raised again, unchanged). A git error is
    retried (the tick's backoff) until REAP_NONGIT_GRACE_DAYS past cloneExpiryDays, then the folder is archived as plain files.
    Object alternates are not an error here: the archive reads them (validated) and bundles what the clone itself holds."""
    head = refusal.split(":")[0]
    nongit = head.startswith(REAP_NONGIT) and refusal != "git-error:unsafe-metadata:object-alternates"
    if not eligible or not (head in REAP_ARCHIVABLE or head.startswith(REAP_NONGIT)):
        if reap_archive_on() and item.get("class") in ("job-clone-root", "job-cache-subdir") and (head in REAP_ARCHIVABLE or head.startswith(REAP_NONGIT)):
            raise ReapRefused(f"{refusal};archive-after-expiry")  # named: archived, then removed, once every job is past cloneExpiryDays
        raise ReapRefused(refusal)
    if nongit:
        days = reap_policy().get("cloneExpiryDays", 3) + REAP_NONGIT_GRACE_DAYS
        if not reap_jobs_finished_before(item.get("jobs") or [item.get("owner")], days * 86400):
            raise ReapRefused(f"{refusal};archive-after-retries:{days}d")
    return {"reason": refusal}


def reap_mask_url(url: str) -> str:
    """A remote URL without any credentials it carries (https://user:token@host -> https://***@host)."""
    return re.sub(r"(?<=://)[^/@\s]*@", "***@", url.strip())[:300]


def reap_read_pointer(path: str) -> str:
    """One small Git pointer file (gitdir, commondir), never followed and never larger than 4 KiB."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a file")
        return os.read(fd, 4096).decode("utf-8", "strict").strip()
    finally:
        os.close(fd)


def reap_archive_live_worktrees(common: str) -> list[str]:
    """Linked worktrees of this repository that may still exist: removing it would strand them, so the archive refuses
    (`linked-worktrees:<n>`) until they are reaped and pruned. An unreadable entry counts as existing, and so does one whose
    folder is missing: a moved or renamed worktree, or one on an unmounted volume, looks exactly like a deleted one. A missing
    folder is dead only when its entry is REAP_WORKTREE_STALE_DAYS old, is not locked and the folder's parent is mounted."""
    base = os.path.join(common, "worktrees")
    try:
        names = sorted(os.listdir(base))
    except FileNotFoundError:
        return []
    except OSError:
        raise ReapRefused("git-error:worktrees-unreadable")
    live = []
    for name in names:
        pointer_file = os.path.join(base, name, "gitdir")
        try:
            pointer = reap_read_pointer(pointer_file)
        except (OSError, UnicodeError):
            live.append(os.path.join(base, name))
            continue
        target = pointer if os.path.isabs(pointer) else os.path.join(base, name, pointer)
        if not pointer or os.path.lexists(target):
            live.append(os.path.dirname(target) if pointer else os.path.join(base, name))
            continue
        try:
            old = now() - os.lstat(pointer_file).st_mtime >= REAP_WORKTREE_STALE_DAYS * 86400
            mounted = os.path.isdir(os.path.dirname(os.path.dirname(target)))
            locked = os.path.lexists(os.path.join(base, name, "locked"))
        except OSError:
            old, mounted, locked = False, False, True
        if not (old and mounted) or locked:
            live.append(os.path.join(base, name))  # unknown: the repository stays until the entry is provably dead
    return live


def reap_archive_git_facts(repo: str) -> dict:
    """What one repository holds that no remote does, and which of its files git holds unchanged. Runs inside one gated
    session (object alternates allowed and validated). Raises ReapRefused on any git failure; `linked-worktrees` is final."""
    code, out = reap_git(repo, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    dirs = out.splitlines()
    if code != 0 or len(dirs) != 2:
        raise ReapRefused(f"git-error:rev-parse:{code}")
    gitdir, common = reap_canon(dirs[0]), reap_canon(dirs[1])
    linked = gitdir != common
    if not linked:
        live = reap_archive_live_worktrees(common)
        if live:
            raise ReapRefused(f"linked-worktrees:{len(live)}:{live[0][-80:]}")
    code, head = reap_git(repo, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    head = head.strip() if code == 0 and re.fullmatch(r"[0-9a-f]{40,64}", head.strip()) else None
    code, branch = reap_git(repo, "symbolic-ref", "-q", "--short", "HEAD")
    branch = branch.strip() if code == 0 else None
    code, out = reap_git(repo, "config", "--get-regexp", r"^remote\..*\.url$")
    remotes = {}
    for line in out.splitlines() if code == 0 else []:
        key, _, url = line.partition(" ")
        remotes[key[len("remote."):-len(".url")]] = reap_mask_url(url)
    code, out = reap_git(repo, "for-each-ref", "--format=%(objectname) %(objecttype) %(refname)")
    if code != 0:
        raise ReapRefused(f"git-error:for-each-ref:{code}")
    tips, refs, remote_refs, unbundled = {}, [], [], []
    def tip(sha, kind, source):
        entry = tips.setdefault(sha, {"type": kind, "from": []})
        if len(entry["from"]) < 8:
            entry["from"].append(source)
    if head:
        tip(head, "commit", "HEAD")
    for line in out.splitlines():
        sha, kind, name = (line.split(" ", 2) + ["", ""])[:3]
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            continue
        if name.startswith("refs/remotes/"):
            remote_refs.append((name, sha))
        elif linked:
            continue  # branches, tags and the stash live in the main repository and stay with it
        elif kind in ("commit", "tag"):
            refs.append({"ref": name, "sha": sha, "type": kind})
            tip(sha, kind, name)
        else:
            unbundled.append({"ref": name, "sha": sha, "type": kind})
    code, out = reap_git(repo, "reflog", "show", "--format=%H", "HEAD", "--") if linked else reap_git(repo, "rev-list", "--no-walk", "--reflog")
    if code != 0 and (linked or out.strip()):
        raise ReapRefused(f"git-error:reflog:{code}")
    for line in out.splitlines():
        if re.fullmatch(r"[0-9a-f]{40,64}", line.strip()):
            tip(line.strip(), "commit", "reflog")
    dangling = None
    if not linked:
        try:
            code, out = reap_git(repo, "fsck", "--connectivity-only", "--unreachable", "--no-reflogs", "--no-progress")
            dangling = 0 if code == 0 else f"unknown:fsck-exit-{code}"
            for line in out.splitlines() if code == 0 else []:
                parts = line.split()
                if len(parts) == 3 and parts[:2] == ["unreachable", "commit"]:
                    tip(parts[2], "commit", "unreachable")
                    dangling += 1
        except ReapRefused as refusal:  # unreachable commits are git garbage: an unknown count is recorded, never guessed
            dangling = f"unknown:{refusal}"
    negatives = "".join(f"^{sha}\n" for _, sha in remote_refs)
    unpushed = 0
    if tips:
        code, out = reap_git_input(repo, "".join(f"{sha}\n" for sha in tips) + negatives, "rev-list", "--count", "--stdin")
        if code != 0 or not out.strip().isdigit():
            raise ReapRefused(f"git-error:rev-list:{code}")
        unpushed = int(out)
    code, listing = reap_git(repo, "ls-files", "-v", "-z")
    if code != 0:
        raise ReapRefused(f"git-error:ls-files:{code}")
    tracked = {}
    for record in listing.split("\0"):
        if len(record) > 2 and record[1] == " ":
            tracked[record[2:]] = record[0]
    code, out = reap_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no", "--ignore-submodules=all")
    if code != 0:
        raise ReapRefused(f"git-error:status:{code}")
    changed, status_lines, records = set(), [], out.split("\0")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        changed.add(record[3:])
        status_lines.append(record[:2] + " " + record[3:])
        if "R" in record[:2] or "C" in record[:2]:  # -z: a rename or copy names its source in the next record
            if index < len(records):
                changed.add(records[index])
            index += 1
    clean = frozenset(path for path, tag in tracked.items() if tag == "H" and path not in changed)
    tracked_dirs = frozenset("/".join(Path(path).parts[:i]) for path in tracked for i in range(1, len(Path(path).parts)))
    code, out = reap_git(repo, "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=normal", "--ignore-submodules=all")
    if code != 0:
        raise ReapRefused(f"git-error:status-ignored:{code}")
    ignored_known, ignored_all, untracked = set(), set(), 0
    for record in out.split("\0"):
        if record.startswith("!! "):
            rel = record[3:].rstrip("/")
            if rel:
                ignored_all.add(rel)
            if rel and (rel.rpartition("/")[2] in CLONE_IGNORED_OK or rel.endswith(CLONE_IGNORED_SUFFIXES)):
                ignored_known.add(rel)
        elif record.startswith("?? "):
            untracked += 1
    lfs = None
    if not linked:  # a linked worktree shares the main repository's LFS store, which stays
        code, storage = reap_git(repo, "config", "--get", "lfs.storage")
        lfs = {"objects": os.path.isdir(os.path.join(common, REAP_LFS_DIR)) and not os.path.islink(os.path.join(common, REAP_LFS_DIR)),
               "storage": storage.strip()[:200] if code == 0 and storage.strip() else None}
    return {"gitDir": gitdir, "commonDir": common, "linked": linked, "head": head, "branch": branch, "remotes": remotes,
            "tips": tips, "remoteRefs": remote_refs, "refs": refs, "unbundled": unbundled, "unpushed": unpushed, "dangling": dangling,
            "clean": clean, "trackedFiles": frozenset(tracked), "trackedDirs": tracked_dirs, "ignoredKnown": frozenset(ignored_known),
            "ignoredAll": frozenset(ignored_all), "untracked": untracked, "statusLines": status_lines, "lfs": lfs}


def reap_archive_needs_save(unit: dict) -> bool:
    """A repository that holds anything a remote does not: a commit, a stash, a dirty tracked file or an untracked file."""
    return unit["kind"] == "git" and bool(unit["unpushed"] or unit["statusLines"] or unit["untracked"])


def reap_archive_protected(item: dict) -> bool:
    """Secret copies and local state (.env*, .dev.vars*, .wrangler, .vercel) of a whole clone are archived (owner-only) before
    cloneProtectedCopies=remove deletes them with the clone: nothing is irrecoverable."""
    return (item["class"] == "job-clone-root" and reap_policy().get("cloneProtectedCopies", "remove") == "remove") \
        or (item["class"] == "agent-scratch" and reap_scratch_protected(item["path"]))


def reap_archive_units(item: dict, repos: list, git_dirs: list) -> list[dict]:
    """What one archive saves: every repository found in the item (git when its metadata gate passes, else its files with its
    .git), every stray Git directory (whole), and for a whole clone its root (a plain folder when it holds no `.git`). A
    repository inside regenerable output (node_modules, dist, .cache, ...) is a unit when it holds anything no remote does
    (`forced`: the walk enters that output only on the way to it) and is dropped only when git proves it has nothing to lose; one
    git cannot read keeps the clone (`archive-failed:nested-repo-unreadable`). Bare repositories in regenerable output go whole
    with it (SwiftPM's .build holds its own bare package repositories)."""
    path, units = item["path"], []
    def regenerable(root):
        return root != path and any(part in REAP_ARCHIVE_SKIP for part in Path(root).relative_to(path).parts)
    for repo in sorted(set(repos)):
        nested = regenerable(repo)
        try:
            with reap_git_session(repo, allow_alternates=True):
                unit = {"root": repo, "kind": "git", **reap_archive_git_facts(repo)}
        except ReapRefused as refusal:
            if str(refusal).startswith("linked-worktrees"):
                raise
            if nested:
                raise ReapRefused(f"archive-failed:nested-repo-unreadable:{os.path.relpath(repo, path)[:120]}")
            units.append({"root": repo, "kind": "files", "gitError": str(refusal)})
            continue
        if nested and not reap_archive_needs_save(unit):
            continue
        unit["forced"] = repo != path and reap_archive_needs_save(unit)
        units.append(unit)
    for rel in sorted(set(git_dirs)):
        root = path if rel in (".", "") else os.path.join(path, rel)
        if not regenerable(root) and not any(u["root"] == root for u in units):
            units.append({"root": root, "kind": "git-dir"})
    if item["class"] == "job-clone-root" and not any(u["root"] == path for u in units):
        units.append({"root": path, "kind": "files"})
    return units


def reap_archive_evidence_why(unit: dict | None, in_unit: str | None, sub: str) -> str | None:
    """Why an old screenshot, recording or log may be dropped instead of saved; None when it is source. Git tracks it (here
    modified): never. Otherwise it must be genuine evidence: ignored by git, or untracked inside a known evidence folder
    (REAP_EVIDENCE_DIRS). An untracked file outside both (public/hero.png) is source and is archived whatever its age."""
    if unit is None:
        return None
    if unit["kind"] == "git":
        if in_unit in unit["trackedFiles"]:
            return None
        parts = Path(in_unit).parts
        if any("/".join(parts[:i]) in unit["ignoredAll"] for i in range(1, len(parts) + 1)):
            return "ignored"
    return "evidence-dir" if any(reap_fold(part) in REAP_EVIDENCE_DIRS for part in Path(sub).parts[:-1]) else None


def reap_scratch_entry(info) -> tuple:
    return (info.st_mode, info.st_dev, info.st_ino, info.st_nlink, info.st_uid, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0))


def reap_scratch_archive_collect(item: dict) -> dict:
    """Protected-only scratch archive, including templates and material below regenerable names.
    The same per-folder metadata bounds cover every descendant; the stamp covers even discarded source/output."""
    path = item["path"]
    if not reap_scratch_protected(path):
        raise ReapRefused("scratch-protected-archive-not-approved")
    budget = reap_scratch_idle_budget()
    deadline = time.monotonic() + budget["seconds"]
    secrets, seen, used, identities = [], set(), [0], {}
    stamp = hashlib.sha256()
    def visit(rel, name, info, level, device):
        reap_archive_remaining()
        if info.st_dev != device:
            raise ReapRefused("archive-crosses-device")
        if info.st_uid != os.getuid():
            raise ReapRefused("foreign-owner:" + rel)
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            seen.add(key)
            used[0] += info.st_blocks * 512
            if budget["bytes"] and used[0] > budget["bytes"]:
                raise ReapRefused("archive-too-large:idle-bytes")
        identities[rel] = reap_scratch_entry(info)
        stamp.update(repr((rel, info.st_mode, info.st_dev, info.st_ino, info.st_nlink, info.st_uid,
                           info.st_size, info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0))).encode("utf-8", "surrogateescape"))
        if any(reap_protected(p) for p in Path(rel).parts) and not stat.S_ISDIR(info.st_mode):
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise ReapRefused("protected-special-file:" + rel)
            secrets.append({"path": rel, "kind": "link" if stat.S_ISLNK(info.st_mode) else "file",
                            "dev": info.st_dev, "ino": info.st_ino, "uid": info.st_uid, "bytes": info.st_size if stat.S_ISREG(info.st_mode) else 0,
                            "mtimeNs": info.st_mtime_ns, "mode": stat.S_IMODE(info.st_mode)})
        return True
    reap_fd_walk(path, visit, budget["entries"], deadline=deadline, incomplete="archive-idle-budget-exceeded", scratch=True)
    return {"files": [], "protected": secrets, "skipped": [], "skippedCount": None, "expired": [], "stamp": stamp.hexdigest(),
            "scratchEntries": identities}


def reap_archive_collect(item: dict, units: list, evidence_cutoff: float | None, protected: bool = False, loose: bool = False) -> dict:
    """The files the archive copies, from one names-and-lstat walk of the item (descriptor-relative, never following a symlink,
    never entering another device). Each file belongs to the innermost unit holding it; content of a job cache folder outside
    every repository is disposable and is not copied. `protected` (a whole clone under cloneProtectedCopies=remove) also
    collects the protected names (.env*, .dev.vars*, .wrangler, .vercel) into their own list. `loose` (the unsaved-work route,
    which removes the folder at unsavedArchiveDays instead of the evidence window) also copies the files that belong to no
    repository, notes and non-git copies beside a dirty repository, outside regenerable output. `stamp` hashes the name, type,
    size and mtime of EVERY entry the walk saw, left-out folders and clean files included (never inside a repository's own .git:
    the tips cover it), so the last look before removal sees any change anywhere in the tree."""
    path, by_root = item["path"], {u["root"]: u for u in units}
    forced = [u["root"] for u in units if u.get("forced")]
    files, secrets, skipped, expired, listed, loose_count = [], [], [], [], 0, 0
    stamp = hashlib.sha256()
    top = os.lstat(path)
    device = top.st_dev
    def left_out(rel, why, size=None):
        if len(skipped) < REAP_ARCHIVE_LIST_MAX:
            skipped.append({"path": rel, "why": why, **({"bytes": size} if size is not None else {})})
    def leads_to_forced(absolute):
        return any(root == absolute or root.startswith(absolute + "/") for root in forced)
    def secret_entry(sub, info):
        return {"path": sub, "kind": "link" if stat.S_ISLNK(info.st_mode) else "file", "dev": info.st_dev, "ino": info.st_ino,
                "bytes": info.st_size if stat.S_ISREG(info.st_mode) else 0, "mtimeNs": info.st_mtime_ns, "mode": stat.S_IMODE(info.st_mode)}
    swept = 0
    def sweep_dir(fd, name, info, sub, level, secret):
        if info.st_dev != device:
            raise ReapRefused(f"archive-crosses-device:{sub[:80]}")
        if level + 1 > REAP_MAX_DEPTH:
            raise ReapRefused("archive-too-deep")
        child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
        try:
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ReapRefused("archive-identity-changed")
            sweep(child, sub, level + 1, secret)
        finally:
            os.close(child)
    def sweep(fd, rel, level, secret):
        """Names-only walk of a folder the archive leaves out (regenerable or ignored build output): ONLY protected names are kept
        (build/.env, out/.vercel/...), because the removal deletes them with the clone. A git directory is not entered (its unit
        bundles what no remote holds); an env template (.env.example) carries no secret and is only named."""
        nonlocal swept
        with os.scandir(fd) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            swept += 1
            if swept > REAP_WALK_ENTRIES:
                raise ReapRefused("archive-too-large:entries")
            if reap_is_git(name):
                continue
            sub, held = f"{rel}/{name}", secret or reap_protected(name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                sweep_dir(fd, name, info, sub, level, held)
            elif held and (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                if reap_env_template(sub):
                    left_out(sub, "env-template")
                    continue
                stamp.update(f"{sub}\0{stat.S_IFMT(info.st_mode)}\0{info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
                secrets.append(secret_entry(sub, info))
            elif held:
                left_out(sub, "special-file")
    def walk(fd, rel, level, unit, raw, narrow=False, secret=False):
        nonlocal listed, loose_count
        with os.scandir(fd) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            listed += 1
            if listed > REAP_ARCHIVE_MAX_FILES * 5:
                raise ReapRefused("archive-too-large:entries")
            sub = f"{rel}/{name}" if rel else name
            absolute = os.path.join(path, sub)
            hidden = reap_protected(name) and not (protected or secret)
            if hidden:
                left_out(sub, "protected")  # named only, never stat'ed, entered or copied (not a whole clone under =remove)
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            in_unit = os.path.relpath(absolute, unit["root"]) if unit else None
            own_git = unit is not None and unit["kind"] == "git" and reap_is_git(name) and os.path.dirname(absolute) == unit["root"]
            if not own_git:
                stamp.update(f"{sub}\0{stat.S_IFMT(info.st_mode)}\0{0 if stat.S_ISDIR(info.st_mode) else info.st_size}\0{info.st_mtime_ns}\n".encode("utf-8", "surrogateescape"))
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != device:
                    raise ReapRefused(f"archive-crosses-device:{sub[:80]}")
                child_unit, child_raw, child_narrow = unit, raw, False
                if absolute in by_root:
                    child_unit = by_root[absolute]
                    child_raw = child_unit["kind"] == "git-dir"
                    child_unit["visited"] = True
                elif own_git:
                    continue  # the repository's own metadata: its bundle holds what no remote does
                elif narrow and not leads_to_forced(absolute):
                    if protected:
                        sweep_dir(fd, name, info, sub, level, secret or reap_protected(name))
                    continue  # a sibling of the way to a nested repository: part of the output already named as left out
                elif narrow:
                    child_narrow = True
                elif not raw and name in REAP_ARCHIVE_SKIP and not (unit and unit["kind"] == "git" and in_unit in unit["trackedDirs"]):
                    if not leads_to_forced(absolute):
                        left_out(sub, "regenerable")
                        if protected:
                            sweep_dir(fd, name, info, sub, level, secret or reap_protected(name))
                        continue
                    left_out(sub, "regenerable-except-nested-repository")
                    child_narrow = True  # a repository with unsaved work lives below: only the way to it is entered
                elif not raw and unit and unit["kind"] == "git" and in_unit in unit["ignoredKnown"]:
                    if not leads_to_forced(absolute):
                        left_out(sub, "ignored-build-output")
                        if protected:
                            sweep_dir(fd, name, info, sub, level, secret or reap_protected(name))
                        continue
                    left_out(sub, "ignored-build-output-except-nested-repository")
                    child_narrow = True
                if level + 1 > REAP_MAX_DEPTH:
                    raise ReapRefused("archive-too-deep")
                child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
                try:
                    opened = os.fstat(child)
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise ReapRefused("archive-identity-changed")
                    walk(child, sub, level + 1, child_unit, child_raw, child_narrow, secret or reap_protected(name))
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                if narrow and protected and (secret or reap_protected(name)) and not reap_env_template(sub):
                    secrets.append(secret_entry(sub, info))  # a protected file on the way to a nested repository goes with the clone: kept
                    continue
                if own_git or narrow or (unit is None and not loose):
                    continue  # cache content outside every repository (unless `loose`); a linked worktree's own `.git` pointer; the way to a nested repository
                held = secret or reap_protected(name)
                if stat.S_ISREG(info.st_mode) and not held and reap_model_weight(name, info.st_size) \
                        and "fixtures" in {reap_fold(part) for part in (Path(path).name, *Path(sub).parts[:-1])}:
                    left_out(sub, "model-weight", info.st_size)  # a fixture's downloaded weights are never saved: they download again
                    continue
                if unit is not None and unit["kind"] == "git" and (in_unit in unit["clean"] or (in_unit in unit["ignoredKnown"] and not held)):
                    continue  # git holds it unchanged, or it is ignored build output
                if unit is None:
                    loose_count += 1  # a file of no repository, saved because the folder goes before its evidence window ends
                if not raw and not held and evidence_cutoff and stat.S_ISREG(info.st_mode) and evidence_name(name) and info.st_mtime <= evidence_cutoff:
                    why = reap_archive_evidence_why(unit, in_unit, sub)
                    if why:
                        expired.append({"path": sub, "bytes": info.st_size, "why": why})
                        continue
                (secrets if held else files).append({"path": sub, "kind": "link" if stat.S_ISLNK(info.st_mode) else "file", "dev": info.st_dev,
                                                     "ino": info.st_ino, "bytes": info.st_size if stat.S_ISREG(info.st_mode) else 0,
                                                     "mtimeNs": info.st_mtime_ns, "mode": stat.S_IMODE(info.st_mode)})
            else:
                left_out(sub, "special-file")
    fd = os.open(path, REAP_ROOT_FLAGS)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (top.st_dev, top.st_ino):
            raise ReapRefused("archive-identity-changed")
        root_unit = by_root.get(path)
        if root_unit:
            root_unit["visited"] = True
        walk(fd, "", 0, root_unit, bool(root_unit and root_unit["kind"] == "git-dir"))
    except OSError as error:
        raise ReapRefused("archive-scan-unreadable:" + reap_named(error))
    finally:
        os.close(fd)
    return {"files": files, "protected": secrets, "skipped": skipped, "skippedCount": None, "expired": expired, "stamp": stamp.hexdigest(),
            "looseFiles": loose_count}


class _ReapHashingReader:
    """The bytes tarfile copies, hashed on the way through."""
    def __init__(self, handle):
        self.handle, self.digest, self.count = handle, hashlib.sha256(), 0

    def read(self, size=-1):
        data = self.handle.read(size)
        self.digest.update(data)
        self.count += len(data)
        return data


def reap_archive_readlink(path: str, entry: dict) -> str:
    parent = reap_open_nofollow(os.path.dirname(path))
    try:
        name = os.path.basename(path)
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if "uid" in entry and before.st_uid != entry["uid"]:
            raise ReapRefused("foreign-owner:" + entry["path"][:80])
        target = os.readlink(name, dir_fd=parent)
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISLNK(before.st_mode) or before != after or (before.st_dev, before.st_ino, before.st_mtime_ns) != \
                (entry["dev"], entry["ino"], entry["mtimeNs"]):
            raise ReapRefused("archive-source-changed:" + entry["path"][:80])
        return target
    finally:
        os.close(parent)


def reap_archive_tar(path: str, files: list, target: str, level: int = 6) -> dict:
    """files.tar.gz of the collected files, each opened without following a symlink and checked against the walk's lstat."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as raw:
        with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=level, format=tarfile.PAX_FORMAT) as tar:
            for entry in files:
                reap_archive_remaining()  # the archive's own wall-clock bound
                absolute = os.path.join(path, entry["path"])
                member = tarfile.TarInfo(entry["path"])
                member.mtime, member.mode = entry["mtimeNs"] // 10 ** 9, entry["mode"]
                if entry["kind"] == "link":
                    member.type, member.linkname = tarfile.SYMTYPE, reap_archive_readlink(absolute, entry)
                    entry["sha256"] = hashlib.sha256(os.fsencode(member.linkname)).hexdigest()
                    tar.addfile(member)
                    continue
                source = reap_open_nofollow(absolute, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(source, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if "uid" in entry and info.st_uid != entry["uid"]:
                        raise ReapRefused("foreign-owner:" + entry["path"][:80])
                    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != \
                            (entry["dev"], entry["ino"], entry["bytes"], entry["mtimeNs"]):
                        raise ReapRefused("archive-source-changed:" + entry["path"][:80])
                    member.size = info.st_size
                    reader = _ReapHashingReader(handle)
                    tar.addfile(member, reader)
                    if reader.count != info.st_size:
                        raise ReapRefused("archive-source-changed:" + entry["path"][:80])
                    entry["sha256"] = reader.digest.hexdigest()
        raw.flush()
        reap_durable(raw.fileno())
    return {"file": os.path.basename(target), "sha256": reap_file_sha256(target), "bytes": os.lstat(target).st_size, "count": len(files),
            "inputBytes": sum(e["bytes"] for e in files)}


def reap_file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def reap_archive_verify_tar(target: str, files: list) -> None:
    """Every member, and only those, with the sha256 the manifest records (contents read back from the compressed archive)."""
    expected, seen = {e["path"]: e for e in files}, set()
    try:
        with tarfile.open(target, "r:gz") as tar:
            for member in tar:
                reap_archive_remaining()
                entry = expected.get(member.name)
                if entry is None or member.name in seen:
                    raise ReapRefused("archive-verify-failed:tar-unexpected-member")
                if member.issym():
                    digest = hashlib.sha256(os.fsencode(member.linkname)).hexdigest()
                elif member.isreg():
                    handle, digest = tar.extractfile(member), hashlib.sha256()
                    while chunk := handle.read(1 << 20):
                        digest.update(chunk)
                    digest = digest.hexdigest()
                else:
                    raise ReapRefused("archive-verify-failed:tar-member-type")
                if digest != entry.get("sha256"):
                    raise ReapRefused("archive-verify-failed:tar-sha256:" + member.name[:80])
                seen.add(member.name)
    except (OSError, tarfile.TarError, EOFError) as error:
        raise ReapRefused("archive-verify-failed:tar-unreadable:" + error.__class__.__name__)
    if seen != set(expected):
        raise ReapRefused("archive-verify-failed:tar-missing-members")


def reap_archive_git(gitdir: str, *args: str, data: str | None = None, timeout: float = 600) -> tuple[int, str]:
    """Git on the archive's own scratch repository (created here, never a job's): hooks, fsmonitor and global config off."""
    argv = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "--git-dir", gitdir, *args]
    return reap_probe(argv, timeout, reap_git_env(), data) if data is not None else reap_probe(argv, timeout, reap_git_env())


REAP_ARCHIVE_SECONDS = 900              # wall-clock bound of ONE archive: a longer one is refused (`archive-failed:time-limit`), never held on the tick
REAP_ARCHIVE_REFUSED_SECONDS = 86400    # a bundle refused for size, space or time is not attempted again for this long
REAP_ARCHIVE_BUNDLE_FACTOR = 1.1        # the bundle's estimated bytes are scaled by this before they are compared with the bounds
# A git step that fails on an unchanged folder fails again: remember it too, so it is named once and not retried every pass
# (2026-11-04: archive-failed:bundle-create:128 on the same five Champollion folders every cleanup pass).
REAP_ARCHIVE_REMEMBERED = ("archive-too-large:bundle", "archive-no-space:", "archive-failed:time-limit", "probe-timeout:",
                           "archive-failed:bundle-init:", "archive-failed:bundle-refs:", "archive-failed:bundle-create:",
                           "archive-verify-failed:bundle-verify:")
REAP_ARCHIVE_CLOCK = threading.local()


def reap_archive_remaining(cap: float = 600) -> float:
    """Seconds one git/tar step of the archive in progress may still take (at most `cap`); refuses once the archive's own budget is spent."""
    deadline = getattr(REAP_ARCHIVE_CLOCK, "deadline", None)
    if deadline is None:
        return cap
    left = deadline - time.monotonic()
    if left <= 0:
        raise ReapRefused(f"archive-failed:time-limit:{REAP_ARCHIVE_SECONDS}s")
    return min(cap, left)


def reap_archive_refusal_key(path: str) -> str:
    return "reap:archive-refused:" + hashlib.sha256(os.fsencode(path)).hexdigest()[:24]


def reap_archive_refused_for(path: str) -> str | None:
    """The remembered size/space/time refusal of this folder's archive while it still stands (REAP_ARCHIVE_REFUSED_SECONDS), else None."""
    with db() as conn:
        stored = row(conn, "SELECT value FROM meta WHERE key=?", (reap_archive_refusal_key(path),))
    try:
        note = json.loads(stored["value"]) if stored else None
        return str(note["reason"])[:300] if note and note["path"] == path and float(note["until"]) > now() else None
    except (ValueError, KeyError, TypeError):
        return None


def reap_archive_refuse_remember(path: str, reason: str) -> None:
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (reap_archive_refusal_key(path), json.dumps(
            {"path": path, "reason": reason[:300], "at": now(), "until": now() + REAP_ARCHIVE_REFUSED_SECONDS})))


def reap_archive_bundle_estimate(unit: dict, work: str, revisions: str, cap: int) -> int:
    """Bytes the bundle will take, BEFORE anything is written: the repository's own object store (`count-objects -v`: loose + packed),
    refined with `rev-list --objects --disk-usage` of exactly the bundled revisions only when that cheap upper bound exceeds `cap`
    (a linked worktree shares a larger store than it bundles)."""
    code, out = reap_archive_git(unit["commonDir"], "count-objects", "-v", timeout=reap_archive_remaining(60))
    sizes = {k: int(v) for k, _, v in (line.partition(": ") for line in out.splitlines()) if k in ("size", "size-pack") and v.strip().isdigit()}
    estimate = (sizes.get("size", 0) + sizes.get("size-pack", 0)) * 1024 if code == 0 and sizes else None
    if estimate is None or estimate * REAP_ARCHIVE_BUNDLE_FACTOR > cap:
        code, out = reap_archive_git(work, "rev-list", "--objects", "--disk-usage", "--stdin", data=revisions, timeout=reap_archive_remaining(300))
        if code == 0 and out.strip().isdigit():
            estimate = int(out.strip())
    if estimate is None:
        raise ReapRefused("archive-failed:bundle-size-unknown")
    return estimate


def reap_archive_bundle_mode(policy: dict | None = None) -> str:
    """`archiveBundleMode`: "self-contained" (default) or "thin-local". Anything else reads as the default, the safer one."""
    policy = policy if policy is not None else reap_policy()
    return "thin-local" if policy.get("archiveBundleMode", "self-contained") == "thin-local" else "self-contained"


def reap_archive_reaped_root(path: str) -> bool:
    """Whether the reaper may remove `path` (or something around it): inside the job-cache, agent-scratch or archive root, or a
    job-named clone below a clone base. A repository that lives there cannot be the persistent half of a thin bundle."""
    roots = []
    for getter in (reap_cache_root, reap_agent_scratch_root, reap_archive_root):
        try:
            roots.append(reap_canon(str(getter())))
        except (HostError, OSError, TypeError, ValueError):
            continue
    if any(reap_inside_folded(path, root) or reap_inside_folded(root, path) for root in roots):
        return True
    for base in reap_clone_base_paths():
        if reap_inside_folded(path, base) and path != base and reap_job_ids(Path(path).relative_to(base).parts[0]):
            return True
    return False


def reap_archive_main_repository(common: str, item_path: str) -> str:
    """The persistent main repository a thin bundle is verified in: the linked worktree's common git directory. It must be a real
    repository of this user (HEAD and an object store, never a link) outside the folder being archived and outside every root
    the reaper removes from. Raises ReapRefused naming why not (the caller then writes a self-contained bundle)."""
    common = reap_canon(common)
    try:
        info = os.lstat(common)
    except OSError:
        raise ReapRefused("thin-main-missing")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ReapRefused("thin-main-not-a-repository")
    if not os.path.isfile(os.path.join(common, "HEAD")) or not os.path.isdir(os.path.join(common, "objects")):
        raise ReapRefused("thin-main-not-a-repository")
    repository = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    if reap_inside_folded(repository, item_path) or reap_inside_folded(common, item_path) or reap_archive_reaped_root(repository):
        raise ReapRefused("thin-main-in-reaped-root")
    return common


def reap_archive_default_branch(unit: dict, main: str) -> tuple[str, str]:
    """The remote-tracking ref of the default branch of the source repository, with its commit: refs/remotes/<remote>/HEAD's
    target, else <remote>/main, else <remote>/master, remotes in the order the repository names them (origin first). Raises
    ReapRefused when it has none."""
    known = dict(unit["remoteRefs"])
    names = sorted(unit.get("remotes") or {}, key=lambda n: (n != "origin", n))
    for remote in names:
        code, out = reap_archive_git(main, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD", timeout=reap_archive_remaining(60))
        target = out.strip() if code == 0 else ""
        for ref in ([target] if target.startswith(f"refs/remotes/{remote}/") else []) + [f"refs/remotes/{remote}/main", f"refs/remotes/{remote}/master"]:
            if ref in known:
                return ref, known[ref]
    raise ReapRefused("thin-no-default-branch")


def reap_archive_bundle_header(path: str) -> list[str]:
    """The prerequisite commits a bundle file names (the `-<sha>` lines of its header), read from the file itself."""
    prerequisites = []
    with open(path, "rb") as handle:
        for index, raw in enumerate(handle):
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if index == 0 and not line.startswith("# v"):
                raise ReapRefused("archive-verify-failed:bundle-header")
            if not line:
                break
            if line.startswith("-"):
                prerequisites.append(line[1:].split(" ", 1)[0])
            if index > 100000:
                raise ReapRefused("archive-verify-failed:bundle-header")
    return prerequisites


REAP_THIN_PIN = "refs/trimreaper/thin/"   # a thin archive's prerequisites are pinned in its main repository by refs/trimreaper/thin/<archive-id>
REAP_THIN_PIN_MAX = 2000                  # prerequisite commits one pin may name (more: self-contained)


def reap_archive_never_expires(item: dict, owner: str) -> str | None:
    """Why the archive about to be written will never expire (thin mode is then refused), else None. The protected-copy archive of
    agent scratch never expires; a clean-pass archive expires only with cleanWorktreeArchiveExpiryDays, every other with
    archiveExpiryDays. The same reading as reap_archive_expired: 0, a negative or an unreadable value never expires."""
    if item.get("class") == "agent-scratch" and not item.get("archiveUnsaved"):
        return "thin-forbidden:never-expires:protected-copies"
    clean = owner == REAP_ARCHIVE_CLEAN_OWNER
    key = "cleanWorktreeArchiveExpiryDays" if clean else "archiveExpiryDays"
    days = reap_policy().get(key, 0 if clean else 30)
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return f"thin-forbidden:never-expires:{key}"
    return None


def reap_archive_pin_repository(main: str) -> str:
    """The main repository a pin lives in: an absolute real directory of this user with HEAD and an object store, never a link."""
    if not isinstance(main, str) or not os.path.isabs(main):
        raise ReapRefused("thin-pin-main-invalid")
    info = os.lstat(main)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() \
            or not os.path.isfile(os.path.join(main, "HEAD")) or not os.path.isdir(os.path.join(main, "objects")):
        raise ReapRefused("thin-pin-main-invalid")
    return main


def reap_archive_pin_ref(ref) -> str:
    if not isinstance(ref, str) or not re.fullmatch(re.escape(REAP_THIN_PIN) + r"[A-Za-z0-9_-]{1,160}", ref):
        raise ReapRefused("thin-pin-ref-invalid")
    return ref


def reap_archive_pin_write(main: str, pin_id: str, prerequisites: list[str]) -> dict:
    """Pin the prerequisite commits of a thin bundle in its main repository: ONE ref, refs/trimreaper/thin/<archive-id>, naming a
    commit (empty tree) whose parents are exactly the prerequisites, so every one of them and all their history stay reachable
    when upstream force-pushes and the main repository prunes and collects garbage. Written, then read back (the ref exists, names
    that commit, and every prerequisite is reachable from it) before the archive may be accepted. Raises ReapRefused, leaving no ref."""
    ref = reap_archive_pin_ref(REAP_THIN_PIN + pin_id)
    main = reap_archive_pin_repository(main)
    if not prerequisites or len(prerequisites) > REAP_THIN_PIN_MAX or not all(re.fullmatch(r"[0-9a-f]{40,64}", p) for p in prerequisites):
        raise ReapRefused("thin-pin-prerequisites")
    env = {**reap_git_env(), "GIT_AUTHOR_NAME": "TrimReaper", "GIT_AUTHOR_EMAIL": "trimreaper@localhost",
           "GIT_COMMITTER_NAME": "TrimReaper", "GIT_COMMITTER_EMAIL": "trimreaper@localhost"}
    base = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", "--git-dir", main]
    code, tree = reap_probe(base + ["hash-object", "-t", "tree", "-w", "--stdin"], reap_archive_remaining(60), env, "")
    tree = tree.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        raise ReapRefused(f"thin-pin-write:tree:{code}")
    argv = base + ["commit-tree", tree, "-m", f"TrimReaper thin archive pin {pin_id}"]
    for sha in prerequisites:
        argv += ["-p", sha]
    code, commit = reap_probe(argv, reap_archive_remaining(60), env)
    commit = commit.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
        raise ReapRefused(f"thin-pin-write:commit:{code}")
    code, _ = reap_probe(base + ["update-ref", "--stdin"], reap_archive_remaining(60), env, f"create {ref} {commit}\n")
    try:
        if code != 0:
            raise ReapRefused(f"thin-pin-write:ref:{code}")
        code, shown = reap_probe(base + ["rev-parse", "--verify", "-q", ref + "^{commit}"], reap_archive_remaining(60), env)
        if code != 0 or shown.strip() != commit:
            raise ReapRefused("thin-pin-verify:ref-missing")
        code, out = reap_probe(base + ["rev-list", "--count", "--stdin"], reap_archive_remaining(120), env,
                               "".join(f"{sha}\n" for sha in prerequisites) + f"^{ref}\n")
        if code != 0 or out.strip() != "0":
            raise ReapRefused("thin-pin-verify:prerequisite-unreachable")
    except BaseException:
        reap_archive_pin_release(main, ref)
        raise
    return {"pinRef": ref, "pinCommit": commit}


def reap_archive_pin_release(main, ref) -> str:
    """Remove one pin. Never raises: returns "released" (also when it was already gone) or a short reason it was kept. A kept pin only
    keeps history alive longer, which is the safe direction."""
    try:
        ref, main = reap_archive_pin_ref(ref), reap_archive_pin_repository(main)
        kept = reap_marker_keeps(main)
        if kept:
            return "thin-pin-kept:retention:" + kept[0]  # a marked repository keeps the history the pin holds
        env = reap_git_env()
        base = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "--git-dir", main]
        code, _ = reap_probe(base + ["update-ref", "-d", ref], 60, env)
        if code != 0:
            return f"thin-pin-kept:update-ref:{code}"
        code, _ = reap_probe(base + ["rev-parse", "--verify", "-q", ref], 60, env)
        return "released" if code != 0 else "thin-pin-kept:still-present"
    except (ReapRefused, OSError, ValueError) as error:
        return "thin-pin-kept:" + str(error)[:80]


def reap_archive_pin_present(thin) -> bool:
    """Whether a thin bundle's pin still stands in its main repository and names the commit the manifest recorded."""
    try:
        ref, main = reap_archive_pin_ref(thin.get("pinRef")), reap_archive_pin_repository(thin.get("mainRepository"))
        code, shown = reap_probe(["git", "-c", "core.hooksPath=" + os.devnull, "--git-dir", main, "rev-parse", "--verify", "-q", ref + "^{commit}"],
                                 60, reap_git_env())
        return code == 0 and shown.strip() == thin.get("pinCommit")
    except (ReapRefused, AttributeError, OSError):
        return False


def reap_archive_pins_of(manifest) -> list[dict]:
    """The thin pins a readable manifest names: [{mainRepository, pinRef, pinCommit}]."""
    pins = []
    for entry in (manifest.get("repositories") if isinstance(manifest, dict) else None) or []:
        thin = (entry.get("bundle") or {}).get("thin") if isinstance(entry, dict) and isinstance(entry.get("bundle"), dict) else None
        if isinstance(thin, dict) and thin.get("pinRef"):
            pins.append(thin)
    return pins


def reap_archive_pins_release(manifest) -> list[str]:
    return [reap_archive_pin_release(thin.get("mainRepository"), thin.get("pinRef")) for thin in reap_archive_pins_of(manifest)]


def reap_archive_pins_read(path: str):
    """The manifest of the archive at `path`, or None when it cannot be read (then no pin is touched)."""
    data = reap_archive_read_small(os.path.join(path, "manifest.json"), 64 * 2 ** 20)
    try:
        manifest = json.loads(data) if data else None
    except (ValueError, TypeError):
        return None
    return manifest if isinstance(manifest, dict) and manifest.get("kind") in REAP_ARCHIVE_KINDS else None


def reap_archive_bundle_thin(unit: dict, stage: str, number: int, reserve: int, item_path: str, pin_id: str | None = None) -> dict:
    """repo-<n>.bundle, THIN: the saved tips of a LINKED worktree minus everything the default remote branch holds, which the
    main repository (the worktree's common git directory, outside every reaped root) also holds. Prerequisites are those
    commits; restoring needs that main repository. Verified by `git bundle verify` INSIDE the main repository (a missing
    prerequisite fails there) and by the coverage check that every saved tip is reachable from the bundle heads.
    The prerequisites are PINNED in the main repository (refs/trimreaper/thin/<pin_id>, written and read back last): without it an
    upstream force-push followed by a prune and gc there would leave the bundle unrestorable. No pin id, no thin bundle.
    Raises ReapRefused on anything unproven; reap_archive_bundle then writes a self-contained bundle instead."""
    if not pin_id:
        raise ReapRefused("thin-pin-unavailable")
    if not unit.get("linked"):
        raise ReapRefused("thin-not-a-linked-worktree")
    main = reap_archive_main_repository(unit["commonDir"], item_path)
    base_ref, base = reap_archive_default_branch(unit, main)
    code, _ = reap_archive_git(main, "cat-file", "-e", base + "^{commit}", timeout=reap_archive_remaining(60))
    if code != 0:
        raise ReapRefused("thin-base-missing-in-main")
    code, out = reap_archive_git(main, "rev-list", "--stdin", data="".join(f"{sha}\n" for sha in unit["tips"]) + f"^{base}\n",
                                 timeout=reap_archive_remaining(300))
    if code != 0:
        raise ReapRefused(f"thin-rev-list:{code}")
    unsaved = set(out.split())
    tips = {sha: tip for sha, tip in sorted(unit["tips"].items()) if sha in unsaved}
    if not tips:
        raise ReapRefused("thin-nothing-beyond-base")
    work, pin = os.path.join(stage, f".bundle-work-{number}"), None
    target = os.path.join(stage, f"repo-{number}.bundle")
    try:
        code, _ = reap_probe(["git", "init", "--bare", "-q", "--template=", work], 60, reap_git_env())
        if code != 0:
            raise ReapRefused(f"archive-failed:bundle-init:{code}")
        with open(os.path.join(work, "objects", "info", "alternates"), "w") as handle:
            handle.write(os.path.join(unit["commonDir"], "objects") + "\n")
        names = {}
        for index, (sha, tip) in enumerate(tips.items()):
            names[f"refs/heads/ut-archive/{index}"] = {"sha": sha, "from": tip["from"]}
        code, _ = reap_archive_git(work, "update-ref", "--stdin", data="".join(f"create {ref} {v['sha']}\n" for ref, v in names.items()))
        if code != 0:
            raise ReapRefused(f"archive-failed:bundle-refs:{code}")
        revisions = "".join(f"{ref}\n" for ref in names) + f"^{base}\n"
        free = reap_free_bytes()
        room = REAP_ARCHIVE_MAX_BYTES if free is None else min(REAP_ARCHIVE_MAX_BYTES, free - REAP_ARCHIVE_SPACE_MARGIN - reserve)
        estimate = reap_archive_bundle_estimate(unit, work, revisions, max(room, 0))
        if estimate * REAP_ARCHIVE_BUNDLE_FACTOR > REAP_ARCHIVE_MAX_BYTES:
            raise ReapRefused(f"archive-too-large:bundle:~{estimate}B")
        if free is None or estimate * REAP_ARCHIVE_BUNDLE_FACTOR > free - REAP_ARCHIVE_SPACE_MARGIN - reserve:
            raise ReapRefused(f"archive-no-space:{free}B-free:bundle-~{estimate}B")
        code, _ = reap_archive_git(work, "bundle", "create", target, "--stdin", data=revisions, timeout=reap_archive_remaining())
        if code != 0 or not os.path.isfile(target):
            raise ReapRefused(f"archive-failed:bundle-create:{code}")
        os.chmod(target, 0o600)
        prerequisites = reap_archive_bundle_header(target)
        if not prerequisites:
            raise ReapRefused("archive-verify-failed:bundle-no-prerequisite")
        code, _ = reap_archive_git(main, "bundle", "verify", target, timeout=reap_archive_remaining())  # the main repository holds every prerequisite
        if code != 0:
            raise ReapRefused(f"archive-verify-failed:bundle-verify-main:{code}")
        code, out = reap_archive_git(work, "bundle", "list-heads", target)
        heads = [line.split()[0] for line in out.splitlines() if line.split() and re.fullmatch(r"[0-9a-f]{40,64}", line.split()[0])]
        if code != 0 or not heads:
            raise ReapRefused(f"archive-verify-failed:bundle-heads:{code}")
        probe = "".join(f"{sha}\n" for sha in unit["tips"]) + "".join(f"^{sha}\n" for sha in heads) + f"^{base}\n"
        code, out = reap_archive_git(work, "rev-list", "--count", "--stdin", data=probe)  # every saved tip: a bundle head, or on the base
        if code != 0 or out.strip() != "0":
            raise ReapRefused(f"archive-verify-failed:bundle-coverage:{out.strip() or code}")
        shutil.rmtree(work)
        pin = reap_archive_pin_write(main, pin_id, prerequisites)  # last: a ref only exists for a bundle that verified
        digest = reap_file_sha256(target)
        return {"file": os.path.basename(target), "sha256": digest, "bytes": os.lstat(target).st_size,
                "heads": len(heads), "refs": names, "selfContained": False, "remoteTrackingRefs": 0,
                "thin": {"mode": "thin-local", "mainRepository": main, "baseRef": base_ref, "baseCommit": base,
                         "prerequisites": prerequisites, **pin,
                         "restore": f"git -C {main} fetch <repo-n.bundle> 'refs/*:refs/ut-archive/*' (needs that repository: the bundle holds only the commits it lacks; "
                                    f"{pin['pinRef']} pins them there until the archive expires)"}}
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        try:
            os.unlink(target)
        except OSError:
            pass
        if pin:
            reap_archive_pin_release(main, pin["pinRef"])
        raise


def reap_archive_bundle(unit: dict, stage: str, number: int, reserve: int = 0, item_path: str | None = None,
                        pin_id: str | None = None, thin_barred: str | None = None) -> dict | None:
    """The unit's bundle under `archiveBundleMode`: "thin-local" tries the thin bundle of reap_archive_bundle_thin for a linked
    worktree and, when its main repository is missing, inside a reaped root or anything does not verify, writes the self-contained
    one (the manifest says why: `thinFallback`). `thin_barred` (an archive that never expires) forbids the thin bundle: its pin could
    never be released."""
    if not unit["unpushed"]:
        return None
    note = None
    if reap_archive_bundle_mode() == "thin-local" and item_path:
        try:
            if thin_barred:
                raise ReapRefused(thin_barred)
            return reap_archive_bundle_thin(unit, stage, number, reserve, item_path, pin_id)
        except ReapRefused as refusal:
            note = str(refusal)
    made = reap_archive_bundle_self_contained(unit, stage, number, reserve)
    if made is not None and note:
        made["thinFallback"] = note[:200]
    return made


def reap_archive_bundle_self_contained(unit: dict, stage: str, number: int, reserve: int = 0) -> dict | None:
    """repo-<n>.bundle, SELF-CONTAINED: every saved tip and every remote-tracking ref of the repository, no prerequisite commits. A
    thin bundle (tips minus what a remote-tracking ref holds) cannot restore once that remote branch is deleted (squash-merge) or
    force-pushed, and nothing here can prove it still exists upstream. Built in a scratch bare repository that borrows the
    repository's objects (alternates) and holds one ref per tip. Verified with `git bundle verify` there AND in a second, empty
    repository that borrows nothing (a missing prerequisite fails it), and every tip must be reachable from the bundle's heads.
    The bundle's size is ESTIMATED first and refused before a byte is written when it (x1.1) exceeds the 4 GiB bound or the free
    space left after the margin and `reserve` (the archive's other files). None when no remote lacks anything."""
    if not unit["unpushed"]:
        return None
    work, empty = os.path.join(stage, f".bundle-work-{number}"), os.path.join(stage, f".bundle-empty-{number}")
    code, _ = reap_probe(["git", "init", "--bare", "-q", "--template=", work], 60, reap_git_env())
    if code != 0:
        raise ReapRefused(f"archive-failed:bundle-init:{code}")
    with open(os.path.join(work, "objects", "info", "alternates"), "w") as handle:
        handle.write(os.path.join(unit["commonDir"], "objects") + "\n")
    lines, names = [], {}
    for index, (sha, tip) in enumerate(sorted(unit["tips"].items())):
        ref = f"refs/tags/ut-archive/{index}" if tip["type"] == "tag" else f"refs/heads/ut-archive/{index}"
        names[ref] = {"sha": sha, "from": tip["from"]}
        lines.append(f"create {ref} {sha}\n")
    for index, (name, sha) in enumerate(unit["remoteRefs"]):
        lines.append(f"create refs/remotes/ut-archive/{index} {sha}\n")
    code, _ = reap_archive_git(work, "update-ref", "--stdin", data="".join(lines))
    if code != 0:
        raise ReapRefused(f"archive-failed:bundle-refs:{code}")
    target = os.path.join(stage, f"repo-{number}.bundle")
    # explicit refs on stdin: `--branches --tags --remotes` globs are refused by some git builds as an "empty bundle"; no `^` lines: self-contained
    revisions = "".join(f"{ref}\n" for ref in names) + "".join(f"refs/remotes/ut-archive/{index}\n" for index in range(len(unit["remoteRefs"])))
    free = reap_free_bytes()  # before one byte is written: the estimate must fit the bound and the volume (with the margin and the files still to come)
    room = REAP_ARCHIVE_MAX_BYTES if free is None else min(REAP_ARCHIVE_MAX_BYTES, free - REAP_ARCHIVE_SPACE_MARGIN - reserve)
    estimate = reap_archive_bundle_estimate(unit, work, revisions, max(room, 0))
    if estimate * REAP_ARCHIVE_BUNDLE_FACTOR > REAP_ARCHIVE_MAX_BYTES:
        raise ReapRefused(f"archive-too-large:bundle:~{estimate}B")
    if free is None or estimate * REAP_ARCHIVE_BUNDLE_FACTOR > free - REAP_ARCHIVE_SPACE_MARGIN - reserve:
        raise ReapRefused(f"archive-no-space:{free}B-free:bundle-~{estimate}B")
    code, _ = reap_archive_git(work, "bundle", "create", target, "--stdin", data=revisions, timeout=reap_archive_remaining())
    if code != 0 or not os.path.isfile(target):
        raise ReapRefused(f"archive-failed:bundle-create:{code}")
    os.chmod(target, 0o600)  # git writes it under the umask (the staging folder is 0700 meanwhile): owner-only like every other archive file
    size, free = os.lstat(target).st_size, reap_free_bytes()
    if size > REAP_ARCHIVE_MAX_BYTES:  # the whole history is bundled: bounded like the files are
        raise ReapRefused(f"archive-too-large:bundle:{size}B")
    if free is None or free < REAP_ARCHIVE_SPACE_MARGIN:
        raise ReapRefused(f"archive-no-space:{free}B-free:bundle-{size}B")
    code, _ = reap_archive_git(work, "bundle", "verify", target, timeout=reap_archive_remaining())
    if code != 0:
        raise ReapRefused(f"archive-verify-failed:bundle-verify:{code}")
    code, _ = reap_probe(["git", "init", "--bare", "-q", "--template=", empty], 60, reap_git_env())
    if code != 0:
        raise ReapRefused(f"archive-failed:bundle-init:{code}")
    code, _ = reap_archive_git(empty, "bundle", "verify", target, timeout=reap_archive_remaining())  # no alternates, no remote: a prerequisite the bundle lacks fails here
    if code != 0:
        raise ReapRefused(f"archive-verify-failed:bundle-not-self-contained:{code}")
    code, out = reap_archive_git(work, "bundle", "list-heads", target)
    heads = [line.split()[0] for line in out.splitlines() if line.split() and re.fullmatch(r"[0-9a-f]{40,64}", line.split()[0])]
    if code != 0 or not heads:
        raise ReapRefused(f"archive-verify-failed:bundle-heads:{code}")
    probe = "".join(f"{sha}\n" for sha in unit["tips"]) + "".join(f"^{sha}\n" for sha in heads)
    code, out = reap_archive_git(work, "rev-list", "--count", "--stdin", data=probe)
    if code != 0 or out.strip() != "0":
        raise ReapRefused(f"archive-verify-failed:bundle-coverage:{out.strip() or code}")
    shutil.rmtree(work)  # the scratch repositories this function created (refs and an alternates file only)
    shutil.rmtree(empty)
    return {"file": os.path.basename(target), "sha256": reap_file_sha256(target), "bytes": os.lstat(target).st_size,
            "heads": len(heads), "refs": names, "selfContained": True, "remoteTrackingRefs": len(unit["remoteRefs"])}


def reap_archive_gitdir_gate(root: str) -> None:
    """A stray Git directory (a bare repository, a `.git-backup`) is read by git only when it is this user's, links nothing, borrows
    no object store, hides no history (grafts) and its config includes, filters and runs nothing (the same rule as a checkout's)."""
    info = os.lstat(root)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ReapRefused("git-error:unsafe-metadata:foreign-owner")
    for name in ("HEAD", "objects", "refs"):
        if stat.S_ISLNK(os.lstat(os.path.join(root, name)).st_mode):
            raise ReapRefused("git-error:unsafe-metadata:symlink")
    if os.path.lexists(os.path.join(root, "objects", "info", "alternates")) or os.path.lexists(os.path.join(root, "info", "grafts")):
        raise ReapRefused("git-error:unsafe-metadata:object-alternates")
    if os.path.lexists(os.path.join(root, "commondir")):
        raise ReapRefused("git-error:unsafe-metadata:commondir")  # a linked worktree's folder: git would read ANOTHER repository's refs and objects
    config = os.path.join(root, "config")
    if os.path.lexists(config):
        fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            data = os.read(fd, 65537)
        finally:
            os.close(fd)
        if len(data) > 65536:
            raise ReapRefused("git-error:unsafe-metadata:oversized")
        reap_config_gate(config, data.decode("utf-8", "strict"))


def reap_archive_gitdir_bundle(unit: dict, stage: str, number: int) -> dict | None:
    """repo-<n>.bundle of a stray Git directory: `git bundle create --all` (every ref, so the stash too), read back in an empty
    repository with no remote and checked (every ref's commit is a bundle head). None when git cannot read it safely, it holds no
    ref, or anything does not verify (a `commondir` file is refused: git would bundle the repository it points to). The bundle is
    an EXTRA verified copy: the directory's raw files always stay in files.tar.gz, because a bundle holds refs and their history
    only, not older stash entries (the refs/stash reflog), submodule repositories (modules/), LFS objects, worktrees/, config and
    remotes, hooks, info/exclude or dangling commits."""
    root, target = unit["root"], os.path.join(stage, f"repo-{number}.bundle")
    empty = os.path.join(stage, f".bundle-empty-{number}")
    try:
        reap_archive_gitdir_gate(root)
        code, out = reap_archive_git(root, "for-each-ref", "--format=%(objectname)", timeout=reap_archive_remaining(120))
        shas = {line.strip() for line in out.splitlines() if re.fullmatch(r"[0-9a-f]{40,64}", line.strip())}
        if code != 0 or not shas:
            return None
        code, _ = reap_archive_git(root, "bundle", "create", target, "--all", timeout=reap_archive_remaining())
        if code != 0 or not os.path.isfile(target):
            raise ReapRefused("bundle-create")
        os.chmod(target, 0o600)
        free = reap_free_bytes()
        size = os.lstat(target).st_size
        if size > REAP_ARCHIVE_MAX_BYTES or free is None or free < REAP_ARCHIVE_SPACE_MARGIN:
            raise ReapRefused("bundle-size")
        code, _ = reap_probe(["git", "init", "--bare", "-q", "--template=", empty], 60, reap_git_env())
        if code != 0:
            raise ReapRefused("bundle-init")
        code, _ = reap_archive_git(empty, "bundle", "verify", target, timeout=reap_archive_remaining())
        if code != 0:
            raise ReapRefused("bundle-verify")
        code, out = reap_archive_git(empty, "bundle", "list-heads", target)
        heads = {line.split()[0] for line in out.splitlines() if line.split()}
        if code != 0 or not shas <= heads:
            raise ReapRefused("bundle-coverage")
        return {"file": os.path.basename(target), "sha256": reap_file_sha256(target), "bytes": size, "heads": len(heads),
                "refs": len(shas), "selfContained": True, "whole": True, "remoteTrackingRefs": 0}
    except (ReapRefused, OSError, UnicodeError):
        try:
            os.unlink(target)
        except OSError:
            pass
        return None
    finally:
        shutil.rmtree(empty, ignore_errors=True)


def reap_archive_staged_patch(unit: dict, stage: str, number: int) -> dict | None:
    """`git diff --cached --binary` of a repository whose INDEX differs from HEAD (a file staged, then edited or reverted in the working
    tree: files.tar.gz copies the working file, so the staged content would go with the clone). Written by git itself (--output:
    byte-exact), owner-only, hashed in the manifest. None when nothing is staged."""
    if not any(line[:1] not in (" ", "?", "!", "") for line in unit["statusLines"]):
        return None
    target = os.path.join(stage, f"repo-{number}.staged.patch")
    with reap_git_session(unit["root"], allow_alternates=True):
        code, _ = reap_git(unit["root"], "diff", "--cached", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color",
                           "--ignore-submodules=all", "--output=" + target)
    if code != 0:
        raise ReapRefused(f"archive-failed:staged-patch:{code}")
    try:
        os.chmod(target, 0o600)
        size = os.lstat(target).st_size
    except OSError:
        return None
    if size == 0:
        os.unlink(target)
        return None
    free = reap_free_bytes()
    if size > REAP_ARCHIVE_MAX_BYTES:
        raise ReapRefused(f"archive-too-large:staged-patch:{size}B")
    if free is None or free < REAP_ARCHIVE_SPACE_MARGIN:
        raise ReapRefused(f"archive-no-space:{free}B-free:staged-patch-{size}B")
    return {"file": os.path.basename(target), "sha256": reap_file_sha256(target), "bytes": size,
            "restore": "git apply --index <file> on a checkout of the recorded head"}


def reap_archive_lfs_scan(unit: dict) -> list[dict]:
    """Git LFS content of a repository with commits no remote holds: <git dir>/lfs/objects (the only local copy of an LFS object
    that was never uploaded), as tar entries relative to that folder. A linked worktree shares the main repository's store, which
    stays. Custom `lfs.storage` and a store over the archive bounds refuse by name instead of deleting the content."""
    lfs = unit.get("lfs")
    if unit["kind"] != "git" or unit.get("linked") or not lfs or not unit["unpushed"]:
        return []
    if lfs["storage"]:
        raise ReapRefused("archive-failed:lfs-custom-storage")
    if not lfs["objects"]:
        return []
    base, entries, total = os.path.join(unit["commonDir"], REAP_LFS_DIR), [], 0
    def walk(directory, rel, level):
        nonlocal total
        if level > 6:
            raise ReapRefused("archive-failed:lfs-too-deep")
        with os.scandir(directory) as listing:
            for entry in sorted(listing, key=lambda e: e.name):
                sub = f"{rel}/{entry.name}" if rel else entry.name
                info = os.lstat(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    walk(entry.path, sub, level + 1)
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if len(entries) >= REAP_ARCHIVE_MAX_FILES or total > REAP_ARCHIVE_MAX_BYTES:
                        raise ReapRefused(f"archive-too-large:lfs:{total}B")
                    entries.append({"path": sub, "kind": "file", "dev": info.st_dev, "ino": info.st_ino, "bytes": info.st_size,
                                    "mtimeNs": info.st_mtime_ns, "mode": stat.S_IMODE(info.st_mode)})
                else:
                    raise ReapRefused("archive-failed:lfs-special-file")
    try:
        walk(base, "", 0)
    except OSError as error:
        raise ReapRefused("archive-scan-unreadable:lfs:" + reap_named(error))
    return entries


def reap_archive_fingerprint(units: list, collected: dict) -> str:
    """What the archive would hold: the tips each repository saves and every collected file's name, size and mtime (protected
    copies and LFS objects too). Format 3: a stray Git directory keeps its raw files beside its bundle, so an archive of an older format is never reused."""
    shape = [["archive-format", 3]] + [[u["root"], u["kind"], sorted(u.get("tips") or {})] for u in units if u.get("visited")]
    shape.append([[f["path"], f["bytes"], f["mtimeNs"]] for f in collected["files"]])
    if collected.get("protected"):
        shape.append(["protected", [[f["path"], f["bytes"], f["mtimeNs"]] for f in collected["protected"]]])
    for unit in units:
        if unit.get("lfsFiles"):
            shape.append(["lfs", unit["root"], [[f["path"], f["bytes"], f["mtimeNs"]] for f in unit["lfsFiles"]]])
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode("utf-8", "surrogateescape")).hexdigest()


def reap_archive_reuse(job_dir: str, path: str, fingerprint: str) -> dict | None:
    """An archive of the same folder with the same fingerprint (a removal that was refused after its archive): reused when its
    files still match the manifest's sha256s, so a retried removal never stacks duplicate archives."""
    try:
        entries = sorted(os.scandir(job_dir), key=lambda e: e.name)
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        manifest_path = os.path.join(entry.path, "manifest.json")
        try:
            with open(manifest_path, "rb") as handle:
                data = handle.read()
            manifest = json.loads(data)
        except (OSError, ValueError):
            continue
        if manifest.get("path") != path or manifest.get("fingerprint") != fingerprint:
            continue
        if reap_archive_bundle_mode() != "thin-local" and any((r.get("bundle") or {}).get("thin") for r in manifest.get("repositories") or []):
            continue  # a thin archive needs its main repository: self-contained mode writes its own
        thin_entries = [(r.get("bundle") or {}).get("thin") for r in manifest.get("repositories") or [] if (r.get("bundle") or {}).get("thin")]
        if any(not reap_archive_pin_present(t) for t in thin_entries):
            continue  # a thin archive is reused only while its pin still holds the prerequisites in the main repository
        stored = [r["bundle"] for r in manifest.get("repositories") or [] if r.get("bundle")] \
            + [r["lfs"] for r in manifest.get("repositories") or [] if r.get("lfs")] \
            + [manifest[key] for key in ("files", "protectedFiles") if manifest.get(key)]
        try:
            if all(reap_file_sha256(os.path.join(entry.path, s["file"])) == s["sha256"] for s in stored):
                return {"path": reap_canon(entry.path), "manifestSha256": hashlib.sha256(data).hexdigest(), "reused": True}
        except OSError:
            continue
    return None


def reap_archive_state(item: dict, repos: list, git_dirs: list) -> tuple[list, dict]:
    """The units and the collected files an archive of this item would hold right now (names, sizes and tips; nothing written)."""
    if item["class"] == "agent-scratch":
        reap_scratch_scope(item["path"], private=not item.get("archiveUnsaved"))  # the archive of unsaved work holds no protected copy
        if not item.get("archiveUnsaved"):
            return [], reap_scratch_archive_collect(item)
        # unsaved git work of an idle scratch folder (not protected copies): archived exactly like a job folder's
    units = reap_archive_units(item, repos, git_dirs)
    days = evidence_expiry_days(reap_policy())
    owners = item.get("jobs") or [item.get("owner")]
    windowed = bool(days) and reap_jobs_finished_before(owners, days * 86400, concluded=False)
    cutoff = now() - days * 86400 if windowed else None
    # Before the evidence window has really passed (a concluded job), nothing outside a repository may be left out of the archive.
    collected = reap_archive_collect(item, units, cutoff, reap_archive_protected(item), loose=bool(item.get("unsavedWindow")) or not windowed)
    for unit in units:
        if unit["kind"] == "git" and unit.get("visited"):
            unit["lfsFiles"] = reap_archive_lfs_scan(unit)
    return units, collected


def reap_archive_create(item: dict, plan: dict, repos: list, git_dirs: list, run: str | None) -> dict:
    """Archive what the refused item holds that no remote does, verify it, and only then report it saved. Raises ReapRefused
    (archive-*) and leaves no partial archive behind; the item is then kept and retried later. One archive may take
    REAP_ARCHIVE_SECONDS at most (`archive-failed:time-limit`). A refusal for size, space or time is remembered for
    REAP_ARCHIVE_REFUSED_SECONDS: the folder is not walked, bundled or measured again until then."""
    held = reap_archive_refused_for(item["path"])
    if held:
        raise ReapRefused(held)
    REAP_ARCHIVE_CLOCK.deadline = time.monotonic() + REAP_ARCHIVE_SECONDS
    try:
        return reap_archive_create_owned(item, plan, repos, git_dirs, run)
    except ReapRefused as refusal:
        if str(refusal).startswith(REAP_ARCHIVE_REMEMBERED):
            reap_archive_refuse_remember(item["path"], str(refusal))
        raise
    finally:
        REAP_ARCHIVE_CLOCK.deadline = None


def reap_archive_create_owned(item: dict, plan: dict, repos: list, git_dirs: list, run: str | None) -> dict:
    units, collected = reap_archive_state(item, repos, git_dirs)
    for unit in units:  # a worktree's removal makes its main repository forget the entry: not while that repository is being written to
        if unit["kind"] == "git" and unit.get("linked") and not reap_inside(unit["commonDir"], item["path"]):
            busy = reap_worktree_main_busy(unit["commonDir"])
            if busy:
                raise ReapRefused(f"worktree-main-busy:{busy}")
    files, secrets = collected["files"], collected["protected"]
    lfs_files = [f for u in units for f in u.get("lfsFiles") or []]
    total = sum(f["bytes"] for f in files) + sum(f["bytes"] for f in secrets) + sum(f["bytes"] for f in lfs_files)
    if len(files) + len(secrets) + len(lfs_files) > REAP_ARCHIVE_MAX_FILES or total > REAP_ARCHIVE_MAX_BYTES:
        raise ReapRefused(f"archive-too-large:{len(files) + len(secrets) + len(lfs_files)}files:{total}B"
                          + (f":with-{collected['looseFiles']}-files-outside-every-repository" if collected.get("looseFiles") else ""))
    for unit in units:  # every repository that holds work no remote has is reachable by the walk, or the clone stays
        if unit["kind"] == "git" and unit["unpushed"] and not unit.get("visited"):
            raise ReapRefused("archive-failed:bundle-missing:" + os.path.relpath(unit["root"], item["path"])[:80])
    free = reap_free_bytes()
    if free is None or free < total + REAP_ARCHIVE_SPACE_MARGIN:
        raise ReapRefused(f"archive-no-space:{free}B-free:{total}B-needed")
    root = reap_archive_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if item["class"] == "agent-scratch":
        private_fd = reap_open_nofollow(str(root))
        os.close(private_fd)
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ReapRefused("archive-failed:archive-root-not-private")
    unsaved = item["class"] == "agent-scratch" and bool(item.get("archiveUnsaved"))  # not the protected-copy archive: it expires like any archive
    job_dir = root / (REAP_ARCHIVE_UNSAVED_OWNER if unsaved else item["owner"])
    job_dir.mkdir(exist_ok=True, mode=0o700)
    if stat.S_ISLNK(os.lstat(job_dir).st_mode):
        raise ReapRefused("archive-failed:job-dir-symlink")
    for private in (root, job_dir):  # the archive may hold secret copies: its folders are owner-only whatever they were before
        if stat.S_IMODE(os.lstat(private).st_mode) & 0o077:
            os.chmod(private, 0o700)
    fingerprint = reap_archive_fingerprint(units, collected)
    linked = next((u for u in units if u["root"] == item["path"] and u["kind"] == "git" and u.get("linked")), None)
    common = {"fingerprint": fingerprint, "stamp": collected["stamp"], "scratchEntries": collected.get("scratchEntries"),
              "gitCommonDir": linked["commonDir"] if linked else None,
              "gitDir": linked["gitDir"] if linked else None, "files": len(files) + len(secrets) + len(lfs_files), "inputBytes": total,
              "gitLinked": [(u["gitDir"], u["commonDir"], u["root"]) for u in units if u["kind"] == "git" and u.get("linked")]}
    reused = reap_archive_reuse(str(job_dir), item["path"], fingerprint) if item["class"] != "agent-scratch" else None
    if reused:
        return {**reused, **common}
    reap_archive_clean_partials()  # crashed archives of earlier passes (every job folder; the tick does this too)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(item["path"])).lstrip(".-")[:80] or "folder"
    tag = (run or uuid.uuid4().hex)[:12]
    stage = str(job_dir / f".partial-{name}-{tag}")
    pin_base = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{name}-{tag}")[:60] + "-" + uuid.uuid4().hex[:10]  # <archive-id> of the thin pins (one per bundle)
    os.mkdir(stage, 0o700)
    pins = []   # thin pins written for this archive: released again if the archive is not accepted
    barred = reap_archive_never_expires(item, REAP_ARCHIVE_UNSAVED_OWNER if unsaved else item["owner"])
    try:
        repositories = []
        for number, unit in enumerate(units):
            entry = {"root": unit["root"], "relative": os.path.relpath(unit["root"], item["path"]), "mode": unit["kind"],
                     "visited": bool(unit.get("visited"))}
            if unit["kind"] == "git":
                entry.update({k: unit[k] for k in ("head", "branch", "remotes", "linked", "commonDir", "unpushed", "dangling")})
                entry.update(tips=len(unit["tips"]), refs=unit["refs"][:500], unbundled=unit["unbundled"][:100],
                             statusLines=unit["statusLines"][:2000], untracked=unit["untracked"],
                             lfsStore=bool(unit["lfs"] and unit["lfs"]["objects"]))
                entry["bundle"] = reap_archive_bundle(unit, stage, number, total, item["path"], f"{pin_base}-{number}", barred) if unit.get("visited") else None
                if (entry["bundle"] or {}).get("thin"):
                    pins.append(entry["bundle"]["thin"])
                if entry["bundle"] is None and unit["unpushed"]:
                    raise ReapRefused("archive-failed:bundle-missing:" + entry["relative"][:80])
                entry["stagedPatch"] = reap_archive_staged_patch(unit, stage, number) if unit.get("visited") else None
                if unit.get("lfsFiles"):
                    target = os.path.join(stage, f"repo-{number}.lfs.tar.gz")
                    entry["lfs"] = {**reap_archive_tar(os.path.join(unit["commonDir"], REAP_LFS_DIR), unit["lfsFiles"], target, level=1),
                                    "restore": "tar -xzf repo-<n>.lfs.tar.gz -C <repository>/.git/lfs/objects"}
                    reap_archive_verify_tar(target, unit["lfsFiles"])
            elif unit["kind"] == "git-dir" and unit.get("visited"):
                entry["bundle"] = reap_archive_gitdir_bundle(unit, stage, number)  # None: its files go as they are
            elif unit.get("gitError"):
                entry["gitError"] = unit["gitError"]
            repositories.append(entry)
        # A stray Git directory's raw files ALWAYS stay in files.tar.gz: its bundle (`git bundle --all`) is an extra, verified copy of
        # the refs and their history, and leaves out older stash entries, submodule repositories, LFS objects, worktrees, config,
        # hooks, info/exclude and dangling commits.
        tar = reap_archive_tar(item["path"], files, os.path.join(stage, "files.tar.gz")) if files else None
        if tar:
            reap_archive_verify_tar(os.path.join(stage, "files.tar.gz"), files)
        sealed = reap_archive_tar(item["path"], secrets, os.path.join(stage, "protected.tar.gz")) if secrets or (item["class"] == "agent-scratch" and not unsaved) else None
        if sealed:
            reap_archive_verify_tar(os.path.join(stage, "protected.tar.gz"), secrets)
        thin = any((r.get("bundle") or {}).get("thin") for r in repositories)
        manifest = {"schema": 2, "kind": REAP_ARCHIVE_KIND, "reaperVersion": VERSION, "createdAt": iso(), "run": run,
                    "job": item["owner"], "jobs": item.get("jobs"), "class": item["class"], "path": item["path"], "reason": plan["reason"],
                    **({"scratchUnsaved": True} if unsaved else {}), **({"looseFiles": collected["looseFiles"]} if collected.get("looseFiles") else {}),
                    "fingerprint": fingerprint, "repositories": repositories, "soleCopySince": None,
                    "files": {**tar, "entries": [{k: f[k] for k in ("path", "kind", "bytes", "sha256", "mode")} for f in files]} if tar else None,
                    "protectedFiles": {**sealed, "entries": [{k: f[k] for k in ("path", "kind", "bytes", "sha256", "mode")} for f in secrets]} if sealed else None,
                    "leftOut": collected["skipped"], "expiredEvidence": {"count": len(collected["expired"]), "bytes": sum(e["bytes"] for e in collected["expired"]),
                                                                       "entries": collected["expired"][:REAP_ARCHIVE_LIST_MAX]},
                    "verification": {"bundles": "git bundle verify here and in an empty repository with no remote (self-contained); every saved tip reachable from the bundle heads"
                                                + ("; a thin bundle (`thin` in its entry) is verified by git bundle verify inside its recorded main repository instead" if thin else ""),
                                     "files": "tar read back: every member and only those, each sha256 equal to this manifest"},
                    "restore": "git init; git fetch <repo-n.bundle> 'refs/*:refs/ut-archive/*' (the bundle holds the whole history, no remote needed); "
                               "tar -xzf files.tar.gz -C <folder> (also a stray Git directory's raw files and files outside every repository; a stray Git directory's bundle is an extra copy); protected.tar.gz holds the .env*/.dev.vars*/.wrangler/.vercel copies (owner-only, extract with the same care)"
                               + ("; a THIN bundle (archiveBundleMode thin-local) lacks the commits its `thin.mainRepository` holds: fetch it inside that repository" if thin else "")}
        data = json.dumps(manifest, indent=1, sort_keys=True).encode("utf-8", "surrogateescape")
        fd = os.open(os.path.join(stage, "manifest.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            if os.write(fd, data) != len(data):
                raise ReapRefused("archive-failed:manifest-short-write")
            reap_durable(fd)
        finally:
            os.close(fd)
        if item["class"] == "agent-scratch" and not unsaved:
            permanent = os.open(os.path.join(stage, REAP_ARCHIVE_SCRATCH), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                record = b'{"class":"agent-scratch","automaticExpiry":false}\n'
                if os.write(permanent, record) != len(record):
                    raise ReapRefused("archive-failed:permanent-record-short-write")
                reap_durable(permanent)
            finally:
                os.close(permanent)
        final = str(job_dir / f"{name}-{time.strftime('%Y%m%dT%H%M%S', time.localtime(now()))}-{tag}")
        os.rename(stage, final)
        dfd = os.open(job_dir, REAP_DIR_FLAGS)
        try:
            reap_durable(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)  # this function's own staging folder: no partial archive is ever left as saved
        for thin in pins:  # the archive was not accepted: its pins go too
            reap_archive_pin_release(thin.get("mainRepository"), thin.get("pinRef"))
        raise
    superseded = reap_archive_supersede(str(job_dir), final, item["path"], item["owner"])  # the new one verified: its older siblings are redundant
    return {"path": final, "superseded": superseded, "manifestSha256": hashlib.sha256(data).hexdigest(), "bytes": sum(os.lstat(os.path.join(final, n)).st_size for n in os.listdir(final)),
            "bundles": sum(1 for r in repositories if r.get("bundle")), "expiredEvidence": len(collected["expired"]),
            "protectedFiles": len(secrets), "lfsObjects": len(lfs_files), "reused": False,
            "scratchHashes": {f["path"]: f["sha256"] for f in secrets} if item["class"] == "agent-scratch" and not unsaved else None, **common}


def reap_recent_users(scope: str, ids: list, seconds: float) -> list[str]:
    """Finished jobs that are not among `ids` but declared a cwd or worktree inside `scope` and finished less than `seconds` ago
    (or have no finish time yet): a later job that worked in an earlier job's clone extends that clone's expiry. An interrupted
    job whose continuation chain has finished counts with its chain's last finish, so a clone it worked in does not expire early."""
    marks = ",".join("?" * len(REAP_TERMINAL))
    cutoff = now() - seconds
    with db() as conn:
        recent = rows(conn, f"SELECT * FROM jobs WHERE status IN ({marks}) AND (finished_at IS NULL OR finished_at > ?)", (*REAP_TERMINAL, cutoff))
        for job in rows(conn, "SELECT * FROM jobs WHERE status='interrupted'"):
            clock = reap_continued_interrupted(conn, job)
            if clock is not None and clock > cutoff:
                recent.append(job)
    return [j["id"] for j in recent if j["id"] not in ids and any(reap_inside(d, scope) for d in reap_declared_paths(j))]


def reap_release_keep_lapsed(conn, source: str, value: str) -> bool:
    """A scope release's `keep` list protected paths the releasing job still needed. It lapses once the releasing job, the
    source and every job the kept paths are named for are terminal (or continued and finished) at least cloneExpiryDays ago:
    the paths are then ordinary finished-job folders. Without that, one consolidation's keep list protected four cancelled
    jobs' clones for good (2026-10-24: J-0349's keep list, 15 days after every job in it ended). Unreadable records, an
    unknown job or a live one keep the list in force."""
    days = reap_policy().get("cloneExpiryDays", 3)
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return False
    try:
        proof = json.loads(value)
        kept = proof.get("keep") or []
        by = proof.get("by")
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(kept, list) or not all(isinstance(p, str) for p in kept):
        return False
    if kept and not (isinstance(by, str) and REAP_JOB_ID.fullmatch(by)):
        return False  # a keep list whose owner is not a job (an operator, "tick", unreadable) never lapses on its own
    ids = {source}
    if isinstance(by, str) and REAP_JOB_ID.fullmatch(by):
        ids.add(by)
    for path in kept:
        ids.update(reap_job_ids(*Path(path).parts))
    for job_id in sorted(ids):
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            return False
        # The whole continuation/successor chain must have ended cloneExpiryDays ago: a live heir keeps the list.
        clock = reap_chain_clock(conn, job)
        if not clock or now() - clock < days * 86400:
            return False
    return True


def reap_clone_expired(ids: list, scope: str | None = None, concluded: bool = True) -> bool:
    """Every job the clone is named for finished (done/failed/cancelled, or interrupted with a durable continuation) at least
    cloneExpiryDays ago, and (with `scope`, the clone's path) no other job that declared that folder as its cwd or worktree
    finished more recently than that."""
    days = reap_policy().get("cloneExpiryDays", 3)
    if not ids or not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        return False
    with db() as conn:
        found = [row(conn, "SELECT * FROM jobs WHERE id=?", (i,)) for i in ids]
        early = False
        for job in found:
            if not job:
                return False
            clock = reap_job_finished_clock(conn, job)
            if not clock:
                return False
            if now() - clock < days * 86400:
                if not concluded or not reap_job_concluded(conn, job):
                    return False
                early = True
        if early:  # a later user of the clone must have concluded too, or be past the window
            if scope and reap_release_output_inside(scope):
                return False  # built release output may still ship: the clone waits for the full window
            return not (scope and reap_recent_unconcluded(conn, scope, ids, days * 86400))
    return not (scope and reap_recent_users(scope, ids, days * 86400))


def reap_open_nofollow(path: str, flags: int = REAP_DIR_FLAGS) -> int:
    """Open an absolute path component by component, including on hosts without O_NOFOLLOW_ANY."""
    if not os.path.isabs(path) or any(p == ".." for p in Path(path).parts):
        raise ReapRefused("path-not-canonical")
    fd = os.open("/", REAP_DIR_FLAGS)
    try:
        parts = Path(path).parts[1:]
        for index, part in enumerate(parts):
            child = os.open(part, flags if index == len(parts) - 1 else REAP_DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def reap_scratch_scope(path: str, private: bool = True) -> None:
    """The scratch exception is never usable as a job-cache or archive escape hatch."""
    root = str(reap_agent_scratch_root())
    if reap_canon(root) != root or reap_canon(path) != path or os.path.dirname(path) != root:
        raise ReapRefused("scratch-outside-exact-root")
    reap_vet_root(root)
    for forbidden in (reap_canon(reap_cache_root()), reap_canon(reap_archive_root())):
        if reap_inside_folded(root, forbidden) or reap_inside_folded(forbidden, root):
            raise ReapRefused("scratch-root-overlap")
    if any(reap_protected(p) for p in Path(path).parts):
        raise ReapRefused("scratch-protected-ancestor")
    fd = reap_open_nofollow(root)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or (private and stat.S_IMODE(info.st_mode) & 0o077):
            raise ReapRefused("scratch-root-not-private")
    finally:
        os.close(fd)
    if reap_cache_retention(root) not in ("unmarked", REAP_DISPOSABLE):
        raise ReapRefused("scratch-root-preserving-marker")


def reap_scratch_protected(path: str) -> bool:
    if reap_policy().get("agentScratchProtectedCopies", "keep") != "archive" or not reap_archive_on():
        return False
    try:
        reap_scratch_scope(path)
        return True
    except (ReapRefused, OSError, HostError):
        return False


def reap_scratch_idle_budget(policy: dict | None = None) -> dict:
    """The budget one scratch folder's idle walk may spend: how many entries it may list, how many bytes it may see and
    how long it may take. A host may set the three keys in its policy. A budget that cannot be read fails closed: an entry
    budget of zero stops the walk at its first entry, a byte budget of one byte keeps every folder that holds a byte, and
    a time budget of zero stops the walk at once. A byte budget of zero is no byte bound at all (bytes bound no work)."""
    policy = policy if policy is not None else reap_policy()
    def whole(key: str, fallback: int, minimum: int, closed: int) -> int:
        if key not in policy:
            return fallback
        value = policy[key]
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= minimum else closed
    return {"entries": whole("agentScratchIdleMaxEntries", AGENT_SCRATCH_IDLE_MAX_ENTRIES, 1, 0),
            "bytes": whole("agentScratchIdleMaxBytes", AGENT_SCRATCH_IDLE_MAX_BYTES, 0, 1),
            "seconds": whole("agentScratchIdleMaxSeconds", AGENT_SCRATCH_IDLE_SECONDS, 1, 0)}


def reap_scratch_changed(info) -> float:
    """Last data or metadata change. Unlike mtime, a preserved-time copy cannot backdate ctime."""
    return max(info.st_mtime, info.st_ctime)


def reap_scratch_proof_seconds(item: dict) -> float | None:
    """Honor a caller's absolute idle deadline at every re-proof, without restarting its clock."""
    seconds = item.get("idleSeconds")
    if item.get("idleDeadline") is not None:
        left = max(0.0, item["idleDeadline"] - time.monotonic())
        seconds = left if seconds is None else min(seconds, left)
    return seconds


def reap_scratch_idle_proof(path: str, policy: dict | None = None, seconds: float | None = None, window: float | None = None,
                            clones: ReapClones | None = None) -> dict:
    """Whether nothing in the folder changed within evidenceExpiryDays, and what the walk that says so spent.

    The proof covers the whole tree: the walk is descriptor-relative (a symlink is never followed, a directory swapped
    for one is never entered) and it reads max(mtime, ctime) for the root and every entry, so preserved mtimes cannot
    hide a fresh copy or metadata change. A different-device entry is refused before it can be opened or counted.
    The budget is per folder and honest: a walk that runs out of it is not idle, and the budget it spent is part of the
    answer, so the receipt says why the folder stayed. The walk's own failures keep a folder that would otherwise be
    idle: an entry it cannot read, a protected name it must not enter, and expiry turned off. `seconds` is the caller's
    own time budget: the walk stops at the first entry past that deadline."""
    policy = policy if policy is not None else reap_policy()
    budget = reap_scratch_idle_budget(policy)
    scratch = policy.get("agentScratchProtectedCopies", "keep") == "archive" and reap_scratch_protected(path)
    if seconds is not None:
        budget = {**budget, "seconds": min(budget["seconds"], max(0.0, float(seconds)))}
    proof = {"idle": False, "reason": "", "detail": "", "entries": 0, "bytes": 0, "newest": None, "budget": budget, "elapsed": 0.0}
    days = evidence_expiry_days(policy)
    if not days and window is None:
        proof["reason"] = "expiry-off"
        return proof
    # With unsavedArchiveDays shorter than the idle window, the walk takes the shorter cutoff: a folder quiet for that long is
    # only ever removed when its sole blocker is unsaved git work, which is archived first (reap_item_strict decides that
    # and keeps the folder otherwise). Quiet for the longer window too, it is idle exactly as before.
    unsaved = reap_unsaved_days(policy)
    unsaved = unsaved if 0 < unsaved < days else 0
    if window is not None:
        unsaved = 0  # a caller's own window (seconds) is the only cutoff: no unsaved-archive shortcut
    cutoff = now() - (window if window is not None else (unsaved or days) * 86400)
    started = time.monotonic()
    deadline = started + budget["seconds"]
    newest, seen, completed, clones = [0.0], set(), [False], clones or ReapClones()
    templates_cache: list[frozenset | None] = [None]

    def lazy_templates() -> frozenset:
        if templates_cache[0] is not None:
            return templates_cache[0]
        if time.monotonic() >= deadline:
            raise ReapRefused("budget-time-exceeded")
        prev_ceiling = getattr(REAP_PROBE, "ceiling", None)
        REAP_PROBE.ceiling = deadline if prev_ceiling is None else min(prev_ceiling, deadline)
        try:
            templates_cache[0] = reap_repo_templates(path, False)
        finally:
            REAP_PROBE.ceiling = prev_ceiling
        if time.monotonic() >= deadline:
            raise ReapRefused("budget-time-exceeded")
        return templates_cache[0]

    def visit(rel, name, info, level, device):
        if info is None:
            if not scratch and reap_env_template(rel) and os.path.join(path, rel) in lazy_templates():
                return False  # git-tracked env template: never stat'ed or opened here, and does not keep a clean repository
            raise ReapRefused("protected-leaf")  # a protected name is named, never stat'ed, opened or entered
        if info.st_dev != device:
            raise ReapRefused("mountpoint")
        changed = reap_scratch_changed(info)
        newest[0] = max(newest[0], changed)
        if changed > cutoff:
            raise ReapRefused("recent-change")
        proof["entries"] += 1
        if proof["entries"] > budget["entries"]:
            raise ReapRefused("budget-exceeded")
        if time.monotonic() > deadline:
            raise ReapRefused("budget-time-exceeded")
        key = (info.st_dev, info.st_ino)
        if key not in seen:  # the same measure the reaper's sizing uses: allocated blocks, a hard link or an APFS clone counted once
            seen.add(key)
            if info.st_blocks and not (stat.S_ISREG(info.st_mode) and clones.counted(info.st_size, info.st_ino, path, rel, info.st_blocks * 512, info.st_dev)):
                proof["bytes"] += info.st_blocks * 512
            if budget["bytes"] and proof["bytes"] > budget["bytes"]:
                raise ReapRefused("budget-bytes-exceeded")
        return True  # enter a directory: the whole tree is covered, the budget is what bounds the walk

    try:
        if time.monotonic() >= deadline:
            raise ReapRefused("budget-time-exceeded")
        root = os.lstat(path)
        if not stat.S_ISDIR(root.st_mode):
            raise ReapRefused("walk-root-not-a-directory")
        if root.st_dev != os.lstat(os.path.dirname(os.path.abspath(path))).st_dev:
            raise ReapRefused("mountpoint")
        newest[0] = reap_scratch_changed(root)
        if newest[0] > cutoff:
            raise ReapRefused("recent-change")
        if time.monotonic() >= deadline:
            raise ReapRefused("budget-time-exceeded")
        reap_fd_walk(path, visit, max(1, budget["entries"] + 1), deadline=deadline,
                     incomplete="budget-time-exceeded", too_deep="too-deep", scratch=scratch)
        completed[0] = True
        again = os.lstat(path)  # the same folder, still: a root that was swapped under the walk keeps the folder
        if (again.st_dev, again.st_ino) != (root.st_dev, root.st_ino):
            raise ReapRefused("walk-root-changed")
        newest[0] = max(newest[0], reap_scratch_changed(again))
        if newest[0] > cutoff:
            raise ReapRefused("recent-change")  # the root changed while the walk ran: it is not quiet
        if time.monotonic() >= deadline:
            raise ReapRefused("budget-time-exceeded")
    except ReapRefused as refusal:
        proof["reason"] = str(refusal)
    except OSError as error:
        proof["reason"], proof["detail"] = "unreadable", f"oserror:{getattr(error, 'errno', 0)}"
    proof["elapsed"] = round(time.monotonic() - started, 3)
    if proof["reason"] and proof["reason"] not in ("recent-change", "protected-leaf", "budget-exceeded", "budget-time-exceeded",
                                                   "budget-bytes-exceeded", "too-deep", "unreadable", "mountpoint"):
        proof["detail"] = proof["reason"]
        proof["reason"] = "unreadable"  # a root that is not a folder, a folder that changed under the walk, a read error
    proof["newest"] = newest[0] or None
    if not proof["reason"] and not completed[0]:
        proof["reason"] = "unreadable"  # a walk that did not finish never proves anything
    if not proof["reason"] and unsaved and window is None and newest[0] > now() - days * 86400:
        proof["reason"], proof["unsavedIdle"] = "recent-change", True  # quiet for unsavedArchiveDays only: not idle for removal
    if not proof["reason"]:
        proof["idle"], proof["reason"] = True, "idle"
    return proof


def reap_scratch_idle(path: str) -> bool:
    """Nothing in the folder (root and every entry's mtime and ctime, never following links) changed within
    evidenceExpiryDays. The walk's own budget, an unreadable entry, a protected name or expiry turned off is not idle."""
    return reap_scratch_idle_proof(path)["idle"]


def reap_item_idle_reason(item: dict) -> str:
    """Why an agent-scratch folder was kept, named by its own idle proof: what the walk saw and why it did not call it idle."""
    proof = item.get("idleProof")
    reason = proof.get("reason") if isinstance(proof, dict) else ""
    return f"idle-{reason}" if reason and reason != "idle" else "retention-preserved:unmarked"


def reap_release_evidence_superseded(name: str) -> bool:
    """True for a host-app version older than installed that is neither installed nor the rollback (both must be known), or a
    component version outside its newest RELEASE_EVIDENCE_KEEP. Anything else, and anything unreadable, is kept."""
    match = RELEASE_EVIDENCE_NAME.match(name)
    if not match:
        return False
    version = reap_version_tuple(match["version"])
    if not match["product"]:
        marks = reap_release_marks()
        if not marks["installed"] or not marks["rollback"]:
            return False
        if match["version"] in (marks["installed"], marks["rollback"]):
            return False
        return version < reap_version_tuple(marks["installed"])
    try:
        siblings = {reap_version_tuple(m["version"]) for e in os.scandir(reap_release_evidence_root())
                    if (m := RELEASE_EVIDENCE_NAME.match(e.name)) and m["product"] == match["product"] and e.is_dir(follow_symlinks=False)}
    except OSError:
        return False
    return version not in sorted(siblings)[-RELEASE_EVIDENCE_KEEP:]


def reap_release_evidence_items() -> list[dict]:
    """Every top-level folder of the release-evidence root as an item; symlinks and protected names are not items."""
    root = reap_release_evidence_root()
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    items = []
    for entry in entries:
        if reap_protected(entry.name) or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        item = {"path": reap_canon(entry.path), "root": reap_canon(root), "owner": RELEASE_EVIDENCE_OWNER, "jobs": [],
                "class": "release-evidence", "kind": "release-evidence", "ownership": "release-evidence-dir"}
        items.append({**item, "retention": reap_item_retention(item)})
    return items


REAP_SCRATCH_STATE = threading.local()   # the remembered proofs of the listing in progress (a side channel: the listing keeps its call shape)


@contextmanager
def reap_scratch_proofs_in(proofs: dict):
    previous = getattr(REAP_SCRATCH_STATE, "proofs", None)
    REAP_SCRATCH_STATE.proofs = proofs
    try:
        yield
    finally:
        REAP_SCRATCH_STATE.proofs = previous


class ReapScratchListing(list):
    """The agent-scratch items of one listing, with `report`: where it started, the cursor the next pass starts after, how many
    folders it proved this pass (`proved`), took from a remembered proof (`cached`) or could not reach (`unproved`)."""
    report: dict = {}


def reap_scratch_proof_window(policy: dict | None = None) -> list:
    """The idle windows a proof was taken for (evidenceExpiryDays, the effective unsavedArchiveDays): a remembered proof is
    reused only under the same ones."""
    policy = policy if policy is not None else reap_policy()
    days = evidence_expiry_days(policy)
    unsaved = reap_unsaved_days(policy)
    return [days, unsaved if 0 < unsaved < days else 0]


def reap_scratch_proof_identity(info) -> dict:
    return {"dev": info.st_dev, "ino": info.st_ino, "ctimeNs": info.st_ctime_ns}


def reap_scratch_proof_reusable(entry, info, policy: dict | None = None) -> dict | None:
    """A remembered idle proof of this very folder, or None. Reusable only while the folder is the same object (device, inode)
    with the same ctime, the proof is younger than AGENT_SCRATCH_PROOF_SECONDS, was taken under the same windows, and says
    something lasting (AGENT_SCRATCH_PROOF_FINAL). A `recent-change` proof is reused only while the change it named is still
    inside the shortest window, so a folder that has since gone quiet is proved again. The proof is a discovery hint only:
    removal walks the folder afresh (reap_item_retention takes the hint once, at listing time)."""
    try:
        proof = entry["proof"]
        at = float(entry["at"])
        if not isinstance(proof, dict) or proof.get("reason") not in AGENT_SCRATCH_PROOF_FINAL \
                or bool(proof.get("idle")) != (proof.get("reason") == "idle"):
            return None
        if not 0 <= now() - at < AGENT_SCRATCH_PROOF_SECONDS or entry["window"] != reap_scratch_proof_window(policy):
            return None
        if any(entry[k] != v for k, v in reap_scratch_proof_identity(info).items()):
            return None
        newest = proof.get("newest")
        if proof["reason"] in ("idle", "recent-change") and (isinstance(newest, bool) or not isinstance(newest, (int, float))):
            return None
        if proof["reason"] == "recent-change":
            windows = [d for d in entry["window"] if d]
            if not windows or newest <= now() - min(windows) * 86400:
                return None
        return {**proof, "cached": True}
    except (KeyError, TypeError, ValueError):
        return None


def reap_agent_scratch_items(deadline: float | None = None, after: str | None = None, proofs: dict | None = None) -> list[dict]:
    """Every top-level folder of the agent-scratch root as an item. Names only; symlinks and protected names are not items.

    `deadline` bounds the idle proof the listing takes: every folder's walk gets what is left of it, so one listing never
    spends more than its caller's budget on the whole root. A folder the listing could not prove is kept, unproved (a
    marker still decides), and the next pass starts at it: `after` is the cursor, the listing starts at the folder behind it
    and wraps. `proofs` (name -> remembered proof, see reap_scratch_proof_reusable) is read for folders whose identity and ctime
    are unchanged, so a folder proved lately costs no budget, and written with every proof of this listing that says something
    lasting; the caller stores it. The result's `report` names the cursor for the next pass and how many folders stay unproved."""
    root = reap_agent_scratch_root()
    proofs = proofs if proofs is not None else getattr(REAP_SCRATCH_STATE, "proofs", None)
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except FileNotFoundError:
        return ReapScratchListing()
    if after:
        entries = [e for e in entries if e.name > after] + [e for e in entries if e.name <= after]
    items = ReapScratchListing()
    policy = reap_policy()
    proved, cached, unproved, cursor, gap = 0, 0, 0, None, False
    for entry in entries:
        if reap_protected(entry.name) or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        item = {"path": reap_canon(entry.path), "root": reap_canon(root), "owner": AGENT_SCRATCH_OWNER, "jobs": [],
                "class": "agent-scratch", "kind": "agent-scratch", "ownership": "agent-scratch-dir", "idleListed": True}
        try:
            info = os.lstat(entry.path)
        except OSError:
            info = None
        hint = reap_scratch_proof_reusable((proofs or {}).get(entry.name), info, policy) if proofs and info and (proofs or {}).get(entry.name) else None
        remaining = None if deadline is None else deadline - time.monotonic()
        prove = hint is not None or remaining is None or remaining > 0
        item["idleAttempted"] = prove
        if hint is not None:
            item["idleProofHint"] = hint
            item["idleCached"] = True
        elif remaining is not None:
            item["idleSeconds"] = max(0.0, remaining)
        # Retention mutates item with its proof. Copying item before this call would silently discard that proof.
        item["retention"] = reap_item_retention(item, prove=prove)
        items.append(item)
        if not prove:
            unproved += 1
            gap = True
            continue
        if hint is not None:
            cached += 1
        else:
            proved += 1
            proof = item.get("idleProof")
            if proofs is not None and info is not None and isinstance(proof, dict) and proof.get("reason") in AGENT_SCRATCH_PROOF_FINAL:
                proofs[entry.name] = {**reap_scratch_proof_identity(info), "at": now(), "window": reap_scratch_proof_window(policy),
                                      "proof": {k: proof[k] for k in ("idle", "reason", "detail", "entries", "bytes", "newest", "budget", "elapsed", "unsavedIdle")
                                                if k in proof}}
        if not gap:
            cursor = entry.name  # the last folder before the first one this pass could not reach: the next pass starts right behind it
    items.report = {"after": after, "cursor": cursor, "proved": proved, "cached": cached, "unproved": unproved,
                    "folders": proved + cached + unproved}
    return items


def reap_scratch_proofs_load(conn) -> dict:
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (AGENT_SCRATCH_PROOFS,))
    try:
        found = json.loads(stored["value"]) if stored else {}
    except (ValueError, TypeError):
        found = {}
    return found if isinstance(found, dict) else {}


def reap_scratch_proofs_store(conn, proofs: dict, names: set) -> None:
    """Remember the proofs of the folders that still exist (newest first, at most AGENT_SCRATCH_PROOF_KEPT)."""
    kept = {k: v for k, v in proofs.items() if k in names and isinstance(v, dict)}
    for name in sorted(kept, key=lambda k: -float(kept[k].get("at") or 0))[AGENT_SCRATCH_PROOF_KEPT:]:
        del kept[name]
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (AGENT_SCRATCH_PROOFS, json.dumps(kept, sort_keys=True)))


def reap_agent_scratch_listing(conn) -> list[dict]:
    """One bounded discovery pass, resuming where the last one stopped. The cursor only chooses order, never authority.

    The caller supplies its current transaction (the tick already has one). Explicit dry-run/audit callers do not advance
    the cursor. The cursor is one name (the last folder before the first one the pass could not reach, so that one is next
    and a folder the discovery could not reach is never starved by the same first names every hour), and the idle proofs of
    the folders it did prove are remembered with the folder's identity and ctime (meta `reaper:agent-scratch-proofs`): a pass
    spends its budget on folders without a current proof, and every folder is proved within a few passes. A remembered proof
    only orders and informs; the removal proves the folder afresh.
    """
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (AGENT_SCRATCH_CURSOR,))
    proofs = reap_scratch_proofs_load(conn)
    with reap_scratch_proofs_in(proofs):
        items = reap_agent_scratch_items(time.monotonic() + AGENT_SCRATCH_LIST_SECONDS, after=stored["value"] if stored else None)
    report = getattr(items, "report", None) or {}
    if report.get("cursor"):
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (AGENT_SCRATCH_CURSOR, report["cursor"]))
    reap_scratch_proofs_store(conn, proofs, {os.path.basename(i["path"]) for i in items})
    return items


def reap_cachedir_tagged(path: str) -> bool:
    """True when the folder's top level holds a valid CACHEDIR.TAG: a plain, single-link file of this user whose first 43
    bytes are the standard signature. Only those bytes of that one file are read; anything unexpected is False."""
    try:
        fd = os.open(path, REAP_ROOT_FLAGS)
        try:
            info = os.stat(CACHEDIR_TAG, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size < len(CACHEDIR_SIGNATURE):
                return False
            tag = os.open(CACHEDIR_TAG, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                return os.read(tag, len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
            finally:
                os.close(tag)
        finally:
            os.close(fd)
    except OSError:
        return False


def reap_scoped_derived(item: dict) -> bool:
    """A derived-named dir of a git worktree in a job's cache folder or of a checkout under agent scratch (the 0.20.2 pressure branches)."""
    return item.get("kind") in REAP_PRESSURE_KINDS and os.path.basename(str(item.get("path") or "")) == item.get("kind") \
        and ((item.get("class") == "job-clone-regenerable" and item.get("ownership") in REAP_SCOPED_OWNERSHIP) or item.get("class") == "scratch-regenerable")


def reap_scoped_deadline() -> float | None:
    """The time a scoped fence walk may spend: the few seconds a cached listing gives one stored hold, and never more than the
    audit's own hard ceiling. One place decides that, so a walk cannot spend a budget its caller never agreed to."""
    slice_ = reap_name_scan_deadline()
    ceiling = getattr(REAP_PROBE, "ceiling", None)
    if slice_ is None:
        return ceiling
    return slice_ if ceiling is None else min(slice_, ceiling)


def reap_scoped_fence(item: dict, pressure: bool = True, deadline: float | None = None) -> str | None:
    """The structural reason a scoped derived dir is NOT reclaimable, else None: a target without Cargo's own marks, a vendored or misplaced
    dir, and for `dist` an allowlist miss (anything but recognisable web output, or a release shape in or beside it) and, with `pressure`, the
    disk's own reading (never a verdict an earlier part of the pass took). Applies whatever marker the dir carries. `deadline` (default:
    `reap_scoped_deadline()`, the listing's own slice and never more than the audit's hard ceiling) is the time the `dist` walk may spend:
    a listing that gives a stored hold a few seconds gives that walk the same."""
    if item["kind"] == "target" and not reap_cargo_target_recognised(item["path"]):
        return "target-not-recognised"
    placement = reap_derived_placement(item)
    if placement:
        return placement
    if item["kind"] == "dist":
        kept = reap_dist_keep_reason(item["path"], deadline)
        if kept:
            return kept
        if pressure and not (reap_scratch_pressure_on() if item.get("class") == "scratch-regenerable" else reap_pressure_now()):
            return "below-pressure-threshold"
    return None


def reap_rustc_info(path: str) -> bool:
    """True when the folder's top level holds Cargo's own `.rustc_info.json`: a plain, single-link file of this user, at most 1 MB, that parses
    as Cargo's cache (an integer `rustc_fingerprint` and an `outputs` object). `{}` or any other JSON is not Cargo's mark."""
    try:
        fd = os.open(path, REAP_ROOT_FLAGS)
        try:
            info = os.stat(REAP_RUSTC_INFO, dir_fd=fd, follow_symlinks=False)
            if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1 and info.st_size <= 1 << 20):
                return False
            leaf = os.open(REAP_RUSTC_INFO, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                with os.fdopen(leaf, "rb", closefd=False) as handle:
                    data = json.loads(handle.read((1 << 20) + 1))
            finally:
                os.close(leaf)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and type(data.get("rustc_fingerprint")) is int and isinstance(data.get("outputs"), dict)


def reap_cargo_target_recognised(path: str) -> bool:
    """A Cargo target dir is recognised by its own marks (a valid CACHEDIR.TAG, or a valid .rustc_info.json), never by its name alone."""
    return reap_cachedir_tagged(path) or reap_rustc_info(path)


def reap_derived_placement(item: dict) -> str | None:
    """Why a derived-named dir of a worktree or checkout is NOT derived output, else None. Names and one small listing only. A vendored or
    runtime tree (`resources/node/lib/node_modules`, `.vendor/node_modules`) holds copies that nothing rebuilds, and a package's own output
    sits beside that package's package.json (`dist` also beside a recognised build config). Unreadable means not derived."""
    path, root, kind = str(item.get("path") or ""), str(item.get("root") or ""), str(item.get("kind") or "")
    try:
        steps = Path(path).relative_to(root).parts[:-1]
    except ValueError:
        return "outside-root"
    if any(reap_fold(step) in REAP_VENDORED_NAMES or reap_fold(step).endswith(REAP_BUNDLE_SUFFIXES) or reap_fold(step) == "contents" for step in steps):
        return "vendored-path"   # a packaged app bundle (Foo.app/Contents/Resources/app/node_modules) holds a shipped copy, not build output
    if kind not in REAP_PACKAGE_KINDS:
        return None
    try:
        names = os.listdir(os.path.dirname(path))
        if "package.json" in names and stat.S_ISREG(os.lstat(os.path.join(os.path.dirname(path), "package.json")).st_mode):
            return None
    except OSError:
        return "package-root-unreadable"
    if kind == "dist" and any(reap_fold(name).startswith(REAP_BUILD_CONFIGS) for name in names):
        return None
    return "not-at-package-root"


def reap_dist_release_shaped(name: str) -> bool:
    """A name an installer, package, archive, signed bundle, release folder or channel manifest carries (case-folded name)."""
    return name in REAP_DIST_RELEASE_NAMES or name.endswith(REAP_DIST_RELEASE_SUFFIXES) or bool(REAP_DIST_CHANNEL.fullmatch(name))


def reap_dist_into(value) -> bool:
    """True when a package.json path value (a string) points into `dist`."""
    if not isinstance(value, str):
        return False
    value = value.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value == "dist" or value.startswith("dist/")


def reap_dist_json_into(value, depth: int = 0) -> bool:
    if depth > 6:
        return False
    if isinstance(value, str):
        return reap_dist_into(value)
    if isinstance(value, dict):
        return any(reap_dist_json_into(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return any(reap_dist_json_into(v, depth + 1) for v in value[:200])
    return False


def reap_dist_read_small(directory: str, name: str) -> str | None:
    """A plain single-link file of at most 1 MB read without following a link; None when it is anything else."""
    try:
        fd = os.open(directory, REAP_ROOT_FLAGS)
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not (stat.S_ISREG(info.st_mode) and info.st_size <= 1 << 20):
                return None
            leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                with os.fdopen(leaf, "rb", closefd=False) as handle:
                    return handle.read((1 << 20) + 1).decode("utf-8", "replace")
            finally:
                os.close(leaf)
        finally:
            os.close(fd)
    except OSError:
        return None


def reap_dist_build_signal(directory: str) -> bool:
    """A positive signal that the `dist` in `directory` is written by a build: a recognised bundler/build config beside it, a tsconfig whose
    outDir is dist, or a package.json whose scripts.build is set or whose main/module/types/bin/exports/files point into dist. Without one a
    dist may be hand-made, and it stays."""
    try:
        names = os.listdir(directory)
    except OSError:
        return False
    if any(reap_fold(name).startswith(REAP_DIST_BUILD_CONFIGS) for name in names):
        return True
    for name in names:
        if reap_fold(name).startswith("tsconfig") and reap_fold(name).endswith(".json"):
            text = reap_dist_read_small(directory, name) or ""
            for match in re.finditer(r'"outDir"\s*:\s*"([^"]*)"', text):
                if reap_dist_into(match[1]):
                    return True
    text = reap_dist_read_small(directory, "package.json")
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            return False
        if isinstance(data, dict):
            scripts = data.get("scripts")
            if isinstance(scripts, dict) and isinstance(scripts.get("build"), str) and scripts["build"].strip():
                return True
            if any(reap_dist_json_into(data.get(key)) for key in ("main", "module", "types", "typings", "bin", "exports", "files")):
                return True
    return False


def reap_dist_text_allowed(name: str) -> bool:
    """The plain text a build writes by itself (case-folded name): robots.txt, LICENSE*, *.LICENSE.txt. Any other .txt is hand-written notes."""
    return name in REAP_DIST_TEXT_NAMES or name.startswith("license") or name.endswith(".license.txt")


def reap_dist_keep_reason(path: str, deadline: float | None = None) -> str | None:
    """Why a `dist` is NOT plain build output, else None. Names only, bounded, never following a link. An allowlist: the folder is reclaimable only
    when every file in it is a recognisable web/build output type and nothing in or beside it is release-shaped (an installer, package, archive of
    any format, signed bundle, release folder or channel manifest). A nested git repository (a gh-pages worktree), a link, a file of any other
    type, anything unreadable, over budget or too deep keeps it: "dist-release-bearing" for a release shape, "dist-not-web-output" otherwise.
    0.20.2 R4: no positive build signal beside it (reap_dist_build_signal) keeps it ("dist-no-build-signal"); a versioned subfolder (v1.2.0) is a
    release shape; .txt is limited to robots.txt and licences; and `deadline` keeps it when time runs out. The default is the
    tighter of the audit's hard ceiling and the few seconds a cached listing gives one stored hold (`reap_name_scan_deadline`),
    so no caller can spend a listing's budget on a walk it never agreed to."""
    if deadline is None:
        deadline = reap_scoped_deadline()
    if not reap_dist_build_signal(os.path.dirname(path)):
        return "dist-no-build-signal"
    listed = 0
    def scan(fd, depth):
        nonlocal listed
        with os.scandir(fd) as entries:
            for entry in entries:
                listed += 1
                if listed > REAP_SCAN_ENTRIES:
                    return "dist-not-web-output"
                if deadline is not None and time.monotonic() >= deadline:
                    return "dist-scan-deadline"   # out of time: the dist is kept, never judged on a part of its listing
                name = reap_fold(entry.name)
                if reap_dist_release_shaped(name):
                    return "dist-release-bearing"
                if reap_protected(entry.name) or reap_is_git(entry.name):
                    return "dist-not-web-output"   # a nested repository or a protected leaf: not output a build wrote
                info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if REAP_DIST_VERSION_DIR.fullmatch(name):
                        return "dist-release-bearing"   # dist/v1.2.0/: a versioned folder is a published release shape
                    if depth >= REAP_DIST_DEPTH:
                        return "dist-not-web-output"
                    child = os.open(entry.name, REAP_DIR_FLAGS, dir_fd=fd)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            return "dist-not-web-output"
                        found = scan(child, depth + 1)
                        if found:
                            return found
                    finally:
                        os.close(child)
                elif not (stat.S_ISREG(info.st_mode) and (name.endswith(REAP_DIST_WEB_SUFFIXES) or reap_dist_text_allowed(name) or name.startswith(REAP_MARKER_PREFIX))):
                    return "dist-not-web-output"
        return None
    try:
        for name in os.listdir(os.path.dirname(path)):
            if reap_dist_release_shaped(reap_fold(name)):
                return "dist-release-bearing"
        fd = os.open(path, REAP_ROOT_FLAGS)
        try:
            return scan(fd, 0)
        finally:
            os.close(fd)
    except OSError:
        return "dist-not-web-output"


def reap_dist_release_bearing(path: str) -> bool:
    return reap_dist_keep_reason(path) is not None


# ---- an interrupted job whose work a durable continuation took over ---------------------------------------------------
# A job whose worker terminal vanished without a report stays `interrupted`: it never reported, so the ordinary terminal rules
# do not release its folders, and it kept them for good. A host that continues such a job records the continuation it queued
# (the same durable record it re-points the interrupted job's dependents with). With that record the old job holds nothing the
# continuation still needs, so its artifacts age exactly like a finished job's: the evidence window releases its scratch, the
# clone window releases its checkout. Every other proof (retention, protected leaves, git, other jobs' claims, a live worker
# terminal, producer locks) still runs. Without a provable interruption, without a continuation record, or with a record naming
# a continuation that does not exist, the job keeps everything, exactly as before.

def reap_iso_clock(stamp):
    """A zoned ISO-8601 clock as seconds since the epoch; a number unchanged; None when it is neither."""
    if isinstance(stamp, str):
        # UltraTerm interruption records use ISO timestamps. Require an explicit timezone;
        # never infer local time, parse numeric strings or substitute a creation/update clock.
        try:
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})", stamp)
            if not match:
                raise ValueError("not a zoned ISO timestamp")
            clock = time.strptime(match[1], "%Y-%m-%dT%H:%M:%S")
            zone = match[3]
            if clock.tm_sec > 59 or (zone != "Z" and (int(zone[1:3]) > 23 or int(zone[4:6]) > 59)):
                raise ValueError("invalid timestamp")
            # Gregorian ordinal arithmetic avoids local timezone/DST inference and adds
            # no new module dependency to the byte-for-byte embedded engine.
            year = clock.tm_year - 1
            days = 365 * year + year // 4 - year // 100 + year // 400 + clock.tm_yday - 1 - 719162
            offset = 0 if zone == "Z" else (int(zone[1:3]) * 60 + int(zone[4:6])) * 60 * (1 if zone[0] == "+" else -1)
            return days * 86400 + clock.tm_hour * 3600 + clock.tm_min * 60 + clock.tm_sec + float(match[2] or 0) - offset
        except (ValueError, OverflowError):
            return None
    return stamp


def reap_interruption_clock(conn, job: dict) -> float | None:
    """When the worker of an interrupted job vanished: the job's own interruption record, or the matching
    job.interrupted event. Never an unrelated finish clock; None when nothing proves the interruption."""
    if job.get("status") != "interrupted":
        return None
    meta = job_meta(job)
    interrupted = meta.get("interrupted")
    stamp = interrupted.get("at") if isinstance(interrupted, dict) else None
    if "interrupted" not in meta:
        event = row(conn, "SELECT ts FROM events WHERE subject=? AND kind='job.interrupted' ORDER BY id DESC LIMIT 1", (job["id"],))
        event_stamp, finished = event.get("ts") if event else None, job.get("finished_at")
        started = job.get("started_at")
        if started is not None and (not isinstance(started, (int, float)) or isinstance(started, bool)):
            return None  # a start clock that cannot be read proves nothing
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (event_stamp, finished)) \
                and abs(event_stamp - finished) < 1 and (started or 0) < event_stamp:
            stamp = event_stamp  # older hosts record interruption in the event log, not meta
    stamp = reap_iso_clock(stamp)
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not 0 < stamp <= now():
        return None
    return stamp


REAP_SUCCESSOR_CACHE: dict = {}


def reap_state_key(conn) -> str:
    """The store this connection reads, so a cached read is never taken from another one."""
    try:
        return "|".join(str(entry[2]) for entry in conn.execute("PRAGMA database_list").fetchall() if entry[2])
    except Exception:
        return ""


def reap_successor_records(conn) -> list[dict] | None:
    """The scope handoff records, parsed once per short window: the key suffix is not relied on, the record names its job."""
    stamp, key = time.monotonic(), reap_state_key(conn)
    cached = REAP_SUCCESSOR_CACHE.get(("records", key))
    if cached is not None and REAP_SUCCESSOR_CACHE.get(("at", key), 0) > stamp - 30:
        return cached
    records = []
    for record in rows(conn, "SELECT key, value FROM meta WHERE key LIKE 'cleanup:successor:%'"):
        try:
            proof = json.loads(record["value"])
        except (ValueError, TypeError, KeyError):
            return None  # a record that cannot be read proves nothing
        if not isinstance(proof, dict) or not isinstance(proof.get("job"), str) or not proof["job"].strip():
            return None
        records.append(proof)
    REAP_SUCCESSOR_CACHE[("records", key)] = records
    REAP_SUCCESSOR_CACHE[("at", key)] = stamp
    return records


def reap_resume_records(conn) -> list[dict] | None:
    """The jobs that name a source in their own resume or redrive record, parsed once per short window."""
    stamp, key = time.monotonic(), reap_state_key(conn)
    cached = REAP_SUCCESSOR_CACHE.get(("resume", key))
    if cached is not None and REAP_SUCCESSOR_CACHE.get(("resumeAt", key), 0) > stamp - 30:
        return cached
    records = []
    for job in rows(conn, "SELECT id, meta FROM jobs"):
        meta = job_meta(job)
        for name in ("resume", "redrive", "automaticRecovery"):
            entry = meta.get(name)
            if isinstance(entry, dict) and isinstance(entry.get("from"), str) and entry["from"].strip():
                records.append({"job": job["id"], "from": entry["from"].strip()})
    REAP_SUCCESSOR_CACHE[("resume", key)] = records
    REAP_SUCCESSOR_CACHE[("resumeAt", key)] = stamp
    return records


def reap_continuation_ids(conn, job_id: str) -> list[str] | None:
    """The jobs this job's work continued in, or None when a record cannot be read.

    Three records: the continuation the host queued for it (an interrupted job's continuation, a failed job's redrive child),
    keyed by the job id; the successor that accepted its scope, which the host keys by the source's terminal id, so it is
    found by the job the record names; and the job that names this one in its own resume or redrive record, which survives a
    second redrive that overwrote the first record. A released scope does not end the chain: the successor is still followed,
    because the heir that released it may still be working."""
    ids = []
    record = row(conn, "SELECT value FROM meta WHERE key=?", ("interrupt-heir:" + job_id,))
    heir = record.get("value") if record else None
    if isinstance(heir, str) and heir.strip():
        ids.append(heir.strip())
    records = reap_successor_records(conn)
    if records is None:
        return None  # a record that cannot be read proves nothing
    for proof in records:
        if proof.get("job") != job_id:
            continue
        successor = proof.get("successor")
        if not isinstance(successor, str) or not successor.strip():
            return None
        ids.append(successor.strip())
    resumed = reap_resume_records(conn)
    if resumed is None:
        return None
    for record in resumed:
        if record.get("from") == job_id:
            ids.append(record["job"])
    return list(dict.fromkeys(ids))


def reap_chain_clock(conn, job: dict, depth: int = 0, seen: set | None = None) -> float | None:
    """The latest finish in a job's continuation chain, or None while any job in that chain is still live.

    Every job in the chain counts, whatever its status: the continuation the host queued for it and the successor that
    accepted its scope. A job that is queued, approved, running, blocked or parked is still live, so the work it holds is
    not finished and the source keeps everything. A missing job, a cycle, a chain deeper than the cap or a clock that
    cannot be proved keeps everything too."""
    if depth > 8:
        return None
    job_id = job.get("id")
    if not isinstance(job_id, str) or not job_id:
        return None
    seen = seen if seen is not None else set()
    if job_id in seen:
        return None  # a cycle proves nothing
    seen.add(job_id)
    successors = reap_continuation_ids(conn, job_id)
    if successors is None:
        return None
    if job.get("status") == "interrupted":
        base = reap_interruption_clock(conn, job)
        if base is None:
            return None
        if not successors:
            # No continuation, no accepted successor and no job resumed from it: nothing carries its work on. It never
            # finished, so it keeps everything for `interruptedExpiryDays` after its verified interruption (0: for good);
            # then it is a failed job for every window (its folders age from that clock). Pins on it are unchanged: see reap_pin_released.
            expiry = reap_policy_days("interruptedExpiryDays", INTERRUPTED_EXPIRY_DAYS)
            if not expiry or now() - base < expiry * 86400:
                return None
    elif job.get("status") in REAP_TERMINAL:
        base = job.get("finished_at")
        if not isinstance(base, (int, float)) or isinstance(base, bool) or base <= 0:
            return None
    else:
        return None  # a live job in the chain
    # The clock must belong to this job's own lifetime: after the job was created, and after it started when the host
    # recorded a start. A job with no recorded start is anchored on its creation.
    created = job.get("created_at")
    if not isinstance(created, (int, float)) or isinstance(created, bool) or base < created:
        return None
    started = job.get("started_at")
    if started is not None and (not isinstance(started, (int, float)) or isinstance(started, bool)):
        return None  # a start clock that cannot be read proves nothing
    if isinstance(started, (int, float)) and base < started:
        return None
    latest = base
    for successor_id in successors:
        successor = row(conn, "SELECT * FROM jobs WHERE id=?", (successor_id,))
        if not successor:
            return None
        successor_created = successor.get("created_at")
        if not isinstance(successor_created, (int, float)) or isinstance(successor_created, bool):
            return None
        if successor_created < created:
            return None  # the continuation was queued before this job existed: it cannot be this job's continuation
        if isinstance(started, (int, float)) and successor_created < started:
            return None
        later = reap_chain_clock(conn, successor, depth + 1, seen)
        if later is None:
            return None
        latest = max(latest, later)
    return latest


def reap_continued_interrupted(conn, job: dict) -> float | None:
    """The clock from which an interrupted job's artifacts may age, else None.

    The continuation record is the host's own: the id of the job it queued to continue the interrupted one. The whole
    continuation chain must have finished: a continuation that is still queued, waiting for approval or working may still
    need the source's folders, so the source keeps everything until that work is done. The clock is the latest finish in
    the chain (the source's own interruption, then every continuation's), so nothing ages before the last work stopped.

    A record that names a continuation that does not exist, or a chain that never ends, proves nothing: the job keeps
    everything, exactly as before."""
    if job.get("status") != "interrupted":
        return None
    return reap_chain_clock(conn, job)


def reap_job_finished_clock(conn, job: dict) -> float | None:
    """When a job's artifacts may start aging: its finish time, or the clock of an interrupted job whose whole continuation
    chain has finished. None while the job is still live (nothing may age)."""
    if job.get("status") in REAP_TERMINAL:
        return job.get("finished_at")
    return reap_continued_interrupted(conn, job)


def reap_job_unsaved_window(job_id: str | None) -> bool:
    """The job finished (done/failed/cancelled, or interrupted past its continuation or `interruptedExpiryDays`) at least
    `unsavedArchiveDays` ago: its folders may go once the unsaved git work in them is archived (the shorter window of
    reap_scratch_expired; a folder with nothing unsaved still waits for evidenceExpiryDays)."""
    days = reap_unsaved_days()
    if not job_id or not days or not evidence_expiry_days(reap_policy()):
        return False
    with db() as conn:
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            return False
        clock = reap_job_finished_clock(conn, job)
        return bool(clock) and (now() - clock >= days * 86400 or reap_job_concluded(conn, job))


def reap_scratch_expired(job_id: str | None) -> bool:
    """The job finished (done/failed/cancelled, or interrupted with a durable continuation) at least
    evidenceExpiryDays ago."""
    days = evidence_expiry_days(reap_policy())
    if not job_id or not days:
        return False
    with db() as conn:
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            return False
        clock = reap_job_finished_clock(conn, job)
        return bool(clock) and (now() - clock >= days * 86400 or reap_job_concluded(conn, job))


# ---- protected leaves: identities before and after, from lstat and listings only -------------------------------------

def reap_preserved_leaves(path: str, root: str) -> list[str]:
    """Protected names that sit directly in each directory from the item's parent up to its root. Names only, listed
    descriptor-relative: the root is opened with no symlink in any component, each directory down to the item's parent
    with O_NOFOLLOW and compared by device and inode with the lstat that chose it, so a directory swapped for a symlink
    (to a protected root, say) is never listed. A protected name on the way down is never opened. Any failure refuses."""
    parent = os.path.dirname(path)
    if not reap_inside(parent, root):
        raise ReapRefused("preserved-inventory-incomplete")
    steps = [] if parent == root else Path(parent).relative_to(root).parts
    if any(reap_protected(step) for step in steps):
        raise ReapRefused("preserved-inventory-incomplete")
    levels, fd = [], None
    try:
        fd = os.open(root, REAP_ROOT_FLAGS)
        for depth in range(len(steps) + 1):
            with os.scandir(fd) as entries:
                names = sorted(entry.name for entry in entries)
            levels.append(os.path.join(root, *steps[:depth]))
            levels.append([name for name in names if reap_protected(name)])
            if depth == len(steps):
                break
            info = os.stat(steps[depth], dir_fd=fd, follow_symlinks=False)
            child = os.open(steps[depth], REAP_DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            opened = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ReapRefused("preserved-inventory-incomplete")
    except OSError:
        raise ReapRefused("preserved-inventory-incomplete")
    finally:
        if fd is not None:
            os.close(fd)
    found = []
    for directory, protected in zip(reversed(levels[0::2]), reversed(levels[1::2])):  # the item's parent first, the root last
        found.extend(os.path.join(directory, name) for name in protected)
    return found


def reap_identity(leaf: str) -> dict:
    """The identity of one protected leaf from ONE lstat of the leaf itself. A protected leaf is never entered: this never
    lists, opens or stats anything below it and never reads a byte, so a receipt carries no name, content or environment
    value from BELOW the leaf. It does carry the leaf's own name (`path`, for example `.env.production` or `.wrangler`). It proves only the leaf ROOT's metadata (type, device, inode, mode, link count, size, mtime, ctime).
    `rootMetaDigest` is the sha256 of the JSON list of the first eight REAP_IDENTITY_KEYS values, in that order, so a reader
    can recompute it. What cannot be measured without entering is recorded as unmeasured, never as 0: a directory's entry
    count and the bytes below it are null and `unverified` names what no check has seen. Adding, removing or renaming a direct
    child normally moves the directory's own mtime and ctime, but a rewrite of a file deeper down, or a same-size content
    change, leaves the root's metadata as it was and is NOT detected."""
    info = os.lstat(leaf)
    mode = info.st_mode
    kind = "dir" if stat.S_ISDIR(mode) else "link" if stat.S_ISLNK(mode) else "file" if stat.S_ISREG(mode) else "other"
    fields = [kind, info.st_dev, info.st_ino, mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return {"path": leaf, "kind": kind, "dev": info.st_dev, "ino": info.st_ino, "mode": mode, "nlink": info.st_nlink,
            "size": info.st_size, "mtimeNs": info.st_mtime_ns, "ctimeNs": info.st_ctime_ns,
            "scope": REAP_IDENTITY_SCOPE, "entries": None, "bytes": None,
            "unverified": "subtree-entries-and-contents" if kind == "dir" else "link-target" if kind == "link" else "file-contents",
            "rootMetaDigest": hashlib.sha256(json.dumps(fields).encode()).hexdigest()}


def reap_changed_identities(before: list[dict]) -> list[str]:
    changed = []
    for entry in before:
        try:
            after = reap_identity(entry["path"])
        except (OSError, ReapRefused):
            after = None
        if after is None or any(after[key] != entry[key] for key in REAP_IDENTITY_KEYS):
            changed.append(entry["path"])
    return changed


# ---- producer locks: a build queue's own per-project flocks (the host names its state folder: reap_queue_state) ----

def reap_queue_lock(project: str) -> Path:
    """The lock file a build queue takes for one project: <queue state>/projects/<name>-<sha256(path)[:16]>.lock."""
    absolute = str(Path(project).expanduser().resolve())
    digest = hashlib.sha256(absolute.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    safe = "".join(c for c in (Path(absolute).name or "project") if c.isalnum() or c in "-_").rstrip("-").lower()[:32]
    return reap_queue_state() / "projects" / f"{safe}-{digest}.lock"


def reap_cargo_locks(target: str) -> list[Path]:
    """Bounded two-level names walk, never glob below a protected name, symlink or mount."""
    found, listed = [], 0
    if any(reap_protected(part) for part in Path(target).parts):
        raise ReapRefused("protected-cargo-root")
    device = os.lstat(target).st_dev
    def walk(fd, path, depth):
        nonlocal listed
        with os.scandir(fd) as entries:
            for entry in entries:
                listed += 1
                if listed > REAP_WALK_ENTRIES:
                    raise ReapRefused("cargo-lock-scan-incomplete")
                if reap_protected(entry.name) or reap_is_git(entry.name):
                    continue
                info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if info.st_dev != device:
                    raise ReapRefused("cargo-lock-crosses-device")
                childpath = path / entry.name
                if entry.name in (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock"):
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                        raise ReapRefused("cargo-lock-unsafe:" + entry.name)
                    found.append(childpath)
                elif depth < 2 and stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, REAP_DIR_FLAGS, dir_fd=fd)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise ReapRefused("cargo-lock-identity-changed")
                        walk(child, childpath, depth + 1)
                    finally:
                        os.close(child)
    fd = os.open(target, REAP_ROOT_FLAGS)
    try:
        walk(fd, Path(target), 0)
    finally:
        os.close(fd)
    return found


@contextmanager
def reap_locks(paths: list[Path], create: bool):
    """Nonblocking exclusive flocks held until the block ends, on the SAME canonical lock files the producer takes
    (same state directory and key as reap_queue_lock). A busy or unobtainable lock preserves the item. A
    symlinked lock file is never followed. The producer's stale-lock cleanup unlinks a lock file it can lock, so a lock
    taken on a file that is no longer the one at its path excludes no writer: that preserves the item too. Without create
    (audits, dry runs) only lock files that already exist are probed, so nothing is written."""
    held = []
    try:
        for path in paths:
            try:
                if create:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o666)
                else:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                continue  # an absent lock file has no holder
            except OSError:
                raise ReapRefused(f"lock-unavailable:{path.name}")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise ReapRefused(f"lock-busy:{path.name}")
            try:
                taken, current = os.fstat(fd), os.lstat(path)
                stable = (taken.st_dev, taken.st_ino) == (current.st_dev, current.st_ino) and stat.S_ISREG(current.st_mode)
            except OSError:
                stable = False
            if not stable:
                os.close(fd)
                raise ReapRefused(f"lock-unstable:{path.name}")
            held.append(fd)
        yield len(held)
    finally:
        for fd in held:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


# ---- receipts: append-only, one JSON object per line, per item -------------------------------------------------

def reap_durable(fd: int) -> None:
    """F_FULLFSYNC asks the drive to flush its cache, which fsync alone does not on macOS; fsync where unsupported."""
    fullsync = getattr(fcntl, "F_FULLFSYNC", None)
    if fullsync is None:
        os.fsync(fd)
        return
    try:
        fcntl.fcntl(fd, fullsync)
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.ENOTTY, errno.EINVAL):
            raise
        os.fsync(fd)


def reap_receipt_lock(fd: int) -> None:
    """The receipt file's exclusive lock, with a bounded blocking wait. Two reaper runs (the tick and a manual reap
    of another job) append to the same day's file; the second one waits for the first record instead of failing, and only a
    wait longer than REAP_RECEIPT_LOCK_SECONDS is `receipt-unavailable:lock-timeout:<seconds>s`."""
    deadline = time.monotonic() + REAP_RECEIPT_LOCK_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise
        if time.monotonic() >= deadline:
            raise ReapRefused(f"receipt-unavailable:lock-timeout:{REAP_RECEIPT_LOCK_SECONDS:g}s")
        time.sleep(0.02)


def reap_receipt(record: dict) -> None:
    """One JSON object per line in a single append, then flushed with the directory entry. Never truncates, never follows
    a symlinked directory or receipt file. Anything short of a complete, flushed line raises ReapRefused
    `receipt-unavailable:<cause>`: a plan that is not durable removes nothing."""
    owner = getattr(REAP_CLEANUP_OWNER, "held", None)
    line = (json.dumps({"v": 2, "ts": now(), "at": iso(), "pid": os.getpid(),
                        "cleanupOwnerRun": owner["run"] if owner else None, **record}, sort_keys=True, default=str) + "\n").encode()
    name = f"receipts-{time.strftime('%Y%m%d', time.localtime(now()))}.jsonl"
    try:
        directory = reap_receipt_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        dfd = os.open(directory, REAP_DIR_FLAGS)
    except OSError as error:
        raise ReapRefused("receipt-unavailable:" + reap_named(error))
    try:
        info = os.fstat(dfd)
        if info.st_uid != os.getuid():
            raise ReapRefused("receipt-unavailable:foreign-directory")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(dfd, 0o700)
        fd = os.open(name, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        try:
            # Serialize appenders so a previous ENOSPC fragment cannot swallow the next record.
            reap_receipt_lock(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ReapRefused("receipt-unavailable:not-a-private-file")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            if info.st_size:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    line = b"\n" + line
            written = os.write(fd, line)
            if written != len(line):
                # One record is one append; the remainder is never written separately, another writer may be between.
                try:
                    os.write(fd, b"\n")  # end the fragment so the next record starts on its own line
                except OSError:
                    pass
                raise ReapRefused(f"receipt-unavailable:short-write:{written}/{len(line)}")
            reap_durable(fd)
        finally:
            os.close(fd)
        reap_durable(dfd)
    except OSError as error:
        raise ReapRefused("receipt-unavailable:" + reap_named(error))
    finally:
        os.close(dfd)


# ---- ownership: which job an artifact belongs to ---------------------------------------------------------------

def reap_clone_roots() -> list[tuple[str, list[str]]]:
    """Job clones/worktrees by name in every clone base the host names (reap_clone_bases): <base>/*-jNNNN*, <base>/jNNNN-*,
    and in a base with a required prefix only names that start with it (<base>/.jNNNN*). Names only."""
    found = []
    for base, prefix in reap_clone_bases():
        try:
            entries = sorted(os.scandir(base), key=lambda e: e.name)
        except FileNotFoundError:
            continue
        except OSError as error:  # an unreadable root is not an empty one: nothing may be marked reaped on its word
            raise HostError(f"cannot list {base}: {error.__class__.__name__}")
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            ids = reap_job_ids(entry.name)
            if prefix and not entry.name.startswith(prefix):
                continue
            if ids:
                found.append((reap_canon(entry.path), ids))
    return found


def reap_clone_base_paths() -> list[str]:
    """The clone bases for boundary comparisons: each base's parent canonical, its own name taken as written, so a base that
    is itself a symlink never matches the canonical path of a clone found through it (such clones are kept)."""
    return [os.path.join(reap_canon(Path(base).parent), Path(base).name) for base, _ in reap_clone_bases()]


def reap_declared_paths(job: dict) -> list[str]:
    """Machine-recorded cwd, worktrees and path claims, never free text from a prompt or brief."""
    meta = job_meta(job)
    declared = [job.get("cwd")] + list(meta.get("worktrees") or []) + list(meta.get("paths") or [])
    return [reap_canon(Path(str(p)).expanduser()) for p in declared if isinstance(p, str) and p.strip().startswith(("/", "~"))]


def reap_collection_roots() -> list[str]:
    """Folders that hold other work and never belong to one job: /, the home folder, every clone base, the user cache folder, the job-cache and
    agent-scratch roots. A declared path equal to one of them, or above one, names a place the job merely started in."""
    roots = ["/", reap_canon(Path.home()), reap_canon(Path.home() / ".cache"), reap_canon(reap_cache_root()),
             reap_canon(reap_agent_scratch_root()), *reap_clone_base_paths()]
    return sorted({r for r in roots if r})


def reap_broad_declared(path: str, roots: list[str] | None = None) -> bool:
    """A collection root or any ancestor of one: it claims none of what lies under it (a specific worktree or folder still does)."""
    return any(reap_inside(root, path) for root in (roots if roots is not None else reap_collection_roots()))


_REAP_LINKED: dict = {}


def reap_linked_cached(root: str) -> bool:
    """reap_linked_worktree, remembered for 30 seconds so an audit over hundreds of jobs asks git once per path."""
    stamp = time.monotonic()
    hit = _REAP_LINKED.get(root)
    if hit is None or stamp - hit[0] > 30:
        try:
            hit = (stamp, reap_linked_worktree(root))
        except ReapRefused:
            hit = (stamp, False)
        _REAP_LINKED[root] = hit
    return hit[1]


def reap_job_roots(job: dict, clones: list) -> list[tuple[str, str]]:
    """(clone root, how ownership is known) for one job: its named clones, plus declared linked worktrees. A declared
    main checkout (many jobs run in one shared checkout) is not the job's to reap and is not listed at all."""
    roots = [(root, "name-pattern") for root, ids in clones if job["id"] in ids]
    bases = reap_clone_base_paths()
    for declared in reap_declared_paths(job):
        if os.path.isdir(declared) and not any(declared == r for r, _ in roots) \
                and os.path.dirname(declared) in bases and reap_linked_cached(declared):
            roots.append((declared, "declared-worktree"))
    return roots


def reap_repo_of(path: str, root: str) -> str:
    """The git repository an item belongs to: the nearest directory at or above it, up to the clone root, holding
    a .git entry. A clone root that is only a folder of several repositories (j0268-core/*) is handled per repository."""
    current = os.path.dirname(path)
    while reap_inside(current, root):
        if os.path.lexists(os.path.join(current, ".git")):
            return current
        if current == root:
            break
        current = os.path.dirname(current)
    return root


def reap_cache_worktree_items(job: dict, subdir: str, deadline: float | None = None) -> tuple[list[dict], bool]:
    """Derived dirs inside a git worktree or clone that sits in a job's cache folder (<cache>/<job>/<dir> with a `.git` entry): node_modules,
    .next, dist, Cargo target dirs and the like, as `job-clone-regenerable` items of ownership "cache-worktree". Names only. A Cargo `target`
    is listed only when Cargo's own marks are on it. Whether one may go is decided per item, later: git-ignored and untracked, no protected
    leaf inside, retention, claims (a parked job releases them only under pressure), locks and open handles."""
    if not os.path.lexists(os.path.join(subdir, ".git")) or any(reap_protected(part) for part in Path(subdir).parts):
        return [], False
    found, partial = reap_scan_clone(subdir, deadline)
    items = []
    for path, kind in found:
        if kind not in REAP_PRESSURE_KINDS or (kind == "target" and not reap_cargo_target_recognised(path)):
            continue
        item = {"path": path, "root": subdir, "repo": reap_repo_of(path, subdir), "owner": job["id"], "jobs": [job["id"]],
                "class": "job-clone-regenerable", "kind": kind, "ownership": REAP_CACHE_WORKTREE}
        if reap_derived_placement(item):
            continue  # a vendored copy or a folder that is no package's output is not offered at all
        items.append({**item, "retention": reap_item_retention(item)})
    return items, partial


def reap_job_items(job: dict, clones: list, audit_dirs: bool = True, deadline: float | None = None, *,
                   include_offloaded: bool = True) -> tuple[list[dict], list[str]]:
    """Everything a job left behind that the reaper could remove, as items. Names only. Whole clones come last."""
    items, notes, clone_items = [], [], []
    for root, how in reap_job_roots(job, clones):
        found, incomplete = reap_scan_clone(root, deadline)
        if incomplete:
            notes.append(f"scan incomplete: {root}")
        ids = reap_job_ids(os.path.basename(root)) if how == "name-pattern" else [job["id"]]
        for path, kind in found:
            item = {"path": path, "root": root, "repo": reap_repo_of(path, root), "owner": job["id"], "jobs": ids,
                    "class": "job-clone-regenerable", "kind": kind, "ownership": how}
            items.append({**item, "retention": reap_item_retention(item)})
        if how == "name-pattern" and not incomplete:  # the clone itself, after its outputs
            whole = {"path": root, "root": reap_canon(os.path.dirname(root)), "repo": root, "owner": job["id"], "jobs": ids,
                     "class": "job-clone-root", "kind": "clone", "ownership": how}
            retention = reap_item_retention(whole)
            if retention == REAP_DISPOSABLE:  # listed only once removable: before expiry, or marked kept, the clone is not an item
                clone_items.append({**whole, "retention": retention})
    cache = reap_cache_root() / job["id"]
    try:
        with os.scandir(cache) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if not reap_protected(entry.name) and not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                    item = {"path": reap_canon(entry.path), "root": reap_canon(cache), "owner": job["id"], "jobs": [job["id"]],
                            "class": "job-cache-subdir", "kind": "cache-subdir", "ownership": "job-cache-dir"}
                    derived, partial = reap_cache_worktree_items(job, item["path"], deadline)
                    if partial:
                        notes.append(f"scan incomplete: {item['path']}")
                    if derived:
                        item["hasDerived"] = True  # the folder itself is judged after what it holds
                    items.extend(derived)
                    items.append({**item, "retention": reap_item_retention(item)})
                elif include_offloaded and not reap_protected(entry.name) and entry.is_symlink():
                    # Offloaded to the overflow volume: the same folder under the same rules, reached through its link. Before
                    # 0.18.2 such folders were never listed, so they never expired and the overflow volume only grew.
                    link = os.path.join(reap_canon(cache), entry.name)
                    moved = reap_offloaded_mirror(link)
                    if moved:
                        item = {"path": moved, "root": os.path.dirname(moved), "link": link, "owner": job["id"], "jobs": [job["id"]],
                                "class": "job-cache-subdir", "kind": "cache-subdir", "ownership": "job-cache-dir-offloaded"}
                        items.append({**item, "retention": reap_item_retention(item)})
    except FileNotFoundError:
        pass
    except OSError:
        notes.append(f"unreadable: {cache}")
    for item in items:
        if item["class"] == "job-cache-subdir" and os.path.basename(item["path"]) in REAP_OUTPUT_KINDS and reap_output_registry_present(item["path"]):
            targeted = reap_output_item(job["id"], item["path"])
            if targeted:
                item.update(targeted)
    return items + clone_items, notes


# ---- exact terminal-job outputs (never a source-root permission) ------------------------------------------------

def reap_output_registry_present(path: str) -> bool:
    """Cheap capability discovery only; this never grants authority or reads a record."""
    registry = reap_queue_state() / "output-producers" / (hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest() + ".json")
    try:
        info = os.lstat(registry)
        return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
    except OSError:
        return False


def reap_output_item(owner: str, path: str) -> dict | None:
    """Reconstruct the source/output association from host-owned paths, not a caller's manifest.
    Detached output is only <cache>/<job>/{target,node_modules}, beside one declared source checkout.
    Ambiguous declarations, source symlinks, main shared checkouts and release trees are not inferred."""
    if os.path.basename(path) not in REAP_OUTPUT_KINDS or reap_canon(path) != path:
        return None
    with db() as conn:
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (owner,))
    if not job or job["status"] not in REAP_OUTPUT_TERMINAL:
        return None
    cache = reap_canon(reap_cache_root() / owner)
    sources = []
    for root, how in reap_job_roots(job, reap_clone_roots()):
        if reap_inside(path, root) and path != root:
            source = reap_repo_of(path, root)
            if os.path.lexists(os.path.join(source, ".git")):
                sources.append((source, root, root, how))
    if os.path.dirname(path) == cache:
        # Host path claims are machine records too; cwd is often null for managed workers.
        declared = reap_declared_paths(job) + reap_output_claims(job)
        for source in sorted(set(declared)):
            if os.path.dirname(source) == cache and source != path and os.path.basename(source) not in REAP_REGENERABLE \
                    and not os.path.islink(source) and os.path.lexists(os.path.join(source, ".git")):
                sources.append((source, source, cache, "detached-job-output"))
    sources = sorted(set(sources))
    if len(sources) != 1:
        return None
    source, source_root, root, how = sources[0]
    if how != "detached-job-output" and os.path.dirname(source_root) not in reap_clone_base_paths():
        return None  # a symlinked clone base cannot gain authority through this narrower route
    if any(reap_protected(p) for p in Path(source).parts):
        return None
    # Neither configured release data nor anything inside another derived output is a source checkout.
    if reap_inside_folded(source, reap_canon(reap_release_root())) \
            or any(reap_fold(p) in REAP_REGENERABLE for p in Path(source).relative_to(source_root).parts):
        return None
    item = {"path": path, "root": root, "source": source, "sourceRoot": source_root,
            "owner": owner, "jobs": [owner], "class": "job-derived-output", "kind": os.path.basename(path),
            "ownership": how}
    item["retention"] = reap_item_retention(item)
    return item


def reap_output_terminal_blocker(conn, job: dict, live_ids: set | None, idle: dict | None = None) -> str | None:
    """Fresh terminal proof without treating continuation/waiting on SOURCE as an output claim."""
    if job["status"] not in REAP_OUTPUT_TERMINAL:
        return "job-" + job["status"]
    stamp = job.get("finished_at")
    if job["status"] == "interrupted":
        # Explicit clocks supersede finished_at. Older hosts need a matching
        # interruption event, never an unrelated stale finish clock.
        stamp = reap_interruption_clock(conn, job)
    else:
        stamp = reap_iso_clock(stamp)
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not 0 < stamp <= now() - REAP_SETTLE_SECONDS:
        return "output-terminal-time-unverified"
    if live_ids is None:
        return "terminal-state-unknown"
    terminal = job.get("terminal_id")
    if terminal:
        if terminal in live_ids and not reap_open_terminal_past_grace(job, idle):
            return "worker-terminal-still-open"
        record = row(conn, "SELECT status FROM cleanup_records WHERE terminal_id=?", (terminal,))
        if record and record["status"] != "closed":
            return "cleanup-" + record["status"]
        if any(j["status"] not in REAP_TERMINAL for j in
               rows(conn, "SELECT status FROM jobs WHERE terminal_id=? AND id!=?", (terminal, job["id"]))):
            return "terminal-shared-with-live-job"
    return None


def reap_output_claims(job: dict, outputs_only: bool = False) -> list[str]:
    """Explicit machine paths, including UltraTerm meta.paths, never prose.
    paths/output declarations claim both ancestors and descendants; cwd/worktrees only claim
    outputs they enter, so a source-only continuation does not itself own detached output.
    Malformed claims fail closed. Source ownership remains cwd/worktrees, not meta.paths.
    """
    meta = job_meta(job)
    if job.get("meta"):
        try:
            raw = json.loads(job["meta"]) if isinstance(job["meta"], str) else job["meta"]
            if not isinstance(raw, dict):
                raise ValueError("invalid job metadata")
        except (ValueError, TypeError):
            raise ReapRefused("output-declarations-unverified:" + job["id"])
    cwd = job.get("cwd")
    worktrees = meta.get("worktrees", [])
    if (cwd is not None and (not isinstance(cwd, str) or not cwd.startswith("/") or ".." in Path(cwd).parts)) \
            or not isinstance(worktrees, list) \
            or not all(isinstance(p, str) and p.startswith("/") and ".." not in Path(p).parts for p in worktrees):
        raise ReapRefused("output-declarations-unverified:" + job["id"])
    paths = [] if outputs_only else list(reap_declared_paths(job))
    for key in ("paths", "outputPaths", "outputs", "buildOutputs", "targetDir", "cargoTargetDir"):
        value = meta.get(key, [])
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, list) or not all(isinstance(p, str) and p.startswith("/") and ".." not in Path(p).parts for p in values):
            raise ReapRefused("output-declarations-unverified:" + job["id"])
        paths.extend(reap_canon(p) for p in values)
    return sorted(set(paths))


def reap_output_authority(item: dict) -> dict:
    trusted = reap_output_item(item["owner"], item["path"])
    if not trusted or any(trusted.get(k) != item.get(k) for k in ("source", "sourceRoot", "root", "ownership", "jobs")):
        raise ReapRefused("output-source-ambiguous")
    with db() as conn:
        jobs = rows(conn, "SELECT * FROM jobs")
        owner = next((j for j in jobs if j["id"] == item["owner"]), None)
        if not owner:
            raise ReapRefused("owner-unknown")
        blocker = reap_output_terminal_blocker(conn, owner, reap_live_ids())
        if blocker:
            raise ReapRefused(blocker)
        releases = rows(conn, "SELECT key, value FROM meta WHERE key LIKE 'cleanup:released:%'")
        lapsed = {r["key"]: reap_release_keep_lapsed(conn, r["key"].split(":", 2)[2], r["value"]) for r in releases}
    for record in releases:
        try:
            proof = json.loads(record["value"])
            kept = proof.get("keep", [])
            if not isinstance(kept, list) or not all(isinstance(p, str) and p.startswith("/") for p in kept):
                raise ValueError("invalid keep paths")
        except (ValueError, TypeError, AttributeError):
            raise ReapRefused("output-release-claims-unverified")
        if lapsed.get(record["key"]):
            continue
        for path in kept:
            if reap_inside_folded(item["path"], reap_canon(path)) or reap_inside_folded(reap_canon(path), item["path"]):
                raise ReapRefused("kept-by-release:" + path)
    inventory = []
    for job in jobs:
        claims = reap_output_claims(job)
        outputs = reap_output_claims(job, outputs_only=True)
        # Other interrupted jobs remain conservative live claimants; only this owner has a terminal proof.
        if job["id"] != item["owner"] and job["status"] not in REAP_TERMINAL:
            if any(reap_inside_folded(p, item["path"]) for p in claims) \
                    or any(reap_inside_folded(item["path"], p) for p in outputs):
                raise ReapRefused("output-claimed-by:" + job["id"])
        inventory.append((job["id"], job["status"], claims, outputs))
    ownership = globals().get("reap_output_ownership")
    if not callable(ownership):
        raise ReapRefused("output-producer-unverified:host-ownership-interface-required")
    producer = ownership(item["source"], item["path"])
    reap_output_producer_proof(item, producer, reap_output_projects(item["source"], item["path"], item["root"]))
    return {"producer": producer, "source": "host-exact-output", "owner": item["owner"], "status": owner["status"],
            "finishedAt": owner.get("finished_at"), "terminal": owner.get("terminal_id"), "claims": inventory}


def reap_output_projects(source: str, output: str, root: str) -> list[str]:
    projects = {source}
    current = os.path.dirname(output)
    while reap_inside(current, root):
        projects.add(current)
        if current == root:
            break
        current = os.path.dirname(current)
    return sorted(projects)


def reap_registered_output_ownership(source: str, output: str) -> dict:
    """Read a producer-written registry record; absence never permits adoption of an old output.
    The queue writes this while holding the same permanent project locks this caller holds.
    Same-user cooperative exclusion only: not protection against a malicious writer bypassing the queue.
    """
    root = reap_queue_state() / "output-producers"
    digest = hashlib.sha256(output.encode("utf-8", "surrogateescape")).hexdigest()
    path = root / (digest + ".json")
    try:
        fence = reap_fence(str(root), str(reap_queue_state()))
        queue_fd = reap_open_fence(fence)
        try:
            parent_fd = os.open(root.name, REAP_DIR_FLAGS, dir_fd=queue_fd)
        finally:
            os.close(queue_fd)
        try:
            reap_expect(parent_fd, fence[-1][1], fence[-1][2], "output-registry-directory-changed")
            if os.fstat(parent_fd).st_mode & 0o077:
                raise ReapRefused("output-producer-unverified:unsafe-registry-directory")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 65536:
                raise ReapRefused("output-producer-unverified:unsafe-registry")
            raw = os.read(fd, 65537)
        finally:
            os.close(fd)
        record = json.loads(raw)
    except (OSError, ValueError, UnicodeError) as error:
        raise ReapRefused("output-producer-unverified:registry:" + reap_named(error)) from error
    if not isinstance(record, dict) or record.get("source") != source or record.get("output") != output:
        raise ReapRefused("output-producer-unverified:registry-association")
    trusted = reap_output_item(record.get("owner"), output)
    if not trusted or trusted["source"] != source:
        raise ReapRefused("output-producer-unverified:registry-owner")
    projects = reap_output_projects(source, output, trusted["root"])
    lock_projects = record.get("lockProjects")
    if not isinstance(lock_projects, list) or not all(p in lock_projects for p in projects):
        raise ReapRefused("output-producer-unverified:registry-locks")
    for project in projects:
        try:
            info = os.lstat(reap_queue_lock(project))
        except OSError as error:
            raise ReapRefused("output-producer-unverified:lock-missing") from error
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ReapRefused("output-producer-unverified:lock-unsafe")
    for key, directory in (("sourceIdentity", source), ("outputIdentity", output)):
        identity = record.get(key)
        info = os.lstat(directory)
        if not isinstance(identity, dict) or not stat.S_ISDIR(info.st_mode) or any(
                identity.get(k) != v for k, v in (("dev", info.st_dev), ("ino", info.st_ino))):
            raise ReapRefused("output-producer-unverified:registry-identity:" + key)
    if record.get("state") != "finished":
        producer = record.get("producer")
        pid = producer.get("pid") if isinstance(producer, dict) else None
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ReapRefused("output-producer-unverified:registry-producer")
        table = reap_process_table()
        if any(str(number) == str(pid) for number, _ in table["commands"]):
            raise ReapRefused("output-producer-unverified:producer-still-active")
        # A dead producer's exact output is still checked under its locks, including Cargo locks.
        if record.get("state") != "active":
            raise ReapRefused("output-producer-unverified:registry-state")
    proof = {k: record.get(k) for k in ("protocol", "source", "output", "owner", "kind", "claimInventory")}
    proof["projects"] = projects
    reap_output_producer_proof(trusted, proof, projects)
    return proof


@contextmanager
def reap_output_producer_guard(source: str, output: str):
    """Cooperative producer protocol, NOT an OS sandbox or an all-process exclusion claim.

    Required host interface: reap_output_ownership(source, output) returns a FRESH record
    {protocol: 'trimreaper-project-locks-v1', source, output, owner, kind,
     projects: [canonical project paths], claimInventory: 'job-meta-paths-v1'}.
    It is called with ALL reap_output_projects locks already held. The host must verify the
    exact source/output ownership from its producer registry, including detached target dirs;
    reject unmanaged/unregistered producers; and implement mandatory shared reap_queue_lock
    keys for EVERY build/install route before source/output access, held through subprocess
    exit. Keep lock inodes permanent (no unlink/replacement), register output claims before
    work starts under the same locks, and forbid new producers/ownership changes until exit.
    Returning True, reconstructing a record from these arguments, or merely checking a job's
    terminal state does NOT implement this contract. Missing capability preserves the output.
    Core checks records and claims again before removal. Fresh process/handle probes remain
    required: unknown builds are blocked, not presumed cooperative. No safety against a
    malicious same-user writer bypassing the cooperative host is claimed.
    """
    ownership = globals().get("reap_output_ownership")
    if not callable(ownership):
        raise ReapRefused("output-producer-unverified:host-ownership-interface-required")
    proof = ownership(source, output)
    if not isinstance(proof, dict):
        raise ReapRefused("output-producer-unverified:ownership-record-required")
    yield proof


def reap_output_producer_proof(item: dict, proof, projects: list[str]) -> None:
    expected = {"protocol": "trimreaper-project-locks-v1", "source": item["source"],
                "output": item["path"], "owner": item["owner"], "kind": item["kind"],
                "projects": projects, "claimInventory": "job-meta-paths-v1"}
    if not isinstance(proof, dict) or any(proof.get(k) != v for k, v in expected.items()):
        raise ReapRefused("output-producer-unverified:ownership-record-mismatch")


def reap_output_control_agent(pid: str, command: str, table: dict, item: dict) -> bool:
    """An exact host-registered control command, never a generic node exemption.
    Host registrations are (absolute executable, absolute entrypoint) pairs identifying Pi/
    control agents, not build runners. lsof must independently show that executable as txt
    and a cwd outside both source and output. All source/output handles are checked first.
    """
    parts = command.split()
    if len(parts) < 2 or not all(p.startswith("/") for p in parts[:2]):
        return False
    known = globals().get("REAP_OUTPUT_CONTROL_AGENTS", ())
    if (parts[0], parts[1]) not in known:
        return False
    files = [(fd, reap_private_alias(name)) for number, _, fd, name in table["files"] if number == pid]
    cwd = [name for fd, name in files if fd == "cwd"]
    executable = any(fd == "txt" and reap_canon(name) == reap_canon(parts[0]) for fd, name in files)
    return executable and len(cwd) == 1 and not any(
        reap_inside_folded(reap_canon(cwd[0]), item[key]) for key in ("source", "path"))


# Classes whose `root` is a shared collection of unrelated folders, not an owner: a process working in one agent-scratch
# folder says nothing about its siblings, so the holder scope is the item itself (a sibling's dev server pinned all 66
# idle scratch folders on 2026-11-10). A job's cache folder and a checkout stay scoped to their owner root.
REAP_SELF_HELD_CLASSES = ("job-clone-root", "agent-scratch")


def reap_item_holders(item: dict, table: dict | None) -> None:
    if item["class"] != "job-derived-output":
        reap_holders(item["path"], item["path"] if item["class"] in REAP_SELF_HELD_CLASSES else item["root"], table)
        if item.get("link"):
            reap_holders(item["link"], item["link"], table)  # an offloaded folder is also reached, and named, by its link
        return
    if table is None:
        code, out = reap_probe(["lsof", "-n", "-P", "-Fp", "--", item["path"]], 30)
        if code not in (0, 1):
            raise ReapRefused("probe-failed:lsof:" + str(code))
        if out.strip():
            raise ReapRefused("in-use:target-open")
        table = reap_process_table()
    output, source = reap_fold(item["path"]), reap_fold(item["source"])
    for pid, command, fd, name in table["files"]:
        name = reap_fold(reap_private_alias(name))
        if reap_inside(name, output):
            raise ReapRefused("in-use:output-handle:" + pid)
        # Only source cwd is exempt. Non-cwd handles in the source still fail closed.
        if fd != "cwd" and reap_inside(name, source):
            raise ReapRefused("in-use:source-handle:" + pid)
    builders = re.compile(r"(?:^|[\s/])(?:cargo|rustc|rustup|npm|npx|node|pnpm|yarn|bun|make|cmake|ninja|maturin|webpack|vite)(?:\s|$)")
    for pid, command in table["commands"]:
        folded = reap_fold(command)
        # Unattributed builders are unsafe too: relative paths/environment can hide a detached target.
        if reap_ps_names(item["path"], folded) or reap_ps_names(item["source"], folded) or (builders.search(folded) and not reap_output_control_agent(pid, command, table, item)):
            raise ReapRefused("in-use:output-command:" + pid)


def reap_item(item: dict, mode: str = "delete", ctx: dict | None = None) -> dict:
    result = reap_item_routed(item, mode, ctx)
    if item.get("link") and result.get("outcome") == "deleted":
        reap_unlink_offloaded(item, result)
    return result


def reap_unlink_offloaded(item: dict, result: dict) -> None:
    """The overflow copy is gone: its link in home now dangles. Remove the link only, and only while it still names exactly the
    removed folder; anything else (a restored real folder, a link that changed) stays and the result says why."""
    link = item["link"]
    try:
        info = os.lstat(link)
        if not stat.S_ISLNK(info.st_mode) or os.path.realpath(link) != item["path"] or os.path.lexists(item["path"]):
            result["linkKept"] = "link-changed-or-target-present"
            return
        kept = reap_item_marker_above(item)
        if kept:
            result["linkKept"] = "retention:" + kept[0]
            return
        os.unlink(link)
        result["linkRemoved"] = link
        reap_receipt({"phase": "link", "path": link, "to": item["path"], "outcome": "unlinked", "class": item.get("class")})
    except FileNotFoundError:
        result["linkRemoved"] = link
    except OSError as error:
        result["linkKept"] = f"{error.__class__.__name__}:{getattr(error, 'errno', '')}"


def reap_item_routed(item: dict, mode: str = "delete", ctx: dict | None = None) -> dict:
    previous = (getattr(REAP_PIN_ITEM, "item", None), getattr(REAP_PIN_ITEM, "verdict", None))
    REAP_PIN_ITEM.item, REAP_PIN_ITEM.verdict = item, None
    try:
        return reap_item_routed_inner(item, mode, ctx)
    finally:
        REAP_PIN_ITEM.item, REAP_PIN_ITEM.verdict = previous


def reap_item_routed_inner(item: dict, mode: str = "delete", ctx: dict | None = None) -> dict:
    result = reap_item_strict(item, mode, ctx)
    if item.get("class") not in ("job-clone-regenerable", "job-cache-subdir") \
            or os.path.basename(str(item.get("path"))) not in REAP_OUTPUT_KINDS \
            or result["outcome"] != "refused" or result.get("stopped") or result.get("removed") or result.get("archive"):
        return result
    if not callable(globals().get("reap_output_producer_guard")) or not reap_output_registry_present(item["path"]):
        return result  # preserve strict diagnostics and avoid extra probes for legacy outputs
    if result.get("reason", "").startswith(("outside-", "path-not-canonical", "allowed-root-", "protected-", "not-a-real-", "foreign-owner")):
        return result  # a source-boundary refusal is never a scoped-output permission
    targeted = reap_output_item(item["owner"], item["path"])
    if targeted:
        output_result = reap_item_strict(targeted, mode, ctx)
        if output_result["outcome"] in ("deleted", "would-delete") or output_result.get("stopped"):
            return output_result
        result["outputRouteReason"] = output_result.get("reason")
    return result


def reap_output_sizes(items: list[dict]) -> dict:
    """Bounded, fully gated audit ranking. Unknown, blocked and incompletely sized outputs get no priority.
    Audit never authorizes removal: every proof is rerun with fresh process state by the deletion pass."""
    deadline, scores, ctx = time.monotonic() + REAP_OUTPUT_SCHEDULE_SECONDS, {}, {}
    for item in items[:REAP_OUTPUT_SCHEDULE_ITEMS]:
        if time.monotonic() >= deadline:
            break
        if os.path.basename(item["path"]) not in REAP_OUTPUT_KINDS or reap_retention(item) != REAP_DISPOSABLE \
                or not reap_output_registry_present(item["path"]):
            continue
        try:
            if "table" not in ctx:
                ctx["table"] = reap_process_table()
            ctx["sizeBudget"] = max(0, deadline - time.monotonic())
            result = reap_item(item, "audit", ctx)
        except (ReapRefused, HostError, OSError, ValueError, sqlite3.Error):
            continue
        if result["outcome"] == "would-delete" and not result["bytesIncomplete"]:
            scores[item["path"]] = result["bytes"] or 0
    return scores


def reap_output_order(items: list[dict]) -> list[dict]:
    scores = reap_output_sizes(items)
    return sorted(items, key=lambda i: (i["class"] == "job-clone-root", bool(i.get("hasDerived")), -scores.get(i["path"], -1)))


def reap_job_dir_bytes(conn, job_id: str, deadline: float) -> int:
    """The job cache folder's size, from the meta index when fresh, else measured with du -sk within the tick budget.
    Unmeasured folders count as 0 so they are measured on a later tick instead of stalling this one."""
    key = "reap:size:" + job_id
    cached = meta_json(conn, key)
    if cached and now() - float(cached.get("at", 0)) < REAP_SIZE_TTL:
        return int(cached.get("bytes") or 0)
    if time.monotonic() >= deadline:
        return int((cached or {}).get("bytes") or 0)
    folder = reap_cache_root() / job_id
    if not folder.is_dir():
        size = 0
    else:
        try:
            out = subprocess.run(["du", "-xsk", str(folder)], capture_output=True, text=True,
                                 timeout=max(1.0, deadline - time.monotonic()))
            size = int(out.stdout.split()[0]) * 1024 if out.stdout.strip() else 0
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return int((cached or {}).get("bytes") or 0)
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps({"bytes": size, "at": now()})))
    return size


def reap_largest_first(conn, jobs: list[dict]) -> list[dict]:
    """Finished jobs, largest job folder first. Oldest-first ordering with a two-job budget never reached
    the large recent folders, so a day of heavy jobs filled the disk while the reaper worked through old, small ones."""
    deadline = time.monotonic() + REAP_SIZE_MEASURE_SECONDS
    if conn is None:
        # Callers without a connection (a standalone sweep) still get largest-first ordering on their own short one.
        with db() as own:
            sizes = {job["id"]: reap_job_dir_bytes(own, job["id"], deadline) for job in jobs}
    else:
        sizes = {job["id"]: reap_job_dir_bytes(conn, job["id"], deadline) for job in jobs}
    return sorted(jobs, key=lambda job: -sizes.get(job["id"], 0))


def reap_output_job_order(jobs: list[dict], clones: list) -> list[dict]:
    candidates, deadline = [], time.monotonic() + REAP_OUTPUT_SCHEDULE_SECONDS
    for job in jobs[:REAP_OUTPUT_SCHEDULE_ITEMS]:
        if len(candidates) >= REAP_OUTPUT_SCHEDULE_ITEMS or time.monotonic() >= deadline:
            break
        items, _ = reap_job_items(job, clones)
        candidates.extend(i for i in items if os.path.basename(i["path"]) in REAP_OUTPUT_KINDS)
    candidates = candidates[:REAP_OUTPUT_SCHEDULE_ITEMS]
    sizes = reap_output_sizes(candidates)
    scores = {}
    for item in candidates:
        if item["path"] in sizes:
            scores[item["owner"]] = max(scores.get(item["owner"], 0), sizes[item["path"]])
    return sorted(jobs, key=lambda j: -scores.get(j["id"], -1))


# ---- the single deletion path -----------------------------------------------------------------------------------

def reap_overflow_home() -> str | None:
    """The canonical `<offload.root>/home` of the operator's overflow volume, or None (not configured, not mounted, or not a
    folder strictly below a mounted volume under /Volumes). An embedding host without `reap_offload_root` has no overflow."""
    lookup = globals().get("reap_offload_root")
    try:
        configured = lookup() if callable(lookup) else None
    except (HostError, OSError, ValueError):
        return None
    if not configured or not os.path.isdir(configured):
        return None
    home = reap_canon(configured)
    parts = Path(home).parts  # ('/', 'Volumes', <volume>, <overflow folder>, 'home') at the least
    if len(parts) < 5 or reap_fold(parts[1]) != "volumes" or any(reap_inside_folded(system, home) for system in REAP_SYSTEM_ROOTS):
        return None
    return home


def reap_offloaded_mirror(link: str) -> str | None:
    """The canonical overflow copy a home link points to, or None. Only the exact mirror counts: the link is a symlink whose
    target resolves to `<overflow home>/<the link's home-relative path>` and is a real folder there. Anything else (a link
    elsewhere, a link into the overflow under another name, a link to a link) is not an offloaded folder."""
    overflow = reap_overflow_home()
    if not overflow:
        return None
    try:
        if not stat.S_ISLNK(os.lstat(link).st_mode):
            return None
        home = reap_canon(reap_home())
        parent = os.path.dirname(link)
        if reap_canon(parent) != parent or not reap_inside(parent, home) or parent == home:
            return None
        expected = os.path.join(overflow, os.path.relpath(link, home))
        moved = reap_canon(link)
        if moved != expected or not stat.S_ISDIR(os.lstat(moved).st_mode):
            return None
    except (OSError, ValueError, HostError):
        return None
    return moved


def reap_vet_root(root: str) -> None:
    """An allowed root (a parent of clones, the cache root, the releases root) is never the home directory, a
    system root, or anything enclosing or inside one. Comparisons fold case, so `/users` cannot slip past `/Users`."""
    if not os.path.isabs(root) or reap_canon(root) != root:
        raise ReapRefused("allowed-root-not-canonical")
    homes = [reap_canon(Path.home())]
    try:
        homes.append(reap_canon(pwd.getpwuid(os.getuid()).pw_dir))
    except KeyError:
        pass
    if root == "/" or any(reap_inside_folded(home, root) for home in homes):
        raise ReapRefused("allowed-root-too-broad")
    for system in REAP_SYSTEM_ROOTS + REAP_SYSTEM_PARENTS:
        if reap_inside_folded(system, root) or reap_inside_folded(reap_canon(system), root):
            raise ReapRefused("allowed-root-encloses-system-root")
    overflow = reap_overflow_home()
    for system in REAP_SYSTEM_ROOTS:
        if reap_inside_folded(root, system) or reap_inside_folded(root, reap_canon(system)):
            if overflow and root != overflow and reap_inside_folded(root, overflow):
                continue  # a home folder moved to the operator's overflow volume (/Volumes/...): vetted like home below
            raise ReapRefused("allowed-root-inside-system-root")
    try:
        reap_root = reap_canon(reap_home())  # the home the host reaps below (a test or second instance moves it)
    except HostError:
        raise ReapRefused("allowed-root-unverified:reap-home-unknown")
    if reap_inside_folded(reap_root, root):
        raise ReapRefused("allowed-root-too-broad")


def reap_boundary(item: dict) -> str:
    """Canonical-boundary gate. Returns the item's kind; refuses anything outside the root its class allows, anything
    below a protected name, and an allowed root that is too broad."""
    path, root = item["path"], item["root"]
    if reap_canon(path) != path or reap_canon(root) != root:
        raise ReapRefused("path-not-canonical")
    if not path.startswith(root + "/") or (item.get("repo") and (reap_canon(item["repo"]) != item["repo"] or not reap_inside(item["repo"], root) or not reap_inside(path, item["repo"]))):
        raise ReapRefused("outside-root")
    for part in Path(path).parts:
        if reap_protected(part):
            raise ReapRefused(f"protected-ancestor:{part}")
    rel = tuple(Path(path).relative_to(root).parts)
    cls, parent, owner = item["class"], reap_canon(Path(root).parent), item["owner"]
    if cls == "job-derived-output":
        trusted = reap_output_item(item["owner"], path)
        if trusted is None or any(item.get(k) != trusted.get(k) for k in
                                  ("root", "source", "sourceRoot", "kind", "ownership", "jobs")):
            raise ReapRefused("output-source-ambiguous")
        reap_vet_root(reap_canon(reap_cache_root()) if trusted["ownership"] == "detached-job-output"
                      else os.path.dirname(trusted["sourceRoot"]))
        kind = os.path.basename(path)
    elif cls == "job-clone-regenerable" and item.get("ownership") == REAP_CACHE_WORKTREE:
        # a worktree or clone inside the job's own cache folder: <cache>/<job>/<dir>, the item below it
        if parent != os.path.join(reap_canon(reap_cache_root()), owner) or not REAP_JOB_ID.fullmatch(owner) or item.get("jobs") != [owner] \
                or reap_protected(os.path.basename(root)) or not os.path.lexists(os.path.join(root, ".git")):
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(reap_canon(reap_cache_root()))
        kind = reap_kind(rel)
        if kind not in REAP_PRESSURE_KINDS:
            raise ReapRefused("not-a-regenerable-output")
    elif cls == "job-clone-regenerable":
        if parent not in reap_clone_base_paths():
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(parent)  # the clone base this clone sits in
        name_ids = reap_job_ids(os.path.basename(root))
        if item.get("ownership") == "name-pattern":
            if owner not in name_ids or item.get("jobs") != name_ids:
                raise ReapRefused("owner-not-in-name")
        elif item.get("ownership") == "declared-worktree":
            if name_ids and owner not in name_ids:
                raise ReapRefused("owner-not-in-name")
            if not reap_linked_worktree(root):
                raise ReapRefused("declared-path-is-not-a-linked-worktree")
        else:
            raise ReapRefused("unknown-ownership")
        kind = reap_kind(rel)
    elif cls == "scratch-regenerable":
        scratch_root = reap_canon(reap_agent_scratch_root())
        if owner != AGENT_SCRATCH_OWNER or root == scratch_root or not reap_inside(root, scratch_root) or not os.path.lexists(os.path.join(root, ".git")):
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(scratch_root)
        kind = reap_kind(rel)
    elif cls == "job-cache-subdir" and item.get("ownership") == "job-cache-dir-offloaded":
        link, cache = item.get("link") or "", reap_canon(reap_cache_root())
        if os.path.dirname(link) != os.path.join(cache, owner) or os.path.basename(link) != os.path.basename(path) \
                or os.path.basename(root) != owner or len(rel) != 1 or reap_protected(rel[0]) or reap_offloaded_mirror(link) != path:
            raise ReapRefused("outside-allowed-roots:offloaded")
        reap_vet_root(parent)  # the overflow mirror of the cache root: allowed only below the configured overflow home
        kind = "cache-subdir"
    elif cls == "job-cache-subdir":
        if parent != reap_canon(reap_cache_root()) or os.path.basename(root) != owner or len(rel) != 1 or reap_protected(rel[0]):
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(parent)
        kind = "cache-subdir"
    elif cls == "job-clone-root":
        if root not in reap_clone_base_paths() or rel != (os.path.basename(path),) or item.get("ownership") != "name-pattern":
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(root)
        name_ids = reap_job_ids(os.path.basename(path))
        if owner not in name_ids or item.get("jobs") != name_ids:
            raise ReapRefused("owner-not-in-name")
        kind = "clone"
    elif cls == "job-archive":
        if parent != reap_canon(reap_archive_root()) or os.path.basename(root) != owner or len(rel) != 1 or reap_protected(rel[0]) or item.get("ownership") != "reaper-archive":
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(parent)
        kind = "archive"
    elif cls == "release-evidence":
        if root != reap_canon(reap_release_evidence_root()) or owner != RELEASE_EVIDENCE_OWNER or len(rel) != 1 or reap_protected(rel[0]):
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(root)
        kind = "release-evidence"
    elif cls == "agent-scratch":
        if root != reap_canon(reap_agent_scratch_root()) or owner != AGENT_SCRATCH_OWNER or len(rel) != 1 or reap_protected(rel[0]):
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(root)
        reap_scratch_scope(path, private=False)
        kind = "agent-scratch"
    else:  # release-target
        releases = reap_canon(reap_release_root())
        depth = len(Path(root).relative_to(releases).parts) if reap_inside(root, releases) and root != releases else 0
        if depth not in (1, 2) or rel not in (("target",), ("src-tauri", "target")) or owner != "release:" + Path(root).relative_to(releases).parts[0]:
            raise ReapRefused("outside-allowed-roots")
        reap_vet_root(releases)
        kind = "target"
    if kind is None or (item.get("kind") and item["kind"] != kind):
        raise ReapRefused("not-a-regenerable-output")
    return kind


def reap_fence(path: str, root: str) -> list[tuple[str, int, int]]:
    """The device and inode of the root and of every directory down to the item, which the removal re-opens and compares."""
    info = os.lstat(root)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ReapRefused("root-not-a-real-directory")
    fence, current = [(root, info.st_dev, info.st_ino)], root
    for part in Path(path).relative_to(root).parts:
        current = os.path.join(current, part)
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReapRefused("not-a-real-directory")
        if info.st_dev != fence[0][1]:
            raise ReapRefused("crosses-filesystem")
        fence.append((part, info.st_dev, info.st_ino))
    if info.st_uid != os.getuid():
        raise ReapRefused("foreign-owner")
    return fence


def reap_authority(item: dict) -> dict:
    """Fresh job state for this item, from the host's own job records (never the item's word): every job named by the clone is
    finished, and no unfinished job claims the path (named in the directory, declared as its cwd/worktree, or waiting on
    the owner). Returns the evidence; the caller asks again later and refuses on any difference."""
    if item.get("class") == "job-derived-output":
        return reap_output_authority(item)
    with db() as conn:
        jobs = {j["id"]: j for j in rows(conn, "SELECT * FROM jobs")}
        REAP_SUCCESSOR_CACHE.clear()  # this pass decides on the records as they are now, not on a cached read
        # An interrupted job whose work a durable continuation took over is not a live claimer any more: the continuation holds
        # the work and declares its own paths. Without that record the job keeps claiming, as before.
        continued = {j["id"] for j in jobs.values() if reap_continued_interrupted(conn, j) is not None}
        # A continued job is finished work for its own windows, but every proof the job blocker makes (settle window, live
        # worker terminal, cleanup record, live sibling, awaited-by) still has to hold, freshly, on this very pass.
        live_ids = reap_live_ids() if continued else None
        # One snapshot index for this item's own fresh connection: every blocker check below reads the same records it would
        # have re-scanned per job (an O(jobs^2) pass took ~66 s on 2026-12-02). Nothing is carried to another item.
        with reap_blocker_scope(conn):
            continued_blocked = {j["id"]: reap_job_blocker(conn, j, live_ids) for j in jobs.values() if j["id"] in continued}
        successors = {}
        for record in rows(conn, "SELECT value FROM meta WHERE key LIKE 'cleanup:successor:%'"):
            try:
                proof = json.loads(record["value"])
            except ValueError:
                continue
            if proof.get("job") and proof.get("successor"):
                successors[proof["job"]] = proof["successor"]
        released = {}
        for r in rows(conn, "SELECT key, value FROM meta WHERE key LIKE 'cleanup:released:%'"):
            source = r["key"].split(":", 2)[2]
            try:
                released[source] = json.loads(r["value"]) or {"by": "?"}
            except ValueError:
                released[source] = {"by": "?"}
            if reap_release_keep_lapsed(conn, source, r["value"]):
                released[source] = {**released[source], "keep": []}
    ids = list(dict.fromkeys(item.get("jobs") or []))
    if item["class"] == "job-archive" and item["owner"] in (REAP_ARCHIVE_CLEAN_OWNER, REAP_ARCHIVE_UNSAVED_OWNER):
        ids = []  # an archive of a folder no job owned (an idle worktree, a scratch task): its expiry window is the only claim on it
    # Scratch tasks and release versions are independent siblings, not claims on their collection root.
    # Repository output still uses its source root so a source consumer preserves its build output.
    independent = item["class"] in ("agent-scratch", "release-evidence", "job-cache-subdir", "scratch-regenerable")
    scope = item["root"] if item["class"] == "scratch-regenerable" else (item["path"] if independent or item["class"] == "job-clone-root" else item["root"])
    clean_archive = item["class"] == "job-archive" and item["owner"] == REAP_ARCHIVE_CLEAN_OWNER
    clean_archive = clean_archive or (item["class"] == "job-archive" and item["owner"] == REAP_ARCHIVE_UNSAVED_OWNER)
    if item["class"] not in ("release-target", "agent-scratch", "release-evidence", "scratch-regenerable") and not clean_archive and item["owner"] not in ids:
        raise ReapRefused("owner-not-recorded")
    for job_id in ids:
        job = jobs.get(job_id)
        if not job:
            raise ReapRefused(f"owner-unknown:{job_id}")
        if job["status"] not in REAP_TERMINAL:
            # A continued interrupted owner is finished work for its own windows, but every proof the job blocker makes
            # (settle window, live worker terminal, cleanup record, live sibling, awaited-by) still has to hold, freshly.
            # When it does not, the pressure path may still release the derived output, exactly as before.
            if job_id in continued and continued_blocked.get(job_id) is None:
                pass
            elif not reap_pressure_allows(item, job):
                raise ReapRefused(f"claimed-by:{job_id}({job['status']})")
        # A source whose scope moved to an accepted successor stays claimed while that successor is unfinished:
        # the successor inherits the source's worktrees and evidence.
        chain, seen = successors.get(job_id), {job_id}
        if released.get(job_id):
            chain = None  # the successor released this finished source's scope (scope-release, with evidence)
            for kept in released[job_id].get("keep") or []:
                if reap_inside(scope, reap_canon(Path(kept).expanduser())) or reap_inside(reap_canon(Path(kept).expanduser()), scope):
                    raise ReapRefused(f"kept-by-release:{kept}")
        while chain and chain not in seen:
            seen.add(chain)
            heir = jobs.get(chain)
            if heir and heir["status"] not in REAP_TERMINAL:
                raise ReapRefused(f"inherited-by:{chain}({heir['status']})")
            chain = successors.get(chain)
    if item["class"] == "job-clone-root":
        window = reap_policy().get("cloneExpiryDays", 3)
        with db() as conn:
            recent = reap_recent_unconcluded(conn, scope, ids, window * 86400) if isinstance(window, int) and not isinstance(window, bool) and window > 0 else []
        if recent:
            raise ReapRefused(f"recently-used-by:{recent[0]}")  # a later job worked in this clone: it expires cloneExpiryDays after that job finished
    broad = reap_collection_roots()
    for job in jobs.values():
        if job["status"] in REAP_TERMINAL:
            continue
        continued_here = job["id"] in continued and continued_blocked.get(job["id"]) is None
        if not continued_here:
            if any(reap_inside(d, scope) or (independent and reap_inside(scope, d))
                   for d in reap_declared_paths(job) if not reap_broad_declared(d, broad)) and not reap_pressure_allows(item, job):
                raise ReapRefused(f"claimed-by:{job['id']}({job['status']})")
        wait = job_wait(job)
        if (wait and wait["job"] in ids) or job["id"] == getattr(REAP_PIN_ITEM, "named", None):   # a host's input pin has no wait record: the pass names it
            with db() as conn:
                lapsed = reap_pin_released(conn, job)
            if not lapsed:
                raise ReapRefused(f"awaited-by:{job['id']}({job['status']})")
    return {"source": "host-jobs", "owner": item["owner"], "jobs": {job_id: jobs[job_id]["status"] for job_id in ids}, "claims": []}


def reap_ownership_gate(item: dict) -> list[str]:
    reap_authority(item)
    return ["owner-terminal", "no-other-claim"]


# ---- removal: descriptor-based, non-following, protected-name aware ------------------------------------------------------

def reap_expect(fd: int, dev: int, ino: int, reason: str) -> None:
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) != (dev, ino):
        raise ReapRefused(reason)


def reap_open_fence(fence: list[tuple[str, int, int]]) -> int:
    """The item's parent, opened from the root one component at a time with O_NOFOLLOW, each compared with the boundary
    check. A symlink, a replaced directory or a new mount anywhere in the chain refuses."""
    (root, dev, ino), label = fence[0], "root"
    try:
        fd = os.open(root, REAP_ROOT_FLAGS)
    except OSError:
        raise ReapRefused("fence-changed:root")
    try:
        reap_expect(fd, dev, ino, "fence-changed:root")
        for label, dev, ino in fence[1:-1]:
            child = os.open(label, REAP_DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            reap_expect(fd, dev, ino, f"fence-changed:{label}")
    except OSError:
        os.close(fd)
        raise ReapRefused(f"fence-changed:{label}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def reap_scratch_copy_current(fd: int, name: str, rel: str, expected: tuple, saved: dict) -> None:
    """Only the bytes verified in this archive may be unlinked, never a newly appeared protected descendant."""
    digest = hashlib.sha256()
    if stat.S_ISLNK(expected[0]):
        digest.update(os.fsencode(os.readlink(name, dir_fd=fd)))
    else:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        try:
            if reap_scratch_entry(os.fstat(source)) != expected:
                raise ReapRefused("scratch-protected-copy-changed:" + rel)
            total = 0
            while True:
                if time.monotonic() > saved["deadline"]:
                    raise ReapRefused("scratch-protected-copy-time-limit")
                chunk = os.read(source, 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > expected[5]:
                    raise ReapRefused("scratch-protected-copy-changed:" + rel)
                digest.update(chunk)
            if reap_scratch_entry(os.fstat(source)) != expected:
                raise ReapRefused("scratch-protected-copy-changed:" + rel)
        finally:
            os.close(source)
    if digest.hexdigest() != saved["hashes"].get(rel) or reap_scratch_entry(os.stat(name, dir_fd=fd, follow_symlinks=False)) != expected:
        raise ReapRefused("scratch-protected-copy-changed:" + rel)


REAP_ACL_ENTRY = re.compile(r"^\s*\d+:\s+\S+\s+deny\s+.*\bdelete(?:_child)?\b")
REAP_ACL_LISTED = 40   # entries with an ACL looked at before a tree is given up on


def reap_acl_denies(path: str, seconds: float = 10) -> str | None:
    """The first entry at or below `path` (named relative to it, "." for `path` itself) whose macOS ACL denies delete, or None. Such
    an entry cannot be removed by anyone who is not first allowed to change its ACL, and removing the ACL is a protection this
    reaper never clears, so the folder is kept and named. `find -acl` (metadata only, one process) lists the entries that carry any
    ACL; only those are read with `ls -le`. A platform without ACLs, a failed listing or a timeout finds nothing, and the removal's
    own error then still names the cause."""
    if os.uname().sysname != "Darwin":
        return None
    try:
        found = subprocess.run(["/usr/bin/find", path, "-acl", "-print0"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=seconds)
        for entry in found.stdout.split("\0")[:REAP_ACL_LISTED]:
            if not entry:
                continue
            listing = subprocess.run(["/bin/ls", "-lde", "--", entry], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                     errors="replace", timeout=seconds)
            if any(REAP_ACL_ENTRY.match(line) for line in listing.stdout.splitlines()):
                return os.path.relpath(entry, path)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return None


def reap_check_members(fd: int, rel: str, approved: dict, *, recursive: bool) -> list[str]:
    """Check the entire allowlisted tree before the first unlink, then each opened directory again during removal."""
    info = os.fstat(fd)
    if approved["stamps"].get(rel) != reap_scratch_entry(info) or stat.S_IMODE(info.st_mode) & 0o700 != 0o700:
        raise ReapRefused("approved-directory-changed:" + (rel or "."))
    names = os.listdir(fd)
    if set(names) != approved["children"].get(rel):
        raise ReapRefused("approved-members-changed:" + (rel or "."))
    for name in names:
        sub = f"{rel}/{name}" if rel else name
        if reap_protected(name) or reap_is_git(name):
            raise ReapRefused("unapproved-member:" + sub)
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if approved["stamps"].get(sub) != reap_scratch_entry(entry):
            raise ReapRefused("approved-member-changed:" + sub)
        if recursive and stat.S_ISDIR(entry.st_mode):
            child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
            try:
                reap_check_members(child, sub, approved, recursive=True)
            finally:
                os.close(child)
    return names


def reap_spared(path: str) -> frozenset:
    """The folders (relative to `path`) that this thread's last protected scan of `path` passed with a `disposable` marker."""
    scanned, spared = getattr(REAP_PROBE, "spared", None) or (None, ())
    return frozenset(spared) if scanned == path else frozenset()


def reap_spared_gone(path: str, spared) -> bool:
    return any(not os.path.lexists(os.path.join(path, rel, REAP_MARKER_PREFIX + REAP_DISPOSABLE)) for rel in spared)


def reap_marker_stat(fd: int, name: str):
    """A marker's own metadata, or None when it cannot be read (it then keeps its folder)."""
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except OSError:
        return None


def reap_empty_directory(fd: int, dev: int, depth: int, rel: str, tally: dict, allow_git: bool, templates: frozenset = frozenset(), base: str = "",
                         protected_ok: bool = False, expiring_evidence: bool = False, scratch_saved: dict | None = None) -> None:
    """Unlink everything below an open directory. A protected name (or `.git`, unless allowed) that appeared after the final
    scan stops the walk before it is entered or unlinked; so do a preserving retention marker (the rest of its folder stays),
    another device, another owner, a swapped entry and REAP_MAX_DEPTH."""
    if depth > REAP_MAX_DEPTH:
        raise ReapRefused("removal-too-deep")
    info = os.fstat(fd)
    if scratch_saved is not None:
        flags = sum(getattr(stat, flag, 0) for flag in ("SF_NOUNLINK", "SF_IMMUTABLE", "SF_APPEND", "SF_RESTRICTED", "UF_NOUNLINK", "UF_IMMUTABLE", "UF_APPEND"))
        if getattr(info, "st_flags", 0) & flags:
            raise ReapRefused("filesystem-protected-flags:" + (rel or "."))
        markers = [n for n in os.listdir(fd) if reap_fold(n).startswith(REAP_MARKER_PREFIX)]
        if markers and (rel or markers != [REAP_MARKER_PREFIX + REAP_DISPOSABLE]):
            raise ReapRefused("scratch-preserving-marker-appeared:" + (rel or "."))
    if info.st_uid != os.getuid():
        raise ReapRefused(f"foreign-owner:{rel or '.'}")
    approved = tally.get("approved")
    if approved is not None:
        names = reap_check_members(fd, rel, approved, recursive=False)
    else:
        names = os.listdir(fd)
    if rel in tally.get("spared", ()) and REAP_MARKER_PREFIX + REAP_DISPOSABLE not in names:
        raise ReapRefused("disposable-marker-gone:" + (rel or "."))
    if expiring_evidence:
        if any(marked_evidence_keep(n) for n in names):
            raise ReapRefused("marked-evidence-kept-record-appeared:" + (rel or "."))
        markers = [n for n in names if reap_fold(n).startswith(REAP_MARKER_PREFIX)]
        if len(markers) > 1 or any(n not in (REAP_MARKER_PREFIX + "evidence", REAP_MARKER_PREFIX + REAP_DISPOSABLE) for n in markers):
            raise ReapRefused("marked-evidence-preserving-marker-appeared:" + (rel or "."))
        for marker in markers:
            mi = reap_marker_stat(fd, marker)
            if mi is None or not stat.S_ISREG(mi.st_mode) or mi.st_uid != os.getuid() or mi.st_nlink != 1:
                raise ReapRefused("marked-evidence-marker-changed")
    else:  # read from the open folder, before its first entry goes
        markers = [n for n in names if (n[:1] == "." or not n.isascii()) and reap_fold(n).startswith(REAP_MARKER_PREFIX)]
        if len(markers) > 1 or any(not reap_marker_spares(n, reap_marker_stat(fd, n), bool(tally.get("evidence"))) for n in markers):
            raise ReapRefused("preserving-marker-appeared:" + (rel or "."))
    mode = stat.S_IMODE(info.st_mode)
    loosened = approved is None and bool(names) and mode & 0o700 != 0o700
    if loosened:
        for name in names if scratch_saved is None else ():  # what stops the walk by its name alone does so before the folder is touched
            sub = f"{rel}/{name}" if rel else name
            if reap_protected(name) and not protected_ok and not (base and os.path.join(base, sub) in templates):
                raise ReapRefused(f"protected-leaf-appeared:{sub}")
            if reap_is_git(name) and not allow_git and not reap_git_scoped(sub):
                raise ReapRefused(f"nested-git-appeared:{sub}")
        os.fchmod(fd, mode | 0o700)  # a read-only directory blocks unlinking its own entries: only now that they go
    try:
        for name in names:
            sub = f"{rel}/{name}" if rel else name
            if scratch_saved is not None and any(reap_protected(p) for p in Path(sub).parts):
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                expected = scratch_saved["entries"].get(sub)
                current = reap_scratch_entry(entry)
                if expected is None or (current[:3] != expected[:3] if stat.S_ISDIR(entry.st_mode) else current != expected):
                    raise ReapRefused("scratch-protected-copy-changed:" + sub)
                if getattr(entry, "st_flags", 0) & flags:
                    raise ReapRefused("filesystem-protected-flags:" + sub)
                if not stat.S_ISDIR(entry.st_mode):
                    reap_scratch_copy_current(fd, name, sub, expected, scratch_saved)
            elif reap_protected(name) and protected_ok:
                pass  # removed below like any other entry (whole clone, cloneProtectedCopies=remove)
            elif reap_protected(name):
                if base and os.path.join(base, sub) in templates:
                    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1:
                        expected = templates.get(os.path.join(base, sub)) if isinstance(templates, dict) else None
                        if expected and reap_vendored_file(fd, name, True) != expected:
                            raise ReapRefused(f"vendored-file-changed:{sub}")
                        os.unlink(name, dir_fd=fd)  # a tracked template, or freshly hashed manifest entry
                        tally["removed"] += 1
                        continue
                raise ReapRefused(f"protected-leaf-appeared:{sub}")
            if reap_is_git(name) and not allow_git and not reap_git_scoped(sub):
                raise ReapRefused(f"nested-git-appeared:{sub}")
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if approved is not None and approved["stamps"].get(sub) != reap_scratch_entry(entry):
                raise ReapRefused("approved-member-changed:" + sub)
            if stat.S_ISDIR(entry.st_mode):
                if entry.st_dev != dev:
                    raise ReapRefused(f"mountpoint:{sub}")
                try:
                    child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
                except OSError:
                    raise ReapRefused(f"swapped:{sub}")
                try:
                    reap_expect(child, entry.st_dev, entry.st_ino, f"swapped:{sub}")
                    reap_empty_directory(child, dev, depth + 1, sub, tally, allow_git, templates, base, protected_ok, expiring_evidence, scratch_saved)
                finally:
                    os.close(child)
                again = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (again.st_dev, again.st_ino) != (entry.st_dev, entry.st_ino):
                    raise ReapRefused(f"swapped:{sub}")
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)  # a symlink is unlinked, never followed
            tally["removed"] += 1
    finally:
        if loosened:  # always, an emptied folder too: its rmdir may still fail, and needs no permission on the folder itself
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass


def reap_remove_tree(fence: list[tuple[str, int, int]], tally: dict, allow_git: bool = False, templates: frozenset = frozenset(), base: str = "",
                     protected_ok: bool = False, expiring_evidence: bool = False, scratch_saved: dict | None = None) -> None:
    parent = reap_open_fence(fence)
    try:
        name, dev, ino = fence[-1]
        try:
            fd = os.open(name, REAP_DIR_FLAGS, dir_fd=parent)
        except OSError:
            raise ReapRefused("identity-changed")
        try:
            reap_expect(fd, dev, ino, "identity-changed")
            if tally.get("approved") is not None:
                reap_check_members(fd, "", tally["approved"], recursive=True)
            reap_empty_directory(fd, dev, 1, "", tally, allow_git, templates, base, protected_ok, expiring_evidence, scratch_saved)
        finally:
            os.close(fd)
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (dev, ino):
            raise ReapRefused("identity-changed")
        os.rmdir(name, dir_fd=parent)
        tally["removed"] += 1
    finally:
        os.close(parent)


def reap_remove_and_verify(fence: list, path: str, before: list[dict], result: dict, allow_git: bool, templates: frozenset = frozenset(),
                           protected_ok: bool = False, expiring_evidence: bool = False, scratch_saved: dict | None = None,
                           *, approved: dict | None = None, evidence: bool = False, spared: frozenset = frozenset()) -> None:
    """Remove the item and, however the removal ends (done, stopped, OSError or anything else), re-take the preserved
    identities. A difference is `preserved-state-changed`, the removal's own cause stays with it, and the sweep stops."""
    checks, tally, cause = result["checks"], {"removed": 0, "spared": spared}, "removal-interrupted"
    if approved is not None:
        tally["approved"] = approved
    if evidence:
        tally["evidence"] = True  # a job folder past its archive window: its evidence markers do not keep it
    try:
        if templates or protected_ok or expiring_evidence or scratch_saved is not None:
            reap_remove_tree(fence, tally, allow_git, templates, path, protected_ok, expiring_evidence, scratch_saved)
        else:
            reap_remove_tree(fence, tally, allow_git)
        cause = None
    except ReapRefused as stop:
        cause = f"removal-stopped:{stop}"
    except Exception as error:
        cause = "removal-error:" + reap_named(error)
        if isinstance(error, PermissionError):
            denied = reap_acl_denies(path)
            if denied:
                cause += ":acl-deny-delete:" + denied[:80]
    finally:
        changed = reap_changed_identities(before)
        result["removed"] = tally["removed"]
        if cause is None and os.path.lexists(path):
            cause = "residue-after-delete"
        if changed:
            result["outcome"] = "preserved-state-changed"
            result["reason"] = "changed:" + ",".join(changed[:8]) + (f";cause:{cause}" if cause else "")
            result["stopped"] = result["reason"]
        else:
            checks.append("preserved-root-metadata-unchanged")
            if cause:
                result["outcome"], result["reason"] = ("partial" if tally["removed"] else "refused"), cause
                if tally["removed"]:
                    result["stopped"] = f"partial:{cause}"  # a removal that started and did not finish stops the sweep
            else:
                result["outcome"] = "deleted"
                checks.append("readback-absent")


REAP_CLEANUP_OWNER = threading.local()
REAP_CLEANUP_JOURNAL_BYTES = 4 * 1024 * 1024


def reap_run_has_receipts(run: str) -> bool:
    """True when any reaper receipt names this cleanup run, or when the receipts cannot be read (fail closed)."""
    try:
        directory = reap_receipt_dir()
        if not directory.is_dir():
            return False  # no receipt directory: no plan receipt was ever durable, so nothing could have been removed
        with os.scandir(directory) as entries:
            for entry in entries:
                if not (entry.name.startswith("receipts-") and entry.name.endswith(".jsonl")):
                    continue
                with open(entry.path, "rb") as handle:
                    for line in handle:
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue  # a torn fragment cannot name a run; a complete record is checked below
                        if isinstance(record, dict) and record.get("cleanupOwnerRun") == run:
                            return True
    except OSError:
        return True  # cannot read the receipts: keep the human acknowledgment
    return False


def reap_pid_start(pid: int) -> float | None:
    """The start time (epoch seconds, 1 s resolution) of a live process, else None. Metadata only: `ps -o etime=` (elapsed time), so the
    answer does not depend on the time zone `ps` prints in (/etc/localtime) versus the caller's TZ."""
    try:
        done = subprocess.run(["/bin/ps", "-o", "etime=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5,
                              env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"})
        text = done.stdout.strip()
        if done.returncode != 0 or not text:
            return None
        days, _, clock = text.rpartition("-")
        parts = [int(part) for part in clock.split(":")]
        if not 2 <= len(parts) <= 3 or min(parts) < 0:
            return None
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return float(int(time.time()) - seconds - (int(days) * 86400 if days else 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def reap_note_epoch(value) -> float | None:
    """Epoch seconds of an owner note's `YYYY-MM-DDTHH:MM:SS+ZZZZ` (the engine's iso()) or `YYYY-MM-DDTHH:MM:SS+ZZ:ZZ`
    (an embedding host's iso()) time; None when it does not parse."""
    text = str(value)
    if len(text) == 25 and text[22] == ":":
        text = text[:22] + text[23:]  # the host's colon offset form, read as the legacy +ZZZZ below
    if len(text) != 24 or text[19] not in "+-" or not text[20:].isdigit():
        return None
    try:
        parsed = time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except (ValueError, OverflowError):
        return None
    year, month = parsed.tm_year, parsed.tm_mon
    year -= month <= 2  # days from civil (proleptic Gregorian), so no module beyond `time` is needed
    era, yoe = divmod(year, 400)
    doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + parsed.tm_mday - 1
    days = era * 146097 + yoe * 365 + yoe // 4 - yoe // 100 + doy - 719468
    offset = (int(text[20:22]) * 3600 + int(text[22:24]) * 60) * (1 if text[19] == "+" else -1)
    return float(days * 86400 + parsed.tm_hour * 3600 + parsed.tm_min * 60 + parsed.tm_sec - offset)


def reap_owner_pid_state(previous: dict) -> str:
    """'gone' (no such process), 'reused' (the pid now belongs to a process that started after the recorded owner ran), 'alive',
    or 'unknown' (cannot tell). Only 'gone' and 'reused' prove the recorded owner is dead; everything else keeps the block."""
    pid = previous.get("pid")
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        return "alive"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        pass  # exists, owned by someone else: compare start times below
    except OSError:
        return "unknown"
    started = reap_pid_start(pid)
    if started is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "gone"  # exited between the two looks
        except OSError:
            pass
        return "unknown"
    recorded = previous.get("pidStart")
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        return "reused" if abs(started - recorded) > 2 else "alive"
    # An older journal line has no recorded start: a process that began after the line was written cannot have written it.
    wrote = reap_note_epoch(previous.get("at"))
    if wrote is not None and started > wrote + 2:
        return "reused"
    return "alive"


def reap_dead_owner_note(previous: dict | None, phase: str) -> str | None:
    """Why an unfinished cleanup handoff may be recorded as reviewed without a person, else None: the note is a well-formed
    'started' record (the sweep was killed: timeout, crash, reboot) whose owner process no longer exists and that wrote no
    receipt. Interrupted runs, started runs with receipts and stopped runs without a partial removal are reviewed by
    reap_dead_owner_report; a fragment, an invalid journal, a live or unknown owner or a partial removal needs a person."""
    if phase != "started" or not isinstance(previous, dict):
        return None
    state = reap_owner_pid_state(previous)
    if state not in ("gone", "reused"):
        return None
    pid = previous.get("pid")
    # A failed final note leaves 'started' behind even when the sweep already removed work. Any receipt the dead run wrote
    # (plan, archive, result) proves it may have touched paths, so only a person may review that run. Unreadable receipts fail closed.
    if reap_run_has_receipts(previous.get("run")):
        return None
    return (f"auto-acknowledged: owner pid {pid} ({'reused by another process' if state == 'reused' else 'gone'}) of run {previous.get('run')} ({previous.get('scope')}) exited without a final note; "
            "every planned path passed its gates before its plan receipt and the next sweep re-runs every fresh gate")


REAP_ACK_REPORT_LIMIT = 200
REAP_STOP_NEEDS_PERSON = ("partial:", "changed:", "preserved-state-changed", "result-receipt-unavailable", "removal-", "compaction-archive-failed")


def reap_run_receipt_records(run: str) -> list | None:
    """Every receipt record that names this cleanup run, or None when the receipts cannot be read (fail closed)."""
    found, needle = [], str(run).encode()
    try:
        directory = reap_receipt_dir()
        if not directory.is_dir():
            return []
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if not (entry.name.startswith("receipts-") and entry.name.endswith(".jsonl")):
                    continue
                with open(entry.path, "rb") as handle:
                    for line in handle:
                        if needle not in line:
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(record, dict) and record.get("cleanupOwnerRun") == run:
                            found.append({**record, "_file": entry.name})
    except OSError:
        return None
    return found


def reap_ack_report_problem(token: str, data: bytes) -> str | None:
    """The handoff checklist an acknowledgment report must satisfy (shared by the manual reap-acknowledge and the generated one)."""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return "not utf-8"
    required = (f"Cleanup owner run: {token}", "Receipts reviewed: yes", "Unresolved paths preserved: yes",
                "Deleted paths:", "Retained paths:", "Receipt references:", "Active consumers:", "Next safe step:")
    lines = text.splitlines()
    if b"\0" in data or any(line not in lines for line in required[:3]) \
            or any(not any(entry.startswith(line) and entry[len(line):].strip() for entry in lines) for line in required[3:]):
        return "incomplete"
    return None


def reap_dead_owner_report(previous: dict | None, phase: str, state: str | None = None) -> tuple[str, dict] | None:
    """An interrupted cleanup run whose owner process is provably gone (no such process, or the pid now belongs to a process that started
    later) gets a generated acknowledgment report built from the run's own receipts, with the same checklist fields the manual
    reap-acknowledge requires. Returns (report text, summary) or None (alive/unknown owner, unreadable receipts: a person decides).
    The report lists what the receipts prove; paths the run never reached have no receipt and are re-gated by the next sweep.
    A 'started' run killed after it wrote receipts (no final note: a timeout, a crash, a reboot) is reviewed the same way
    (0.23.10: one tick killed at 11:10 with 7 refused receipts blocked 125 automatic cleans for five hours at 90% disk); a
    'started' run without receipts is reap_dead_owner_note's. A 'stopped' run (it stopped itself: an evidence pass that hit a changed
    file, a partial removal) whose owner is gone is reviewed the same way: 0.23.10 still left every clean refused after one stopped
    evidence pass. Its unfinished paths are listed and preserved; the next sweep re-gates them."""
    if phase not in ("interrupted", "started", "stopped") or not isinstance(previous, dict):
        return None
    state = state or reap_owner_pid_state(previous)
    if state not in ("gone", "reused"):
        return None
    if phase == "stopped" and str(previous.get("outcome") or "").startswith(REAP_STOP_NEEDS_PERSON):
        return None  # a removal that did not finish, a preserved state that changed, or a lost receipt: a person reviews it
    run = str(previous.get("run"))
    records = reap_run_receipt_records(run)
    if records is None:
        return None
    if phase != "interrupted" and any(r.get("phase") == "result" and r.get("outcome") in ("partial", "preserved-state-changed") for r in records):
        return None
    last: dict[str, dict] = {}
    planned: dict[str, dict] = {}
    for record in records:
        path = str(record.get("path"))
        if record.get("phase") == "plan":
            planned.setdefault(path, record)
        elif record.get("phase") == "result":
            last[path] = record
    deleted = sorted(p for p, r in last.items() if r.get("outcome") == "deleted" or r.get("removed"))
    retained = sorted(p for p in last if p not in deleted)
    unresolved = sorted(p for p in planned if p not in last)
    files = sorted({r["_file"] for r in records})

    def listing(paths):
        shown = [f"  - {p}" for p in paths[:REAP_ACK_REPORT_LIMIT]]
        if len(paths) > REAP_ACK_REPORT_LIMIT:
            shown.append(f"  - ... {len(paths) - REAP_ACK_REPORT_LIMIT} more in the receipt files")
        return shown
    why = "reused by a different process" if state == "reused" else "no longer exists"
    text = "\n".join([
        "Generated automatically: the recorded cleanup owner is provably dead, so this handoff was reviewed by the host, not a person.",
        f"Cleanup owner run: {run}",
        "Receipts reviewed: yes",
        "Unresolved paths preserved: yes",
        f"Deleted paths: {len(deleted)} per the run's result receipts" + ("" if deleted else " (none)"), *listing(deleted),
        f"Retained paths: {len(retained)} refused or kept per the run's result receipts" + ("" if retained else " (none)"), *listing(retained),
        f"Unresolved paths: {len(unresolved)} planned without a result receipt; preserved, never deleted from this report" + ("" if unresolved else " (none)"), *listing(unresolved),
        f"Receipt references: {', '.join(files) or 'none written'} in {reap_receipt_dir()} (records naming cleanupOwnerRun {run}); {len(records)} records",
        f"Active consumers: none; owner pid {previous.get('pid')} {why} (scope {previous.get('scope')}, last note {previous.get('at')})",
        f"Stop reason: {previous.get('outcome') or 'none recorded'} (phase {phase})",
        "Next safe step: the next sweep re-runs every normal gate (owner, retention, git proof, locks, open handles, protected leaves) on every path, including those this run never reached",
        ""])
    return text, {"deleted": len(deleted), "retained": len(retained), "unresolved": len(unresolved), "receiptFiles": files,
                  "receiptRecords": len(records), "ownerState": state}


FIXTURE_CLEANUP_WAIT_SECONDS = 120.0   # a fixture removal waits this long for the cleanup lock (backing off) before it names the holder
REAP_LOCK_BACKOFF_START = 0.05         # first poll of a waited-for lock; doubles up to REAP_LOCK_BACKOFF_MAX
REAP_LOCK_BACKOFF_MAX = 2.0


def reap_busy_snapshot(fd: int) -> str:
    """Diagnostic only: an unlocked journal may be stale, partial, or unrelated to the flock holder."""
    fallback = "holder unknown (unverified journal snapshot unavailable)"
    try:
        size = os.fstat(fd).st_size
        tail = os.pread(fd, min(size, 16384), max(0, size - 16384))
        if not tail.endswith(b"\n"):
            return fallback
        note = json.loads(tail.splitlines()[-1])
        if (not isinstance(note, dict) or note.get("phase") != "started"
                or not re.fullmatch(r"[0-9a-f]{12}", str(note.get("run", "")))
                or type(note.get("pid")) is not int or note["pid"] <= 0
                or not isinstance(note.get("scope"), str)
                or not re.fullmatch(r"[a-zA-Z0-9:_.-]{1,100}", note["scope"])):
            return fallback
        return f"unverified journal snapshot (not proof of holder): run {note['run']}, pid {note['pid']}, scope {note['scope']}"
    except (OSError, ValueError, IndexError, TypeError):
        return fallback


def reap_deletion_lease(root: Path, deadline: float) -> int:
    """All embeddings use this per-home kernel lock, never another host's handoff journal."""
    dfd = os.open(root, REAP_ROOT_FLAGS)
    try:
        for name in (".local", "state", "trimreaper", "cleanup"):
            try:
                os.mkdir(name, 0o700, dir_fd=dfd)
            except FileExistsError:
                pass
            child = os.open(name, REAP_DIR_FLAGS, dir_fd=dfd)
            os.close(dfd)
            dfd = child
            info = os.fstat(dfd)
            if (info.st_uid != os.getuid() or info.st_mode & 0o022
                    or (name == "cleanup" and stat.S_IMODE(info.st_mode) != 0o700)):
                raise ReapRefused("cleanup-owner-unavailable:unsafe-deletion-directory")
        fd = os.open("deletion.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     0o600, dir_fd=dfd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ReapRefused("cleanup-owner-unavailable:unsafe-deletion-lock")
            pause = REAP_LOCK_BACKOFF_START
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ReapRefused("cleanup-owner-busy:another deletion pass is active; retry after it finishes")
                    time.sleep(min(remaining, pause))
                    pause = min(pause * 2, REAP_LOCK_BACKOFF_MAX)
            current = os.stat("deletion.lock", dir_fd=dfd, follow_symlinks=False)
            if not os.path.samestat(info, current) or current.st_nlink != 1 or stat.S_IMODE(current.st_mode) != 0o600:
                raise ReapRefused("cleanup-owner-unavailable:deletion-lock-replaced")
            return fd
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(dfd)


@contextmanager
def reap_cleanup_owner(scope: str, acknowledge: dict | None = None, inspect: bool = False, expected: str | None = None, wait: float = 0, preview: bool = False):
    """One deleting worker per artifact home, across jobs, releases, ticks and state directories.
    Keep the inode permanently: unlinking a busy lock would admit a second worker. The private journal in the
    locked file is the handoff note; an interrupted/missing final note refuses the next sweep for investigation.
    Producer locks, ownership and per-item receipts remain mandatory and independent of this exclusion."""
    root = Path(reap_canon(str(reap_home())))
    held = getattr(REAP_CLEANUP_OWNER, "held", None)
    if held and held["pid"] == os.getpid():
        if acknowledge:
            raise ReapRefused("cleanup-owner-busy:cannot-acknowledge-an-active-sweep")
        if expected is not None:
            raise ReapRefused("cleanup-owner-busy:cannot-compact-an-active-sweep")
        if held.get("stopped") and (not inspect or preview):
            raise ReapRefused("cleanup-handoff-stopped:" + held["stopped"])
        if held["root"] != str(root):
            raise ReapRefused("cleanup-owner-unavailable:artifact-home-changed-during-sweep")
        try:
            leased = os.fstat(held["_fd"])
            current = os.stat("disk-cleanup.lock", dir_fd=held["_dirfd"], follow_symlinks=False)
            last = json.loads(os.pread(held["_fd"], min(16384, leased.st_size), max(0, leased.st_size - 16384)).splitlines()[-1])
            if not isinstance(last, dict) or (leased.st_dev, leased.st_ino) != (current.st_dev, current.st_ino) or last.get("run") != held["run"] or last.get("phase") != "started":
                raise ValueError("stale lease")
            fcntl.flock(held["_fd"], fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            held["stopped"] = held.get("stopped") or "cleanup-owner-stale"
            REAP_CLEANUP_OWNER.held = None
            raise ReapRefused("cleanup-owner-stale:read-the-current-handoff-before-retrying")
        yield {"phase": "active", "expectedRun": held["run"], "handoff": {k: v for k, v in held.items() if not k.startswith("_")}} if inspect else held
        return
    fd, deletion_fd, entered = None, None, False
    try:
        dfd = os.open(root, REAP_ROOT_FLAGS)
        try:
            for name in REAP_OWNER_DIRS:
                if not inspect:
                    try:
                        os.mkdir(name, 0o700, dir_fd=dfd)
                    except FileExistsError:
                        pass
                child = os.open(name, REAP_DIR_FLAGS, dir_fd=dfd)
                os.close(dfd)
                dfd = child
                info = os.fstat(dfd)
                if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022
                        or (name == "cleanup" and stat.S_IMODE(info.st_mode) != 0o700)):
                    raise ReapRefused("cleanup-owner-unavailable:unsafe-directory")
            flags = os.O_RDONLY if inspect else os.O_RDWR | os.O_APPEND | os.O_CREAT
            fd = os.open("disk-cleanup.lock", flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
                raise ReapRefused("cleanup-owner-unavailable:not-private-file")
            deadline = time.monotonic() + max(0, wait)
            pause = REAP_LOCK_BACKOFF_START
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as error:
                    if error.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        snapshot = reap_busy_snapshot(fd)
                        if wait > 0:
                            detail = "cleanup-owner-busy:lock held by an active owner; waited " + f"{wait:g}" + " seconds; retry after the owner finishes"
                            if not snapshot.startswith("holder unknown"):
                                detail += "; " + snapshot
                            raise ReapRefused(detail)
                        raise ReapRefused("cleanup-owner-busy:lock held; " + snapshot +
                                          "; age unknown; owner status cannot be inspected until the lock is released; then read the handoff and receipts before retrying")
                    time.sleep(min(pause, remaining))
                    pause = min(pause * 2, REAP_LOCK_BACKOFF_MAX)
            current = os.stat("disk-cleanup.lock", dir_fd=dfd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise ReapRefused("cleanup-owner-unavailable:lock-replaced")
            info = os.fstat(fd)  # read size AFTER exclusion, never from a pre-lock snapshot
            os.lseek(fd, max(0, info.st_size - 16384), os.SEEK_SET)
            tail = os.read(fd, 16384)
            previous, phase = None, "none"
            if tail:
                phase = "fragment" if not tail.endswith(b"\n") else "invalid"
                try:
                    previous = json.loads(tail.splitlines()[-1]) if tail.endswith(b"\n") else None
                except (ValueError, IndexError):
                    pass
                if isinstance(previous, dict) and re.fullmatch(r"[0-9a-f]{12}", str(previous.get("run", ""))):
                    phase = previous.get("phase", "invalid")
                else:
                    previous = None
            history = []
            if not tail:
                with os.scandir(dfd) as entries:
                    if any(entry.name.startswith("owner-history-") and entry.name.endswith(".jsonl") for entry in entries):
                        meta = os.fstat(dfd)
                        history = [("presence-only", meta.st_dev, meta.st_ino, meta.st_mtime_ns, meta.st_ctime_ns)]
                        phase = "compaction-incomplete"  # no archive-count ceiling can disable recovery
            token = previous["run"] if previous else "journal-sha256:" + hashlib.sha256(tail + json.dumps(sorted(history)).encode()).hexdigest()
            if expected is not None and (token != expected or phase not in ("finished", "acknowledged")):
                raise ReapRefused("cleanup-compaction-stale-or-unsettled:read-current-owner-status")
            if inspect:
                if preview and phase not in ("none", "finished", "acknowledged"):
                    dead = reap_dead_owner_note(previous, phase)
                    generated = None if dead else reap_dead_owner_report(previous, phase)
                    if not dead and not generated:
                        raise ReapRefused("cleanup-handoff-incomplete:previous-worker; read reap-owner-status and acknowledge reviewed notes and receipts")
                    if generated:
                        data = generated[0].encode()
                        if len(data) > 65536 or reap_ack_report_problem(token, data):
                            raise ReapRefused("cleanup-handoff-incomplete:generated-report-invalid")
                yield {"phase": phase, "expectedRun": token, "handoff": previous, "bytes": info.st_size}
                return
            if acknowledge:
                if phase in ("none", "finished", "acknowledged"):
                    raise ReapRefused("cleanup-acknowledge-not-needed")
                if acknowledge["run"] != token:
                    raise ReapRefused("cleanup-acknowledge-stale:read-current-owner-status")
            elif phase not in ("none", "finished", "acknowledged"):
                dead = reap_dead_owner_note(previous, phase)
                generated = None if dead else reap_dead_owner_report(previous, phase)
                if not dead and not generated:
                    raise ReapRefused("cleanup-handoff-incomplete:previous-worker; read reap-owner-status and acknowledge reviewed notes and receipts")
                # A killed sweep (a timeout, a crash, a reboot) left no final note. Its owner is gone, and every path it planned
                # passed every gate before its plan receipt; the next sweep re-runs all fresh gates on whatever is left. Record
                # that review in the journal instead of blocking all cleanup until a person signs off (2026-10-29: one killed
                # run stopped every reap, the tick's included, and the disk kept filling).
                # An interrupted run whose owner is provably gone (2026-11-08: pid 8903 died at 17:25 and 78 cleans were refused for
                # nine hours) is reviewed the same way, with a generated private report carrying the manual checklist.
                ack = {"run": token, "pid": previous.get("pid"), "scope": previous.get("scope"), "phase": "acknowledged", "auto": True, "at": iso()}
                if dead:
                    ack["outcome"] = dead
                else:
                    text, summary = generated
                    data = text.encode()
                    if len(data) > 65536 or reap_ack_report_problem(token, data):
                        raise ReapRefused("cleanup-handoff-incomplete:generated-report-invalid")
                    name = f"auto-ack-{token}-{int(time.time())}.md"
                    try:
                        report_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
                        try:
                            if os.write(report_fd, data) != len(data):
                                raise ReapRefused("cleanup-handoff-unavailable:short-write")
                            reap_durable(report_fd)
                        finally:
                            os.close(report_fd)
                    except OSError as error:
                        raise ReapRefused("cleanup-handoff-unavailable:" + reap_named(error)) from error
                    ack.update(outcome=f"auto-acknowledged interrupted run: owner pid {previous.get('pid')} is {summary['ownerState']}; generated report reviewed receipts "
                                       f"({summary['deleted']} deleted, {summary['retained']} retained, {summary['unresolved']} unresolved preserved); "
                                       "every path is re-gated by the next sweep",
                               evidence=str(Path(root, *REAP_OWNER_DIRS, name)), evidenceSha256=hashlib.sha256(data).hexdigest(), report=summary)
                auto = (json.dumps(ack, sort_keys=True) + "\n").encode()
                if tail and not tail.endswith(b"\n"):
                    auto = b"\n" + auto
                if os.write(fd, auto) != len(auto):
                    raise ReapRefused("cleanup-handoff-unavailable:short-write")
                reap_durable(fd)
            owner = {"pid": os.getpid(), "pidStart": reap_pid_start(os.getpid()), "root": str(root), "run": uuid.uuid4().hex[:12], "scope": scope,
                     "receipts": str(reap_receipt_dir()), "previousRun": token if tail or history else None}
            if acknowledge:
                owner.update(evidence=acknowledge["evidence"], evidenceSha256=acknowledge["evidenceSha256"],
                             previousPhase=phase)

            def note(phase, outcome):
                public = {k: v for k, v in owner.items() if not k.startswith("_") and k != "stopped"}
                summary = outcome[:2048]
                while True:
                    line = (json.dumps({**public, "phase": phase, "outcome": summary,
                                       "outcomeTruncated": summary != outcome, "at": iso()}, sort_keys=True) + "\n").encode()
                    if len(line) <= 8192:
                        break
                    if not summary:
                        raise ReapRefused("cleanup-handoff-unavailable:note-too-large")
                    summary = summary[:len(summary) // 2]  # bound ENCODED JSON bytes, including non-ASCII escaping
                try:
                    if tail and not tail.endswith(b"\n") and acknowledge:
                        if os.write(fd, b"\n") != 1:
                            raise ReapRefused("cleanup-handoff-unavailable:short-write")
                    if os.write(fd, line) != len(line):
                        raise ReapRefused("cleanup-handoff-unavailable:short-write")
                    reap_durable(fd)
                    reap_durable(dfd)
                except OSError as error:
                    raise ReapRefused("cleanup-handoff-unavailable:" + reap_named(error)) from error

            if acknowledge:
                note("acknowledged", "notes and receipts reviewed; unresolved paths preserved; fresh deletion gates still required")
                yield owner
                return
            # Status, acknowledgment and journal maintenance are local. Only a deleting owner
            # needs both leases; acquire before writing started, retain through the final note.
            if expected is None:
                deletion_fd = reap_deletion_lease(root, deadline)
            note("started", "in-progress")  # durable before any artifact can be touched
            owner.update(_fd=fd, _dirfd=dfd, _note=note)
            outcome = "returned; inspect per-item receipts for deleted, retained and unresolved paths"
            try:
                REAP_CLEANUP_OWNER.held = owner  # inside the finally-protected region
                entered = True
                if scope != "compact" and info.st_size > REAP_CLEANUP_JOURNAL_BYTES:
                    reap_compact_owned(owner)
                yield owner
            except BaseException:
                outcome = "interrupted; investigate receipts and revalidate every remaining path"
                raise
            finally:
                REAP_CLEANUP_OWNER.held = None
                phase = "stopped" if owner.get("stopped") else "interrupted" if outcome.startswith("interrupted;") else "finished"
                note(phase, owner.get("stopped") or outcome)  # stopped work needs explicit receipt acknowledgment
        finally:
            os.close(dfd)
    except OSError as error:
        if entered:
            raise  # sweep errors are not lock-availability errors
        raise ReapRefused("cleanup-owner-unavailable:" + reap_named(error)) from error
    finally:
        if deletion_fd is not None:
            os.close(deletion_fd)
        if fd is not None:
            os.close(fd)  # releases flock; never unlink the shared lock


def reap_compact_owned(owner: dict) -> dict:
    """Archive the complete journal durably, then compact in-place without ever replacing its lock inode.
    A crash with an empty journal is detected by its retained archive and requires explicit acknowledgment."""
    if getattr(REAP_CLEANUP_OWNER, "held", None) is not owner or owner.get("stopped"):
        raise ReapRefused("cleanup-compaction-needs-active-owner")
    fd, dfd = owner["_fd"], owner["_dirfd"]
    taken, current = os.fstat(fd), os.stat("disk-cleanup.lock", dir_fd=dfd, follow_symlinks=False)
    if (taken.st_dev, taken.st_ino) != (current.st_dev, current.st_ino):
        raise ReapRefused("cleanup-compaction-lock-replaced")
    try:
        space = os.fstatvfs(dfd)  # measure the actual journal/archive filesystem, even on a separate mount
        available = space.f_bavail * space.f_frsize
    except OSError:
        owner["compactionSkipped"] = "space-unverified"
        return {"compacted": False, "reason": "space-unverified"}
    required = max(1, taken.st_size) * 2
    if available < required:
        owner["compactionSkipped"] = "insufficient-free-space"
        return {"compacted": False, "reason": "insufficient-free-space", "availableBytes": available, "requiredBytes": required}
    name = "owner-history-" + uuid.uuid4().hex + ".jsonl"
    archive = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    owner.update(compactionArchiveAttempt=str(Path(owner["root"], *REAP_OWNER_DIRS) / name),
                 compactionArchiveBytes=0, compactionArchiveComplete=False)
    digest, count = hashlib.sha256(), 0
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        while chunk := os.read(fd, 65536):
            if os.write(archive, chunk) != len(chunk):
                raise ReapRefused("cleanup-compaction-archive-short-write")
            digest.update(chunk)
            count += len(chunk)
            owner["compactionArchiveBytes"] = count
        reap_durable(archive)
        reap_durable(dfd)  # archive bytes AND name durable before any truncation
        owner["compactionArchiveComplete"] = True
    except (OSError, ReapRefused) as error:
        try:
            owner["compactionArchiveBytes"] = os.fstat(archive).st_size
        except OSError:
            owner["compactionArchiveBytes"] = None
            owner["compactionArchiveBytesUnverified"] = True
        owner["stopped"] = owner.get("stopped") or "compaction-archive-failed:" + reap_named(error)
        raise  # the interrupted/stopped note names the partial archive; never leave unattributed debris
    finally:
        os.close(archive)
    owner.update(historyArchive=str(Path(owner["root"], *REAP_OWNER_DIRS) / name), historyArchiveSha256=digest.hexdigest())
    os.ftruncate(fd, 0)  # same locked inode; archives preserve every old note
    owner["_note"]("started", "journal compacted in place; retained history archive is the receipt for the ownership chain")
    return {"compacted": True, "archive": owner["historyArchive"], "archiveSha256": digest.hexdigest(), "archivedBytes": count}


REAP_SIZE_ESCALATE = 3   # a limit-bound sizing pass doubles the next pass's time and entry budget this many times (8x), persisted per folder


def reap_size_key(path: str) -> str:
    return "reap:size:" + hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:24]


def reap_size_plan(path: str, seconds: float) -> tuple[float, int]:
    """Time and entry budget for sizing this folder before its removal. A folder whose earlier passes ended at a limit
    (`size-time-limit`, `size-entry-limit`) gets twice the budget each time, so a huge tree is sized over successive ticks instead
    of being refused for the same reason forever."""
    try:
        with db() as conn:
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (reap_size_key(path),))
        passes = int(json.loads(stored["value"]).get("passes", 0)) if stored else 0
    except (HostError, OSError, ValueError, TypeError, sqlite3.Error):
        passes = 0
    factor = 2 ** min(max(passes, 0), REAP_SIZE_ESCALATE)
    return seconds * factor, REAP_WALK_ENTRIES * factor


def reap_size_note(path: str, sizing: dict) -> None:
    """Remember a limit-bound pass (for the next pass's budget); forget the folder once it sized completely."""
    try:
        with db() as conn:
            limited = not sizing["complete"] and str(sizing.get("reason")) in ("size-time-limit", "size-entry-limit")
            if limited:
                stored = row(conn, "SELECT value FROM meta WHERE key=?", (reap_size_key(path),))
                passes = int(json.loads(stored["value"]).get("passes", 0)) if stored else 0
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (reap_size_key(path), json.dumps(
                    {"passes": passes + 1, "reason": sizing["reason"], "at": now(), "path": path})))
            elif sizing["complete"]:
                conn.execute("DELETE FROM meta WHERE key=?", (reap_size_key(path),))
    except (HostError, OSError, ValueError, TypeError, sqlite3.Error):
        pass


REAP_MAIN_BUSY = ("index.lock", "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "sequencer")


def reap_worktree_main_busy(common: str) -> str | None:
    """Why the main repository must not have a worktree entry forgotten (or its worktree removed) right now: an `index.lock` (a git
    command is writing there) or an operation in progress (rebase, merge, cherry-pick, revert, bisect). None when idle."""
    for name in REAP_MAIN_BUSY:
        if os.path.lexists(os.path.join(common, name)):
            return "index-lock" if name == "index.lock" else f"mid-operation:{name}"
    return None


def reap_worktree_forget(common: str, gitdir: str | None, removed: str) -> str:
    """After a linked worktree's folder is gone, the main repository forgets exactly that worktree: its entry
    <common>/worktrees/<name>, and only when the entry's gitdir pointer names the folder just removed and it is not locked.
    `git worktree prune` is not used: it drops every stale entry of the shared repository, including another agent's
    worktree on an unmounted volume. Returns the name of the check recorded."""
    try:
        entry = os.path.realpath(gitdir) if gitdir else ""
        if not entry or os.path.dirname(entry) != os.path.join(os.path.realpath(common), "worktrees"):
            return "worktree-entry-kept:not-an-entry"
        if stat.S_ISLNK(os.lstat(entry).st_mode) or not os.path.isdir(entry):
            return "worktree-entry-kept:not-a-directory"
        pointer = reap_read_pointer(os.path.join(entry, "gitdir"))
        if os.path.realpath(os.path.dirname(pointer)) != os.path.realpath(removed):
            return "worktree-entry-kept:points-elsewhere"
        if os.path.lexists(os.path.join(entry, "locked")):
            return "worktree-entry-kept:locked"
        busy = reap_worktree_main_busy(common)
        if busy:
            return f"worktree-entry-kept:main-busy:{busy}"
        kept = reap_marker_keeps(entry, inside=True)
        if kept:
            return f"worktree-entry-kept:retention:{kept[0]}"
        shutil.rmtree(entry)
        return "worktree-entry-forgotten"
    except FileNotFoundError:
        return "worktree-entry-forgotten"
    except (OSError, UnicodeError) as error:
        return "worktree-entry-kept:" + reap_named(error)


def reap_name_fence(item: dict, deadline: float | None = None) -> None:
    """Name the structural fence that keeps a derived dir held unmarked, when the item carries none yet: a `dist` that is not
    plain web output (or is release-shaped), a `target` without Cargo's own marks, a misplaced derived dir. A fence only ever
    labels a hold, never authorizes a removal, so `pressure=False`: no pressure verdict is taken for a folder the pass did not
    judge, and no marker the dir carries is considered. The walk it may run is bounded by `deadline`: a cached listing gives a
    stored hold a few seconds and its `dist` walk gets exactly that, never the whole audit's ceiling."""
    if item.get("quietReason") or item.get("kind") not in REAP_PRESSURE_KINDS:
        return
    if item.get("class") not in ("job-clone-regenerable", "scratch-regenerable"):
        return
    if os.path.basename(item.get("path") or "") != item.get("kind"):
        return
    if deadline is None:
        deadline = reap_scoped_deadline()
    try:
        fence = reap_scoped_fence(item, pressure=False, deadline=deadline)
    except (ReapRefused, KeyError, TypeError, OSError):
        return
    if fence:
        item["quietReason"] = fence


def reap_hold_label(retention: str, quiet: str | None = None) -> str:
    """The refusal text for one kept item: the engine's exact fence when the hold it derives is `unmarked` (a `dist` that is
    not plain web output, a `target` without Cargo's marks, below the pressure threshold), else its retention class. A fence
    only ever names why a folder stays: it is never compared, never stored as an authority, and never promotes a kept item."""
    fence = quiet if retention == "unmarked" and isinstance(quiet, str) and quiet.strip() else None
    return "retention-preserved:" + (fence[:60] if fence else retention[:40])


def reap_item_strict(item: dict, mode: str = "delete", ctx: dict | None = None) -> dict:
    """Gate, then (in "delete" mode) remove, one directory. The only function that removes a host's artifacts (the reaper's own
    housekeeping and evidence-file expiry are listed in docs/SAFETY.md).
    mode: "delete" removes it; "dry-run" runs every fresh gate but removes and writes nothing; "audit" is a dry run
    that shares one process snapshot (ctx) and takes no locks it would have to create.

    Order, all of it under the producer locks once they are taken: manifest (owner, class, retention), canonical boundary
    and fence, retention re-derived, the host's own job claims, locks, git proofs, protected-leaf identities, size, the durable
    plan receipt, claims again, the fresh process and open-file scan, the identity of the item, the last protected scan,
    claims and retention again, the removal, the identities again, the result receipt. Nothing is cached between items
    in delete mode."""
    ctx = ctx if ctx is not None else {}
    apply = mode == "delete"
    result = {"path": item.get("path"), "owner": item.get("owner"), "class": item.get("class"), "kind": item.get("kind"),
              "ownership": item.get("ownership"), "retention": item.get("retention"), "bytes": None, "bytesIncomplete": False, "sizeReason": None, "archive": None, "checks": [], "preserved": [],
              "outcome": "refused", "reason": None}
    checks = result["checks"]
    cleanup_owner = getattr(REAP_CLEANUP_OWNER, "held", None)
    with ExitStack() as stack:
        try:
            if apply:
                cleanup_owner = stack.enter_context(reap_cleanup_owner("item"))
                checks.append("single-cleanup-worker")
            spec = REAP_CLASSES.get(item.get("class"))
            if not item.get("owner") or not spec or not item.get("path") or not item.get("root"):
                raise ReapRefused("retention-gate:owner-and-class-required")
            declared = item.get("retention")
            if not isinstance(declared, str) or not declared.strip():
                raise ReapRefused("retention-gate:retention-missing")
            if item.get("class") == "agent-scratch":
                item["idleSeconds"] = ctx.get("sizeBudget", 120)
            if item.get("class") == "agent-scratch" and declared == "unmarked":
                # A listed refusal can only keep a folder, never authorize removal. Do not walk every retained/unproved
                # folder again after the listing spent its budget. Raw caller-created items still get their own proof.
                proof = item.get("idleProof") if item.get("idleListed") else None
                if item.get("idleListed") and not isinstance(proof, dict):
                    raise ReapRefused("retention-preserved:unmarked")
                if not isinstance(proof, dict):
                    proof = reap_scratch_idle_proof(item["path"], seconds=reap_scratch_proof_seconds(item))
                item["idleProof"], result["idleProof"] = proof, proof
                if item.get("idleSeconds") is not None:  # a missing budget is no cap, not zero seconds
                    item["idleSeconds"] = max(0.0, float(item["idleSeconds"]) - proof["elapsed"])  # what is left of it
                if proof["idle"]:
                    raise ReapRefused("retention-changed")
                raise ReapRefused(reap_item_idle_reason(item))
            if declared != REAP_DISPOSABLE:
                if declared == "unmarked":
                    reap_name_fence(item)  # the exact reason it stays is reported, never only the class
                    raise ReapRefused(reap_hold_label(declared, item.get("quietReason")))
                if item.get("retentionFrom"):
                    result["retentionFrom"] = item["retentionFrom"]
                raise ReapRefused(reap_hold_label(declared))
            checks.append("retention-owner-class")
            info = os.lstat(item["path"])
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ReapRefused("not-a-real-directory")
            if os.lstat(item["root"]).st_dev != info.st_dev:
                raise ReapRefused("crosses-filesystem")
            result["kind"] = reap_boundary(item)
            fence = reap_fence(item["path"], item["root"])
            checks.append("canonical-boundary")
            if item["class"] == "job-archive" and reap_archive_scratch(item["path"]):
                raise ReapRefused("scratch-protected-archive-permanent")  # a disposable marker cannot expire a sole protected copy
            targeted = item["class"] == "job-derived-output"
            if targeted:
                source = item["source"]
                source_fence = reap_fence(source, item["sourceRoot"])
                projects = reap_output_projects(source, item["path"], item["root"])
                stack.enter_context(reap_locks([reap_queue_lock(p) for p in projects], create=apply))
                # The core guard implements the shared cooperative protocol; host ownership is
                # verified under these exact locks, not by a blanket all-writers=True assertion.
                guard = globals().get("reap_output_producer_guard")
                if not callable(guard):
                    raise ReapRefused("output-producer-unverified:host-guard-unavailable")
                proof = stack.enter_context(guard(source, item["path"]))
                reap_output_producer_proof(item, proof, projects)
                if result["kind"] == "target":
                    stack.enter_context(reap_locks(reap_cargo_locks(item["path"]), create=False))
                checks.extend(["exclusive-output-producer-guard", "producer-locks"])
            if mode == "audit" and item.get("class") == "agent-scratch" and item.get("idleListed") and isinstance(item.get("idleProof"), dict):
                item["idleProofHint"] = item["idleProof"]
            retention = reap_retention(item)  # established now, from the directory itself: the declared value is only a claim
            if item.get("retentionFrom"):
                result["retentionFrom"] = item["retentionFrom"]
                raise ReapRefused(reap_hold_label(retention))
            if item.get("class") == "agent-scratch":
                if isinstance(item.get("idleProof"), dict):
                    result["idleProof"] = item.get("idleProof")  # the proof this call just took, with the budget it spent
                    if item.get("idleSeconds") is not None:
                        item["idleSeconds"] = max(0.0, float(item["idleSeconds"]) - item["idleProof"].get("elapsed", 0.0))
            if retention != REAP_DISPOSABLE:
                if item.get("class") == "agent-scratch" and retention == "unmarked":
                    raise ReapRefused(reap_item_idle_reason(item))
                raise ReapRefused(reap_hold_label(retention, item.get("quietReason")))
            checks.append("retention-disposable")
            expiring_evidence = reap_marked_evidence_item(item)
            if expiring_evidence:
                checks.append("marked-evidence-expired-report-kept")
            evidence = reap_authority(item)
            checks.extend(["owner-terminal", "no-other-claim"])
            allow_git = item["class"] in ("job-cache-subdir", "agent-scratch", "job-clone-root", "release-evidence")
            whole_clone = item["class"] == "job-clone-root"
            if whole_clone:
                # the clone's own build-queue lock and every Cargo lock in it, held through the removal
                stack.enter_context(reap_locks([reap_queue_lock(item["path"])], create=apply))
                for target in ("target", "src-tauri/target"):
                    if os.path.isdir(os.path.join(item["path"], target)) and not os.path.islink(os.path.join(item["path"], target)):
                        stack.enter_context(reap_locks(reap_cargo_locks(os.path.join(item["path"], target)), create=False))
                checks.append("producer-locks")
            elif spec["lock"] and not targeted:
                projects, current = [], Path(item["path"]).parent
                while reap_inside(str(current), item["root"]):
                    projects.append(str(current))
                    current = current.parent
                locks = [reap_queue_lock(p) for p in projects]
                if item["class"] == "release-target":
                    locks.append(reap_queue_lock(str(Path(item["root"]).parent)))
                if result["kind"] == "target":
                    locks.extend(reap_cargo_locks(item["path"]))
                stack.enter_context(reap_locks(locks, create=apply))  # held through the removal and the result receipt
                checks.append("producer-locks")
            elif expiring_evidence:
                queue_locks, cargo_locks = reap_marked_evidence_locks(item["path"])
                stack.enter_context(reap_locks(queue_locks, create=apply))
                stack.enter_context(reap_locks(cargo_locks, create=False))
                checks.append("marked-evidence-producer-locks")
            elif item["class"] == "job-cache-subdir" and reap_cachedir_tagged(item["path"]):
                # a Cargo target dir kept in a job folder: its existing build locks are held through the removal too
                stack.enter_context(reap_locks(reap_cargo_locks(item["path"]), create=False))
                checks.append("cache-tag-locks")
            repos, proved, git_dirs, archive, templates, secrets = [], set(), [], None, frozenset(), []
            revet = None
            item.pop("archiveUnsaved", None)
            scratch = item["class"] == "agent-scratch" and reap_scratch_protected(item["path"])
            protected_ok = whole_clone and reap_policy().get("cloneProtectedCopies", "remove") == "remove"
            scan_size = {} if (mode == "audit" and reap_metadata_size is _REAP_METADATA_SIZE_ORIG and allow_git) else None
            scan_done = False
            try:
                templates = reap_repo_templates(item["path"], whole_clone) if (whole_clone or (allow_git and not expiring_evidence)) else frozenset()
                reap_protected_scan(item["path"], allow_git=allow_git, markers=True, repos=repos if allow_git else None, nested_disposable=whole_clone,
                                    templates=templates, protected_ok=protected_ok, secrets=secrets if protected_ok or scratch else None,
                                    expiring_evidence=expiring_evidence, scratch=scratch, size_out=scan_size,
                                    clones=ReapClones(ctx.get("clones"), item["path"]))
                scan_done = True
                if whole_clone:  # exactly one repository, the clone itself: a nested repository keeps the whole clone
                    if set(repos) != {item["path"]}:
                        raise ReapRefused("nested-git-in-clone")
                    needs = spec["git"] + (("protected-ok",) if protected_ok else ())
                    checks.extend(reap_git_proof(item["path"], item["path"], needs, ctx.setdefault("git", {}) if mode == "audit" else None))
                    proved.add(item["path"])
                    code, dirs = reap_git(item["path"], "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
                    gitdir, _, common = dirs.strip().partition("\n")
                    result["gitCommonDir"] = common.strip() if code == 0 and common.strip() and common.strip() != os.path.join(item["path"], ".git") else None
                    result["gitWorktreeDir"] = gitdir.strip() if result["gitCommonDir"] else None
                    if result["gitCommonDir"]:
                        # Checked before removal: a linked worktree removed while its main repository is busy would leave a
                        # dangling worktree entry there, because the entry is only forgotten when the main repository is idle.
                        busy = reap_worktree_main_busy(result["gitCommonDir"])
                        if busy:
                            raise ReapRefused(f"worktree-main-busy:{busy}")
                    held = [name for name in secrets if not any(part in REAP_ARCHIVE_SKIP for part in Path(name).parts[:-1])]  # not a package's .env.example in node_modules
                    if held and reap_archive_on() and reap_archive_eligible(item):
                        # secret copies and local state go with the clone under cloneProtectedCopies=remove: archived first (owner-only)
                        raise ReapRefused(f"protected-copies:{len(held)}:{held[0][:60]}")
                elif targeted:
                    if reap_inside(item["path"], item["source"]):
                        checks.extend(reap_git_proof(item["source"], item["path"], ("ignored", "untracked")))
                    else:
                        # The host guard proves the detached source/output association; Git cannot check-ignore
                        # outside the checkout. Source Git metadata must nevertheless be safe to interpret.
                        reap_git_gate(item["source"])
                        checks.append("detached-source-git-safe")
                elif spec["git"]:
                    needs = reap_class_git_needs(item)
                    checks.extend(reap_git_proof(item.get("repo") or item["root"], item["path"], needs, ctx.setdefault("git", {}) if mode == "audit" else None))
                    if mode != "audit" and set(needs) <= {"ignored", "untracked"}:
                        revet = (item.get("repo") or item["root"], item["path"], needs)  # a derived dir's two cheap proofs are asked again at the end
                if allow_git and not whole_clone:  # EVERY .git the scan permits is proved, at any depth and under any name, or the item stays whole
                    for repo in sorted(set(repos)):
                        needs = ("clean", "pushed", "all-refs") + (("protected-ok",) if scratch else ())
                        checks.extend(["nested-" + c for c in reap_git_proof(repo, repo, needs, ctx.setdefault("git", {}) if mode == "audit" else None)])
                        proved.add(repo)
                    checks.append("every-nested-git-proved")
            except ReapRefused as refusal:
                # cloneArchive=archive: work no remote holds (or a repository git cannot read) is saved first; otherwise the refusal stands
                archive = reap_archive_settles(item, str(refusal), reap_archive_eligible(item))
                if item["class"] == "agent-scratch":
                    item["archiveUnsaved"] = True  # unsaved git work, not protected copies: the full archive (bundles, files), which expires
                if not (mode == "audit" and not scratch and scan_done and allow_git):
                    repos, git_dirs = [], []
                    scan_size = {} if (mode == "audit" and reap_metadata_size is _REAP_METADATA_SIZE_ORIG) else None
                    reap_protected_scan(item["path"], allow_git=True, markers=True, repos=repos, git_dirs=git_dirs, nested_disposable=whole_clone,
                                        templates=templates, protected_ok=protected_ok, expiring_evidence=expiring_evidence,
                                        size_out=scan_size, clones=ReapClones(ctx.get("clones"), item["path"]))
                proved = set(repos)
                result["archive"] = {"reason": archive["reason"], "repositories": len(proved), "gitDirs": len(set(git_dirs))}
                checks.append("archive-settles-refusal")
            if item.get("unsavedWindow") and archive is None:
                # Quiet for unsavedArchiveDays only, and git work no remote holds is not what is left: the longer window stands.
                raise ReapRefused("idle-recent-change" if item["class"] == "agent-scratch" else "retention-preserved:unmarked")
            if scratch and secrets:
                # Nested Git must already have passed its unchanged clean/pushed/all-refs proofs above.
                # This exception saves protected material only; it never settles unsaved source refusals.
                archive = {"reason": "scratch-protected-copies"}
                result["archive"] = {"reason": archive["reason"], "repositories": 0, "gitDirs": 0}
                checks.append("scratch-protected-archive-required")
            before = []
            if mode != "audit":
                before = [reap_identity(leaf) for leaf in reap_preserved_leaves(item["path"], item["root"])]
                result["preserved"] = before
                checks.append("preserved-root-metadata")
            seconds, entry_limit = reap_size_plan(item["path"], ctx.get("sizeBudget", 120)) if apply else (ctx.get("sizeBudget", 120), REAP_WALK_ENTRIES)
            if scan_size and "bytes" in scan_size and seconds > 0:
                sizing = scan_size
            else:
                sizing = reap_metadata_size(item["path"], seconds, entry_limit,
                                            templates=templates, protected_ok=protected_ok,
                                            scratch=scratch, vendored_fn=lambda: reap_vendored_templates(item["path"]),
                                            clones=ReapClones(ctx.get("clones"), item["path"]))
            if apply:
                reap_size_note(item["path"], sizing)
            result["bytes"] = sizing["bytes"]
            if not sizing["complete"]:
                result["bytesIncomplete"] = True
                result["sizeReason"] = sizing["reason"]
                raise ReapRefused(sizing["reason"])
            if apply:
                reap_receipt({"phase": "plan", "run": ctx.get("run"), **{k: result[k] for k in ("path", "owner", "class", "kind", "ownership", "retention", "bytes", "archive", "checks", "preserved")}, **({"idleProof": result["idleProof"]} if result.get("idleProof") else {})})
                checks.append("plan-receipt-durable")
            if reap_authority(item) != evidence:
                raise ReapRefused("authority-changed")
            reap_item_holders(item, _reap_ctx_table(ctx) if mode == "audit" else None)  # fresh, with the locks still held
            checks.append("no-process-or-handle")
            made = None
            if archive is not None:  # saved and verified under the same locks, before the last look and the removal
                if apply:
                    made = reap_archive_create(item, archive, repos, git_dirs, ctx.get("run"))
                    result["archive"].update({k: made.get(k) for k in ("path", "bytes", "files", "inputBytes", "bundles", "protectedFiles", "lfsObjects", "manifestSha256", "reused", "superseded")})
                    if made.get("gitCommonDir"):
                        result["gitCommonDir"], result["gitWorktreeDir"] = made["gitCommonDir"], made.get("gitDir")
                    checks.append("archive-verified")
                    if scratch:
                        reap_receipt({"phase": "archive", "run": ctx.get("run"), "path": item["path"],
                                      "class": "agent-scratch", "archive": result["archive"]})
                        checks.append("archive-receipt-durable")
                else:
                    checks.append("archive-planned")
            last = os.lstat(item["path"])
            if (last.st_dev, last.st_ino) != (fence[-1][1], fence[-1][2]) or not stat.S_ISDIR(last.st_mode):
                raise ReapRefused("identity-changed")
            if mode == "audit":
                checks.append("no-protected-leaf")
                checks.append("authority-final")
                result["outcome"] = "would-delete"
                return result
            again, again_dirs = [], []
            if whole_clone or templates:
                try:
                    current = reap_repo_templates(item["path"], whole_clone)
                except ReapRefused:
                    if archive is None:
                        raise
                    current = templates  # git cannot be read at all: the archive path already saved the folder as plain files
                if current != templates:
                    raise ReapRefused("tracked-templates-changed")
            reap_protected_scan(item["path"], allow_git=allow_git, markers=True, repos=again if allow_git else None, nested_disposable=whole_clone,
                                templates=templates, protected_ok=protected_ok,
                                git_dirs=again_dirs if archive is not None and not scratch else None, expiring_evidence=expiring_evidence,
                                scratch=scratch)  # last look
            if set(again) != proved or (archive is not None and sorted(set(again_dirs)) != sorted(set(git_dirs))):
                raise ReapRefused("nested-git-changed")
            if made is not None:  # the archive took time: a process, a file, an ignored folder or a ref may have moved since
                reap_item_holders(item, None)  # fresh probes again, locks still held
                checks.append("no-process-or-handle-after-archive")
                units, collected = reap_archive_state(item, again, again_dirs)
                if reap_archive_fingerprint(units, collected) != made["fingerprint"]:
                    raise ReapRefused("archive-stale:folder-changed-after-archive")
                if collected["stamp"] != made["stamp"]:
                    raise ReapRefused("archive-stale:tree-changed-after-archive")
                checks.append("archive-still-current")
                for gitdir, common, root in made.get("gitLinked") or []:  # the main repository may have started a rebase or taken a lock meanwhile
                    busy = None if reap_inside(common, item["path"]) else reap_worktree_main_busy(common)
                    if busy:
                        raise ReapRefused(f"worktree-main-busy:{busy}")
            checks.append("no-protected-leaf")
            spared = reap_spared(item["path"])
            def markers():
                return reap_marker_state(item["path"], item.get("root"), item.get("link"), item.get("source"))
            def still_disposable():
                if item.get("class") == "agent-scratch":
                    # The last look gets the whole per-folder budget, never what an earlier proof of this visit left of it: a
                    # proof that stopped on a spent budget could not remove anything, it could only keep the folder for good.
                    item["idleSeconds"] = None
                retention = reap_retention(item)
                if item.get("class") == "agent-scratch":
                    proof = item.get("idleProof")
                    if isinstance(proof, dict):
                        result["idleProof"] = proof  # the last proof, before anything is removed
                if retention != REAP_DISPOSABLE:
                    if item.get("class") == "agent-scratch" and isinstance(item.get("idleProof"), dict) \
                            and item["idleProof"].get("reason", "").startswith("budget"):
                        raise ReapRefused(reap_item_idle_reason(item))  # the budget is why it stopped: say so
                    raise ReapRefused("retention-changed")
            allowed_by = markers()  # before the question, so the answer never rests on a marker this did not see
            still_disposable()
            if reap_authority(item) != evidence:
                raise ReapRefused("authority-changed")
            checks.append("authority-final")
            if revet:
                # Immediately before the removal, with the locks held: the git proofs of a derived dir again (a file tracked, an ancestor
                # ignored, a unignore since the first look). Retention, Cargo's mark, placement and the release fence were recomputed above.
                checks.extend("final-" + c for c in reap_git_proof(*revet))
            if targeted and reap_fence(item["source"], item["sourceRoot"]) != source_fence:
                raise ReapRefused("output-source-identity-changed")
            if not apply:
                result["outcome"] = "would-delete"
            else:
                reap_item_holders(item, None)  # once more, after the archive and its tree compare took their time
                checks.append("no-process-or-handle-final")
                if made is not None:
                    # Stamped BEFORE the first byte is removed: a crash or power loss part-way through leaves a stamped archive, which the
                    # superseding pass never deletes (an unstamped one next to a half-removed clone could be replaced by a smaller archive
                    # of the remainder, losing the files that were already gone). Its expiry counts from the removal's start.
                    had_stamp = reap_archive_sole_since(made["path"]) is not None  # an earlier incarnation's stamp is never ours to undo
                    since = reap_archive_mark_sole(made["path"], item["path"], ctx.get("run"))
                    result["archive"]["soleCopySince"] = since
                    checks.append("archive-sole-copy-recorded" if since else "archive-sole-copy-unrecorded")
                    if not since:
                        raise ReapRefused("archive-sole-copy-unrecorded")  # no stamp, no removal: the archive must be protected first
                expiring_pins = reap_archive_pins_read(item["path"]) if item.get("class") == "job-archive" else None  # read before the folder goes
                try:
                    removal_templates = dict.fromkeys(templates)
                    removal_templates.update(reap_vendored_templates(item["path"]))
                    scratch_saved = None
                    if scratch and archive is not None:
                        if made is None or not since:
                            raise ReapRefused("scratch-protected-archive-required")
                        reap_scratch_scope(item["path"])
                        units, collected = reap_archive_state(item, again, again_dirs)
                        if reap_archive_fingerprint(units, collected) != made["fingerprint"] or collected["stamp"] != made["stamp"]:
                            raise ReapRefused("archive-stale:tree-changed-before-removal")
                        scratch_saved = {"entries": made["scratchEntries"], "hashes": made["scratchHashes"],
                                         "deadline": time.monotonic() + REAP_ARCHIVE_SECONDS}
                    # The probes and the archive took time. Whatever allowed the removal (a disposable marker, a report beside marked
                    # evidence, an expired window) must allow it now, and by the very same markers.
                    still_disposable()
                    if reap_authority(item) != evidence:
                        raise ReapRefused("authority-changed")
                    if markers() != allowed_by or reap_spared_gone(item["path"], spared):
                        raise ReapRefused("retention-changed")
                    checks.append("retention-final")
                    reap_remove_and_verify(fence, item["path"], before, result, allow_git, removal_templates, protected_ok, expiring_evidence, scratch_saved,
                                           spared=spared)
                finally:
                    if made is not None and since and not had_stamp and not result.get("removed"):
                        # Nothing was removed (the removal refused before its first byte): the clone is still the primary copy and the archive's
                        # expiry clock must not have started. A removal that began keeps its stamp, whatever happened after.
                        try:
                            os.unlink(os.path.join(made["path"], "sole-copy-since.json"))
                        except OSError:
                            pass
                        result["archive"].pop("soleCopySince", None)
                if expiring_pins is not None and result["outcome"] == "deleted":
                    # an expired archive no longer needs its thin bundles' prerequisites kept alive in the main repository
                    checks.extend(f"thin-pin-{state}" if state == "released" else state for state in reap_archive_pins_release(expiring_pins))
                if whole_clone and result["outcome"] == "deleted" and result.get("gitCommonDir"):
                    # the main repository forgets this removed linked worktree and no other entry (its branch, tags and stash stay)
                    checks.append(reap_worktree_forget(result["gitCommonDir"], result.get("gitWorktreeDir"), item["path"]))
                elif not whole_clone and result["outcome"] == "deleted" and made is not None:
                    # Linked worktrees INSIDE the removed folder (their HEAD is in the archive): each one's main repository, when it
                    # lives outside the folder, forgets exactly that entry, so it is left with no dangling worktree.
                    for gitdir, common, root in made.get("gitLinked") or []:
                        if not reap_inside(common, item["path"]):
                            checks.append(reap_worktree_forget(common, gitdir, root))
        except ReapRefused as refusal:
            result["reason"] = str(refusal)
        except (OSError, ValueError, sqlite3.Error) as error:
            if "removed" in result:  # the removal ran and was verified: keep that outcome, add the cause
                result["reason"] = f"{result['reason']};error:{reap_named(error)}"
            else:
                result["outcome"], result["reason"] = "error", f"{error.__class__.__name__}:{getattr(error, 'errno', '')}"
        finally:
            if apply:  # still inside the lock block: the result is receipted before any lock is released
                try:
                    reap_receipt({"phase": "result", "run": ctx.get("run"), "outcome": result["outcome"], "reason": result["reason"],
                                  "removed": result.get("removed"), "bytesIncomplete": result["bytesIncomplete"], "sizeReason": result["sizeReason"], **{k: result[k] for k in ("path", "owner", "class", "kind", "ownership", "retention", "bytes", "archive", "checks", "preserved")}, **({"idleProof": result["idleProof"]} if result.get("idleProof") else {})})
                except ReapRefused:
                    result["receiptWritten"] = False
                    result["stopped"] = result.get("stopped") or "result-receipt-unavailable"
                if cleanup_owner and cleanup_owner.get("stopped"):
                    result["stopped"] = result.get("stopped") or cleanup_owner["stopped"]
                if result.get("stopped"):
                    held = cleanup_owner or getattr(REAP_CLEANUP_OWNER, "held", None)
                    if held:
                        held["stopped"] = held.get("stopped") or result["stopped"]
    return result


# ---- job level: when a job's artifacts become reapable --------------------------------------------------------------

def reap_live_snapshot() -> tuple:
    """Live terminal ids and how long each has been idle, or (None, None) when the host cannot be asked (then no
    terminal-bound job is reapable). Both come from one snapshot so a job's terminal proof cannot mix two moments."""
    try:
        live = live_all()
    except (HostError, OSError):
        return None, None
    idle = {}
    for terminal in live:
        try:
            idle[terminal["id"]] = max(0.0, float(terminal.get("idleSeconds") or 0))
        except (TypeError, ValueError):
            idle.pop(terminal["id"], None)  # unknown idleness never counts as idle
    return {s["id"] for s in live}, idle


def reap_live_ids() -> set | None:
    """Ids of live terminals, or None when the terminal host cannot be asked (then no terminal-bound job is reapable)."""
    return reap_live_snapshot()[0]


def reap_idle_map(live: list) -> dict:
    """Seconds each live terminal has been idle, from a snapshot the caller already holds."""
    idle = {}
    for terminal in live:
        try:
            idle[terminal["id"]] = max(0.0, float(terminal.get("idleSeconds") or 0))
        except (TypeError, ValueError):
            continue
    return idle


def reap_open_terminal_grace_hours(policy: dict | None = None) -> float:
    """`reapOpenTerminalGraceHours`: how long a finished job's still-open worker terminal may stay idle before it stops
    holding that job's folders (0 keeps every folder of a job whose terminal is open)."""
    value = (policy or reap_policy()).get("reapOpenTerminalGraceHours", 0)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0.0


def reap_open_terminal_past_grace(job: dict, idle: dict | None, policy: dict | None = None) -> bool:
    """The documented rule: once the job finished `reapOpenTerminalGraceHours` ago AND its worker terminal has been idle
    as long, that open terminal no longer holds the job's folders. The terminal itself is never closed or touched, and
    every other proof (a live process using the folder, a retention marker, git state, the item's own settled mtime)
    still runs. Unknown idleness or a resumed terminal keep the old wait."""
    terminal = job.get("terminal_id")
    hours = reap_open_terminal_grace_hours(policy)
    finished = job.get("finished_at")
    if not terminal or not hours or not idle or not isinstance(finished, (int, float)) or isinstance(finished, bool):
        return False
    grace = hours * 3600
    idle_for = idle.get(terminal)
    return (isinstance(idle_for, (int, float)) and not isinstance(idle_for, bool) and idle_for >= grace
            and 0 < finished <= now() - grace)


def reap_terminal_cleanup_state(conn, terminal: str) -> str:
    """Where a live worker terminal of a finished job stands on the supported cleanup path (the cleanup-status words): the record's
    status; `awaiting-verification` when every job on it is done and no verified record exists yet; otherwise it needs a
    cleanup-record from an operator or verifier before the guarded cleanup may close it."""
    record = row(conn, "SELECT status FROM cleanup_records WHERE terminal_id=?", (terminal,))
    if record:
        return record["status"]
    jobs = rows(conn, "SELECT status FROM jobs WHERE terminal_id=?", (terminal,))
    return "awaiting-verification" if jobs and all(j["status"] == "done" for j in jobs) else "needs-cleanup-record"


REAP_TERMINAL_OPEN_GRACE = 6 * 3600     # a finished job's live worker terminal this long after it finished is reported (and handed off), not just waited for
REAP_TERMINAL_OPEN_REPEAT = 86400       # ... and reported again this often while nothing about it changes


def reap_terminal_handoff(job: dict, state: str) -> dict:
    """What closes a finished job's still-open worker terminal, through the supported cleanup path only (the reaper never closes a
    terminal and never removes anything under a live terminal's cwd)."""
    terminal = job.get("terminal_id")
    if state == "verified":
        step = "verified: the guarded cleanup closes it after closeGraceSeconds, then this job's artifacts are reaped on the next tick"
    elif state == "awaiting-verification":
        step = "a verifier job checks it; or review the report and run `" + REAP_CLI + " cleanup-record` for this terminal"
    elif state in ("closing", "awaiting-final-reply", "unknown"):
        step = f"cleanup is {state}: see `{REAP_CLI} cleanup-status`; the reaper waits for it"
    else:
        step = f"review the worker, then `{REAP_CLI} cleanup-record` for this terminal (a failed/cancelled job has no verifier); the guarded cleanup then closes it"
    return {"job": job["id"], "status": job["status"], "terminal": terminal, "cleanup": state, "next": step}


def reap_terminal_handoff_tick(conn, live_ids: set, errors: list) -> int:
    """Finished jobs whose worker terminal is still live REAP_TERMINAL_OPEN_GRACE after they finished get one `job.reap_waiting_on_terminal`
    event (state and next step; repeated daily or when the cleanup state changes), so the wait is visible instead of silent."""
    sent = 0
    for job in rows(conn, "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled') AND terminal_id IS NOT NULL ORDER BY finished_at"):
        terminal = job["terminal_id"]
        if terminal not in live_ids or not job["finished_at"] or now() - job["finished_at"] < REAP_TERMINAL_OPEN_GRACE:
            continue
        state = reap_terminal_cleanup_state(conn, terminal)
        key = "reap:open:" + job["id"]
        stored = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
        try:
            last = json.loads(stored["value"]) if stored else {}
        except ValueError:
            last = {}
        if last.get("state") == state and now() - last.get("at", 0) < REAP_TERMINAL_OPEN_REPEAT:
            continue
        if sent >= 10:
            break
        log_event(conn, "job.reap_waiting_on_terminal", job["id"], "tick", reap_terminal_handoff(job, state))
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, json.dumps({"state": state, "at": now()})))
        sent += 1
    return sent


def reap_class_git_needs(item: dict) -> tuple:
    """The git proofs one item needs, from its class and its kind alone: never from the caller's word."""
    spec = REAP_CLASSES.get(item.get("class")) or {}
    if os.path.basename(item.get("path") or "") == item.get("kind") and spec.get("derivedGit") \
            and (item.get("kind") in REAP_DERIVED_KINDS or (item.get("kind") == "dist" and item.get("ownership") in REAP_SCOPED_OWNERSHIP)):
        return tuple(spec["derivedGit"])
    return tuple(spec.get("git") or ())


_REAP_BLOCKER_SCOPE = threading.local()


@contextmanager
def reap_blocker_scope(conn, index: dict | None = None):
    """Attach a precomputed blocker index to the current thread for `conn` so callers (and custom host overrides of
    `reap_job_blocker` with the original 4-argument signature) get O(1) lookups without breaking call signatures.
    `index` reuses one already built for this pass (a sweep that opens a fresh connection per job)."""
    prev = getattr(_REAP_BLOCKER_SCOPE, "current", None)
    _REAP_BLOCKER_SCOPE.current = (id(conn), reap_blocker_index(conn) if index is None else index)
    try:
        yield _REAP_BLOCKER_SCOPE.current[1]
    finally:
        _REAP_BLOCKER_SCOPE.current = prev


def reap_blocker_index(conn) -> dict:
    """Precompute non-terminal jobs and cleanup_records once per pass so reap_job_blocker runs in O(1) per job instead of
    re-scanning the full jobs table (which is O(N^2) at thousands of jobs)."""
    cleanup_status: dict[str, str] = {}
    for rec in rows(conn, "SELECT terminal_id, status FROM cleanup_records"):
        tid = rec.get("terminal_id")
        if tid:
            cleanup_status[tid] = rec.get("status") or ""
    non_terminal_by_terminal: dict[str, list[tuple[str, str]]] = {}
    awaited_by: dict[str, tuple[str, str]] = {}
    for other in rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')"):
        tid = other.get("terminal_id")
        if tid:
            non_terminal_by_terminal.setdefault(tid, []).append((other["id"], other["status"]))
        if not reap_pin_released(conn, other):
            wait = job_wait(other)
            if wait and wait.get("job") and wait["job"] not in awaited_by:
                awaited_by[wait["job"]] = (other["id"], other["status"])
    return {
        "cleanup_status": cleanup_status,
        "non_terminal_by_terminal": non_terminal_by_terminal,
        "awaited_by": awaited_by,
    }


def reap_job_blocker(conn, job: dict, live_ids: set | None, idle: dict | None = None, blocker_index: dict | None = None) -> str | None:
    """Why a job's artifacts may not be touched yet; None when the job is finished, settled and its worker is gone."""
    if blocker_index is None:
        scoped = getattr(_REAP_BLOCKER_SCOPE, "current", None)
        if scoped is not None and scoped[0] == id(conn):
            blocker_index = scoped[1]
    # An interrupted job whose work a durable continuation took over is finished work: the same windows apply, from the
    # interruption clock. Every other check below still runs for it.
    clock = reap_job_finished_clock(conn, job)
    continued = job["status"] not in REAP_TERMINAL and clock is not None
    if job["status"] not in REAP_TERMINAL and clock is None:
        return f"job-{job['status']}"
    if not clock:
        return "settling"
    terminal = job.get("terminal_id")
    if blocker_index is not None:
        rec_status = blocker_index["cleanup_status"].get(terminal) if terminal else None
        closed = rec_status == "closed"
    else:
        rec_row = row(conn, "SELECT status FROM cleanup_records WHERE terminal_id=?", (terminal,)) if terminal else None
        rec_status = rec_row["status"] if rec_row else None
        closed = rec_status == "closed"
    # A continued interrupted job ages from its chain's last finish, which is not this terminal's close: it waits the
    # ordinary settle window, never the shorter one a closed terminal earns.
    settle = REAP_SETTLE_SECONDS if continued else (REAP_CLOSED_SETTLE_SECONDS if closed else REAP_SETTLE_SECONDS)
    if now() - clock < settle:
        return "settling"
    if terminal:
        if live_ids is None:
            return "terminal-state-unknown"
        if terminal in live_ids and not reap_open_terminal_past_grace(job, idle):
            return "worker-terminal-still-open:" + reap_terminal_cleanup_state(conn, terminal)
        if rec_status in ("verified", "closing", "awaiting-final-reply", "unknown"):
            return f"cleanup-{rec_status}"
        if blocker_index is not None:
            for sib_id, sib_status in blocker_index["non_terminal_by_terminal"].get(terminal, ()):
                if sib_id != job["id"]:
                    return f"terminal-shared-with:{sib_id}({sib_status})"
        else:
            for sibling in rows(conn, "SELECT id,status FROM jobs WHERE terminal_id=? AND id!=? AND status NOT IN ('done','failed','cancelled')", (terminal, job["id"])):
                return f"terminal-shared-with:{sibling['id']}({sibling['status']})"
    if blocker_index is not None:
        waiter = blocker_index["awaited_by"].get(job["id"])
        if waiter:
            return f"awaited-by:{waiter[0]}({waiter[1]})"
    else:
        for other in rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')"):
            if not reap_pin_released(conn, other):
                wait = job_wait(other)
                if wait and wait["job"] == job["id"]:
                    return f"awaited-by:{other['id']}({other['status']})"
    return None


def reap_state(conn, job_id: str) -> dict | None:
    stored = row(conn, "SELECT value FROM meta WHERE key=?", ("reaper:" + job_id,))
    try:
        return json.loads(stored["value"]) if stored else None
    except ValueError:
        return None


def reap_state_wait(state: dict | None) -> bool:
    """True while the tick leaves a job alone: a pass that left nothing to do (until a clone still waiting for its expiry is due to
    be looked at again: `complete` alone never suppresses that), or the backoff after a pass that preserved something."""
    if not state:
        return False
    if state.get("complete"):
        if state.get("lingering") is False:
            return True
        return now() < state.get("revisitAt", state.get("at", 0) + REAP_REVISIT_SECONDS)  # a state older than `lingering` is looked at again once
    return now() - state.get("at", 0) < REAP_RETRY_SECONDS[min(max(state.get("attempts", 1), 1), len(REAP_RETRY_SECONDS)) - 1]


def reap_revisit(job: dict, clones: list) -> dict:
    """What a finished-clean state says about looking again: `lingering: False` when none of the job's clones is left, else the
    time to look: when cloneExpiryDays after the job finished make the clone removable, at the latest REAP_REVISIT_SECONDS."""
    if not any(os.path.lexists(root) for root, ids in clones if job["id"] in ids):
        return {"lingering": False}
    days, revisit = reap_policy().get("cloneExpiryDays", 3), now() + REAP_REVISIT_SECONDS
    if isinstance(days, int) and not isinstance(days, bool) and days > 0 and job.get("finished_at"):
        revisit = min(revisit, max(job["finished_at"] + days * 86400 + 60, now() + 60))
    return {"lingering": True, "revisitAt": revisit}


def reap_state_put(conn, job_id: str, state: dict) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", ("reaper:" + job_id, json.dumps(state, sort_keys=True)))


def reap_summarize(results: list[dict], ctx: dict | None = None) -> dict:
    """`ctx` is the context of the sweeps that made these results: what the items share counts once in `reclaimedBytes`."""
    shared = (ctx or {}).get("clones") or ReapReport()
    deleted = [r for r in results if r["outcome"] == "deleted"]
    kept = [r for r in results if r["outcome"] not in ("deleted", "would-delete")]
    archived = [r for r in deleted if r.get("archive") and r["archive"].get("path")]
    return {"deleted": len(deleted), "reclaimedBytes": shared.total({r["path"]: r["bytes"] for r in deleted}), "preserved": len(kept),
            "archived": len(archived), "archiveBytes": sum(r["archive"].get("bytes") or 0 for r in archived),
            "reasons": sorted({r["reason"].split(":")[0] if r["reason"] else r["outcome"] for r in kept})}


def reap_job_lock(job_id: str) -> int:
    """The per-job single-runner lock file, opened below the receipt directory without following a symlink anywhere in it
    (the same private directory the receipts use). Raises ReapRefused `receipt-unavailable:<cause>`."""
    try:
        directory = reap_receipt_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        dfd = os.open(directory, REAP_DIR_FLAGS)
    except OSError as error:
        raise ReapRefused("receipt-unavailable:" + reap_named(error))
    try:
        if os.fstat(dfd).st_uid != os.getuid():
            raise ReapRefused("receipt-unavailable:foreign-directory")
        try:
            os.mkdir("locks", 0o700, dir_fd=dfd)
        except FileExistsError:
            pass
        lfd = os.open("locks", REAP_DIR_FLAGS, dir_fd=dfd)
        try:
            return os.open(f"{job_id}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=lfd)
        finally:
            os.close(lfd)
    except OSError as error:
        raise ReapRefused("receipt-unavailable:" + reap_named(error))
    finally:
        os.close(dfd)


def reap_sweep(items: list[dict], mode: str, ctx: dict) -> tuple[list[dict], str | None]:
    """Items one after another, each with its own locks and fresh checks. Preserved protected state that differs afterwards,
    a removal that started and did not finish cleanly, or a result receipt that could not be written stops the sweep at
    once: nothing after it is attempted and the cause is reported."""
    results = []
    ctx.setdefault("clones", ReapReport(eager=mode == "delete"))
    cleanup_owner = getattr(REAP_CLEANUP_OWNER, "held", None)
    for item in items:
        if mode == "audit" and ctx.get("hardDeadline") is not None:
            left = ctx["hardDeadline"] - time.monotonic()
            if left <= 0:
                break
            ctx["sizeBudget"] = min(ctx.get("sizeBudget", 120), left)
        result = reap_item(item, mode, ctx)
        results.append(result)
        if cleanup_owner and cleanup_owner.get("stopped"):
            result["stopped"] = result.get("stopped") or cleanup_owner["stopped"]
        if result.get("stopped"):
            held = getattr(REAP_CLEANUP_OWNER, "held", None)
            if held:
                held["stopped"] = result["stopped"]
            return results, f"{result['stopped']} ({os.path.basename(str(result.get('path')))})"
    return results, None


def reap_job(conn, job: dict, dry_run: bool, actor: str, clones: list | None = None, pressure: bool = False) -> dict:
    if dry_run:
        return reap_job_owned(conn, job, dry_run, actor, clones, pressure)
    with reap_cleanup_owner("job:" + job["id"]):
        return reap_job_owned(conn, job, dry_run, actor, clones, pressure)


def reap_job_owned(conn, job: dict, dry_run: bool, actor: str, clones: list | None = None, pressure: bool = False,
                   outputs_only: bool = False) -> dict:
    """Reap one finished job's artifacts through reap_item and record the outcome in the job's event log. `pressure` reaps only the
    derived build output of an idle unfinished job and records no reap state: its real reap still runs once it finishes."""
    clones = clones if clones is not None else reap_clone_roots()
    items, notes = reap_job_items(job, clones)
    if outputs_only:
        items = [targeted for i in items if (targeted := reap_output_item(job["id"], i["path"])) is not None]
    items = reap_output_order(items)
    if pressure:
        items = [i for i in items if reap_pressure_item(i)]
    out = {"job": job["id"], "status": job["status"], "dryRun": dry_run, "items": [], "notes": notes, "attempted": bool(items)}
    if not items:
        return {**out, "deleted": 0, "reclaimedBytes": 0, "preserved": 0, "dfDeltaBytes": 0, "reasons": []}
    fd = None
    if not dry_run:  # a dry run writes nothing, not even a lock file
        try:
            fd = reap_job_lock(job["id"])
        except ReapRefused as refusal:
            raise HostError(f"reap of {job['id']} refused before anything was touched: {refusal}", "the reaper's private state directory must be a real directory of this user")
    try:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return {**out, "deleted": 0, "reclaimedBytes": 0, "preserved": len(items), "dfDeltaBytes": 0, "reasons": ["reap-already-running"]}
        ctx = {"run": uuid.uuid4().hex[:12]}
        before = reap_free_bytes()
        REAP_PRESSURE.on = pressure and disk_level(reap_policy(), disk_state()) != "ok"
        try:
            results, stopped = reap_sweep(items, "dry-run" if dry_run else "delete", ctx)
        finally:
            REAP_PRESSURE.on = False
        after = reap_free_bytes()
    finally:
        if fd is not None:
            os.close(fd)
    summary = reap_summarize(results, ctx)
    delta = (after - before) if before is not None and after is not None else None
    out.update(summary, items=results, dfDeltaBytes=delta, dfFreeBefore=before, dfFreeAfter=after, run=ctx["run"])
    if stopped:
        out["stopped"] = stopped
    if (pressure or outputs_only) and not dry_run:
        if summary["deleted"]:
            log_event(conn, "job.reaped_under_pressure", job["id"], actor, {"reclaimedBytes": summary["reclaimedBytes"], "dfDeltaBytes": delta,
                                                                          "deleted": summary["deleted"], "preserved": summary["preserved"], "run": ctx["run"]})
        return out
    if not dry_run:
        signature = sorted((r["path"], r["reason"]) for r in results if r["outcome"] not in ("deleted",))
        previous = reap_state(conn, job["id"]) or {}
        attempts = (previous.get("attempts") or 0) + 1
        complete = all(r["outcome"] == "deleted" for r in results) and len(results) == len(items) and not notes and not stopped
        reap_state_put(conn, job["id"], {"at": now(), "attempts": attempts, "complete": complete, "signature": hashlib.sha256(json.dumps(signature).encode()).hexdigest()[:16],
                                         "reclaimedBytes": (previous.get("reclaimedBytes") or 0) + summary["reclaimedBytes"],
                                         **(reap_revisit(job, clones) if complete else {})})
        brief = [{"path": r["path"], "class": r["class"], "bytes": r["bytes"], "outcome": r["outcome"], "reason": r["reason"],
                  **({"archive": r["archive"].get("path")} if r.get("archive") and r["archive"].get("path") else {})} for r in results][:40]
        kept = [r for r in results if r["outcome"] != "deleted"]
        if kept or notes:
            reap_note(conn, job["id"], {"state": "blocked", "at": iso(), "preserved": len(kept), "reasons": summary["reasons"],
                                         "words": f"{len(kept)} folder(s) kept: " + ", ".join(summary["reasons"]) + (f"; {'; '.join(notes)}" if notes else ""),
                                         "signature": hashlib.sha256(json.dumps(sorted((r["path"], r["reason"]) for r in kept)).encode()).hexdigest()[:16]})
        else:
            reap_note(conn, job["id"], {"state": "reaped", "at": iso(), "reclaimedBytes": summary["reclaimedBytes"], "signature": "reaped"})
        if stopped:
            log_event(conn, "job.reap_stopped", job["id"], actor, {"reason": stopped, "run": ctx["run"], "attempted": len(results), "items": brief})
        if summary["deleted"]:
            log_event(conn, "job.reaped", job["id"], actor, {"reclaimedBytes": summary["reclaimedBytes"], "dfDeltaBytes": delta, "deleted": summary["deleted"],
                                                             "preserved": summary["preserved"], "run": ctx["run"], "items": brief})
        elif previous.get("signature") != reap_state(conn, job["id"])["signature"]:
            log_event(conn, "job.reap_blocked", job["id"], actor, {"preserved": summary["preserved"], "reasons": summary["reasons"], "run": ctx["run"], "items": brief})
    return out


def reap_one(conn, job: dict, live_ids: set | None, clones: list, errors: list, live_idle: dict | None = None) -> dict | None:
    """One finished job through the guarded reaper if it is due; the outcome, or None when it is not due or nothing ran."""
    state = reap_state(conn, job["id"])
    if reap_state_wait(state):
        return None
    outputs_only = bool(reap_job_blocker(conn, job, live_ids, live_idle))
    if outputs_only and (reap_output_terminal_blocker(conn, job, live_ids, live_idle) or not any(
            reap_output_registry_present(i["path"]) for i in reap_job_items(job, clones)[0])):
        return None
    try:
        if outputs_only:
            outcome = reap_job_owned(conn, job, False, "tick", clones, outputs_only=True)
        else:
            outcome = reap_job(conn, job, False, "tick", clones)
    except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
        errors.append({"reap": job["id"], "error": str(error)})
        held = getattr(REAP_CLEANUP_OWNER, "held", None)
        if held:
            held["stopped"] = held.get("stopped") or "job-error:" + reap_named(error)
        reap_state_put(conn, job["id"], {**(state or {}), "at": now(), "attempts": ((state or {}).get("attempts") or 0) + 1,
                                        "complete": False, "lastError": str(error)})
        return None
    if outcome.get("stopped"):
        errors.append({"reap": job["id"], "error": "sweep stopped: " + str(outcome["stopped"])})
    if not outcome["attempted"]:
        if not outcome["notes"]:  # nothing found and nothing unreadable: there is nothing left to look for
            reap_state_put(conn, job["id"], {"at": now(), "attempts": 0, "complete": True, "reclaimedBytes": 0, **reap_revisit(job, clones)})
        else:  # notes-only discovery failures must back off, not grow an owner journal every tick
            reap_state_put(conn, job["id"], {**(state or {}), "at": now(), "attempts": ((state or {}).get("attempts") or 0) + 1,
                                            "complete": False, "lastError": "; ".join(outcome["notes"])[:400]})
        return None
    return outcome


def reap_closed_job(conn, policy: dict, job_id: str | None, actions: list, errors: list) -> None:
    """The job-close hook: the moment the guarded cleanup has closed a finished job's worker, that job (only) goes through the
    same guarded reaper the tick uses. A blocked check is recorded on the job row by reap_job; nothing is forced."""
    if not job_id or not policy.get("autoReap", False):
        return
    job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job or job["status"] not in REAP_TERMINAL:
        return
    try:
        reap_home()
    except HostError:
        return  # state moved without a reaper home (tests, a second instance): reaping is off, silently
    try:
        live_ids, live_idle = reap_live_snapshot()
        outcome = reap_one(conn, job, live_ids, reap_clone_roots(), errors, live_idle)
    except (HostError, OSError, sqlite3.Error) as error:
        errors.append({"reap": job_id, "error": str(error)})
        return
    if outcome and outcome["deleted"]:
        actions.append({"did": "reaped", "job": job_id, "items": outcome["deleted"], "bytes": outcome["reclaimedBytes"], "dfDeltaBytes": outcome["dfDeltaBytes"], "at": "close"})


# ---- evidence expiry: bulky files of long-finished jobs -----------------------------------------------------------------
# A finished job's screenshots, recordings, traces and logs in <cache root>/J-NNNN expire `evidenceExpiryDays`
# after the job finished. Reports, handoffs and JSON stay (only the suffixes below are candidates). A folder holding any
# retention marker (`.ut-retention-*`, the disposable one included: the reaper owns those), a `.git` entry, a Git
# directory layout, a protected name or the name `protected-archive` is skipped whole, at any depth; a marker in the job
# folder itself keeps the whole job. Symlinks are never followed, devices never crossed, hard-linked files are kept.
# Each file's name, bytes and sha256 go durably to <job>/evidence-expired.jsonl before it is unlinked.
EVIDENCE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic", ".tif", ".tiff", ".bmp",
                     ".mp4", ".mov", ".webm", ".m4v", ".har", ".trace", ".log")
EVIDENCE_KEEP_DIRS = ("protected-archive",)
# Build outputs and environments are not evidence: never walked (the reaper owns marked ones).
EVIDENCE_SKIP_DIRS = REAP_REGENERABLE + (".venv", "venv", "site-packages")
EVIDENCE_SKIP_MARKERS = ("cachedir.tag", "pyvenv.cfg")   # a folder tagged as a tool cache or a Python environment
EVIDENCE_MANIFEST = "evidence-expired.jsonl"
EVIDENCE_SCAN_ENTRIES = 100000      # entries one job folder's walk may list before it reports itself incomplete
EVIDENCE_MAX_DEPTH = 16
EVIDENCE_BATCH = 200                # files planned (manifest flushed once) before their unlinks
EVIDENCE_JOB_SECONDS = 60           # wall-clock budget of one job's pass; the rest waits for the next pass
EVIDENCE_TICK_JOBS = 3              # jobs one tick may expire files for
EVIDENCE_TICK_SCANS = 12            # job folders one tick may walk
EVIDENCE_RECHECK_SECONDS = 7 * 86400
EVIDENCE_RETRY_SECONDS = 3600


def evidence_expiry_days(policy: dict) -> int:
    value = policy.get("evidenceExpiryDays", 14)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def evidence_name(name: str) -> bool:
    return reap_fold(name).endswith(EVIDENCE_SUFFIXES) and not reap_fold(name).startswith(REAP_MARKER_PREFIX)


def evidence_walk(root: str, cutoff: float, deadline: float, marked: bool = False,
                  marked_cutoff: float | None = None) -> tuple[list[dict], list[str]]:
    """Expirable files below one job folder, from names and lstat only (no file is opened). Returns (files, kept) where
    kept names each folder skipped whole and why. Raises ReapRefused on a changed identity, an exhausted budget or an
    unreadable folder: an incomplete walk expires nothing."""
    top = os.lstat(root)
    if not stat.S_ISDIR(top.st_mode):
        raise ReapRefused("evidence-root-not-a-directory")
    files, kept, listed, uid = [], [], 0, os.getuid()
    def walk(fd, rel, level, active_cutoff):
        nonlocal listed
        with os.scandir(fd) as entries:
            names = sorted(entry.name for entry in entries)
        listed += len(names)
        if listed > EVIDENCE_SCAN_ENTRIES or time.monotonic() > deadline:
            raise ReapRefused("evidence-scan-incomplete")
        folded = {reap_fold(n) for n in names}
        if any(f.startswith(REAP_MARKER_PREFIX) for f in folded):
            # Only the separately verified, report-backed five-day rule can pass an evidence marker.
            current = os.path.join(root, rel)
            if not marked or reap_cache_retention(current) != "evidence":
                kept.append(f"{rel or '.'}:retention-marker")
                return
            # The job root's own marker marks the job; its loose files are not a marked folder and keep the
            # job-age window. A marked child folder takes the separate marked cutoff.
            if rel:
                active_cutoff = marked_cutoff if marked_cutoff is not None else cutoff
        if any(reap_is_git(n) or reap_protected(n) for n in names) or ("objects" in folded and folded & {"head", "refs", "packed-refs", "reftable"}):
            kept.append(f"{rel or '.'}:git-or-protected")
            return
        if folded & set(EVIDENCE_SKIP_MARKERS):
            kept.append(f"{rel or '.'}:tool-cache")
            return
        if not rel and "fixtures" in folded:
            kept.append("fixtures:fixture-namespace")  # the fixture lifecycle owns that folder, never evidence expiry
            names = [n for n in names if reap_fold(n) != "fixtures"]
        for name in names:
            sub = f"{rel}/{name}" if rel else name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != top.st_dev:
                    kept.append(f"{sub}:mountpoint")
                elif reap_fold(name) in EVIDENCE_KEEP_DIRS or marked_evidence_keep(name):
                    kept.append(f"{sub}:kept-folder")
                elif reap_fold(name) in EVIDENCE_SKIP_DIRS:
                    kept.append(f"{sub}:build-output")
                elif level + 1 > EVIDENCE_MAX_DEPTH:
                    kept.append(f"{sub}:too-deep")
                else:
                    child = os.open(name, REAP_DIR_FLAGS, dir_fd=fd)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                            raise ReapRefused("walk-identity-changed")
                        walk(child, sub, level + 1, active_cutoff)
                    finally:
                        os.close(child)
            elif (stat.S_ISREG(info.st_mode) and evidence_name(name) and not marked_evidence_keep(name) and info.st_uid == uid and info.st_nlink == 1
                  and info.st_mtime <= active_cutoff):
                files.append({"rel": sub, "dev": info.st_dev, "ino": info.st_ino, "bytes": info.st_size, "mtimeNs": info.st_mtime_ns})
    fd = os.open(root, REAP_ROOT_FLAGS)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (top.st_dev, top.st_ino):
            raise ReapRefused("walk-identity-changed")
        walk(fd, "", 0, cutoff)
    except OSError as error:
        raise ReapRefused("evidence-scan-unreadable:" + reap_named(error))
    finally:
        os.close(fd)
    return files, kept


def evidence_same(info, entry: dict) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
            and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) == (entry["dev"], entry["ino"], entry["bytes"], entry["mtimeNs"]))


def evidence_parent(root_fd: int, rel: str, marked: bool | None = None) -> int:
    """Open each ancestor with O_NOFOLLOW and recheck retention/protected names when expiring files."""
    fd = os.dup(root_fd)
    try:
        for part in (*Path(rel).parts[:-1], None):
            if marked is not None:
                names = os.listdir(fd)
                markers = [n for n in names if reap_fold(n).startswith(REAP_MARKER_PREFIX)]
                if markers:
                    if not marked or markers != [REAP_MARKER_PREFIX + "evidence"]:
                        raise ReapRefused("evidence-retention-changed")
                    mi = os.stat(markers[0], dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(mi.st_mode) or mi.st_uid != os.getuid() or mi.st_nlink != 1:
                        raise ReapRefused("evidence-marker-changed")
                if any(reap_protected(n) or reap_is_git(n) for n in names):
                    raise ReapRefused("evidence-protected-name-appeared")
            if part is not None:
                child = os.open(part, REAP_DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def evidence_stop(job_id: str, out: dict) -> None:
    held = getattr(REAP_CLEANUP_OWNER, "held", None)
    if held:
        lost = out.get("stopped") == "result-receipt-unavailable"  # named as such, so the dead-owner review leaves it to a person
        held["stopped"] = held.get("stopped") or ("result-receipt-unavailable" if lost else f"evidence-interrupted:{job_id}:after-{out['expired']}-files")


def evidence_expire_job(conn, job: dict, days: int, dry_run: bool, actor: str) -> dict:
    """A real run holds the single cleanup owner (reap_cleanup_owner), like every other deleting sweep; a dry run takes no lock."""
    if dry_run:
        return evidence_expire_job_owned(conn, job, days, dry_run, actor)
    with reap_cleanup_owner("evidence:" + job["id"]):
        return evidence_expire_job_owned(conn, job, days, dry_run, actor)


def marked_evidence_expire_job(conn, job: dict, dry_run: bool) -> dict:
    """Existing guarded folder path, limited to expired marked job-cache children. Keeps the job root and records."""
    items = [i for i in reap_job_items(job, [])[0] if reap_marked_evidence_item(i)]
    out = {"days": marked_evidence_expiry_days(reap_policy()), "items": [], "dfDeltaBytes": 0}
    if not items:
        return {**out, **reap_summarize([])}
    with ExitStack() as stack:
        if not dry_run:
            stack.enter_context(reap_cleanup_owner("marked-evidence:" + job["id"]))
            fd = reap_job_lock(job["id"])
            stack.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ReapRefused("reap-already-running")
        before = reap_free_bytes()
        ctx = {"run": uuid.uuid4().hex[:12]}
        results, stopped = reap_sweep(items, "dry-run" if dry_run else "delete", ctx)
        after = reap_free_bytes()
    return {**out, **reap_summarize(results, ctx), "items": results, "stopped": stopped,
            "dfDeltaBytes": after - before if after is not None and before is not None else None}


def evidence_expire_job_owned(conn, job: dict, days: int, dry_run: bool, actor: str) -> dict:
    """Expire one finished job's bulky evidence. The job must be finished `days` ago and pass reap_job_blocker (the
    caller checks) and reap_authority (checked here and again before every batch); no process may hold a cwd,
    handle or command line inside the job folder. Dry-run lists and writes nothing."""
    cutoff = now() - days * 86400
    out = {"job": job["id"], "dryRun": dry_run, "days": days, "files": 0, "bytes": 0, "expired": 0, "expiredBytes": 0,
           "kept": [], "changed": [], "reason": None}
    if job.get("status") not in REAP_TERMINAL:
        clock = reap_job_finished_clock(conn, job)
        if clock is None:
            return {**out, "reason": "job-not-terminal"}
    else:
        clock = job.get("finished_at")
    if not clock or (clock > cutoff and not marked_evidence_job(job["id"])):
        return {**out, "reason": f"finished-less-than-{days}-days-ago"}
    cache_root = reap_canon(reap_cache_root())
    reap_vet_root(cache_root)
    root = reap_canon(Path(cache_root) / job["id"])
    if os.path.dirname(root) != cache_root or os.path.basename(root) != job["id"]:
        raise ReapRefused("outside-allowed-roots")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return {**out, "reason": "no-job-folder"}
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return {**out, "reason": "job-folder-not-a-real-directory"}
    item = {"class": "job-cache-subdir", "owner": job["id"], "jobs": [job["id"]], "root": root, "path": root}
    evidence_root = globals().get("_FIXTURE_EVIDENCE_ROOT")
    previous_root = getattr(evidence_root, "path", None) if evidence_root is not None else None
    if evidence_root is not None:
        evidence_root.path = root
    try:
        return evidence_expire_job_rooted(conn, job, days, dry_run, out, cutoff, clock, root, info, item, actor)
    finally:
        if evidence_root is not None:
            evidence_root.path = previous_root


def evidence_expire_job_rooted(conn, job: dict, days: int, dry_run: bool, out: dict, cutoff: float, clock: float, root: str,
                               info, item: dict, actor: str) -> dict:
    allowed_by = reap_marker_state(root)
    above = reap_marker_above(root)
    if above:
        return {**out, "reason": reap_hold_label(above[0]), "retentionFrom": above[1]}
    authority = reap_authority(item)
    out["markedEvidence"] = marked_evidence_expire_job(conn, job, dry_run)
    if out["markedEvidence"].get("stopped"):
        return {**out, "stopped": out["markedEvidence"]["stopped"]}
    deadline = time.monotonic() + EVIDENCE_JOB_SECONDS
    try:
        marked = marked_evidence_job(job["id"])
        # Unmarked files follow the documented window measured from when the JOB finished: a job that
        # finished less than `days` ago expires none of them, whatever their own file dates, even when the separate
        # five-day rule is already expiring its marked folders.
        unmarked_cutoff = cutoff if days and clock <= cutoff else float("-inf")
        files, kept = evidence_walk(root, unmarked_cutoff, deadline, marked=marked,
                                   marked_cutoff=now() - marked_evidence_expiry_days(reap_policy()) * 86400) if days or marked else ([], [])
    except ReapRefused as refusal:
        if str(refusal) != "evidence-scan-incomplete":
            raise
        return {**out, "reason": "scan-incomplete"}  # too large or too slow to list: nothing expires, the tick retries daily
    out.update(files=len(files), bytes=sum(f["bytes"] for f in files), kept=kept[:20])
    if dry_run or not files:
        return out
    lock = reap_job_lock(job["id"])  # the same per-job lock as reap_job: never beside a reap of this job
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {**out, "reason": "reap-already-running"}
        run = uuid.uuid4().hex[:12]
        out["run"] = run
        reap_holders(root, root)
        reap_receipt({"phase": "evidence-plan", "run": run, "owner": job["id"], "path": root, "files": len(files), "bytes": out["bytes"], "days": days})
        try:
            root_fd = os.open(root, REAP_ROOT_FLAGS)
        except BaseException:
            evidence_stop(job["id"], out)
            raise
        try:
            if (os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino) != (info.st_dev, info.st_ino):
                raise ReapRefused("identity-changed")
            manifest = os.open(EVIDENCE_MANIFEST, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=root_fd)
            try:
                mi = os.fstat(manifest)
                if not stat.S_ISREG(mi.st_mode) or mi.st_uid != os.getuid() or mi.st_nlink != 1:
                    raise ReapRefused("manifest-not-a-private-file")
                for start in range(0, len(files), EVIDENCE_BATCH):
                    if time.monotonic() > deadline:
                        out["stopped"] = "job-budget"
                        break
                    if reap_authority(item) != authority:
                        out["stopped"] = "authority-changed"
                        break
                    if reap_marker_state(root) != allowed_by:
                        out["stopped"] = "retention-changed"
                        break
                    if marked and not marked_evidence_job(job["id"]):
                        raise ReapRefused("marked-evidence-report-or-age-changed")
                    planned = []
                    for entry in files[start:start + EVIDENCE_BATCH]:
                        try:
                            pfd = evidence_parent(root_fd, entry["rel"], marked=marked)
                        except FileNotFoundError:
                            out["changed"].append(entry["rel"])
                            continue
                        try:
                            name = Path(entry["rel"]).name
                            ffd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=pfd)
                            try:
                                if not evidence_same(os.fstat(ffd), entry):
                                    out["changed"].append(entry["rel"])
                                    continue
                                digest = hashlib.sha256()
                                while chunk := os.read(ffd, 1 << 20):
                                    digest.update(chunk)
                            finally:
                                os.close(ffd)
                        except FileNotFoundError:
                            out["changed"].append(entry["rel"])
                            continue
                        finally:
                            os.close(pfd)
                        line = json.dumps({"v": 1, "at": iso(), "run": run, "name": entry["rel"], "bytes": entry["bytes"],
                                           "sha256": digest.hexdigest(), "mtime": iso(entry["mtimeNs"] / 1e9)}, sort_keys=True) + "\n"
                        if os.write(manifest, line.encode()) != len(line.encode()):
                            raise ReapRefused("manifest-short-write")
                        planned.append(entry)
                    reap_durable(manifest)  # every name and hash is on disk before any of its files goes
                    # again: hashing the batch took time (evidence_parent reads the markers from the root down)
                    if reap_marker_state(root) != allowed_by or (marked and not marked_evidence_job(job["id"])):
                        out["stopped"] = "retention-changed"
                        break
                    for entry in planned:
                        if reap_marker_state(root) != allowed_by:
                            out["stopped"] = "retention-changed"
                            break
                        try:
                            pfd = evidence_parent(root_fd, entry["rel"], marked=marked)
                        except FileNotFoundError:
                            out["changed"].append(entry["rel"])
                            continue
                        try:
                            name = Path(entry["rel"]).name
                            if not evidence_same(os.stat(name, dir_fd=pfd, follow_symlinks=False), entry):
                                out["changed"].append(entry["rel"])
                                continue
                            os.unlink(name, dir_fd=pfd)
                        except FileNotFoundError:
                            out["changed"].append(entry["rel"])
                            continue
                        finally:
                            os.close(pfd)
                        out["expired"] += 1
                        out["expiredBytes"] += entry["bytes"]
                    if out.get("stopped"):
                        break
                if out["expired"]:
                    reap_durable(root_fd)
            finally:
                os.close(manifest)
        except BaseException:
            evidence_stop(job["id"], out)  # a pass that failed after its plan is a stopped handoff, as in reap_sweep
            raise
        finally:
            os.close(root_fd)
            try:
                reap_receipt({"phase": "evidence-result", "run": run, "owner": job["id"], "path": root, "expired": out["expired"],
                              "bytes": out["expiredBytes"], "changed": out["changed"][:20], "stopped": out.get("stopped")})
            except ReapRefused:
                out["stopped"] = "result-receipt-unavailable"
                evidence_stop(job["id"], out)
    finally:
        os.close(lock)
    out["changed"] = out["changed"][:20]
    if out["expired"]:
        log_event(conn, "job.evidence_expired", job["id"], actor, {"files": out["expired"], "bytes": out["expiredBytes"], "days": days, "run": run,
                                                                    "manifest": EVIDENCE_MANIFEST, "stopped": out.get("stopped")})
    return out


def evidence_expiry_tick(conn, policy: dict, live: list, actions: list, errors: list) -> None:
    """Rides on autoReap: finished jobs older than evidenceExpiryDays whose worker is gone, oldest first, a few per tick.
    A job folder is walked again at most weekly once it came out complete, hourly while it did not."""
    days = evidence_expiry_days(policy)
    enabled = [d for d in (days, marked_evidence_expiry_days(policy)) if d]
    if not policy.get("autoReap", False) or not enabled:
        return
    scan_days = min(enabled)
    try:
        reap_home()
    except HostError:
        return  # state moved without a reaper home (tests, a second instance): reaping is off, silently
    live_ids, live_idle, due = {s["id"] for s in live}, reap_idle_map(live), []
    with reap_blocker_scope(conn):
        for job in rows(conn, "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled') AND finished_at IS NOT NULL AND finished_at<=? ORDER BY finished_at",
                        (now() - scan_days * 86400,)):
            if len(due) >= EVIDENCE_TICK_SCANS:
                break
            key = "evidence-expiry:" + job["id"]
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
            try:
                saved = json.loads(stored["value"]) if stored else {}
                next_at = float(saved.get("next", 0)) if saved.get("expiryRule") == [days, marked_evidence_expiry_days(policy)] else 0.0
            except (ValueError, AttributeError, TypeError):
                next_at = 0.0
            if now() < next_at or reap_job_blocker(conn, job, live_ids, live_idle):
                continue
            if not os.path.isdir(reap_cache_root() / job["id"]):  # nothing to expire: no lease, no journal line
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                             (key, json.dumps({"at": now(), "next": now() + EVIDENCE_RECHECK_SECONDS, "expired": 0, "reason": "no-job-folder",
                                              "expiryRule": [days, marked_evidence_expiry_days(policy)]}, sort_keys=True)))
                continue
            due.append(job)
    if not due:
        return
    try:
        with reap_cleanup_owner("evidence-tick"):
            evidence_expiry_owned(conn, days, due, actions, errors)
    except (ReapRefused, HostError, OSError, ValueError, sqlite3.Error) as error:
        errors.append({"evidence-expiry": "cleanup-owner", "error": str(error)})


def evidence_expiry_owned(conn, days: int, due: list, actions: list, errors: list) -> None:
    started, worked = time.monotonic(), 0
    for job in due:
        if worked >= EVIDENCE_TICK_JOBS or time.monotonic() - started > REAP_TICK_SECONDS:
            break
        key = "evidence-expiry:" + job["id"]
        wait = EVIDENCE_RETRY_SECONDS
        try:
            out = evidence_expire_job(conn, job, days, False, "tick")
            if out.get("reason") == "scan-incomplete":
                wait = 86400
            elif not out.get("stopped") and not out.get("changed") and out.get("reason") != "reap-already-running":
                # Marked evidence gets an hourly retry, including while it ages through its separate five-day window.
                wait = EVIDENCE_RETRY_SECONDS if any("retention-marker" in k for k in out.get("kept", [])) else EVIDENCE_RECHECK_SECONDS
        except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
            errors.append({"evidence-expiry": job["id"], "error": str(error)})
            out = None
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                     (key, json.dumps({"at": now(), "next": now() + wait, "expired": out["expired"] if out else 0,
                                       "reason": out.get("reason") if out else "error",
                                       "expiryRule": [days, marked_evidence_expiry_days(reap_policy())]}, sort_keys=True)))
        marked = (out or {}).get("markedEvidence") or {}
        if out and (out["expired"] or marked.get("deleted")):
            worked += 1
            actions.append({"did": "expired-evidence", "job": job["id"], "files": out["expired"], "bytes": out["expiredBytes"],
                            "markedDirectories": marked.get("deleted", 0), "markedBytes": marked.get("reclaimedBytes", 0),
                            "markedDfDeltaBytes": marked.get("dfDeltaBytes", 0)})
        held = getattr(REAP_CLEANUP_OWNER, "held", None)
        if held and held.get("stopped"):
            return  # no next job until this handoff is acknowledged (reap-owner-status, reap-acknowledge)


def reap_note(conn, job_id: str, note: dict | None) -> None:
    """The reaper's last word on a job lives on the job row (meta.reap), so the host's job view can show why a clone stayed."""
    job = row(conn, "SELECT meta FROM jobs WHERE id=?", (job_id,))
    meta = job_meta(job)
    if note is None and "reap" not in meta:
        return
    if note is None:
        meta.pop("reap")
    elif meta.get("reap", {}).get("signature") == note.get("signature") and meta["reap"].get("state") == note.get("state"):
        return
    else:
        meta["reap"] = note
    conn.execute("UPDATE jobs SET meta=? WHERE id=?", (json.dumps(meta, sort_keys=True) if meta else None, job_id))


def scope_release_tick(conn, actions: list) -> None:
    """The inherited scope of a finished source is released automatically once the last job of its accepted chain is done, failed
    or cancelled (no live heir): the record carries the evidence "successor terminal". A live heir keeps the scope, as does any
    live job that declares a path (the reaper still refuses those); a manual scope-release stays for edge cases and for `keep`."""
    successors = {}
    for record in rows(conn, "SELECT value FROM meta WHERE key LIKE 'cleanup:successor:%'"):
        try:
            proof = json.loads(record["value"])
        except ValueError:
            continue
        if proof.get("job") and proof.get("successor"):
            successors[proof["job"]] = proof["successor"]
    for source, first in sorted(successors.items()):
        job = row(conn, "SELECT status FROM jobs WHERE id=?", (source,))
        if not job or job["status"] not in REAP_TERMINAL or row(conn, "SELECT 1 FROM meta WHERE key=?", ("cleanup:released:" + source,)):
            continue
        chain, seen, last, live = first, {source}, None, False
        while chain and chain not in seen:
            seen.add(chain)
            heir = row(conn, "SELECT id,status FROM jobs WHERE id=?", (chain,))
            if heir and heir["status"] not in REAP_TERMINAL:
                live = True
                break
            last = heir["id"] if heir else last
            chain = successors.get(chain)
        if live or not last:
            continue
        evidence = f"successor terminal: {last} is {row(conn, 'SELECT status FROM jobs WHERE id=?', (last,))['status']}"
        with txn(conn):
            conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", ("cleanup:released:" + source,
                         json.dumps({"by": "tick", "evidence": evidence, "at": now(), "keep": [], "automatic": True}, sort_keys=True)))
            log_event(conn, "cleanup.scope_released", source, "tick", {"by": last, "evidence": evidence, "automatic": True})
        actions.append({"did": "released-scope", "job": source, "evidence": evidence})


def reap_tick(conn, policy: dict, live: list, actions: list, errors: list) -> None:
    if not policy.get("autoReap", False):
        return
    try:
        reap_home()
    except HostError:
        return
    try:
        scope_release_tick(conn, actions)
    except (HostError, OSError, ValueError, sqlite3.Error) as error:
        errors.append({"scope-release": str(error)})
    try:
        reap_agent_scratch_tick(conn, actions, errors)
    except (ReapRefused, HostError, OSError, ValueError, sqlite3.Error) as error:
        errors.append({"reap": "agent-scratch", "error": str(error)})
    try:
        reap_archive_clean_partials()  # every tick, whatever job is due: a crashed archive's staging folder older than a day
    except (OSError, ValueError) as error:
        errors.append({"reap": "archive-partials", "error": str(error)})
    try:
        live_ids, live_idle = {s["id"] for s in live}, reap_idle_map(live)
        try:
            reap_terminal_handoff_tick(conn, live_ids, errors)
        except (HostError, OSError, ValueError, sqlite3.Error) as error:
            errors.append({"reap": "terminal-handoff", "error": str(error)})
        due = []
        with reap_blocker_scope(conn):
            for job in rows(conn, "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled','interrupted') ORDER BY finished_at"):
                if reap_state_wait(reap_state(conn, job["id"])):
                    continue
                if not reap_job_blocker(conn, job, live_ids, live_idle) or not reap_output_terminal_blocker(conn, job, live_ids, live_idle):
                    due.append(job)
        if not due:
            idle = rows(conn, "SELECT * FROM jobs WHERE status IN ('parked','blocked','interrupted')")
            if not idle or (disk_level(policy, disk_state()) == "ok" and not any(reap_idle_expired(j, policy) for j in idle)):
                return  # truly idle ticks create no journal and need no handoff
        try:
            clones = reap_clone_roots()  # discovery failure must not take a lease or grow the owner journal
        except (HostError, OSError, ValueError, sqlite3.Error) as error:
            errors.append({"reap": str(error)})  # preserve the existing discovery-error contract
            return
        with reap_cleanup_owner("tick"):
            reap_tick_owned(conn, policy, live, actions, errors, due, clones)
    except (ReapRefused, HostError, OSError, ValueError, sqlite3.Error) as error:
        errors.append({"reap": "cleanup-owner", "error": str(error)})


REAP_PRESSURE_RECHECK_SECONDS = 1800


def reap_pressure_pass(conn, policy: dict, live_ids: set, started: float, actions: list, errors: list, clones: list) -> None:
    """Derived output under disk pressure or after parkedReapHours of quiet, within the tick's time budget.
    Jobs oldest first; each job is looked at again at most every half hour. Clone, cache and evidence remain untouched."""
    pressure = disk_level(policy, disk_state()) != "ok"
    for job in rows(conn, "SELECT * FROM jobs WHERE status IN (%s) ORDER BY created_at" % ",".join("?" * len(REAP_PRESSURE_IDLE)), REAP_PRESSURE_IDLE):
        if not pressure and not reap_idle_expired(job, policy):
            continue
        if time.monotonic() - started > REAP_TICK_SECONDS:
            return
        key = "reap:pressure:" + job["id"]
        last = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
        if last and now() - float(last["value"]) < REAP_PRESSURE_RECHECK_SECONDS:
            continue
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(now())))
        try:
            outcome = reap_job_owned(conn, job, False, "tick", clones, pressure=True)
        except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
            errors.append({"reapPressure": job["id"], "error": str(error)})
            continue
        if outcome.get("deleted"):
            actions.append({"did": "reaped-under-pressure", "job": job["id"], "items": outcome["deleted"], "bytes": outcome["reclaimedBytes"],
                            "dfDeltaBytes": outcome["dfDeltaBytes"]})
        if outcome.get("stopped"):
            held = getattr(REAP_CLEANUP_OWNER, "held", None)
            if held:
                held["stopped"] = outcome["stopped"]
            return
    if pressure:
        reap_pinned_pressure_pass(conn, live_ids, started, actions, errors, clones)


def reap_pinned_pressure_pass(conn, live_ids: set, started: float, actions: list, errors: list, clones: list) -> None:
    """Under pressure, a FINISHED job whose only hold is a parked or interrupted job's pin gives up its pure derived output (a Cargo
    target folder, node_modules ...): the pinner rebuilds it. Anything else of the job, and every job another kind of job pins, stays."""
    with reap_blocker_scope(conn):
        for job in rows(conn, "SELECT * FROM jobs WHERE status IN (%s) ORDER BY created_at" % ",".join("?" * len(REAP_TERMINAL)), tuple(REAP_TERMINAL)):
            if time.monotonic() - started > REAP_TICK_SECONDS:
                return
            held = REAP_PIN_HOLDER.match(reap_job_blocker(conn, job, live_ids) or "")
            if not held or held.group(2) not in ("parked", "interrupted"):
                continue
            key = "reap:pressure:" + job["id"]
            last = row(conn, "SELECT value FROM meta WHERE key=?", (key,))
            if last and now() - float(last["value"]) < REAP_PRESSURE_RECHECK_SECONDS:
                continue
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(now())))
            REAP_PIN_ITEM.named = held.group(1)   # the pinner the blocker names: the per-item authority asks it too, wait record or not
            try:
                outcome = reap_job_owned(conn, job, False, "tick", clones, pressure=True)
            except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
                errors.append({"reapPressure": job["id"], "error": str(error)})
                continue
            finally:
                REAP_PIN_ITEM.named = None
            if outcome.get("deleted"):
                actions.append({"did": "reaped-pinned-under-pressure", "job": job["id"], "items": outcome["deleted"], "bytes": outcome["reclaimedBytes"],
                                "dfDeltaBytes": outcome["dfDeltaBytes"]})
            if outcome.get("stopped"):
                owner = getattr(REAP_CLEANUP_OWNER, "held", None)
                if owner:
                    owner["stopped"] = outcome["stopped"]
                return


def reap_tick_owned(conn, policy: dict, live: list, actions: list, errors: list, due: list, clones: list) -> None:
    """Job-close hook: reap the artifacts of jobs that are finished, settled and whose worker is gone."""
    if not policy.get("autoReap", False):
        return
    try:
        reap_home()
    except HostError:
        return  # state moved without a reaper home (tests, a second instance): reaping is off, silently
    live_ids, started, attempted, reaped = {s["id"] for s in live}, time.monotonic(), 0, False
    live_idle = reap_idle_map(live)
    cleanup_owner = getattr(REAP_CLEANUP_OWNER, "held", None)
    budget = REAP_TICK_JOBS_PRESSURE if disk_level(policy, disk_state()) != "ok" else REAP_TICK_JOBS
    for job in reap_output_job_order(reap_largest_first(conn, due), clones):
        if attempted >= budget or time.monotonic() - started > REAP_TICK_SECONDS:
            break
        outcome = reap_one(conn, job, live_ids, clones, errors, live_idle)
        held = cleanup_owner or getattr(REAP_CLEANUP_OWNER, "held", None)
        if held and held.get("stopped") and not outcome:
            return
        if not outcome or not outcome["attempted"]:
            continue
        attempted += 1
        if outcome["deleted"]:
            reaped = True
            actions.append({"did": "reaped", "job": job["id"], "items": outcome["deleted"], "bytes": outcome["reclaimedBytes"], "dfDeltaBytes": outcome["dfDeltaBytes"]})
        if outcome.get("stopped"):
            held = getattr(REAP_CLEANUP_OWNER, "held", None)
            if held:
                held["stopped"] = outcome["stopped"]
            return  # no next job or release may run until this handoff is acknowledged
    reap_pressure_pass(conn, policy, live_ids, started, actions, errors, clones)
    # Superseded release candidates are pruned on a job close too, at most hourly.
    last = row(conn, "SELECT value FROM meta WHERE key='reaper:releases'")
    if reaped and (not last or now() - float(last["value"]) > 3600):
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('reaper:releases',?)", (str(now()),))
        try:
            pruned = reap_releases(False)
        except (HostError, OSError, ValueError, sqlite3.Error, ReapRefused) as error:
            errors.append({"reap": "releases", "error": str(error)})
            held = getattr(REAP_CLEANUP_OWNER, "held", None)
            if held:
                held["stopped"] = held.get("stopped") or "releases-error:" + reap_named(error)
            return
        if pruned["deleted"]:
            log_event(conn, "release.reaped", None, "tick", {"reclaimedBytes": pruned["reclaimedBytes"], "deleted": pruned["deleted"], "installed": pruned["installed"], "rollback": pruned["rollback"]})
            actions.append({"did": "reaped-releases", "items": pruned["deleted"], "bytes": pruned["reclaimedBytes"]})


# ---- superseded release candidates ----------------------------------------------------------------------------------

def reap_app_plist(app: Path) -> tuple[str | None, str | None]:
    """The version and the bundle identifier of a macOS app, read from its own plist: the plist itself is never
    followed through a symlink, a fifo never blocks the read, and only a small regular file this user owns is read.
    None, None when it cannot be read."""
    try:
        fd = os.open(app / "Contents" / "Info.plist", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None, None
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1 \
                or meta.st_size > REAP_RELEASE_VERSION_BYTES:
            return None, None
        data = os.read(fd, REAP_RELEASE_VERSION_BYTES + 1)
    except OSError:
        return None, None
    finally:
        os.close(fd)
    try:
        values = plistlib.loads(data)
        version, identifier = values.get("CFBundleShortVersionString"), values.get("CFBundleIdentifier")
    except Exception:  # a malformed plist, or one that is not a dictionary, carries nothing
        return None, None
    return (version if isinstance(version, str) else None,
            identifier.strip() if isinstance(identifier, str) else None)


def reap_app_version(app: Path) -> str | None:
    """The version of a macOS app, read from its own plist. None when it cannot be read."""
    version, _ = reap_app_plist(app)
    return version if isinstance(version, str) and re.match(r"^\d+\.\d+\.\d+", version) else None


def reap_version_tuple(text: str) -> tuple | None:
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", text)
    return tuple(int(g) for g in match.groups()) if match else None


def reap_release_candidates() -> dict:
    """Candidate directories and what to do with each. Refuses everything when installed or rollback is unknown;
    keeps the installed version, the rollback, anything newer than installed and anything it cannot read as a version."""
    marks, releases, candidates = reap_release_marks(), reap_release_root(), []
    unknown = [name for name in ("installed", "rollback") if not marks[name]]
    try:
        entries = sorted(os.scandir(releases), key=lambda e: e.name)
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        base = reap_version_tuple(entry.name)
        if unknown:
            keep = f"{'/'.join(unknown)} version unknown"
        elif base is None:
            keep = "not a version name"
        elif entry.name.split("-")[0].lstrip("v") in (marks["installed"], marks["rollback"]):
            keep = "installed" if entry.name.split("-")[0].lstrip("v") == marks["installed"] else "rollback"
        elif base >= reap_version_tuple(marks["installed"]):
            keep = "not older than installed"
        else:
            keep = None
        candidates.append({"name": entry.name, "path": reap_canon(entry.path), "keep": keep})
    return {**marks, "candidates": candidates}


def reap_release_items(candidate: dict) -> list[dict]:
    """target dirs of one superseded candidate: <candidate>/target, <candidate>/<checkout>/target and <checkout>/src-tauri/target."""
    roots = [candidate["path"]]
    try:
        roots += [reap_canon(e.path) for e in sorted(os.scandir(candidate["path"]), key=lambda e: e.name)
                  if e.is_dir(follow_symlinks=False) and not e.is_symlink() and not reap_protected(e.name)]
    except OSError:
        pass
    items = []
    for root in roots:
        for target in (os.path.join(root, "target"), os.path.join(root, "src-tauri", "target")):
          if os.path.isdir(target) and not os.path.islink(target):
            items.append({"path": reap_canon(target), "root": root, "owner": "release:" + candidate["name"],
                          "jobs": reap_job_ids(candidate["name"], os.path.basename(root)), "class": "release-target", "kind": "target",
                          "ownership": "superseded-release", "retention": reap_cache_retention(target)})
    return items


# ---- agent scratch: regenerable dirs and merged worktrees at disk pressure ------------------------------------
# On 2026-11-08 the disk reached 97% with 122 GB under the agent scratch folder: finished, clean, fully pushed checkouts (node_modules, .astro,
# built output) inside folders that were still active, so rule 4 (a folder untouched for evidenceExpiryDays) never reached them. Two
# derived rules, both only at the disk-pressure threshold (cleanAtPercent), both through the single deletion path and its receipts:
#   1. regenerable dirs (REAP_DERIVED_KINDS: never dist, never a protected leaf) of a checkout that is clean, has no unpushed commit and no
#      stash, and had no write and no open handle for scratchRegenIdleHours (2): class scratch-regenerable, removed by reap_item_strict.
#   2. a linked worktree fully merged into its upstream and idle scratchWorktreeIdleHours (6): `git worktree remove`, never --force.
REAP_SCRATCH_CHECKOUT_DEPTH = 8
REAP_SCRATCH_CHECKOUT_ENTRIES = 300000
REAP_SCRATCH_CHECKOUT_SECONDS = 30
REAP_SCRATCH_SWEEP_SECONDS = 600          # one sweep of the checkouts: no new folder is begun after this, and the next sweep goes on from there
REAP_SCRATCH_SWEEP_CURSOR = "reap:scratch-sweep-next-v1"   # the folder the next sweep begins with: an order, never a permission


def reap_scratch_pressure_on(policy: dict | None = None) -> bool:
    """The disk is at or above cleanAtPercent. Unknown (no reading, automatic cleaning off) is not pressure."""
    policy = policy if policy is not None else reap_policy()
    high = policy.get("cleanAtPercent")
    if type(high) is not int or high <= 0:
        return False
    try:
        disk = disk_state()
    except (OSError, HostError):
        return False
    percent = disk.get("usedPercent") if isinstance(disk, dict) else None
    return isinstance(percent, (int, float)) and not isinstance(percent, bool) and percent >= high


def reap_scratch_hours(policy: dict, key: str, default: int) -> int:
    hours = policy.get(key, default)
    return hours if type(hours) is int and hours > 0 else 0


def reap_scratch_git_quiet(repo: str, window: float) -> str | None:
    """None when the checkout's own state was quiet for `window` seconds: the folder, its git entry, HEAD, the index and the HEAD reflog (a
    linked worktree's live in its git dir). A reason otherwise; missing or unreadable state is a reason too."""
    cutoff = now() - window
    stamps = [repo]
    code, out = reap_git(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    gitdir = out.strip()
    if code != 0 or not gitdir or not os.path.isdir(gitdir):
        return "git-error:git-dir"
    stamps.extend([os.path.join(repo, ".git"), os.path.join(gitdir, "HEAD"), os.path.join(gitdir, "index"), os.path.join(gitdir, "logs", "HEAD")])
    for path in stamps:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            if path.endswith(os.sep + "index") or path.endswith(os.path.join("logs", "HEAD")):
                continue  # no index or reflog written yet: nothing was staged or committed
            return "git-error:missing:" + os.path.basename(path)
        except OSError:
            return "git-error:unreadable:" + os.path.basename(path)
        if reap_scratch_changed(info) > cutoff:
            return "checkout-recent-change:" + os.path.basename(path)
    return None


def reap_scratch_regen_quiet(item: dict) -> str | None:
    """None when the regenerable dir and its checkout had no write for scratchRegenIdleHours; otherwise the reason it is not quiet. Open
    handles are the deleting pass's own fresh lsof/ps scan (reap_item_holders), under the producer locks."""
    policy = reap_policy()
    hours = reap_scratch_hours(policy, "scratchRegenIdleHours", 2)
    if not hours:
        return "scratch-regen-off"
    window = hours * 3600
    try:
        proof = reap_scratch_idle_proof(item["path"], policy, seconds=reap_scratch_proof_seconds(item), window=window)
        if not proof["idle"]:
            return "not-quiet:" + str(proof.get("reason") or "unknown")
        return reap_scratch_git_quiet(item.get("repo") or item["root"], window)
    except (ReapRefused, OSError) as error:
        return "not-quiet:" + (str(error) if isinstance(error, ReapRefused) else reap_named(error))[:60]


def reap_scratch_checkouts(deadline: float | None = None) -> tuple[list[str], bool]:
    """Every directory under the agent-scratch root that holds a `.git` entry (names only, never following a link, never entering .git,
    protected names, regenerable dirs or another device). Returns (canonical checkout roots, whether the walk was cut short)."""
    top = reap_canon(reap_agent_scratch_root())
    deadline = deadline if deadline is not None else time.monotonic() + REAP_SCRATCH_CHECKOUT_SECONDS
    found, seen, incomplete = [], 0, False
    try:
        device = os.lstat(top).st_dev
    except OSError:
        return [], False
    stack = [(top, 0)]
    while stack:
        current, depth = stack.pop()
        if time.monotonic() >= deadline or seen > REAP_SCRATCH_CHECKOUT_ENTRIES:
            return sorted(found), True
        try:
            with os.scandir(current) as entries:
                children = list(entries)
        except OSError:
            incomplete = True
            continue
        seen += len(children)
        if any(child.name == ".git" for child in children) and current != top:
            found.append(current)
        if depth >= REAP_SCRATCH_CHECKOUT_DEPTH:
            continue
        for child in children:
            name = child.name
            if reap_protected(name) or reap_is_git(name) or name in REAP_REGENERABLE:
                continue
            try:
                if child.is_symlink() or not child.is_dir(follow_symlinks=False) or child.stat(follow_symlinks=False).st_dev != device:
                    continue
            except OSError:
                incomplete = True
                continue
            stack.append((os.path.join(current, name), depth + 1))
    return sorted(found), incomplete


def reap_scratch_regen_items(deadline: float | None = None) -> tuple[list[dict], list[str]]:
    """Regenerable dirs (never dist) of every checkout under agent scratch, as items. Listing only claims retention (no quiet proof): the
    deleting pass re-derives it from the directory itself, under the locks."""
    roots, incomplete = reap_scratch_checkouts(deadline)
    notes = ["scratch checkout walk incomplete"] if incomplete else []
    chosen: dict[str, dict] = {}
    for root in roots:
        found, partial = reap_scan_clone(root, deadline)
        if partial:
            notes.append(f"scan incomplete: {root}")
        for path, kind in found:
            if kind not in REAP_PRESSURE_KINDS or (kind == "target" and not reap_cargo_target_recognised(path)):
                continue
            item = {"path": path, "root": root, "repo": reap_repo_of(path, root), "owner": AGENT_SCRATCH_OWNER, "jobs": [],
                    "class": "scratch-regenerable", "kind": kind, "ownership": REAP_SCRATCH_CHECKOUT}
            if reap_derived_placement(item):
                continue
            if path not in chosen or len(root) > len(chosen[path]["root"]):
                chosen[path] = item
    items = []
    for path in sorted(chosen):
        claim = dict(chosen[path])
        retention = reap_item_retention(claim, prove=False)  # also leaves claim["quietReason"] when it is not (yet) removable
        items.append({**claim, "retention": retention})
    return items, notes


def reap_scratch_worktree_roots() -> tuple[list[str], list[str]]:
    """Checkouts under agent scratch whose `.git` is a file (a linked worktree)."""
    roots, notes = [], []
    found, incomplete = reap_scratch_checkouts()
    if incomplete:
        notes.append("scratch checkout walk incomplete")
    for root in found:
        try:
            if stat.S_ISREG(os.lstat(os.path.join(root, ".git")).st_mode):
                roots.append(root)
        except OSError:
            continue
    return roots, notes


def reap_scratch_worktree(root: str, mode: str = "delete", ctx: dict | None = None) -> dict:
    """One linked worktree under agent scratch, removed with `git worktree remove` (never --force) at disk pressure, once it is fully merged
    into its remote-tracking upstream, clean (no stash), holds no protected name, nothing wrote to it for scratchWorktreeIdleHours and no
    process has it open. Fail closed: any git error, unreadable state or doubt preserves it. Receipts before and after."""
    ctx = ctx if ctx is not None else {}
    apply = mode == "delete"
    result = {"path": root, "owner": AGENT_SCRATCH_OWNER, "class": "scratch-worktree", "kind": "worktree", "ownership": "scratch-linked-worktree",
              "retention": "unmarked", "bytes": None, "bytesIncomplete": False, "sizeReason": None, "archive": None, "checks": [], "preserved": [],
              "outcome": "refused", "reason": None}
    checks = result["checks"]
    cleanup_owner = getattr(REAP_CLEANUP_OWNER, "held", None)
    with ExitStack() as stack:
        try:
            if apply:
                cleanup_owner = stack.enter_context(reap_cleanup_owner("scratch-worktree"))
                checks.append("single-cleanup-worker")
            policy = reap_policy()
            hours = reap_scratch_hours(policy, "scratchWorktreeIdleHours", 6)
            if not hours:
                raise ReapRefused("retention-preserved:scratch-worktree-off")
            if not reap_scratch_pressure_on(policy):
                raise ReapRefused("retention-preserved:below-pressure-threshold")
            checks.append("disk-pressure")
            scratch_root = reap_canon(reap_agent_scratch_root())
            if reap_canon(root) != root:
                raise ReapRefused("path-not-canonical")
            if root == scratch_root or not reap_inside(root, scratch_root):
                raise ReapRefused("outside-allowed-roots")
            reap_vet_root(scratch_root)
            for part in Path(root).parts:
                if reap_protected(part):
                    raise ReapRefused(f"protected-ancestor:{part}")
            info = os.lstat(root)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ReapRefused("not-a-real-directory")
            if info.st_uid != os.getuid() or info.st_dev != os.lstat(scratch_root).st_dev:
                raise ReapRefused("foreign-owner-or-device")
            if not stat.S_ISREG(os.lstat(os.path.join(root, ".git")).st_mode) or not reap_linked_worktree(root):
                raise ReapRefused("not-a-linked-worktree")
            checks.append("canonical-boundary")
            def unmarked(*paths):
                for kept in filter(None, map(reap_marker_keeps, paths)):
                    result["retentionFrom"] = kept[1]
                    raise ReapRefused(reap_hold_label(kept[0]))
            allowed_by = reap_marker_state(root)
            unmarked(root)
            window = hours * 3600
            # the producers' locks, held through `git worktree remove` as for a whole clone: this worktree's own build-queue lock and every Cargo lock in it
            stack.enter_context(reap_locks([reap_queue_lock(root)], create=apply))
            for target in ("target", "src-tauri/target"):
                if os.path.isdir(os.path.join(root, target)) and not os.path.islink(os.path.join(root, target)):
                    stack.enter_context(reap_locks(reap_cargo_locks(os.path.join(root, target)), create=False))
            checks.append("producer-locks")
            # protected names first: git must not list ignored or untracked paths in a tree that may hold one
            repos = []
            reap_protected_scan(root, allow_git=True, markers=True, repos=repos, nested_disposable=True, templates=reap_tracked_templates(root))
            spared = reap_spared(root)
            if set(repos) != {root}:
                raise ReapRefused("nested-git-in-worktree")
            checks.append("no-protected-leaf")
            with reap_git_session(root):
                checks.extend(reap_git_repo_checks(root, ("clean", "pushed", "clone-root")))
                code, upstream = reap_git(root, "rev-parse", "--symbolic-full-name", "@{upstream}")
                upstream = upstream.strip()
                if code != 0 or not upstream.startswith("refs/remotes/"):
                    raise ReapRefused("no-remote-upstream")
                code, out = reap_git(root, "rev-list", "--count", "HEAD", "--not", upstream)
                if code != 0 or not out.strip().isdigit():
                    raise ReapRefused(f"git-error:rev-list-upstream:{code}")
                if int(out) > 0:
                    raise ReapRefused(f"not-merged-into-upstream:{int(out)}")
                checks.append("merged-into-upstream")
                code, dirs = reap_git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
                lines = dirs.split("\n")
                if code != 0 or len(lines) < 2 or not lines[0].strip() or not lines[1].strip():
                    raise ReapRefused("git-error:git-dir")
                gitdir, common = lines[0].strip(), lines[1].strip()
                main = os.path.dirname(common)
                if os.path.basename(common) != ".git" or not os.path.isdir(main) or reap_inside(reap_canon(main), root) or reap_canon(main) != main:
                    raise ReapRefused("main-repository-unusable")
                unmarked(gitdir)  # git also removes the worktree's entry there: a marked main repository keeps both
                if os.path.lexists(os.path.join(gitdir, "locked")):
                    raise ReapRefused("worktree-locked")
                busy = reap_worktree_main_busy(common)
                if busy:
                    raise ReapRefused(f"worktree-main-busy:{busy}")
                checks.append("main-repository-idle")
                proof = reap_scratch_idle_proof(root, policy, seconds=ctx.get("sizeBudget", 120), window=window, clones=ReapClones(ctx.get("clones"), root))
                if not proof["idle"]:
                    raise ReapRefused("retention-preserved:worktree-not-quiet:" + str(proof.get("reason")))
                quiet = reap_scratch_git_quiet(root, window)
                if quiet:
                    raise ReapRefused("retention-preserved:worktree-not-quiet:" + quiet)
                checks.append("idle-" + str(hours) + "h")
                result["bytes"] = proof["bytes"]
                result["retention"] = REAP_DISPOSABLE
                reap_holders(root, root, _reap_ctx_table(ctx) if mode == "audit" else None)
                checks.append("no-process-or-handle")
                if not apply:
                    result["outcome"] = "would-delete"
                    return result
                reap_receipt({"phase": "plan", "run": ctx.get("run"), **{k: result[k] for k in ("path", "owner", "class", "kind", "ownership", "retention", "bytes", "archive", "checks", "preserved")}})
                checks.append("plan-receipt-durable")
                # the last look, locks and owner still held: nothing may have changed since the proofs
                checks.extend(reap_git_repo_checks(root, ("clean", "pushed")))
                if reap_scratch_git_quiet(root, window) or reap_scratch_pressure_on(policy) is False:
                    raise ReapRefused("retention-changed")
                last = os.lstat(root)
                if (last.st_dev, last.st_ino) != (info.st_dev, info.st_ino):
                    raise ReapRefused("identity-changed")
                reap_holders(root, root, None)
                checks.append("no-process-or-handle-final")
            # outside the worktree's own git session: that session gates the worktree's metadata once more on exit, and it is about to be gone
            unmarked(root, gitdir)
            nested = reap_marker_inside(root)  # git deletes an ignored marker with the rest of the folder
            if nested or reap_marker_state(root) != allowed_by or reap_spared_gone(root, spared):
                raise ReapRefused("retention-changed")
            code, out = reap_git(main, "worktree", "remove", "--", root)  # never --force: git itself refuses a dirty or locked worktree
            if code != 0:
                raise ReapRefused(f"git-worktree-remove-refused:{code}:{' '.join(str(out).split())[:80]}")
            checks.append("git-worktree-remove")
            if os.path.lexists(root):
                result["outcome"], result["reason"] = "partial", "worktree-still-present-after-remove"
                result["stopped"] = "partial:worktree-still-present-after-remove"
            else:
                result["outcome"], result["removed"] = "deleted", 1
                checks.append("readback-absent")
        except ReapRefused as refusal:
            result["reason"] = str(refusal)
        except (OSError, ValueError) as error:
            result["outcome"], result["reason"] = "error", f"{error.__class__.__name__}:{getattr(error, 'errno', '')}"
        finally:
            if apply and checks and "plan-receipt-durable" in checks:  # only a worktree the plan receipt named gets a result receipt
                try:
                    reap_receipt({"phase": "result", "run": ctx.get("run"), "outcome": result["outcome"], "reason": result["reason"], "removed": result.get("removed"),
                                  "bytesIncomplete": result["bytesIncomplete"], "sizeReason": result["sizeReason"],
                                  **{k: result[k] for k in ("path", "owner", "class", "kind", "ownership", "retention", "bytes", "archive", "checks", "preserved")}})
                except ReapRefused:
                    result["stopped"] = result.get("stopped") or "result-receipt-unavailable"
                if cleanup_owner and result.get("stopped"):
                    cleanup_owner["stopped"] = cleanup_owner.get("stopped") or result["stopped"]
    return result


def reap_scratch_sweep_order(queue: list[tuple]) -> list[tuple]:
    """The queue, begun at the folder the last sweep stopped before. A folder that is gone, or no cursor: from the first one."""
    try:
        with db() as conn:
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (REAP_SCRATCH_SWEEP_CURSOR,))
    except (sqlite3.Error, OSError, HostError):
        return queue
    at = next((index for index, entry in enumerate(queue) if stored and entry[0] == stored["value"]), 0)
    return queue[at:] + queue[:at]


def reap_scratch_sweep_save(key: str | None, notes: list) -> None:
    try:
        with db() as conn:
            if key is None:
                conn.execute("DELETE FROM meta WHERE key=?", (REAP_SCRATCH_SWEEP_CURSOR,))
            else:
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (REAP_SCRATCH_SWEEP_CURSOR, key))
    except (sqlite3.Error, OSError, HostError) as error:
        notes.append("sweep cursor not saved: " + error.__class__.__name__)


def reap_scratch_regen(dry_run: bool) -> dict:
    """`reap --scratchRegen [--dryRun]` and the detached clean pass: at the disk-pressure threshold, merged worktrees and then regenerable dirs of
    clean pushed checkouts under agent scratch, largest effort last, until the disk is back under cleanToPercent. Below the threshold nothing
    is removed and every item says so."""
    mode, ctx = ("dry-run" if dry_run else "delete"), {"run": uuid.uuid4().hex[:12], "clones": ReapReport(eager=not dry_run)}
    policy = reap_policy()
    pressure = reap_scratch_pressure_on(policy)
    low = policy.get("cleanToPercent")

    def goal_met() -> bool:
        try:
            disk = disk_state()
        except (OSError, HostError):
            return False
        used = disk.get("usedPercent") if isinstance(disk, dict) else None
        return isinstance(used, (int, float)) and type(low) is int and used <= low

    waiting = {"left": 0, "next": None}

    def run() -> tuple[list[dict], list[str], str | None]:
        """Worktrees, then regenerable dirs, begun where the last sweep ran out of time. 2026-12-22: every folder may take minutes to prove
        and nothing bounded their sum, so one sweep held the tick (and the cleanup role) for over half an hour."""
        done, notes, stopped = [], [], None
        roots, walk_notes = reap_scratch_worktree_roots()
        notes.extend(walk_notes)
        items, item_notes = reap_scratch_regen_items()
        notes.extend(item_notes)
        queue = [("worktree:" + root, None, root) for root in roots] + [("regen:" + item["path"], item, None) for item in items]
        if mode == "delete":
            queue = reap_scratch_sweep_order(queue)
        deadline = time.monotonic() + REAP_SCRATCH_SWEEP_SECONDS
        for index, (key, item, root) in enumerate(queue):
            if mode == "delete" and goal_met():
                break
            if mode == "delete" and index and time.monotonic() >= deadline:
                waiting.update(left=len(queue) - index, next=key)
                break
            if item is None:
                result = reap_scratch_worktree(root, mode, ctx)
                done.append(result)
                if result.get("stopped"):
                    return done, notes, f"{result['stopped']} ({os.path.basename(root)})"
                continue
            if not os.path.lexists(item["path"]):   # it went with its worktree a moment ago
                continue
            more, stopped = reap_sweep([item], mode, ctx)
            done.extend(more)
            if stopped:
                break
        return done, notes, stopped
    if mode == "delete":
        with reap_cleanup_owner("scratch-regen"):
            done, notes, stopped = run()
            reap_scratch_sweep_save(waiting["next"], notes)
    else:
        done, notes, stopped = run()
    out = {"items": done, "pressure": pressure, "notes": notes, **({"stopped": stopped} if stopped else {}),
           **({"waiting": waiting["left"]} if waiting["left"] else {})}
    out.update(reap_summarize(done, ctx))
    return out


def reap_scratch_files_due(root: str) -> tuple[list[dict], dict]:
    """The plain files lying directly in the agent-scratch root that nothing changed for evidenceExpiryDays, oldest first, and a
    count of all of them. Names and lstat only. Never a link, a hidden file (the root's own markers), a protected name or a file
    of another user."""
    report = {"files": 0, "due": 0, "bytes": 0}
    days = evidence_expiry_days(reap_policy())
    due = []
    try:
        reap_vet_root(root)
        if reap_cache_retention(root) not in ("unmarked", REAP_DISPOSABLE):
            return [], report  # a marker on the root keeps what lies in it
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.startswith(".") or reap_protected(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    continue
                report["files"] += 1
                if days and reap_scratch_changed(info) < now() - days * 86400:
                    due.append({"name": entry.name, "path": os.path.join(root, entry.name), "changed": reap_scratch_changed(info),
                                "bytes": info.st_blocks * 512 if info.st_nlink == 1 else 0,
                                "identity": (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)})
    except FileNotFoundError:
        return [], report
    report.update(due=len(due), bytes=sum(f["bytes"] for f in due))
    return sorted(due, key=lambda f: (f["changed"], f["name"])), report


def reap_scratch_file_claims() -> dict:
    """Path -> the unfinished job that declares exactly that file. A claim on the scratch root itself names no file in it."""
    try:
        with db() as conn:
            jobs = rows(conn, "SELECT * FROM jobs WHERE status NOT IN ('done','failed','cancelled')")
        return {reap_fold(path): f"{job['id']}({job['status']})" for job in jobs for path in reap_declared_paths(job)}
    except (sqlite3.Error, OSError, HostError, ValueError) as error:
        raise ReapRefused("job-state-unreadable") from error


def reap_scratch_files(dry_run: bool) -> dict:
    """Loose files in the agent-scratch root expire like the folders beside them: quiet for evidenceExpiryDays, claimed by no
    unfinished job, open in no process and named by none. The folder sweep lists folders only, so a log or script an agent put
    directly in the root was kept for good. Files go in batches that share one fresh look at the running programs; each file's
    identity is checked again right before it goes, and a removal is written to the receipts before it starts."""
    root = reap_canon(reap_agent_scratch_root())
    due, report = reap_scratch_files_due(root)
    out = {**report, "deleted": 0, "reclaimedBytes": 0, "kept": []}
    if not due:
        return out
    if dry_run:
        return reap_scratch_files_pass(root, due, out, None)
    with reap_cleanup_owner("agent-scratch-files"):
        return reap_scratch_files_pass(root, due, out, uuid.uuid4().hex[:12])


def reap_scratch_files_pass(root: str, due: list[dict], out: dict, run: str | None) -> dict:
    deadline = time.monotonic() + AGENT_SCRATCH_FILES_SECONDS
    dfd = reap_open_nofollow(root)
    try:
        for start in range(0, len(due), AGENT_SCRATCH_FILES_BATCH):
            if time.monotonic() >= deadline:
                out["waiting"] = len(due) - start  # the next pass goes on with them
                break
            claims, table, ready = reap_scratch_file_claims(), reap_process_table(), []
            for item in due[start:start + AGENT_SCRATCH_FILES_BATCH]:
                try:
                    claim = claims.get(reap_fold(item["path"]))
                    if claim:
                        raise ReapRefused("claimed-by:" + claim)
                    reap_holders(item["path"], item["path"], table)
                    ready.append(item)
                except ReapRefused as refusal:
                    out["kept"].append({"path": item["path"], "reason": str(refusal)})
            if run is None:
                out["wouldDelete"] = out.get("wouldDelete", 0) + len(ready)
                continue
            if not ready:
                continue
            reap_receipt({"phase": "plan", "run": run, "class": "agent-scratch-file", "path": root, "files": [f["name"] for f in ready],
                          "bytes": sum(f["bytes"] for f in ready)})
            gone, freed = [], 0
            try:
                for item in ready:
                    try:
                        info = os.stat(item["name"], dir_fd=dfd, follow_symlinks=False)
                        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != item["identity"]:
                            raise ReapRefused("changed-since-listed")
                        os.unlink(item["name"], dir_fd=dfd)
                    except FileNotFoundError:
                        continue  # it ended by itself
                    except (ReapRefused, OSError) as refusal:
                        out["kept"].append({"path": item["path"], "reason": str(refusal) if isinstance(refusal, ReapRefused) else reap_named(refusal)})
                        continue
                    gone.append(item["name"])
                    freed += item["bytes"]
            finally:
                out["deleted"] += len(gone)
                out["reclaimedBytes"] += freed
                reap_receipt({"phase": "result", "run": run, "class": "agent-scratch-file", "path": root, "outcome": "deleted",
                              "removed": len(gone), "files": gone, "bytes": freed})
    finally:
        os.close(dfd)
    return out


def reap_agent_scratch(dry_run: bool, items: list[dict] | None = None) -> dict:
    """One bounded discovery pass followed by a sweep that visits every folder it listed. A tick passes its listed items.

    Only the discovery shares a budget (and only the discovery is skipped, honestly, when it runs out); each folder the
    sweep does reach gets its own per-folder budget, so a folder behind a slow or expensive sibling is never starved by
    the pass that asked for it."""
    mode, ctx = ("dry-run" if dry_run else "delete"), {"run": uuid.uuid4().hex[:12]}
    files = reap_scratch_files(dry_run) if items is None else None  # the tick sweeps the loose files itself
    if items is None:
        if dry_run:
            items = reap_agent_scratch_items(time.monotonic() + AGENT_SCRATCH_LIST_SECONDS)
        else:
            with db() as conn:
                items = reap_agent_scratch_listing(conn)
    if mode != "delete":
        done, stopped = reap_sweep(items, mode, ctx)
    else:
        with reap_cleanup_owner("agent-scratch"):
            done, stopped = reap_sweep(items, mode, ctx)
    out = {"items": done, **({"stopped": stopped} if stopped else {})}
    out.update(reap_summarize(done, ctx))
    if getattr(items, "report", None):
        out["listing"] = dict(items.report)  # the cursor the next pass starts after, and how many folders remain unproved
    if files is not None:
        out["looseFiles"] = files
    return out


def reap_release_evidence(dry_run: bool) -> dict:
    """Superseded release evidence through the same guarded per-item path (reap --releaseEvidence, and the tick)."""
    mode, ctx = ("dry-run" if dry_run else "delete"), {"run": uuid.uuid4().hex[:12]}
    items = [i for i in reap_release_evidence_items() if i["retention"] == REAP_DISPOSABLE]  # kept versions are not items
    if mode != "delete":
        done, stopped = reap_sweep(items, mode, ctx)
    else:
        with reap_cleanup_owner("release-evidence"):
            done, stopped = reap_sweep(items, mode, ctx)
    out = {"items": done, **({"stopped": stopped} if stopped else {})}
    out.update(reap_summarize(done, ctx))
    return out


def reap_archive_stamp_legacy() -> int:
    """An archive written before `sole-copy-since.json` existed, whose clone is already gone: its removal time is unknown, so it is
    recorded now (marked `observed`) and the archive expires archiveExpiryDays after this pass, never earlier."""
    stamped = 0
    for item in reap_archive_items():
        if item["owner"] == REAP_ARCHIVE_CLEAN_OWNER:
            stamped += reap_clean_archive_start_clock(item["path"])
            continue
        if reap_archive_sole_since(item["path"]) is None:
            clone = reap_archive_clone_of(item["path"])
            if clone is not None and not os.path.lexists(clone) and reap_archive_mark_sole(item["path"], clone, None, observed=True):
                stamped += 1
    return stamped


def reap_archive_expiry(dry_run: bool) -> dict:
    """The reaper's own archives past archiveExpiryDays, through the same guarded per-item path (reap --archives, and the tick)."""
    mode, ctx = ("dry-run" if dry_run else "delete"), {"run": uuid.uuid4().hex[:12]}
    if not dry_run:
        reap_archive_stamp_legacy()
    items = [i for i in reap_archive_items() if i["retention"] == REAP_DISPOSABLE]  # younger archives are not items to remove
    if mode != "delete":
        done, stopped = reap_sweep(items, mode, ctx)
    else:
        with reap_cleanup_owner("archive-expiry"):
            done, stopped = reap_sweep(items, mode, ctx)
    out = {"items": done, **({"stopped": stopped} if stopped else {})}
    out.update(reap_summarize(done, ctx))
    return out


def reap_agent_scratch_tick(conn, actions: list, errors: list) -> None:
    """At most hourly: idle agent scratch goes. A folder still in use or recently changed is simply kept for a later pass."""
    if conn is None:
        return  # no state to pace the pass on (callers that drive the job reaper alone)
    last = row(conn, "SELECT value FROM meta WHERE key='reaper:agent-scratch'")
    if last and now() - float(last["value"]) < AGENT_SCRATCH_TICK_SECONDS:
        return
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('reaper:agent-scratch',?)", (str(now()),))
    if any(i["retention"] == REAP_DISPOSABLE for i in reap_release_evidence_items()):
        pruned = reap_release_evidence(False)
        if pruned.get("stopped"):
            errors.append({"reap": "release-evidence", "error": "sweep stopped: " + str(pruned["stopped"])})
            return
        if pruned["deleted"]:
            log_event(conn, "release-evidence.reaped", None, "tick", {"reclaimedBytes": pruned["reclaimedBytes"], "deleted": pruned["deleted"]})
            actions.append({"did": "reaped-release-evidence", "items": pruned["deleted"], "bytes": pruned["reclaimedBytes"]})
    reap_archive_stamp_legacy()
    if any(i["retention"] == REAP_DISPOSABLE for i in reap_archive_items()):
        expired = reap_archive_expiry(False)
        if expired.get("stopped"):
            errors.append({"reap": "archive-expiry", "error": "sweep stopped: " + str(expired["stopped"])})
            return
        if expired["deleted"]:
            log_event(conn, "archive.expired", None, "tick", {"reclaimedBytes": expired["reclaimedBytes"], "deleted": expired["deleted"]})
            actions.append({"did": "expired-archives", "items": expired["deleted"], "bytes": expired["reclaimedBytes"]})
    if reap_scratch_files_due(reap_canon(reap_agent_scratch_root()))[0]:  # idle ticks take no cleanup lease
        files = reap_scratch_files(False)
        if files["deleted"]:
            log_event(conn, "agent-scratch.files_expired", None, "tick", {"reclaimedBytes": files["reclaimedBytes"], "deleted": files["deleted"]})
            actions.append({"did": "expired-scratch-files", "items": files["deleted"], "bytes": files["reclaimedBytes"]})
    items = reap_agent_scratch_listing(conn)
    if not any(i["retention"] == REAP_DISPOSABLE for i in items):
        return  # idle ticks take no cleanup lease and grow no journal
    out = reap_agent_scratch(False, items)
    if out.get("stopped"):
        errors.append({"reap": "agent-scratch", "error": "sweep stopped: " + str(out["stopped"])})
    if out["deleted"]:
        log_event(conn, "agent-scratch.reaped", None, "tick", {"reclaimedBytes": out["reclaimedBytes"], "deleted": out["deleted"]})
        actions.append({"did": "reaped-agent-scratch", "items": out["deleted"], "bytes": out["reclaimedBytes"]})


def reap_releases(dry_run: bool, ctx: dict | None = None, mode: str | None = None) -> dict:
    if (mode or ("dry-run" if dry_run else "delete")) != "delete":
        return reap_releases_owned(dry_run, ctx, mode)
    with reap_cleanup_owner("releases"):
        return reap_releases_owned(dry_run, ctx, mode)


def reap_releases_owned(dry_run: bool, ctx: dict | None = None, mode: str | None = None) -> dict:
    plan = reap_release_candidates()
    ctx = ctx if ctx is not None else {"run": uuid.uuid4().hex[:12]}
    out = {"installed": plan["installed"], "rollback": plan["rollback"], "candidates": [], "items": []}
    for candidate in plan["candidates"]:
        entry = {"name": candidate["name"], "keep": candidate["keep"]}
        out["candidates"].append(entry)
        if candidate["keep"]:
            continue
        done, stopped = reap_sweep(reap_release_items(candidate), mode or ("dry-run" if dry_run else "delete"), ctx)
        out["items"].extend(done)
        if stopped:
            out["stopped"] = stopped
            break
    out.update(reap_summarize(out["items"], ctx))
    return out


# ---- tools -----------------------------------------------------------------------------------------------------------

def tool_reap_owner_status(params: dict) -> dict:
    try:
        with reap_cleanup_owner("inspect", inspect=True) as state:
            return state
    except ReapRefused as error:
        if isinstance(error.__cause__, FileNotFoundError):
            return {"phase": "none", "expectedRun": None, "handoff": None, "bytes": 0}
        raise HostError(str(error), "preserve the lock; another cleanup worker or unsafe state prevents inspection") from error


def tool_reap_owner_compact(params: dict) -> dict:
    try:
        with reap_cleanup_owner("compact", expected=require(params, "run")) as owner:
            return reap_compact_owned(owner)
    except (ReapRefused, OSError) as error:
        raise HostError(str(error), "read reap-owner-status; compact only a settled handoff, never remove or replace the lock") from error


def tool_reap_acknowledge(params: dict) -> dict:
    token, raw = require(params, "run"), require(params, "evidence")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or any(reap_protected(p) for p in path.parts):
        raise HostError("cleanup acknowledgment needs an absolute private handoff report, not protected state")
    fd = None
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise HostError("cleanup acknowledgment report must not be a symlink")
        resolved = reap_canon(str(path))
        if any(reap_protected(p) for p in Path(resolved).parts):
            raise HostError("cleanup acknowledgment report resolves to protected state")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW_ANY"):
            flags = (flags & ~os.O_NOFOLLOW) | os.O_NOFOLLOW_ANY
        fd = os.open(resolved, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 65536:
            raise HostError("cleanup acknowledgment report must be owned, regular, single-linked, 0600 and at most 64 KiB")
        data = os.read(fd, 65537)
        if len(data) != info.st_size or reap_ack_report_problem(token, data):
            raise HostError("cleanup acknowledgment report is incomplete: use the documented handoff checklist and exact run token")
        evidence = {"run": token, "evidence": str(path), "evidenceSha256": hashlib.sha256(data).hexdigest()}
        with reap_cleanup_owner("acknowledge:" + actor_of(params), acknowledge=evidence) as owner:
            return {"acknowledged": True, "run": token, "acknowledgmentRun": owner["run"], "evidenceSha256": evidence["evidenceSha256"]}
    except (ReapRefused, OSError, UnicodeError) as error:
        raise HostError(str(error), "read reap-owner-status; review notes and receipts, preserve unresolved paths, and never erase the lock") from error
    finally:
        if fd is not None:
            os.close(fd)


def tool_reap(params: dict) -> dict:
    try:
        return tool_reap_owned(params)
    except ReapRefused as error:
        raise HostError(str(error), "preserve artifacts; read the cleanup owner's handoff and receipts, then coordinate exclusive ownership") from error


def tool_reap_owned(params: dict) -> dict:
    """`reap --job J-NNNN [--dry-run]`: the explicit run of the same gates; `reap --releases` prunes superseded candidates."""
    if params.get("scratchRegen"):
        if any(params.get(k) for k in ("job", "releases", "agentScratch", "releaseEvidence", "archives", "expireEvidence")):
            raise HostError("reap --scratchRegen cannot be combined with another reap target")
        return reap_scratch_regen(bool(params.get("dryRun")))
    if params.get("agentScratch") or params.get("releaseEvidence") or params.get("archives"):
        if params.get("job") or params.get("releases") or sum(1 for k in ("agentScratch", "releaseEvidence", "archives") if params.get(k)) > 1:
            raise HostError("reap takes one of --job, --releases, --agentScratch, --releaseEvidence or --archives")
        if params.get("archives"):
            return reap_archive_expiry(bool(params.get("dryRun")))
        if params.get("releaseEvidence"):
            return reap_release_evidence(bool(params.get("dryRun")))
        return reap_agent_scratch(bool(params.get("dryRun")))
    if params.get("releases"):
        if params.get("job"):
            raise HostError("reap takes --job or --releases, not both")
        out = reap_releases(bool(params.get("dryRun")))
        if not params.get("dryRun") and out["deleted"]:
            with db() as conn:
                log_event(conn, "release.reaped", None, actor_of(params), {"reclaimedBytes": out["reclaimedBytes"], "deleted": out["deleted"], "installed": out["installed"], "rollback": out["rollback"]})
        return out
    job_id = require(params, "job")
    live_ids, live_idle = reap_live_snapshot()
    with db() as conn:
        job = row(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            raise HostError(f"no job {job_id}")
        blocker = reap_job_blocker(conn, job, live_ids, live_idle)
        outputs_only = bool(blocker) and not reap_output_terminal_blocker(conn, job, live_ids, live_idle) and any(
            reap_output_registry_present(i["path"]) for i in reap_job_items(job, reap_clone_roots())[0])
        if blocker and (not outputs_only or params.get("expireEvidence")):
            raise HostError(f"{job_id} is not reapable: {blocker}", "only finished jobs whose worker is gone are reaped; run reap-status for the state of every job")
        if params.get("expireEvidence"):
            days = evidence_expiry_days(reap_policy())
            if not days and not marked_evidence_expiry_days(reap_policy()):
                raise HostError("evidence expiry is off (both evidenceExpiryDays and markedEvidenceExpiryDays=0)",
                                f"{REAP_CLI} policy-set markedEvidenceExpiryDays=5 turns marked expiry on")
            try:
                return evidence_expire_job(conn, job, days, bool(params.get("dryRun")), actor_of(params))
            except ReapRefused as refusal:
                raise HostError(f"evidence expiry of {job_id} refused, nothing was removed after the refusal: {refusal}")
            except OSError as error:
                raise HostError(f"evidence expiry of {job_id} stopped: {reap_named(error)}",
                                    "the cleanup owner recorded a stopped handoff; read reap-owner-status and the manifest before acknowledging") from error
        if outputs_only:
            return reap_job_owned(conn, job, bool(params.get("dryRun")), actor_of(params), outputs_only=True)
        return reap_job(conn, job, bool(params.get("dryRun")), actor_of(params))


def reap_audit_proved_scratch(item: dict) -> bool:
    """A listed scratch folder whose idle proof is on the item and says it is kept (a proof taken, or remembered, with the
    folder's reason): the audit names that reason without a walk, however little of its budget is left. A folder the listing
    never reached has no proof and stays `audit-budget-exhausted`."""
    proof = item.get("idleProof")
    return item.get("class") == "agent-scratch" and bool(item.get("idleListed")) and isinstance(proof, dict) \
        and not proof.get("idle") and proof.get("detail") != "listing-budget-exhausted" and item.get("retention") != REAP_DISPOSABLE


def reap_audit_share(ctx: dict, deadline: float, items_left: int) -> float:
    """Seconds one item may size for: an even share of what is left to the deadline (a token 0.05 s once it passed), at most 60, and never more
    than the audit's hard ceiling allows: nothing is promised past that ceiling."""
    moment = time.monotonic()
    seconds = max(REAP_AUDIT_FLOOR_SECONDS, min(60.0, (deadline - moment) / max(1, items_left)))
    if ctx.get("hardDeadline") is not None:
        seconds = min(seconds, ctx["hardDeadline"] - moment)
    return max(0.0, seconds)


def reap_audit_item(item: dict, blocker: str | None, ctx: dict, deadline: float, items_left: int = 1) -> dict:
    base = {"path": item["path"], "class": item["class"], "kind": item["kind"]}
    base.update({k: item[k] for k in REAP_AUDIT_IDENTITY if k in item})  # the identity retention is derived from, so a cached entry keeps it
    try:
        info = os.lstat(item["path"])
    except OSError:
        return {**base, "state": "gone", "bytes": 0, "blocking": None}
    # each of the folders still to audit gets an even share of what is left (a quick one hands its time on). Nothing is guaranteed past the
    # deadline, and no share runs past the audit's hard ceiling (ctx["hardDeadline"]): a size taken with no time left is a lower bound.
    ctx["sizeBudget"] = reap_audit_share(ctx, deadline, items_left)
    size_reason = None
    idle_pressure = False
    if blocker and os.path.basename(item["path"]) in REAP_OUTPUT_KINDS and reap_output_registry_present(item["path"]):
        with db() as conn:
            job = row(conn, "SELECT * FROM jobs WHERE id=?", (item["owner"],))
            if job and not reap_output_terminal_blocker(conn, job, *reap_live_snapshot()):
                blocker = None  # exact-output authority still runs; source roots never enter this branch
    if blocker in ("job-parked", "job-blocked", "job-interrupted") and reap_pressure_item(item):
        with db() as conn:
            job = row(conn, "SELECT * FROM jobs WHERE id=?", (item["owner"],))
        idle_pressure = disk_level(reap_policy(), disk_state()) != "ok"
        if job and (idle_pressure or reap_idle_expired(job, reap_policy())):
            blocker = None  # every fresh authority/terminal/process proof still runs below
    elif blocker and reap_pressure_item(item) and reap_pressure_now():
        # An input pin or an awaiting job holds the producer's folders: a PARKED or INTERRUPTED pinner does not hold pure derived output
        # under pressure (a pin on source stays). The per-item authority below asks the pin again, for this very item.
        pinner = REAP_PIN_HOLDER.match(blocker)
        if pinner and pinner.group(2) in ("parked", "interrupted"):
            with db() as conn:
                if item["owner"] not in ctx.setdefault("pinners", {}):   # the pinners are looked up once per job, not once per item
                    ctx["pinners"][item["owner"]] = reap_pinners(conn, item["owner"], blocker)
                holders = ctx["pinners"][item["owner"]]
                # every pinner, not the first one named (the wait records AND the host's input pin the blocker names: the removal asks the same);
                # the disk reading was taken once, in the test above, for this item
                released = bool(holders) and all(reap_pin_released(conn, consumer, item, pressure=True) for consumer in holders)
            if released:
                blocker = None
                idle_pressure = True
    if blocker:
        entry = {"state": "blocked", "blocking": blocker}
        done = None
    elif time.monotonic() > deadline and not reap_audit_proved_scratch(item):
        entry = {"state": "blocked", "blocking": "audit-budget-exhausted"}
        done = None
    else:
        previous_pressure = getattr(REAP_PRESSURE, "on", False)
        REAP_PRESSURE.on = idle_pressure
        try:
            done = reap_item(item, "audit", ctx)
        finally:
            REAP_PRESSURE.on = previous_pressure
        entry = {"state": "reapable" if done["outcome"] == "would-delete" else "blocked", "blocking": done["reason"]}
        if done.get("idleProof"):
            entry["idleProof"] = done["idleProof"]  # the folder's own idle proof: its reason and the budget the walk spent
        if done.get("archive"):
            entry["archive"] = str(done["archive"].get("reason", "")).split(":")[0]  # reapable once archived first
    if done is not None and done["bytes"] is not None:
        size, complete = done["bytes"], not done.get("bytesIncomplete")
        size_reason = done.get("sizeReason")
    else:
        # A folder the budget never reached keeps only the walk's partial size: a lower bound (the folder's own blocks at least), never a zero
        sizing = reap_metadata_size(item["path"], reap_audit_share(ctx, deadline, items_left), clones=ReapClones(ctx.get("clones"), item["path"]))
        size, complete, size_reason = sizing["bytes"], sizing["complete"], sizing["reason"]
    entry["bytes"] = size
    if size is None or not complete:
        entry["sizeIncomplete"] = True
        entry["sizeReason"] = size_reason or "size-unknown"
        if size is not None:
            entry["bytesLowerBound"] = True  # what the walk saw before its limit: at least this many bytes, never "0 bytes"
    settled = {k: item[k] for k in ("retention", "quietReason") if item.get(k) is not None}  # the pass's own re-derivation, not only the builder's hint
    return {**base, **entry, **settled, "mtime": iso(info.st_mtime), "dev": info.st_dev, "ino": info.st_ino}


_REAP_AUDIT_ITEM_ORIG = reap_audit_item


# Every reason an item is kept, as an action the operator (or a later tick) can take. reap-status prints the line for each reason
# it reports, with the bytes behind it; an unlisted reason still prints, with a pointer to the item's own text.
REAP_REASON_ACTIONS = {
    "job-parked": "unfinished job (parked): clone/cache/evidence kept; derived output (node_modules, .next, Cargo target dirs; dist only under disk pressure) of its named clones, of git worktrees in its cache folder and of Cargo target folders there goes under pressure or after parkedReapHours without a report",
    "job-approved": "job approved and waiting to run: kept until it finishes",
    "job-running": "job running: kept until it finishes",
    "job-queued": "job queued: kept until it finishes",
    "job-blocked": "job blocked: clone/cache/evidence kept; derived output of its clones and cache worktrees goes under pressure or after parkedReapHours without a report (dist only under pressure)",
    "job-interrupted": "job interrupted: clone/cache/evidence kept; derived output of its clones and cache worktrees goes only under disk pressure",
    "settling": "job finished moments ago: reaped after the settle window",
    "worker-terminal-still-open": "worker terminal still live: never removed under a live terminal; close it through cleanup-status / cleanup-record",
    "terminal-state-unknown": "the terminal host did not answer: retried next tick",
    "kept-by-release": "the installed release or its rollback was built from this folder: kept",
    "retention-preserved": "carries a retention class (evidence/customer/release-runtime-rollback) or an unknown marker: kept",
    "idle-recent-change": "something in the folder changed inside the evidence window: kept until it is quiet for that long",
    "in-use:worktree-process": "a process is using the enclosing worktree: kept until it exits or leaves",
    "idle-budget-exceeded": "the folder holds more entries than the idle walk may list: kept; the receipt names what the walk spent, and the policy key agentScratchIdleMaxEntries raises the limit",
    "idle-budget-time-exceeded": "the idle walk ran out of its time budget on this folder: kept; the receipt names the seconds it spent, and the policy key agentScratchIdleMaxSeconds raises the limit",
    "idle-budget-bytes-exceeded": "the folder is bigger than the byte budget the idle walk may see: kept; the receipt names what the walk spent, and the policy key agentScratchIdleMaxBytes raises the limit",
    "idle-unreadable": "an entry of the folder could not be read: kept; nothing is removed on a guess",
    "idle-protected-leaf": "the folder holds a protected name (.env*, .dev.vars*, .wrangler, .vercel): kept",
    "idle-too-deep": "the folder is deeper than the walk may go (128 levels): kept; nothing is removed on a guess",
    "idle-mountpoint": "the folder is a mount or holds an entry on another device: kept without entering it",
    "idle-expiry-off": "evidence expiry is off: every unmarked agent-scratch folder is kept (one marked disposable still goes)",
    "retention-ambiguous": "conflicting retention markers: kept; leave exactly one marker",
    "dirty": "uncommitted changes: archived under <archive root>/<job>/ then removed once the job is past cloneExpiryDays",
    "unpushed": "commits no remote holds: bundled (git bundle, verified) then removed once past cloneExpiryDays",
    "stash-present": "a stash: bundled then removed once past cloneExpiryDays",
    "ignored-unknown": "ignored data that is not regenerable: archived as files then removed once past cloneExpiryDays",
    "unproved-git-dir": "a Git directory without a .git entry: archived whole then removed once past cloneExpiryDays",
    "git-error": "git could not be read: retried with backoff, then archived as plain files and removed",
    "git-unsafe-index": "git index cannot be trusted: retried, then archived as plain files and removed",
    "nested-git-in-clone": "more than one repository in the clone: all archived, then removed once past cloneExpiryDays",
    "protected-copies": "holds .env*/.dev.vars*/.wrangler/.vercel: archived owner-only (protected.tar.gz), never printed, then removed once past cloneExpiryDays",
    "archive-stale": "the folder, a process or a ref changed after its archive was made: kept; archived again on the next pass",
    "archive-failed": "the archive could not be completed (named after the colon): kept until it can be",
    "archive-verify-failed": "the archive did not verify: kept; nothing was removed",
    "linked-worktree": "a linked worktree inside the folder: archived (its HEAD bundled) then removed once the folder is idle/expired; its main repository then forgets the entry",
    "linked-worktrees": "a linked worktree of this repository may still exist (or was moved): kept until it is reaped, pruned or provably gone",
    "recently-used-by": "a later job worked in this clone: it expires cloneExpiryDays after that job finished",
    "archive-pending": "inside cloneExpiryDays: nothing is archived or removed before the job has been finished that long",
    "archive-too-large": "archive would exceed the size cap: kept; move or delete the data by hand",
    "archive-no-space": "not enough free disk to archive safely: kept until space is freed",
    "protected-leaf": "holds .env*/.dev.vars*/.wrangler/.vercel: never copied or removed by a cache/regenerable item; kept",
    "in-use": "a process has it open or as its cwd: kept until it exits",
    "not-git-ignored": "build output that git does not ignore: kept",
    "ignored-ancestor": "a folder above it is what git ignores (a vendored or runtime tree), so it is not build output: kept",
    "vendored-path": "below a vendor/runtime folder: a vendored copy, not build output: kept",
    "not-at-package-root": "not beside a package.json (dist: or a recognised build config): not a package's build output: kept",
    "dist-release-bearing": "a dist that holds or sits beside an installer, package, archive of any format, signed bundle or release manifest: kept",
    "dist-not-web-output": "a dist that holds anything but recognisable web/build output (a repository, a link, an unlisted file type): kept",
    "tracked-files": "tracked files inside: kept",
    "size-time-limit": "sizing hit its time limit this pass: the reaper's own pass doubles the budget each attempt (up to 8x) until it completes",
    "size-entry-limit": "too many entries to size this pass: the reaper's own pass doubles the entry budget each attempt (up to 8x) until it completes",
    "audit-pending": "not audited yet this cycle: reap-status resumes at its cursor on the next call and tick",
    "audit-path-unreadable": "the path could not be read again after the cached audit: kept; the next pass audits it anew",
    "audit-path-unknown": "the path could not be proved again after the cached audit: kept; the next pass audits it anew",
    "audit-path-changed": "the path is a different object than the cached audit saw: kept; the next pass audits it anew",
    "audit-path-symlink": "the path is a link now, not the audited folder: kept; the next pass audits it anew",
    "audit-retention-changed": "the cached audit kept this folder for a retention class that no longer holds: kept again (a cached entry never authorizes a deletion); the next pass re-derives it fresh",
}


def reap_reason_action(reason: str) -> str:
    head = reason.split(":")[0].split(";")[0]
    return REAP_REASON_ACTIONS.get(head) or "kept: see the item's blocking text in reap-status --items"


def reap_blocking_head(entry: dict) -> str:
    return (entry["blocking"] or "unknown").split(":")[0].split(";")[0]


def reap_bucket(categories: dict, reasons: dict, entry: dict, reason_bytes: dict | None = None) -> None:
    bucket = categories.setdefault(entry["class"], {"items": 0, "bytes": 0, "reapable": 0, "reapableBytes": 0, "blocked": 0, "sizeUnknown": 0})
    bucket["items"] += 1
    bucket["bytes"] += entry["bytes"] or 0
    bucket["sizeUnknown"] += 1 if entry.get("sizeIncomplete") else 0
    bucket["lowerBoundItems"] = bucket.get("lowerBoundItems", 0) + (1 if entry.get("bytesLowerBound") else 0)
    if entry["state"] == "reapable":
        bucket["reapable"] += 1
        bucket["reapableBytes"] += entry["bytes"] or 0
    else:
        bucket["blocked"] += 1
        key = reap_blocking_head(entry)
        reasons[key] = reasons.get(key, 0) + 1
        if reason_bytes is not None:
            reason_bytes[key] = reason_bytes.get(key, 0) + (entry["bytes"] or 0)


REAP_AUDIT_CACHE_SECONDS = 86400       # a job's audit from an earlier pass is shown (marked cached) this long when the budget ends before it
REAP_AUDIT_SCAN_FLOOR = 5              # least time a started job's name scan gets, whatever the ceiling says
REAP_AUDIT_JOB_SECONDS = 60            # least time a started job's items get, whatever is left of the budget (the next call resumes after it)
REAP_AUDIT_CURSOR = "reap:audit-cursor"
REAP_AUDIT_PERSIST = threading.local()   # set by the tick's sizing pass: that pass (and only it) writes the cursor and the per-job cache
# The compact record's own shape. 1 was the half-item (path, class, kind, state and size only): it dropped the audited item's
# owner, root and derived retention, so nothing could re-derive what it said and a stale retention verdict could be shown for a day.
# A record of another version is never read: the job is reported pending and audited afresh, never shown with a verdict nobody can prove.
REAP_AUDIT_RECORD_VERSION = 2
REAP_AUDIT_CACHED_PROOF = 2.0   # seconds a cached listing gives one stored hold to re-derive its own retention, names only and never content
REAP_AUDIT_CACHED_PROOF_PASS = 10.0  # and the whole cached listing gives all of them together (a listing may be cheap; it may not spend a budget)
REAP_AUDIT_IDENTITY = ("owner", "root", "jobs", "ownership", "link", "source", "retention", "quietReason")


def reap_audit_net(entries: list, shared: ReapReport | None = None) -> None:
    """A job cache folder's size holds the derived dirs listed inside it as items of their own: count those bytes once (under the
    inner items), so the totals are not inflated and a folder's own line is what stays in it."""
    for parent in entries:
        if parent.get("class") != "job-cache-subdir" or parent.get("bytes") is None:
            continue
        below = [e for e in entries if e is not parent and e.get("class") == "job-clone-regenerable"
                 and str(e.get("path")).startswith(parent["path"] + "/")]
        sizes = {e["path"]: e.get("bytes") or 0 for e in below}
        inner = shared.total(sizes) if shared is not None else sum(sizes.values())  # what the inner items share is in the folder's size once
        if inner:
            for entry in below if shared is not None else ():
                shared.inside(parent["path"], entry["path"])
            # the folder keeps at least its own allocated bytes' worth: a lower bound of one byte, never a 0 that reads as "empty"
            parent["bytes"] = parent["bytes"] - inner
            if parent["bytes"] < 1:
                parent["bytes"], parent["bytesLowerBound"] = 1, True
            parent["bytesExcludesItems"] = True


def reap_audit_totals(entries: list, categories: dict, reason_bytes: dict, shared: ReapReport) -> dict:
    """Every total of the audit with the data its items share counted once: per class, per reason and overall. An overall total can so be
    below the sum of its parts. An entry shown from an earlier pass was not walked now and counts in full."""
    def once(chosen) -> int:
        return shared.total({e["path"]: e["bytes"] for e in chosen})
    groups: dict = {}
    for entry in entries:
        free = entry["state"] == "reapable"
        for key in (("all",), ("class", entry["class"]), *((("free",), ("free-class", entry["class"])) if free else (("why", reap_blocking_head(entry)),))):
            groups.setdefault(key, []).append(entry)
    for name, bucket in categories.items():
        bucket["bytes"], bucket["reapableBytes"] = once(groups.get(("class", name), ())), once(groups.get(("free-class", name), ()))
    for reason in reason_bytes:
        reason_bytes[reason] = once(groups.get(("why", reason), ()))
    return {"unreapedBytes": once(groups.get(("all",), ())), "reapableBytes": once(groups.get(("free",), ()))}


def reap_audit_cursor(conn) -> dict:
    stored = row(conn, "SELECT value FROM meta WHERE key=?", (REAP_AUDIT_CURSOR,))
    try:
        found = json.loads(stored["value"]) if stored else {}
    except ValueError:
        found = {}
    return found if isinstance(found, dict) else {}


def reap_audit_remember(conn, job: dict, blocker: str | None, entries: list) -> None:
    """The job's audit, compact, for the passes whose budget ends before they reach it (shown as cached, never as a block)."""
    keep = ("path", "class", "kind", "state", "blocking", "bytes", "sizeIncomplete", "bytesLowerBound", "sizeReason", "archive",
            "mtime", "dev", "ino") + REAP_AUDIT_IDENTITY
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", ("reap:audit:" + job["id"], json.dumps(
        {"version": REAP_AUDIT_RECORD_VERSION, "at": now(), "status": job["status"], "blocking": blocker,
         "entries": [{k: e[k] for k in keep if k in e} for e in entries]})))


def reap_audit_cached(conn, job: dict) -> dict | None:
    stored = row(conn, "SELECT value FROM meta WHERE key=?", ("reap:audit:" + job["id"],))
    try:
        found = json.loads(stored["value"]) if stored else None
    except ValueError:
        return None
    if not isinstance(found, dict) or found.get("status") != job["status"] or now() - found.get("at", 0) > REAP_AUDIT_CACHE_SECONDS:
        return None
    if found.get("version") != REAP_AUDIT_RECORD_VERSION:
        return None  # a record written before the identity was kept cannot be re-derived: audit the job afresh, never show its half-item
    return found


def reap_audit_cached_retention(entry: dict) -> dict:
    """A cached retention verdict is the earlier pass's answer; re-derive it from the entry's own identity, so the listing states the
    retention the engine derives now (a retention clock such as evidenceExpiryDays moves inside the day-long cache window).

    Only a stored hold can go stale in the direction that matters here: a folder that was kept by a retention class and is derivable
    as disposable now. That entry is kept, named `audit-retention-changed` and never promoted to reapable from the cache, so a cached
    entry still cannot authorize a deletion: the guarded reap re-proves every gate from a fresh item. A stored answer whose identity
    cannot be re-derived is never rewritten."""
    stored = entry.get("retention")
    blocking = entry.get("blocking") or ""
    if not blocking.startswith("retention-preserved:") or not entry.get("owner") or not entry.get("root") or not entry.get("class"):
        return entry
    if not isinstance(stored, str) or not stored:
        return entry  # no stored retention to compare against: a label alone is never rewritten
    item = {k: entry[k] for k in ("path", "class", "kind", "owner", "root", "jobs", "ownership", "link", "source") if k in entry}
    now_mono = time.monotonic()
    shared = getattr(REAP_PROBE, "cachedProof", None)
    if shared is None:
        shared = now_mono + REAP_AUDIT_CACHED_PROOF_PASS  # first stored hold of this listing: starts the listing's own budget
        REAP_PROBE.cachedProof = shared
    deadline = min(now_mono + REAP_AUDIT_CACHED_PROOF, shared)
    if deadline <= now_mono:
        return entry  # the listing's proof budget is spent: the stored hold stands, never a disposable on a scan that did not run
    previous = getattr(REAP_PROBE, "nameScan", None)
    REAP_PROBE.nameScan = deadline
    try:
        derived = reap_item_retention(item)
    except (ReapRefused, OSError, KeyError, TypeError):
        return entry
    finally:
        REAP_PROBE.nameScan = previous
    if derived == stored:
        # The stored hold stands; state the fence the engine derives now, so an entry stored with the bare class reports the
        # exact structural reason (a `dist` that is not plain web output). The state stays blocked and the guarded reap
        # re-proves every gate: the text is a label, never an authority.
        fence = item.get("quietReason") if derived == "unmarked" else None
        return reap_stored_hold(entry, blocking, reap_hold_label(derived, fence), fence)
    if derived == REAP_DISPOSABLE:
        return reap_stored_hold(entry, blocking, "audit-retention-changed", None, retention=derived)
    return reap_stored_hold(entry, blocking, reap_hold_label(derived, item.get("quietReason")), item.get("quietReason"),
                            retention=derived)


def reap_stored_hold(entry: dict, blocking: str, label: str, fence: str | None, retention: str | None = None) -> dict:
    """One stored hold as this listing reports it, built only from the derivation just made: the fresh label and a
    `quietReason` only when this derivation proved one (a reason an earlier pass stored is never shown as current, and
    `quietReason` is part of the stored identity, so a stale one must not be written back). Identity is kept when nothing
    changed, and the state stays blocked: a cached entry is a hint and never authorizes a removal."""
    reason = fence[:60] if isinstance(fence, str) and fence.strip() else None
    if label == blocking and reason == entry.get("quietReason") and retention in (None, entry.get("retention")):
        return entry
    kept = {k: v for k, v in entry.items() if k != "quietReason"}
    if reason:
        kept["quietReason"] = reason
    if retention is not None:
        kept["retention"] = retention
    return {**kept, "state": "blocked", "blocking": label}


def reap_audit_revalidate(entry: dict) -> dict | None:
    """Metadata-only proof that a cached entry still names the same object. A path that is gone is dropped: it counts for
    nothing, neither as reapable nor as bytes. A path that cannot be read, is a link now, or is a different object than
    the one the cached audit saw is kept but never reapable and never sized again: a cached audit is a hint, never an
    authority, and the revalidation reads no content and enters no folder. A reapable entry is held when a folder above it was
    marked since (a marker there leaves the entry itself unchanged)."""
    path = entry.get("path")
    if not path:
        return None
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError:
        return {**entry, "state": "blocked", "blocking": "audit-path-unreadable", "bytes": 0,
                "sizeIncomplete": True, "sizeReason": "path-unreadable"}
    except OSError:
        return {**entry, "state": "blocked", "blocking": "audit-path-unknown", "bytes": 0,
                "sizeIncomplete": True, "sizeReason": "path-unknown"}
    if stat.S_ISLNK(info.st_mode):
        return {**entry, "state": "blocked", "blocking": "audit-path-symlink", "bytes": 0,
                "sizeIncomplete": True, "sizeReason": "path-symlink"}
    if any(entry.get(key) is None for key in ("dev", "ino", "mtime")):
        return {**entry, "state": "blocked", "blocking": "audit-path-unknown", "bytes": 0,
                "sizeIncomplete": True, "sizeReason": "path-unknown"}
    same_object = entry["dev"] == info.st_dev and entry["ino"] == info.st_ino
    same_time = entry["mtime"] == iso(info.st_mtime)
    if not (same_object and same_time):
        return {**entry, "state": "blocked", "blocking": "audit-path-changed", "bytes": 0,
                "sizeIncomplete": True, "sizeReason": "path-changed"}
    if entry.get("state") == "reapable":
        kept = reap_cached_marker_above(entry)
        if kept:
            return {**entry, "state": "blocked", "blocking": reap_hold_label(kept[0]), "retention": kept[0], "retentionFrom": kept[1]}
    return entry


def reap_cached_marker_above(entry: dict) -> tuple[str, str] | None:
    """The marker on or above a cached reapable entry that keeps it now: its own is read too, because an entry's time is stored in whole
    seconds and a marker written within the same second does not show in it. An `evidence` marker on the owner's job cache folder keeps it unless
    one of the evidence windows, asked fresh, lets it go."""
    try:
        kept = reap_item_marker_above(entry)
        own = reap_cache_retention(entry["path"])
        if not kept and own not in ("unmarked", REAP_DISPOSABLE) and not (own == "evidence" and reap_marked_evidence_item(entry)):
            kept = own, entry["path"]
        if kept or not entry.get("owner"):
            return kept
        kept = reap_item_marker_above(entry, windows=False)
        if kept and not (reap_marked_evidence_item(entry) or reap_fixture_expired(entry) or reap_evidence_marker_void(entry["owner"])):
            return kept
        return None
    except (HostError, OSError, KeyError, TypeError, ValueError, ReapRefused):
        return "ambiguous", entry["path"]


def reap_audit(only: str | None, limit: int, include_items: bool, budget: int, persist: bool = False, after: str | None = None) -> dict:
    """The audit under its own wall-clock ceiling: budget x REAP_AUDIT_OVERRUN bounds the worktree scans, the git probes and the sizing."""
    previous = getattr(REAP_PROBE, "ceiling", None)
    REAP_PROBE.ceiling = time.monotonic() + budget * REAP_AUDIT_OVERRUN
    REAP_PROBE.cachedProof = None  # the whole cached listing's own small budget, shared by every stored hold it re-derives
    try:
        return reap_audit_inner(only, limit, include_items, budget, persist, after)
    finally:
        REAP_PROBE.ceiling = previous


def reap_audit_inner(only: str | None, limit: int, include_items: bool, budget: int, persist: bool = False, after: str | None = None) -> dict:
    """Metadata-only audit of unreaped artifacts. Deletes nothing, removes nothing, takes no lock it would have to create. It is
    incremental: jobs are audited from a cursor until the budget ends; the jobs after that show their audit from an earlier pass
    (`cached`) or are counted as `pending`, never as blocked, and the next call resumes at the cursor. The explicit reap-status
    writes nothing: it reads the persisted cursor and cache and returns `summary.audit.cursorAfter` (pass it back as `after` to
    resume). The tick's sizing pass (`persist`) writes the cursor (meta `reap:audit-cursor`) and each job's compact audit (meta
    `reap:audit:<job>`). A single `only` job is always audited fresh."""
    persist = persist or bool(getattr(REAP_AUDIT_PERSIST, "on", False))
    started = time.monotonic()
    deadline = started + budget
    job_deadline = started + budget * 0.9  # the rest of the budget is for the releases
    ctx_hard = started + budget * REAP_AUDIT_OVERRUN  # no size anywhere in this audit runs past this, whatever is left to do
    live_ids, live_idle = reap_live_snapshot()
    clones = reap_clone_roots()
    shared, counted = ReapReport(), []
    ctx: dict = {"run": "audit", "hardDeadline": ctx_hard, "clones": shared}
    # Start process-table probe in a background thread so lsof/ps overlap with scratch listing and auditing.
    table_thread = None
    if reap_process_table is _REAP_PROCESS_TABLE_ORIG and reap_audit_item is _REAP_AUDIT_ITEM_ORIG:
        table_lock = threading.Lock()
        table_done = [False]
        table_res: list = [None, None]
        def _load_table():
            try:
                table_res[0] = reap_process_table()
            except ReapRefused as refusal:
                table_res[1] = str(refusal)
            except BaseException as exc:
                table_res[1] = f"probe-failed:process-table:{reap_named(exc)}"
        table_thread = threading.Thread(target=_load_table, daemon=True)
        table_thread.start()
        def _wait_table():
            if not table_done[0]:
                with table_lock:
                    if not table_done[0]:
                        table_thread.join()
                        if table_res[0] is not None:
                            ctx["table"] = table_res[0]
                        elif table_res[1] is not None:
                            ctx["table_error"] = table_res[1]
                        table_done[0] = True
            return ctx.get("table")
        ctx["_table_wait"] = _wait_table
    else:
        try:
            ctx["table"] = reap_process_table()
        except ReapRefused as refusal:
            ctx["table_error"] = str(refusal)
    listed, categories, reasons, reason_bytes, incomplete, seen = [], {}, {}, {}, [], set()
    pending, cached_jobs, last_done, cycle_done, handoff, fresh = [], 0, None, True, [], 0
    gone_paths, unknown_paths = 0, 0
    # Agent scratch is audited FIRST, within its own share of the budget: job worktrees (70 GB) used to be audited first and spend it all,
    # so 154 of 157 scratch folders reported 0 bytes and `audit-budget-exhausted`. A job's audit cannot be cut short mid-item, so only
    # the order keeps the share.
    scratch_deadline = started + budget * REAP_AUDIT_SCRATCH_SHARE
    ctx["hardDeadline"] = scratch_deadline + budget * 0.05  # scratch cannot spend the jobs' share: its sizes stop a hair past its own
    scratch_rows, scratch_report, listing = [], None, []
    if not only:
        with db() as conn:  # the tick's own listing keeps the cursor and the remembered proofs; the audit starts at that cursor and reads them
            stored = row(conn, "SELECT value FROM meta WHERE key=?", (AGENT_SCRATCH_CURSOR,))
            scratch_proofs = reap_scratch_proofs_load(conn)
            with reap_scratch_proofs_in(scratch_proofs):  # proves what it can within the audit's own budget: the first part, so the sizing after it has time too
                listing = reap_agent_scratch_items(time.monotonic() + max(0.0, scratch_deadline - time.monotonic()) * 0.6, after=stored["value"] if stored else None)
            if persist:
                if getattr(listing, "report", {}).get("cursor"):
                    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (AGENT_SCRATCH_CURSOR, listing.report["cursor"]))
                reap_scratch_proofs_store(conn, scratch_proofs, {os.path.basename(i["path"]) for i in listing})
        scratch_report = dict(getattr(listing, "report", None) or {})
        use_parallel_scratch = (len(listing) > 1
                                and reap_metadata_size is _REAP_METADATA_SIZE_ORIG
                                and reap_audit_item is _REAP_AUDIT_ITEM_ORIG)
        if use_parallel_scratch:
            results: list = [None] * len(listing)
            next_idx = [0]
            idx_lock = threading.Lock()
            worker_err: list = [None]
            parent_ceiling = getattr(REAP_PROBE, "ceiling", None)
            parent_cached = getattr(REAP_PROBE, "cachedProof", None)
            def _scratch_worker():
                REAP_PROBE.ceiling = parent_ceiling
                REAP_PROBE.cachedProof = parent_cached
                try:
                    while True:
                        with idx_lock:
                            if next_idx[0] >= len(listing) or worker_err[0] is not None:
                                return
                            n = next_idx[0]
                            next_idx[0] += 1
                        results[n] = reap_audit_item(listing[n], None, {**ctx, "git": {}}, scratch_deadline, len(listing) - n)
                except BaseException as exc:
                    with idx_lock:
                        if worker_err[0] is None:
                            worker_err[0] = exc
            workers = [threading.Thread(target=_scratch_worker, daemon=True) for _ in range(min(4, len(listing)))]
            for w in workers:
                w.start()
            for w in workers:
                w.join()
            if worker_err[0] is not None:
                raise worker_err[0]
            for audited in results:
                scratch_rows.append(audited)
                counted.append(audited)
                reap_bucket(categories, reasons, audited, reason_bytes)
        else:
            for n, item in enumerate(listing):
                audited = reap_audit_item(item, None, ctx, scratch_deadline, len(listing) - n)
                scratch_rows.append(audited)
                counted.append(audited)
                reap_bucket(categories, reasons, audited, reason_bytes)
    ctx["hardDeadline"] = ctx_hard
    if not only:  # the job audits keep their reserved share even when scratch ran over its own
        job_deadline = max(job_deadline, min(ctx_hard, time.monotonic() + budget * REAP_AUDIT_JOB_SHARE))
    with db() as conn, reap_blocker_scope(conn):
        jobs = rows(conn, "SELECT * FROM jobs WHERE id=?", (only,)) if only else rows(conn, "SELECT * FROM jobs ORDER BY id")
        known = {j["id"] for j in rows(conn, "SELECT id FROM jobs")}
        cursor = {} if only else reap_audit_cursor(conn)
        if after is None and persist:
            after = cursor.get("after") if isinstance(cursor.get("after"), str) else None
        if after:  # resume where the last pass stopped, then wrap round
            jobs = [j for j in jobs if j["id"] > after] + [j for j in jobs if j["id"] <= after]
        for job in jobs:
            entries, blocker, note = None, None, None
            if not only and fresh and time.monotonic() > job_deadline:  # at least one job per call, so a tiny budget still advances the cursor
                cycle_done = False
                cached = reap_audit_cached(conn, job)
                if cached is None:
                    pending.append(job["id"])
                    continue
                blocker, entries, note = cached.get("blocking"), [], cached
                for entry in [e for e in cached["entries"] if e["path"] not in seen]:
                    kept = reap_audit_revalidate(entry)
                    if kept is None:
                        gone_paths += 1
                    else:
                        if kept.get("state") != entry.get("state"):
                            unknown_paths += 1
                        entries.append(reap_audit_cached_retention(kept))
                cached_jobs += 1
            else:
                fresh += 1
                # the scans stop at the hard ceiling too, but never before a first look: a ceiling already passed (a tiny budget) made the scan
                # find nothing and the audit remember the job as having no items
                items, notes = reap_job_items(job, clones, deadline=max(time.monotonic() + REAP_AUDIT_SCAN_FLOOR, min(max(job_deadline, time.monotonic() + REAP_AUDIT_JOB_SECONDS), ctx_hard)))
                incomplete.extend(notes)
                items = [i for i in items if i["path"] not in seen]  # a clone named for two jobs is listed once
                seen.update(i["path"] for i in items)
                if not items:
                    last_done = job["id"]
                    if persist and not notes:   # a scan cut short proves nothing: never remember it as "no items"
                        reap_audit_remember(conn, job, None, [])
                    continue
                blocker = reap_job_blocker(conn, job, live_ids, live_idle)
                if not blocker and _reap_ctx_table(ctx) is None:
                    blocker = ctx.get("table_error") or "process-table-unavailable"
                item_deadline = min(max(job_deadline, time.monotonic() + REAP_AUDIT_JOB_SECONDS), ctx_hard)  # a job that was started is finished, up to the hard ceiling
                entries = [e for e in (reap_audit_item(item, blocker, ctx, item_deadline, len(items) - n) for n, item in enumerate(items)) if e["state"] != "gone"]
                reap_audit_net(entries, shared)
                if persist and not only:
                    reap_audit_remember(conn, job, blocker, entries)
                last_done = job["id"]
            if note is not None:
                seen.update(e["path"] for e in entries)
                entries = [{**e, "cached": True} for e in entries]
            if not entries:
                continue
            for e in entries:
                counted.append(e)
                reap_bucket(categories, reasons, e, reason_bytes)
            total = shared.total({e["path"]: e["bytes"] for e in entries})
            if (blocker or "").startswith("worker-terminal-still-open:"):
                handoff.append({**reap_terminal_handoff(job, blocker.split(":", 1)[1]), "bytes": total})
            listed.append({"job": job["id"], "status": job["status"], "title": whole_title(job["title"]), "blocking": blocker, "items": len(entries),
                           "bytes": total, "cached": note is not None or None,
                           "detail": entries if include_items else None})
        if persist and not only:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (REAP_AUDIT_CURSOR, json.dumps(
                {"after": None if cycle_done else last_done or after, "at": now(), "complete": cycle_done,
                 "completedAt": now() if cycle_done else cursor.get("completedAt"), "pending": len(pending),
                 # the next tick audit's budget multiplier: doubled while audits end incomplete (up to REAP_AUDIT_ESCALATE), reset when one completes
                 "budgetFactor": 1 if cycle_done else min(REAP_AUDIT_ESCALATE, max(1, int(cursor.get("budgetFactor") or 1) * 2))})))
    unowned_cache, unowned_clones = [], []
    if not only:
        try:
            unowned_cache = [e.name for e in os.scandir(reap_cache_root()) if re.match(r"^J-\d{4,5}$", e.name) and e.name not in known and e.is_dir(follow_symlinks=False)]
        except OSError:
            pass
        unowned_clones = [root for root, ids in clones if not any(i in known for i in ids)]
    listed.sort(key=lambda j: j["bytes"], reverse=True)
    releases = reap_release_candidates()
    release_rows = []
    for candidate in releases["candidates"]:
        entry = {"name": candidate["name"], "keep": candidate["keep"], "items": []}
        if not candidate["keep"]:
            for item in reap_release_items(candidate):
                audited = reap_audit_item(item, None, ctx, deadline)
                entry["items"].append(audited)
                counted.append(audited)
                reap_bucket(categories, reasons, audited, reason_bytes)
        release_rows.append(entry)
    if pending or cached_jobs:
        incomplete.append(f"audit budget of {budget}s reached: {len(pending)} job(s) not audited yet (pending, not blocked), {cached_jobs} shown from an earlier pass; "
                          "the next reap-status call and the tick resume at the persisted cursor")
    if gone_paths or unknown_paths:
        incomplete.append(f"cached audit: {gone_paths} path(s) are gone and {unknown_paths} path(s) could not be proved again "
                          "(unreadable, replaced, a link or below a retention marker now): none of them is counted as reapable")
    if table_thread is not None:
        table_thread.join()
    totals = reap_audit_totals(counted, categories, reason_bytes, shared)
    return {"metadataOnly": True, "deleted": 0, "at": iso(), "elapsedSeconds": round(time.monotonic() - started, 1), "dfFreeBytes": reap_free_bytes(),
            "summary": {"categories": categories, "unreapedBytes": totals["unreapedBytes"],
                        "unreapedBytesIsLowerBound": any(c.get("lowerBoundItems") for c in categories.values()),
                        "reapableBytes": totals["reapableBytes"],
                        "blockedByReason": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
                        "blockedBytesByReason": dict(sorted(reason_bytes.items(), key=lambda kv: -kv[1])),
                        "reasonActions": {k: reap_reason_action(k) for k in reasons},
                        "terminalHandoff": sorted(handoff, key=lambda h: -h["bytes"])[:40],
                        "audit": {"complete": cycle_done, "pendingJobs": len(pending), "pendingJobIds": pending[:20], "cachedJobs": cached_jobs,
                                  "cursorAfter": None if cycle_done else last_done or after},
                        "jobsWithArtifacts": len(listed), "unownedCacheDirs": len(unowned_cache), "unownedClones": len(unowned_clones)},
            "jobs": listed[:limit], "jobsOmitted": max(0, len(listed) - limit),
            "releases": {"installed": releases["installed"], "rollback": releases["rollback"], "candidates": release_rows},
            "agentScratch": scratch_rows if include_items else len(scratch_rows),
            "agentScratchListing": scratch_report,
            "agentScratchFiles": reap_scratch_files_due(reap_canon(reap_agent_scratch_root()))[1],
            "incomplete": incomplete}


def reap_audit_budget(persist: bool = False) -> int:
    """Seconds one audit may take when the caller names none: the policy key reapAuditSeconds (default 60). The tick's persisted audit
    multiplies it (2x per incomplete pass, up to 8x) while its previous audit ended incomplete, and returns to 1x once one completes. An
    explicit reap-status never escalates: a bare call has to return inside the shell's 120 s guard."""
    seconds = reap_policy().get("reapAuditSeconds", REAP_AUDIT_SECONDS)
    seconds = seconds if type(seconds) is int and seconds >= 1 else REAP_AUDIT_SECONDS
    if not persist:
        return min(seconds, REAP_AUDIT_SHELL_SECONDS)  # a bare reap-status returns inside the shell's 120 s guard, whatever the policy says (up to 3600)
    try:
        with db() as conn:
            factor = reap_audit_cursor(conn).get("budgetFactor", 1)
    except (HostError, OSError, sqlite3.Error):
        factor = 1
    factor = factor if type(factor) is int and 1 <= factor <= REAP_AUDIT_ESCALATE else 1
    return min(seconds * factor, REAP_AUDIT_MAX_SECONDS)  # the tick's own audit never exceeds the absolute ceiling, whatever the policy says


def tool_reap_status(params: dict) -> dict:
    after = params.get("after")
    if after is not None and not re.fullmatch(r"J-\d{4,5}", str(after)):
        raise HostError("after must be a job id such as J-0123 (the summary.audit.cursorAfter of the previous call)")
    asked = params.get("budgetSeconds")
    persisted = bool(getattr(REAP_AUDIT_PERSIST, "on", False))
    budget = max(1, int(asked)) if asked is not None else reap_audit_budget(persisted)
    if not persisted:
        budget = min(budget, REAP_AUDIT_SHELL_SECONDS)  # explicit or policy: only the tick's own audit may run longer (it has no shell guard)
    return reap_audit(params.get("job"), max(1, int(params.get("limit", 40))), bool(params.get("items")), budget, after=after)


def reap_quick_summary(conn) -> dict:
    """cleanup-status addition: how many finished jobs still hold artifacts. Names only, no sizing; reap-status has bytes."""
    clones, jobs, items = reap_clone_roots(), 0, 0
    for job in rows(conn, "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled')"):
        found, _ = reap_job_items(job, clones)
        jobs += 1 if found else 0
        items += len(found)
    return {"finishedJobsWithArtifacts": jobs, "artifactDirs": items, "autoReap": reap_policy().get("autoReap", False),
            "note": f"sizes and blocking reasons: {REAP_CLI} reap-status"}
# <<< trimreaper core <<<
