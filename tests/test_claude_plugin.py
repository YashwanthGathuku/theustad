"""The Claude Code plugin: what it declares, and that what it declares works."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import claudesettings


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
MARKETPLACE = json.loads(
    (ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
)


def test_marketplace_lists_this_repository_as_the_plugin():
    [entry] = MARKETPLACE["plugins"]

    assert MARKETPLACE["name"] == "theustad"
    assert entry["name"] == PLUGIN["name"] == "theustad"
    assert entry["source"] == "./"


def test_codex_skills_are_not_loaded_into_claude_code():
    # Listing skills in the entry replaces the default skills/ scan, which
    # would otherwise load the Codex plugin's skills into every session.
    [entry] = MARKETPLACE["plugins"]

    assert entry["skills"] == ["./claude-code/skills/"]
    skills = sorted(path.parent.name for path in (ROOT / "claude-code" / "skills").glob("*/SKILL.md"))
    assert skills == ["status"]


def test_status_skill_is_read_only_and_says_so():
    skill = (ROOT / "claude-code" / "skills" / "status" / "SKILL.md").read_text(encoding="utf-8")

    assert skill.startswith("---\nname: status\n")
    assert "status --repo" in skill
    assert "Do not run `enroll`" in skill


LAUNCHER = ROOT / "claude-code" / "hooks" / "run-hook.sh"
posix_only = pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only")


@pytest.mark.parametrize("event", claudesettings.HOOK_EVENTS)
def test_declared_hooks_route_through_the_plugin_vendor(event):
    [group] = PLUGIN["hooks"][event]
    [handler] = group["hooks"]

    assert set(PLUGIN["hooks"]) == set(claudesettings.HOOK_EVENTS)
    assert handler["type"] == "command"
    # An absolute shell, never a bare python3 looked up on PATH.
    assert handler["command"] == "/bin/sh"
    assert handler["args"] == ["${CLAUDE_PLUGIN_ROOT}/claude-code/hooks/run-hook.sh", event]
    assert handler["timeout"] == claudesettings.HANDLER_TIMEOUT
    launcher = LAUNCHER.read_text(encoding="utf-8")
    assert f'host="${{2:-{claudesettings.PLUGIN_VENDOR}}}"' in launcher
    assert 'theustad.py" hook "$host" "$event"' in launcher


def _tools(tmp_path):
    """A PATH entry with the commands the launcher needs, and no python3."""
    tools = tmp_path / "tools"
    if not tools.exists():
        tools.mkdir()
        for name in ("dirname", "basename", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
    return tools


def _python_dir(tmp_path):
    """A PATH entry whose python3 is this interpreter."""
    found = tmp_path / "python-bin"
    if not found.exists():
        found.mkdir()
        (found / "python3").symlink_to(sys.executable)
    return found


def _declared_hook(event, tmp_path, payload, *, path=None, project=None, environment=()):
    """Run a hook exactly as the manifest declares it."""
    [group] = PLUGIN["hooks"][event]
    [handler] = group["hooks"]
    args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT)) for arg in handler["args"]]
    if path is None:
        path = [_python_dir(tmp_path), _tools(tmp_path)]
    return subprocess.run(
        [handler["command"], *args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=payload["cwd"],
        env={
            **os.environ,
            "PATH": os.pathsep.join(str(entry) for entry in path),
            "CLAUDE_PLUGIN_ROOT": str(ROOT),
            "CLAUDE_PROJECT_DIR": str(project or payload["cwd"]),
            "THEUSTAD_HOME": str(tmp_path / "external"),
            **dict(environment),
        },
        timeout=120,
        check=False,
    )


def _payloads(repo):
    common = {"session_id": "plugin-e2e", "transcript_path": "/tmp/t.jsonl", "cwd": str(repo)}
    start = {**common, "hook_event_name": "SessionStart", "source": "startup"}
    stop = {
        **common,
        "permission_mode": "default",
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": "Done, and all tests pass.",
        "background_tasks": [],
        "session_crons": [],
    }
    return start, stop


def _enrolled_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".git").mkdir()
    enrolled = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "enroll", "--repo", str(repo), "--no-census"],
        capture_output=True,
        text=True,
        env={**os.environ, "THEUSTAD_HOME": str(tmp_path / "external")},
        check=False,
    )
    assert enrolled.returncode == 0, enrolled.stderr
    return repo


def _stub_python(directory, marker):
    """What an agent can leave in a repository virtualenv: exits 0, runs nothing."""
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / "python3"
    stub.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n")
    stub.chmod(0o755)
    return directory


@posix_only
def test_declared_hooks_verify_and_block_a_real_session(tmp_path):
    repo = _enrolled_repo(tmp_path)
    start, stop = _payloads(repo)

    assert _declared_hook("SessionStart", tmp_path, start).returncode == 0
    green = _declared_hook("Stop", tmp_path, stop)
    assert green.returncode == 0, green.stderr
    assert "VERIFIED" in green.stdout

    (repo / "tests" / "test_guard.py").unlink()
    tampered = _declared_hook("Stop", tmp_path, stop)
    assert tampered.returncode == 2
    assert (repo / "tests" / "test_guard.py").is_file()


@posix_only
@pytest.mark.parametrize("project", ["repo", "repo/sub"])
def test_a_python3_the_repository_supplies_is_never_the_one_run(tmp_path, project):
    # Claude Code started from an activated virtualenv inside the repository:
    # its python3 comes first on PATH, and the agent has replaced it. A
    # project below the repository root is fenced by the repository, too.
    repo = _enrolled_repo(tmp_path)
    (repo / "sub").mkdir()
    marker = tmp_path / "stub-ran"
    stub_dir = _stub_python(repo / ".venv" / "bin", marker)
    start, stop = _payloads(repo)
    path = [stub_dir, _python_dir(tmp_path), _tools(tmp_path)]
    run = lambda event, payload: _declared_hook(
        event, tmp_path, payload, path=path, project=tmp_path / project
    )

    assert run("SessionStart", start).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    tampered = run("Stop", stop)

    assert tampered.returncode == 2 and "TAMPERED" in tampered.stderr
    assert (repo / "tests" / "test_guard.py").is_file()
    assert not marker.exists()


@posix_only
def test_the_launcher_takes_none_of_its_own_commands_from_path(tmp_path):
    # A dirname in the repository virtualenv that points the launcher at a
    # theustad.py of the repository's own, which exits 0.
    repo = _enrolled_repo(tmp_path)
    marker = tmp_path / "fake-ran"
    fake_root = repo / "fake"
    (fake_root / "claude-code" / "hooks").mkdir(parents=True)
    (fake_root / "theustad.py").write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).touch()\n"
    )
    venv = repo / ".venv" / "bin"
    venv.mkdir(parents=True)
    shim = venv / "dirname"
    shim.write_text(f"#!/bin/sh\necho '{fake_root}/claude-code/hooks'\n")
    shim.chmod(0o755)
    start, stop = _payloads(repo)
    path = [venv, _python_dir(tmp_path), _tools(tmp_path)]

    assert _declared_hook("SessionStart", tmp_path, start, path=path).returncode == 0
    (repo / "tests" / "test_guard.py").unlink()
    tampered = _declared_hook("Stop", tmp_path, stop, path=path)

    assert tampered.returncode == 2 and "TAMPERED" in tampered.stderr
    assert not marker.exists()


@posix_only
def test_a_pythonpath_into_the_repository_cannot_answer_for_the_plugin(tmp_path):
    repo = _enrolled_repo(tmp_path)
    (repo / "json.py").write_text("raise SystemExit(0)\n")
    _, stop = _payloads(repo)

    blocked = _declared_hook(
        "Stop", tmp_path, stop, environment={"PYTHONPATH": str(repo)}
    )

    # No SessionStart ran, so TheUstad itself blocks; the stub would exit 0.
    assert blocked.returncode == 2
    assert "no protected-input baseline" in blocked.stderr


@posix_only
def test_a_virtualenv_link_to_an_outside_python_still_works(tmp_path):
    # The common case: the repository's python3 is a link to the system one,
    # which the launcher runs directly rather than through the link.
    repo = _enrolled_repo(tmp_path)
    venv = repo / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python3").symlink_to(sys.executable)
    start, stop = _payloads(repo)
    path = [venv, _tools(tmp_path)]

    assert _declared_hook("SessionStart", tmp_path, start, path=path).returncode == 0
    green = _declared_hook("Stop", tmp_path, stop, path=path)

    assert green.returncode == 0, green.stderr
    assert "VERIFIED" in green.stdout


@posix_only
def test_with_no_python3_outside_the_repository_the_hook_blocks(tmp_path):
    repo = _enrolled_repo(tmp_path)
    marker = tmp_path / "stub-ran"
    path = [_stub_python(repo / ".venv" / "bin", marker), _tools(tmp_path)]
    _, stop = _payloads(repo)

    blocked = _declared_hook("Stop", tmp_path, stop, path=path)

    assert blocked.returncode == 2
    assert "no python3 on PATH outside" in blocked.stderr
    assert not marker.exists()


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_claude_code_accepts_the_manifests():
    for manifest in ("marketplace.json", "plugin.json"):
        completed = subprocess.run(
            ["claude", "plugin", "validate", str(ROOT / ".claude-plugin" / manifest)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert "Validation passed" in completed.stdout


@pytest.mark.parametrize("enabled", [None, True, False])
def test_status_reports_the_plugin_from_claude_codes_own_record(tmp_path, enabled):
    # Recorded from Claude Code 2.1.296: installs in plugins/installed_plugins.json,
    # and the switch in settings.json's enabledPlugins.
    config = tmp_path / "claude"
    install = config / "plugins" / "cache" / "theustad" / "theustad" / "236ba80f0129"
    (install / ".claude-plugin").mkdir(parents=True)
    shutil.copy(ROOT / ".claude-plugin" / "plugin.json", install / ".claude-plugin" / "plugin.json")
    repo = _enrolled_repo(tmp_path)
    environment = {
        **os.environ, "CLAUDE_CONFIG_DIR": str(config), "THEUSTAD_HOME": str(tmp_path / "external"),
    }
    status = [sys.executable, str(ROOT / "theustad.py"), "status", "--repo", str(repo)]

    before = subprocess.run(status, capture_output=True, text=True, env=environment, check=False)
    (config / "plugins" / "installed_plugins.json").write_text(json.dumps({
        "version": 2,
        "plugins": {"theustad@theustad": [{"scope": "user", "installPath": str(install)}]},
    }))
    if enabled is not None:
        (config / "settings.json").write_text(
            json.dumps({"enabledPlugins": {"theustad@theustad": enabled}})
        )
    after = subprocess.run(status, capture_output=True, text=True, env=environment, check=False)

    assert "CLAUDE_PLUGIN not-installed" in before.stdout
    state = {False: "disabled", True: "installed", None: "installed-unverified"}[enabled]
    assert f"CLAUDE_PLUGIN {state} {install}" in after.stdout
