# devtools

Small tools I use day to day for working with coding agents (Claude Code, Codex).

| Tool | What it does |
|---|---|
| [`agent-park`](agent-park/) | `park` closes terminal windows (iTerm2 on macOS) or sessions (zellij on Linux) full of Claude Code / Codex agents after recording them; `unpark` brings them back with every agent resumed. |
| [`adt`](adt/) | [agentic dev team skills](https://github.com/iwnlcern/agentic-dev-team-skills): a kit of skills for running software work as a team of agents (paired planner/implementer roles, orchestrator coordination, relay-based handoffs). Included as a git submodule; develop it in its own repo. |

## Getting it

```sh
git clone --recurse-submodules https://github.com/iwnlcern/devtools.git
```

If you already cloned without submodules: `git submodule update --init`.
To move `adt` to its latest `main`: `git submodule update --remote adt`.

Each tool has its own README with install steps.

## License

Everything hosted in this repo is MIT, see [LICENSE](LICENSE).
Submodules (`adt`) are links to other repositories, not copies, and are licensed independently by their own repos (`adt` is Apache-2.0).
