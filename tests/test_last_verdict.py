"""F4: the end of a hook session is never silent.

At the block ceiling hook mode lets the stop through as RETRY_EXHAUSTED, and
after a run of hook faults on a host that re-fires Stop without limit it does
the same.  Both must reach the user, not only a verbose transcript, and both
must be findable afterwards from outside the repository with ``status``.  A
strict policy never releases at all.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hookadapter as claude  # noqa: E402

from theustadlib import enrollment, hookadapter  # noqa: E402
from theustadlib.verifier import default_argv  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _enroll(tmp_path, monkeypatch, *, max_blocks=1, strict=False) -> Path:
    repo = claude._seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(
            repo=str(repo),
            verifier_argv=tuple(default_argv()),
            max_blocks=max_blocks,
            strict=strict,
        )
    )
    return repo


def _red(monkeypatch):
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: claude._result(1))


def _green(monkeypatch):
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: claude._result(0))


def test_every_stop_decision_is_recorded_outside_the_repo(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch, max_blocks=3)
    _red(monkeypatch)
    claude._start(repo)

    claude._stop(repo)
    blocked = enrollment.load_last_verdict(repo)
    _green(monkeypatch)
    claude._stop(repo, stop_hook_active=True)
    verified = enrollment.load_last_verdict(repo)

    assert blocked["verdict"] == "FALSIFIED" and blocked["stop_allowed"] is False
    assert verified["verdict"] == "VERIFIED" and verified["stop_allowed"] is True
    assert verified["session_id"] == "session-1" and verified["vendor"] == "claude"
    path = enrollment.repository_state_dir(repo) / enrollment.LAST_VERDICT_FILE
    assert path.is_file() and not path.resolve().is_relative_to(repo.resolve())
    # The summary points at the audit record it came from.
    records = claude._audit_records(repo)
    assert records[verified["seq"]]["data"]["verdict"] == "VERIFIED"


def test_the_ceiling_release_is_recorded_and_shown_to_the_user(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch, max_blocks=1)
    _red(monkeypatch)
    claude._start(repo)
    claude._stop(repo)

    response = claude._stop(repo, stop_hook_active=True)

    assert response.exit_code == hookadapter.ALLOW
    assert "RETRY_EXHAUSTED" in response.stdout["systemMessage"]
    last = enrollment.load_last_verdict(repo)
    assert last["verdict"] == "RETRY_EXHAUSTED"
    assert last["final"] is True and last["stop_allowed"] is True


def test_a_strict_policy_never_releases(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch, max_blocks=1, strict=True)
    _red(monkeypatch)
    claude._start(repo)
    claude._stop(repo)

    responses = [claude._stop(repo, stop_hook_active=True) for _ in range(4)]

    assert all(item.exit_code == hookadapter.BLOCK for item in responses)
    assert all("FALSIFIED" in item.stderr for item in responses)
    assert all("strict policy" in item.stderr for item in responses)
    records = claude._audit_records(repo)
    assert not [record for record in records if record["kind"] == "final"]
    verdicts = [record["data"]["verdict"] for record in records if record["kind"] == "verdict"]
    assert verdicts == ["FALSIFIED"] * 5
    last = enrollment.load_last_verdict(repo)
    assert last["verdict"] == "FALSIFIED" and last["stop_allowed"] is False
    state = Path(enrollment.load_binding("claude", "session-1").state_dir)
    assert enrollment.terminal_verdict(state) is None


def test_a_strict_session_ends_once_the_verifier_passes(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch, max_blocks=1, strict=True)
    _red(monkeypatch)
    claude._start(repo)
    claude._stop(repo)
    claude._stop(repo, stop_hook_active=True)

    _green(monkeypatch)
    response = claude._stop(repo, stop_hook_active=True)

    assert response.exit_code == hookadapter.ALLOW
    assert "VERIFIED" in response.stdout["systemMessage"]
    assert enrollment.load_last_verdict(repo)["verdict"] == "VERIFIED"


def test_strict_is_part_of_the_stored_policy():
    policy = enrollment.Policy(repo="/tmp/x", verifier_argv=("pytest",), strict=True)

    assert enrollment.Policy.from_dict(policy.to_dict()).strict is True
    with pytest.raises(ValueError):
        enrollment.Policy.from_dict({**policy.to_dict(), "strict": "yes"})
    legacy = policy.to_dict()
    del legacy["strict"]
    assert enrollment.Policy.from_dict(legacy).strict is False


# --- hook faults ---------------------------------------------------------------


def _main(monkeypatch, capsys, argv, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = hookadapter.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _broken(monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("state is corrupt")

    monkeypatch.setattr(hookadapter, "dispatch", fail)


def _fault_run(monkeypatch, capsys, repo):
    payload = {
        "hook_event_name": "AfterAgent",
        "session_id": "g",
        "cwd": str(repo),
        "stop_hook_active": False,
    }
    runs = [_main(monkeypatch, capsys, ["gemini", "AfterAgent"], payload)]
    payload["stop_hook_active"] = True
    runs += [
        _main(monkeypatch, capsys, ["gemini", "AfterAgent"], payload)
        for _ in range(hookadapter.HOST_LOOP_LIMIT)
    ]
    return runs


def test_a_fault_release_reaches_the_user_and_status(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    _broken(monkeypatch)

    runs = _fault_run(monkeypatch, capsys, repo)

    blocked, released = runs[:-1], runs[-1]
    assert all(code == hookadapter.BLOCK for code, _, _ in blocked)
    code, out, err = released
    assert code == hookadapter.ALLOW
    assert "RETRY_EXHAUSTED" in json.loads(out)["systemMessage"]
    assert "UNVERIFIED" in err
    last = enrollment.load_last_verdict(repo)
    assert last["verdict"] == "RETRY_EXHAUSTED" and last["stop_allowed"] is True
    assert "state is corrupt" in last["fault"]


def test_each_fault_before_the_release_is_recorded_as_a_block(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    _broken(monkeypatch)
    payload = {"hook_event_name": "AfterAgent", "session_id": "g", "cwd": str(repo)}

    code, _, _ = _main(monkeypatch, capsys, ["gemini", "AfterAgent"], payload)

    assert code == hookadapter.BLOCK
    last = enrollment.load_last_verdict(repo)
    assert last["verdict"] == "HOOK_FAULT" and last["stop_allowed"] is False


def test_a_strict_policy_never_releases_on_faults(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch, strict=True)
    _broken(monkeypatch)

    runs = _fault_run(monkeypatch, capsys, repo)

    assert all(code == hookadapter.BLOCK for code, _, _ in runs)
    assert enrollment.load_last_verdict(repo)["verdict"] == "HOOK_FAULT"


def test_a_failing_summary_write_does_not_change_the_decision(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch, max_blocks=3)
    _red(monkeypatch)
    claude._start(repo)

    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(enrollment, "save_last_verdict", refuse)
    response = claude._stop(repo)

    assert response.exit_code == hookadapter.BLOCK
    assert "FALSIFIED" in response.stderr


# --- status ----------------------------------------------------------------------


def test_status_shows_the_last_verdict(tmp_path, monkeypatch):
    repo = claude._seed_repo(tmp_path)
    home = tmp_path / "external"
    monkeypatch.setenv("THEUSTAD_HOME", str(home))
    environment = {"THEUSTAD_HOME": str(home), "PATH": "/usr/bin:/bin"}

    def cli(*args):
        return subprocess.run(
            [sys.executable, str(ROOT / "theustad.py"), *args],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )

    assert cli("enroll", "--repo", str(repo), "--no-census", "--strict").returncode == 0
    before = cli("status", "--repo", str(repo))
    assert "STRICT true" in before.stdout
    assert "LAST_VERDICT none" in before.stdout

    enrollment.save_last_verdict(
        repo,
        {
            "verdict": "RETRY_EXHAUSTED",
            "stop_allowed": True,
            "vendor": "codex",
            "session_id": "s-1",
            "round": 5,
            "at": "2026-11-06T00:00:00+00:00",
        },
    )

    after = cli("status", "--repo", str(repo))
    line = next(item for item in after.stdout.splitlines() if item.startswith("LAST_VERDICT"))
    assert "RETRY_EXHAUSTED" in line and "vendor=codex" in line
    assert "stop_allowed=true" in line and "UNVERIFIED" in line
