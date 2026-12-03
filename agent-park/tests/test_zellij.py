import pytest

from agent_park import state, zellij


def test_parse_sessions():
    text = (
        "\x1b[32;1mwork\x1b[m [Created \x1b[35;1m1h\x1b[m ago] (current)\n"
        "old [Created 13days ago] (EXITED - attach to resurrect)\n"
    )
    assert zellij.parse_sessions(text) == {"work": False, "old": True}
    assert zellij.parse_sessions("No active zellij sessions found.\n") == {}


def test_resurrect_argv_agent_uses_absolute_exe_and_returns_to_shell():
    pane = {
        "kind": "claude",
        "exe": "/home/u/.local/bin/claude",
        "resume_argv": ["claude", "--dangerously-skip-permissions", "--resume", "abc"],
    }
    assert zellij.resurrect_argv(pane) == [
        "/bin/sh",
        "-c",
        "/home/u/.local/bin/claude --dangerously-skip-permissions --resume abc; "
        'exec "${SHELL:-/bin/sh}" -l',
    ]


def test_resurrect_argv_other_never_reruns_the_command():
    argv = zellij.resurrect_argv({"kind": "other", "command": "rm -rf build && make"})
    assert argv[:2] == ["/bin/sh", "-c"]
    assert argv[2].startswith("printf '%s\\n' ")
    assert "'[agent-park] this pane was running: rm -rf build && make'" in argv[2]


def test_resurrect_argv_plain_shell_left_to_zellij():
    assert zellij.resurrect_argv({"kind": "shell"}) is None
    assert zellij.resurrect_argv({"kind": "shell", "note": "pane that ran park"}) == [
        "/bin/sh",
        "-c",
        'exec "${SHELL:-/bin/sh}" -l',
    ]


def test_fallback_layout_runs_commands(tmp_path):
    kdl = 'pane command="sh" {\n    args "-c" "x"\n    start_suspended true\n}\n'
    out = zellij.fallback_layout({"name": "s", "layout_kdl": kdl}, tmp_path / "snap.json")
    assert "start_suspended" not in out.read_text()
    assert out.name == "snap-s.kdl"


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "PENDING", tmp_path / "pending")
    monkeypatch.setattr(state, "RESTORED", tmp_path / "restored")
    return tmp_path


def test_state_roundtrip_filters_by_backend(state_dir):
    a = state.write_snapshot(state.new_snapshot("zellij", sessions=[]))
    legacy = state.PENDING / "legacy.json"
    legacy.write_text('{"version": 1, "windows": []}')
    assert state.pending("zellij") == [a]
    assert state.pending("iterm") == [legacy]
    assert state.select("zellij", ["1"]) == [a]
    with pytest.raises(LookupError):
        state.select("zellij", ["2"])
    state.mark_restored(a)
    assert state.pending("zellij") == []
    assert (state.RESTORED / a.name).exists()
