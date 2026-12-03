import json
import sqlite3

import pytest

from agent_park import agents
from agent_park.agents import (
    CLAUDE_DROP,
    CLAUDE_OPTIONAL_VALUE,
    CLAUDE_VALUE,
    CODEX_DROP,
    CODEX_VALUE,
    CodexIndex,
    Proc,
    codex_title_name,
    describe_pane,
    filter_args,
)

CLAUDE = (CLAUDE_VALUE, CLAUDE_OPTIONAL_VALUE, CLAUDE_DROP)
CODEX = (CODEX_VALUE, set(), CODEX_DROP)


@pytest.mark.parametrize(
    ("args", "rules", "expected"),
    [
        (
            ["--dangerously-skip-permissions", "--resume", "55666f00-6a80"],
            CLAUDE,
            ["--dangerously-skip-permissions"],
        ),
        (
            ["--dangerously-skip-permissions", "-r", "--model", "opus", "fix it", "-c"],
            CLAUDE,
            ["--dangerously-skip-permissions", "--model", "opus"],
        ),
        (
            ["--dangerously-skip-permissions", "-w", "feat", "--add-dir", "/x", "--model=sonnet"],
            CLAUDE,
            ["--dangerously-skip-permissions", "--add-dir", "/x", "--model=sonnet"],
        ),
        (
            ["--dangerously-bypass-approvals-and-sandbox", "resume", "01a1ca67-f4e6"],
            CODEX,
            ["--dangerously-bypass-approvals-and-sandbox"],
        ),
        (
            ["-c", 'model="o3"', "-m", "gpt", "-C", "/tmp", "do stuff", "--search"],
            CODEX,
            ["-c", 'model="o3"', "-m", "gpt", "--search"],
        ),
    ],
)
def test_filter_args(args, rules, expected):
    assert filter_args(args, *rules) == expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("m3-reviewer | 506poker", ("m3-reviewer", "m3-reviewer | 506poker", False)),
        ("⠴ crypt-rev | cryptography-goon", ("crypt-rev", "crypt-rev | cryptography-goon", True)),
        ("a | b | repo", ("a | b", "a | b | repo", False)),
        ("parktest", (None, "parktest", False)),
    ],
)
def test_codex_title_name(title, expected):
    assert codex_title_name(title) == expected


def proc(pid, argv, fg=True, env=None):
    return Proc(pid, 1, pid, pid if fg else -1, "pts/1", argv, _environ=env or {"PATH": "/usr/bin"})


@pytest.fixture
def claude_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "CLAUDE_SESSIONS", tmp_path)
    monkeypatch.setattr(agents, "process_cwd", lambda pid: "/proc/cwd")
    return tmp_path


@pytest.fixture
def codex_db(tmp_path):
    path = tmp_path / "state.sqlite"
    db = sqlite3.connect(path)
    db.execute(
        "create table threads (id text, name text, cwd text, archived int, "
        "attached_thread_parent_id text, recency_at_ms int)"
    )
    db.executemany(
        "insert into threads values (?, ?, ?, 0, null, ?)",
        [
            ("old", "impl", "/repo", 1),
            ("new", "impl", "/repo", 2),
            ("elsewhere", "impl", "/other", 3),
            ("by-argv-0000-0000-0000-000000000000", None, "/argv", 1),
        ],
    )
    db.commit()
    db.close()
    return CodexIndex(path)


def test_claude_from_pid_file(claude_dir, codex_db):
    (claude_dir / "42.json").write_text(
        json.dumps({"sessionId": "sid-1", "cwd": "/repo", "name": "planner", "status": "busy"})
        + "}garbage"
    )
    p = describe_pane(
        [proc(10, ["-zsh"], fg=False), proc(42, ["claude", "--dangerously-skip-permissions"])],
        "✳ planner",
        "/stale",
        codex_db,
    )
    assert p["kind"] == "claude"
    assert p["session_id"] == "sid-1"
    assert p["cwd"] == "/repo"
    assert p["busy"] is True
    assert p["resume_argv"] == ["claude", "--dangerously-skip-permissions", "--resume", "sid-1"]
    assert p["exe"] == "claude" or p["exe"].endswith("/claude")


def test_claude_still_starting_uses_argv(claude_dir, codex_db):
    sid = "2506a554-8b1f-4017-8b5e-e51d111a14c6"
    p = describe_pane([proc(7, ["claude", "--resume", sid])], "", "/x", codex_db)
    assert (p["session_id"], p["status"], p["cwd"]) == (sid, "starting", "/proc/cwd")
    assert p["resume_argv"] == ["claude", "--resume", sid]


def test_codex_by_title_prefers_cwd_then_recency(claude_dir, codex_db):
    p = describe_pane(
        [
            proc(
                5,
                ["node", "/home/u/.local/bin/codex", "--dangerously-bypass-approvals-and-sandbox"],
            )
        ],
        "impl | repo",
        "/repo",
        codex_db,
    )
    assert (p["kind"], p["session_id"], p["resolved_by"]) == ("codex", "new", "name")
    assert p["exe"] == "/home/u/.local/bin/codex"
    assert p["resume_argv"] == [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "resume",
        "new",
    ]


def test_codex_falls_back_to_argv_uuid(claude_dir, codex_db, monkeypatch):
    monkeypatch.setattr(agents, "UUIDISH", __import__("re").compile(r"^by-argv-"))
    p = describe_pane(
        [proc(5, ["codex", "resume", "by-argv-0000-0000-0000-000000000000"])],
        "argv",
        "/argv",
        codex_db,
    )
    assert (p["session_id"], p["resolved_by"]) == ("by-argv-0000-0000-0000-000000000000", "argv")


def test_codex_unresolved_opens_picker(claude_dir, codex_db):
    p = describe_pane([proc(5, ["codex"])], "fresh", "/x", codex_db)
    assert p["session_id"] is None
    assert p["resume_argv"] == ["codex", "resume"]
    assert "picker" in p["note"]


def test_codex_app_server_is_not_a_tui(claude_dir, codex_db):
    p = describe_pane([proc(5, ["codex", "app-server"], fg=False)], "", "/x", codex_db)
    assert p["kind"] == "shell"


def test_other_foreground_job_and_plain_shell(claude_dir, codex_db):
    shell = proc(1, ["-zsh"], fg=False)
    daemon = proc(2, ["gitstatusd"], fg=False)
    p = describe_pane([shell, daemon, proc(3, ["ssh", "host"])], "", "/x", codex_db)
    assert (p["kind"], p["command"]) == ("other", "ssh host")
    assert describe_pane([shell, daemon], "", "/x", codex_db)["kind"] == "shell"


def test_self_pane_is_a_shell(claude_dir, codex_db):
    p = describe_pane([proc(3, ["python", "park"])], "", "/x", codex_db, is_self=True)
    assert p["kind"] == "shell"


def test_shell_wrapper_is_not_the_agent(claude_dir, codex_db, monkeypatch):
    monkeypatch.setattr(agents, "UUIDISH", __import__("re").compile(r"^by-argv-"))
    tid = "by-argv-0000-0000-0000-000000000000"
    wrapper = proc(4, ["zsh", "-c", f"codex resume {tid}; exec zsh"], fg=False)
    real = proc(5, ["/opt/vendor/codex", "resume", tid])
    p = describe_pane([wrapper, real], "argv", "/argv", codex_db)
    assert p["session_id"] == tid
    # The same wrapper alone (agent already gone) is just a foreground-less shell.
    assert describe_pane([wrapper], "", "/x", codex_db)["kind"] == "shell"


def test_exe_index():
    assert agents.exe_index(["claude", "-r"], "claude") == 0
    assert agents.exe_index(["node", "/x/bin/codex"], "codex") == 1
    assert agents.exe_index(["sh", "-c", "codex"], "codex") is None
    assert agents.exe_index(["python", "codex"], "codex") is None


def test_resolve_exe_prefers_the_command_on_path(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    launcher = bindir / "codex"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    p = proc(1, ["/vendor/codex"], env={"PATH": str(bindir)})
    assert agents.resolve_exe("codex", "/vendor/codex", p) == str(launcher)
    q = proc(1, ["/vendor/codex"], env={"PATH": str(tmp_path / "none")})
    assert agents.resolve_exe("codex", "/vendor/codex", q) == "/vendor/codex"
