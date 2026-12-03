#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["iterm2>=2.7"]
# ///
"""park / unpark: close iTerm2 windows full of Claude Code and Codex sessions, and bring them back.

park    records every window's frame, tabs, split-pane tree and pane sizes, plus for each pane
        what to run to get it back (claude --resume <id>, codex resume <id>, or cd to the shell's
        directory), writes the snapshot, then closes the windows.
unpark  rebuilds the windows from pending snapshots and resumes each session with its original flags.

Snapshots live in ~/.local/state/iterm-park/{pending,restored}/.
Requires iTerm2's Python API (Settings > General > Magic > Enable Python API).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import iterm2

STATE_DIR = Path(
    os.environ.get("ITERM_PARK_DIR", Path.home() / ".local/state/iterm-park")
)
PENDING = STATE_DIR / "pending"
RESTORED = STATE_DIR / "restored"
CLAUDE_SESSIONS = Path.home() / ".claude/sessions"
CODEX_STATE_DB = Path.home() / ".codex/state_5.sqlite"
SNAPSHOT_VERSION = 1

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

BRAILLE_SPINNER = re.compile(r"^[⠀-⣿]")


# --------------------------------------------------------------------------- process inspection


@dataclass
class Proc:
    pid: int
    ppid: int
    pgid: int
    tpgid: int
    tty: str
    argv: list[str]

    @property
    def foreground(self) -> bool:
        return self.pgid == self.tpgid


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


def process_cwd(pid: int) -> str | None:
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
    """Claude rewrites these files in place; tolerate a trailing fragment from a concurrent write."""
    try:
        text = path.read_text()
        obj, _ = json.JSONDecoder().raw_decode(text)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def filter_args(
    args: list[str], value: set[str], optional: set[str], drop: set[str]
) -> list[str]:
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
            if has_next and (
                name in value or (name in optional and not args[i].startswith("-"))
            ):
                group.append(args[i])
                i += 1
        if name not in drop:
            kept.extend(group)
    return kept


def args_after_exe(argv: list[str], exe: str) -> list[str] | None:
    for idx, tok in enumerate(argv):
        if os.path.basename(tok) == exe:
            return argv[idx + 1 :]
    return None


class CodexIndex:
    def __init__(self) -> None:
        self.db = None
        if CODEX_STATE_DB.exists():
            self.db = sqlite3.connect(
                f"file:{CODEX_STATE_DB}?mode=ro", uri=True, timeout=5
            )

    def lookup_name(self, name: str, cwd: str | None) -> str | None:
        if not self.db:
            return None
        row = self.db.execute(
            "select id from threads where name = ? and archived = 0 and attached_thread_parent_id is null "
            "order by (cwd = ?) desc, recency_at_ms desc limit 1",
            (name, cwd or ""),
        ).fetchone()
        return row[0] if row else None

    def cwd(self, thread_id: str) -> str | None:
        if not self.db:
            return None
        row = self.db.execute(
            "select cwd from threads where id = ?", (thread_id,)
        ).fetchone()
        return row[0] if row else None

    def exists(self, thread_id: str) -> bool:
        if not self.db:
            return False
        return (
            self.db.execute(
                "select 1 from threads where id = ?", (thread_id,)
            ).fetchone()
            is not None
        )


UUIDISH = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def describe_pane(
    tty: str,
    title: str,
    cwd: str | None,
    by_tty: dict[str, list[Proc]],
    codex: CodexIndex,
    self_tty: str | None,
) -> dict:
    """Work out what is running in one pane and how to bring it back."""
    short_tty = tty.removeprefix("/dev/")
    procs = by_tty.get(short_tty, [])
    pane: dict = {"tty": tty, "title": title, "cwd": cwd}

    # Claude Code: any process on this tty with a ~/.claude/sessions/<pid>.json.
    for p in procs:
        info = read_json_prefix(CLAUDE_SESSIONS / f"{p.pid}.json")
        if (
            info
            and info.get("sessionId")
            and info.get("kind", "interactive") == "interactive"
        ):
            args = args_after_exe(p.argv, "claude") or p.argv[1:]
            flags = filter_args(args, CLAUDE_VALUE, CLAUDE_OPTIONAL_VALUE, CLAUDE_DROP)
            sid = info["sessionId"]
            pane.update(
                kind="claude",
                session_id=sid,
                name=info.get("name"),
                status=info.get("status"),
                busy=info.get("status") == "busy",
                cwd=info.get("cwd") or cwd,
                flags=flags,
                resume_cmd=shlex.join(["claude", *flags, "--resume", sid]),
            )
            return pane

    # Claude Code that has not finished starting (e.g. at the folder-trust prompt) has no pid file yet.
    for p in procs:
        args = args_after_exe(p.argv, "claude")
        if args is None or not p.foreground:
            continue
        flags = filter_args(args, CLAUDE_VALUE, CLAUDE_OPTIONAL_VALUE, CLAUDE_DROP)
        sid = None
        for i, tok in enumerate(args[:-1]):
            if tok in ("-r", "--resume", "--session-id") and UUIDISH.match(args[i + 1]):
                sid = args[i + 1]
        pane.update(
            kind="claude",
            session_id=sid,
            name=None,
            status="starting",
            busy=False,
            flags=flags,
            cwd=process_cwd(p.pid) or cwd,
        )
        if sid:
            pane["resume_cmd"] = shlex.join(["claude", *flags, "--resume", sid])
        else:
            pane["resume_cmd"] = shlex.join(["claude", *flags, "--resume"])
            pane["note"] = "session not started yet; unpark opens the resume picker"
        return pane

    # Codex: a process on this tty whose argv contains the codex executable.
    for p in procs:
        args = args_after_exe(p.argv, "codex")
        if args is None or (
            args and args[0] in {"app-server", "exec", "mcp", "mcp-server"}
        ):
            continue
        flags = filter_args(args, CODEX_VALUE, set(), CODEX_DROP)
        busy = bool(BRAILLE_SPINNER.match(title))
        # Title is "<thread name> | <dir>" once the thread has a name, otherwise just "<dir>".
        stripped = re.sub(r"^[⠀-⣿]\s*", "", title)
        name = stripped.rsplit(" | ", 1)[0] if " | " in stripped else None
        sid = codex.lookup_name(name, cwd) if name else None
        how = "name"
        if not sid:
            # Started with `codex resume <uuid>` and never renamed: the uuid is on the command line.
            positionals = [a for a in args if UUIDISH.match(a)]
            if positionals and codex.exists(positionals[-1]):
                sid, how = positionals[-1], "argv"
        pane.update(
            kind="codex",
            session_id=sid,
            name=name or stripped,
            cwd=(codex.cwd(sid) if sid else None) or process_cwd(p.pid) or cwd,
            busy=busy,
            flags=flags,
            resolved_by=how if sid else None,
        )
        if sid:
            pane["resume_cmd"] = shlex.join(["codex", *flags, "resume", sid])
        else:
            # Unresolvable (e.g. a brand-new session with no messages yet): open the picker for this cwd.
            pane["resume_cmd"] = shlex.join(["codex", *flags, "resume"])
            pane["note"] = (
                "could not identify the thread; unpark opens the resume picker"
            )
        return pane

    if self_tty and tty == self_tty:
        pane.update(kind="shell", resume_cmd=None, note="pane that ran park")
        return pane

    # Anything else: a plain shell, or a foreground job (ssh, vim...) we retype but do not auto-run.
    shells = {"zsh", "bash", "fish", "sh", "login"}
    fg = [
        p
        for p in procs
        if p.foreground and os.path.basename(p.argv[0]).lstrip("-") not in shells
    ]
    if fg:
        pane.update(
            kind="other",
            command=shlex.join(fg[0].argv),
            resume_cmd=None,
            cwd=process_cwd(fg[0].pid) or cwd,
        )
    else:
        pane.update(kind="shell", resume_cmd=None)
    return pane


# --------------------------------------------------------------------------- park


async def snapshot_node(node, ctx) -> dict:
    if isinstance(node, iterm2.session.Splitter):
        return {
            "split": "vertical" if node.vertical else "horizontal",
            "children": [await snapshot_node(child, ctx) for child in node.children],
        }
    s: iterm2.Session = node
    tty = await s.async_get_variable("tty")
    title = (
        await s.async_get_variable("terminalWindowName")
        or await s.async_get_variable("autoName")
        or ""
    )
    cwd = await s.async_get_variable("path")
    pane = describe_pane(tty, title, cwd, ctx["by_tty"], ctx["codex"], ctx["self_tty"])
    pane["cols"], pane["rows"] = s.grid_size.width, s.grid_size.height
    return {"pane": pane}


def iter_panes(node):
    if "pane" in node:
        yield node["pane"]
    else:
        for c in node["children"]:
            yield from iter_panes(c)


def summarize(snapshot: dict) -> tuple[list[str], int, list[dict]]:
    lines, busy = [], []
    total = 0
    for wi, w in enumerate(snapshot["windows"], 1):
        lines.append(f"window {wi}  ({len(w['tabs'])} tabs)")
        for ti, t in enumerate(w["tabs"], 1):
            for p in iter_panes(t["layout"]):
                total += 1
                label = p.get("name") or p.get("title") or ""
                status = ""
                if p["kind"] in ("claude", "codex"):
                    status = p.get("status") or "idle"
                    if (
                        status == "shell"
                    ):  # Claude: idle, but background shell tasks are running
                        status = "idle+bg"
                    if p.get("busy"):
                        status = "BUSY"
                    if p.get("busy"):
                        busy.append(p)
                extra = p.get("note") or p.get("command") or ""
                lines.append(
                    f"  tab {ti:<2} {p['kind']:<6} {status:<8} {label[:48]:<48} {extra}"
                )
    return lines, total, busy


def write_snapshot(snap: dict) -> Path:
    """Durably write the snapshot before anything is closed."""
    PENDING.mkdir(parents=True, exist_ok=True)
    path = PENDING / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.json"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(snap, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


async def park(connection, args) -> int:
    app = await iterm2.async_get_app(connection)
    self_sid = os.environ.get("ITERM_SESSION_ID", "").split(":")[-1] or None
    self_session = app.get_session_by_id(self_sid) if self_sid else None
    self_window = None
    if self_session:
        for w in app.windows:
            if any(s.session_id == self_sid for t in w.tabs for s in t.sessions):
                self_window = w

    if args.window_id:
        windows = [w for w in app.windows if w.window_id in args.window_id]
        missing = set(args.window_id) - {w.window_id for w in windows}
        if missing:
            print(
                f"park: no such window(s): {', '.join(sorted(missing))}",
                file=sys.stderr,
            )
            return 2
    elif args.this_window:
        if not self_window:
            print("park: --this-window needs to run inside iTerm2", file=sys.stderr)
            return 2
        windows = [self_window]
    else:
        windows = list(app.windows)
    if not windows:
        print("park: no windows to park")
        return 0

    ctx = {
        "by_tty": {},
        "codex": CodexIndex(),
        "self_tty": await self_session.async_get_variable("tty")
        if self_session
        else None,
    }
    for p in list_processes():
        ctx["by_tty"].setdefault(p.tty, []).append(p)

    snap = {
        "version": SNAPSHOT_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "windows": [],
    }
    for w in windows:
        frame = await w.async_get_frame()
        tabs = []
        for t in w.tabs:
            tabs.append({"layout": await snapshot_node(t.root, ctx), "title": None})
        snap["windows"].append(
            {
                "iterm_window_id": w.window_id,
                "frame": {
                    "x": frame.origin.x,
                    "y": frame.origin.y,
                    "w": frame.size.width,
                    "h": frame.size.height,
                },
                "tabs": tabs,
            }
        )

    if args.json:
        print(json.dumps(snap, indent=2))
        return 0
    lines, total, busy = summarize(snap)
    print("\n".join(lines))
    agents = sum(
        1
        for w in snap["windows"]
        for t in w["tabs"]
        for p in iter_panes(t["layout"])
        if p["kind"] in ("claude", "codex")
    )
    print(f"\n{len(windows)} window(s), {total} pane(s), {agents} agent session(s).")
    bg = sum(
        1
        for w in snap["windows"]
        for t in w["tabs"]
        for p in iter_panes(t["layout"])
        if p.get("status") == "shell"
    )
    if bg:
        print(
            f"{bg} Claude session(s) are idle but have background tasks (idle+bg); those tasks stop and need re-arming after unpark."
        )
    if busy:
        print(
            f"{len(busy)} agent(s) are mid-turn (BUSY). Closing interrupts the turn; the conversation is kept up to that point."
        )
    if args.dry_run:
        return 0
    if busy and not args.force:
        print(
            "Refusing to park while agents are busy. Wait for them, or rerun with --force.",
            file=sys.stderr,
        )
        return 1
    if not args.yes:
        try:
            answer = input(f"Record and close {len(windows)} window(s)? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing closed.")
            return 1

    path = write_snapshot(snap)
    print(f"Saved {path}")

    # Close our own window last, because closing it ends this process.
    ordered = [w for w in windows if w is not self_window] + [
        w for w in windows if w is self_window
    ]
    for w in ordered:
        await w.async_close(force=True)
    return 0


# --------------------------------------------------------------------------- unpark


def pane_command(p: dict) -> tuple[str | None, bool]:
    """Return (text to type, whether to press enter)."""
    cd = f"cd {shlex.quote(p['cwd'])}" if p.get("cwd") else None
    if p["kind"] in ("claude", "codex") and p.get("resume_cmd"):
        return (f"{cd} && {p['resume_cmd']}" if cd else p["resume_cmd"]), True
    if p["kind"] == "other" and p.get("command"):
        # Retype ssh/vim/etc. without running it; press enter yourself if you want it.
        if cd:
            return f"{cd}; clear\n{p['command']}", False
        return p["command"], False
    if cd:
        return f"{cd}; clear", True
    return None, False


async def build(node, session: iterm2.Session, leaves: list) -> None:
    if "pane" in node:
        leaves.append((session, node["pane"]))
        return
    sessions = [session]
    for _ in node["children"][1:]:
        sessions.append(
            await sessions[-1].async_split_pane(vertical=node["split"] == "vertical")
        )
    for child, s in zip(node["children"], sessions):
        await build(child, s, leaves)


async def restore_window(connection, w: dict) -> int:
    window = await iterm2.Window.async_create(connection)
    if window is None:
        raise RuntimeError("iTerm2 did not create a window")
    f = w["frame"]
    await window.async_set_frame(
        iterm2.Frame(iterm2.Point(f["x"], f["y"]), iterm2.Size(f["w"], f["h"]))
    )
    count = 0
    for ti, t in enumerate(w["tabs"]):
        # A just-created window has tabs[0] but no current_tab yet.
        tab = window.tabs[0] if ti == 0 else await window.async_create_tab()
        leaves: list = []
        await build(t["layout"], tab.current_session or tab.sessions[0], leaves)
        for s, p in leaves:
            s.preferred_size = iterm2.Size(p["cols"], p["rows"])
        await tab.async_update_layout()
        for s, p in leaves:
            text, enter = pane_command(p)
            if text:
                await s.async_send_text(text + ("\n" if enter else ""))
            count += p["kind"] in ("claude", "codex")
    return count


def list_snapshots(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.json")) if directory.exists() else []


async def unpark(connection, args) -> int:
    # Loading the app registers the delegates that split panes and tab creation rely on.
    await iterm2.async_get_app(connection)
    pending = list_snapshots(PENDING)
    if args.list:
        if not pending:
            print("No parked windows.")
        for i, path in enumerate(pending, 1):
            snap = json.loads(path.read_text())
            _, total, _ = summarize(snap)
            names = [
                p.get("name")
                for w in snap["windows"]
                for t in w["tabs"]
                for p in iter_panes(t["layout"])
                if p.get("name")
            ]
            print(
                f"{i}. {snap['created_at']}  {len(snap['windows'])} window(s), {total} pane(s)  {', '.join(names[:6])}{' ...' if len(names) > 6 else ''}"
            )
        return 0
    if args.snapshot:
        chosen = []
        for sel in args.snapshot:
            if sel.isdigit() and 1 <= int(sel) <= len(pending):
                chosen.append(pending[int(sel) - 1])
            elif Path(sel).exists():
                chosen.append(Path(sel))
            else:
                print(
                    f"unpark: no such snapshot: {sel} (see unpark --list)",
                    file=sys.stderr,
                )
                return 2
    else:
        chosen = pending
    if not chosen:
        print("No parked windows.")
        return 0
    RESTORED.mkdir(parents=True, exist_ok=True)
    for path in chosen:
        snap = json.loads(path.read_text())
        if snap.get("version") != SNAPSHOT_VERSION:
            print(
                f"unpark: {path} has unknown version {snap.get('version')}",
                file=sys.stderr,
            )
            return 2
        agents = 0
        for w in snap["windows"]:
            agents += await restore_window(connection, w)
        if path.parent == PENDING:
            os.replace(path, RESTORED / path.name)
        print(
            f"Restored {len(snap['windows'])} window(s), {agents} agent session(s) from {path.name}"
        )
    return 0


# --------------------------------------------------------------------------- main


def main() -> int:
    prog = os.path.basename(sys.argv[0])
    if prog == "unpark":
        ap = argparse.ArgumentParser(
            prog="unpark",
            description="Rebuild parked iTerm2 windows and resume their sessions.",
        )
        ap.add_argument(
            "snapshot",
            nargs="*",
            help="number from --list, or a snapshot path (default: all pending)",
        )
        ap.add_argument(
            "-l", "--list", action="store_true", help="list parked snapshots"
        )
        handler = unpark
    else:
        ap = argparse.ArgumentParser(
            prog="park",
            description="Record iTerm2 windows (layout + Claude Code/Codex sessions), then close them.",
        )
        scope = ap.add_mutually_exclusive_group()
        scope.add_argument(
            "-w",
            "--this-window",
            action="store_true",
            help="park only the window this runs in",
        )
        scope.add_argument(
            "--window-id",
            action="append",
            metavar="ID",
            help="park only this iTerm2 window id (repeatable)",
        )
        ap.add_argument(
            "-n",
            "--dry-run",
            action="store_true",
            help="show what would be recorded; close nothing",
        )
        ap.add_argument(
            "--json",
            action="store_true",
            help="print the snapshot as JSON and close nothing",
        )
        ap.add_argument(
            "-y", "--yes", action="store_true", help="do not ask for confirmation"
        )
        ap.add_argument(
            "-f",
            "--force",
            action="store_true",
            help="park even if agents are mid-turn",
        )
        handler = park
    args = ap.parse_args()

    result = {"code": 0}

    async def runner(connection):
        result["code"] = await handler(connection, args)

    try:
        iterm2.run_until_complete(runner, retry=False)
    except Exception as e:  # connection refused etc.
        if "Connect call failed" in str(e) or isinstance(
            e, (ConnectionRefusedError, FileNotFoundError)
        ):
            print(
                f"{prog}: cannot reach iTerm2's Python API. Enable it in Settings > General > Magic.",
                file=sys.stderr,
            )
            return 2
        raise
    return result["code"]


if __name__ == "__main__":
    sys.exit(main())
