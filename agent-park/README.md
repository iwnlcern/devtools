# agent-park

Close terminal windows or sessions full of Claude Code and Codex agents without losing them, and bring them back with one command.

Idle agent sessions cost RAM and clutter, but both CLIs persist every conversation to disk, so a session can be closed and resumed later.
The hard part is remembering which session was in which pane.
`park` records that and closes everything; `unpark` brings it all back, each agent resumed in its own conversation with its original flags.

Two terminals are supported:

| Backend | Platform | How it restores |
|---|---|---|
| iTerm2 | macOS | Rebuilds windows, tabs and split panes through iTerm2's Python API and types the resume commands. |
| zellij | Linux | Hands each pane's resume command to zellij's own session resurrection, then kills the session; `unpark` resurrects it. |

`park` picks zellij when run inside zellij or on Linux, iTerm2 otherwise (`--backend` overrides).

## Usage

```
park            # record and close (asks y/N)
park -n         # dry run: show what would be recorded, close nothing
park --json     # print the snapshot instead of closing anything
park -f         # also park agents that are mid-turn
unpark          # bring back everything parked
unpark -l       # list parked snapshots; `unpark 2` restores just one
```

iTerm2: `park` closes all windows; `park -w` only the window it runs in, `park --window-id ID` a specific one.

zellij: `park` parks the session it runs in, or every running session when run outside zellij; `park NAME...` names them.
`unpark` resurrects the sessions in the background and attaches when there is exactly one (inside zellij it switches to it); otherwise it prints `zellij attach NAME` for each.

## What gets recorded and restored

- **Claude Code panes**: the exact session id, read from `~/.claude/sessions/<pid>.json`, which Claude Code keeps for each running process.
  Restored with `claude <your original flags> --resume <id>`.
- **Codex panes**: the thread id.
  Codex TUIs hand work to a shared app-server daemon, so a TUI process can't be mapped to its thread through files.
  Instead the terminal title (`<thread name> | <dir>`) is matched against `threads.name` in `~/.codex/state_5.sqlite`, falling back to a `resume <uuid>` on the command line.
  Restored with `codex <your original flags> resume <id>`.
- Original flags are kept (e.g. `--dangerously-skip-permissions`, `--model`); resume, worktree, prompt and other one-shot arguments are dropped.
- Plain shells come back as a shell in the same directory.
- Other foreground jobs (ssh, vim, builds...) are never re-run: iTerm2 types the command at the prompt without pressing enter, zellij prints what was running and gives you a shell.
- iTerm2 also restores window frames, tabs and the split-pane tree with pane sizes; zellij restores its own layout (tabs, splits, floating panes).

How a pane is matched to its processes: iTerm2 reports each pane's tty.
zellij does not report pane processes, but every process started in a pane inherits `ZELLIJ_SESSION_NAME` and `ZELLIJ_PANE_ID`, which `park` reads from `/proc/<pid>/environ`.
macOS does not expose other processes' environments, which is why the zellij backend is Linux-only.

## Safety

- `park` refuses while any agent is mid-turn unless you pass `-f`; closing interrupts the turn but keeps the conversation up to that point.
- Claude sessions that are idle but still running background tasks (monitors, watchers) are flagged `idle+bg`: those tasks stop and need re-arming after `unpark`.
- The snapshot is written and fsynced before anything is closed, and the window or session running `park` is closed last.
- zellij: after setting the resume commands, `park` saves the session and checks that zellij's saved layout really contains every one of them; if not, it undoes its changes and leaves the session running.
  The saved layout is also kept in the snapshot, so if zellij ever loses the session `unpark` prints a command to start it from that copy.
- A session that can't be identified (e.g. a brand-new one with no messages yet) is restored to the CLI's resume picker in the right directory, never to a guess.

Snapshots live in `~/.local/state/agent-park/{pending,restored}/` (override with `AGENT_PARK_DIR`).

## Install

Requirements: [uv](https://docs.astral.sh/uv/), plus iTerm2 with its Python API enabled (Settings > General > Magic > Enable Python API) on macOS, or zellij 0.46+ on Linux.

```sh
uv tool install "git+https://github.com/iwnlcern/devtools#subdirectory=agent-park"
```

From a clone, `uv tool install --editable agent-park` keeps the installed commands pointing at your checkout.

## Development

```sh
cd agent-park
uv run --group dev pytest
uv run --group dev ruff check && uv run --group dev ruff format --check
```

## Caveats

The Claude and Codex lookups rely on on-disk details of each CLI that are not documented interfaces (the per-pid session files, the Codex title format and thread database), as does the zellij layout check (the location of zellij's saved session layout).
A CLI update can break them; when it does, `park -n` shows which sessions it could not identify, and the zellij check refuses to park rather than lose a session.
