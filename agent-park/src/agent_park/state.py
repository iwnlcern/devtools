"""Where snapshots live: pending until unpark restores them, then moved to restored."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get("AGENT_PARK_DIR", Path.home() / ".local/state/agent-park"))
PENDING = STATE_DIR / "pending"
RESTORED = STATE_DIR / "restored"
SNAPSHOT_VERSION = 1


def write_snapshot(snap: dict) -> Path:
    """Durably write the snapshot; callers do this before anything is closed."""
    PENDING.mkdir(parents=True, exist_ok=True)
    path = PENDING / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.json"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(snap, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


def new_snapshot(backend: str, **fields) -> dict:
    return {
        "version": SNAPSHOT_VERSION,
        "backend": backend,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        **fields,
    }


def load(path: Path) -> dict:
    snap = json.loads(path.read_text())
    snap.setdefault("backend", "iterm")  # snapshots from before there were backends
    if snap.get("version") != SNAPSHOT_VERSION:
        raise ValueError(f"{path} has unknown snapshot version {snap.get('version')}")
    return snap


def pending(backend: str) -> list[Path]:
    if not PENDING.exists():
        return []
    return [p for p in sorted(PENDING.glob("*.json")) if load(p)["backend"] == backend]


def select(backend: str, selectors: list[str]) -> list[Path]:
    """Snapshots named on the command line (numbers from --list or paths); all pending if none."""
    available = pending(backend)
    if not selectors:
        return available
    chosen = []
    for sel in selectors:
        if sel.isdigit() and 1 <= int(sel) <= len(available):
            chosen.append(available[int(sel) - 1])
        elif Path(sel).exists():
            chosen.append(Path(sel))
        else:
            raise LookupError(f"no such snapshot: {sel} (see unpark --list)")
    return chosen


def mark_restored(path: Path) -> None:
    if path.parent == PENDING:
        RESTORED.mkdir(parents=True, exist_ok=True)
        os.replace(path, RESTORED / path.name)
