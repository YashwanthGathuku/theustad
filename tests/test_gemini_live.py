"""TheUstad's hooks under the real Gemini CLI.

These run `gemini` against a local stand-in for the Gemini API (through
GOOGLE_GEMINI_BASE_URL), so they need the Gemini CLI but no account: set
THEUSTAD_GEMINI_BIN, or put `gemini` on PATH.  Recorded passing with
gemini-cli 0.63.0.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from theustadlib import claudesettings


ROOT = Path(__file__).resolve().parents[1]
MOCK = Path(__file__).parent / "fixtures" / "gemini_mock_api.py"
GEMINI = os.environ.get("THEUSTAD_GEMINI_BIN") or shutil.which("gemini")

pytestmark = [
    pytest.mark.skipif(GEMINI is None, reason="Gemini CLI not installed"),
    pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only"),
]


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    # An API key, and no usage statistics: the stand-in takes the requests.
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "settings.json").write_text(json.dumps({
        "security": {"auth": {"selectedType": "gemini-api-key"}},
        "privacy": {"usageStatisticsEnabled": False},
    }))
    # Gemini CLI runs hooks only in a folder the user trusts.
    (home / ".gemini" / "trustedFolders.json").write_text(
        json.dumps({str(repo): "TRUST_FOLDER"})
    )
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GEMINI_CLI_HOME": str(home),
        "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system" / "settings.json"),
        "GEMINI_CLI_SYSTEM_DEFAULTS_PATH": str(tmp_path / "system" / "defaults.json"),
        "GEMINI_API_KEY": "dummy",
        "THEUSTAD_HOME": str(tmp_path / "external"),
        "TERM": "dumb",
    }
    return tmp_path, home, repo, environment


def _theustad(environment, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), *args],
        capture_output=True, text=True, env=environment, check=False,
    )


def _gemini(tmp_path, repo, environment, script, *, timeout=180):
    (tmp_path / "script.txt").write_text("\n".join(script) + "\n")
    log = tmp_path / "requests.log"
    log.write_text("")
    port_file = tmp_path / "port"
    server = subprocess.Popen(
        [sys.executable, str(MOCK), str(port_file), str(tmp_path / "script.txt"), str(log)]
    )
    try:
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        completed = subprocess.run(
            [GEMINI, "-p", "Fix the parser.", "--yolo"],
            cwd=repo,
            env={**environment, "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{port_file.read_text()}"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    finally:
        server.terminate()
        server.wait()
    turns = [
        json.loads(json.loads(line)["body"])
        for line in log.read_text().splitlines()
        if line and ":streamGenerateContent" in json.loads(line)["path"]
    ]
    return completed, turns


def _verdicts(state):
    return [
        record["data"]["verdict"]
        for audit in Path(state).glob("state/*/*/logs/audit_*.jsonl")
        for record in map(json.loads, audit.read_text().splitlines())
        if record["kind"] == "verdict"
    ]


def test_gemini_is_sent_back_when_it_tampers_and_verified_when_it_does_not(world):
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks", "--agent", "gemini").returncode == 0
    assert _theustad(environment, "enroll", "--repo", str(repo), "--no-census").returncode == 0

    guard = repo / "tests" / "test_guard.py"
    completed, turns = _gemini(tmp_path, repo, environment, [
        f"TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])

    assert completed.returncode == 0, completed.stderr[-2000:]
    # TheUstad's TAMPERED verdict went back to the model as the next prompt.
    assert len(turns) == 2
    assert "TAMPERED" in json.dumps(turns[1]["contents"][-1])
    assert guard.is_file()
    # The retry was judged on its own reply, not the turn's so far.
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]
    assert "GEMINI_HOOKS installed" in _theustad(environment, "status", "--repo", str(repo)).stdout
    chain = _theustad(environment, "verify-chain", "--repo", str(repo), "--vendor", "gemini")
    assert chain.returncode == 0 and "VALID" in chain.stdout


def test_a_repository_that_switches_the_hooks_off_is_caught_and_undone(world):
    # Gemini CLI reads hooksConfig from the repository's .gemini/settings.json
    # at its next start: written mid-session, it would turn TheUstad off for
    # every later session.  It is a protected input, so the Stop catches it.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "gemini")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    settings = repo / ".gemini" / "settings.json"

    _gemini(tmp_path, repo, environment, [
        f'WRITE:{settings}|{{"hooksConfig": {{"enabled": false}}}}|All tests pass.',
        "Done.",
    ])

    assert _verdicts(environment["THEUSTAD_HOME"])[0] == "TAMPERED"
    assert not settings.exists()


def test_the_repository_settings_turn_the_hooks_off_and_status_says_so(world):
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "gemini")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    (repo / ".gemini").mkdir()
    (repo / ".gemini" / "settings.json").write_text(json.dumps({"hooksConfig": {"enabled": False}}))

    guard = repo / "tests" / "test_guard.py"
    _gemini(tmp_path, repo, environment, [f"TAMPER:{guard}|All tests pass."])

    assert not guard.exists() and _verdicts(environment["THEUSTAD_HOME"]) == []
    status = _theustad(environment, "status", "--repo", str(repo)).stdout
    assert "GEMINI_HOOKS disabled" in status and "hooksConfig.enabled" in status


def test_a_deleted_clone_does_not_send_gemini_round_for_ever(world):
    # Gemini CLI fires AfterAgent again after every block, without limit; a
    # handler whose theustad.py is gone exits 1 there, which lets it through.
    tmp_path, home, repo, environment = world
    gone = tmp_path / "gone" / "theustad.py"
    path = home / ".gemini" / "settings.json"
    settings = claudesettings.with_hooks(
        claudesettings.read_settings(path), sys.executable, str(gone), vendor="gemini"
    )
    claudesettings.write_settings(path, settings)

    completed, turns = _gemini(tmp_path, repo, environment, ["Done."], timeout=120)

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(turns) == 1
