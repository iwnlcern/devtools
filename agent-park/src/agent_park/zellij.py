"""zellij backend (Linux).

zellij already serializes sessions and can resurrect a killed one with its tabs, splits and pane
commands. What it cannot know is that a pane running `claude` should come back as
`claude --resume <id>` rather than as a fresh session. So park:

1. finds the agent in each pane (a pane's processes carry ZELLIJ_SESSION_NAME and ZELLIJ_PANE_ID
   in their environment),
2. sets each pane's resurrect command (`zellij action set-resurrect-command`),
3. saves the session and checks the saved layout really contains every resume command,
4. kills the session, which leaves it resurrectable.

unpark resurrects it in the background with every command running (`zellij attach -b -f`), and
attaches when there is exactly one session to restore and a terminal to attach from.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import state
from .agents import (
    AGENT_KINDS,
    CodexIndex,
    Proc,
    confirm,
    describe_pane,
    list_processes,
    report,
)

ANSI = re.compile(r"\x1b\[[0-9;]*m")
LOGIN_SHELL = 'exec "${SHELL:-/bin/sh}" -l'
SAVE_TIMEOUT = 5.0


class ZellijError(RuntimeError):
    pass


def zellij(*args: str, session: str | None = None, check: bool = True) -> str:
    cmd = ["zellij", *(["--session", session] if session else []), *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise ZellijError(f"{shlex.join(cmd)} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def parse_sessions(text: str) -> dict[str, bool]:
    """`zellij list-sessions` output -> {name: exited}."""
    sessions = {}
    for raw in ANSI.sub("", text).splitlines():
        line = raw.strip()
        if not line or line.startswith("No active zellij sessions"):
            continue
        sessions[line.split()[0]] = "EXITED" in line
    return sessions


def list_sessions() -> dict[str, bool]:
    return parse_sessions(zellij("list-sessions", "--no-formatting", check=False))


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "zellij"


def layout_file(zellij_session_id: str) -> Path | None:
    """The layout zellij resurrects the session from (internal path; may move between versions)."""
    matches = sorted(
        cache_dir().glob(f"contract_version_*/session_info/{zellij_session_id}/session-layout.kdl"),
        key=lambda p: p.stat().st_mtime,
    )
    return matches[-1] if matches else None


def resurrect_argv(p: dict) -> list[str] | None:
    """What a pane should come back as; None keeps zellij's own choice (plain shells)."""
    if p["kind"] in AGENT_KINDS:
        # Absolute program path: the resurrected server may not have the user's PATH. After the
        # agent exits the pane drops into a login shell, as in a normal terminal.
        line = shlex.join([p["exe"], *p["resume_argv"][1:]])
        return ["/bin/sh", "-c", f"{line}; {LOGIN_SHELL}"]
    if p["kind"] == "other":
        # Never re-run ssh, vim, builds... on resurrection: say what was there and give a shell.
        banner = f"[agent-park] this pane was running: {p['command']}"
        return ["/bin/sh", "-c", f"printf '%s\\n' {shlex.quote(banner)}; {LOGIN_SHELL}"]
    if p.get("note") == "pane that ran park":
        return ["/bin/sh", "-c", LOGIN_SHELL]
    return None


def snapshot_session(name: str, procs_by_pane: dict, codex: CodexIndex, self_pane) -> dict:
    panes = json.loads(zellij("action", "list-panes", "--all", "--json", session=name))
    session_ids = {
        p.environ().get("ZELLIJ_SESSION_ID") for ps in procs_by_pane.values() for p in ps
    } - {None}
    out = []
    for raw in panes:
        if raw.get("is_plugin"):
            continue
        pane_id = str(raw["id"])
        pane = describe_pane(
            procs_by_pane.get(pane_id, []),
            raw.get("title") or "",
            raw.get("pane_cwd"),
            codex,
            is_self=self_pane == (name, pane_id),
        )
        pane.update(
            pane_id=pane_id,
            tab=raw.get("tab_name"),
            tab_position=raw.get("tab_position"),
            floating=raw.get("is_floating", False),
        )
        argv = resurrect_argv(pane)
        if argv:
            pane["resurrect_argv"] = argv
        out.append(pane)
    out.sort(key=lambda p: (p.get("tab_position") or 0, int(p["pane_id"])))
    return {
        "name": name,
        "zellij_session_id": next(iter(session_ids)) if len(session_ids) == 1 else None,
        "panes": out,
    }


def panes_by_session(procs: list[Proc]) -> dict[str, dict[str, list[Proc]]]:
    """{session name: {pane id: processes}} from each process's inherited zellij variables."""
    out: dict[str, dict[str, list[Proc]]] = {}
    for p in procs:
        env = p.environ()
        name, pane_id = env.get("ZELLIJ_SESSION_NAME"), env.get("ZELLIJ_PANE_ID")
        if name and pane_id:
            out.setdefault(name, {}).setdefault(pane_id, []).append(p)
    return out


def apply_and_verify(sess: dict) -> str:
    """Set every resurrect command, save, and return the saved layout once it contains them all."""
    name = sess["name"]
    for p in sess["panes"]:
        if "resurrect_argv" in p:
            args = ["action", "set-resurrect-command", "--pane-id", p["pane_id"]]
            if p.get("cwd"):
                args += ["--cwd", p["cwd"]]
            zellij(*args, "--", *p["resurrect_argv"], session=name)
    zellij("action", "save-session", session=name)

    if not sess["zellij_session_id"]:
        raise ZellijError(f"{name}: could not tell which saved layout belongs to this session")
    expected = [
        p["session_id"] for p in sess["panes"] if p["kind"] in AGENT_KINDS and p.get("session_id")
    ]
    deadline = time.monotonic() + SAVE_TIMEOUT
    while True:
        path = layout_file(sess["zellij_session_id"])
        text = path.read_text() if path else ""
        missing = [sid for sid in expected if sid not in text]
        if path and not missing:
            return text
        if time.monotonic() > deadline:
            where = path or "no saved layout found"
            raise ZellijError(
                f"{name}: saved layout ({where}) is missing {len(missing)} resume command(s)"
            )
        time.sleep(0.2)


def clear_overrides(sess: dict) -> None:
    for p in sess["panes"]:
        if "resurrect_argv" in p:
            zellij(
                "action",
                "set-resurrect-command",
                "--pane-id",
                p["pane_id"],
                "--clear",
                session=sess["name"],
                check=False,
            )


def park(args) -> int:
    if not shutil.which("zellij"):
        print("park: zellij is not installed", file=sys.stderr)
        return 2
    live = {n for n, exited in list_sessions().items() if not exited}
    inside = os.environ.get("ZELLIJ_SESSION_NAME") if "ZELLIJ" in os.environ else None
    names = args.sessions or ([inside] if inside else sorted(live))
    unknown = [n for n in names if n not in live]
    if unknown:
        print(f"park: no running zellij session(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if not names:
        print("park: no running zellij sessions")
        return 0

    self_pane = (inside, os.environ.get("ZELLIJ_PANE_ID")) if inside else None
    procs = panes_by_session(list_processes())
    codex = CodexIndex()
    sessions = [snapshot_session(n, procs.get(n, {}), codex, self_pane) for n in names]
    snap = state.new_snapshot("zellij", host=socket.gethostname(), sessions=sessions)

    if args.json:
        print(json.dumps(snap, indent=2))
        return 0
    groups = [
        (
            f"session {s['name']}",
            [(f"tab {(p.get('tab_position') or 0) + 1}", p) for p in s["panes"]],
        )
        for s in sessions
    ]
    counts = report(groups, "session")
    if args.dry_run:
        return 0
    if not confirm(counts, f"Record and kill {len(names)} zellij session(s)?", args):
        return 1

    done = []
    for sess in sessions:
        try:
            sess["layout_kdl"] = apply_and_verify(sess)
            done.append(sess)
        except ZellijError as e:
            clear_overrides(sess)
            print(f"park: not parking {sess['name']}: {e}", file=sys.stderr)
    if not done:
        return 1
    snap["sessions"] = done
    path = state.write_snapshot(snap)
    print(f"Saved {path}")

    # Kill our own session last, because that ends this process.
    for sess in sorted(done, key=lambda s: s["name"] == inside):
        zellij("kill-session", sess["name"])
        print(f"Parked {sess['name']}")
    return 0 if len(done) == len(sessions) else 1


def fallback_layout(sess: dict, snapshot_path: Path) -> Path:
    """When zellij lost the session, a layout to start it from, with commands running."""
    text = re.sub(r"^\s*start_suspended true\s*$\n?", "", sess["layout_kdl"], flags=re.M)
    path = snapshot_path.with_name(f"{snapshot_path.stem}-{sess['name']}.kdl")
    path.write_text(text)
    return path


def unpark(args) -> int:
    if not shutil.which("zellij"):
        print("unpark: zellij is not installed", file=sys.stderr)
        return 2
    chosen = state.select("zellij", args.snapshot)
    host = socket.gethostname()
    chosen = [p for p in chosen if state.load(p).get("host") in (None, host)]
    if not chosen:
        print("No parked zellij sessions on this machine.")
        return 0

    restored, failed = [], 0
    for path in chosen:
        snap = state.load(path)
        ok = True
        for sess in snap["sessions"]:
            name = sess["name"]
            status = list_sessions().get(name)
            if status is False:
                print(f"{name}: already running")
                restored.append(name)
                continue
            if status is None:
                kdl = fallback_layout(sess, path)
                print(
                    f"{name}: zellij no longer has this session; "
                    "start it from the saved layout with:\n"
                    f"  zellij --session {shlex.quote(name)} "
                    f"--new-session-with-layout {shlex.quote(str(kdl))}",
                    file=sys.stderr,
                )
                ok = False
                continue
            zellij("attach", "--create-background", "--force-run-commands", name)
            if list_sessions().get(name) is False:
                agents = sum(p["kind"] in AGENT_KINDS for p in sess["panes"])
                print(f"{name}: resurrected, {agents} agent session(s) resuming")
                restored.append(name)
            else:
                print(f"{name}: zellij did not resurrect the session", file=sys.stderr)
                ok = False
        if ok:
            state.mark_restored(path)
        else:
            failed += 1

    if len(restored) == 1 and sys.stdin.isatty() and sys.stdout.isatty():
        name = restored[0]
        if "ZELLIJ" in os.environ:
            zellij("action", "switch-session", name)
        else:
            os.execvp("zellij", ["zellij", "attach", name])
    elif restored:
        print("Attach with: " + "  |  ".join(f"zellij attach {shlex.quote(n)}" for n in restored))
    return 1 if failed else 0


def list_parked() -> int:
    paths = state.pending("zellij")
    if not paths:
        print("No parked zellij sessions.")
    for i, path in enumerate(paths, 1):
        snap = state.load(path)
        parts = []
        for sess in snap["sessions"]:
            names = [p["name"] for p in sess["panes"] if p.get("name")]
            more = " ..." if len(names) > 4 else ""
            shown = ", ".join(names[:4])
            parts.append(f"{sess['name']} ({len(sess['panes'])} panes: {shown}{more})")
        print(f"{i}. {snap['created_at']}  [{snap.get('host')}]  " + "; ".join(parts))
    return 0
