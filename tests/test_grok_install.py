"""Installing TheUstad's own Grok Build hooks, and telling whether they will run."""

import json
import shlex
import sys

import pytest

import theustad
from theustadlib import claudesettings, enrollment, groksettings


@pytest.fixture(autouse=True)
def grok_home(tmp_path, monkeypatch):
    home = tmp_path / "grok-home"
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    return home


def _hooks_file(grok_home):
    return grok_home / "hooks" / "theustad.json"


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n")
    return repo


def test_install_writes_a_hooks_file_of_its_own(grok_home, capsys):
    assert theustad.main(["install-hooks", "--agent", "grok"]) == 0
    out = capsys.readouterr().out

    found = claudesettings.installed_handlers(
        json.loads(_hooks_file(grok_home).read_text()), "grok"
    )
    # The baseline at UserPromptSubmit, which Grok waits for; no SessionStart.
    assert set(found) == {"UserPromptSubmit", "Stop"}
    for event, (handler,) in found.items():
        argv = shlex.split(handler["command"])
        assert argv[-3:] == ["hook", "grok", event]
        assert handler["timeout"] == claudesettings.HANDLER_TIMEOUT
        assert claudesettings.runnable(handler, vendor="grok")
    assert not claudesettings.user_settings_path().exists()
    assert "UserPromptSubmit, Stop" in out


def test_uninstall_removes_the_file(grok_home):
    theustad.main(["install-hooks", "--agent", "grok"])
    theustad.main(["install-hooks", "--agent", "grok"])
    found = claudesettings.installed_handlers(
        json.loads(_hooks_file(grok_home).read_text()), "grok"
    )
    assert [len(v) for v in found.values()] == [1, 1]

    assert theustad.main(["uninstall-hooks", "--agent", "grok"]) == 0
    assert not _hooks_file(grok_home).exists()
    assert theustad.main(["uninstall-hooks", "--agent", "grok"]) == 1


def _status(capsys, repo):
    capsys.readouterr()
    theustad.main(["status", "--repo", str(repo)])
    return capsys.readouterr().out


def test_status_reports_whether_grok_will_run_the_hooks(tmp_path, grok_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])

    assert "GROK_HOOKS not-installed" in _status(capsys, repo)
    theustad.main(["install-hooks", "--agent", "grok"])
    assert "GROK_HOOKS installed" in _status(capsys, repo)
    moved = claudesettings.with_hooks(
        {}, sys.executable, str(tmp_path / "moved" / "theustad.py"), vendor="grok"
    )
    claudesettings.write_settings(_hooks_file(grok_home), moved)
    assert "GROK_HOOKS stale" in _status(capsys, repo)


def test_status_reports_a_timeout_grok_would_cut_short(tmp_path, grok_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "grok"])
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    path = _hooks_file(grok_home)
    settings = json.loads(path.read_text())
    del claudesettings.installed_handlers(settings, "grok")["UserPromptSubmit"][0]["timeout"]
    path.write_text(json.dumps(settings))

    out = _status(capsys, repo)

    assert "GROK_HOOKS short" in out and "allows 30s" in out


def test_enroll_refuses_a_deadline_groks_default_would_cancel(tmp_path, grok_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "grok"])
    path = _hooks_file(grok_home)
    settings = json.loads(path.read_text())
    for handlers in claudesettings.installed_handlers(settings, "grok").values():
        del handlers[0]["timeout"]
    path.write_text(json.dumps(settings))
    capsys.readouterr()

    assert theustad.main(["enroll", "--repo", str(repo), "--timeout", "60"]) == 2
    assert "30s" in capsys.readouterr().err
    assert enrollment.load_policy(repo) is None


@pytest.mark.parametrize(("timeout", "limit"), [(None, 30), (0, 30), (3600, 3600), ("9", 30)])
def test_the_timeout_grok_applies(timeout, limit):
    handler = {"type": "command", "command": "x"}
    if timeout is not None:
        handler["timeout"] = timeout

    assert groksettings.effective_timeout(handler) == limit
