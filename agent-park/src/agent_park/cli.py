"""park / unpark entry points: pick the terminal backend and parse arguments."""

from __future__ import annotations

import argparse
import os
import sys

BACKENDS = ("iterm", "zellij")


def default_backend() -> str:
    if "ZELLIJ" in os.environ or sys.platform != "darwin":
        return "zellij"
    return "iterm"


def check_backend(backend: str, prog: str) -> bool:
    if backend == "zellij" and not sys.platform.startswith("linux"):
        # Panes are matched to processes through /proc/<pid>/environ, which macOS does not expose.
        print(f"{prog}: the zellij backend is Linux-only", file=sys.stderr)
        return False
    if backend == "iterm" and sys.platform != "darwin":
        print(f"{prog}: the iTerm2 backend is macOS-only", file=sys.stderr)
        return False
    return True


def common(ap: argparse.ArgumentParser) -> None:
    ap.add_argument(
        "--backend",
        choices=BACKENDS,
        default=None,
        help="terminal to work with (default: zellij inside zellij or on Linux, else iTerm2)",
    )


def park_main() -> int:
    ap = argparse.ArgumentParser(
        prog="park",
        description="Record the terminal's windows or sessions with the Claude Code / Codex "
        "session in each pane, then close them. `unpark` brings them back.",
    )
    common(ap)
    ap.add_argument(
        "sessions",
        nargs="*",
        help="zellij: sessions to park (default: the current one inside zellij, else all running)",
    )
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument(
        "-w", "--this-window", action="store_true", help="iTerm2: park only the window this runs in"
    )
    scope.add_argument(
        "--window-id",
        action="append",
        metavar="ID",
        help="iTerm2: park only this window id (repeatable)",
    )
    ap.add_argument(
        "-n", "--dry-run", action="store_true", help="show what would be recorded; close nothing"
    )
    ap.add_argument(
        "--json", action="store_true", help="print the snapshot as JSON and close nothing"
    )
    ap.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    ap.add_argument("-f", "--force", action="store_true", help="park even if agents are mid-turn")
    args = ap.parse_args()
    backend = args.backend or default_backend()
    if not check_backend(backend, "park"):
        return 2
    if backend == "zellij":
        if args.this_window or args.window_id:
            ap.error("--this-window and --window-id are iTerm2 options")
        from . import zellij

        return zellij.park(args)
    if args.sessions:
        ap.error("session names are a zellij option")
    from . import iterm

    return iterm.run(iterm.park, args, "park")


def unpark_main() -> int:
    ap = argparse.ArgumentParser(
        prog="unpark",
        description="Bring back what park closed and resume every agent session.",
    )
    common(ap)
    ap.add_argument(
        "snapshot", nargs="*", help="number from --list, or a snapshot path (default: all pending)"
    )
    ap.add_argument("-l", "--list", action="store_true", help="list parked snapshots")
    args = ap.parse_args()
    backend = args.backend or default_backend()
    if not check_backend(backend, "unpark"):
        return 2
    try:
        if backend == "zellij":
            from . import zellij

            return zellij.list_parked() if args.list else zellij.unpark(args)
        from . import iterm

        return iterm.list_parked() if args.list else iterm.run(iterm.unpark, args, "unpark")
    except LookupError as e:
        print(f"unpark: {e}", file=sys.stderr)
        return 2


def entry(fn) -> None:
    sys.exit(fn())


def park() -> None:
    entry(park_main)


def unpark() -> None:
    entry(unpark_main)
