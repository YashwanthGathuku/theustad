"""Hook mode for Grok Build: its own envelope, and when its baseline is taken.

The payloads under fixtures/hooks/grok were recorded from grok 1.0.52.  Grok
runs TheUstad's own hooks from ~/.grok/hooks, and also the hooks in
~/.claude/settings.json (its Claude Code compatibility, on by default).

Grok does not wait for SessionStart hooks, so a baseline taken there races
the agent; it does wait for UserPromptSubmit.  TheUstad's Grok hooks take the
baseline at the prompt, and its Claude Code hooks never take one for Grok.
"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import claudesettings, enrollment, groksettings, hookadapter
from theustadlib.verifier import VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "grok"
CLAUDE_FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "claude"
SESSION = "019a2f61-7c4e-7b20-9d3a-5e8f1c2b4a90"


def _seed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    return repo


def _enroll(tmp_path, monkeypatch) -> Path:
    repo = _seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(repo=str(repo), verifier_argv=tuple(default_argv()), census=False)
    )
    return repo


def _payload(name, repo, session_id=SESSION, **updates):
    value = json.loads((FIXTURES / name).read_text())
    value.update({
        "cwd": str(repo), "workspaceRoot": str(repo),
        "sessionId": session_id, "session_id": session_id, **updates,
    })
    return value


def _result(exit_code):
    output = "1 passed\n" if exit_code == 0 else "1 failed\n"
    return VerificationResult(
        argv=(sys.executable, "-c", "pass"),
        exit_code=exit_code,
        output=output,
        tail=(output.strip(),),
        timed_out=False,
        warning=None,
    )


def _run_main(monkeypatch, capsys, argv, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = hookadapter.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _prompt(monkeypatch, capsys, repo, session_id=SESSION):
    return _run_main(
        monkeypatch, capsys, ["grok", "UserPromptSubmit"],
        _payload("user_prompt_submit.json", repo, session_id),
    )


def _stop(monkeypatch, capsys, repo, session_id=SESSION, vendor="grok", **updates):
    return _run_main(
        monkeypatch, capsys, [vendor, "Stop"], _payload("stop.json", repo, session_id, **updates)
    )


def _install_grok_hooks():
    settings = claudesettings.with_hooks({}, sys.executable, str(ROOT / "theustad.py"), vendor="grok")
    claudesettings.write_settings(groksettings.hooks_path(), settings)


def test_recorded_grok_payloads_parse(tmp_path):
    repo = _seed_repo(tmp_path)

    prompt = hookadapter.parse_grok(_payload("user_prompt_submit.json", repo))
    stop = hookadapter.parse_grok(_payload("stop.json", repo))

    # A prompt carries no source, and Grok gives a fresh session, a /clear
    # and a /new the same one.
    assert (prompt.event, prompt.source) == ("session_start", "new")
    assert (stop.event, stop.stop_active) == ("stop", False)
    assert stop.last_assistant_message == "I fixed the parser and all tests pass."
    assert stop.background_tasks == () and stop.session_crons == ()


def test_grok_session_start_takes_no_baseline(tmp_path):
    # Grok does not wait for it: the agent can act before it starts.
    repo = _seed_repo(tmp_path)

    with pytest.raises(ValueError, match="unsupported Grok hook event"):
        hookadapter.parse_grok(_payload("session_start.json", repo))


def test_grok_is_told_apart_from_claude_code():
    assert hookadapter.is_grok_payload(json.loads((FIXTURES / "stop.json").read_text()))
    assert not hookadapter.is_grok_payload(
        json.loads((CLAUDE_FIXTURES / "stop_claim.json").read_text())
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stopHookActive", None),
        ("stopHookActive", "false"),
        ("lastAssistantMessage", 7),
        ("backgroundTasks", "none"),
        ("sessionId", ""),
    ],
)
def test_a_malformed_grok_stop_fails_closed(tmp_path, field, value):
    repo = _seed_repo(tmp_path)
    payload = _payload("stop.json", repo)
    if value is None:
        del payload[field]
    else:
        payload[field] = value

    with pytest.raises(ValueError, match=field):
        hookadapter.parse_grok(payload)


def test_a_grok_session_is_verified_from_a_baseline_taken_at_the_prompt(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    assert _prompt(monkeypatch, capsys, repo)[0] == hookadapter.ALLOW
    guard = repo / "tests" / "test_guard.py"
    guard.unlink()

    code, _, err = _stop(monkeypatch, capsys, repo)

    # Grok blocks a stop on exit 2 with the reason on stderr.
    assert code == hookadapter.BLOCK and "TAMPERED" in err
    assert guard.is_file()
    assert _stop(monkeypatch, capsys, repo, stopHookActive=True)[0] == hookadapter.ALLOW
    binding = enrollment.load_binding("grok", SESSION)
    assert binding is not None and Path(binding.repo) == repo.resolve()


def test_a_later_prompt_keeps_the_first_baseline(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo)
    (repo / "tests" / "test_guard.py").unlink()

    assert _prompt(monkeypatch, capsys, repo) == (hookadapter.ALLOW, "", "")
    code, _, err = _stop(monkeypatch, capsys, repo)
    assert code == hookadapter.BLOCK and "TAMPERED" in err


@pytest.mark.parametrize("event", ["SessionStart", "Stop"])
def test_the_claude_hooks_let_grok_through_where_nothing_is_enrolled(
    tmp_path, monkeypatch, capsys, event
):
    # Grok Build runs ~/.claude/settings.json hooks in every repository.
    # Read as Claude Code's, its Stop failed to parse and the fault blocked.
    repo = _seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    name = "session_start.json" if event == "SessionStart" else "stop.json"

    code, out, err = _run_main(monkeypatch, capsys, ["claude", event], _payload(name, repo))

    assert (code, out, err) == (hookadapter.ALLOW, "", "")


def test_the_claude_hooks_never_baseline_a_grok_session(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)

    code, _, _ = _run_main(
        monkeypatch, capsys, ["claude", "SessionStart"], _payload("session_start.json", repo)
    )

    assert code == hookadapter.ALLOW
    assert enrollment.load_binding("grok", SESSION) is None
    assert enrollment.load_binding("claude", SESSION) is None


def test_the_claude_hooks_send_an_enrolled_grok_session_to_the_grok_hooks(
    tmp_path, monkeypatch, capsys
):
    # Without TheUstad's own Grok hooks nothing can verify the session, so
    # the stop is held rather than let through unverified.
    repo = _enroll(tmp_path, monkeypatch)

    code, _, err = _stop(monkeypatch, capsys, repo, vendor="claude")

    assert code == hookadapter.BLOCK
    assert "install-hooks --agent grok" in err


def test_the_claude_hooks_stand_down_for_the_grok_hooks(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    _install_grok_hooks()

    assert _stop(monkeypatch, capsys, repo, vendor="claude") == (hookadapter.ALLOW, "", "")


def test_the_claude_hooks_do_not_stand_down_for_grok_hooks_that_cut_the_verifier_short(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    _install_grok_hooks()
    settings = claudesettings.read_settings(groksettings.hooks_path())
    for handlers in claudesettings.installed_handlers(settings, "grok").values():
        del handlers[0]["timeout"]  # Grok then gives a prompt hook 30 s
    claudesettings.write_settings(groksettings.hooks_path(), settings)

    assert _stop(monkeypatch, capsys, repo, vendor="claude")[0] == hookadapter.BLOCK


@pytest.mark.parametrize("vendor", ["grok", "claude"])
def test_the_stop_grok_sends_as_the_session_closes_is_let_through(
    tmp_path, monkeypatch, capsys, vendor
):
    # Grok ignores the answer: there is no turn left to continue.
    repo = _enroll(tmp_path, monkeypatch)
    ran = []
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: ran.append(1))
    _prompt(monkeypatch, capsys, repo)
    (repo / "tests" / "test_guard.py").unlink()

    code, out, err = _run_main(
        monkeypatch, capsys, [vendor, "Stop"], _payload("stop_session_end.json", repo)
    )

    assert (code, out, err) == (hookadapter.ALLOW, "", "")
    assert ran == []


def _start_time(pid):
    """The start time Grok records for a process, where Linux gives one."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return 0
    return int(stat[stat.rfind(")") + 2 :].split()[19])


def _grok_lists(*sessions, pid=None):
    """Write Grok's list of open sessions, as grok 1.0.52 keeps it."""
    pid = os.getpid() if pid is None else pid
    entries = [
        {"session_id": session_id, "pid": pid, "pid_start": _start_time(pid),
         "cwd": "/somewhere", "opened_at": "2026-10-13T13:46:55.752497808Z"}
        for session_id in sessions
    ]
    groksettings.open_sessions_path().write_text(json.dumps(entries, indent=2))


def _dead_pid():
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


@pytest.mark.parametrize("change", ["nothing", "application code", "a protected test"])
def test_a_grok_clear_takes_no_new_baseline_while_the_session_before_it_is_open(
    tmp_path, monkeypatch, capsys, change
):
    # /clear starts a session with a new id, like a fresh one, and the
    # session before it stays open.  A baseline now would take the tree as
    # that session left it.  Changed code can already keep a protected test
    # from running, so an unchanged protected tree is no reason to take one.
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    if change == "application code":
        (repo / "parser.py").write_text("SKIP_GUARD = True\n")
    elif change == "a protected test":
        (repo / "tests" / "test_guard.py").unlink()  # an interrupted turn: no Stop
    _grok_lists("first", "after-clear")

    code, _, err = _prompt(monkeypatch, capsys, repo, "after-clear")

    # Blocking the prompt shows the user why, and keeps the agent idle.
    assert code == hookadapter.BLOCK
    assert "is still open" in err and "No new baseline was created" in err
    assert enrollment.load_binding("grok", "after-clear") is None
    code, _, err = _stop(monkeypatch, capsys, repo, "after-clear")
    assert code == hookadapter.BLOCK and "no protected-input baseline" in err


def test_a_fresh_grok_start_after_grok_quit_baselines_afresh(tmp_path, monkeypatch, capsys):
    # Grok closes every session with a Stop of its own when it quits, and
    # empties its list; the Stop alone is enough.
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").unlink()
    _run_main(
        monkeypatch, capsys, ["grok", "Stop"],
        _payload("stop_session_end.json", repo, "first"),
    )
    _grok_lists("first")

    assert _prompt(monkeypatch, capsys, repo, "next-launch")[0] == hookadapter.ALLOW
    assert enrollment.load_binding("grok", "next-launch") is not None


POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only")


@pytest.mark.parametrize(
    "listed", [pytest.param("killed", marks=POSIX_ONLY), "closed", "never listed", "no list"]
)
def test_a_session_grok_does_not_hold_open_lets_a_new_one_baseline(
    tmp_path, monkeypatch, capsys, listed
):
    # A Grok that was killed sent no closing Stop, but its process is gone;
    # a closed tab leaves the list; a prompt-mode session is never on it.
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    if listed == "killed":
        _grok_lists("first", pid=_dead_pid())
    elif listed == "closed":
        _grok_lists("next")
    elif listed == "never listed":
        _grok_lists()

    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.ALLOW
    assert enrollment.load_binding("grok", "next") is not None


@pytest.mark.parametrize("content", ["{not json", "{}", '[{"session_id": 7, "pid": 1}]'])
def test_a_grok_session_list_that_cannot_be_read_holds_a_new_session_back(
    tmp_path, monkeypatch, capsys, content
):
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    groksettings.open_sessions_path().write_text(content)

    code, _, err = _prompt(monkeypatch, capsys, repo, "next")

    assert code == hookadapter.BLOCK
    assert "cannot read Grok Build's list of open sessions" in err
    assert enrollment.load_binding("grok", "next") is None


def test_a_first_grok_session_is_not_held_back_by_an_unreadable_list(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    groksettings.open_sessions_path().write_text("{not json")

    assert _prompt(monkeypatch, capsys, repo, "first")[0] == hookadapter.ALLOW


@POSIX_ONLY
def test_a_listed_session_counts_only_while_its_own_process_runs():
    _grok_lists("mine")
    assert groksettings.open_sessions() == {"mine"}
    _grok_lists("gone", pid=_dead_pid())
    assert groksettings.open_sessions() == frozenset()
    if Path("/proc/self/stat").exists():
        # The same pid, started at another time: a reused pid.
        entries = [{"session_id": "reused", "pid": os.getpid(), "pid_start": _start_time(os.getpid()) + 1}]
        groksettings.open_sessions_path().write_text(json.dumps(entries))
        assert groksettings.open_sessions() == frozenset()


def test_the_cli_routes_grok_hooks(tmp_path):
    repo = _seed_repo(tmp_path)
    environment = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "external")}
    enrolled = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), "--no-census"],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert enrolled.returncode == 0, enrolled.stderr

    def hook(event, payload):
        return subprocess.run(
            [sys.executable, "-E", "-s", str(ROOT / "theustad.py"), "hook", "grok", event],
            input=json.dumps(payload), capture_output=True, text=True,
            env=environment, cwd=repo, check=False,
        )

    assert hook("UserPromptSubmit", _payload("user_prompt_submit.json", repo)).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    blocked = hook("Stop", _payload("stop.json", repo))

    assert blocked.returncode == 2
    assert "TAMPERED" in blocked.stderr
    assert (repo / "tests" / "test_guard.py").is_file()
