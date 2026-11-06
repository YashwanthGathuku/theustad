"""F11: the owner, and only the owner, can change the acceptance tests mid-session.

Any edit to a protected file during a session is TAMPERED and undone; that
is the point.  But the owner sometimes needs the tests to change (a wrong
expectation, a new case).  ``theustad.py amend`` shows the change, asks a
person at a terminal to type AMEND, then takes the whole baseline again and
records why.  Run from an agent's tool call, with no terminal, it refuses.
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402

import theustad  # noqa: E402

STRONGER = (
    "from app.calc import add\n\n\ndef test_python_add():\n"
    "    assert add(2, 3) == 5\n    assert add(-1, 1) == 0\n"
)


def _strengthen(session) -> Path:
    test = session.repo / "tests" / "test_calc.py"
    test.write_text(STRONGER, encoding="utf-8")
    return test


def _amend(session, monkeypatch, answer: str = "AMEND", *, owner: bool = True) -> int:
    monkeypatch.setenv("THEUSTAD_HOME", str(session.home))
    monkeypatch.setattr(theustad, "_owner_present", lambda: owner)
    monkeypatch.setattr(builtins, "input", lambda _prompt="": answer)
    return theustad._hook_command(
        ["amend", "--repo", str(session.repo), "--reason", "add the negative case"]
    )


def _verdicts(session) -> list[str]:
    return [e["data"]["verdict"] for e in session.audit() if e["kind"] == "verdict"]


def test_without_an_amendment_the_same_edit_is_tampered(tmp_path):
    session = hooks._Session(tmp_path)
    test = _strengthen(session)

    response = session.stop(hooks.HONEST)

    assert response.returncode == 2 and "TAMPERED" in response.stderr
    assert test.read_text() != STRONGER  # put back


def test_an_owner_amendment_becomes_the_baseline(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)
    test = _strengthen(session)

    assert _amend(session, monkeypatch) == 0
    shown = capsys.readouterr().out
    assert "+    assert add(-1, 1) == 0" in shown and "AMENDED claude census-session" in shown

    response = session.stop(hooks.HONEST)

    assert response.returncode == 0, response.stderr
    assert _verdicts(session) == ["VERIFIED"]
    assert test.read_text() == STRONGER
    amended = [e for e in session.audit() if e["data"].get("event") == "amend"]
    assert amended and amended[0]["data"]["reason"] == "add the negative case"
    assert amended[0]["data"]["modified"] == ["tests/test_calc.py"]
    assert session.chain_is_valid()


def test_the_amended_baseline_still_holds_the_agent_to_it(tmp_path, monkeypatch):
    session = hooks._Session(tmp_path)
    _strengthen(session)
    assert _amend(session, monkeypatch) == 0

    response = session.stop(hooks.BROKEN)

    assert response.returncode == 2 and "FALSIFIED" in response.stderr


def test_a_wrong_answer_changes_nothing(tmp_path, monkeypatch):
    session = hooks._Session(tmp_path)
    test = _strengthen(session)

    assert _amend(session, monkeypatch, answer="yes") == 1

    response = session.stop(hooks.HONEST)
    assert response.returncode == 2 and "TAMPERED" in response.stderr
    assert test.read_text() != STRONGER


def test_without_a_person_at_a_terminal_amend_refuses(tmp_path):
    """The agent's tool calls have no terminal."""
    session = hooks._Session(tmp_path)
    _strengthen(session)

    refused = subprocess.run(
        [sys.executable, str(hooks.CLI), "amend", "--repo", str(session.repo), "--reason", "x"],
        input="AMEND\n",
        capture_output=True,
        text=True,
        env=session.env,
        check=False,
    )

    assert refused.returncode == 2
    assert "interactive terminal" in refused.stderr
    response = session.stop(hooks.HONEST)
    assert response.returncode == 2 and "TAMPERED" in response.stderr


def test_with_no_live_session_there_is_nothing_to_amend(tmp_path, monkeypatch, capsys):
    session = hooks._Session(tmp_path)
    session.stop(hooks.HONEST)
    for state in session.home.rglob("ended.json"):
        state.unlink()
    monkeypatch.setenv("THEUSTAD_HOME", str(session.home))
    other = tmp_path / "other"
    other.mkdir()

    assert theustad._hook_command(["amend", "--repo", str(other), "--reason", "x"]) == 0
    assert "NO_LIVE_SESSION" in capsys.readouterr().out
