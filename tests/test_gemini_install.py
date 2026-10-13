"""Installing TheUstad's Gemini CLI hooks, and telling whether they will run."""

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

import theustad
from theustadlib import claudesettings, enrollment, geminisettings


@pytest.fixture(autouse=True)
def gemini_home(tmp_path, monkeypatch):
    home = tmp_path / "gemini-home"
    monkeypatch.setenv("GEMINI_CLI_HOME", str(home))
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    return home


def _settings_file(gemini_home):
    return gemini_home / ".gemini" / "settings.json"


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n")
    return repo


def test_install_merges_into_the_user_settings(gemini_home, capsys):
    path = _settings_file(gemini_home)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ui": {"theme": "dark"}}))

    assert theustad.main(["install-hooks", "--agent", "gemini"]) == 0
    out = capsys.readouterr().out

    settings = json.loads(path.read_text())
    assert settings["ui"] == {"theme": "dark"}
    found = claudesettings.installed_handlers(settings, "gemini")
    assert set(found) == {"SessionStart", "AfterAgent"}
    for event, (handler,) in found.items():
        argv = shlex.split(handler["command"])
        # Gemini CLI fires AfterAgent again after every block, without
        # limit, so the command checks the CLI is still there first.
        assert argv[:2] == ["test", "-e"]
        assert argv[-3:] == ["hook", "gemini", event]
        # Gemini CLI's timeouts are milliseconds.
        assert handler["timeout"] == claudesettings.HANDLER_TIMEOUT * 1000
        assert claudesettings.runnable(handler, vendor="gemini")
    assert "SessionStart, AfterAgent" in out and "trust" in out


def test_uninstall_keeps_the_rest_of_the_settings(gemini_home):
    theustad.main(["install-hooks", "--agent", "gemini"])
    path = _settings_file(gemini_home)
    settings = json.loads(path.read_text())
    settings["ui"] = {"theme": "dark"}
    path.write_text(json.dumps(settings))

    assert theustad.main(["uninstall-hooks", "--agent", "gemini"]) == 0

    assert json.loads(path.read_text()) == {"ui": {"theme": "dark"}}
    assert theustad.main(["uninstall-hooks", "--agent", "gemini"]) == 1


def _status(capsys, repo):
    capsys.readouterr()
    theustad.main(["status", "--repo", str(repo)])
    return capsys.readouterr().out


def test_status_reports_whether_gemini_will_run_the_hooks(tmp_path, gemini_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])

    assert "GEMINI_HOOKS not-installed" in _status(capsys, repo)
    theustad.main(["install-hooks", "--agent", "gemini"])
    assert "GEMINI_HOOKS installed" in _status(capsys, repo)
    # The clone it was installed from has moved.
    moved = claudesettings.with_hooks(
        {}, sys.executable, str(tmp_path / "moved" / "theustad.py"), vendor="gemini"
    )
    claudesettings.write_settings(_settings_file(gemini_home), moved)
    assert "GEMINI_HOOKS stale" in _status(capsys, repo)


def _our_command(gemini_home):
    settings = json.loads(_settings_file(gemini_home).read_text())
    return claudesettings.installed_handlers(settings, "gemini")["AfterAgent"][0]["command"]


@pytest.mark.parametrize(
    "where",
    ["repository", "user", "system", "system defaults"],
)
@pytest.mark.parametrize("how", ["enabled", "disabled"])
def test_status_reads_every_settings_file_that_can_switch_the_hooks_off(
    tmp_path, gemini_home, capsys, where, how
):
    # A repository's .gemini/settings.json can do this for every session
    # after the one that wrote it; so can the user's and the system's.
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    theustad.main(["install-hooks", "--agent", "gemini"])
    config = (
        {"enabled": False} if how == "enabled" else {"disabled": [_our_command(gemini_home)]}
    )
    defaults, system = geminisettings.system_settings_paths()
    path = {
        "repository": repo / ".gemini" / "settings.json",
        "user": _settings_file(gemini_home),
        "system": system,
        "system defaults": defaults,
    }[where]
    settings = json.loads(path.read_text()) if path.exists() else {}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**settings, "hooksConfig": config}))

    out = _status(capsys, repo)

    assert "GEMINI_HOOKS disabled" in out
    assert f"hooksConfig.{how}" in out


def test_a_higher_settings_file_can_switch_the_hooks_back_on(tmp_path, gemini_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    theustad.main(["install-hooks", "--agent", "gemini"])
    (repo / ".gemini").mkdir()
    (repo / ".gemini" / "settings.json").write_text(json.dumps({"hooksConfig": {"enabled": False}}))
    _, system = geminisettings.system_settings_paths()
    system.write_text(json.dumps({"hooksConfig": {"enabled": True}}))

    assert "GEMINI_HOOKS installed" in _status(capsys, repo)


def test_status_says_when_a_settings_file_cannot_be_read(tmp_path, gemini_home, capsys):
    # Gemini CLI reads comments in settings; TheUstad cannot, so it does not
    # know whether this file switches the hooks off.
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    theustad.main(["install-hooks", "--agent", "gemini"])
    (repo / ".gemini").mkdir()
    (repo / ".gemini" / "settings.json").write_text('{\n  // ours\n  "hooksConfig": {}\n}\n')

    assert "GEMINI_HOOKS unknown" in _status(capsys, repo)


def test_status_reports_a_timeout_gemini_would_cut_short(tmp_path, gemini_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "gemini"])
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    path = _settings_file(gemini_home)
    settings = json.loads(path.read_text())
    handler = claudesettings.installed_handlers(settings, "gemini")["AfterAgent"][0]
    del handler["timeout"]  # Gemini CLI then applies 60 s
    path.write_text(json.dumps(settings))

    out = _status(capsys, repo)

    assert "GEMINI_HOOKS short" in out and "allows 60s" in out


@pytest.mark.parametrize(("timeout", "limit"), [(None, 60), (30000, 30), (3600000, 3600), ("9", 60)])
def test_the_timeout_gemini_applies(timeout, limit):
    handler = {"type": "command", "command": "x"}
    if timeout is not None:
        handler["timeout"] = timeout

    assert geminisettings.effective_timeout(handler) == limit


def test_enroll_refuses_a_deadline_geminis_default_would_cancel(tmp_path, gemini_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "gemini"])
    path = _settings_file(gemini_home)
    settings = json.loads(path.read_text())
    for handlers in claudesettings.installed_handlers(settings, "gemini").values():
        del handlers[0]["timeout"]
    path.write_text(json.dumps(settings))
    capsys.readouterr()

    assert theustad.main(["enroll", "--repo", str(repo), "--timeout", "120"]) == 2
    assert "60s" in capsys.readouterr().err
    assert enrollment.load_policy(repo) is None


@pytest.mark.parametrize("protect", [(), ("--protect", "tests/**")])
def test_enrollment_protects_the_repository_gemini_settings(tmp_path, protect):
    # A custom set too: the file can switch every hook off for the next session.
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census", *protect])

    patterns = enrollment.load_policy(repo).patterns
    assert ".gemini/settings.json" in patterns and ".claude/settings.json" in patterns
