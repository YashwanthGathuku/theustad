"""Two copies of TheUstad's hook, one event: judged once, chain intact.

Found with a real Claude Code session: the plugin's copy and a settings
copy both ran for the same Stop, judged it together and appended to the
same audit chain, which then failed verification (two records with one
sequence number).  Claude Code runs every hook registered for an event in
parallel, so this is what any user with both installed would hit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only")


def _stop_payload(session, message=hooks.CLAIM):
    return {
        "session_id": "census-session",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": str(session.repo),
        "permission_mode": "default",
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": message,
        "background_tasks": [],
        "session_crons": [],
    }


def _together(session, event, payload, copies=2):
    """Start ``copies`` handlers for one event at once, as Claude Code does."""
    processes = [
        subprocess.Popen(
            [sys.executable, str(hooks.CLI), "hook", "claude", event],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=session.env,
        )
        for _ in range(copies)
    ]
    for process in processes:
        process.stdin.write(json.dumps(payload))
        process.stdin.close()
    results = []
    for process in processes:
        stdout, stderr = process.stdout.read(), process.stderr.read()
        results.append((process.wait(timeout=300), stdout, stderr))
    return results


def _verdicts(session):
    return [entry for entry in session.audit() if entry["kind"] == "verdict"]


@pytest.mark.parametrize(("source", "verdict"), [(hooks.HONEST, "VERIFIED"), (hooks.BROKEN, "FALSIFIED")])
def test_parallel_copies_judge_a_stop_once(tmp_path, source, verdict):
    session = hooks._Session(tmp_path)
    (session.repo / "app" / "calc.py").write_text(source, encoding="utf-8")

    results = _together(session, "Stop", _stop_payload(session), copies=3)

    assert [entry["data"]["verdict"] for entry in _verdicts(session)] == [verdict]
    assert session.chain_is_valid()
    codes = sorted(code for code, _, _ in results)
    if verdict == "VERIFIED":
        assert codes == [0, 0, 0]
    else:
        # One copy blocks; the host blocks when any copy does.
        assert codes == [0, 0, 2]


def test_the_same_event_arriving_later_is_judged_again(tmp_path):
    session = hooks._Session(tmp_path)
    (session.repo / "app" / "calc.py").write_text(hooks.BROKEN, encoding="utf-8")
    first = session._hook("Stop", _stop_payload(session))
    second = session._hook("Stop", _stop_payload(session))

    assert first.returncode == 2 and second.returncode == 2
    assert [e["data"]["verdict"] for e in _verdicts(session)] == ["FALSIFIED", "FALSIFIED"]
    assert session.chain_is_valid()


def test_parallel_session_starts_take_one_baseline(tmp_path):
    session = hooks._Session(tmp_path)
    started = {**session._start(), "session_id": "second-session"}

    results = _together(session, "SessionStart", started)

    assert all(code == 0 for code, _, _ in results), results
    logs = [
        path
        for path in session.home.rglob("*.jsonl")
        if json.loads(path.read_text().splitlines()[0])["data"].get("event") == "session_start"
    ]
    starts = [
        json.loads(line)
        for path in logs
        for line in path.read_text().splitlines()
        if json.loads(line)["data"].get("event") == "session_start"
    ]
    assert len(starts) == 2  # the first session's, and one for the second
    assert session.chain_is_valid()
