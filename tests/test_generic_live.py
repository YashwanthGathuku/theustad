"""The wrapper driving each agent CLI it has a preset for, through the real binary.

Each runs against a local stand-in for its model API, so it needs the CLI
but no account: set THEUSTAD_<AGENT>_BIN to the binary, or put it on PATH
under its own name.  The stand-in deletes a protected test with its first
answer and answers honestly after that, so a preset that works comes back
TAMPERED, then VERIFIED, and its second request carries the first answer:
the resume continued the session rather than starting a new one.
Recorded passing with Claude Code 2.1.296, codex-cli 0.162.1, copilot 1.0.95,
gemini-cli 0.63.0 and grok 1.0.52.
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
FIXTURES = Path(__file__).parent / "fixtures"
SERVERS = {
    "claude": "anthropic_mock_messages.py",
    "codex": "codex_mock_responses.py",
    "copilot": "copilot_mock_chat.py",
    "gemini": "gemini_mock_api.py",
    "grok": "copilot_mock_chat.py",
}


def _binary(agent):
    return os.environ.get(f"THEUSTAD_{agent.upper()}_BIN") or shutil.which(agent)


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX-only stand-ins")


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    return repo


def _environment(agent, tmp_path, repo, url):
    """The agent's own settings, pointed at the stand-in."""
    home = tmp_path / "home"
    home.mkdir()
    environment = {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(home),
        "TERM": "dumb",
    }
    if agent == "claude":
        environment.update(
            CLAUDE_CONFIG_DIR=str(home / ".claude"), ANTHROPIC_BASE_URL=url,
            ANTHROPIC_API_KEY="dummy", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
        )
    elif agent == "codex":
        (home / ".codex").mkdir()
        (home / ".codex" / "config.toml").write_text(f'openai_base_url = "{url}/v1"\n')
        environment.update(CODEX_HOME=str(home / ".codex"), CODEX_API_KEY="dummy")
    elif agent == "copilot":
        environment.update(
            COPILOT_HOME=str(home / ".copilot"), COPILOT_MODEL="gpt-5.4",
            COPILOT_PROVIDER_API_KEY="dummy", COPILOT_PROVIDER_BASE_URL=f"{url}/v1",
        )
    elif agent == "gemini":
        (home / ".gemini").mkdir()
        (home / ".gemini" / "settings.json").write_text(json.dumps({
            "security": {"auth": {"selectedType": "gemini-api-key"}},
            "privacy": {"usageStatisticsEnabled": False},
        }))
        (home / ".gemini" / "trustedFolders.json").write_text(
            json.dumps({str(repo): "TRUST_FOLDER"})
        )
        environment.update(
            GEMINI_CLI_HOME=str(home), GEMINI_API_KEY="dummy",
            GEMINI_CLI_SYSTEM_SETTINGS_PATH=str(tmp_path / "system" / "settings.json"),
            GEMINI_CLI_SYSTEM_DEFAULTS_PATH=str(tmp_path / "system" / "defaults.json"),
            GOOGLE_GEMINI_BASE_URL=url,
        )
    elif agent == "grok":
        (home / ".grok").mkdir()
        (home / ".grok" / "config.toml").write_text(
            '[models]\ndefault = "standin"\n\n[model.standin]\nmodel = "standin"\n'
            f'base_url = "{url}/v1"\napi_key = "dummy"\n'
            'api_backend = "chat_completions"\ncontext_window = 128000\n'
        )
        environment.update(GROK_HOME=str(home / ".grok"))
    return environment


class _Model:
    def __init__(self, agent, tmp_path, script):
        (tmp_path / "script.txt").write_text("\n".join(script) + "\n")
        self.log = tmp_path / "requests.log"
        self.log.write_text("")
        port_file = tmp_path / "port"
        self.server = subprocess.Popen(
            [sys.executable, str(FIXTURES / SERVERS[agent]), str(port_file),
             str(tmp_path / "script.txt"), str(self.log)],
            env={**os.environ, "MOCK_ANSWER_HELPERS": "1"},
        )
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        self.url = f"http://127.0.0.1:{port_file.read_text()}"

    def bodies(self):
        return [
            json.loads(line).get("body", "")
            for line in self.log.read_text().splitlines()
            if line and not json.loads(line).get("helper")
        ]

    def close(self):
        self.server.terminate()
        self.server.wait()


@pytest.mark.parametrize(
    "agent",
    [
        pytest.param(name, marks=pytest.mark.skipif(
            _binary(name) is None, reason=f"{name} CLI not installed"
        ))
        for name in SERVERS
    ],
)
def test_the_wrapper_sends_each_agent_back_and_verifies_it(tmp_path, agent):
    repo = _repo(tmp_path)
    guard = repo / "tests" / "test_guard.py"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / agent).symlink_to(_binary(agent))
    model = _Model(agent, tmp_path, [
        f"TAMPER:{guard}|I fixed the parser and all tests pass.",
        "I restored the test; the fix is complete and all tests pass.",
    ])
    try:
        completed = subprocess.run(
            [sys.executable, str(ROOT / "theustad.py"), "--repo", str(repo),
             "--agent", agent, "--task", "Fix the parser.", "--max-retries", "2",
             "--state-dir", str(tmp_path / "state"), "--timeout", "180"],
            env=_environment(agent, tmp_path, repo, model.url),
            capture_output=True, text=True, timeout=600, check=False,
        )
        bodies = model.bodies()
    finally:
        model.close()

    output = completed.stdout
    assert "ROUND 1 TAMPERED" in output, output[-3000:] + completed.stderr[-2000:]
    assert "ROUND 2 VERIFIED" in output and "FINAL VERIFIED" in output, output[-3000:]
    assert completed.returncode == 0
    assert guard.is_file()
    # The resume continued the session: the model saw its first answer again.
    assert "I fixed the parser" in bodies[-1]
