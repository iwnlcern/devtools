"""Find out which coding agent runs in a terminal pane and how to resume it.

Shared by every backend: a backend hands over the processes running in a pane plus the pane's title
and working directory, and gets back a description of the pane (a dict that goes into the snapshot).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

CLAUDE_SESSIONS = Path.home() / ".claude/sessions"
CODEX_STATE_DB = Path.home() / ".codex/state_5.sqlite"
AGENT_KINDS = ("claude", "codex")

# Claude Code: flags whose value is required / optional, and flags that must not survive a resume.
CLAUDE_VALUE = {
    "--add-dir",
    "--agent",
    "--agents",
    "--allowedTools",
    "--allowed-tools",
    "--append-system-prompt",
    "--append-system-prompt-file",
    "--autocompact",
    "--betas",
    "--debug-file",
    "--disallowedTools",
    "--disallowed-tools",
    "--effort",
    "--environment",
    "--fallback-model",
    "--file",
    "--input-format",
    "--json-schema",
    "--max-budget-usd",
    "--mcp-config",
    "--model",
    "-n",
    "--name",
    "--output-format",
    "--permission-mode",
    "--permission-prompts",
    "--plugin-dir",
    "--plugin-url",
    "--remote-control-session-name-prefix",
    "--session-id",
    "--setting-sources",
    "--settings",
    "--system-prompt",
    "--system-prompt-file",
    "--system-prompt-snapshot",
    "--tools",
}
CLAUDE_OPTIONAL_VALUE = {
    "-r",
    "--resume",
    "-d",
    "--debug",
    "--cloud",
    "--from-pr",
    "--prompt-suggestions",
    "--remote-control",
    "--teleport",
    "-w",
    "--worktree",
}
CLAUDE_DROP = {
    "-r",
    "--resume",
    "-c",
    "--continue",
    "--session-id",
    "--fork-session",
    "-w",
    "--worktree",
    "-n",
    "--name",
    "--from-pr",
    "--teleport",
    "--cloud",
    "-p",
    "--print",
}
# Codex: same idea. `resume <id>` and any prompt are positionals and get dropped automatically.
CODEX_VALUE = {
    "-c",
    "--config",
    "--enable",
    "--disable",
    "--remote",
    "--remote-auth-token-env",
    "-i",
    "--image",
    "-m",
    "--model",
    "--local-provider",
    "-p",
    "--profile",
    "-s",
    "--sandbox",
    "-C",
    "--cd",
    "--add-dir",
    "-a",
    "--ask-for-approval",
}
CODEX_DROP = {"-C", "--cd", "-i", "--image", "--worktree", "--last", "--all"}
CODEX_NON_TUI = {"app-server", "exec", "mcp", "mcp-server"}

BRAILLE_SPINNER = re.compile(r"^[⠀-⣿]\s*")
UUIDISH = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHELLS = {"zsh", "bash", "fish", "sh", "dash", "login"}


# --------------------------------------------------------------------------- processes


@dataclass
class Proc:
    pid: int
    ppid: int
    pgid: int
    tpgid: int
    tty: str
    argv: list[str]
    _environ: dict[str, str] | None = field(default=None, repr=False, compare=False)

    @property
    def foreground(self) -> bool:
        """In the foreground process group of its terminal."""
        return self.pgid == self.tpgid

    def environ(self) -> dict[str, str]:
        """The process environment (Linux only; empty when unreadable)."""
        if self._environ is None:
            self._environ = read_environ(self.pid)
        return self._environ


def list_processes() -> list[Proc]:
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,pgid=,tpgid=,tty=,args="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    procs = []
    for line in out.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        argv = read_cmdline(int(parts[0]))
        if argv is None:
            # ps joins arguments with spaces, losing their boundaries; best effort.
            try:
                argv = shlex.split(parts[5])
            except ValueError:
                argv = parts[5].split()
        procs.append(
            Proc(
                int(parts[0]),
                int(parts[1]),
                int(parts[2]),
                int(parts[3]),
                parts[4],
                argv,
            )
        )
    return procs


def read_cmdline(pid: int) -> list[str] | None:
    """Exact argv on Linux; None where /proc is unavailable."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    args = [a.decode(errors="replace") for a in raw.split(b"\0")]
    if args and args[-1] == "":
        args.pop()
    return args or None


def read_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


def process_cwd(pid: int) -> str | None:
    if sys.platform.startswith("linux"):
        try:
            return os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            return None
    out = subprocess.run(
        ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    return None


def read_json_prefix(path: Path) -> dict | None:
    """Parse the JSON object at the start of the file.

    Claude rewrites these files in place; tolerate a trailing fragment from a concurrent write.
    """
    try:
        text = path.read_text()
        obj, _ = json.JSONDecoder().raw_decode(text)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- arguments


def filter_args(args: list[str], value: set[str], optional: set[str], drop: set[str]) -> list[str]:
    """Keep the user's flags (with their values), drop positionals and resume-related flags."""
    kept: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if not tok.startswith("-") or tok == "-":
            continue  # positional: subcommand, session id or prompt
        name = tok.split("=", 1)[0]
        group = [tok]
        if "=" not in tok:
            has_next = i < len(args)
            if has_next and (name in value or (name in optional and not args[i].startswith("-"))):
                group.append(args[i])
                i += 1
        if name not in drop:
            kept.extend(group)
    return kept


INTERPRETERS = {"node", "bun", "deno"}


def exe_index(argv: list[str], exe: str) -> int | None:
    """Where the program sits in argv: first, or right after a script interpreter.

    Only the program itself counts, so a wrapper such as `sh -c "codex resume <id>; exec zsh"`
    is not mistaken for the agent.
    """
    if argv and os.path.basename(argv[0]) == exe:
        return 0
    interpreted = len(argv) > 1 and os.path.basename(argv[0]) in INTERPRETERS
    if interpreted and os.path.basename(argv[1]) == exe:
        return 1
    return None


def resolve_exe(kind: str, token: str, proc: Proc) -> str:
    """Absolute path to launch the agent with, for launchers that do not search the user's PATH.

    Prefer what the user's own command name resolves to (e.g. ~/.local/bin/codex): the running
    process may be an internal binary the launcher handed off to, whose path is not the entry point.
    """
    path = proc.environ().get("PATH") or os.environ.get("PATH")
    found = shutil.which(kind, path=path)
    if found:
        return found
    if os.path.isabs(token):
        return token
    return shutil.which(token, path=path) or token


def codex_title_name(title: str) -> tuple[str | None, str, bool]:
    """Split a Codex terminal title into (thread name, title without spinner, busy).

    Codex titles are "<thread name> | <dir>" once the thread has a name, otherwise just "<dir>",
    with a braille spinner in front while a turn is running.
    """
    busy = bool(BRAILLE_SPINNER.match(title))
    stripped = BRAILLE_SPINNER.sub("", title)
    name = stripped.rsplit(" | ", 1)[0] if " | " in stripped else None
    return name, stripped, busy


class CodexIndex:
    def __init__(self, db_path: Path = CODEX_STATE_DB) -> None:
        self.db = None
        if db_path.exists():
            self.db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)

    def lookup_name(self, name: str, cwd: str | None) -> str | None:
        if not self.db:
            return None
        row = self.db.execute(
            "select id from threads where name = ? and archived = 0"
            " and attached_thread_parent_id is null"
            " order by (cwd = ?) desc, recency_at_ms desc limit 1",
            (name, cwd or ""),
        ).fetchone()
        return row[0] if row else None

    def cwd(self, thread_id: str) -> str | None:
        if not self.db:
            return None
        row = self.db.execute("select cwd from threads where id = ?", (thread_id,)).fetchone()
        return row[0] if row else None

    def exists(self, thread_id: str) -> bool:
        if not self.db:
            return False
        return (
            self.db.execute("select 1 from threads where id = ?", (thread_id,)).fetchone()
            is not None
        )


# --------------------------------------------------------------------------- pane description


def _agent(pane: dict, kind: str, exe: str, resume: list[str], **fields) -> dict:
    """Fill in an agent pane. resume is the argument list after the program name."""
    pane.update(kind=kind, **fields)
    pane["exe"] = exe
    pane["resume_argv"] = [kind, *resume]
    pane["resume_cmd"] = shlex.join(pane["resume_argv"])
    return pane


def describe_pane(
    procs: list[Proc],
    title: str,
    cwd: str | None,
    codex: CodexIndex,
    is_self: bool = False,
) -> dict:
    """Work out what is running in one pane and how to bring it back.

    procs are the processes attached to the pane (its shell and everything under it).
    """
    pane: dict = {"title": title, "cwd": cwd}

    # Claude Code: any process in the pane with a ~/.claude/sessions/<pid>.json.
    for p in procs:
        info = read_json_prefix(CLAUDE_SESSIONS / f"{p.pid}.json")
        if info and info.get("sessionId") and info.get("kind", "interactive") == "interactive":
            idx = exe_index(p.argv, "claude")
            idx = 0 if idx is None else idx
            flags = filter_args(p.argv[idx + 1 :], CLAUDE_VALUE, CLAUDE_OPTIONAL_VALUE, CLAUDE_DROP)
            sid = info["sessionId"]
            return _agent(
                pane,
                "claude",
                resolve_exe("claude", p.argv[idx], p),
                [*flags, "--resume", sid],
                session_id=sid,
                name=info.get("name"),
                status=info.get("status"),
                busy=info.get("status") == "busy",
                cwd=info.get("cwd") or cwd,
                flags=flags,
            )

    # Claude Code that has not finished starting (e.g. at the folder-trust prompt) has no pid
    # file yet.
    for p in procs:
        idx = exe_index(p.argv, "claude")
        if idx is None or not p.foreground:
            continue
        args = p.argv[idx + 1 :]
        flags = filter_args(args, CLAUDE_VALUE, CLAUDE_OPTIONAL_VALUE, CLAUDE_DROP)
        sid = None
        for i, tok in enumerate(args[:-1]):
            if tok in ("-r", "--resume", "--session-id") and UUIDISH.match(args[i + 1]):
                sid = args[i + 1]
        _agent(
            pane,
            "claude",
            resolve_exe("claude", p.argv[idx], p),
            [*flags, "--resume", *([sid] if sid else [])],
            session_id=sid,
            name=None,
            status="starting",
            busy=False,
            flags=flags,
            cwd=process_cwd(p.pid) or cwd,
        )
        if not sid:
            pane["note"] = "session not started yet; unpark opens the resume picker"
        return pane

    # Codex: a process in the pane whose argv contains the codex executable.
    for p in procs:
        idx = exe_index(p.argv, "codex")
        if idx is None:
            continue
        args = p.argv[idx + 1 :]
        if args and args[0] in CODEX_NON_TUI:
            continue
        flags = filter_args(args, CODEX_VALUE, set(), CODEX_DROP)
        name, stripped, busy = codex_title_name(title)
        sid = codex.lookup_name(name, cwd) if name else None
        how = "name"
        if not sid:
            # Started with `codex resume <uuid>` and never renamed: the uuid is on the command line.
            positionals = [a for a in args if UUIDISH.match(a)]
            if positionals and codex.exists(positionals[-1]):
                sid, how = positionals[-1], "argv"
        _agent(
            pane,
            "codex",
            resolve_exe("codex", p.argv[idx], p),
            [*flags, "resume", *([sid] if sid else [])],
            session_id=sid,
            name=name or stripped,
            cwd=(codex.cwd(sid) if sid else None) or process_cwd(p.pid) or cwd,
            busy=busy,
            flags=flags,
            resolved_by=how if sid else None,
        )
        if not sid:
            # e.g. a brand-new session with no messages yet: open the picker for this cwd.
            pane["note"] = "could not identify the thread; unpark opens the resume picker"
        return pane

    if is_self:
        pane.update(kind="shell", note="pane that ran park")
        return pane

    # Anything else: a plain shell, or a foreground job (ssh, vim...) to show but not re-run.
    fg = [
        p for p in procs if p.foreground and os.path.basename(p.argv[0]).lstrip("-") not in SHELLS
    ]
    if fg:
        pane.update(
            kind="other",
            command=shlex.join(fg[0].argv),
            cwd=process_cwd(fg[0].pid) or cwd,
        )
    else:
        pane.update(kind="shell")
    return pane


# --------------------------------------------------------------------------- reporting


def status_label(p: dict) -> str:
    if p["kind"] not in AGENT_KINDS:
        return ""
    if p.get("busy"):
        return "BUSY"
    status = p.get("status") or "idle"
    # Claude reports "shell" when idle at the prompt but still running background tasks.
    return "idle+bg" if status == "shell" else status


def report(groups: list[tuple[str, list[tuple[str, dict]]]], unit: str) -> dict:
    """Print what will be parked; return counts.

    groups: [(heading, [(row label, pane), ...]), ...]; unit names a group ("window", "session").
    """
    panes = [p for _, rows in groups for _, p in rows]
    for heading, rows in groups:
        print(heading)
        for label, p in rows:
            name = p.get("name") or p.get("title") or ""
            extra = p.get("note") or p.get("command") or ""
            print(f"  {label:<7} {p['kind']:<6} {status_label(p):<8} {name[:48]:<48} {extra}")
    agents = [p for p in panes if p["kind"] in AGENT_KINDS]
    busy = [p for p in agents if p.get("busy")]
    with_bg = [p for p in agents if p.get("status") == "shell"]
    print(f"\n{len(groups)} {unit}(s), {len(panes)} pane(s), {len(agents)} agent session(s).")
    if with_bg:
        print(
            f"{len(with_bg)} Claude session(s) are idle but have background tasks (idle+bg); "
            "those tasks stop and need re-arming after unpark."
        )
    if busy:
        print(
            f"{len(busy)} agent(s) are mid-turn (BUSY). "
            "Parking interrupts the turn; the conversation is kept up to that point."
        )
    return {"panes": len(panes), "agents": len(agents), "busy": len(busy)}


def confirm(counts: dict, question: str, args) -> bool:
    """Apply --force and --yes (callers handle --dry-run first). True means go ahead."""
    if counts["busy"] and not args.force:
        print(
            "Refusing to park while agents are busy. Wait for them, or rerun with --force.",
            file=sys.stderr,
        )
        return False
    if args.yes:
        return True
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("Nothing parked.")
    return False
