# Safety model

Job, scratch, archive and release sweeps remove folders through `reap_item` in `src/trimreaper/core.py`.
Each folder passes all of these gates, in this order, or it is kept and the first failing gate is recorded as the reason.
Other removal paths, including `clean`, have their checks listed below.

Terms used below: the **reap home** is the home folder TrimReaper works below (`home` in the config, your home by
default). A **job** is a unit of agent work recorded with `trimreaper job add`. A job **settles** for 15 minutes after it
finishes, in case it is resumed. A **build queue** is any tool that takes a per-project lock file before it builds
(`buildQueueStateDir`); TrimReaper takes the same lock, so it never removes output a build is writing.

1. **One owner.** Only one removing process holds the cleanup journal lock
   (`<reap home>/.local/state/trimreaper/cleanup/disk-cleanup.lock`). A previous run that stopped part-way blocks the next
   until someone acknowledges it (below). While the lock is held, its holder and age are unknown and owner status cannot be
   inspected; after release, inspect `trimreaper owner status` and the handoff and receipts before retrying.
2. **Retention.** Only the `disposable` class is ever removed. It comes from a `.ut-retention-disposable` marker on the
   folder, or is derived in a few named cases: build output in a finished job's clone, a tool cache (valid
   `CACHEDIR.TAG`), an expired clone or scratch folder. A separate `markedEvidenceExpiryDays` (5) rule also derives disposable for marked job-cache children strictly after terminal completion plus that window, only with a surviving regular, owned, non-empty `report.md`. Reports, summary/outcome, handoffs, receipts, customer, release/runtime/rollback and protected-archive material stay. A name is a class: a record in any position, a camelCase name, a retained class (customer, release, runtime, rollback, credential, secret, signing, entitlement, keychain, provisioning, certificate, token, key, cloud or OAuth material) and a key, certificate or profile extension are all retained, and a folder holding such a name anywhere below it is kept whole, because a job cache subdirectory is removed as a unit. An evidence marker on the job root may expire its bulky children but the root and marker stay. Other preserving markers still win.
   A preserving marker keeps the whole folder: every parent of an item, up to and including your home (the volume's root for a
   path outside home, never beyond its mount point), is read when the item is listed, in a dry run, and again, with the item's own
   marker, right before the first byte goes. After the last process probe the whole retention question is asked again, and the
   markers on the item and above it must be exactly those that allowed the removal: one that came, went or was replaced since
   keeps the item (`retention-changed`). A marker that appears inside the folder during the removal stops it there. A `disposable`
   marker, a cache tag or an expired window further down never outranks it. A parent that cannot be listed, several markers in one
   folder, an unknown label or a marker that is not a plain file of yours count as a preserving marker. The result names the
   folder in `retentionFrom`. The same check guards linked worktrees and their repository entries (a marked main repository keeps the
   worktree, its entry and the pin of a thin archive), loose temp files, evidence files, superseded archives and unfinished archive
   staging folders, `gzip` originals, and the orphans, partial copies and dangling links of `offload`, which are kept by a marker on either
   side: the overflow volume or the path in home. A marked tool cache or a marked home folder means the tool is not run. Moving a
   folder to the overflow volume is not a removal: its verified copy stays readable at the same path.
3. **Boundary.** The path is canonical, inside a configured root, named for the job that owns it, and below no protected
   name. The root is never your home, a system folder, or anything that encloses one.
4. **Fence.** Device and inode of the root and of every folder down to the item are recorded. The removal re-opens that
   chain with `O_NOFOLLOW` and stops at any difference, so a folder swapped for a symlink is never followed.
5. **Authority.** The job store is asked fresh: every job named by the folder is finished, and no unfinished job declares
   the folder or waits on its owner. Asked again before the removal and after any archive. Independent scratch tasks and
   release-evidence versions are checked at their own path, not their shared collection root. Exact, descendant and ancestor
   claims (cwd, worktrees and machine-recorded paths), including parked jobs, preserve them; a sibling's claim does not.
6. **Producer locks.** A build queue's per-project locks and Cargo's build locks are taken and held through the removal.
7. **Protected scan.** A names-only walk refuses on `.env*`, `.dev.vars*`, `.wrangler`, `.vercel`, a nested repository,
   a bare git folder, a second retention marker or another volume. Protected entries are never stat'ed, opened or entered.
   Immutable, no-unlink and restricted filesystem flags also refuse before removal; they are never cleared. Two protected-name exceptions, both for a whole expired clone: env templates git tracks (`.env.example` ...), which the remote also
   holds, go with it; and under `cloneProtectedCopies: "remove"` the protected copies are read once into an owner-only
   archive (`protected.tar.gz`), then go with it. With the separate `agentScratchProtectedCopies: "archive"` rule,
   an expired top-level agent-scratch task can also go after its protected material has been archived and verified
   owner-only. That exception is never valid for job caches; its protected-copy archives never expire automatically.
8. **Git proofs.** For build output: git ignores it (or it is an unignored `.astro` that holds Astro's own cache files) and tracks nothing in it. Uncommitted or
   stashed tracked work, and an unpushed HEAD, are the clone's business, not its output's: they do not preserve build output that
   rebuilds from the source that stays, and the folder is still proved free of tracked files, matched case-insensitively against the index (a tracked file inside is refused even
   when `--assume-unchanged` or `--skip-worktree` hides it from `git status`). The clean, stash-free and pushed proofs still gate
   `dist` and every whole-clone removal, except `dist` of a worktree in a job's cache folder and of a scratch checkout (0.20.2: git-ignored
   and tracked-free, as for the other derived dirs).
   For a whole clone: every branch, reflog entry and unreachable commit is on a remote, there are no tags or other refs,
   no linked worktree depends on it, and every ignored file is known build output. Git runs with hooks, fsmonitor,
   includes, filters and global config disabled. Repository config that could run a program is refused before git reads it.
   Probes bind the exact gated Git directory, resolving linked worktree and submodule `.git` files, rather than discovering
   an enclosing repository. Checkout paths are made absolute before Git changes directory. The `.git` entry, its resolved
   Git directory and any `commondir` pointer and directory must belong to the running uid; otherwise the gate refuses
   with `git-error:unsafe-metadata:foreign-owner`, even though explicit `--git-dir` bypasses Git's own ownership check.
9. **Size.** Bounded metadata walk; an incomplete size refuses (and the next pass gets twice the budget). Hard links count once,
   and so do pure APFS clones inside the item (same clone id, asked only for files over 4 KiB of an already seen size). Each item
   shows its own full size; a total over several items counts what they share once, so it can be below the sum of its items.
10. **Plan receipt.** A complete JSON line is appended and flushed to disk (`F_FULLFSYNC` on macOS) before anything goes.
    If it cannot be written, nothing is removed.
11. **No process.** `lsof` and `ps` are probed fresh: an open file, a working directory or a command line inside the
    folder keeps it. The escapes `lsof` prints (`\n`, `^A`, `\xc3`) are undone. A name that can be read in two ways counts for both;
    one with too many readings refuses the pass (`probe-failed:lsof-name-undecodable`). A command line is searched for the folder's
    name in every form `ps` can print it, and as it is, so text that looks like an escape (`LLVM-18`) still matches.
    The name also counts right after an option or punctuation (`-I/path`, `(cd /path)`, `>/path/file`, a backquote, a comma).
12. **Archive** (expired folders with unsaved work): bundle, files and manifest are written, read back and verified, then
    the folder is checked again for any change since.
13. **Last look.** Identity, protected scan, retention and authority are checked once more, retention and authority again after the
    final process probe.
14. **Removal.** Descriptor-relative, never following a symlink, never crossing a volume, stopping at any protected name or
    `.git` that appeared since the scan. A read-only folder is made writable only once nothing in it stops the removal, and gets its
    mode back when the removal stops inside it or the emptied folder cannot go.
15. **After.** The identities of protected files next to the item are re-taken. Any difference stops the whole sweep.
    The result receipt is written while the locks are still held.

## The escalation ladder and the steady pass

`trimreaper clean` stops at its low watermark. When the routine rules cannot reach it, `clean_pass` climbs six rungs ([cleanup reference](USAGE.md#when-the-routine-rules-are-not-enough-the-escalation-ladder)), re-planning with each rung's windows, and stops at the first rung that reaches the goal. The rungs change
**windows** (how long a repository, a worktree or a finished job has been quiet) and, for regenerable output only, which git
proofs are needed (`ignored` and `untracked`, not `clean`, `pushed` and a stash-free repository, because output git ignores and
tracks nothing of is not unsaved work). They never change what protects work or secrets. On every rung:

- a starting or running job's folder, a folder a job declares, a folder a process has open or is working in, and any folder
  whose live-job state cannot be read are kept;
- `.env*`, `.dev.vars*`, `.wrangler` and `.vercel` are never entered, read, archived or removed; a worktree or job folder holding
  one is kept whole;
- a retention marker other than `disposable`, a key or certificate name, a release artifact (`dist` and `build` holding an installer,
  disk image, package or archive stay), another user's file and a primary clone's own source are kept;
- a window the operator set to `0` stays off, and an override can only shorten a window;
- the disk measurement must show the goal unmet: an unknown measurement escalates nothing.

Only rung 5 removes work no remote holds, and only after the engine's archive: commits in a git bundle verified in an empty
repository, files in a tar read back against a SHA-256 manifest, the archive stamped as the only copy before the first byte goes, the
worktree compared with the archive again, and a second look at every gate. A failed or stale archive, a protected name or a
nested repository keeps the worktree. Archives of non-job worktrees live in `<archiveRoot>/clean-worktrees/` and do not expire by
themselves unless the operator sets `cleanWorktreeArchiveExpiryDays` (default `0`, never). Then one expires that many days after
the LATER of its sole-copy time and the first deleting pass that counted it (`expiry-clock.json`), so turning the key on never
removes an old archive at once, and never while its worktree exists. A job clone's archive follows `archiveExpiryDays` as before.
The emergency window (`cleanEmergencyPercent`) never applies to the archive-then-remove rung or to pinned inputs.

The job rungs call the job reaper's own removal (`reap_sweep`: every gate in the list above) with shorter windows through
`reap_escalated`; they only differ from a tick in not stopping after two jobs. `reap_pin_released` is the one place a
pin ends: a done, failed or cancelled job never pins, and while a rung runs an interrupted job stops pinning
`cleanEscalatePinnedHours` after a verified interruption clock; a parked, blocked, queued, approved or running job always does.

The steady pass (`cleanSteady*`) is the same machinery with one rung: repository output idle three days and job artifacts finished
two days. It also runs deduplication, configured log compression and tagged-cache cleanup in the job cache,
agent scratch and user temp folder. It does not run tool cleaners or remove worktrees or ordinary temp folders.

**Refused removals.** A folder the filesystem will not release is kept with its cause and remembered for a day (`meta` keys
`clean:refused:*`, dropped when stale), unless it becomes a different object. Before removal, an agent-leftover folder holding an
entry whose macOS ACL denies delete is kept as `filesystem-protected-acl:<entry>`; a removal that still meets such an ACL reports
`removal-error:PermissionError:acl-deny-delete:<entry>`. The ACL itself is never cleared. A refusal is a *kept* item with a reason,
not an error; only a removal that started and did not finish, or changed protected state, is an error and stops the sweep.

## The metadata-only audit

`trimreaper status --items` removes nothing and takes no lock it would have to create. When a sizing pass runs out of budget,
the jobs it did not reach are shown from an earlier pass, marked `cached`. That view is a hint, never an authority: every path
in it is proved again, metadata only, before it can count as reapable. A path that is gone counts for nothing; a path that
cannot be read, that was replaced, that is a link now or that a retention marker on it or above it keeps by now, is kept, is never
reported as reapable and is never sized again. The
revalidation reads no content, enters no folder and spends no sizing budget. No removal gate changes: the audit never
authorizes a removal, and every removal is proved again, freshly, by the reaper itself.

A cached entry also keeps the identity its retention comes from (the owner, the root it sits in and the class), and the cached
listing re-derives retention from that identity, so a clock that moves inside the cache window - a job's `finished_at` passing
`evidenceExpiryDays` - cannot keep a folder shown as `retention-preserved:unmarked` while a fresh pass derives `disposable`.
A stored hold that no longer holds is kept and renamed `audit-retention-changed`; it is never promoted to reapable from the
cache. That re-derivation is bounded work: a whole-folder candidate is proved by its names only, under a name-scan deadline of
two seconds for one stored hold and ten for a whole listing, and a hold the budget did not reach keeps its stored answer. A
scan that runs out of time keeps the folder (it may be relabelled to the hold that stopped it, `retention-preserved:ambiguous`,
never to a disposable answer), so a listing can never turn a partial scan into a reapable one. The record carries a shape version, and a
record of another shape is never read: that job is reported pending and audited afresh rather than shown with a verdict nothing
on hand can re-derive.

## Agent scratch: the idle proof

Plain files lying directly in `scratchRoot` follow the same window: the later of mtime and ctime must be older than
`evidenceExpiryDays`. They are removed in batches after one fresh look at the running programs; each file's identity, size
and times are compared again right before the unlink, and the plan is in the receipts before the first file goes.

An agent-scratch folder (`scratchRoot/<task>`) is disposable only when its own idle proof says so: nothing in it changed
within `evidenceExpiryDays`. A marker decides as it does everywhere else: a folder marked `disposable` is disposable
whatever the proof says (every other gate - claims, protected leaves, git, locks - still runs), and a folder marked
anything else is kept.

The proof covers the whole tree. The walk is descriptor-relative end to end: the folder is opened with no symlink in any
component, every child directory is opened with `O_NOFOLLOW` and compared with the `lstat` that chose it, so a directory
swapped for a link is never entered, and a link is never followed. It reads the later of mtime and ctime for the root
and every entry. A copy with preserved modification times and a metadata-only change therefore restart the quiet window.
A mount root or an entry on another device keeps the folder as `idle-mountpoint`, before it is entered or counted.
By default a protected name (`.env*`, `.dev.vars*`, `.wrangler`, `.vercel`) is named but never stat'ed, opened or entered,
and it keeps the folder. The explicit `agentScratchProtectedCopies: "archive"` exception covers only a canonical
`scratchRoot/<task>` outside job-cache and archive roots. Its idle proof also checks protected descendants' mtime and ctime,
within the same budget and no-follow fence: a recent change there keeps the task. Preserving markers and filesystem
flags still refuse removal. Once all other gates pass, every protected file is saved into a private, verified
`protected.tar.gz` before the task goes, including files outside a repository and inside dependency output. A fresh
post-archive tree comparison and the final authority/process checks still run. At unlink, each protected file must still
match the exact archived identity and bytes; newly appeared or changed protected material stops removal. A missing,
failed, oversized or stale archive keeps the task. Scratch protected-copy archives never expire automatically, so removal
cannot destroy the only copy of protected material. A dry run only plans the archive and does not create it.

The walk is bounded per folder, and the bound is on the record. `agentScratchIdleMaxEntries` (3000000) limits how many entries
one folder's walk may list, `agentScratchIdleMaxBytes` (0: no byte bound) how many bytes it may see, and
`agentScratchIdleMaxSeconds` (60) how long one walk may take; the walk also stops at the reaper's own depth cap (128
levels). A walk that runs out of its budget is not idle: the folder is kept, and the receipt records the reason, the
entries and bytes the walk spent, the seconds it took and the budget it had. A budget stop can hide a protected name or
a recent change further on, so raising the budget can turn `idle-budget-exceeded` into `idle-protected-leaf`. A budget
that cannot be read fails closed: it becomes the strictest value there is, never a more permissive one. The walk's own
failures keep a folder that would otherwise be idle: an entry it cannot read, a root that is not a folder, a root that
was swapped under the walk, a tree deeper than the walk may go, and expiry turned off. The sizing walk that follows a
successful proof may spend up to eight times the size budget before it gives up (`reap_size_plan`), so a visit is bounded
by the rule, not by the byte budget alone. The proof is taken again before the removal, and a folder that changed in
between is kept.

An unmarked folder kept by its idle proof names why (`idle-recent-change`, `idle-budget-exceeded`,
`idle-budget-time-exceeded`, `idle-budget-bytes-exceeded`, `idle-unreadable`, `idle-protected-leaf`, `idle-too-deep`,
`idle-expiry-off`, `idle-mountpoint`); a folder kept by another gate (a marker, a claim, a git proof) carries that gate's own reason. A
scratch folder whose last proof stops on a budget is refused by that budget reason (`idle-budget-time-exceeded`); any
other change at that final look is refused as `retention-changed`, and the folder goes on the next pass. A folder kept
by any other class's gate is refused as `retention-changed` too.

A folder marked `disposable` should be marked when the work is done, not when the folder is created: the marker makes
the folder disposable whatever the proof says.

The whole-root listing shares the caller's budget: every folder's walk gets what is left. Its proof travels with the
item so the pass does not walk retained or unchecked folders again. A folder not checked in time stays with a named
budget reason (a marker still decides); later passes give other folders a turn, because the listing resumes after the
last folder it reached. The listing proof is only a discovery hint: removal still requires a fresh whole-tree proof, and
a forged or stale hint cannot authorize deletion.

The listing's budget bounds the discovery, not the sweep. Every folder the listing did reach is visited in that pass,
and each visit carries its own per-folder budget (`agentScratchIdleMaxSeconds`), so a folder behind an expensive or
refused sibling is not starved by the pass that asked for it. A visit spends at most two whole-tree proofs (the retention
re-derived at the gate, and again immediately before the removal) and one sizing walk; the last proof gets the whole
per-folder budget rather than what the first one left of it. A caller that hands in its own `idleDeadline` can shorten a
proof, and a shortened proof only keeps a folder.

A caller-supplied absolute idle deadline is shared by every later re-proof, without resetting its clock. Directory-name
enumeration checks the walk deadline too, including empty folders. These are cooperative bounds on idle-proof work,
not hard interruptions of filesystem calls or deadlines for the separate git, process, receipt and removal gates.

`idleProof.newest` is the newest change time observed: `max(st_mtime, st_ctime)`, not mtime alone. The OS sets ctime;
copy and archive tools cannot restore an old one. Metadata changes can only keep a folder longer than an mtime-only
rule would. This is a quiet-window proof, not indefinite retention: use `trimreaper mark <folder> evidence` when needed.
Tests synthesize old ctimes for unchanged fixture identities; production has no clock or stat-backdating switch.

## Unsaved git work in idle scratch (`unsavedArchiveDays`)

An agent-scratch folder (or a finished job's cache folder) used to be kept for good when its only blocker was unsaved git work:
a dirty or untracked file, a commit no remote holds, a stash, a linked worktree inside it, or a bare repository nested in it
(`unproved-git-dir`). Now such a folder quiet for `unsavedArchiveDays` (7, shorter than the `evidenceExpiryDays` idle window) goes
through the same gates and then the engine's archive: `reap_item` takes the shorter proof (`idleProof.unsavedIdle`), derives
`disposable` for that window only, and **keeps the folder as `idle-recent-change` unless unsaved git work is what is left**, so a
folder with nothing unsaved still waits for the longer window. The archive is the one every job folder gets (a git bundle verified in
an empty repository, a files tar read back against a SHA-256 manifest, stamped as the only copy before the first byte goes, the tree
compared again, a last look at every gate), written to `<archiveRoot>/scratch-unsaved/`. It carries no protected-copy marker, so it
follows `archiveExpiryDays` from the removal; the protected-only archive of `agentScratchProtectedCopies: "archive"` is a different
route and still never expires (the unsaved route is off while that policy is on). What stays unchanged: protected names (`.env*`,
`.dev.vars*`, `.wrangler`, `.vercel`) keep the folder whole and are never entered, a job claim, an open handle or a process keeps it,
the cleanup-owner lock, receipts and canonical boundaries apply, and `unsavedArchiveDays: 0` or `cloneArchive: "keep"` keeps the folder.
A linked worktree inside the folder has its HEAD (and reflog tips) bundled; after the removal its main repository forgets exactly that
worktree entry (`reap_worktree_forget`: the entry whose `gitdir` names the removed folder, never `git worktree prune`) so it is left
with no dangling worktree, and the branch stays there. That forgetting is skipped, and the folder kept as `worktree-main-busy:<why>`
(checked before the archive, again before the removal, and by `reap_worktree_forget` itself), while the main repository has an
`index.lock` or is in the middle of a rebase, merge, cherry-pick, revert or bisect. A stray Git directory (`.git-backup`) is archived
as its raw files, byte for byte, **always**: they stay in `files.tar.gz`. It is also bundled with `git bundle create --all` and read
back in an empty repository with every ref's commit a bundle head, but that bundle is only an extra, verified copy, because a bundle
leaves out older stash entries (the `refs/stash` reflog), submodule repositories under `modules/`, LFS objects under `lfs/objects`,
`worktrees/`, config and remotes, hooks, `info/exclude` and dangling commits. A Git directory with a `commondir` file is never
bundled (git would bundle the repository the file points to): it is archived as raw files only, as is one git cannot read safely
(unsafe config, alternates, grafts), with no ref, or that fails to verify. A main repository with live linked worktrees outside the folder (`linked-worktrees:<n>`) still keeps it.
As for a job folder, the archive saves what git does not hold in each repository (and every stray Git directory). Because this route
removes the folder at `unsavedArchiveDays`, before the evidence window, it also copies the files that belong to no repository (notes, a
non-git copy beside a dirty repository), except regenerable output (`node_modules`, `dist`, caches...) and protected names, which
stay as before; the manifest counts them (`looseFiles`) and they restore from `files.tar.gz` like the rest. They count against the
same size and file-count bounds as everything else: when they push the archive over a bound the folder is kept as
`archive-too-large:...:with-<n>-files-outside-every-repository` and waits for the evidence window. A folder with nothing unsaved is
not archived and keeps the longer window.

## Interrupted jobs (`interruptedExpiryDays`)

An `interrupted` job with a continuation chain that finished already aged like a finished job. One nothing continues (no
`interrupt-heir:` record, no accepted successor, no job resumed from it) never did. After `interruptedExpiryDays` (7) from its
**verified** interruption clock (the job's own record or the matching `job.interrupted` event, never an unrelated clock) it is treated
like a failed job by `reap_chain_clock`: its scratch ages by the evidence window, its clone by the clone window, archived first when it
holds unsaved work. A continuation or successor that is still live, a record that cannot be read, a missing job, an unproved
interruption, a live worker terminal and `0` keep everything as before. A pin on its folders by another unfinished job (a job waiting on
it) is unchanged; `reap_pin_released` still ends only for a finished job or inside a ladder rung.

## The resumable scratch listing

The listing of the agent-scratch root has a total budget (20 s). It keeps a cursor (`meta` key `reaper:agent-scratch-cursor`: the last
folder before the first one the pass could not reach, so that one is next) and starts behind it, wrapping. It also remembers each
folder's idle proof (`meta` key `reaper:agent-scratch-proofs`) keyed by the folder's device, inode and ctime, with the time taken and
the windows it was taken for. A remembered proof is reused only while all of those still match, it is younger than three days, it says
something lasting (idle, recent change, protected leaf, entry or byte budget, depth, mount; never a time-out or an unreadable entry), and a
`recent-change` is reused only while the change it named is still inside the shortest window. A folder's ctime does not move when a file
deeper in it changes, so the remembered proof is a **hint that only orders and informs**: the listing takes it once at listing time, and
the removal (`reap_item_retention` at the gate, again at the last look) walks the folder afresh, so a stale hint can keep a folder a
little longer but can never remove one. A dry run proves afresh and writes nothing; `reap-status` starts at the cursor, reads the remembered proofs and writes nothing (its
tick-driven sizing pass writes both); the tick's and `reap --scratch`'s deleting passes write both. The result names `listing.cursor` and `listing.unproved` (folders the pass could not reach: `audit-budget-exhausted` in the
audit, `idle-budget-time-exceeded` with `listing-budget-exhausted` in a receipt), so "never proved" is visible, and every folder is proved
within a few passes.

## Thin archive bundles (`archiveBundleMode`)

By default an archive bundle is self-contained. With `thin-local`, the bundle of a **linked worktree** excludes every object reachable
from the default remote branch of its repository (`refs/remotes/<remote>/HEAD`'s target, else `main`/`master`) that the persistent main
repository also holds. The main repository is the worktree's common git directory and must be a real repository of the running user
(not a link), outside the folder being archived and outside every root the reaper removes from (job-cache, scratch, archive, a
job-named clone). The manifest records the prerequisite commits (read from the bundle header), the main repository's path, the base ref
and commit. Verification is `git bundle verify` run **inside the main repository** (a missing prerequisite fails there), plus a check
that every saved tip is reachable from the bundle heads or the base. A missing or unreadable main repository, one inside a reaped root,
a default branch it cannot find, a base the main repository lacks or any failed step writes the self-contained bundle instead
(`thinFallback` in the manifest says why). **The trade-off:** a thin bundle cannot be restored without that main repository (an empty
repository fails its `git bundle verify`), and the archive survives only as long as the main repository does.

**The pin.** Prerequisites alone are not enough: if upstream force-pushes and the main repository later prunes and collects garbage,
the base commits could vanish and the bundle would never restore. So every thin bundle pins its prerequisite commits in the main
repository with one ref, `refs/trimreaper/thin/<archive-id>` (a commit with an empty tree whose parents are exactly the
prerequisites), written last, after the bundle verified, and read back (the ref exists, names that commit, every prerequisite is
reachable from it) before the archive is accepted. The manifest records it (`thin.pinRef`, `thin.pinCommit`). If the ref cannot be
written or verified, the bundle is self-contained instead (`thinFallback`). A failed archive removes its own pins; an archive is reused
(same folder, same fingerprint) only while its pin still stands. The pin ends when the archive does: the expiry of its archive
(`reap --archives`, the tick) removes it after the archive folder is gone, and so does the supersession of an older archive of the same
clone by a newer verified one. A removal that fails keeps the pin, which only keeps history alive longer. **Never-expiring archives are
never thin**: with `archiveExpiryDays` 0, a clean-pass archive while `cleanWorktreeArchiveExpiryDays` is 0, or a protected-copy
scratch archive (which never expires), the bundle is self-contained (`thinFallback: thin-forbidden:never-expires:...`), because its
pin could never be released. Thin archives written before pins existed have none; they stay as unprotected as they were.

## Narrow exact-output route

`job-derived-output` still uses `reap_item`, receipts, descriptor removal and all final checks. Unlike a source-root
sweep it can reclaim only a named `target` or `node_modules` whose producer registry matches the source/output
identities. The owner must be settled and terminal; an interrupted owner needs a verified interruption clock. Every
live exact/descendant output claim is checked, including machine-recorded path claims. A continuation's source-root
claim alone is not an output claim. Producer and Cargo locks cover all proofs and removal.

Git must prove in-repository output ignored and untracked; source need not be clean or pushed because no source is
removed. Detached cache output instead requires safe source Git metadata and producer association. A source-only cwd
may remain, but output handles, source non-cwd handles, unknown builders, protected names and preserving retention
markers still refuse. A release-bearing target without an explicit disposable output marker stays. Legacy or unmanaged
outputs without producer proof stay. See [EMBEDDING.md](EMBEDDING.md#exact-terminal-job-outputs) for the cooperative
producer contract; this is not an OS sandbox against a writer that deliberately bypasses the queue.

## Removals outside `reap_item`

These also remove files, each with its own checks:

- **`trimreaper clean`** holds the same single-owner lock and writes a plan receipt before and a result receipt after
  every action.
  - A tool cache is cleaned only by its own tool, run from the home folder, and only when no process of that tool runs
    (checked again right before the command). TrimReaper does not delete inside it. Docker is touched only on a local
    socket; Homebrew runs with `HOMEBREW_NO_AUTOREMOVE`.
  - A Cargo registry or Xcode DerivedData folder goes through the same fence, protected scan (no `.env*`, `.wrangler`,
    `.vercel`, nested repository or retention marker other than `disposable`), fresh `lsof`/`ps` probe and
    descriptor-relative removal as a job folder, with the identities of protected names beside it re-taken afterwards. A
    retention marker on the cache root or anywhere inside the folder keeps it.
  - An agent worktree passes, in order: unlocked; not a job clone the job reaper owns (a `*-jNNNN*` or `*-J-NNNN*`
    folder directly in a clone base; a job-named worktree anywhere else is judged here); its parent may be a removal
    root; no retention marker but `disposable`; `worktreeIdleDays` without a change, read from the HEAD file, the
    timestamp of the HEAD reflog's last complete entry and the later of mtime and ctime of every working-tree file and
    folder (build output, caches and protected names skipped; no link followed; same device only; bounded by entries and
    time, and an unprovable walk keeps the folder with a named reason). The git index and the reflog file's mtime are
    never read: `git status` and `git gc` rewrite them without anyone working. When the folder's own name gives only
    jobs that finished `cloneExpiryDays` ago, whose job-reaper blocker clears and whose continuation and successor chain
    has ended, the quiet period is 6 hours instead; no unfinished job declares it or a folder in or
    around it; the protected scan; it is still exactly the linked worktree its repository records (a `.git` file naming
    `<repo>/.git/worktrees/<n>`, whose `gitdir` names the folder back, and git agrees), so a full repository standing at
    an old worktree path is never removed; no lock file now; the engine's closed clean check (no index flag that hides
    an edit, no tracked change, no untracked file); every ignored file known build output; every commit in its HEAD and
    a readable HEAD reflog contained in a branch, tag or remote-tracking ref; and, last, no process uses it. The removal
    re-runs all of them with fresh probes, then removes the folder through the fence and makes its repository forget
    exactly that worktree (never `git worktree prune`). The branch is never deleted.
  - A worktree whose folder is gone is forgotten only when the folder is still gone, its entry is 30 days old and
    unlocked, the folder's parent exists (an empty mount point passes this, as in the engine's archive rule) and the
    commit check passes.
  - Repository dependencies and Rust debug/incremental output must be ignored and untracked, in a repository whose Git state is clean (including hidden index changes) and whose HEAD is already held by a remote. A stash does not preserve this ignored, untracked output; it remains in Git metadata. An enclosing retention marker other than `disposable`, or a running job that owns the project, keeps the output. Collection-root working directories such as the home or code folder do not name a project. Actual removal holds the canonical build-queue project lock, creating it if needed, plus existing Cargo locks for Rust, through the fresh Git, retention, process and boundary checks and result receipt. Release artifacts stay.
  - Older Playwright builds may be removed when a newer build of that same browser exists, no Playwright install registered in the cache's `.links` lists the old one (checked again just before removal), it is at least an hour old and no process uses it. Models, Docker's disk image and local snapshots are only measured.

- **Evidence expiry** (`reap --job ... --expire-evidence`, and `tick`) unlinks old screenshots, recordings, traces and
  logs one file at a time. It holds the same owner lock and job authority, writes plan and result receipts, records each
  file's name and SHA-256 in `evidence-expired.jsonl` first, rechecks ancestor retention markers and protected names before unlink, and skips any folder holding a marker, `.git`, a protected
  name or a tool cache, except report-backed evidence markers past the separate five-day window. Bulky marked folders use `reap_item`, not the file-unlink route: shared build-queue and discovered Cargo locks, all Git/archive proofs, protected scans and fresh claims/process checks still apply. Retained record names stop a whole-folder removal, including if they appear during removal. Marked expiry never uses the protected-template exception. Automatic scans retry marker-preserved folders hourly.
- **Its own leftovers**, without receipts: a `.partial-*` staging folder of an archive that crashed more than a day ago;
  older archives of the same clone once a newer one verified (never one that is already the only copy), and their thin-bundle pins
  (`refs/trimreaper/thin/<archive-id>` in the main repository); and a removed linked worktree's entry in its main repository
  (`.git/worktrees/<name>`, only when it points at the folder just removed, is not locked, and the main repository has no
  `index.lock` and is not mid-rebase or mid-merge).

## What it cannot detect

- A protected file's identity is its own metadata (type, device, inode, mode, links, size, times). TrimReaper never reads
  inside a protected folder next to the item it removes, so a change deep inside one is not seen; nothing inside it is
  removed either (the two whole-clone exceptions above aside).
- Git config is checked before and after each git call. A config rewritten during a call is detected afterwards, and that
  answer is thrown away, but git may already have read it.
- In-use detection is a snapshot. A process that starts working in a folder after the final probe and before the
  removal finishes is not seen. The window is short: the removal follows the last probe directly.
- Linux is not tested. The code uses `O_NOFOLLOW_ANY` and `F_FULLFSYNC` where available and falls back to `O_NOFOLLOW`
  and `fsync`.

## Acknowledging a stopped run

`trimreaper owner status` shows the last run's `phase` and its token, `expectedRun`. Phases `none`, `finished` and
`acknowledged` need nothing. Any other phase blocks every later run until it is acknowledged: `started` (a run that
never ended), `interrupted`, `stopped`, or a damaged journal (`fragment`, `invalid`, `compaction-incomplete`):

1. Read that run's receipts in `stateDir/reaper/`.
2. Write a report file: a regular file you own, mode `0600`, one link, at most 64 KiB, at an absolute path with no `..`,
   no symlink and no protected name in it, containing these lines:

```
Cleanup owner run: <expectedRun>
Receipts reviewed: yes
Unresolved paths preserved: yes
Deleted paths: <list or none>
Retained paths: <list or none>
Receipt references: <receipt file and lines>
Active consumers: <processes still using any path, or none>
Next safe step: <what happens next>
```

3. Run `trimreaper owner acknowledge --run <expectedRun> --evidence <absolute path of the report>`.

The journal grows by a few lines per run. Past 4 MiB it is archived and shrunk automatically; `trimreaper owner compact
--run <expectedRun>` does it by hand for a settled journal.

## Tagged caches and nested job output (0.15.0)

The clean pass removes a folder that declares itself a cache with a valid `CACHEDIR.TAG` (the exact signature line of the Cache
Directory Tagging specification) only when: it is a real directory this user owns; it neither contains nor sits inside a
protected name; it is not inside a release root and holds no release-like artifact within eight levels; git tracks nothing in
it; no running or starting job names or declares it; no Rust build tool is running; no process has its cwd or an open file
inside (checked again right before removal); and an idle walk that reads the later of mtime and ctime finds nothing changed
within `taggedCacheIdleHours`. A walk that runs out of budget keeps the folder and says why. Removal holds the folder's own
Cargo locks when present and goes through the guarded removal with receipts. Dependency output nested inside a job folder
follows the same git proofs as a repository's own output, after six idle hours, for jobs that are no longer live.

Thin-bundle pins are kept on the safe side: a pin written for an archive that a crash then left unaccepted, or for an archive
deleted by hand, is not released automatically, so that history stays in the main repository until the pin
(`refs/trimreaper/thin/<archive-id>`) is removed by hand. A mirror push publishes these refs; exclude `refs/trimreaper/*` from
mirrors. A clean, pushed linked worktree is removed only while its main repository is idle (no index lock, rebase, merge,
cherry-pick, revert, bisect or sequencer state), so its worktree entry is always forgotten with it.

## Offload: a folder in use stays on the internal disk (0.19.8)

`offload` moves a cold folder to an external drive and leaves a symlink. "Cold" used to mean three things: no job that
owns it is live, nothing inside changed for `quietMinutes`, and no process has it open right now. A release has pauses
longer than that: on 2026-11-15 a release's worktree, its build folders and its finished artifacts moved to the drive an
hour after its tests passed, and the packaging step that came next refused to build from another volume. A pause is not
the end of the work, so the folder itself is now read for signs of work, with no marker for anyone to remember:

- **Git work in progress** (`git-dirty`, `git-unpushed`). Every git repository or worktree inside the folder (up to 50)
  is checked with the cleaner's fenced git probes, which take no locks and never rewrite the index. It stays if it has
  uncommitted or untracked changes (ignored build output does not count), if its checked-out branch has commits its
  upstream lacks, or if that branch has no upstream on a remote (never pushed, or its remote branch was deleted). A detached
  HEAD stays unless a remote holds it. A repository whose state cannot be proved (a git error, unsafe metadata) stays
  too: `git-dirty:unproven:<cause>`. A clean, fully pushed worktree may still move.
- **Recent reads** (`read-within-Nmin`). A file read within the quiet time counts as use, not only one written. This
  needs the volume to record access times: TrimReaper reads the volume's mount options and trusts access times unless it
  is mounted `noatime`. Where it cannot, only changes count, as before, and every moved and kept entry says so
  (`reads: not-recorded: ...`). macOS records a read only when the file was written since its last recorded read, so
  this catches the first read of fresh output (a packaging step picking up built files), not every repeated read. Reads
  inside `.git` are ignored, because TrimReaper's own git probes make them. With `keepFolder`, a recent read in a sibling
  keeps the subfolder too (`parent-active: <sibling> read <n> min ago`).
- **Release artifacts** (`release-artifacts:<names>`). A folder that reads as a release workspace and holds built output
  awaiting publication does not move, and with `keepFolder` none of its subfolders moves either. A folder reads as a
  release workspace when its name matches `releaseNamePattern` (default: starts with `rel` or `release` followed by a
  separator or digit, or looks like `v1.2`) or when it holds a `releaseMarkers` entry (default `wt`, a worktree). Built
  output is a non-empty `releaseArtifacts` child (default `out`, `dist`, `release`, `unz`), or one already moved. An
  `out` folder on its own, in a folder that is not a release workspace, is not protected. All three settings are lists or
  patterns in the `offload` configuration, not paths in the code; `releaseArtifacts: []` turns the rule off.

The checks run in that order after the job and quiet-time checks, and the first one that applies is the reason in `kept`.

### A change made during a move or a return is kept (0.31.3)

A move to the volume, `offload restore` and the automatic return for a live job follow one rule. The source is the side that is copied
and then deleted.

1. The state of the source is taken before the first byte is copied: names, types, sizes, link targets, modes, inodes and times of
   everything in it, the extended attributes of its top, and the markers in it and above it. An attribute change further down shows in
   the change time.
2. After the copy, the processes are probed. A source in use stays. Then its state is compared with step 1. The copy must also still be
   what was compared with the source, and nobody may have it open.
3. The source is renamed aside, and the other side takes its place.
4. The processes are probed again, for the source under its new name. No path leads to it now, so when nobody has it open it cannot
   change any more. Then it is compared a last time. Any difference undoes the swap.
5. The source is deleted file by file, each one only while it is still as in step 1. The first difference stops the removal.

Any difference keeps both sides, and the error says so. A swap that is undone never replaces something that took the name meanwhile. A copy that was written to in the short time it was in place is kept as
`.offload-<name>.superseded-<time>`. TrimReaper never deletes such a folder: compare it with the current one and remove it yourself.

**After a kill.** The names `.offload-<name>.old`, `.returning`, `.restoring` and `.splitting` mark a swap that was not finished. The next
`offload run` looks for them first, and so does `offload restore <path>`. The source gets its place back when the copy never got there.
When the copy has the place, the source goes only if the copy holds every entry of it with the same bytes, mode, attributes and link
target; else both are kept. Nothing is recovered while the volume is not mounted, and the pruners leave these folders alone
(`swap-unfinished`).

**Limits.** `lsof` without root sees only your own processes. A write through a memory map may not move the file's times until it is
flushed. A sudden power loss is not covered by a test. On a volume that keeps time in whole seconds (HFS+), a return waits up to a few
seconds so that no two changes share one time.

## Reclaim rules (0.20.0)

On 2026-11-15 a disk at 88% came down to 70% by hand, from space no rule reached: 54 side-by-side releases of one
self-updating tool, build output in finished coordinator jobs, release scratch, temp build caches, package caches and a VM
disk file. Each now has a rule. All of them go through the guarded removal of `trimreaper clean` (fence, plan and result
receipts, a last look with fresh probes) and keep a folder at the first proof that fails:

- **`cli-releases`.** Only folders named as a semantic version directly in `<tool>/releases/`. The newest `cliReleasesKeep`
  stay without being looked at. Every other version stays while a process has its working directory or an open file in it
  or names it on a command line, while a link resolves into it (the tool's `current`, a bin folder's command, a Homebrew
  Cellar keg), or while a settings file or wrapper names `<tool>/releases/<version>`. The search reads only small
  settings-like files and never opens `.env*`. A file or folder it cannot read, or more than 5000 entries, keeps every
  version (`references-unproved`). A version changed within the hour, carrying a retention marker or holding a protected
  name stays. The last look ranks the versions and searches the references again.
- **`coordinator-outputs`.** Only the names `target`, `*-target`, `node_modules`, `dist` and `.cloudflare`, never in or
  below `notes`, `reports`, `evidence` or `handoffs`, and only when the folder is what its name says (a target Cargo wrote,
  a manifest beside the others, no release artifact in `dist`). The job's own status decides: finished (`done`, `failed`,
  `cancelled`) and an hour quiet, or `parked`/`blocked` with no job activity, no project change and no output change for
  24 hours. Everything else, an unknown job and a command that fails keep it (`job-status-unknown`). In a git checkout git
  must ignore the folder and track nothing in it. Broken Git links keep the output. Whole Cargo targets with a release
  profile or release artifact stay. A process holding anything in the project keeps it.
- **`swift-module-caches`.** A tracked `Package.swift`, a tagged `.build` with its own lock, clean pushed Git state,
  ignored and untracked cache, no active Swift or Xcode producer and at least 24 hours without a change are all required.
  Only compiled SDK modules, stat caches and their known metadata below `.build/out` qualify. Unknown files, links,
  other owners and incomplete walks keep the cache. Both `.build` and `.build-*` stay out of ordinary output and
  tagged-cache cleanup. A descriptor-relative preflight checks the complete set of approved names and file identities
  before the first unlink. Each directory and member is checked again during removal. Build products, package checkouts
  and build databases stay.
- **`--exact-path`.** A restriction on normal discovery, never an ownership claim. Only one supported directory rule is
  allowed. The absolute path must have no aliases and stay on the home volume. The device, inode and change time are
  checked again under producer locks. A repository must still be clean and pushed even on a later rung.
- **`release-scratch`.** A release worktree's `src-tauri/target` goes only when the worktree's HEAD is an ancestor of
  `origin/main` (else `origin/master`; neither keeps it), git ignores the target and tracks nothing in it, and Cargo wrote
  it. `unz` folders, and staged `out*` folders other than the newest two across all release folders, go after an hour
  unchanged. Links are never followed or removed. A process using anything in the release folder keeps all of it.
- **`temp-build-caches`.** Fixed names only, in the two temp folders, owned by this user, an hour unchanged, unused.
- **Package caches.** Run by their own tools, only while the tool is not running, and only above a size: `uv cache clean`
  from 2 GB (below it the routine `uv cache prune`), npm from 256 MB, cargo-xwin's folder from 512 MB. When a long-running
  `uv` or `uvx` process blocks `uv cache prune`, only direct `<uv-cache>/archive-v0` folders that are user-owned, at least
  72 hours unchanged, carry no protected leaves, and are unused by any process are removed through the guarded removal.
- **Headless Chrome profiles (`chrome-headless`, macOS).** Only `scoped_dir*` folders directly under
  `~/Library/Caches/Google/Chrome-headless` and `~/Library/Application Support/Google/Chrome-headless`, user-owned, at least
  48 hours unchanged (along with any sibling copy in the other root), with no open handles or active process references.
- **VM disk.** Reported, never touched by a pass. `--trim-vm` runs the guided steps only for a Colima VM that Colima
  reports `Stopped` and whose host agent is not running, starts it, prunes, trims and stops it again even when a step
  fails, and records the exit codes and the disk file's size before and after in a receipt. `docker volume prune -a`
  deletes unused volumes with their data; run the flag only when that is acceptable.
