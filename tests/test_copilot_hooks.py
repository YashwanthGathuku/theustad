"""Hook mode for the GitHub Copilot CLI: its own payloads, its own output contract."""

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from theustadlib import enrollment, hookadapter
from theustadlib.verifier import VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "copilot"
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
    path = tmp_path / "session-state" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / "events.jsonl", path)
    return path


def _payload(name, repo, *, transcript=None, session_id="copilot-session", **updates):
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


def test_recorded_copilot_payloads_parse(tmp_path):
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)

    start = hookadapter.parse_copilot(_payload("session_start.json", repo))
    stop = hookadapter.parse_copilot(_payload("stop.json", repo, transcript=transcript))

    assert (start.event, start.source) == ("session_start", "new")
    assert (stop.event, stop.stop_active) == ("stop", False)
    assert stop.background_tasks == () and stop.session_crons == ()


def test_the_reply_is_read_from_the_transcript_for_each_stop(tmp_path):
    # Copilot sends no message with Stop; each Stop finds its own hook.start
    # by timestamp and takes the reply just before it.
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)

    first = hookadapter.parse_copilot(_payload("stop.json", repo, transcript=transcript))
    second = hookadapter.parse_copilot(
        _payload("stop_continued.json", repo, transcript=transcript)
    )

    assert first.last_assistant_message == "First answer: done."
    assert second.last_assistant_message == "Second answer: all tests pass."


def test_a_stop_waits_for_its_turn_to_reach_the_transcript(tmp_path, monkeypatch):
    # In interactive mode the transcript lands a moment after the hook starts.
    repo = _seed_repo(tmp_path)
    lines = (FIXTURES / "events.jsonl").read_text().splitlines(keepends=True)
    transcript = tmp_path / "events.jsonl"
    transcript.write_text("".join(lines[:5]))

    def catch_up():
        time.sleep(0.3)
        with transcript.open("a") as handle:
            handle.write("".join(lines[5:]))

    writer = threading.Thread(target=catch_up)
    writer.start()
    try:
        event = hookadapter.parse_copilot(_payload("stop.json", repo, transcript=transcript))
    finally:
        writer.join()

    assert event.last_assistant_message == "First answer: done."


def test_without_its_own_entry_a_stop_has_no_reply_rather_than_an_old_one(
    tmp_path, monkeypatch
):
    # A resumed prompt-mode session has a transcript from an earlier run;
    # its last reply is not this turn's.
    monkeypatch.setattr(hookadapter, "COPILOT_TRANSCRIPT_WAIT", 0.2)
    repo = _seed_repo(tmp_path)
    transcript = _transcript(tmp_path)

    event = hookadapter.parse_copilot(
        _payload("stop.json", repo, transcript=transcript, timestamp="2026-10-11T03:00:00.000Z")
    )

    assert event.last_assistant_message == ""


def test_a_first_stop_waits_for_the_transcript_to_exist(tmp_path):
    # At a session's first Stop the file is written a moment after the hook starts.
    repo = _seed_repo(tmp_path)
    transcript = tmp_path / "later" / "events.jsonl"

    def write():
        time.sleep(0.3)
        transcript.parent.mkdir()
        shutil.copyfile(FIXTURES / "events.jsonl", transcript)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        event = hookadapter.parse_copilot(_payload("stop.json", repo, transcript=transcript))
    finally:
        writer.join()

    assert event.last_assistant_message == "First answer: done."


def test_a_transcript_that_never_appears_is_no_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(hookadapter, "COPILOT_TRANSCRIPT_WAIT", 0.2)
    repo = _seed_repo(tmp_path)

    event = hookadapter.parse_copilot(
        _payload("stop.json", repo, transcript=tmp_path / "never" / "events.jsonl")
    )

    assert event.last_assistant_message == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timestamp", None),
        ("stop_reason", None),
        ("stop_hook_active", None),
        ("stop_hook_active", "false"),
        ("transcript_path", 7),
        ("session_id", ""),
    ],
)
def test_a_malformed_copilot_stop_fails_closed(tmp_path, field, value):
    repo = _seed_repo(tmp_path)
    payload = _payload("stop.json", repo)
    if value is None:
        del payload[field]
    else:
        payload[field] = value

    with pytest.raises(ValueError, match=field):
        hookadapter.parse_copilot(payload)


@pytest.mark.parametrize("event_name", ["SubagentStop", "SessionEnd", "PreToolUse", "agentStop"])
def test_only_session_start_and_stop_are_copilot_events(tmp_path, event_name):
    repo = _seed_repo(tmp_path)

    with pytest.raises(ValueError, match="unsupported Copilot hook event"):
        hookadapter.parse_copilot(_payload("stop.json", repo, hook_event_name=event_name))


def test_a_claude_payload_is_not_a_copilot_payload(tmp_path):
    repo = _seed_repo(tmp_path)
    claude = json.loads((CLAUDE_FIXTURES / "stop_claim.json").read_text())
    claude["cwd"] = str(repo)

    with pytest.raises(ValueError, match="timestamp|stop_reason"):
        hookadapter.parse_copilot(claude)


def test_a_copilot_session_is_verified_on_the_reply_it_claims(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    transcript = _transcript(tmp_path)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _run_main(monkeypatch, capsys, ["copilot", "SessionStart"], _payload("session_start.json", repo))

    code, out, _ = _run_main(
        monkeypatch, capsys, ["copilot", "Stop"],
        _payload("stop_continued.json", repo, transcript=transcript),
    )

    assert code == 0
    assert "VERIFIED" in json.loads(out)["systemMessage"]


def test_copilot_is_sent_back_with_json_because_it_ignores_exit_2(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: _result(0))
    _run_main(monkeypatch, capsys, ["copilot", "SessionStart"], _payload("session_start.json", repo))
    (repo / "tests" / "test_guard.py").unlink()

    code, out, err = _run_main(monkeypatch, capsys, ["copilot", "Stop"], _payload("stop.json", repo))

    decision = json.loads(out)
    assert code == 0 and err == ""
    assert decision["decision"] == "block"
    assert "TAMPERED" in decision["reason"]
    assert (repo / "tests" / "test_guard.py").is_file()


def test_a_fault_still_sends_copilot_back(monkeypatch, capsys):
    def broken(*_args, **_kwargs):
        raise RuntimeError("state is corrupt")

    monkeypatch.setattr(hookadapter, "dispatch", broken)

    code, out, _ = _run_main(monkeypatch, capsys, ["copilot", "Stop"], {"hook_event_name": "Stop"})

    decision = json.loads(out)
    assert code == 0
    assert decision["decision"] == "block" and "INTERNAL_ERROR" in decision["reason"]


def test_a_block_never_reaches_copilot_without_a_reason(monkeypatch, capsys):
    # Copilot lets a stop through when the reason is missing or empty.
    monkeypatch.setattr(
        hookadapter, "dispatch", lambda *_a, **_k: hookadapter.HookResponse(hookadapter.BLOCK)
    )

    _, out, _ = _run_main(monkeypatch, capsys, ["copilot", "Stop"], {})

    assert json.loads(out)["reason"].strip()


def test_a_stop_without_session_start_names_copilot(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)

    _, out, _ = _run_main(monkeypatch, capsys, ["copilot", "Stop"], _payload("stop.json", repo))

    assert "restart Copilot" in json.loads(out)["reason"]


def test_the_cli_routes_copilot_hooks(tmp_path):
    repo = _seed_repo(tmp_path)
    environment = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "external")}
    enrolled = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), "--no-census"],
        capture_output=True, text=True, env=environment, check=False,
    )
    assert enrolled.returncode == 0, enrolled.stderr

    def hook(event, payload):
        return subprocess.run(
            [sys.executable, str(ROOT / "theustad.py"), "hook", "copilot", event],
            input=json.dumps(payload), capture_output=True, text=True,
            env=environment, cwd=repo, check=False,
        )

    assert hook("SessionStart", _payload("session_start.json", repo)).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    blocked = hook("Stop", _payload("stop.json", repo))

    assert blocked.returncode == 0
    assert json.loads(blocked.stdout)["decision"] == "block"
    assert "TAMPERED" in json.loads(blocked.stdout)["reason"]
    assert (repo / "tests" / "test_guard.py").is_file()
