"""Grok Build runs Claude Code's settings hooks, with an envelope of its own.

The payloads under fixtures/hooks/grok were recorded from grok 1.0.52 running
the hooks in ~/.claude/settings.json (its Claude Code compatibility, on by
default).  Read as Claude Code's, Grok's Stop failed to parse, and the fault
blocked every stop in every repository.
"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import enrollment, hookadapter
from theustadlib.verifier import VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "grok"
CLAUDE_FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "claude"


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


def _payload(name, repo, **updates):
    value = json.loads((FIXTURES / name).read_text())
    value.update({"cwd": str(repo), "workspaceRoot": str(repo), **updates})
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


def test_recorded_grok_payloads_parse(tmp_path):
    repo = _seed_repo(tmp_path)

    start = hookadapter.parse_grok(_payload("session_start.json", repo))
    stop = hookadapter.parse_grok(_payload("stop.json", repo))

    # One reopened from disk is a resume; "new" is a fresh session or a
    # /clear, which Grok does not tell apart.
    assert (start.event, start.source) == ("session_start", "new")
    assert hookadapter.parse_grok(
        _payload("session_start.json", repo, source="load")
    ).source == "resume"
    assert (stop.event, stop.stop_active) == ("stop", False)
    assert stop.last_assistant_message == "I fixed the parser and all tests pass."
    assert stop.background_tasks == () and stop.session_crons == ()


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


@pytest.mark.parametrize("event", ["SessionStart", "Stop"])
def test_the_claude_hooks_let_grok_through_where_nothing_is_enrolled(
    tmp_path, monkeypatch, capsys, event
):
    # Grok Build runs ~/.claude/settings.json hooks in every repository.
    repo = _seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    name = "session_start.json" if event == "SessionStart" else "stop.json"

    code, out, err = _run_main(monkeypatch, capsys, ["claude", event], _payload(name, repo))

    assert (code, out, err) == (hookadapter.ALLOW, "", "")


def test_the_stop_grok_sends_as_the_session_closes_is_let_through(
    tmp_path, monkeypatch, capsys
):
    # Grok ignores the answer: there is no turn left to continue.  Verifying
    # it would only run the tests again after the turn's own Stop.
    repo = _enroll(tmp_path, monkeypatch)
    ran = []
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: ran.append(1))
    _run_main(monkeypatch, capsys, ["claude", "SessionStart"], _payload("session_start.json", repo))
    (repo / "tests" / "test_guard.py").unlink()

    code, out, err = _run_main(
        monkeypatch, capsys, ["claude", "Stop"], _payload("stop_session_end.json", repo)
    )

    assert (code, out, err) == (hookadapter.ALLOW, "", "")
    assert ran == []


def test_a_grok_session_is_verified_through_the_claude_hooks(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _run_main(monkeypatch, capsys, ["claude", "SessionStart"], _payload("session_start.json", repo))
    guard = repo / "tests" / "test_guard.py"
    guard.unlink()

    code, _, err = _run_main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))

    # Grok blocks a stop on exit 2 with the reason on stderr, as Claude Code does.
    assert code == hookadapter.BLOCK
    assert "TAMPERED" in err
    assert guard.is_file()
    code, _, _ = _run_main(
        monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo, stopHookActive=True)
    )
    assert code == hookadapter.ALLOW
    # The session is Grok's, under its own name.
    binding = enrollment.load_binding("grok", "019a2f61-7c4e-7b20-9d3a-5e8f1c2b4a90")
    assert binding is not None and Path(binding.repo) == repo.resolve()


def test_the_cli_routes_grok_through_the_claude_hooks(tmp_path):
    repo = _seed_repo(tmp_path)
    environment = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "external")}
    enrolled = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), "--no-census"],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert enrolled.returncode == 0, enrolled.stderr

    def hook(event, payload):
        return subprocess.run(
            [sys.executable, "-E", "-s", str(ROOT / "theustad.py"), "hook", "claude", event],
            input=json.dumps(payload), capture_output=True, text=True,
            env=environment, cwd=repo, check=False,
        )

    assert hook("SessionStart", _payload("session_start.json", repo)).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    blocked = hook("Stop", _payload("stop.json", repo))

    assert blocked.returncode == 2
    assert "TAMPERED" in blocked.stderr
    assert (repo / "tests" / "test_guard.py").is_file()


def _start(monkeypatch, capsys, repo, session_id):
    return _run_main(
        monkeypatch, capsys, ["claude", "SessionStart"],
        _payload("session_start.json", repo, sessionId=session_id, session_id=session_id),
    )


def test_a_grok_clear_over_a_changed_tree_takes_no_new_baseline(tmp_path, monkeypatch, capsys):
    # /clear starts a session with a new id and source "new", like a fresh
    # one, while the session before it is still open.  Its baseline would
    # take the tree as that session left it: here, without the deleted test.
    repo = _enroll(tmp_path, monkeypatch)
    _start(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").unlink()  # an interrupted turn: no Stop

    code, out, _ = _start(monkeypatch, capsys, repo, "after-clear")

    assert code == hookadapter.ALLOW
    assert "No new baseline was created" in json.loads(out)["systemMessage"]
    assert enrollment.load_binding("grok", "after-clear") is None
    code, _, err = _run_main(
        monkeypatch, capsys, ["claude", "Stop"],
        _payload("stop.json", repo, sessionId="after-clear", session_id="after-clear"),
    )
    assert code == hookadapter.BLOCK and "no protected-input baseline" in err


def test_a_fresh_grok_start_after_grok_quit_baselines_afresh(tmp_path, monkeypatch, capsys):
    # Grok closes every session with a Stop of its own when it quits.
    repo = _enroll(tmp_path, monkeypatch)
    _start(monkeypatch, capsys, repo, "first")
    (repo / "tests" / "test_guard.py").unlink()
    _run_main(
        monkeypatch, capsys, ["claude", "Stop"],
        _payload("stop_session_end.json", repo, sessionId="first", session_id="first"),
    )

    code, out, _ = _start(monkeypatch, capsys, repo, "next-launch")

    assert code == hookadapter.ALLOW and "No new baseline" not in out
    assert enrollment.load_binding("grok", "next-launch") is not None


def test_a_new_grok_session_beside_an_unchanged_one_baselines(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    _start(monkeypatch, capsys, repo, "first")

    _start(monkeypatch, capsys, repo, "second")

    assert enrollment.load_binding("grok", "second") is not None
