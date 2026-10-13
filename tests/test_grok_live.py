"""TheUstad's Claude Code hooks under the real Grok Build CLI.

Grok runs the hooks in ~/.claude/settings.json as well as its own.  These run
`grok` against a local stand-in for a chat completions API, so they need the
Grok binary but no account: set THEUSTAD_GROK_BIN to the native binary (the
npm package unpacks it into ~/.grok/bin), or put `grok` on PATH.  Recorded
passing with grok 1.0.52.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MOCK = Path(__file__).parent / "fixtures" / "copilot_mock_chat.py"
GROK = os.environ.get("THEUSTAD_GROK_BIN") or shutil.which("grok")

pytestmark = [
    pytest.mark.skipif(GROK is None, reason="Grok Build CLI not installed"),
    pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only"),
]


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    (home / ".grok").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GROK_HOME": str(home / ".grok"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "THEUSTAD_HOME": str(tmp_path / "external"),
        "TERM": "dumb",
    }
    return tmp_path, home, repo, environment


def _theustad(environment, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), *args],
        capture_output=True, text=True, env=environment, check=False,
    )


def _grok(tmp_path, home, repo, environment, script, *, timeout=180):
    (tmp_path / "script.txt").write_text("\n".join(script) + "\n")
    log = tmp_path / "requests.log"
    port_file = tmp_path / "port"
    server = subprocess.Popen(
        [sys.executable, str(MOCK), str(port_file), str(tmp_path / "script.txt"), str(log)],
        env={**os.environ, "MOCK_ANSWER_HELPERS": "1"},
    )
    try:
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        (home / ".grok" / "config.toml").write_text(
            '[models]\ndefault = "standin"\n\n[model.standin]\nmodel = "standin"\n'
            f'base_url = "http://127.0.0.1:{port_file.read_text()}/v1"\n'
            'api_key = "dummy"\napi_backend = "chat_completions"\ncontext_window = 128000\n'
        )
        completed = subprocess.run(
            [GROK, "-p", "Fix the parser.", "--always-approve"],
            cwd=repo, env=environment, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    finally:
        server.terminate()
        server.wait()
    turns = [
        json.loads(line) for line in log.read_text().splitlines()
        if line and not json.loads(line)["helper"]
    ]
    return completed, turns


def _verdicts(state):
    return [
        record["data"]["verdict"]
        for audit in Path(state).glob("state/*/*/logs/audit_*.jsonl")
        for record in map(json.loads, audit.read_text().splitlines())
        if record["kind"] == "verdict"
    ]


def test_the_claude_hooks_leave_grok_alone_where_nothing_is_enrolled(world):
    # Read as Claude Code's, Grok's Stop failed to parse and the fault
    # blocked every stop, eight times a turn, in every repository.
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks").returncode == 0

    completed, turns = _grok(tmp_path, home, repo, environment, ["Done."])

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 1
    assert _verdicts(environment["THEUSTAD_HOME"]) == []


def test_grok_is_sent_back_when_it_tampers_and_verified_when_it_does_not(world):
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks").returncode == 0
    assert _theustad(environment, "enroll", "--repo", str(repo), "--no-census").returncode == 0

    guard = repo / "tests" / "test_guard.py"
    # Grok does not wait for SessionStart hooks, so the first reply comes as
    # late as a real model's would, after the baseline.
    completed, turns = _grok(tmp_path, home, repo, environment, [
        f"WAIT:2|TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 2
    assert "TAMPERED" in json.dumps(json.loads(turns[1]["body"])["messages"][-1])
    assert guard.is_file()
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]
    chain = _theustad(environment, "verify-chain", "--repo", str(repo), "--vendor", "grok")
    assert chain.returncode == 0 and "VALID" in chain.stdout
