# devtools

Small tools I use day to day for working with coding agents (Claude Code, Codex) on macOS.

| Tool | What it does |
|---|---|
| [`iterm-park`](iterm-park/) | `park` closes iTerm2 windows full of Claude Code / Codex sessions after recording them; `unpark` rebuilds the windows, tabs and split panes and resumes every session. |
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
