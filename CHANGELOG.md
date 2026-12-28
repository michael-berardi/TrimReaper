# Changelog

## 0.32.1 (2026-12-28)

- **A dry run that runs out of time shows what it found.** One plan covered every rule and was dropped whole at the deadline, so a full disk gave 90 seconds of work and every count 0. Planning, discovery and sizing now each have a share of the budget, every rule gets a turn, and `uncheckedRules` names what was not finished. A folder that was not checked in time is still never listed.
- **Planning is cheaper.** A plan asks git whether a repository is clean once per repository, not once per output folder, and looks for processes in it first. Every removal still asks everything again.
- **An automatic pass waits for another cleanup.** It gave up at once when another worker held the cleanup lock, after planning for many minutes. It now waits up to 5 minutes.
- **Node's compile cache shrinks while Node runs.** The folder was only taken when nothing in it had changed for an hour, so one in steady use grew to 4.5 GB. Its files now go one by one once they are an hour old and no process has them open.
- **Receipts say what happened.** `compressed-history` reported the change of the whole volume as its own (`freedBytes` -2.3 GB for 5 MB of logs); it now reports the blocks its files gave back, and `volumeFreeDeltaBytes` separately. The automatic pass lists the five largest folders it kept, with the reason (`largestKept`).

## 0.32.0 (2026-12-27)

- **Clack and Linack caches stay small.** The clean pass runs `clack cache gc --max-size 1G` once the cache holds 1 GiB, and `linack gc --all` from 256 MiB. A running tool, an open cache file, a protected name or a failed check keeps the cache. A Clack without `--max-size` gets the plain `clack cache gc`. While the tool is installed its cache folder is never removed whole.
- **A dry run ends on time.** `trimreaper clean --dry-run` stops after 45 seconds, or `--budget SECONDS`, and says `incomplete` or `truncated` with what it did not reach. It never lists a folder it could not check in time. On a full disk it had run for many minutes.
- **`.cloudflare` build output goes too.** It is treated like `.open-next`: only git-ignored, tracked-free output beside its package goes, and a folder holding a protected name (`.env*`, `.dev.vars*`, `.wrangler`, `.vercel`) stays whole.

## 0.31.7 (2026-12-25)

- **Loose files in the scratch folder expire too.** The scratch sweep looked only at folders, so a log, script or note an agent put directly in `scratchRoot` stayed for good: one machine held 164 of them, the oldest 60 days old. They now go once nothing changed them for `evidenceExpiryDays`, the same window as the folders beside them, on every hourly scratch sweep and with `reap --scratch`. A file stays while a process has it open or names it, while an unfinished job declares it, or when it changes after it was listed. Links, hidden files, protected names (`.env*` and the like) and other users' files are never taken, and a retention marker on the scratch folder itself keeps them all. `status` reports the count as `agentScratchFiles`.
- **The clean pass can be embedded again.** 0.31.6 put an `import` inside the block that a host program copies byte for byte, which the embedding contract forbids. The UTC conversion it was for is now plain arithmetic.

## 0.31.6 (2026-12-25)

- **Browser code-sign clones no longer pin unrelated siblings or overstate shared APFS blocks.** When macOS hard-links a running browser executable into its code-sign clones, `lsof` can attribute the live `txt` handle to any sibling clone. TrimReaper now ignores a mapped `txt` handle on a `browser-clones` entry only when the inode has links outside that clone, the process start time (read in UTC via `TZ=UTC LC_ALL=C` to avoid DST ambiguity) is clearly outside ±120 seconds of the clone's birth/mtime, and no command line names the clone's suffix; unreadable entries and links confined to the clone still fail closed. On macOS, `browser-clones` sizing now uses a conservative private-bytes lower bound via `ATTR_CMNEXT_PRIVATESIZE` (skipping hard-linked files and failing incomplete on errors or cross-device entries).
- **Log compression skips APFS-shared files.** On macOS, `clean_compress_candidates` skips files whose private bytes are strictly below allocated blocks so compressing a clone cannot break sharing and increase disk usage.
- **Clearer disk-pressure reporting.** Automatic pressure passes now include `volumeFreeDeltaBytes` (same value as `freedBytes`, documenting that it reflects whole-volume free-space movement including concurrent writers) and set `goalUnreachableNow: true` only when a completed pass misses the goal with `removedBytes == 0`, `goalMet is False`, and `done == 0`.
- **Test isolation fix.** `Home` now isolates `clean_clone_roots` so running the test suite on macOS never scans or deletes real host browser code-sign clones.

## 0.31.5 (2026-12-22)

- **A file that ended by itself is no error.** On a busy Mac a pass exited 3 and named a few compiler and agent files in the temp folder as `missing:FileNotFoundError:ENOENT`: they were listed and had ended before TrimReaper looked at them. What is gone by then is done. A file or folder that is there and cannot be read is still an error.
- **An `npx` behind a wrapper no longer keeps the folders `npx` runs programs from.** A version manager's shim (Volta) or `timeout 1h npx` counted as an `npx` that hides its program, so those folders stayed as long as it ran. Both are now skipped, and the `npx` they started is judged by its own program. Any other command that waits for an `npx`, such as a shell, still keeps the folders, because it may have run something else before.

## 0.31.4 (2026-12-22)

A 460 GB disk stood at 88% while every tick ran for up to 100 minutes and removed 92 MB. These are the causes.

- **A plan looks at the running programs once.** It ran `ps` again for every folder it judged: 1,316 times and 320 seconds in one measured pass. All checks of a plan now share one look. Every removal still looks again right before it starts. The folders on the overflow volume and the idle walks are likewise judged once per pass, not once per rung.
- **A long sweep stops and goes on next time.** The scratch sweep had no time limit for all folders together, so one sweep could hold the tick for over half an hour. It begins no new folder after 10 minutes, and the next tick starts with the folder it did not reach (`waiting` in the tick's action). An automatic clean pass begins no further rung after 20 minutes, and the next one goes on with that rung (`nextRung`). A pass you start yourself still climbs the whole ladder, and new pressure after the disk recovered begins at the routine rules again.
- **The overflow volume is searched to its end.** Each search began at the top and stopped after the same 60 seconds, so folders that sort later were never found, and one pass repeated the search for every rung. It now runs once per pass and goes on where the last one stopped, always at least one folder further.
- **`agentScratchIdleMaxSeconds` also applies to the clean pass.** A fixed limit of 5 seconds kept the output of large repositories for good, whatever the policy said. The planning walks of one pass share 300 seconds at the full limit; after that each may take 1 second. A walk that does not finish still keeps the folder.
- **The npm cache is kept by an install, not by a server.** Any `npm` or `npx` process kept it, and a server started with `npx` runs for days. It is now kept while an npm command other than a script runner (`npm run`, `npm test`, `npm start`) runs, or one that cannot be read for certain (`npm --prefix test run build`: the word after an option may be its value), while an `npx` is younger than 10 minutes or has started no program, and while any process has a file in the cache open. This is checked again right before the cleaner runs. The folders `npx` runs programs from also stay while a running `npx` does not show a program below `_npx`.
- **A tool cache too large to size is still cleaned** by the tool's own routine cleaner, at most every 6 hours. Before, `size-time-limit` kept the uv cache for good.
- **A tool that starts while its cache is being measured keeps it.** The check for a running tool came only before the measuring, which can take 20 seconds; it now comes again right before the cleaner starts.
- **`audit` names who holds the purgeable space** on macOS: the Spotlight index, Photos, downloadable assets. On that disk the Spotlight index held 44 to 67 GB, and the audit showed it only as part of one total. The query runs in a child process and changes nothing.
- **A worktree on another volume stays.** `git worktree list` also names worktrees on other drives, and the `worktrees` rule took them after a day when the home disk was full, although that frees nothing there. Such a worktree is now kept as `other-volume`; like the other rules, this one stays on the home volume. What `offload` moved still expires by `overflow-retention`.
- **An overflow root that is a link hides nobody.** The system lists an open file by its resolved path. With `offload.root` set to a link, a process that had the fresh copy open was not found, so the copy could change after it had become the only one. Every such check now asks for both names.

## 0.31.3 (2026-12-22)

- **A retention marker on a folder now keeps everything below it.** A `release-runtime-rollback`, `customer` or `evidence` marker on a job clone's top folder did not protect the clone's own `target` and `node_modules`: a dry run said `would-delete` and a real run removed them. Every parent folder of an item, up to and including home, is now read when the item is listed, in a dry run and again right before the removal. A parent that cannot be listed, or whose marker cannot be judged, keeps the item too. The refusal is `retention-preserved:<class>` and `retentionFrom` names the marked folder.
  - The same check now also guards linked worktrees and their repository entries, scratch worktrees, loose temp files, evidence-file expiry, superseded archives and stale archive staging folders, tool caches (the tool is not run), the originals of `compressLogsMode: "gzip"`, and orphans, partial copies and dangling links of `offload`.
  - Every removal reads the item's own marker and those above it once more right before the first file goes, after the last process probe. A marker that appears inside a folder while it is being removed stops the removal there.
  - `offload` keeps an orphan, a partial copy or a dangling link when a marker sits inside it, above it, above its path in home or above the link's target. A `disposable` marker lets an orphan or partial copy go only as a plain file of yours with one link, as everywhere else.
  - A marked main repository keeps a merged scratch worktree, its repository entry and the pin of a thin archive.
  - Cleaners with no folder of their own (Docker, simulators) are not run while the home folder is marked.
  - For a path outside home the check stops at the volume's mount point, also when the path is the mount point itself.
  - **A removal needs the same markers at the end that allowed it at the start.** Only a new preserving marker was looked for after the last process probe, so a folder whose `disposable` marker was taken away in that moment, or whose `report.md` (which lets marked evidence expire) was deleted, was still removed. Retention is now worked out again after the last probe, and any marker that came, went or was replaced on the folder or above it keeps it as `retention-changed`. This applies to reap, clean, scratch worktrees, loose temp files, evidence files, tool caches, `gzip` originals and the `offload` pruners.
  - An unfinished archive, a superseded archive or a worktree entry is kept when a marker sits anywhere inside it, not only at its top.
  - An `offload` partial copy is kept when the folder it was copied from is marked, at its top or anywhere inside it. Digits at the end of a folder name (`release.1234`) are no longer taken for the process id of a dead copy.
  - `offload` leaves a folder in place when anything in it changed since the copy began: an edit that kept the size, a new file, folder or marker, a link that points elsewhere, a changed mode. Names and sizes alone were compared before, so such a change was lost with the original. The original is compared once more after the swap, right before it is removed, and is put back when a process wrote to it through a file it still had open.
  - A dry run of `overflow-retention` now names a marker above the folder on the overflow volume. Before, only the real run did.
  - `status --items` holds a folder shown from an earlier audit when a marker on it or above it keeps it by now.
  - `status --items` also notices a marker written in the same second as the folder's last change.
- **A folder in use is recognized whatever its name.** `lsof` prints a line break in a name as `\n`, a control character as `^A` and, in a plain C locale, an accented letter as `\xc3\xa9`. TrimReaper compared that text with the real name, so a folder with such a name was removed while a process had a file open in it or worked in it. All these forms are now read back, also on `ps` command lines. When a name can be read in two ways, both count as in use. When a name has too many readings, every folder is kept with the reason `probe-failed:lsof-name-undecodable`.
  - The `M-1` in a name such as `LLVM-18`, `ARM-64` or `NPM-cache` was taken for an escaped byte of `ps`. Such a folder was removed while a command line named it, when its name also held an accent or a line break. `ps` now runs in a UTF-8 locale, and a name is compared in every form `ps` can print it.
  - A command line that names a folder with no space or quote before it, or with punctuation right after it, now counts too: `-I/path`, `-L/path`, `(cd /path)`, `>/path/file`, backquotes, commas, `file:///path`. This can only keep a folder.
- **`offload restore` and the automatic return for live jobs keep every change made while they run.** An edit that kept the size of a file on the overflow volume was lost when it came during the copy back. The overflow copy is now compared with its state before the copy, right before the swap and again after it was moved aside. Any difference keeps both sides, and the error says so.
  - A folder that a process has open, works in or names on its command line on the overflow volume is not brought back yet. Before, it was deleted under that process.
  - Links to single files, made by an earlier version, come back under the same rule, with their extended attributes. A folder link from an earlier version is not split while its files change. A dry run no longer does either.
  - `offload` asks once more who has the original open after it was moved aside, and only then compares it for the last time. Each file is looked at again right before it is deleted; the first difference stops the removal, and what is left is kept as `.offload-<name>.superseded-<time>`.
  - **A run that is killed half-way is recovered.** Between two steps of a move or return, a folder could be left under a dot name, and the next pass could take the only visible copy for an orphan and delete it. The next `offload run`, or `offload restore <path>`, now finishes or undoes the swap (`recovered` in the result). When the two sides differ, both are kept. The pruners leave such a folder alone (`swap-unfinished`).
  - The copy is checked like the original: when it changed or someone has it open before the swap, nothing is moved.
  - `offload` no longer moves its own `.offload-*` folders, and it removes unfinished copies that hold a read-only folder. With `keepFolder`, a folder that was set aside is not entered either: `node_modules` in it was removed, and its subfolders were moved.
  - Undoing a move or a return never replaces something that took the name in the meantime: that stays, and the other side is kept under a `.offload-` name.
  - A job folder with a socket in it keeps its extended attributes when it is moved (macOS).
- **A read-only folder that stays keeps its permissions.** The removal made a folder writable before it looked for a marker, a protected name or a repository in it. It now looks first, and puts the old mode back when it stops part-way or when the emptied folder itself cannot be removed.
- A path that is not valid UTF-8 no longer ends a pass with `UnicodeEncodeError`.
- `clean --dry-run` no longer deletes temporary files left by a killed `compress-logs` run.
- A total can no longer be negative or too low when an item without a size shares data with others.
- **`dedupe-clones` no longer overwrites a change made to a hard-linked file during its replacement.** A same-size write that kept the modification time, a `chmod` or a changed extended attribute was lost; the file is now kept as `changed`. Files with one link were not affected.
- **`reclaimedBytes` counts data shared by APFS clones once.** Cargo clones some files inside `target`, and each copy was counted in full (105,046,016 bytes too many on one measured target). Files with the same clone id are now counted once in reap, clean, scratch and `audit` sizes, as hard links already were. Data shared by several items, or by several paths of one cache, counts once in every total; each item still shows its own full size. Only files over 4 KiB whose size was already seen in the walk are looked up. A clone that was written to since still counts in full. An embedding host gets this by defining the optional callback `reap_clone_id(path, ino)` (docs/EMBEDDING.md); without it sizes stay as they were.
- `dev-tool-caches`: include the Splash prefix cache, the Carl npm cache and the Clack cache.
- `compress-logs`: files from 16 KiB are compressed (was 128 KiB); the new policy key `compressLogsMinBytes` sets the floor.
- A stopped Colima VM's disk file is reported with its trim steps from 2 GB (was 4 GB).
- A tool cache whose last prune freed nothing is pruned again once the cache has shrunk since, not only once it has grown.
- `tick` lists a cleanup that is already running elsewhere under `deferred` instead of `errors`, so it no longer exits 3 for it.

## 0.31.2 (2026-12-18)

- `dedupe-clones`: allow APFS `clonefile` deduplication of plain Mach-O/executable binaries and co-located hardlink pairs (such as Cloudflare `workerd`'s `nlink=2` postinstall pairs) inside `node_modules/` once every link of the duplicate inode is accounted for inside the walked dependency roots, while keeping executables, Mach-O binaries, and hardlinks strictly excluded outside dependency trees.
- `core` (`reap_git_clean_walk`): exempt untracked root `.steak-pi/` agent snapshot directories (matching `.astro`), so clean repositories no longer falsely fail routine/steady cleans or offload with `dirty:??`.
- `coordinator-outputs` / `overflow-retention`: fail closed (`job-status-unknown:batch-unavailable`) when configured `coordinatorJobListCommand` fails or times out instead of falling through to an unbounded N+1 storm of per-job `job-get` calls that could stall ticks for an hour.
- `agent-leftovers`: recognize linked git worktrees inside temp folders (`/tmp`, `$TMPDIR`) whose common `.git` lives outside the temp folder — main-repo stashes and unrelated local branches no longer falsely refuse clean, pushed linked worktrees (`nested-git-stash`), and removed worktree metadata is cleanly forgotten.
- `agent-leftovers`: batch fresh `reap_process_table()` snapshots (refreshed every 2s) and enforce a 60s per-rung wall-clock budget for tiny (`<1 MiB`) temp-root directories when 5+ are eligible, preventing thousands of small scratch directories from stalling ticks and causing `cleanup-owner-busy`.
- `compress-logs`: sort eligible idle history/database files largest-first so the largest transcripts compress first within the pass budget.
- `dev-tool-caches`: include Gemini macOS (`Updates`) and Codex Sparkle updater download caches.

## 0.31.1 (2026-12-13)

- Fix `trimreaper offload` (`split_link`) crashing with `[Errno 21] Is a directory` (or `ENOENT` on broken links) when splitting an older whole-folder overflow symlink that contains a symlink to a directory, a symlink to a file, a broken symlink, or a non-file special entry: recreate symlinks verbatim with `os.readlink`, link real subdirectories, copy regular files, and skip special entries.

## 0.31.0 (2026-12-12)

- Spend unused `trimreaper audit` time budget in a second refinement pass on the largest roots that hit `time-budget`, drastically reducing unmeasured bytes without increasing the default 30 s budget.
- Honor `interruptedExpiryDays` in `clean_job_claims` and `clean_coord_gates` so long-interrupted jobs past expiry with no live continuation stop blocking cleanup with `declared-by-unfinished-job` or `job-live:interrupted`.
- Narrow `com.google.chrome.for.testing.helper` busy processes so a running regular Chrome session no longer blocks cleaning Chrome for Testing caches, and expand generic developer cache coverage (`claude-cli-nodejs`, `.codex/cache` + `.codex/.tmp`, `.npm/_npx`, and `$TMPDIR/tsx-<uid>`).
- Allow `trimreaper offload` to move finished job folders containing dead unheld Unix domain sockets by skipping sockets cleanly during copy and signature verification (while still refusing live/non-finished sockets, FIFOs, and device nodes).

## 0.30.0 (2026-12-12)

- Narrow a cleanup to one discovered output directory with `--exact-path`. Swift packages can now give up idle compiled module and SDK caches without removing products or checkouts.
- Discover deeper scratch repositories. Keep broken worktrees and release-bearing coordinator targets, and take additional producer, Cargo artifact and package locks.
- Skip offloaded job links in local pressure sweeps, count repeated holds without retrying unchanged refusals, and report only jobs that changed as done.
- Leave small Cargo registries warm. Incomplete automatic passes retry after the usual ten-minute cooldown instead of waiting an hour.
- Report incomplete job scans, compression timeouts and unvisited files even in the final batch.
- Bound mixed deduplication with separate discovery and file cursors. Require exclusive native clones, compatible metadata and identity-checked temporary files.

## 0.29.3 (2026-12-12)

- Preserve a reclaimable emergency candidate when a later archive pass keeps the same path. The preview counts the bytes once and retains each decision.
- Exclude protected service caches and packaged application dependencies from disposable candidates.
- Standalone and embedded cleaners keep separate status and recovery journals. A shared lock serializes deletion across both hosts.

## 0.29.2 (2026-12-10)

- **Restored `dedupe-clones` error handling for unreadable roots while preserving policy errors.**
  - Narrowing the `job states unreadable` handler in `0.29.1` left dedupe root discovery (`clean_dedupe_roots`, `clean_dedupe_job_cache_roots`, `clean_dedupe_coord_roots`, `clean_dedupe_dep_roots`, `clean_dedupe_policy_roots`, `clean_dedupe_unnested`) outside any `OSError` handler, causing an unreadable cache/root folder (`PermissionError`/`OSError`) to raise out of `clean_dedupe` and abort `clean_pass`, `clean_auto`, `clean_steady_tick`, and `trimreaper clean`.
  - `clean_dedupe` now catches `OSError` during root discovery and returns a `skipped` receipt (`dedupe roots unreadable: ...`), while loading policy first and re-raising `HostError` so genuine configuration/policy errors still raise instead of being swallowed.

## 0.29.1 (2026-12-10)

- **Hardened `dedupe-clones` and policy `dedupeRoots` against open files, live job caches, protected files and malformed config.**
  - Before renaming an APFS clone over a target file, `dedupe-clones` now runs the same per-file open-handle probe as `compress-logs` (`lsof -n -P -Fp -- <target>`, failing closed on probe errors) and re-checks the target's identity right after the probe, so an idle open SQLite store or data file cannot lose writes on its existing descriptor. SQLite files (`.db`, `.sqlite`, `.sqlite3`) with `-wal`, `-shm` or `-journal` sidecars are also skipped as candidates.
  - Policy `dedupeRoots` now refuses any configured job-cache root (`cacheRoot` or `coordinatorRoots`), any folder inside one, any ancestor containing one, or any symlink resolving to one (`root-refused:job-cache-root`), and the dedupe walk skips job-cache roots while keeping status-checked idle job folders independent.
  - The dedupe walk and candidate filter now skip protected file names (`.env*`, `.dev.vars*`, `.wrangler`, `.vercel`) and `.git` files (such as linked-worktree `.git` pointers) in addition to protected folder names.
  - `clean_dedupe_policy_roots` now type-checks `dedupeRoots` and every entry and rejects blank or NUL-byte paths with explicit errors (`root-refused:invalid-path` / `dedupeRoots must be a list of folder paths`), instead of raising `TypeError`/`ValueError` into the `job states unreadable` handler; `check_policy` also rejects NUL bytes in configured root lists.

## 0.29.0 (2026-12-09)

- **`dedupe-clones` can walk the operator's own folders (`dedupeRoots`).** Before, it only looked at job folders, agent scratch and `node_modules`, so whole data copies between checkouts were never shared: on this machine `~/dev` held 8.7 GB of byte-identical corpora, media and seed files (the `mouseia*` sites copy each other's `public/` and `corpus/`). The new policy key `dedupeRoots` (default `[]`) adds folders inside home. Every rule of the target still applies: no `.git`, protected names, executables, Mach-O, links or files changed in the last six hours. Each swap is a verified, atomic APFS clone with the same bytes, mode and times.
- **`compress-logs` also compresses closed SQLite stores.** Agent CLIs that keep one SQLite file per conversation (`~/.gemini/antigravity-cli/conversations/*.db`: 10.5 GB in 6,400 files here) compress about 2:1. `.db`, `.sqlite` and `.sqlite3` files under `compressLogsRoots` are now candidates when idle and when no `-wal`, `-shm` or `-journal` sits beside them. The per-file open-handle probe and the verified clone swap still run before each file is replaced.

## 0.28.9 (2026-12-09)

- **A helper archive staged next to a superseded app bundle no longer keeps the whole Cargo target.** The superseded-release rule refused any target holding a release-shaped file that does not name the installed product. UltraTerm's build stages `release/steak-dsh/steak-dsh.tar.gz` and copies the same file into `UltraTerm.app/Contents/Resources`, so every finished UltraTerm clone's `target` was held as `retention-preserved:release-runtime-rollback` indefinitely (about 7.6 GB on this machine across six clones). Such a file now counts as part of the bundle when a file with the same name inside one of the target's own product bundles is byte-identical (size and SHA-256, regular files only, links never followed, 256 MiB cap). The bundle's version then decides. A different or missing in-bundle copy still keeps the target, and so does a copy inside the installed, rollback or newer bundle.

## 0.28.8 (2026-12-07)

- **A tool that manages its own releases is never pruned by `cli-releases`.** Some self-updating tools decide themselves when an old release may go: they write `.retired-at` (when a release stopped being pinned) and `.ran-at` (when a session first ran a release) into the version folder, because long-lived sessions keep loading their start-time release by path, which no process table, link or settings file can prove. When any version folder under `<tool>/releases/` holds one of those markers, every version there is kept with reason `self-managed:<marker>` in the plan (`clean --dry-run` lists each one), and the last look before each removal reads the markers again, before and after the holder probe, so a marker written after the plan refuses the removal the same way. The search lists nothing of its own: it looks up the two markers in each version folder the plan already found (at most 512, stopping at the first `.retired-at`). A version folder whose markers cannot be looked up, or a releases folder with more versions than that, keeps every version with reason `self-managed-unproved:...` instead of being guessed at. A releases folder without markers is reclaimed exactly as before.
- **Tests never reach this machine's data, cache or tool folders through inherited environment variables.** The test fixture's throwaway home now also clears `XDG_DATA_HOME`, `XDG_CACHE_HOME` and the other location variables the clean pass reads, so a suite run from a shell that sets them can no longer plan `cli-releases` (or another rule) over the real data home; a guard test fails when the source reads a new location variable the fixture does not clear.

## 0.28.7 (2026-12-05)

- **Clean idle `$TMPDIR/tmp*/coord` copies after 2 days.** In `agent-leftovers`, per-user temp directories named `tmp*` holding a real `coord/` subfolder now age out after 48 hours (down from the 72-hour generic per-user temp window) once nothing in the tree has changed and no process holds an open handle.
- **New clean target `chrome-headless` (macOS).** Removes orphaned headless Chrome `scoped_dir*` profile and cache folders under `~/Library/Caches/Google/Chrome-headless` and `~/Library/Application Support/Google/Chrome-headless` once they (and any sibling copy in the other root) have been idle for 48 hours and have no open handles.
- **Reclaim idle `uv` `archive-v0` entries when `uv cache prune` is blocked.** When a long-running `uv` or `uvx` process keeps the `uv` tool cleaner from running (`in-use:uv` / `in-use:uvx`), TrimReaper now sweeps direct subdirectories under `<uv-cache>/archive-v0` that have been idle for 72 hours (3 days) and are not referenced or held open by any running process.

## 0.28.6 (2026-12-05)

- **A background `git fetch` no longer makes a repository look busy to offload.** Inside `.git`, offload's quiet check now ignores what a fetch rewrites without anyone working in the repository (folder entries, `FETCH_HEAD`, `objects/`, remote-tracking refs and their logs). A commit, checkout or stage still counts, because it rewrites `index`, `HEAD` or `refs/heads`. Before this, a daily fetch of every repository kept all of `~/dev` inside the 14-day quiet window and nothing there was ever offloaded.

## 0.28.5 (2026-12-05)

- **Tool-cache prunes credit only the space they actually free, and stop repeating no-op passes.** Prune-style cleaners (`pnpm store prune`, `uv cache prune`, `brew cleanup`, and the other tool cleaners with a measurable cache folder) now measure the cache's allocated size before and after running and credit only the actual reduction (`removedBytes`, never negative) instead of the entire cache size. When a prune frees almost nothing on a non-empty cache, subsequent passes skip re-running that same command (`prune-freed-nothing-last-pass`) until the cache grows by at least 256 MB, so automatic cleaning no longer reports false progress or spins on back-to-back runs.
- **Offload skips dangling sibling symlinks that point outside the overflow root.** In `keepFolder` sources, `parent_active` previously refused every cold sibling whenever any sibling symlink had a missing target. A dangling link whose non-strict target lies outside the overflow root holds nothing and is now skipped, while a dangling link pointing into the overflow root (missing volume or removed overflow copy) still refuses with `parent-active: <name> link cannot be resolved (FileNotFoundError)`.

## 0.28.4 (2026-12-04)

- **Offload never moves local model weights.** `offload` now refuses `~/Models` (and any subfolder below it, `local-model-weights:models-dir`) as well as any folder holding `.gguf` or `.safetensors` weights (`local-model-weights:.gguf` / `local-model-weights:.safetensors`), so a local inference server is never silently served over a symlink from slow external storage.
- **Offload cleans stale `.offload-*.partial` staging folders.** Both `offload run` and `offload prune-dangling` now prune stale `.offload-*.partial` directories and symlinks left under `offload.root/home` by crashed or interrupted passes, while keeping partials whose embedded PID is still alive, recent non-PID partials, open-handle partials, and any partial containing a protected leaf (`.wrangler`, `.vercel`, `.env*`, `.dev.vars*`).
- **`rust-build-output` reclaims idle Cargo `release/deps` and `release/build` in agent scratch worktrees.** Inside `scratchRoot`, Cargo `target/<profile>/deps` and `target/<profile>/build` are now reclaimed alongside `debug` and `incremental` once the output itself has been quiet for `regenQuietHours` (2 hours; 30 minutes at emergency), even when the scratch worktree has uncommitted edits, while keeping release binaries, release bundles, and any `build` dir holding release-like artifacts.

## 0.28.3 (2026-12-03)

- **`clean` stops repeating work whose answer cannot have changed** (same decisions; every deletion check still runs fresh before removal). Measured on the operator machine: a dry `clean` went from 242 s to 90 s on the same database snapshot, with the same candidates and keep reasons, and the job sweep now finishes its rungs instead of hitting its 40 s limit before looking at one job.
  - The key list Git parses from a repository config is remembered per exact file text for the life of the process, so sibling worktrees and later rungs no longer start one `git config` each (about 1,900 calls in one pass). Changed text asks Git again, and a refusal is never remembered.
  - `clean_job_sweep` builds the blocker index once per rung (under the rung's own pin window) instead of re-scanning every unfinished job for each job's check; `reap_authority` uses the same one-snapshot index on its own fresh connection. A claim made after the snapshot is still refused by `reap_authority` before removal.
  - Overflow-volume candidates ask the coordinator job list once during planning, like coordinator outputs, instead of one status command per job; the pre-removal check still asks per job.
  - Every routine package-cache cleaner (pnpm, yarn, bun, uv, pip, go, homebrew) now has npm's 256 MB threshold: a smaller cache is kept (`below-threshold`), so a pass no longer runs five or six cleaners that free nothing (about 50 runs each per day on the operator machine).

## 0.28.2 (2026-12-02)

- **Size-limit refusals keep the bytes already counted.** 0.28 also checked the deadline when entering each folder, before any entry was counted, so a scan that hit its time limit could report 0 observed bytes. That extra check is gone; the per-entry deadline from 0.28.1 stays, as in 0.27.

## 0.28.1 (2026-12-02)

- **Size scans stop exactly at their time limit again.** 0.28.0 checked the sizing deadline only every 64 entries, so a pass could run past its limit and report a size as complete. The deadline is checked before every entry again, as in 0.27.

## 0.28.0 (2026-12-02)

- **`status` and `status --items` run about 2.5x faster** (measured 8.5 s -> 3.3 s on a machine with ~120 tracked items; same results). Details: Eliminated duplicate tree walks in `reap_item_strict` audit mode (sharing one descriptor-relative walk for `reap_protected_scan` + sizing, making `reap_vendored_templates` lazy on protected-leaf hit, reusing listing `idleProof`, and skipping redundant audit-mode TOCTOU re-walks while keeping every deletion/dry-run check intact), added ASCII fast paths to `reap_fold`/`reap_protected`/`reap_is_git`, used `DirEntry.stat(follow_symlinks=False)` in `reap_fd_walk`, `reap_metadata_size`, and `reap_git_clean_walk` with memoized ancestor checks, batched `git rev-parse` probes in `reap_git_repo_checks`, pre-folded `reap_process_table()`, and overlapped `lsof`/`ps` with bounded thread-pool `agent-scratch` auditing.

## 0.27.1 (2026-11-30)

- **Serialize concurrent `offload` passes with an exclusive lock and guard against symlink races.** Two overlapping `trimreaper offload` runs (for example a manual pass alongside a scheduled pass) could previously collide on the same `.offload-<name>.partial` path and rename an already-linked destination to `.offload-<name>.superseded-*`, leaving dangling symlinks. Live `offload_pass` runs now take a non-blocking exclusive `flock` on `offload.lock` (`offload-busy` when another pass is active), `move_one` stages copies under a per-PID `.offload-<name>.<pid>.partial` path, and `move_one` refuses to supersede `dest` if `path` became a symlink or `partial` vanished before the swap.

## 0.27.0 (2026-11-30)

- **Loose idle files in temp roots (`agent-leftovers`).** `agent-leftovers` now also reaps loose regular files sitting directly in `clean_temp_roots()` (`/tmp` or `$TMPDIR`) when they are user-owned, non-symlink, single-link (`st_nlink == 1`), not system/dotfile/protected names, idle at least 24 hours (72 hours in per-user `$TMPDIR`, never shortened below 24 hours on ladder rungs, checked with `max(mtime, ctime)`), and not held open or referenced by any live process. Removal re-verifies every file's identity (`dev`, `inode`, `size`, `mtime`, `ctime`) right before descriptor-relative `unlinkat` and records one summary receipt per root.
- **Clean, pushed nested git clones and protected-leaf regenerable children in temp roots (`agent-leftovers`).** A temp-root directory kept only for `nested-git:*` now passes when every nested repository is proved clean, stash-free, on a branch with a remote upstream, and fully pushed (with no protected leaves or bare git dirs). A temp-root directory kept for `protected-leaf:*` (such as `.wrangler` or `.env`) stays intact along with its protected leaves while its direct regenerable output children (such as `node_modules` beside `package.json`) may be reaped if the child itself holds no protected names, is idle, and has no open holders.
- **Documentation:** Added a cold-history compression and overflow-offload recipe to `docs/CONFIGURATION.md`.

## 0.26.5 (2026-11-30)

- **Shared `/tmp` leftovers and temp build caches actually remove instead of refusing with `allowed-root-encloses-system-root`.** `clean_temp_roots()` scans `os.path.realpath("/tmp")` (`/private/tmp` on macOS, `/tmp` on Linux) for `agent-leftovers` and `temp-build-caches`, but `clean_remove_folder` passed that shared temp root directly to `reap_vet_root`, which unconditionally refused it because `/tmp` and `/private/tmp` are listed in `REAP_SYSTEM_PARENTS`. `reap_vet_root` remains strict for all configured roots, worktrees, and general rules; `clean_vet_root` now admits only a direct, non-symlink, user-owned, non-system child of `os.path.realpath("/tmp")` planned by `agent-leftovers` or `temp-build-caches`, while keeping the full inode fence, protected-leaf check, fresh ownership check, stale-tree gate, and open-handle probe.

## 0.26.4 (2026-11-30)

- **Internal-disk `topBlockers` excludes external overflow-volume retention.** `clean_blockers` previously folded `overflow-retention` entries (living on the external overflow volume) into the system-disk `topBlockers` summary, letting external `within-archiveExpiryDays` totals dominate the system-disk report even though zero of those bytes sat on the internal volume. Full and steady passes now exclude `overflow-retention` from `topBlockers`, while explicit `--only overflow-retention` passes continue to report them.

## 0.26.3 (2026-11-30)

- **Offload never moves tracked content out of a git checkout.** With `keepFolder`, a live git worktree that is itself the kept folder (an agent-scratch worktree) had its tracked subfolders offloaded as children: the clean/pushed check looked only for repositories inside the moved folder, not the checkout around it. Git then read every tracked file behind the new symlink as deleted (`beyond a symbolic link`), and a live translation worktree lost 24 000 files from its index on 2026-11-30. A child that holds files its enclosing checkout tracks now stays (`tracked-in-checkout:<repo>`, or `tracked-in-checkout:unproven:<cause>` when that cannot be proved); ignored output such as `node_modules` may still move.

## 0.26.2 (2026-11-30)

- **Offload refuses non-copyable special files before copying.** Folders containing Unix domain sockets, FIFOs or device nodes now stay with `special-file:<kind>` during planning instead of copying to the overflow volume and failing signature verification on every pass.
- **Offload skips clean `git-unpushed` checkouts inside `CACHEDIR.TAG` tool caches.** A directory that carries a valid `CACHEDIR.TAG` and is not itself a git repository (such as a package-manager cache holding upstream git checkouts) is no longer blocked by `git-unpushed` on clean nested cache checkouts; uncommitted edits (`git-dirty:`), open-handle and quiet-window gates still apply.
- **Verified offload `.git` symlinks pass `reap_git_metadata_gate`.** Repositories whose `.git` (or an ancestor folder) was moved to the verified overflow mirror by an earlier offload pass resolve through `reap_offload_hop` instead of failing closed as `git-error:unsafe-metadata:symlink`; arbitrary or foreign `.git` symlinks still fail closed.
- **Custom SwiftPM `.build-*` output directories.** `project-dependencies` now discovers `.build-*` build directories sitting beside `Package.swift` under the same git-ignored, untracked, idle and open-handle gates as `.build`.
- **Clean non-traversable directory reporting and orphaned Colima VM disks.** Directories missing execute permission (`0600`) record a single deduplicated unreadable error per directory instead of repeating per-child `PermissionError:EACCES` across rungs, and `clean_vm_inventory` (and `audit`) now surfaces orphaned `_lima/_disks/colima-*` disk directories whose VM instance folder is gone.

## 0.26.1 (2026-11-26)

- **Regenerable output in agent scratch and job folders has its own quiet window.** `rust-build-output` and `project-dependencies` inside an agent-scratch or job folder waited for the whole folder's evidence window, so one note changed that day kept every Cargo debug tree and `node_modules` in it; a manual pass on the operator machine removed 25 GB TrimReaper had kept that way. They now need only that no live job claims the folder, nothing holds it, the git proofs pass, and the output itself has been quiet 2 hours (30 minutes at or above `cleanEmergencyPercent`). Evidence, reports and other job files keep the full window.
- **One build no longer keeps every Rust target.** From the first escalation rung up, a `cargo` or `rustc` running anywhere no longer keeps every target on the machine; each target's own Cargo locks (held through removal) and the open-handle, cwd and command-line probe decide. The routine pass keeps the global check.

## 0.26.0 (2026-11-26)

- **Update notice.** A command run at a terminal ends with `trimreaper <new> available (you have <current>) · run: trimreaper update` on stderr, after its JSON, at most once a day per version. A detached background process checks the public latest-release record once a day: one anonymous GET with a fixed User-Agent, a 4-second timeout, its result or failure cause cached in one `0600` file. Nothing is checked or printed in redirected output, CI, agent sessions or the MCP server, or with `TRIMREAPER_NO_UPDATE_CHECK=1` or `updates.checkAutomatically: false`.
- **`trimreaper update`** shows current → new and the release notes, asks `Install <new> now? [Y/n]` at a terminal (no questions without one), and once afterwards asks about automatic installs. `--check` (exit 0 current, 10 available, 1 failed), `--skip`, `--auto on|off|status` (off by default, kept in the config file) and `--rollback`.
- **Verified installs.** Every downloaded file is checked against the release's `SHA256SUMS` before use, in a temporary folder removed on success and failure. Installer copies run the release's verified `install.sh`; pip, uv tool and pipx copies get the verified wheel through their own command, never a package name from an index. A failed install keeps the current version and names its cause.
- **Installer.** `install.sh` keeps the replaced venv as the single `venv.previous`, restores it if the swap fails, and marks its venv so `update` knows the copy. The new version removes `venv.previous` after its first successful command, or after seven days; interrupted-install leftovers go after an hour. The automatic-install log is one file of at most 256 KB.
- **Privacy defaults.** `clean` passes `HOMEBREW_NO_ANALYTICS=1`, `DO_NOT_TRACK=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `NPM_CONFIG_UPDATE_NOTIFIER=false` and `PIP_DISABLE_PIP_VERSION_CHECK=1` to every tool cleaner it starts. The install and release-build scripts also set `DO_NOT_TRACK=1`, `HOMEBREW_NO_ANALYTICS=1` and `PIP_DISABLE_PIP_VERSION_CHECK=1`; nothing in the tool reports usage anywhere.
- **Private, bounded local state.** The launchd error log is created 0600 and truncated above 1 MiB on scheduled ticks and schedule status checks. Scheduled ticks now remove dated receipts older than 30 days, but only when the cleanup owner journal is settled; an unfinished run keeps its receipts for review.
- **dedupe-clones reaches dependency trees in worktrees and checkouts.** On a busy machine 17 GB of byte-identical files sat in the `node_modules` of agent worktrees, coordinator job folders and live checkouts, and the pass planned 0: it walked only TrimReaper's own job folders and agent scratch, kept a 256 KB size floor and a six-hour quiet window. It now also walks every `node_modules` found by name in the clone bases (bounded in depth and time) and the coordinator job folders the batch list command reports idle. Inside a dependency tree the floor is 16 KB and the quiet window 30 minutes; a repository's own files keep the strict rules. Protected leaves (`.wrangler`, `.vercel`, `.env*`, `.dev.vars*`) are never entered, nested roots are walked once, and an unreadable job list adds nothing and is named. Clones go through `clonefile(2)` directly instead of one `cp -c` per file. First run on that machine: 72 111 files, 6.2 GB freed (filesystem delta), nothing deleted.
- Documentation: `docs/updates.md`; `PRIVACY.md` lists the one network request, the commands TrimReaper starts, every file it writes with how long it stays, and how to remove it all; short README Updates and Privacy sections; the `updates` config key. `tests/test_privacy.py` fails if a telemetry/analytics package or endpoint is reintroduced, if a network call appears outside the release check, if the third-party telemetry opt-outs change, or if the private-permission and retention guarantees regress.

## 0.25.0 (2026-11-25)

- **Batch coordinator job status (`coordinatorJobListCommand`) eliminating N+1 hangs.** `coordinator-outputs` now supports a single-call batch command (`policy.coordinatorJobListCommand`, accepting the same JSON shapes as `offload.jobStatusCommand`) during planning, falling back to `coordinatorJobCommand` only for bounded misses and fresh pre-removal verification. `clean_coord_gates` also verifies regenerable folder shape before querying job status, avoiding unnecessary subprocesses across thousands of directories.
- **Verified TrimReaper offload symlink handling in Git safety checks.** Generalized `reap_offload_hop` so `reap_git_metadata_gate` resolves both `gitdir` and `commondir` pointers crossing a verified, uid-owned TrimReaper offload symlink anywhere under `reap_home()` (not only `scratchRoot`), and `reap_git_clean_walk` no longer aborts with `git-unsafe-index:non-directory-ancestor` when a tracked directory ancestor is a verified TrimReaper offload symlink (so `git status` still inspects and reports real changes safely). Unverified, arbitrary, chained, or foreign-owned symlinks continue to fail closed.
- **Consistent git-tracked env template handling across all repository paths.** `reap_repo_templates` extends the existing tracked env-template exception (`.env.example`, `.env.local.example`, `.dev.vars.sample`, `.env.template` tracked in Git's index) to `job-cache-subdir` repositories, `agent-scratch` repositories (evaluated lazily and deadline-bounded in `reap_scratch_idle_proof`, plus `reap_item_strict`), and `clean --only worktrees` (`clean_worktree_gates` / `clean_size_all` / `clean_remove_folder`). Untracked env templates and real `.env*`/`.dev.vars*`/`.wrangler`/`.vercel` leaves remain strictly protected.
- **Expanded generic macOS and developer reclaim rules (`clean.py`).**
  - `project-dependencies` now covers SwiftPM `.build` (beside `Package.swift`), `.cloudflare`, `.open-next`, and `.output` (beside their manifests, git-ignored, untracked, and idle).
  - `cargo-registry` now also reclaims `~/.cargo/git/checkouts` when Cargo/rustc are idle (leaving `~/.cargo/git/db` intact).
  - Added `swiftpm-cache` (`~/Library/Caches/org.swift.swiftpm`, `~/.cache/org.swift.swiftpm`; preserves `~/Library/org.swift.swiftpm/{configuration,security,swift-sdks}`), `core-simulator-caches` (`~/Library/Developer/CoreSimulator/Caches`), `dev-tool-caches` (idle `~/.cache` / `~/Library/Caches` entries for Puppeteer, Cypress, Electron, Ruff, Mypy, node-gyp, TypeScript), and `darwin-user-caches` (idle `clang`, `com.google.chrome.for.testing.helper`, `org.swift.swiftpm`, `node-compile-cache` inside macOS per-user `_CS_DARWIN_USER_CACHE_DIR`).
  - `rust-build-output` now discovers detached Cargo targets (`CARGO_TARGET_DIR` carrying valid `CACHEDIR.TAG` under agent scratch and user temp, even inside recently touched parent scratch folders) and removes only idle `debug/` and `<profile>/incremental/`, preserving `release/` binaries and bundles.
  - `compress-logs` adds opt-in `policy.compressLogsMode: "gzip"` (default remains transparent `"apfs"` via `afsctool`) to verify and `.gz`-compress idle history logs recursively via private `0o600` temp files and atomic `os.link`.
  - Report-only `clean_inventory()` now includes `~/Models/*`, macOS APFS purgeable capacity (`NSURLResourceValues` via stdlib `ctypes`), and full snapshot listings.
- **Dangling offload symlink cleanup (`trimreaper offload prune-dangling`).** Safely unlinks broken home symlinks whose leaf target inside a verified, mounted, initialized `offload.root/home` is gone while its parent directory remains present (with `--dry-run` support and receipts); fails closed when the overflow drive is unmounted or `offload.root` is missing/uninitialized.
- **Bounded top-down disk hog diagnostic (`trimreaper audit` + MCP `audit` tool).** Read-only, metadata-only, protected-leaf-pruned volume audit reporting writable `df` occupancy, macOS APFS purgeable space, local snapshots, swap, TrimReaper's own launchd schedule plist state, offload status, sparse-vs-allocated VM/Docker images, TCC/root-opaque accounting gap, and per-hog TrimReaper coverage explanations.

## 0.24.10 (2026-11-25)

- **Documentation only.** `reap_scoped_fence`'s docstring called the audit's hard ceiling the default `deadline`, while the default has been `reap_scoped_deadline()` — the listing's own slice, never more than that ceiling — since 0.24.8. The docstring now names the real default and the helper that decides it. No code, test or behaviour change.

## 0.24.9 (2026-11-24)

- **Documentation only.** The 0.24.8 headline claimed that *every* branch of a stored hold spends only the listing's slice; that was true of the `dist` walk and false of two other walks a cached hold can reach. The 0.24.8 entry now states the claim it can prove and names `reap_scratch_regen_quiet` (its own 60 s idle budget) and `reap_scan_clone` (entry-count bound) as unbounded by `reap_scoped_deadline`. No code, test or behaviour change.

## 0.24.8 (2026-11-24)

- **The `dist` walk of every stored hold spends only the listing's own slice.** 0.24.7 bounded the `dist` walk the name-fence branch starts, but a stored hold re-derived through `reap_item_retention`'s scoped branches (cache worktrees, scratch checkouts) still called `reap_scoped_fence` without a deadline, so `reap_dist_keep_reason` fell back to the whole audit's ceiling. One helper, `reap_scoped_deadline()` — `min(reap_name_scan_deadline(), ceiling)` — now decides that time in one place: `reap_scoped_fence`, `reap_name_fence` and `reap_dist_keep_reason` all default to it, and the three scoped branches pass it explicitly.
- **A stored `quietReason` is never shown as current and never written back.** `reap_stored_hold` builds the reported hold from the derivation just made: a reason an earlier pass stored is dropped when that derivation proves none, replaced when it proves a different one, and `quietReason` (part of the stored identity) is never carried along from an old entry. The state still stays blocked and a cached entry still never authorizes a removal.
- Regression tests in `tests/test_quiet_reason.py`: a scoped stored hold walks inside the listing's slice, and a stored reason does not survive a derivation that proves none.
- Two walks a cached hold can still reach are **not** time-bounded by `reap_scoped_deadline`, and this release does not change them: a cached `scratch-regenerable` hold whose `dist` has no fence can reach the scratch idle walk (`reap_scratch_regen_quiet`, its own 60 s budget plus a git probe), and a cached clone `dist` can reach `reap_scan_clone`, which is capped by entry count and depth rather than time. Both predate this release; a cached listing still never authorizes a removal either way.

## 0.24.7 (2026-11-24)

- **The fence derivation spends only the time the caller can afford.** `reap_scoped_fence` now takes a `deadline` and passes it to `reap_dist_keep_reason`, so a cached listing's stored hold walks its `dist` inside the few seconds `reap_audit_cached_retention` gives that hold — `min(nameScan, ceiling)` — instead of the whole audit's ceiling, and a listing with no slice left starts no walk. `reap_name_fence` takes the same deadline. A `dist` walk that runs out of time keeps the folder and says `dist-scan-deadline`, which is the engine's own answer, never a guessed reason.
- **A stored reason is no longer shown as current.** `reap_audit_cached_retention` labels a stored hold only from the derivation it just ran; it no longer falls back to the `quietReason` an earlier pass stored when the fresh derivation proved nothing. The state still stays blocked and a cached entry still never authorizes a removal.
- Regression tests in `tests/test_quiet_reason.py`: the cached hold's `dist` walk gets no more than the listing's slice, and a spent slice starts no walk at all.

## 0.24.6 (2026-11-24)

- **A kept folder is named by the fence the engine derives, never only by its bare class.** `reap_item_retention` left a `dist` it keeps for a structural reason (`dist-not-web-output`, `dist-release-shaped`, `not-at-package-root`, `target-without-cargo`, `below-pressure-threshold`) reporting `retention-preserved:unmarked`, so an audit line and a guarded reap refusal said nothing about why the folder stayed. Every guarded refusal for an `unmarked` hold, and every fresh derivation, now names that fence; the fence is a label only, never compared and never an authority. `reap_audit_cached_retention` also states the fresh fence for a stored hold it keeps (a cached entry still never authorizes a removal and a hold the engine now derives as disposable is still shown as `audit-retention-changed`). Regression tests in `tests/test_quiet_reason.py`.

## 0.24.5 (2026-11-24)

- **Linear-time blocker checks across thousands of jobs.** Added `jobs_terminal_id` index in the store schema and a thread-local `reap_blocker_scope(conn)` index (preserving the existing 4-argument `reap_job_blocker` signature for custom host overrides) across `reap_tick`, `reap_pinned_pressure_pass`, `evidence_expiry_tick`, and `reap_audit_inner`. Eliminates the O(N²) full-table scans that exhausted the 60-second tick budget at ~4,700 jobs before deleting a single item.
- **Stat-cached config reads and per-pass worktree memoization.** `host.config()` caches parsed config keyed on `(st_mtime_ns, st_ctime_ns, st_size, st_ino)` while continuing to validate `diskVolume` on every hit. `clean_linked_worktrees` memoizes per clean pass while skipping the memo on fresh pre-removal safety gates (`table is None`).
- **Safer offload and verifier checks.** `offload.move_one` re-checks live job status after copying (cleaning `.partial` on errors), rolls back the holding rename and removes the orphaned overflow copy if `os.symlink` fails, and writes an `offload-rollback-failed` receipt if rollback itself fails. `reap_verifier_accepted` rejects verifiers bound to a different target job via explicit meta (`targetJob`, `target_job`, `verifies`) or job IDs mentioned in the title/summary.
- **Automatic swap reporting.** `clean_auto` and `clean_steady_tick` now run `clean_swap_report` so large swap holders surface automatically without needing a manual `clean` run. Regression tests in `tests/test_perf_and_safety_0245.py`.

## 0.24.4 (2026-11-24)

- The clean pass's job sweep looks only at jobs that still hold something on disk (a cache folder, a named clone, a declared
  worktree), newest first. With 4,600 finished jobs it spent its whole time budget on empty old ones (`job-sweep-time-limit`, 0 jobs
  looked at) and never reached the recent jobs that hold the space.
- `clean`'s report lists swap (`kind: swap`). Above 16 GB it warns (`swap-large`) and names the processes holding the most compressed
  memory: a leaking system daemon (fseventsd at 78 GB) had put 66 GB of swap on the disk while every pass removed folders.
- A worktree at `<cache root>/J-NNNN/<name>` is judged by job J-NNNN (finished and concluded windows apply) instead of the one-day
  window its own name implies. Only that exact place; no other ancestor's name names a job.

## 0.24.3 (2026-11-24)

- A `verifier:<job>` cleanup source makes a job concluded only once that verifier job is done and its own summary leads with an
  acceptance (`verified:`/`accepted:`). A verifier records before it reports, so a running verifier, one that later rejected, or one the
  store does not know proves nothing. (Review of the UltraTerm integration.)

## 0.24.2 (2026-11-24)

Re-review of 0.24.1:

- `concludedSources` fails closed. With a cleanup store that records a `source`, an empty, missing or malformed allowlist concludes
  nothing (a string is not iterated as characters), and a record that names no job (`job_id` empty) says nothing about any job.
- Release output is looked for at every depth the clone scan reaches (a workspace package's `dist`, a nested Cargo `target`); a scan
  that did not finish keeps the clone.
- An evidence pass that lost its result receipt stops as `result-receipt-unavailable`, so the dead-owner review leaves it to a person.

## 0.24.1 (2026-11-24)

Review of 0.24.0 (four blocking findings, all closed):

- A `closed` cleanup record alone no longer makes a job concluded when the host says why it closed the worker. `concludedSources`
  (prefixes of the record's `source`) names the reasons that mean the work is over and accepted, e.g. `verifier:`, `verifier-done:`,
  `readonly-done:`; a rejection with its finding still open, a deferred review or a parked worker keeps the day windows. A record that
  names another job (`job_id`) on a shared terminal says nothing about this one, and the close itself must have settled 15 minutes.
  A concluded job also keeps its folders while an unfinished job names it in `continuationOf`, `repairFor` or `dependsOn` (a list or
  one id).
- Release output keeps its window. A whole clone that expires only through conclusion stays while it holds a `dist`, `out`, `build`,
  `release` or `unz` folder that is not provably plain web output, or a release-bearing Cargo target; the `dist` rule itself uses the
  real `cloneExpiryDays`.
- A stopped cleanup run is reviewed automatically only when nothing in it was half done: a `partial:`/`changed:` stop, a lost receipt
  or a `partial`/`preserved-state-changed` result keeps it for a person, and the generated report names the stop reason.
- The archive of a concluded job's folder keeps everything: the evidence cutoff uses the real `evidenceExpiryDays`, and files outside
  any repository are archived while the window has not passed.

## 0.24.0 (2026-11-24)

- Concluded jobs lose their folders at once (`concludedExpiry`, default on). A finished job's worktrees, clones and cache folders waited
  `cloneExpiryDays` (3) or `evidenceExpiryDays` (14), and the clean pass's worktree rule a further day of quiet, even after a verifier
  had accepted or rejected the job and its worker was closed: about 30 GB of such folders sat on a 90%-full disk. A job counts as
  concluded when it is done, failed or cancelled (an interrupted one only through its finished continuation chain), has settled, its
  worker terminal's cleanup record is `closed`, and no job in its continuation chain is live. Its folders then go in the next pass;
  every other gate still runs (open handles, claims, pins, retention markers, protected names, git proofs, unsaved work archived first).
  `concludedExpiry: false` restores the day windows.
- A `stopped` cleanup handoff whose owner process is gone is reviewed from its receipts like an `interrupted` one, instead of blocking
  every later clean until a person acknowledges it (30 such manual acknowledgments so far; one stopped evidence pass blocked cleaning
  again within the hour after 0.23.10). A live or unknown owner still needs a person.

## 0.23.10 (2026-11-24)

- A killed cleanup run no longer blocks every later clean. A `started` handoff whose owner process is gone was auto-reviewed only when
  it had written no receipt; one that had (even only refusals) needed a person, so a tick killed at 11:10 with seven refused receipts
  made 125 automatic cleans refuse with `cleanup-handoff-incomplete:previous-worker` for five hours with the disk at 90%. Such a run
  now gets the same generated, receipt-backed acknowledgment report an `interrupted` one gets; a live owner or unreadable receipts
  still wait for a person.
- Delete first, offload as the fallback. `offload.toPercent` sets offload's own goal (default: cleanToPercent). With it above
  cleanToPercent, the clean pass deletes down to cleanToPercent first and offload moves folders only while the disk is still above
  toPercent.

## 0.23.9 (2026-11-24)

- Offload moves a tree that holds AppleDouble files. The copy used `ditto`, which folds a `._name` file (an unpacked zip's `__MACOSX`
  folder) into the copy's metadata, so the copy never matched the original's signature: the folder was planned and refused on every pass
  (36 times a day for each of four folders on the operator's Mac) and never moved. The copy is now `cp -pPR`, which keeps every name,
  extended attributes (resource forks included), modes, times and symlinks as links.
- An existing overflow destination is set aside, never deleted and never a reason to stop. 0.23.2 refused it, so a folder whose link had
  been replaced by a real folder was re-planned and refused forever. The older copy now moves to `.offload-<name>.superseded-<time>`
  beside it (dot names are never pruned), a `offload-superseded` receipt records where it went, and the home folder moves.
- A repository's own test data named `fixtures` no longer pins the repository on the internal disk. Only job scaffolding counts: a
  `fixtures` folder directly inside a job folder (`J-1234/fixtures`) or one holding a `ut-fixture-*` folder. A repository's `tests/fixtures`
  or `scripts/fixtures` moves with it; 15 repositories and worktrees (34.7 GB) were held as `holds-fixtures-never-moved` before.

## 0.23.8 (2026-11-24)

- The shipped-copy rule reads the folder being swept, not the volume above it. `clean_regen_shipped` tested every component of the absolute
  path, so a bundle-named ancestor of the sweep root (an overflow volume mounted under `Something.app`, a home folder inside a vendored tree)
  made every candidate below it `vendored-path`; it now reads only the components below the root being swept, exactly as the derived sweep's
  `reap_derived_placement` reads the parts below its item root, and the overflow and offload callers pass their root through
  `clean_regen_gates`. (Review of 0.23.7, J-4653.)
- A home-side link must point into the overflow copy to start the proof. `clean_overflow_home_side` stopped at the first link on the item's
  home path and read the folders above it, without checking where the link went: a link to some third place would have proved the item from
  the wrong tree. It now compares the link's real target with the overflow counterpart and refuses the item by name
  (`home-link-not-overflow`) when they differ, which keeps it rather than sweeping it. (Review of 0.23.7, J-4653.)
- The shipped-bundle test carries a positive control: a plain install beside the bundle in the same job folder that the same pass does sweep,
  plus a test that a bundle-named ancestor of the sweep root is not evidence and a test for the home-link mismatch. Both new behaviour tests
  fail against 0.23.7. (Review of 0.23.7, J-4653.)

## 0.23.7 (2026-11-23)

- The overflow sweep never calls a shipped copy build output. A `node_modules` or `__pycache__` inside an application bundle (`.app`,
  `.framework`, `.xcframework`, `.appex`, `.bundle`), its `Contents` tree, or a vendored tree (`vendor`, `third_party`, `runtime`, …) is no
  longer discovered there, and a gate refuses such a path by name (`vendored-path`) should discovery ever name one; the rule is the one the
  reaper already applies to a worktree's derived dirs. 2,509 items (592 MB) of an unzipped UltraTerm build on an overflow volume were held as
  `retention:ambiguous`; the real cause was the second fix below, and sweeping them would have broken the staged app.
- A home-side link no longer makes the proof of what stayed in home unreadable. A keepFolder job keeps its overflow folder as a symlink in
  home; the proof walks the folder's home path to look for a repository or a retention marker above it, and it used to open the components
  *below* that link, which are the overflow copy's own folders: a link anywhere on the path (the reader refuses every symlink component, by
  design) made every such folder unprovable, so each regenerable folder under a keepFolder link stayed `retention:ambiguous` for good. The walk
  now starts at the first link's parent and reads only the real home folders above it; a marker there still keeps the folder, and an item
  inside a shipped bundle is not discovered at all.

## 0.23.6 (2026-11-23)

- The cached retention re-derivation is bounded work. Proving a whole-folder candidate walks names only, under a name-scan
  deadline of two seconds for one stored hold and ten for a whole listing (the other cached checks keep their own entry
  caps), and a hold the budget did not reach keeps its stored answer; a scan that runs out of time keeps the folder (it may
  be relabelled to the hold that stopped it, `retention-preserved:ambiguous`, never to a disposable answer), so a listing
  can never turn a partial scan into a reapable one and a cached listing cannot spell a 120 s status guard from walks no
  one bounded. (Review of 0.23.5.)

## 0.23.5 (2026-11-23)

- A cached per-job audit keeps the identity its retention is derived from (`owner`, `root`, `jobs`, `ownership`, `link`,
  `source`, and the derived `retention`/`quietReason`), and a cached listing re-derives retention from that identity, so a
  retention clock that moves inside the day-long cache window (`evidenceExpiryDays`, a job's `finished_at`) can no longer
  leave a folder shown as `retention-preserved:unmarked` while a fresh pass derives `disposable`. A stored hold whose
  retention no longer holds is renamed `audit-retention-changed` and stays kept: a cached entry still never authorizes a
  deletion. The record now carries a shape version; a record of another shape is never read, so the job is reported
  pending and audited afresh instead of surfacing a verdict nothing can re-derive.

## 0.23.4 (2026-11-22)

- The temp cleaner never removes `jiti`, the TypeScript transpile cache that running Node tools import modules from by exact file
  name. Removing it under a live process made the next import fail with ENOENT. Names that only look like it (`jiti-old`) stay
  candidates.

## 0.23.3 (2026-11-22)

- The Git metadata gate binds a linked worktree's gitdir pointer through the exact, owner-verified offload link an offloaded
  worktree was moved under, so an offloaded cold folder no longer reports `git-error:unsafe-metadata:symlink` on every pass.
  Every other symlink is still refused; the canonical overflow path is used for the metadata walk and Git binding.

## 0.23.2 (2026-11-21)

- Offload refuses every existing overflow destination, including one whose name ends in `.partial` (the interrupted-copy leftover is
  a separate `.offload-<name>.partial` file beside it, which the copy already clears), so an only copy is never deleted.
- The archive's model-weight skip looks only inside the item (its own folder name and the path within it), not at folders above it.
- Offload refuses a folder with more than 2000 children (it cannot prove none holds fixtures) and one with a child named
  `fixtures` or `ut-fixture-*`.

## 0.23.1 (2026-11-21)

- Review fixes for 0.23.0. A finished job's fixtures are disposable only under a missing or evidence-class job marker: a customer,
  release or ambiguous job marker keeps them. The model-weight skip in an archive tests the file's own path, so a weight in a
  repository outside any fixtures folder is still saved. Offload also refuses a folder whose children hold a fixtures folder.
- Offload refuses to replace an existing overflow destination with a named error unless it is a `.partial` left by an interrupted
  copy. If a home symlink was replaced by a real folder of the same name, that folder may be the only copy: nothing is deleted.
- Offload rechecks open holders immediately before the swap, whether or not its own regeneration touched the folder.

## 0.23.0 (2026-11-21)

- Fixtures of finished jobs are disposable scaffolding, never evidence (a finished job kept 14.7 GB of model weights). Once the job
  finished evidenceExpiryDays ago, its `fixtures` folder is reapable even under a job-level evidence marker; only a marker on the
  fixtures folder itself keeps it. Model weights (.safetensors, .gguf, .pt, .ckpt, .bin over 100 MB) in a fixture are never saved
  in an archive. Every other gate (protected leaves, secret material, open handles, owner proof) still applies.
- Offload never moves a fixtures folder or a job folder holding one: delete or keep only.
- The cleanup lock wait backs off (0.05 s doubling to 2 s) and the fixture wait default is 120 s instead of 2 s.

## 0.22.3 (2026-11-21)

- Third review round. The overflow sweep also checks the home folder a moved folder came from: a retention marker or repository at a
  job's home root (the kept folder that holds links) keeps the moved children. Before a folder whose output offload deleted is swapped
  for its link, the open-handle check runs again.

## 0.22.2 (2026-11-21)

- Second review round. Offload plans which folders will move (size, goal, limit and free-space rules) before it deletes anything, so a
  folder that stays loses no output; its own deletions no longer make a kept folder's siblings look active. The overflow sweep looks at
  what stayed behind in home: a repository above a moved folder, or a retention marker above it, keeps the moved copy. A job folder
  holding a release artifact is never expired on the overflow.

## 0.22.1 (2026-11-21)

- Review fixes for 0.22.0. Offload deletes regenerable output only in folders it then moves: a folder it keeps (dirty git, recent change,
  release workspace, live sibling, size or goal limits) loses nothing. The git proof now reaches the repository above the candidate
  (not only inside it), and output whose git dir is gone is moved whole instead of deleted. Reads are ignored only for folders that
  name a job. The overflow sweep skips folders of jobs that are not finished, checks the tree is quiet, and removes the keepFolder
  links left in home.

## 0.22.0 (2026-11-21)

- `offload run` deletes regenerable output instead of moving it. Inside each candidate folder, `node_modules`, `.next`, `.open-next`,
  `.astro`, `.turbo`, `__pycache__` and a Cargo target's `debug`, `incremental` and `release/{deps,build}` go through the cleaner's guarded
  removal first (protected leaves never entered, git must ignore it and track none of it, no process holding it, a manifest beside a
  dependency folder, no release artifact), and only what remains is copied to the overflow volume. Release bundles stay. A live or unknown
  job's folder is untouched. The result lists them under `regenerable` (a dry run shows what would be deleted, not moved).
- A job folder's reads no longer hold it back. TrimReaper's and the job tool's own scans reset access times, so `read-within-5min` kept
  folders nobody used. Job sources are judged by content changes and open handles only; other sources keep the read window.
- A git error is named: `git-error:metadata-unavailable:<cause>`. A finished job's worktree whose git dir was deleted has no history to
  lose and now moves instead of staying forever.
- The overflow volume has retention. New clean rule `overflow-retention` (also in the steady pass) removes regenerable output found there
  and the folders of jobs finished more than `archiveExpiryDays` ago, unless a retention marker or protected name is inside; the link left
  at home goes with it.

## 0.21.1 (2026-11-20)

- A status audit whose time budget is already spent no longer reports a job as having nothing to reap. The job's name scan got a
  deadline that had already passed, found no folders, and the audit remembered that as "no items". The scan now always gets a
  short first look, and a scan cut short is never remembered as empty.

## 0.21.0 (2026-11-20)

- A folder a running job merely started in no longer holds other jobs' finished work. A declared path that is a collection root
  (`/`, the home folder, a clone base such as `~/dev`, `~/.cache`, the job-cache root, the agent-scratch root, or any folder above one)
  now claims nothing below it; only a specific worktree or folder still does. Before, one job running from the home folder kept
  about 6 GB of finished jobs' folders under `claimed-by`.
- The CLI-release proof no longer fails on a large Homebrew Cellar. The Cellar has its own allowance (60000 entries) apart from the
  tool's own places (5000), so `references-unproved:more-than-5000-entries` no longer keeps every old release. A Cellar past its
  own allowance still keeps everything.
- The automatic clean pass names its top five blockers by bytes (was three) so a pass that frees nothing says why.

## 0.20.3 (2026-11-19)

- The installer no longer reports success while the `trimreaper` command on PATH is still an older copy. When
  `~/.local/bin/trimreaper` belongs to something else (for example a pipx install), the new version is still installed in its
  private folder, but the installer now exits 3 and says how to fix it (`pipx uninstall trimreaper`, or remove the file, then run
  the installer again). Before, it exited 0, so an upgrade looked done while every `trimreaper` call ran the old version.

## 0.20.2 (2026-11-18)

- Disk pressure now reaches the build output that actually fills the disk. 70 GB of job cache folders held `node_modules`, `.next`,
  `dist` and Cargo `target` dirs that pressure never saw, because each `J-NNNN/<dir>` was one opaque item.
  - A git worktree or clone inside a job's cache folder is scanned: its derived dirs are items of their own
    (`job-clone-regenerable`, ownership `cache-worktree`), released under pressure by parked and interrupted jobs and
    after a finished job settles (`dist`: under disk pressure only, never because a job finished or a timer elapsed). A cache folder
    that is itself a Cargo target dir (`J-NNNN/target-rust`) is released the same way.
  - What counts as derived (review fixes): the dir's OWN path must be what git ignores (an ignored ancestor refuses it, for named clones
    too), it must not sit below a `vendor`/`.vendor`/`runtime`/`third_party` folder, and it must sit at a package root
    (`node_modules` and the other JS outputs beside a `package.json`; `dist` beside one or a recognised build config). So a
    vendored runtime's `lib/node_modules` or a `.vendor` copy is never offered. A `target` counts only with Cargo's own mark: a valid
    `CACHEDIR.TAG` or a `.rustc_info.json` that parses as Cargo's cache (`{}` no longer does).
  - `dist` is reclaimable only when EVERYTHING in it is recognisable web/build output (an allowlist: `.js .mjs .cjs .map .css .html .json
    .wasm .d.ts`, images, fonts, and only `robots.txt`, `LICENSE*` and `*.LICENSE.txt` as text). Anything else keeps it, in or beside it: an installer, an archive of any format (`.zip`, `.tar.*`,
    `.7z`, `.vsix`, `.jar`, `.snap`, `.flatpak`, `.nupkg`, `.crx`, `.xpi`...), a `.blockmap`, a channel manifest (`latest*.yml`,
    `beta-mac.yml`, `release.json`, `appcast.xml`), an app bundle, a release folder, a link, a nested git repository (a gh-pages worktree)
    or a file of a type nobody listed. A `node_modules`/`dist` below a packaged `*.app`, `*.framework` or `Contents` folder is a shipped copy
    and never offered. A disposable marker on a derived dir no longer lifts these fences (Cargo's mark, placement, the `dist` allowlist
    and its pressure rule).
  - A `dist` also needs a positive build signal beside it, or it stays as possibly hand-made: a bundler config (vite, webpack, rollup, esbuild,
    astro, next, tsup, parcel, svelte), a tsconfig whose `outDir` is `dist`, or a `package.json` whose `scripts.build` is set or whose
    `main`/`module`/`types`/`bin`/`exports`/`files` point into `dist`. A versioned subfolder (`v1.2.0`, `1.2.0`) is a release shape and keeps it.
    The dist scan stops at the audit's hard ceiling and keeps the dist when time runs out.
  - A parked or interrupted pinner (`awaited-by`, or a host's input pin through `reap_pin_released`) stops holding pure derived output under
    pressure only when it rebuilds that output itself: it works inside the very checkout, and an interrupted one has no live continuation.
    A producer's output that a consumer merely reads stays pinned. Every pinner is asked, not only the first one named, and the audit and the
    removal ask the same question for a host's input pin (the pinner its blocker text names); the audit looks a job's pinners up once.
  - The git proofs of a derived dir (git-ignored, tracked-free, no ignored ancestor) are asked again immediately before the removal, with the
    locks held; retention, Cargo's mark, placement, the release fence and the pressure reading were already recomputed there.
  - Agent-scratch checkouts lose their derived dirs (and `dist`, with the same fences) under pressure once quiet, whatever the checkout's own
    unpushed commits or edits; the checkout and its commits are never touched.
- The audit budget is the policy key `reapAuditSeconds` (60). The tick's audit escalates it (2x, up to 8x, never above 480 s whatever
  the policy says) while its previous audit was incomplete. Agent scratch is audited first, within 40% of the budget, and the job audits keep
  their own 40%; each folder gets an even share of what is left, and nothing is promised after the deadline: the whole audit stops
  sizing at 1.25x its budget (a size past it is a lower bound). A size that hit its limit is a lower bound (`bytesLowerBound`,
  `summary.unreapedBytesIsLowerBound`), and a folder's size is never floored to 0. The worktree scans and every git probe of an audit stop at
  that same ceiling too, and an audit outside the tick (`reap-status`, explicit `--budget` included) is capped at 90 s whatever the policy
  says, so even its 1.25x ceiling returns inside the 120 s shell guard.
- Tests no longer scan this machine's shared and per-user temp folders.

## 0.20.1 (2026-11-15)

- Cleanup owners can wait briefly for a busy lock and preview interrupted handoffs without changing them. A timed-out wait says how long it waited and when to retry; any journal snapshot is explicitly unverified.

## 0.20.0 (2026-11-15)

- New clean targets for space that had to be reclaimed by hand (a disk at 88% brought to 70%). Each goes through the guarded
  removal and its own proofs; `clean --dry-run` lists what each rule would reclaim in `byRule`.
  - `cli-releases`: side-by-side releases of self-updating tools in `~/.local/share/<tool>/releases/<version>/`. The newest
    three stay (`cliReleasesKeep`), and so does every version a process uses (working directory, open file, command line),
    a link points into (the tool's `current`, a bin folder's command, a Homebrew Cellar keg) or a settings file or wrapper
    names. A settings file that cannot be read keeps every version.
  - `coordinator-outputs`: Rust `target`/`*-target`, `node_modules`, `dist` and `.cloudflare` inside coordinator job folders
    (`coordinatorRoots`, default `~/.cache/ut-coordinator`), once the job is done, failed or cancelled (asked through
    `coordinatorJobCommand`, default `ut-coordinator job-get`), or parked or blocked and untouched for 24 hours. Never notes,
    reports, evidence, handoffs or sources; in a git checkout only folders git ignores and tracks nothing of.
  - `release-scratch`: in `rel-*` release folders (`releaseScratchRoots`, default `~/.cache/agent-scratch`), the
    `src-tauri/target` of a release worktree whose HEAD is on `origin/main`, `unz` folders and staged `out*` folders but
    the newest two, when nothing uses the release folder.
  - `temp-build-caches`: `node-compile-cache` (was a day, now an hour), `*-publish-check.*` and `oss-leaks-*` in the temp
    folders after an hour unused. They are no longer part of `agent-leftovers`.
- Package caches have size thresholds: `uv cache clean` from 2 GB (the routine `uv cache prune` below), npm's cache is left
  alone under 256 MB, and the new `cargo-xwin` target removes cargo-xwin's downloaded SDK from 512 MB. Each only while its
  tool is not running.
- The report lists each Colima VM's disk file with its occupied size and the steps that shrink it. `clean --trim-vm` runs
  them for a VM that was stopped: start, prune unused images, volumes and build cache, `fstrim` the data disk inside the VM
  (the step that returns the space to the Mac), stop. A running VM is never touched.

## 0.19.8 (2026-11-15)

- Offload no longer moves a folder that is in use for work. An hour without writes and no process holding the folder
  open counted as idle, so a pause between two steps of a release was enough: a release's worktree, its build folders and
  its artifacts awaiting publication moved to the external drive after its tests passed, and the next step refused to build
  from another volume. The folder is now read for signs of work, with no marker to remember. A git repository or worktree
  inside it with uncommitted changes, unpushed commits on its branch, or a branch with no remote upstream stays
  (`git-dirty`, `git-unpushed`). A file read within the quiet time counts as use where the volume records access times
  (`read-within-<n>min`). Where it does not, the receipt says only changes counted. A release workspace holding built
  output (`out`, `dist`, `release`, `unz`) stays with all its subfolders (`release-artifacts`); the names are
  configurable (`releaseArtifacts`, `releaseMarkers`, `releaseNamePattern`). A clean, fully pushed, idle worktree still moves.

## 0.19.7 (2026-11-15)

- Browser builds that an installed Playwright still needs are kept. When two projects on different Playwright versions
  shared one browser cache, the `playwright` cleanup removed the older project's builds because the newer project had
  newer ones, and that project's browser tests then failed with `Executable doesn't exist`. Cleanup now reads the
  installs Playwright registers in the cache (`.links`) and keeps every build one of them lists, checking again just
  before removal. A build less than an hour old is also kept, so a download in progress is never removed. The newest
  build of each browser stays, as before.

## 0.19.6 (2026-11-15)

- A busy cleanup lock now explains that the holder and lock age cannot be verified until the lock is released. Locking and removal checks are unchanged.

## 0.19.5 (2026-11-15)

- MCP rejects explicitly supplied non-object params and tool arguments, including null, false, zero, empty strings and empty arrays, instead of silently treating them as omitted. Omitted objects still use the existing defaults. No removal rules changed.
- Setup uses the published installer URL. The shorter README links to a cleanup reference with corrected archive, stash and steady-pass descriptions.

## 0.19.4 (2026-11-14)

- The in-use check now sees a temp folder that a running process names by its short path. A process names its temp folder
  the way it was given it (`/var/folders/...`, `/tmp/...`), and the check compared only the resolved `/private/...` form
  against command lines, so a folder a live program still passed to its helper looked unused and the leftovers pass removed
  it (2026-11-14: a terminal session's generated config folder; every restart of that session then failed at start). Both
  spellings are looked for, and the match must start at a path boundary as well as end at one.

## 0.19.3 (2026-11-14)

- `offload` with `keepFolder` no longer moves a subfolder while the kept folder is in use through a sibling that an earlier
  pass already moved. That sibling is now a link; the scan used to skip it, and a process working inside it was seen at its
  real path on the overflow volume, not under the kept folder. Links whose target is under the overflow root are now
  checked for a working directory or open file too, and a link that cannot be resolved keeps the folder.
- The kept folder is checked again just before the original is swapped for a link, so a sibling that changes during a long
  copy stops the move (nothing is removed; the error names the cause).
- One scan bound (time and entries) now covers all siblings of a kept folder instead of resetting for each, and siblings
  the pass already measured as candidates are not walked twice. A bound hit still keeps.
- A command line only counts as naming a folder at a path boundary: `.../J-00012/x` no longer holds `.../J-0001`.

## 0.19.2 (2026-11-14)

- `offload` with `keepFolder` no longer moves a subfolder while its kept folder is active. A cold subfolder stays when a
  sibling entry in the kept folder changed within the quiet time (the scan stops at the first recent change), or when a
  process has its working directory or a file open under the kept folder. `kept` names the cause, e.g.
  `parent-active: wt changed 12 min ago`, so `offload status` and `--dry-run` explain it. Before, a release folder whose
  `wt` was being built could lose its sibling checkout to a symlink and the packaging step refused it.
  Sources without `keepFolder` behave as before.
- `install.ps1` (the macOS-only refusal script) no longer sets `$ErrorActionPreference` at top level, so it cannot leave the user's PowerShell session in Stop mode when run with `irm | iex`.

## 0.19.1 (2026-11-11)

- `install.sh` installs the wheel with `--no-index --no-deps`, so pip can never fetch anything from PyPI during an install
  (the package has no dependencies). It also never overwrites a `trimreaper` in the bin folder that it did not write:
  its shim now carries a marker line, and a shim written by 0.19.0 that points into the tool home counts as its own.
  If another `trimreaper` is there, the install finishes and says the command was left alone.

## 0.19.0 (2026-11-11)

- One-step installers. `scripts/install.sh` (macOS) downloads the release wheel, verifies its SHA-256 before
  anything is installed, and installs it into a private venv in `~/.trimreaper` with the `trimreaper` command in
  `~/.local/bin`; re-running upgrades in place, no sudo, no shell profile edits. TrimReaper supports macOS only
  (launchd scheduling, APFS dedupe and compression, macOS ACL protection), so `install.sh` refuses on Linux and
  `scripts/install.ps1` refuses on Windows and under PowerShell 7 on Linux, each naming why and installing nothing.
  `scripts/build-release.sh` builds the release assets (wheel, both installers, SHA256SUMS) deterministically, and
  `scripts/test-install.sh` tests the installers on macOS, in a Linux container and under PowerShell 7 on Linux.

## 0.18.3 (2026-11-11)

- `reap_note_epoch` reads the colon UTC offset form `YYYY-MM-DDTHH:MM:SS+ZZ:ZZ` as well as the legacy `+ZZZZ`, so an embedding
  host whose iso() emits the canonical colon form (as UltraTerm's now does, for python 3.9 `fromisoformat`) round-trips through
  the engine. A colon-offset owner note with no recorded `pidStart` parsed as None, so a cleanup-owner pid reused by a later
  process could not be proven dead and the unfinished handoff blocked every clean until a person acknowledged it. Malformed
  times still return None; the legacy form is unchanged.
- Tests: the engine's disk reading is faked where a test needs a known level — the scratch-regeneration classes see a disk
  above the clean watermark, the steady tick/gate classes a disk below it, and the ladder classes their own fixture bytes.
  On a machine whose real disk sat at or above the warn watermark, five steady-state tests failed and the scratch tests
  silently depended on the real disk being full; both directions are now hermetic.

## 0.18.2 (2026-11-11)

- An agent-scratch folder is held only by a process inside it (cwd, open handle, or a command line naming it). The holder scope
  was the whole scratch root, so one dev server in one folder pinned every idle sibling (66 folders on 2026-11-10).
- Offloaded job-cache folders expire. A link `<cacheRoot>/J-NNNN/<name>` whose target is exactly its mirror under
  `<offload.root>/home` is listed as that job's cache folder, judged by the same retention rules (job-folder markers included),
  removed on the overflow volume through the guarded path, and then its link is unlinked. Before, links were never listed, so
  offloaded folders never expired and the overflow volume only grew.
- Roots strictly below the configured overflow home (`<offload.root>/home`, a folder below a mounted volume in /Volumes) pass
  the allowed-root check. Expired archives whose archive root was offloaded were refused as `allowed-root-inside-system-root`
  on every pass. Any other /Volumes path is still refused. Embedding hosts opt in by defining `reap_offload_root`.
- `offload run` prunes orphans first: a moved folder whose home owner is gone (the reaper expired the folder that held the
  link) goes unless it holds a preserving `.ut-retention-*` marker, its job is live, or a process holds it. A folder whose owner
  is still at home but whose link is missing is kept and reported. Receipts `offload-prune-plan`/`offload-prune-done`.

## 0.18.1 (2026-11-09)

- A merged scratch worktree is now removed under the same discipline as a whole clone. The protected-name scan runs before any
  `git status --ignored=matching`, so git never lists ignored or untracked paths in a tree that may hold a protected leaf. The
  worktree's own build-queue lock and every Cargo lock in its `target` directories are held from the plan receipt through
  `git worktree remove` (a busy lock keeps the worktree, `producer-locks` is recorded).
- `reap_pid_start` reads elapsed time (`ps -o etime=`) instead of `lstart`, which `ps` prints in the system zone while the
  caller's `TZ` could differ: with `TZ=UTC` in a UTC+ zone a live cleanup owner read as a reused pid and its note was acknowledged
  automatically.

## 0.18.0 (2026-11-09)

- A cleanup run left `interrupted` by a dead process no longer blocks every later clean until a person acknowledges it. When the
  recorded owner pid is gone, or was reused by a process that started later (compared with the `pidStart` now recorded in every
  owner note; old notes are judged by the note time), the next clean writes the acknowledgment itself: a private 0600 report built
  from the run's own receipts (deleted, retained and unresolved paths, receipt files, next safe step) and a journal line marked
  `auto` with the report path and sha256. Nothing is deleted by it: every path is re-gated by the normal sweep, including paths the
  dead run never reached. A live or unknown owner, unreadable receipts and a deliberate `stopped` handoff still need a person.
- New `scratch-regenerable` class and `reap --scratch-regen [--dry-run]` (also run by `tick`, after the other passes): at
  `cleanAtPercent`, `node_modules .astro .next .turbo target .open-next` (never `dist`, never protected leaves) of a git checkout under
  agent scratch are removed when the checkout is clean with every commit pushed and no stash, nothing in it or its git state changed
  for `scratchRegenIdleHours` (2) and nothing has it open. A linked worktree fully merged into its remote-tracking upstream, clean, idle
  `scratchWorktreeIdleHours` (6), is removed with `git worktree remove` (never `--force`). Both go through the single deletion path,
  with plan and result receipts, and stop once the disk is at `cleanToPercent`. `0` turns either rule off.

## 0.17.2 (2026-11-07)

- `tagged-caches` discovery gave every root an equal slice of the entry budget, and every linked worktree is a root, so a code
  home such as `~/dev` got about 47,000 of 3,000,000 entries and reported `discovery-incomplete` on every pass. Each root now has
  the whole budget, and one pass stops at 12,000,000 entries in total, still naming the cause.

## 0.17.1 (2026-11-07)

- `offload` source option `keepFolder`: with `children`, each child stays a real folder holding real files and only its
  subfolders move. A job store that refuses symlinks (`J-0042/coordination.jsonl`) kept failing when a whole job folder became
  a link. Links made by 0.16/0.17.0 are split, or copied back for single files, on the next pass.
- `offload status` and the return-when-live step now follow per-entry links.

## 0.17.0 (2026-11-07)

- `offload` has no fixed age. A finished job's folder moves as soon as nothing has it open; a live job's folder never moves and a
  moved one returns when its job is live again; other folders move after `quietMinutes` without a change. Largest first, stopping
  at `cleanToPercent` (`--all` moves everything that qualifies). Job state comes from the configurable `jobStatusCommand`; if it
  fails, nothing moves. `idleDays` is gone.

## 0.16.0 (2026-11-07)

- New `offload` config key and `trimreaper offload run|status|restore`: cold folders move to an external overflow volume and a
  symlink stays behind, so tools keep working. Guarded by idle time, open-file checks, a verified copy, a free-space floor on the
  volume and a durable receipt. `tick` runs it after the routine passes and skips it, with a named cause, when the drive is absent.

## 0.15.1 (2026-11-06)

Fixture removal may clear a nested Git store inside a proven scoped folder, when a host scope is set by the caller: a Git store
at the fixture root, under a protected name or under another Git store is still refused, and with no scope the old refusal stands.

- `tagged-caches` discovery no longer reports an error (and `tick` no longer exits 3) when a folder in a shared temp root is removed by
  its owner between being listed and being scanned: a folder that is gone is skipped, not refused.

## 0.15.0 (2026-11-05)

Finds the debris agents leave where earlier versions never looked, without loosening any proof.

- New `tagged-caches` clean target: folders that declare themselves caches with a valid `CACHEDIR.TAG`, found at any depth in
  the job cache, agent scratch, worktree homes, code homes and the user temp folder. Idle `taggedCacheIdleHours` (6), nothing
  open, no build tool running, no release artifact, no retained or protected names, not a job or task root. Cargo targets stay
  with `rust-build-output`; code homes are not swept by the steady pass.
- Dependency and framework output nested anywhere inside a job folder of a job that is no longer live goes after 6 idle hours,
  with the usual git proofs.
- Agent scratch and finished jobs whose only blocker is unsaved git work are archived (unpushed commits as a verified bundle,
  dirty and untracked files, files outside every repository, stray git directories whole) and then removed after
  `unsavedArchiveDays` (7), in the routine pass. Linked worktree entries are forgotten in the main repository; nothing is
  removed while that repository is busy.
- `interruptedExpiryDays` (7): an interrupted job with no continuation or successor ages like a failed one.
- The agent-scratch listing resumes where the last pass stopped and reuses idle proofs only while a folder is unchanged, so
  every folder is proved within a few passes; removal always proves afresh.
- `archiveBundleMode: "thin-local"` stores only what a persistent main repository lacks, pins that history there with
  `refs/trimreaper/thin/<archive-id>` until the archive expires, and falls back to a self-contained bundle whenever it cannot.

## 0.14.1 (2026-11-05)

An archive whose git bundle step fails (`bundle-init`, `bundle-refs`, `bundle-create`, `bundle-verify`) is remembered for a day like
a size, space or time refusal, so an unchanged folder is named once instead of being retried on every pass.

## 0.14.0 (2026-11-04)

Archive manifests now carry the neutral kind `trimreaper-archive`. Manifests written by earlier versions keep their old kind and
are still read, so existing archives keep expiring and superseding as before. The neutrality test now also refuses the name of
the agent stack the engine was first built inside.

## 0.13.0 (2026-11-04)

- New `compress-logs` target (every pass, including the quiet steady pass): history files (transcripts, receipts, logs) that
  have not changed for `compressLogsIdleDays` (2) under the folders you list in `compressLogsRoots` (none by default) get
  transparent, lossless APFS compression through `afsctool`. Nothing is removed and every reader sees the same bytes. The
  original is never rewritten in place: a private APFS clone is compressed, verified, compared byte for byte, and renamed over
  the original only if its inode, size, mtime and ctime are unchanged. Files a process holds open (matched by device and
  inode), links, hard links, executables and files under 128 KiB are skipped. Each batch takes the cleanup-owner lock on its own,
  a pass spends at most five minutes, and a busy reaper defers the rest to the next pass. On a real machine this saved 5.9 GB
  of 11 GB of agent history. macOS only; without `afsctool` the target says why it skipped.

## 0.12.0 (2026-11-04)

Closes the gaps that let a disk reach 93% while tens of GB of provably regenerable agent debris sat on it.

- Git-ignored, untracked build output (Rust `target/debug`, `incremental`, project dependencies) is no longer kept because the
  repository has a stash: a stash lives in the git dir and is untouched by removing ignored output. The dirty-tree proof stays.
- Agent-scratch idle walks get a larger default budget (3,000,000 entries, 60 seconds), so a large idle task folder is proved
  instead of being kept for `idle-budget-exceeded` forever.
- Node's compile cache in the user temp folder is pruned per version folder after 24 idle hours.
- New `cleanWorktreeArchiveExpiryDays` (default 0, kept): opt in to expiring the clean pass's `clean-worktrees` archives,
  counted from the later of their sole-copy time and the first pass that counted them.
- New `cleanEmergencyPercent` (90) and `cleanEmergencyHours` (6): at that occupancy the worktree and finished-job rungs accept
  six idle hours; archive-then-remove and pinned inputs keep their windows, and every other gate is unchanged.

## 0.11.2 (2026-11-04)

Stops the clean pass from removing dependencies and build output a project is actively using. The idle walk skips
`node_modules` and `.git`, so a project whose sources were old read as idle even right after `npm ci`, a fetch or a merge, and
its `node_modules` was deleted mid-deploy. An install marker (`node_modules/.package-lock.json`, the lockfile) and git's
`ORIG_HEAD`, `FETCH_HEAD`, `MERGE_HEAD`, `REBASE_HEAD` and `COMMIT_EDITMSG` now count as activity. Debris inside an
agent-scratch task or a job folder also needs that folder's full idle proof, its linked worktree's git metadata to be quiet,
and no process working in it (new reason `in-use:worktree-process`).

## 0.11.1 (2026-11-01)

Fixes two gaps the 0.11.0 neutrality pass missed. The README install command still named the operator's GitHub handle; it now uses the neutral `your-github-username` placeholder and points at the current release. The neutrality test's personal-name regex was case-sensitive, so a lowercase handle in a URL slipped past it; the regex now matches case-insensitively.

## 0.11.0 (2026-11-01)

Removes operator-name annotations from shipped source comments. Adds a neutrality test that scans shipped source and documentation for model IDs, provider preferences, and personal names.

## 0.10.3 (2026-10-31)

Fixes the dead-owner auto-acknowledgment acknowledging a cleanup run that had already written plan receipts. A sweep whose final note failed
left `started` as its last line, and the dead-owner path then acknowledged it even though receipts show it may already have removed work.
Auto-acknowledgment now refuses when a receipt names the dead run, and fails closed when the receipts cannot be read.

## 0.10.2 (2026-10-30)

Fixes `dedupe-clones` overstating what it saved and redoing finished work. It counted every byte-identical pair as freed, even pairs
that already shared their storage from an earlier pass, and cloned them again. On one Mac a pass reported 30 GB while the disk gained
3.8 GB. It now reads each file's private size (APFS `ATTR_CMNEXT_PRIVATESIZE`): a file that already shares every block is skipped and
counted as `alreadyShared`, and the reported bytes are only the bytes a clone actually frees.

## 0.10.1 (2026-10-30)

Brings four fixes UltraTerm made in its embedded copy back into TrimReaper, so both run the same engine:

- The job reaper sweeps the largest finished job folders first, and takes up to eight jobs per tick while the disk is under
  pressure. Oldest-first with a two-job budget never reached the large recent folders.
- Past `evidenceExpiryDays`, a finished job's folder is no longer kept for names that only sound like records (`report.py`,
  `tokenizer`); key, credential and signing material still keeps it.
- A sweep that was killed (timeout, crash, reboot) and whose process is gone no longer blocks every later cleanup until a person
  acknowledges it. An error or a deliberate stop still needs the acknowledgment.
- `reap-status` stays under a two-minute shell guard by default (60 s sizing budget).

Hosts now provide `meta_json` (docs/EMBEDDING.md).

## 0.10.0 (2026-10-30)

New clean target `dedupe-clones`. Agent jobs that check out the same repository each keep their own copy of its large tracked files: on
one Mac about 25 parked or cancelled jobs held about 45 GB of byte-identical files. On APFS the target replaces each duplicate data file
with a clone of one copy, so the space is shared until a file is written. Nothing is deleted, and every path keeps its exact bytes, mode
and times. It never touches executables or Mach-O files, `.git`, symlinks, hard links, files changed in the last six hours, or a running
job's folder. Each swap is verified and atomic: a file that changed since the scan is left as it was. Off macOS it reports why it skipped.

## 0.9.1 (2026-10-29)

Fixes a dependency folder being removed while a live job still used it. A job's worktree outside the repository can symlink its
`node_modules` to the repository's copy; the output gate only checked job paths inside the repository, so the folder was reaped and every
sibling job then failed with `ERR_MODULE_NOT_FOUND`. The gate now refuses while any linked worktree of the repository still points at the
folder (`linked-worktree-symlink:<name>`), and a test covers it. Once the symlink is gone the folder is eligible again.

## 0.9.0 (2026-10-26)

Fixes a disk that stayed full. On one machine at 97% used the automatic clean logged `goalMet: false, freedBytes: -12460032` on every
tick for days; its dry run found 328 MB to take from 175 worktrees (77 GB), 85 dependency folders (30 GB) and 3,200 temp folders that
every rule kept, and 60 temp folders were attempted and logged as a bare `refused` error on every pass.

Root causes, in the code:

- **The clean pass could only wait.** Every rule was a time window (7 days for a worktree, 48 hours for a project, 1 and 3 days for temp),
  checked once. When the windows kept everything, the pass freed nothing, reported `goalMet: false` and the next tick did the same
  thing. Nothing widened a window as the disk filled.
- **Ignored output waited on unrelated state.** `node_modules`, `.next` and Rust `target` folders were kept when their repository was
  dirty, had a stash or had unpushed commits (57 dirty, 27 with a stash: 30 GB), although git ignoring a folder and tracking nothing in it
  already proves it is not unsaved work, and the job reaper has long said so for a job's clone.
- **Job folders were out of the clean pass's reach and slow in the job reaper's.** A name that carries a job number is "reaped with its
  job" and skipped; the job reaper takes two jobs per tick, keeps an unmarked job folder until `evidenceExpiryDays`, and (in a host that
  pins a producer's folders for a consumer) keeps a finished job's folders for as long as a later job that lists them as an input has not
  finished, even if it failed or was interrupted days ago. Disk pressure changed none of it.
- **A deny-delete ACL made `rmdir` fail on every pass.** The removal error was reported as `refused` with its cause dropped, retried and
  receipted on every tick, and a removal that had started could stop the whole sweep.
- **The retry cadence ignored yield.** A pass that removed nothing was retried after ten minutes, and again, filling the log.
- **The defaults (clean at 85%, to 80%) started late and stopped early.**

What changed:

- **Escalation ladder.** If the routine rules cannot reach `cleanToPercent`, `clean` climbs six rungs, re-planning with each rung's wider
  windows and stopping at the first that reaches the goal (README, "the escalation ladder"): regenerable output of repositories idle for
  2 hours (`cleanEscalateRepoHours`), whatever their age and even when dirty or stashed, with `dist` and `build` added when git ignores
  and tracks none of them and no release artifact is inside; linked worktrees idle for 24 hours and fixtures, candidates, deploy folders
  of jobs finished 24 hours ago; folders pinned only by a finished, failed, cancelled or long-interrupted job; unmarked retention of jobs
  finished 24 hours ago; last, archive-then-remove for worktrees and job clones holding unsaved work (a verified git bundle and a
  hashed tar, stamped as the only copy, compared again before removal; a failed archive keeps the folder). No rung touches a running or
  starting job's folder, a folder a process uses, `.env*`, `.dev.vars*`, `.wrangler`, `.vercel`, a retention marker, a release artifact
  or a primary clone's source. A window set to `0` stays off. Nothing escalates when the disk cannot be measured.
- **Defaults.** `cleanAtPercent` 75, `cleanToPercent` 60, `diskWarnPercent` 75.
- **Steady pass.** Below the high watermark a quiet pass runs every `cleanSteadyHours` (6): regenerable output of repositories idle for
  3 days (`cleanSteadyRepoDays`) and the artifacts of jobs finished 48 hours ago (`cleanSteadyJobHours`); nothing else. `trimreaper clean --steady` runs it by hand; `clean_steady_due` lets a host that runs the pass in a child start it.
- **Honest report.** `summary.removedBytes` is what the pass removed, `summary.freedBytes` the net change of free space (with a note when
  they disagree), `rungs` what each rung found and freed, `topBlockers` the ten reasons keeping the most bytes. The automatic action
  carries the same, instead of `freedBytes` alone.
- **Refusals.** A folder holding an entry whose ACL denies delete is kept as `filesystem-protected-acl:<entry>` before anything is tried
  (the ACL is never cleared); any other removal the filesystem refuses is kept with its cause, remembered for a day, and is not an error.
  Failed items in `errors` now carry their `reason`.
- **Retry cadence.** After a pass that removed nothing the next waits an hour; a finished job ends the wait.
- **Engine.** `reap_escalated`, `reap_policy` and `reap_pin_released` (the one place a pin ends: a done, failed or cancelled job never pins;
  an interrupted one stops pinning only inside a rung, after 24 hours on a verified clock); `reap_acl_denies`; a removal that meets an ACL
  names it. Embedding hosts: see docs/EMBEDDING.md ("the clean pass").

## 0.8.0 (2026-10-24)

Fixes the causes of a 60 GB pileup of abandoned agent worktrees: on one machine the clean pass kept 184 abandoned
worktrees that had seen no work for up to six weeks.

- The worktree idle clock no longer reads the git index or the reflog file's mtime. Every `git status` (an IDE, an
  agent, an audit, the reaper's own gates) rewrites the index, and `git gc` rewrites every reflog, so abandoned worktrees
  read as `recent:0.0d` forever. Idleness now comes from the HEAD file, the timestamp in the HEAD reflog's last complete,
  well-formed entry, and a walk of the working tree using the later of mtime and ctime (a copy that preserves mtimes still
  counts as a change). Build output, caches and protected names are skipped, links are never followed and the walk stays on
  the folder's device. It is bounded (50,000 entries, 5 seconds); past the budget, on an unreadable entry or another device
  the folder is kept with a named reason (`idle-budget-exceeded`, `idle-budget-time-exceeded`, `idle-unreadable`,
  `idle-mountpoint`) instead of reading as just changed. One pass walks each folder once.
- A job-named worktree is left to the job reaper only when the job reaper can find it: a top-level folder of a clone
  base. Job-named worktrees nested in a repository (`<repo>/.worktrees/J-0042`), in scratch or in `/tmp` were deferred
  to a pass that never looks there and were kept for good; they are now judged as agent worktrees with every gate.
- A worktree whose own folder name gives only jobs that all finished `cloneExpiryDays` ago waits 6 quiet hours instead of
  `worktreeIdleDays`, provided the job reaper's own blocker clears every such job (settled, worker terminal gone, no live job
  sharing its terminal, nobody awaiting it) and no continuation or accepted successor of it is still live. Job names in
  parent folders never shorten a wait. Every other gate (clean, pushed, no protected name, no process, no unfinished claim)
  still holds.
- Job names in the uppercase dashed form `J-0042` / `app-J-0042` are recognised alongside `app-j0042`, `j0042-app` and
  `.j0042`. This applies to the job reaper too: a top-level clone-base folder named `*-J-NNNN` now belongs to that job,
  and once the job finished `cloneExpiryDays` ago it goes like any job clone (unsaved work is archived and verified
  first; `cloneArchive` decides). The lowercase `j-NNNN` form is not a job name.
- A scope release's `keep` list lapses once the releasing job, the source and every job its kept paths name, with their
  whole continuation and successor chains, finished `cloneExpiryDays` ago. A keep list whose owner is not a job, an unknown
  or live job and an unreadable record keep it in force. Before, one consolidation's keep list protected four cancelled
  jobs' clones indefinitely.

## 0.7.3 (2026-10-24)

- Git probes bind the exact `.git` of the repository being gated. A broken nested `.git` now fails the probe instead of
  letting Git discovery answer for an enclosing repository, so a clone inside another repository is never judged by its
  parent's state. Git metadata owned by another uid is refused before a probe runs, including a `.git` pointer file,
  its resolved git directory and common metadata. Linked worktree and submodule probes bind the resolved, gated directory;
  relative checkout paths are made absolute before Git changes directory.

## 0.7.2 (2026-10-22)

- Preserve three safeguards already shipped by the embedding host; this restores the existing behavior, not a new
  retention policy. A disposable marker on a job-cache child never overrides a retained credential, key or record name
  anywhere inside it; the whole folder stays as ambiguous.
- A job-root evidence marker does not shorten the ordinary cutoff for loose files. Unmarked files wait for
  `evidenceExpiryDays` after the job finished, regardless of their own ages, while marked child folders can expire under
  the separate `markedEvidenceExpiryDays` rule.
- Keep 0.7.1's positive product-identity release safeguards and the protected-copy archive rules unchanged.

## 0.7.1 (2026-10-22)

- Keep release targets that mix an older product bundle with a foreign installer such as `UltraTerm-Helper_1.0.0.pkg`.
  A separator followed by another word, a numeric or punctuation-led extension, or a foreign prefix word no longer
  proves the installer belongs to the installed product. Numeric release names such as `UltraTerm-3.8.4.pkg`,
  case-insensitive names and known packaging suffixes remain supported. Ambiguous formats stay in the inventory.
- Installed, rollback and newer releases, unknown versions, foreign bundles, locks and live claims keep their existing
  safeguards.

## 0.7.0 (2026-10-22)

- Add the opt-in `agentScratchProtectedCopies: "archive"` rule. An expired scratch task holding protected names can
  be reclaimed only after its protected material has a verified, owner-only archive. Scratch protected-copy archives
  never expire automatically; an archive failure or a change after the archive keeps the task.
- The exception applies only to top-level agent-scratch tasks, never job caches. Protected descendants share the
  existing idle-walk budget, and recent changes, live claims, preserving markers and filesystem protections still
  keep the task. The default remains `"keep"`; other folder classes keep their existing rules.

## 0.6.13 (2026-10-22)

- Agent-scratch idle proofs read `max(st_mtime, st_ctime)` for the root and every entry. A fresh copy with preserved
  modification times or a metadata-only change restarts the quiet window; `idleProof.newest` records that change time.
- Refuse mount roots and nested other-device entries as `idle-mountpoint`, without entering or counting them.
- Check idle deadlines while enumerating directory names and before and after walking, including empty folders. A
  caller-supplied absolute idle deadline is honored at every re-proof, without restarting its clock.
- Preserve 0.6.12's item-carried listing proofs, rotating discovery cursor and independent per-folder sweep budgets.
  The older unpublished pass-wide sweep deadline is superseded by 0.6.12's starvation fix, not reintroduced here.
- Tests synthesize old ctimes only for unchanged fixture identities; real-copy fixtures retain OS-assigned ctimes.

## 0.6.12 (2026-10-22)

- Keep the scratch listing's proof on the item it proved, so the pass that follows does not walk every retained folder a
  second time. A folder the listing could not reach in time stays, unproven, with a named budget reason and a zero-time
  proof instead of a silent refusal, and the listing records where it stopped so the next pass begins after that folder
  rather than at the same name every hour.
- The listing's own budget bounds the discovery only. The sweep it hands its items to visits every listed folder with the
  per-folder budget, so a slow or refused folder can never starve the folders behind it, and the last whole-tree proof a
  removal requires gets the whole per-folder budget instead of what the first proof left of it. A fresh whole-tree proof
  is still required immediately before removal, and a listed item's retention is re-derived from the directory itself, so
  a stale or forged listing proof never authorizes a deletion.
- Make the listing deadline regression deterministic instead of relying on a short wall-clock interval.

## 0.6.11 (2026-10-22)

- Fix retention of superseded release targets: only known older artifacts of the installed product may be reclaimed.
  Installed, rollback and newer versions stay; unknown or ambiguous identity/version and incomplete inventories fail
  closed. Versions must be complete three-part versions, and bundle-name/plist disagreement keeps the artifact.
  This corrects the existing reaper rule, not a new retention class; locks, live claims and Git safeguards are unchanged.

## 0.6.10 (2026-10-21)

- The listing of the agent-scratch root keeps the budget of the caller that asked for it. The idle proof of 0.6.9 reads
  every entry's mtime of a whole tree, so a listing that walked every folder with the full per-folder budget could spend
  ten seconds per folder and overrun the budget of the pass that asked for the listing (the hourly sweep and a host's
  read-only sizing pass, which has seconds, not minutes). The listing now takes a deadline: every folder's walk gets what
  is left of it, so one listing never spends more than its caller's budget on the whole root, and a folder the listing
  could not prove is kept, unproven, and is proved again on the next pass. A folder that is marked still says so: the
  marker decides, exactly as before. Nothing else changes: the rule, the proof, the budgets, the reasons and every other
  gate are the ones of 0.6.9.

## 0.6.9 (2026-10-21)

- The idle proof of an agent-scratch folder scales with the tree instead of giving up on its size. The walk that decides whether a scratch folder changed inside the evidence window gave up when the tree held more than 20000 entries, so a big scratch tree could never age out: the walk's own budget decided the folder's fate, not its age, and the folder was refused as an unmarked one, which said nothing about why. The proof now covers the whole tree: the walk is descriptor-relative (a link is never followed, a directory swapped for one is never entered) and it reads every entry's mtime, so a change anywhere in the tree is seen, however deep - as far as an mtime shows it: a tree that arrives with its old times preserved (moved in with `mv`, copied with `cp -a` or `rsync -a`, unpacked from an archive that keeps them) looks idle, and marking it (`trimreaper mark <folder> evidence`) keeps it. The walk is bounded per folder (`agentScratchIdleMaxEntries`, 200000; `agentScratchIdleMaxBytes`, 0: no byte bound, because bytes bound no work; `agentScratchIdleMaxSeconds`, 10; and the reaper's own depth cap of 128 levels), and the bound is on the record: a walk that runs out of budget is not idle, the folder is kept, and the receipt records the reason, the entries and bytes the walk spent, the seconds it took and the budget it had. A budget that cannot be read fails closed. The walk's own failures keep a folder that would otherwise be idle: an entry it cannot read, a root that is not a folder, a root that was swapped under the walk, a tree deeper than the walk may go, a protected name it must not enter, and expiry turned off. Every unmarked folder the reaper keeps now says why (`idle-recent-change`, `idle-budget-exceeded`, `idle-budget-time-exceeded`, `idle-budget-bytes-exceeded`, `idle-unreadable`, `idle-protected-leaf`, `idle-too-deep`, `idle-expiry-off`) instead of naming an unmarked folder and nothing else; a folder that aged out between the listing and the removal is refused as `retention-changed` and goes on the next pass. A marker decides as it does everywhere else: a folder marked `disposable` is disposable whatever the proof says, and every other gate still runs. Every other proof - retention, protected leaves, git, claims, producer locks - is unchanged, and a folder that changed between the listing and the removal is kept. The result and plan receipts of a folder that has an idle proof carry it in a new `idleProof` field (the reason, the counts, the newest mtime, the seconds spent and the budget); the receipts of every other item are unchanged.

## 0.6.8 (2026-10-21)

- An interrupted job is finished work when its host continued the work. A job whose worker terminal vanished without a report was never reclaimable, so the scratch and the clone of every such job were held for good while the host carried the work on in a new job. With the host's own continuation record (`interrupt-heir:<job>`, the id of the continuation it queued) and a verified interruption clock (the job's own record, or the matching `job.interrupted` event), the ordinary windows apply again: the evidence window releases the job's scratch, the clone window releases its checkout, and the windows run from the last finish of the whole continuation chain. The chain must have finished, whatever each job's status is: a continuation that is queued, waiting for approval or working may still need the source's folders, so the source keeps everything until that work is done, and a live job that claims a folder keeps it exactly as before. The clock has to belong to the job's own lifetime, the continuation has to have been queued after the job started, and a missing job, a cycle, a chain deeper than the cap, an unreadable record or an unprovable clock keeps everything. Every other proof - retention, protected leaves, git, claims, producer locks - is unchanged, and a job without that record keeps everything, exactly as before.

## 0.6.7 (2026-10-21)

- The audit's cached view is a hint, never an authority. When a sizing pass runs out of budget, the jobs it did not reach are shown from an earlier pass for up to a day, and every path in that view is now proved again, metadata only, before it can count. A path that is gone counts for nothing at all; a path that cannot be read, that was replaced or that is a link now is kept, is never reported as reapable and is never sized again. Older cached entries without device, inode or mtime proof are also kept with unknown size until a fresh audit refreshes them. Nothing else moves: the fresh audit, every removal gate and every authority stay exactly as they were.

## 0.6.6 (2026-10-20)

- The names that keep a job's material are a class, not a spelling. A record (`report`, `summary`, `outcome`, `handoff`, `receipts`) in any position and any number, a camelCase name (`AppleCerts`, `SubscriptionKey_X.p8`), a retained class (customer, release, runtime, rollback, credential, secret, signing, entitlement, keychain, provisioning, certificate, token, key, ssh, gpg, cloud and OAuth material) and a key, certificate or profile extension (`.p8`, `.pem`, `.pfx`, `.cer`, `.crt`, `.key`, `.csr`, `.jks`, `.keystore`, `.p7b`, `.p7c`, `.srl`, `.mobileprovision`, `.ovpn`, `.ppk`, `.app`, `.dmg`, `.pkg`, `.ipa`, `.zip`, `.tgz`, `.xcarchive`, `.sig`, `.asc`) are all retained. A folder is kept whole when such a name appears anywhere below it, because a job cache subdirectory is removed as a unit and its top-level name alone cannot prove it holds no key material. Over-retention is the safe answer: a name that cannot be judged keeps the folder.
- A job's `report.md` is its durable record only when it holds something. An empty placeholder no longer counts as a surviving record for the marked-evidence window.
- The `reap_tick` fallback for a policy without an `autoReap` key now matches every other automatic path: reaping stays off unless the policy asks for it. Hosts that set `autoReap` are unaffected.

## 0.6.5 (2026-10-20)

- A cancelled job's `evidence` marker on its own cache no longer keeps that cache forever. The acceptance or verification the marker was written for can never complete once the job is cancelled, so the cache keeps the normal `evidenceExpiryDays` window instead. Done, failed, parked and running jobs keep their markers exactly as written, and every other proof (protected leaves, retained classes, live producers) still runs.

## 0.6.4 (2026-10-20)

- `reapOpenTerminalGraceHours` (default `0`, off) implements the rule hosts already documented: once a finished job finished that long ago and its worker terminal has been idle as long, that still-open terminal stops holding the job's folders. The terminal is never closed or touched, a resumed terminal (or unknown idleness) keeps the old wait, and every other proof (a live process using the folder, a retention marker, git state, a terminal shared with live work) still runs. The grace is one snapshot: ids and idle seconds come from the same read.
- Interrupted jobs keep their separately guarded, exact-output route; the new grace applies to their output exactly as before, never to their clone or cache.

## 0.6.3 (2026-10-19)

- The untracked-`.astro` proof now needs Astro's own cache files inside the folder (`data-store.json`, `content-assets.mjs`, `content-modules.mjs` or `types.d.ts`) rather than only its name: a clone that is no longer preserved by its own dirt would otherwise hand over untracked work kept under a `.astro` name.
- The tracked-file proof matches the index case-insensitively and literally. On a case-insensitive filesystem the index entry `NODE_MODULES/x` is the file inside `node_modules/`, and a case-sensitive pathspec called that folder untracked.

## 0.6.2 (2026-10-19)

- A finished job's regenerable build output (`node_modules`, `.next`, `.open-next`, `.turbo`, `.astro`, `target`) no longer waits for a clean, stash-free, pushed clone: its own git-ignored and untracked proofs still stand, and a tracked, nested, protected or release-bearing folder still preserves it. `dist` and whole-clone removal keep the full proofs.

## 0.6.1 (2026-10-19)

- Sustained disk pressure retries cleanup after the existing ten-minute cooldown until the measured low watermark is met, without requiring another 5 GiB of growth or less than 10 GiB free.
- Recognize untracked `.astro` metadata as regenerable output even without an ignore rule; tracked files, dirty source, protected names and all other Git proofs still preserve it.
- Refuse immutable, no-unlink and restricted filesystem flags before removal instead of repeatedly attempting system-protected temp folders. Never clear those flags.
- Recheck evidence-file ancestor markers and protected names immediately before unlink; a newly preserving marker stops expiry.

## 0.6.0 (2026-10-19)

- Marked bulky job-cache evidence expires strictly more than five days after a job finishes, with a separate `markedEvidenceExpiryDays` policy. The job must retain a private `report.md`. Reports, summary/outcome, handoffs, receipts and the job root stay; customer, release/runtime/rollback and protected-archive material do not expire.
- Marked folders use the existing guarded reaper, producer/Cargo locks and per-item receipts. Protected leaves and unfinished claims, including ancestor claims, still preserve the candidate. `reap --expire-evidence` and automatic ticks use the same rule; zero disables it.

## 0.5.3 (2026-10-19)

- A live scratch task or release-evidence version no longer pins every sibling in its shared collection. Exact, descendant and ancestor job claims still preserve the candidate, including parked jobs and machine-recorded path claims.
- Scratch idle audits refuse protected leaves before entering them.

## 0.5.2 (2026-10-18)

- Measure goals from `df -kP` Used and Available columns. On APFS, Python's total-minus-free value can include shared-container allocation and is not the volume's Used value. Failed or malformed probes expose a named fallback with unknown goal progress, never false success.

## 0.5.1 (2026-10-18)

- Re-arm the high-water trigger when disk use reaches the low watermark exactly, not only below it. This preserves the next high-water crossing on smaller volumes where the growth threshold may not otherwise trigger.

## 0.5.0 (2026-10-18)

- Automatic cleanup starts at 85% used and targets 80%, with measured `goalMet` and `remainingBytes`. Largest disposable candidates go first; active or protected data can leave the goal unmet. Retries remain event-driven.
- Vanished and unreadable candidates are skipped independently instead of aborting the whole plan. Final removal checks remain fail-closed.
- A separate exact-output route supports finished, failed, cancelled and verifiably interrupted jobs, including detached build targets and source worktrees used by a continuation. It requires identity-bound producer records, canonical build locks, fresh exact-output claims and process checks. Source-root cleanup keeps its existing safeguards; old or unmanaged outputs without producer proof remain preserved.
- Embedded hosts can report the engine version and verify both vendored region digests. The standalone install does not update an embedded host.

## 0.4.1 (2026-10-18)

- Repository dependency and Rust build cleanup now refuses dirty, unpushed, tracked or unproved output, including changes hidden by Git index flags. Retention markers on enclosing folders and running jobs protect their output too.
- Project build-queue locks are acquired for actual repository-output removal, including when no previous build created the lock. Git, retention, ownership and process checks run again while the locks are held.
- The install example names the current release. Browser documentation distinguishes superseded builds from report-only models and disk images.

## 0.4.0 (2026-10-16)

- New clean target `project-dependencies`: `node_modules`, `.next`, `.astro`, `.turbo`, `.svelte-kit`, `.nuxt`, `.parcel-cache`, `.vite`, `.venv` and Python tool caches in idle repositories, only when git ignores the folder and its manifest is beside it. A project is idle after `projectIdleHours` (48, new policy key) without a change, or 6 hours for a copy named after a finished job. Only a job with a live worker protects a project's output; a declared folder that is a whole code home protects nothing.
- New clean target `browser-clones` (macOS): abandoned browser code-sign clones in the per-user `X` folder, one left behind by every killed browser launch.
- `agent-leftovers` also removes idle temp folders of yours: in the shared temp folder after a day, in the per-user temp folder after three days. System-managed names are never candidates.
- Idle time no longer counts a folder's own timestamp or its regenerable output folders, so a clean pass removing one output never makes a project or worktree look freshly worked on.

## 0.3.3 (2026-10-16)

- Rust build-output discovery finishes on large machines: it walks breadth-first, never enters tool caches (uv, npm, pip, Hugging Face and the like), virtual environments, dependency stores or generated web output, searches only four levels deep outside a repository, and has its own names-only budget of 3,000,000 entries. On the machine that reported `discovery-incomplete` on every pass it found 19 targets instead of 1, in about 20 seconds. The error now says how many entries were listed.

## 0.3.2 (2026-10-16)

- Rust discovery no longer walks the temp folder (unreadable system folders made every pass report an error); temp build roots stay with the agent-leftovers target.

## 0.3.1 (2026-10-16)

- Rust build-output discovery searches the usual code and build homes (`~/dev`, `~/Developer`, `~/src`, `~/code`, `~/projects`, `~/repos`, `~/work`, `~/.cache`, TMPDIR) plus clone bases and worktree homes, instead of walking the whole home, which ran out of its entry budget on a real machine and found nothing.

## 0.3.0 (2026-10-16)

- Automatic clean is event-driven: one pass when the volume reaches `cleanAtPercent`, then only on new pressure (`cleanGrowthGB`, `cleanFloorGB`); dropping below re-arms it. `clean_auto_observe` decides without starting anything. No hourly repeat.
- Parked or blocked jobs give up derived build output after `parkedReapHours` (24) without activity; disk pressure now reaps blocked jobs' output too.
- Expired job cache folders are no longer kept because their job folder carries a `disposable` marker.
- A folder whose `.env*`/`.envrc` files are all listed with matching hashes in its own `FILES.sha256` (a pinned vendored source copy) is no longer kept for them; `.wrangler`/`.vercel` still always block.
- `clean` also removes Rust `debug` and incremental output no compiler uses (release artifacts stay), stale agent session folders under `/private/tmp/claude-<uid>` and build roots in TMPDIR (six hours idle), old Playwright browser builds no process uses, and the Docker build cache with a Colima `fstrim`.
- An automatic pass reports the space it actually freed.

## 0.2.0 (2026-10-15)

- `trimreaper clean`: frees space no job owns, on any machine and for any user, with no setup. Tool caches go through the
  tool's own cleaner (npm, pnpm, yarn 1.x, bun, uv, pip, Go, Homebrew without autoremove, Docker build cache on a local
  socket) and only while that tool is not running; Cargo's registry and Xcode's DerivedData go through the guarded
  removal; `--deep` adds the Go module cache, unused Docker images and unavailable simulators. Local models, Playwright browsers, Docker's disk image and local snapshots are
  reported, never removed. What was freed is measured as the volume's free space after minus before.
- Agent worktrees: linked git worktrees no job owns (Claude Code, Codex, Cursor, Conductor, Superset, claude-squad, Vibe
  Kanban, or any `git worktree add`) are removed once idle `worktreeIdleDays` (7), unlocked, clean (hidden index edits
  included), still exactly the worktree their repository records, holding only build output as ignored files, holding no
  protected name, declared by no unfinished job, unused by any process, and with every commit their HEAD ever pointed at
  still on a branch, tag or remote. The branch is kept.
- `tick` runs `clean` when the volume is at or above `cleanAtPercent` (95), at most once an hour. `tick --record` writes
  the last result to `<stateDir>/last-tick.json`.
- `trimreaper schedule install|remove|status`: a launchd agent that runs `tick` every 30 minutes (macOS).
- MCP: a `clean` tool, a dry run unless `dryRun` is false.
- The clean pass is a second vendorable section (`clean.py`); `core-digest` prints its SHA-256 too. The engine is
  unchanged.

## 0.1.0 (2026-10-15)

First public release: UltraTerm's reaper engine as a standalone package.

- The engine (`src/trimreaper/core.py`) plus a standalone host: a JSON config file with every value checked, a private
  SQLite job store and the `trimreaper` command line. `trimreaper core-digest` prints the engine's SHA-256 for embedding.
- `trimreaper mcp`: the job, audit, reap and mark commands as MCP tools over stdio; `reap` is a dry run unless asked.
- Removes build output of finished jobs, expired clones (archiving unsaved work first), idle agent scratch, expired
  evidence files and expired archives, each through the same gates and with durable receipts.
- Changes from the engine in UltraTerm 3.3.11: folder layout comes from the host (`reap_clone_bases` and friends); a
  configured reap home is refused as a root, like the real home and system folders already were; a clone base that is
  itself a symlink is never followed; comments describe rules instead of their history.
