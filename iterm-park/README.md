# iterm-park

Close iTerm2 windows full of Claude Code and Codex sessions without losing them, and bring them back with one command.

Idle agent sessions cost RAM and clutter, but both CLIs persist every conversation to disk, so a session can be closed and resumed later.
The hard part is remembering which session was in which tab of which window.
`park` records that, then closes the windows; `unpark` rebuilds them.

## Usage

```
park            # record all iTerm2 windows, then close them (asks y/N)
park -w         # only the window you run it from
park -n         # dry run: show what would be recorded, close nothing
park --json     # print the snapshot instead of closing anything
park -f         # also park agents that are mid-turn
unpark          # restore everything parked
unpark -l       # list parked snapshots; `unpark 2` restores just one
```

## What gets recorded and restored

- Window frames, every tab, and each tab's split-pane tree (including nested splits) with pane sizes.
- **Claude Code panes**: the exact session id, read from `~/.claude/sessions/<pid>.json`, which Claude Code keeps for each running process.
  Restored with `claude <your original flags> --resume <id>`.
- **Codex panes**: the thread id.
  Codex TUIs hand work to a shared app-server daemon, so a TUI process can't be mapped to its thread through files.
  Instead the tab title (`<thread name> | <dir>`) is matched against `threads.name` in `~/.codex/state_5.sqlite`, falling back to a `resume <uuid>` on the command line.
  Restored with `codex <your original flags> resume <id>`.
- Original flags are kept (e.g. `--dangerously-skip-permissions`, `--model`); resume, worktree, prompt and other one-shot arguments are dropped.
- Plain shells come back as a shell in the same directory.
  Other foreground jobs (ssh, vim, ...) come back typed at the prompt but not run.

## Safety

- `park` refuses while any agent is mid-turn unless you pass `-f`; closing interrupts the turn but keeps the conversation up to that point.
- Claude sessions that are idle but still running background tasks (monitors, watchers) are flagged `idle+bg`: those tasks stop and need re-arming after `unpark`.
- The snapshot is written and fsynced before anything is closed.
  The window running `park` is closed last.
- A session that can't be identified (e.g. a brand-new one with no messages yet) is restored to the CLI's resume picker in the right directory, never to a guess.

Snapshots live in `~/.local/state/iterm-park/{pending,restored}/` (override with `ITERM_PARK_DIR`).

## Install

Requirements: macOS, iTerm2 with its Python API enabled (Settings > General > Magic > Enable Python API), and [uv](https://docs.astral.sh/uv/).
The script declares its own dependencies (the `iterm2` package) inline, and uv fetches them on first run.

```sh
./install.sh          # symlinks park and unpark into ~/.local/bin
```

## Caveats

The Claude and Codex lookups rely on on-disk details of each CLI that are not documented interfaces (the per-pid session files, the Codex title format and thread database).
A CLI update can break them; when it does, `park -n` shows which sessions it could not identify.
