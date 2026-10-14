"""Installing TheUstad's Copilot CLI hooks, and telling whether they will run."""

import json
import shlex
import sys

import pytest

import theustad
from theustadlib import claudesettings, codexsettings, copilotsettings, enrollment


@pytest.fixture(autouse=True)
def copilot_home(tmp_path, monkeypatch):
    home = tmp_path / "copilot-home"
    monkeypatch.setenv("COPILOT_HOME", str(home))
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    return home


def _hooks(copilot_home):
    return json.loads((copilot_home / "hooks" / "theustad.json").read_text())


def _repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n")
    return repo


def test_install_writes_a_hooks_file_of_its_own(copilot_home, capsys):
    assert theustad.main(["install-hooks", "--agent", "copilot"]) == 0
    out = capsys.readouterr().out

    found = claudesettings.installed_handlers(_hooks(copilot_home), "copilot")
    assert set(found) == {"SessionStart", "Stop"}
    for event, (handler,) in found.items():
        # Copilot bounds Stop continuations itself, so no guard in front.
        argv = shlex.split(handler["command"])
        assert argv[-3:] == ["hook", "copilot", event]
        assert tuple(argv[1:-4]) == claudesettings.INTERPRETER_FLAGS
        assert handler["timeout"] == claudesettings.HANDLER_TIMEOUT
        assert claudesettings.runnable(handler, vendor="copilot")
    assert not claudesettings.user_settings_path().exists()
    assert not codexsettings.hooks_path().exists()
    assert "Copilot CLI session" in out


def test_install_is_idempotent_and_uninstall_removes_the_file(copilot_home, capsys):
    theustad.main(["install-hooks", "--agent", "copilot"])
    theustad.main(["install-hooks", "--agent", "copilot"])
    found = claudesettings.installed_handlers(_hooks(copilot_home), "copilot")
    assert [len(v) for v in found.values()] == [1, 1]

    assert theustad.main(["uninstall-hooks", "--agent", "copilot"]) == 0
    assert not (copilot_home / "hooks" / "theustad.json").exists()
    assert theustad.main(["uninstall-hooks", "--agent", "copilot"]) == 1


def test_uninstall_keeps_what_someone_else_added_to_the_file(copilot_home):
    theustad.main(["install-hooks", "--agent", "copilot"])
    path = copilot_home / "hooks" / "theustad.json"
    settings = json.loads(path.read_text())
    other = {"type": "command", "command": "echo hi"}
    settings["hooks"]["Stop"].append({"hooks": [other]})
    path.write_text(json.dumps(settings))

    theustad.main(["uninstall-hooks", "--agent", "copilot"])

    assert json.loads(path.read_text())["hooks"] == {"Stop": [{"hooks": [other]}]}


def test_status_reports_whether_copilot_will_run_the_hooks(tmp_path, copilot_home, capsys):
    repo = _repo(tmp_path)
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])

    def status():
        capsys.readouterr()
        theustad.main(["status", "--repo", str(repo)])
        return capsys.readouterr().out

    assert "COPILOT_HOOKS not-installed" in status()
    theustad.main(["install-hooks", "--agent", "copilot"])
    assert "COPILOT_HOOKS installed" in status()
    path = copilot_home / "hooks" / "theustad.json"
    settings = json.loads(path.read_text())
    path.write_text(json.dumps({**settings, "disableAllHooks": True}))
    # It turns off only this file's hooks -- and so all of TheUstad's.
    assert "COPILOT_HOOKS disabled" in status()
    # The clone it was installed from has moved.
    moved = claudesettings.with_hooks(
        {}, sys.executable, str(tmp_path / "moved" / "theustad.py"), vendor="copilot"
    )
    claudesettings.write_settings(path, moved)
    assert "COPILOT_HOOKS stale" in status()


def test_status_flags_hooks_that_run_theustad_from_inside_the_repository(
    tmp_path, copilot_home, capsys
):
    repo = _repo(tmp_path)
    inside = repo / "theustad.py"
    inside.write_text("")
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    settings = claudesettings.with_hooks({}, sys.executable, str(inside), vendor="copilot")
    claudesettings.write_settings(copilot_home / "hooks" / "theustad.json", settings)
    capsys.readouterr()

    theustad.main(["status", "--repo", str(repo)])

    assert "COPILOT_HOOKS unsafe" in capsys.readouterr().out


@pytest.mark.parametrize(("edit", "limit"), [({"timeoutSec": 1}, 1), ({"timeout": None}, 30)])
def test_status_reports_a_handler_copilot_would_cancel_first(
    tmp_path, copilot_home, capsys, edit, limit
):
    # Copilot lets a timed-out hook's Stop through; enrollment checked the
    # timeout, but the file can change after it.
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "copilot"])
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    path = copilot_home / "hooks" / "theustad.json"
    settings = json.loads(path.read_text())
    handler = claudesettings.installed_handlers(settings, "copilot")["Stop"][0]
    for key, value in edit.items():
        if value is None:
            del handler[key]
        else:
            handler[key] = value
    path.write_text(json.dumps(settings))
    capsys.readouterr()

    theustad.main(["status", "--repo", str(repo)])

    out = capsys.readouterr().out
    assert f"COPILOT_HOOKS short {path}" in out
    assert f"allows {limit}s" in out and "install-hooks --agent copilot" in out


def test_a_handler_with_a_command_of_copilots_own_is_stale(tmp_path, copilot_home, capsys):
    # Copilot CLI has command fields of its own; one beside ours may be what
    # it runs.  Its own timeout field is fine.
    repo = _repo(tmp_path)
    theustad.main(["install-hooks", "--agent", "copilot"])
    theustad.main(["enroll", "--repo", str(repo), "--no-census"])
    path = copilot_home / "hooks" / "theustad.json"

    def status_with(**fields):
        settings = json.loads(path.read_text())
        for handlers in claudesettings.installed_handlers(settings, "copilot").values():
            handlers[0].update(fields)
        path.write_text(json.dumps(settings))
        capsys.readouterr()
        theustad.main(["status", "--repo", str(repo)])
        return capsys.readouterr().out

    assert "COPILOT_HOOKS installed" in status_with(timeoutSec=3600)
    assert "COPILOT_HOOKS stale" in status_with(bash="exit 0")


@pytest.mark.parametrize(
    ("timeouts", "limit"),
    [
        ({}, 30),
        ({"timeout": 3600}, 3600),
        ({"timeoutSec": 40}, 40),
        ({"timeout": 3600, "timeoutSec": 40}, 40),
        ({"timeoutSec": "3600"}, 30),
    ],
)
def test_the_timeout_copilot_applies(timeouts, limit):
    handler = {"type": "command", "command": "x", **timeouts}

    assert copilotsettings.effective_timeout(handler) == limit


def test_enroll_refuses_a_deadline_copilots_default_would_cancel(tmp_path, copilot_home, capsys):
    repo = _repo(tmp_path)
    handler = claudesettings.handler(sys.executable, theustad.__file__, "Stop", "copilot")
    del handler["timeout"]  # Copilot then applies its 30 s default
    path = copilot_home / "hooks" / "theustad.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [handler]}]}}))

    assert theustad.main(["enroll", "--repo", str(repo), "--timeout", "60"]) == 2
    assert "30s" in capsys.readouterr().err
    assert enrollment.load_policy(repo) is None
