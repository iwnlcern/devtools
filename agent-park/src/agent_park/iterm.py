"""iTerm2 backend (macOS).

park    records every window's frame, tabs, split-pane tree and pane sizes plus what runs in
        each pane, writes the snapshot, then closes the windows.
unpark  rebuilds the windows and types each pane's resume command into a fresh shell.

Requires iTerm2's Python API (Settings > General > Magic > Enable Python API).
"""

from __future__ import annotations

import os
import shlex
import sys

import iterm2

from . import state
from .agents import AGENT_KINDS, CodexIndex, confirm, describe_pane, list_processes, report


def iter_panes(node):
    if "pane" in node:
        yield node["pane"]
    else:
        for c in node["children"]:
            yield from iter_panes(c)


def snapshot_panes(snap: dict):
    for w in snap["windows"]:
        for t in w["tabs"]:
            yield from iter_panes(t["layout"])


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
    procs = ctx["by_tty"].get(tty.removeprefix("/dev/"), [])
    pane = describe_pane(procs, title, cwd, ctx["codex"], is_self=tty == ctx["self_tty"])
    pane["tty"] = tty
    pane["cols"], pane["rows"] = s.grid_size.width, s.grid_size.height
    return {"pane": pane}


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
        "self_tty": await self_session.async_get_variable("tty") if self_session else None,
    }
    for p in list_processes():
        ctx["by_tty"].setdefault(p.tty, []).append(p)

    snap = state.new_snapshot("iterm", windows=[])
    for w in windows:
        frame = await w.async_get_frame()
        tabs = [{"layout": await snapshot_node(t.root, ctx)} for t in w.tabs]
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
        import json

        print(json.dumps(snap, indent=2))
        return 0
    groups = [
        (
            f"window {wi}  ({len(w['tabs'])} tabs)",
            [
                (f"tab {ti}", p)
                for ti, t in enumerate(w["tabs"], 1)
                for p in iter_panes(t["layout"])
            ],
        )
        for wi, w in enumerate(snap["windows"], 1)
    ]
    counts = report(groups, "window")
    if args.dry_run:
        return 0
    if not confirm(counts, f"Record and close {len(windows)} window(s)?", args):
        return 1

    path = state.write_snapshot(snap)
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
    if p["kind"] in AGENT_KINDS and p.get("resume_cmd"):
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
        sessions.append(await sessions[-1].async_split_pane(vertical=node["split"] == "vertical"))
    for child, s in zip(node["children"], sessions, strict=True):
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
            count += p["kind"] in AGENT_KINDS
    return count


async def unpark(connection, args) -> int:
    # Loading the app registers the delegates that split panes and tab creation rely on.
    await iterm2.async_get_app(connection)
    chosen = state.select("iterm", args.snapshot)
    if not chosen:
        print("No parked iTerm2 windows.")
        return 0
    for path in chosen:
        snap = state.load(path)
        agents = 0
        for w in snap["windows"]:
            agents += await restore_window(connection, w)
        state.mark_restored(path)
        print(
            f"Restored {len(snap['windows'])} window(s), {agents} agent session(s) from {path.name}"
        )
    return 0


def list_parked() -> int:
    paths = state.pending("iterm")
    if not paths:
        print("No parked iTerm2 windows.")
    for i, path in enumerate(paths, 1):
        snap = state.load(path)
        panes = list(snapshot_panes(snap))
        names = [p["name"] for p in panes if p.get("name")]
        more = " ..." if len(names) > 6 else ""
        print(
            f"{i}. {snap['created_at']}  {len(snap['windows'])} window(s), {len(panes)} pane(s)  "
            f"{', '.join(names[:6])}{more}"
        )
    return 0


def run(handler, args, prog: str) -> int:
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
                f"{prog}: cannot reach iTerm2's Python API. "
                "Enable it in Settings > General > Magic.",
                file=sys.stderr,
            )
            return 2
        raise
    return result["code"]
