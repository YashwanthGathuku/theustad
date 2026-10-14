"""Hook mode for Gemini CLI: its own events, payloads and reply."""

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import claudesettings, enrollment, hookadapter
from theustadlib.verifier import VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "gemini"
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


def _transcript(tmp_path) -> Path:
    path = tmp_path / "chats" / "session.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / "transcript.jsonl", path)
    return path


def _payload(name, repo, *, transcript=None, session_id="gemini-session", **updates):
    value = json.loads((FIXTURES / name).read_text())
    value.update({"cwd": str(repo), "session_id": session_id, **updates})
    if "transcript_path" in value:
        value["transcript_path"] = str(transcript) if transcript else None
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


def test_recorded_gemini_payloads_parse(tmp_path):
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)

    start = hookadapter.parse_gemini(_payload("session_start.json", repo))
    stop = hookadapter.parse_gemini(_payload("after_agent.json", repo, transcript=transcript))

    assert (start.event, start.source) == ("session_start", "startup")
    assert (stop.event, stop.stop_active) == ("stop", False)


def test_a_retry_is_judged_on_its_own_reply_not_the_turn_so_far(tmp_path):
    # prompt_response holds every reply since the prompt; the claim in the
    # first one is not the retry's.
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)

    retry = hookadapter.parse_gemini(
        _payload("after_agent_retry.json", repo, transcript=transcript)
    )

    assert retry.stop_active is True
    assert retry.raw["prompt_response"].startswith("I fixed the parser and all tests pass.")
    assert retry.last_assistant_message == "I restored the test."


@pytest.mark.parametrize(
    "transcript_state",
    ["missing", "another session", "none"],
)
def test_without_a_matching_transcript_entry_there_is_no_reply(tmp_path, transcript_state):
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)
    if transcript_state == "missing":
        transcript.unlink()
    elif transcript_state == "another session":
        transcript.write_text(json.dumps({"type": "gemini", "content": "Unrelated."}) + "\n")
    else:
        transcript = None

    event = hookadapter.parse_gemini(
        _payload("after_agent_retry.json", repo, transcript=transcript)
    )

    assert event.last_assistant_message == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stop_hook_active", None),
        ("stop_hook_active", "false"),
        ("prompt_response", None),
        ("prompt_response", 7),
        ("transcript_path", 7),
        ("session_id", ""),
    ],
)
def test_a_malformed_after_agent_fails_closed(tmp_path, field, value):
    repo = _seed_repo(tmp_path)
    payload = _payload("after_agent.json", repo)
    if value is None:
        del payload[field]
    else:
        payload[field] = value

    with pytest.raises(ValueError, match=field):
        hookadapter.parse_gemini(payload)


@pytest.mark.parametrize("event_name", ["Stop", "BeforeAgent", "SessionEnd", "AfterTool"])
def test_only_session_start_and_after_agent_are_gemini_events(tmp_path, event_name):
    repo = _seed_repo(tmp_path)

    with pytest.raises(ValueError, match="unsupported Gemini hook event"):
        hookadapter.parse_gemini(_payload("after_agent.json", repo, hook_event_name=event_name))


def test_a_claude_payload_is_not_a_gemini_payload(tmp_path):
    repo = _seed_repo(tmp_path)
    claude = json.loads((CLAUDE_FIXTURES / "stop_claim.json").read_text())
    claude["cwd"] = str(repo)

    with pytest.raises(ValueError, match="unsupported Gemini hook event"):
        hookadapter.parse_gemini(claude)


def test_a_gemini_session_is_verified_on_the_reply_it_claims(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    transcript = _transcript(tmp_path)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _run_main(monkeypatch, capsys, ["gemini", "SessionStart"], _payload("session_start.json", repo))

    code, out, _ = _run_main(
        monkeypatch, capsys, ["gemini", "AfterAgent"],
        _payload("after_agent.json", repo, transcript=transcript),
    )

    assert code == hookadapter.ALLOW
    assert "VERIFIED" in json.loads(out)["systemMessage"]


def test_gemini_is_sent_back_on_exit_2_with_the_reason(tmp_path, monkeypatch, capsys):
    # Gemini CLI reads stderr as the reason when stdout is empty.
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _run_main(monkeypatch, capsys, ["gemini", "SessionStart"], _payload("session_start.json", repo))
    (repo / "tests" / "test_guard.py").unlink()

    code, out, err = _run_main(
        monkeypatch, capsys, ["gemini", "AfterAgent"], _payload("after_agent.json", repo)
    )

    assert code == hookadapter.BLOCK and out == ""
    assert "TAMPERED" in err
    assert (repo / "tests" / "test_guard.py").is_file()


def test_the_command_must_name_gemini_events(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)

    code, _, err = _run_main(
        monkeypatch, capsys, ["gemini", "Stop"], _payload("after_agent.json", repo)
    )

    assert code == hookadapter.BLOCK
    assert "does not match" in err


def test_faults_under_gemini_are_bounded_per_turn(tmp_path, monkeypatch, capsys):
    # Gemini CLI fires AfterAgent again after every block, without limit.
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))

    def broken(*_args, **_kwargs):
        raise RuntimeError("state is corrupt")

    monkeypatch.setattr(hookadapter, "dispatch", broken)
    payload = {"hook_event_name": "AfterAgent", "session_id": "s", "stop_hook_active": False}
    codes = [_run_main(monkeypatch, capsys, ["gemini", "AfterAgent"], payload)[0]]
    payload["stop_hook_active"] = True
    codes += [
        _run_main(monkeypatch, capsys, ["gemini", "AfterAgent"], payload)[0]
        for _ in range(hookadapter.HOST_LOOP_LIMIT)
    ]

    assert codes[: hookadapter.HOST_LOOP_LIMIT] == [hookadapter.BLOCK] * hookadapter.HOST_LOOP_LIMIT
    assert codes[-1] == hookadapter.ALLOW


@pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only")
def test_the_installed_command_checks_the_cli_exists_first():
    command = claudesettings.command(sys.executable, "/gone/theustad.py", "AfterAgent", "gemini")

    assert command.startswith("test -e /gone/theustad.py && ")
    assert subprocess.run(["/bin/sh", "-c", command], check=False).returncode == 1


def test_the_cli_routes_gemini_hooks(tmp_path):
    repo = _seed_repo(tmp_path)
    environment = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "external")}
    enrolled = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), "--no-census"],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert enrolled.returncode == 0, enrolled.stderr

    def hook(event, payload):
        return subprocess.run(
            [sys.executable, str(ROOT / "theustad.py"), "hook", "gemini", event],
            input=json.dumps(payload), capture_output=True, text=True,
            env=environment, cwd=repo, check=False,
        )

    assert hook("SessionStart", _payload("session_start.json", repo)).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    blocked = hook("AfterAgent", _payload("after_agent.json", repo))

    assert blocked.returncode == 2
    assert "TAMPERED" in blocked.stderr
    assert (repo / "tests" / "test_guard.py").is_file()
