import pytest


@pytest.fixture(autouse=True)
def _isolated_agent_config(tmp_path_factory, monkeypatch):
    """No test reads or writes the real settings of any agent TheUstad hooks.

    Enrollment inspects installed hooks and install-hooks writes them; both
    resolve the settings files through CLAUDE_CONFIG_DIR, CODEX_HOME,
    COPILOT_HOME, GEMINI_CLI_HOME and GROK_HOME.  Gemini CLI's system settings, which
    can switch hooks off, are pointed into the test's own directory too.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config")))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex-home")))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path_factory.mktemp("copilot-home")))
    monkeypatch.setenv("GEMINI_CLI_HOME", str(tmp_path_factory.mktemp("gemini-home")))
    monkeypatch.setenv("GROK_HOME", str(tmp_path_factory.mktemp("grok-home")))
    # A signing key named in the environment must never sign test logs.
    monkeypatch.delenv("THEUSTAD_SIGNING_KEY", raising=False)
    system = tmp_path_factory.mktemp("gemini-system")
    monkeypatch.setenv("GEMINI_CLI_SYSTEM_SETTINGS_PATH", str(system / "settings.json"))
    monkeypatch.setenv("GEMINI_CLI_SYSTEM_DEFAULTS_PATH", str(system / "system-defaults.json"))
