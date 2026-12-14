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

    code, _, err = _prompt(monkeypatch, capsys, repo, "after-clear")

    # Blocking the prompt shows the user why, and keeps the agent idle.
    assert code == hookadapter.BLOCK
    assert "first" in err and "has not been closed" in err
    assert "no new baseline was created" in err
    assert enrollment.load_binding("grok", "after-clear") is None
    code, _, err = _stop(monkeypatch, capsys, repo, "after-clear")
    assert code == hookadapter.BLOCK and "no protected-input baseline" in err


def _close_with_stop(monkeypatch, capsys, repo, session_id):
    # The Stop Grok sends as it closes a session: on quitting, and on
    # SIGINT, SIGTERM or SIGHUP.
    return _run_main(
        monkeypatch, capsys, ["grok", "Stop"],
        _payload("stop_session_end.json", repo, session_id),
    )


def _verified_turn(monkeypatch, capsys, repo, session_id):
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _prompt(monkeypatch, capsys, repo, session_id)
    code, out, _ = _stop(
        monkeypatch, capsys, repo, session_id,
        lastAssistantMessage="TASK_STATUS: COMPLETE",
    )
    assert code == hookadapter.ALLOW, out


def test_a_grok_session_interrupted_after_editing_a_protected_test_holds_the_next_one_back(
    tmp_path, monkeypatch, capsys
):
    # Ctrl-C right after tampering: Grok still sends its closing Stop, but
    # the turn never reached a clean verdict.  Baselining now would freeze
    # the tampered tree.
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    pass\n")
    assert _close_with_stop(monkeypatch, capsys, repo, "first")[0] == hookadapter.ALLOW

    code, _, err = _prompt(monkeypatch, capsys, repo, "next")

    assert code == hookadapter.BLOCK
    assert "first" in err and "clean TheUstad verdict" in err
    assert "no new baseline was created" in err
    assert "close-sessions --repo" in err
    assert enrollment.load_binding("grok", "next") is None

    environment = {**os.environ}
    status = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "status", "--repo", str(repo)],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert "GROK_SESSIONS open first" in status.stdout
    asked = _close_sessions(environment, repo)
    assert asked.returncode == 2
    assert "OPEN grok first" in asked.stdout and "tests/test_guard.py" in asked.stdout
    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.BLOCK

    closed = _close_sessions(environment, repo, "--yes")
    assert closed.returncode == 0 and "CLOSED grok first" in closed.stdout
    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.ALLOW
    assert enrollment.load_binding("grok", "next") is not None


def test_a_grok_session_closed_after_a_verified_turn_lets_a_clear_baseline(
    tmp_path, monkeypatch, capsys
):
    # VERIFIED, then /clear: Grok closes the old session with its Stop and
    # the tree is the one the verifier passed.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")
    _close_with_stop(monkeypatch, capsys, repo, "first")

    assert _prompt(monkeypatch, capsys, repo, "after-clear")[0] == hookadapter.ALLOW
    assert enrollment.load_binding("grok", "after-clear") is not None


def test_a_verified_grok_session_not_yet_closed_still_holds_the_next_one_back(
    tmp_path, monkeypatch, capsys
):
    # A clean verdict without the closing Stop: the session may still run.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")

    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.BLOCK
    assert enrollment.load_binding("grok", "next") is None


def test_a_prompt_after_a_clean_verdict_withdraws_it(tmp_path, monkeypatch, capsys):
    # The next turn may edit the tree; if it is then interrupted, the earlier
    # verdict must not vouch for what it left.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")
    _prompt(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").unlink()
    _close_with_stop(monkeypatch, capsys, repo, "first")

    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.BLOCK
    assert enrollment.load_binding("grok", "next") is None


def test_a_post_verdict_edit_without_a_new_prompt_holds_the_next_baseline(
    tmp_path, monkeypatch, capsys
):
    # Codex P1 on PR #4: after TheUstad returns VERIFIED, another Grok Stop
    # hook can BLOCK and continue the turn with no UserPromptSubmit.  The
    # agent then edits the tree; settlement is only cleared on a new prompt,
    # so a closing Stop must not let frees_baseline trust the stale marker.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")
    # No new prompt: the edit is what a continued turn would leave behind.
    (repo / "tests" / "test_guard.py").write_text(
        "def test_guard():\n    pass\n"
    )
    assert _close_with_stop(monkeypatch, capsys, repo, "first")[0] == hookadapter.ALLOW

    code, _, err = _prompt(monkeypatch, capsys, repo, "next")

    assert code == hookadapter.BLOCK
    assert "first" in err and "clean TheUstad verdict" in err
    assert "no new baseline was created" in err
    assert enrollment.load_binding("grok", "next") is None


def test_a_post_verdict_edit_that_a_later_stop_re_verifies_frees_the_baseline(
    tmp_path, monkeypatch, capsys
):
    # After a continued turn edits the tree, a later TheUstad Stop that
    # verifies again must refresh the settlement fingerprint so a clean
    # close can free the next baseline.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")
    (repo / "app.py").write_text("VALUE = 1\n")
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    code, out, _ = _stop(
        monkeypatch, capsys, repo, "first",
        lastAssistantMessage="TASK_STATUS: COMPLETE",
    )
    assert code == hookadapter.ALLOW, out
    _close_with_stop(monkeypatch, capsys, repo, "first")

    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.ALLOW
    assert enrollment.load_binding("grok", "next") is not None


def test_a_grok_session_closed_on_a_terminal_verdict_lets_a_new_one_baseline(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "first")
    state_dir = Path(enrollment.load_binding("grok", "first").state_dir)
    enrollment.mark_terminal(state_dir, "RETRY_EXHAUSTED")
    _close_with_stop(monkeypatch, capsys, repo, "first")

    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.ALLOW


def _close_sessions(environment, repo, *flags):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "close-sessions", "--repo", str(repo), *flags],
        capture_output=True, text=True, env=environment, check=False,
    )


def test_a_grok_session_grok_never_closed_holds_the_next_one_back_until_the_operator_closes_it(
    tmp_path, monkeypatch, capsys
):
    # A Grok killed with SIGKILL sends no closing Stop, and cannot be told
    # from one still running: a prompt-mode session is never on Grok's list
    # of open sessions, and a killed one stays on it.  Only the operator can
    # say it is gone.
    repo = _enroll(tmp_path, monkeypatch)
    _prompt(monkeypatch, capsys, repo, "killed")
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    pass\n")

    code, _, err = _prompt(monkeypatch, capsys, repo, "next")
    assert code == hookadapter.BLOCK
    assert "close-sessions --repo" in err

    environment = {**os.environ}
    status = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "status", "--repo", str(repo)],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert "GROK_SESSIONS open killed" in status.stdout
    asked = _close_sessions(environment, repo)
    assert asked.returncode == 2
    assert "OPEN grok killed" in asked.stdout and "tests/test_guard.py" in asked.stdout
    assert "--yes" in asked.stderr
    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.BLOCK

    closed = _close_sessions(environment, repo, "--yes")
    assert closed.returncode == 0 and "CLOSED grok killed" in closed.stdout
    assert _prompt(monkeypatch, capsys, repo, "next")[0] == hookadapter.ALLOW


def test_close_sessions_closes_only_grok_sessions_of_that_repository(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    other = tmp_path / "other"
    (other / "tests").mkdir(parents=True)
    (other / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    enrollment.save_policy(
        enrollment.Policy(repo=str(other), verifier_argv=tuple(default_argv()), census=False)
    )
    _prompt(monkeypatch, capsys, repo, "here")
    _prompt(monkeypatch, capsys, other, "there")

    assert _close_sessions({**os.environ}, repo, "--yes").returncode == 0

    assert [b.session_id for b in enrollment.live_sessions("grok", repo)] == []
    assert [b.session_id for b in enrollment.live_sessions("grok", other)] == ["there"]
    nothing = _close_sessions({**os.environ}, repo, "--yes")
    assert nothing.returncode == 1 and "NO_OPEN_SESSIONS" in nothing.stdout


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


def test_grok_1_0_70_session_end_is_not_a_hook_theustad_reads(tmp_path):
    # Recorded from grok 1.0.70, which sends SessionEnd for every open
    # session as it quits, a /clear's earlier one included, and never at
    # the /clear itself.  TheUstad installs no SessionEnd handler: the
    # closing Stop that follows it is what marks a session closed.
    repo = _seed_repo(tmp_path)

    with pytest.raises(ValueError, match="unsupported Grok hook event"):
        hookadapter.parse_grok(_payload("session_end.json", repo))
    assert "SessionEnd" not in groksettings.HOOK_EVENTS


def test_a_grok_clear_after_a_verified_turn_and_a_tamper_takes_no_baseline(
    tmp_path, monkeypatch, capsys
):
    # grok 1.0.70: the turn before the /clear reached VERIFIED, then a
    # protected test was weakened before the /clear's first prompt.  The
    # earlier session is still open, so the new id is held, not baselined
    # over the weakened tree.
    repo = _enroll(tmp_path, monkeypatch)
    _verified_turn(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    pass\n")

    code, _, err = _prompt(monkeypatch, capsys, repo, "after-clear")

    assert code == hookadapter.BLOCK
    assert "no new baseline was created" in err
    assert enrollment.load_binding("grok", "after-clear") is None
