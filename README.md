# TrimReaper

TrimReaper frees the disk space that coding agents fill up on your Mac. It checks for unsaved work and files in use before it deletes anything.

[Website](https://paretocybernetics.com/projects/trimreaper/) · [Guide](docs/guide.md) · [Safety](docs/SAFETY.md) · [Releases](https://github.com/michael-berardi/TrimReaper/releases) · [Changelog](CHANGELOG.md)

Agents make copies of projects, build folders and caches, and rarely clean them up. One day your disk is full, and you do not dare to delete anything because some of it may be unsaved work. TrimReaper finds the leftovers and checks each one. Is the job finished? Is there unsaved work? Is a program still using it? Only then does it delete, and it writes a receipt for each folder it removes.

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

The preview shows what would go, what would stay and why. When you agree with it, run it for real:

```sh
trimreaper clean --no-escalate
```

Without `--no-escalate`, TrimReaper may go further when space is still short. It then removes newer leftovers and archives unsaved work before deleting the folder.

## What it does

- **Cleans up after jobs.** Give each agent job a number, and TrimReaper can remove its copies some time after the job is done. [How jobs work](docs/guide.md#first-use)
- **Protects unsaved work.** It checks Git first. If a folder with unsaved work has to go, it is archived and the archive is checked.
- **Leaves the big things to you.** AI models, Docker's disk and system snapshots are reported, never deleted.
- **Works with agents.** Agents can use it through MCP, a common way to connect tools. They get a preview unless they ask to delete. [Set it up](docs/guide.md#mcp)
- **Can run on a schedule.** Read about [its limits](docs/SAFETY.md) before you turn that on.

## Privacy

- There is no telemetry. TrimReaper works on your Mac.
- In a terminal, it checks for a new version at most once a day. Set `TRIMREAPER_NO_UPDATE_CHECK=1` to turn that off.
- Settings, receipts and archives of unsaved work stay on your Mac. Scheduled cleanups remove receipts, and most archives of old jobs, after 30 days.
- [PRIVACY.md](PRIVACY.md) lists every file and how to remove it.

## More

[Cleanup rules and restoring archives](docs/USAGE.md) · [Settings](docs/CONFIGURATION.md) · [Updates](docs/updates.md) · [Use it in your own program](docs/EMBEDDING.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

## License

[MIT](LICENSE). TrimReaper is part of [Pareto Cybernetics](https://paretocybernetics.com/projects/trimreaper/).
