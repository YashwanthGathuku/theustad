"""F10: record what each host really sends, and keep the adapters held to it.

``theustad.py capture`` is a hook that only records: installed beside
TheUstad's own, it writes the payload, redacted, and exits 0 with no output.
A redacted capture keeps every key and type, so it parses exactly as the
original does and can be committed as a fixture.  Any capture committed under
``tests/fixtures/hooks/<vendor>/captured/`` is replayed through its adapter.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import capture, hookadapter

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "theustad.py"
FIXTURES = ROOT / "tests" / "fixtures" / "hooks"
# vendor -> (fixture file, the event it is, as the hook command names it)
SAMPLES = {
    "claude": [("session_start.json", "SessionStart"), ("stop_claim.json", "Stop")],
    "codex": [("session_start.json", "SessionStart"), ("stop_claim.json", "Stop")],
    "copilot": [("session_start.json", "SessionStart"), ("stop.json", "Stop")],
    "gemini": [("session_start.json", "SessionStart"), ("after_agent.json", "AfterAgent")],
}


def _capture(tmp_path: Path, vendor: str, event: str, payload, *extra: str):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "THEUSTAD_HOME": str(tmp_path / "state"), "HOME": str(home)}
    return subprocess.run(
        [sys.executable, str(CLI), "capture", vendor, event, *extra],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _written(tmp_path: Path, vendor: str) -> dict:
    (path,) = list((tmp_path / "state" / "captures" / vendor).glob("*.json"))
    return json.loads(path.read_text())


def _shape(value):
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    return type(value).__name__


def test_a_capture_is_redacted_and_lets_the_host_carry_on(tmp_path):
    home = tmp_path / "home"
    payload = {
        "session_id": "4d1f-secret-session",
        "cwd": str(home / "projects" / "app"),
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": "Here is the API key I found: ...",
        "permission_mode": "default",
        "background_tasks": [],
    }

    done = _capture(tmp_path, "claude", "Stop", payload)

    assert done.returncode == 0 and done.stdout == ""
    written = _written(tmp_path, "claude")
    assert written["redacted"] is True and written["event"] == "Stop"
    kept = written["payload"]
    assert _shape(kept) == _shape(payload)
    assert kept["session_id"] == capture.REDACTED_ID
    assert kept["last_assistant_message"] == "<redacted 32 chars>"
    assert kept["cwd"] == os.path.join("~", "projects", "app")
    assert kept["permission_mode"] == "default"


def test_a_session_id_inside_a_path_is_masked_too(tmp_path):
    payload = {
        "session_id": "4d1f-secret-session",
        "hook_event_name": "Stop",
        "transcript_path": "/var/sessions/4d1f-secret-session.jsonl",
    }

    assert _capture(tmp_path, "claude", "Stop", payload).returncode == 0

    kept = _written(tmp_path, "claude")["payload"]
    assert kept["transcript_path"] == f"/var/sessions/{capture.REDACTED_ID}.jsonl"


def test_raw_keeps_everything(tmp_path):
    payload = {"session_id": "s", "hook_event_name": "Stop", "last_assistant_message": "hi"}

    assert _capture(tmp_path, "claude", "Stop", payload, "--raw").returncode == 0

    assert _written(tmp_path, "claude")["payload"] == payload


def test_a_payload_that_is_not_json_is_still_let_through(tmp_path):
    done = _capture(tmp_path, "codex", "Stop", "not json at all")

    assert done.returncode == 0 and done.stdout == ""
    assert _written(tmp_path, "codex")["payload"] == "<redacted unparsed>"


@pytest.mark.parametrize(
    ("vendor", "name", "event"),
    [(vendor, name, event) for vendor, items in SAMPLES.items() for name, event in items],
)
def test_a_redacted_capture_parses_as_the_original_does(tmp_path, vendor, name, event):
    original = json.loads((FIXTURES / vendor / name).read_text())
    original["cwd"] = str(tmp_path)

    assert _capture(tmp_path, vendor, event, original).returncode == 0
    replayed = _written(tmp_path, vendor)["payload"]
    replayed["cwd"] = str(tmp_path)

    parse = hookadapter.ADAPTERS[vendor]
    before, after = parse(original), parse(replayed)
    assert after.event == before.event
    assert after.session_id == capture.REDACTED_ID
    assert after.cwd == before.cwd
    assert after.stop_active == before.stop_active


CAPTURED = sorted(FIXTURES.glob("*/captured/*.json"))


@pytest.mark.skipif(not CAPTURED, reason="no live captures committed yet")
@pytest.mark.parametrize("path", CAPTURED, ids=lambda path: f"{path.parent.parent.name}/{path.name}")
def test_committed_captures_parse(tmp_path, path):
    entry = json.loads(path.read_text())
    payload = dict(entry["payload"])
    payload["cwd"] = str(tmp_path)

    parsed = hookadapter.ADAPTERS[entry["vendor"]](payload)

    assert parsed.session_id
