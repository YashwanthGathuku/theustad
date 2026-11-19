import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--matrix",
        action="store_true",
        default=False,
        help="also run the verdict matrix in tests/matrix (slow)",
    )


def pytest_configure(config):
    config.addinivalue_line("markers", "matrix: the verdict matrix; run with --matrix")


def pytest_collection_modifyitems(config, items):
    """Deselect the matrix unless --matrix asks for it.

    Deselected, not skipped: the matrix's own rule is that nothing in it is
    skipped, and a run without it should say how many cells it left out.
    """
    if config.getoption("--matrix"):
        return
    kept, matrix = [], []
    for item in items:
        (matrix if item.get_closest_marker("matrix") else kept).append(item)
    if matrix:
        config.hook.pytest_deselected(items=matrix)
        items[:] = kept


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
