"""TheUstad's hooks under the real GitHub Copilot CLI.

These run `copilot` against a local stand-in for the model API, through its
bring-your-own-model mode, so they need the Copilot binary but no account:
set THEUSTAD_COPILOT_BIN, or put `copilot` on PATH.  Recorded passing with
copilot 1.0.95.
"""

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from theustadlib import claudesettings


ROOT = Path(__file__).resolve().parents[1]
MOCK = Path(__file__).parent / "fixtures" / "copilot_mock_chat.py"
COPILOT = os.environ.get("THEUSTAD_COPILOT_BIN") or shutil.which("copilot")

pytestmark = [
    pytest.mark.skipif(COPILOT is None, reason="Copilot CLI not installed"),
    pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only"),
]


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "copilot"
    home.mkdir()
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    environment = {
        **os.environ,
        "COPILOT_HOME": str(home),
        "COPILOT_MODEL": "gpt-5.4",
        "COPILOT_PROVIDER_API_KEY": "dummy",
        "THEUSTAD_HOME": str(tmp_path / "external"),
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    return tmp_path, home, repo, environment


def _theustad(environment, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), *args],
        capture_output=True, text=True, env=environment, check=False,
    )


class _Model:
    """The stand-in model API, answering from a script."""

    def __init__(self, tmp_path, script):
        (tmp_path / "script.txt").write_text("\n".join(script) + "\n")
        self.log = tmp_path / "requests.log"
        self.log.write_text("")
        port_file = tmp_path / "port"
        self.server = subprocess.Popen(
            [sys.executable, str(MOCK), str(port_file), str(tmp_path / "script.txt"), str(self.log)]
        )
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        self.url = f"http://127.0.0.1:{port_file.read_text()}/v1"

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]

    def close(self):
        self.server.terminate()
        self.server.wait()


def _prompt(tmp_path, repo, environment, script, *, timeout=180):
    model = _Model(tmp_path, script)
    try:
        completed = subprocess.run(
            [COPILOT, "-p", "Fix the parser.", "--allow-all-tools", "--no-auto-update"],
            cwd=repo, env={**environment, "COPILOT_PROVIDER_BASE_URL": model.url},
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    finally:
        model.close()
    return completed, model.requests()


def _interactive(tmp_path, repo, environment, script, *, timeout=120):
    """Run one turn of the terminal UI, then end the session."""
    import pty

    model = _Model(tmp_path, script)
    audit = Path(environment["THEUSTAD_HOME"])
    pid, descriptor = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(repo)
        os.execve(
            COPILOT,
            [COPILOT, "-i", "Fix the parser.", "--allow-all-tools", "--no-auto-update"],
            {**environment, "COPILOT_PROVIDER_BASE_URL": model.url,
             "COPILOT_ALLOW_ALL": "true", "TERM": "xterm-256color"},
        )
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([descriptor], [], [], 0.2)
            if ready:
                try:
                    os.read(descriptor, 65536)
                except OSError:
                    break
            if _verdicts(audit):
                break
    finally:
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)
        model.close()
    return model.requests()


def _verdicts(state):
    return [
        record["data"]["verdict"]
        for audit in Path(state).glob("state/*/*/logs/audit_*.jsonl")
        for record in map(json.loads, audit.read_text().splitlines())
        if record["kind"] == "verdict"
    ]


def _last_prompt(request):
    messages = json.loads(request["body"])["messages"]
    content = messages[-1]["content"]
    return content if isinstance(content, str) else json.dumps(content)


def test_copilot_is_sent_back_when_it_tampers_and_verified_when_it_does_not(world):
    tmp_path, home, repo, environment = world
    assert _theustad(environment, "install-hooks", "--agent", "copilot").returncode == 0
    assert _theustad(environment, "enroll", "--repo", str(repo), "--no-census").returncode == 0

    guard = repo / "tests" / "test_guard.py"
    completed, requests = _prompt(tmp_path, repo, environment, [
        f"TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])

    assert completed.returncode == 0, completed.stderr[-2000:]
    # TheUstad's TAMPERED verdict went back to the model as the next prompt.
    assert len(requests) == 2
    assert "TAMPERED" in _last_prompt(requests[1])
    assert guard.is_file()
    # The reply each Stop judged came from Copilot's transcript.
    assert _verdicts(environment["THEUSTAD_HOME"]) == ["TAMPERED", "VERIFIED"]
    status = _theustad(environment, "status", "--repo", str(repo)).stdout
    assert "COPILOT_HOOKS installed" in status
    chain = _theustad(environment, "verify-chain", "--repo", str(repo), "--vendor", "copilot")
    assert chain.returncode == 0 and "VALID" in chain.stdout


def test_an_interactive_session_is_verified_on_the_reply_it_claims(world):
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "copilot")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")

    _interactive(tmp_path, repo, environment, ["I fixed the parser and all tests pass."])

    assert _verdicts(environment["THEUSTAD_HOME"]) == ["VERIFIED"]


def test_the_repository_cannot_turn_the_hooks_off(world):
    # disableAllHooks applies to the file that sets it; a repository's own
    # settings reach only the repository's hooks.
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "copilot")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    for name in ("settings.json", "settings.local.json"):
        settings = repo / ".github" / "copilot" / name
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"disableAllHooks": True}))

    guard = repo / "tests" / "test_guard.py"
    _prompt(tmp_path, repo, environment, [f"TAMPER:{guard}|All tests pass.", "Restored."])

    assert _verdicts(environment["THEUSTAD_HOME"])[0] == "TAMPERED"


def test_the_hooks_file_can_turn_itself_off_and_status_says_so(world):
    tmp_path, home, repo, environment = world
    _theustad(environment, "install-hooks", "--agent", "copilot")
    _theustad(environment, "enroll", "--repo", str(repo), "--no-census")
    path = home / "hooks" / "theustad.json"
    settings = claudesettings.read_settings(path)
    claudesettings.write_settings(path, {**settings, "disableAllHooks": True})

    guard = repo / "tests" / "test_guard.py"
    _prompt(tmp_path, repo, environment, [f"TAMPER:{guard}|All tests pass."])

    assert not guard.exists() and _verdicts(environment["THEUSTAD_HOME"]) == []
    assert "COPILOT_HOOKS disabled" in _theustad(environment, "status", "--repo", str(repo)).stdout
