"""The Grok Build plugin: what it declares, and that what it declares works.

Grok reads ``.grok-plugin/plugin.json`` before ``.claude-plugin/``, runs a
plugin's hooks with ``GROK_PLUGIN_ROOT`` and ``CLAUDE_PROJECT_DIR`` set, and
passes them the envelope TheUstad's own Grok hooks read (recorded from
grok 1.0.52).  The real binary drives it in tests/test_grok_live.py.
"""

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from theustadlib import claudesettings, enrollment, groksettings, hookadapter
from theustadlib.verifier import VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((ROOT / ".grok-plugin" / "plugin.json").read_text(encoding="utf-8"))
FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "grok"
SESSION = "019a2f61-7c4e-7b20-9d3a-5e8f1c2b4a90"
posix_only = pytest.mark.skipif(os.name != "posix", reason="hook mode is POSIX-only")


def _payload(name, repo, session_id=SESSION, **updates):
    value = json.loads((FIXTURES / name).read_text())
    value.update({
        "cwd": str(repo), "workspaceRoot": str(repo),
        "sessionId": session_id, "session_id": session_id, **updates,
    })
    return value


def _enroll(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text("def test_guard():\n    assert True\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(repo=str(repo), verifier_argv=tuple(default_argv()), census=False)
    )
    return repo


def _passing(*_args):
    return VerificationResult(
        argv=(sys.executable, "-c", "pass"), exit_code=0, output="1 passed\n",
        tail=("1 passed",), timed_out=False, warning=None,
    )


def _main(monkeypatch, capsys, argv, payload):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = hookadapter.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _install_grok_hooks():
    settings = claudesettings.with_hooks(
        {}, sys.executable, str(ROOT / "theustad.py"), vendor="grok"
    )
    claudesettings.write_settings(groksettings.hooks_path(), settings)


def test_the_manifest_hooks_the_events_grok_waits_for():
    # Grok does not wait for SessionStart, so the baseline is taken at the
    # prompt, as TheUstad's own Grok hooks take it.
    assert MANIFEST["name"] == "theustad"
    assert set(MANIFEST["hooks"]) == set(groksettings.HOOK_EVENTS)
    for event in groksettings.HOOK_EVENTS:
        [group] = MANIFEST["hooks"][event]
        [handler] = group["hooks"]
        # Grok skips a handler that sets Claude Code's `args` or `if`.
        assert set(handler) == {"type", "command", "timeout"}
        assert handler["command"] == (
            '/bin/sh "$GROK_PLUGIN_ROOT/claude-code/hooks/run-hook.sh" '
            f"{event} {groksettings.PLUGIN_VENDOR}"
        )
        assert handler["timeout"] == claudesettings.HANDLER_TIMEOUT


def test_the_codex_skills_are_not_loaded_into_grok():
    # With no list, Grok would load skills/ -- the Codex plugin's, which start
    # a child Codex session.
    assert MANIFEST["skills"] == []


def _run_declared(event, tmp_path, payload, repo):
    """Run a hook exactly as the manifest declares it, through a shell."""
    [group] = MANIFEST["hooks"][event]
    [handler] = group["hooks"]
    python_dir = tmp_path / "python-bin"
    python_dir.mkdir(exist_ok=True)
    if not (python_dir / "python3").exists():
        (python_dir / "python3").symlink_to(sys.executable)
    tools = tmp_path / "tools"
    if not tools.exists():
        tools.mkdir()
        for name in ("dirname", "basename", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
    return subprocess.run(
        ["/bin/sh", "-c", handler["command"]],
        input=json.dumps(payload), capture_output=True, text=True, cwd=repo,
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(python_dir), str(tools)]),
            "GROK_PLUGIN_ROOT": str(ROOT),
            "CLAUDE_PROJECT_DIR": str(repo),
            "THEUSTAD_HOME": str(tmp_path / "external"),
        },
        timeout=120, check=False,
    )


@posix_only
def test_the_declared_hooks_baseline_at_the_prompt_and_hold_a_tampered_stop(
    tmp_path, monkeypatch
):
    repo = _enroll(tmp_path, monkeypatch)
    prompt = _payload("user_prompt_submit.json", repo)
    stop = _payload("stop.json", repo)

    assert _run_declared("UserPromptSubmit", tmp_path, prompt, repo).returncode == 0
    guard = repo / "tests" / "test_guard.py"
    guard.unlink()
    held = _run_declared("Stop", tmp_path, stop, repo)

    assert held.returncode == hookadapter.BLOCK and "TAMPERED" in held.stderr
    assert guard.is_file()
    passed = _run_declared("Stop", tmp_path, stop, repo)
    assert passed.returncode == 0, passed.stderr
    binding = enrollment.load_binding(groksettings.VENDOR, SESSION)
    assert binding is not None and Path(binding.repo) == repo.resolve()


@posix_only
def test_the_launcher_refuses_a_host_it_does_not_know(tmp_path):
    completed = subprocess.run(
        ["/bin/sh", str(ROOT / "claude-code" / "hooks" / "run-hook.sh"), "Stop", "cursor"],
        input="{}", capture_output=True, text=True, check=False,
    )

    assert completed.returncode == 2
    assert "unknown plugin host cursor" in completed.stderr


def test_the_plugin_stands_down_where_the_grok_hooks_verify(tmp_path, monkeypatch, capsys):
    # Grok runs both; two handlers for one session would race on its chain.
    repo = _enroll(tmp_path, monkeypatch)
    _install_grok_hooks()

    code = _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "UserPromptSubmit"],
        _payload("user_prompt_submit.json", repo),
    )

    assert code == (hookadapter.ALLOW, "", "")
    assert enrollment.load_binding(groksettings.VENDOR, SESSION) is None


def test_the_claude_hooks_stand_down_for_a_session_the_grok_plugin_took(
    tmp_path, monkeypatch, capsys
):
    # Grok also runs Claude Code's settings hooks.  Without the Grok hooks
    # installed they hold every stop, unless something took this session's
    # baseline: here, the plugin.
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", _passing)
    _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "UserPromptSubmit"],
        _payload("user_prompt_submit.json", repo),
    )

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))
    other = _main(
        monkeypatch, capsys, ["claude", "Stop"],
        _payload("stop.json", repo, session_id="another-session"),
    )

    assert claude == (hookadapter.ALLOW, "", "")
    assert other[0] == hookadapter.BLOCK
    assert "install-hooks --agent grok" in other[2] and "grok plugin install" in other[2]


def test_status_names_where_the_grok_plugin_is_installed(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch)
    home = groksettings.grok_home()
    installed = home / "installed-plugins" / "plugin-0001"
    (installed / ".grok-plugin").mkdir(parents=True)
    shutil.copy(ROOT / ".grok-plugin" / "plugin.json", installed / ".grok-plugin" / "plugin.json")
    status = [sys.executable, str(ROOT / "theustad.py"), "status", "--repo", str(repo)]

    before = subprocess.run(status, capture_output=True, text=True, env=os.environ, check=False)
    (home / "installed-plugins" / "registry.json").write_text(json.dumps({
        "version": 1,
        "repos": {"plugin-0001": {"path": str(installed), "plugins": {"theustad": {}}}},
    }))
    after = subprocess.run(status, capture_output=True, text=True, env=os.environ, check=False)

    assert "GROK_PLUGIN not-installed" in before.stdout
    assert f"GROK_PLUGIN installed {installed}" in after.stdout
