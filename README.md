# TrimReaper

Take back the Mac disk space your coding agents leave behind. Preview every cleanup, with checks for unsaved work and files in use.

**Each plan shows what goes, what stays and why. Each removed folder gets a receipt.**

[Website](https://paretocybernetics.com/projects/trimreaper/) · [Guide](docs/guide.md) · [Safety](docs/SAFETY.md) · [Releases](https://github.com/michael-berardi/TrimReaper/releases) · [Changelog](CHANGELOG.md)

## Why TrimReaper

Agents copy projects, fill build folders and caches, and rarely clean up. When the disk is full, deleting by hand risks work you have not saved.

- **Unsaved work is guarded.** Git is checked first. When escalation must remove a dirty folder, it is archived and the archive verified before deletion.
- **Live work is left alone.** Running processes and open files are checked again right before removal.
- **Big things stay yours.** AI models, Docker's disk and system snapshots are reported, never deleted.
- **Agents preview by default.** Over MCP, they delete only when they ask to.

## Install

You need a Mac with Python 3.10 or newer and Git.

```sh
curl -fsSL https://github.com/michael-berardi/TrimReaper/releases/latest/download/install.sh | sh
```

## First use

See what is using your disk, then preview a cleanup. Neither command deletes anything.

```sh
trimreaper audit
trimreaper clean --dry-run --no-escalate
```

The preview lists what would go, what would stay and why. When you agree, run it for real:

```sh
trimreaper clean --no-escalate
```

Without `--no-escalate`, TrimReaper may go further when space is still short: it removes newer leftovers and archives unsaved work before deleting its folder.

## What you can do

- Give each agent job a number and clean up its copies after it finishes. [How jobs work](docs/guide.md#first-use)
- Connect agents through MCP, a common way to plug in tools. [Set it up](docs/guide.md#mcp)
- Restore archived work. [Cleanup rules and restoring](docs/USAGE.md)
- Run cleanups on a schedule, after reading [the safety limits](docs/SAFETY.md).
- Embed the clean pass in your own program. [Contract](docs/EMBEDDING.md)

## Compatibility and limitations

TrimReaper is for macOS. Free-space figures reflect the whole disk, including other programs writing at the same time, and a space goal can be out of reach when nothing eligible is left.

## Privacy

- No telemetry. TrimReaper works on your Mac.
- In a terminal, it checks for a new version at most once a day. Set `TRIMREAPER_NO_UPDATE_CHECK=1` to turn that off.
- Settings, receipts and archives stay local. Scheduled cleanups remove receipts, and most archives of old jobs, after 30 days.
- [PRIVACY.md](PRIVACY.md) lists every file and how to remove it.

## More

[Settings](docs/CONFIGURATION.md) · [Updates](docs/updates.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

## License

[MIT](LICENSE). TrimReaper is part of [Pareto Cybernetics](https://paretocybernetics.com/projects/trimreaper/).
