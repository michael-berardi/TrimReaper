# TrimReaper

[![Latest release](https://img.shields.io/github/v/release/michael-berardi/TrimReaper?style=flat-square&label=release)](https://github.com/michael-berardi/TrimReaper/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)
[![macOS](https://img.shields.io/badge/platform-macOS-555?style=flat-square)](#install)
[![CLI & MCP](https://img.shields.io/badge/interface-CLI_%C2%B7_MCP-6d28d9?style=flat-square)](#mcp)

**Reclaim the disk coding agents leave behind — deleting only what 15 safety gates can prove is safe.**

[Install](#install) · [First use](#first-use) · [Configuration](#configuration-and-retention) · [MCP](#mcp) · [Privacy](#privacy)

TrimReaper reclaims disk space left by coding agents on macOS: job clones, build output,
scratch folders and tool caches. It checks job state, Git, retention markers and running
processes before removal. Unsaved work can be archived and verified before its folder goes.
Each guarded removal writes a receipt so you can see what happened and why.

Use it when agent jobs leave more cleanup than you want to handle by hand. Preview a pass
before deleting anything. Read the [safety model and its limits](docs/SAFETY.md) before scheduling it.

## Install

Requires macOS, Python 3.10 or newer, `git`, `lsof` and `ps`. If needed, install Python
with `brew install python` or from [python.org](https://www.python.org/downloads/).

```sh
curl -fsSL https://github.com/michael-berardi/TrimReaper/releases/latest/download/install.sh | sh
```

The installer verifies the release wheel's SHA-256, installs into `~/.trimreaper`, and
puts the command in `~/.local/bin`. It needs no sudo and changes no shell profiles.
Follow its PATH hint if needed. Re-run to upgrade; set `TRIMREAPER_VERSION=0.20.0` on the
installer process to pin a release. Linux and Windows are not supported.

Installer overrides: `TRIMREAPER_HOME` (install directory) and `TRIMREAPER_BIN_DIR`
(command directory). Set them only for installation: at runtime, `TRIMREAPER_HOME`
means the home folder TrimReaper may clean. Remove the default installation by deleting
`~/.trimreaper` and `~/.local/bin/trimreaper`, then its update cache `~/Library/Caches/trimreaper`
and state folder `~/.local/state/trimreaper`.

### From source

From a checkout, no installation or runtime dependencies are needed:

```sh
PYTHONPATH=src python3 -m trimreaper --help
```

## Updates

At a terminal, TrimReaper says on stderr when a newer stable release exists. `trimreaper update` installs it,
verified against the release's `SHA256SUMS`, and keeps one rollback (`trimreaper update --rollback`). Automatic
installation is opt-in: `trimreaper update --auto on`. See [Updates](docs/updates.md).

## First use

Preview cleanup without registering jobs:

```sh
trimreaper audit              # bounded top-down disk hog diagnostic (APFS purgeable, snapshots, VM disks, coverage)
trimreaper clean --dry-run
trimreaper clean --only npm,worktrees --dry-run
trimreaper clean --only swift-module-caches --dry-run
trimreaper clean --only project-dependencies --exact-path "$HOME/dev/example/node_modules" --dry-run
trimreaper offload prune-dangling --dry-run
```

Review the kept items and their reasons. Remove `--dry-run` only when ready to delete.
`clean` may escalate to shorter idle windows and archive unsaved work when routine cleanup
cannot reach its disk-space goal. Add `--no-escalate` to stay with routine rules.
Models, Docker's disk image and local snapshots are reported, not removed.

For job-specific cleanup, give each clone the job number in its name:

```sh
trimreaper job add J-0042 --cwd /path/to/code/myapp-j0042 --title "Fix login form"
trimreaper job status J-0042 done
trimreaper status --items
# After the 15-minute settling window:
trimreaper reap --job J-0042 --dry-run
```

The clone must be inside a configured `cloneBases` root. Configure that before registering
jobs; the example path above is a placeholder. `status --items` is a read-only audit.
`tick` runs one scheduled pass; `schedule install` installs a launchd schedule every 30 minutes.

If TrimReaper saved you gigabytes without losing work, starring the repo helps others find it. Rough edges → [open an issue](https://github.com/michael-berardi/TrimReaper/issues).

## Configuration and retention

Settings live in `~/.config/trimreaper/config.json`, or the file named by `TRIMREAPER_CONFIG`:

```json
{
  "cloneBases": [{"path": "/path/to/code"}],
  "policy": {"cloneExpiryDays": 3, "evidenceExpiryDays": 14}
}
```

Use `trimreaper config` to inspect effective settings and
`trimreaper policy-set evidenceExpiryDays=7` to change one policy value.
Scratch cleanup is off until `scratchRoot` is configured. Retention and protected-name
exceptions are documented in the [cleanup reference](docs/USAGE.md); do not assume a
marker or an archive keeps data forever. Customer and release/runtime/rollback markers
preserve folders; `disposable` permits removal subject to the other checks.

Operational commands print JSON. Exit codes: `0` completed (kept folders are not errors),
`2` refused or failed, `3` partial pass or reported errors. Help and version output are text.
A busy cleanup lock reports that its holder and age are unknown; retry after it is released. A stopped cleanup may require receipt review and [owner acknowledgment](docs/SAFETY.md#acknowledging-a-stopped-run).

## MCP

```sh
claude mcp add trimreaper -- trimreaper mcp
```

For other stdio MCP clients:

```json
{"mcpServers": {"trimreaper": {"command": "trimreaper", "args": ["mcp"]}}}
```

Tools: `job_add`, `job_status`, `job_list`, `reap_status`, `reap`, `clean`, `mark`, `audit`.
`reap` and `clean` default to dry runs; deletion requires `"dryRun": false`.
Policy changes, scheduling and owner acknowledgment stay on the CLI.

## Privacy

TrimReaper works on your machine and sends no telemetry. Its one network request is an anonymous check of the public
GitHub release record, at most daily and only from runs at a terminal (never in CI, agents or scripts). Turn it off
with `TRIMREAPER_NO_UPDATE_CHECK=1`. Its config, job state, receipts (kept 30 days) and archives of unsaved work stay
on this machine. [PRIVACY.md](PRIVACY.md) lists every file, how long it stays and how to remove it all.

## Reference

- [Updates, release checks and opt-in auto-update](docs/updates.md)
- [Cleanup rules, escalation and archive restoration](docs/USAGE.md)
- [Configuration keys and defaults](docs/CONFIGURATION.md)
- [Safety gates and limitations](docs/SAFETY.md)
- [Embedding the engine](docs/EMBEDDING.md)
- [Tests and contributions](CONTRIBUTING.md)
- [Security reports](SECURITY.md) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)

---

**Works well with** [Smart Build](https://github.com/michael-berardi/smart-build) (fair build queue) · [UltraCompress](https://github.com/michael-berardi/ultracompress) (session compaction) · [Steak Pi](https://github.com/michael-berardi/steak-pi) (Pi subagents) · [All projects →](https://github.com/michael-berardi)

Part of [Pareto Cybernetics](https://paretocybernetics.com/projects/trimreaper/): free, private, open-source tools for working with AI agents.
