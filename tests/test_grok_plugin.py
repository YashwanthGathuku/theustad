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
import threading
import time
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


def _install_grok_plugin():
    """Put TheUstad's Grok plugin in Grok's user plugin folder."""
    installed = groksettings.grok_home() / "plugins" / "theustad"
    (installed / ".grok-plugin").mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / ".grok-plugin" / "plugin.json", installed / ".grok-plugin" / "plugin.json")
    return installed


def _plugin_turn(monkeypatch, capsys, repo, stop=True, session_id=SESSION):
    prompt = _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "UserPromptSubmit"],
        _payload("user_prompt_submit.json", repo, session_id=session_id),
    )
    assert prompt[0] == hookadapter.ALLOW, prompt
    if stop:
        answered = _main(
            monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "Stop"],
            _payload("stop.json", repo, session_id=session_id),
        )
        assert answered[0] == hookadapter.ALLOW, answered


def test_the_claude_hooks_stand_down_for_a_stop_the_grok_plugin_judged(
    tmp_path, monkeypatch, capsys
):
    # Grok also runs Claude Code's settings hooks.  Without the Grok hooks
    # installed they hold every stop, unless TheUstad's plugin, still
    # installed, took the baseline: then one of the two judges each stop.
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", _passing)
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo)

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))

    assert claude == (hookadapter.ALLOW, "", "")


def test_the_claude_hooks_name_a_held_session_before_what_to_install(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", _passing)
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)

    other = _main(
        monkeypatch, capsys, ["claude", "Stop"],
        _payload("stop.json", repo, session_id="another-session"),
    )

    assert other[0] == hookadapter.BLOCK
    assert "close-sessions" in other[2] and SESSION in other[2]


def test_the_claude_hooks_say_what_to_install_where_nothing_took_a_baseline(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)

    other = _main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))

    assert other[0] == hookadapter.BLOCK
    assert "install-hooks --agent grok" in other[2] and "grok plugin install" in other[2]


def test_the_claude_hooks_verify_again_once_the_plugin_is_removed_mid_session(
    tmp_path, monkeypatch, capsys
):
    # The binding outlives the plugin: removed, it judges no more turns.
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", _passing)
    installed = _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo)
    shutil.rmtree(installed)

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))

    assert claude[0] == hookadapter.BLOCK
    assert "no longer installed" in claude[2]


def _counting(calls, result=_passing):
    def run(*args):
        calls.append(args)
        return result(*args)
    return run


def _tampered(*_args):
    return VerificationResult(
        argv=(sys.executable, "-c", "pass"), exit_code=1, output="1 failed\n",
        tail=("1 failed",), timed_out=False, warning=None,
    )


def _stop_state(repo):
    binding = enrollment.load_binding(hookadapter.GROK_VENDOR, SESSION)
    stop = _payload("stop.json", repo)
    return Path(binding.state_dir), hookadapter._stop_key(stop), stop


def test_settings_hook_first_judges_once_and_the_plugin_stands_down(
    tmp_path, monkeypatch, capsys
):
    # Grok runs ~/.claude/settings.json's Stop before the plugin's.
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls, _tampered))
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)
    stop = _payload("stop.json", repo)

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], stop)
    plugin = _main(monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "Stop"], stop)

    assert claude[0] == hookadapter.BLOCK
    assert plugin == (hookadapter.ALLOW, "", "")
    assert len(calls) == 1


def test_plugin_first_judges_once_and_the_settings_hook_stands_down(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls, _tampered))
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)
    stop = _payload("stop.json", repo)

    plugin = _main(monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "Stop"], stop)
    claude = _main(monkeypatch, capsys, ["claude", "Stop"], stop)

    assert plugin[0] == hookadapter.BLOCK
    assert claude == (hookadapter.ALLOW, "", "")
    assert len(calls) == 1


def test_the_next_fire_of_a_held_stop_is_judged_again(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls))
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)

    _main(monkeypatch, capsys, ["claude", "Stop"], _payload("stop.json", repo))
    _main(monkeypatch, capsys, ["claude", "Stop"],
          _payload("stop.json", repo, timestamp="2026-10-13T02:29:00+00:00"))

    assert len(calls) == 2


def test_a_concurrent_handler_waits_for_the_claimants_verdict(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls))
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)
    state_dir, key, stop = _stop_state(repo)
    assert enrollment.claim_stop(state_dir, key)  # held by a live process
    timer = threading.Timer(0.5, enrollment.record_stop, (state_dir, key, 2))
    timer.start()
    try:
        claude = _main(monkeypatch, capsys, ["claude", "Stop"], stop)
    finally:
        timer.join()

    assert claude == (hookadapter.ALLOW, "", "")
    assert calls == []


def test_two_handlers_at_once_judge_one_stop_once(tmp_path, monkeypatch):
    # Grok runs them in turn; this holds should they ever run alongside.
    repo = _enroll(tmp_path, monkeypatch)
    stop = _payload("stop.json", repo)
    state_dir = tmp_path / "state"
    calls = []
    barrier = threading.Barrier(2)
    results = []

    def judge():
        calls.append(1)
        time.sleep(0.3)
        return hookadapter.HookResponse(hookadapter.BLOCK, stderr="held")

    class Binding:
        pass

    binding = Binding()
    binding.state_dir = str(state_dir)
    binding.repo = str(repo)
    monkeypatch.setattr(enrollment, "load_binding", lambda *_a: binding)

    def run():
        barrier.wait()
        results.append(hookadapter._judge_grok_stop_once(stop, judge))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(calls) == 1
    assert sorted(response.exit_code for response in results) == [
        hookadapter.ALLOW, hookadapter.BLOCK,
    ]


def test_a_claim_with_no_verdict_in_time_holds_the_stop(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls))
    monkeypatch.setattr(hookadapter, "_stop_wait_seconds", lambda _timeout: 0.3)
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)
    state_dir, key, stop = _stop_state(repo)
    assert enrollment.claim_stop(state_dir, key)  # live, and never answers

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], stop)

    assert claude[0] == hookadapter.BLOCK
    assert "no verdict in time" in claude[2]
    assert calls == []


@posix_only
def test_the_claude_hooks_take_over_a_stop_whose_plugin_handler_died(
    tmp_path, monkeypatch, capsys
):
    repo = _enroll(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(hookadapter, "run_verifier", _counting(calls))
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo, stop=False)
    state_dir, key, stop = _stop_state(repo)
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    enrollment.claim_stop(state_dir, key)
    (state_dir / "stops" / f"{key}.claim").write_text(dead.stdout.strip())

    claude = _main(monkeypatch, capsys, ["claude", "Stop"], stop)

    assert claude[0] == hookadapter.ALLOW
    assert len(calls) == 1


def test_a_new_prompt_clears_the_last_turns_claims(tmp_path, monkeypatch, capsys):
    repo = _enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", _passing)
    _install_grok_plugin()
    _plugin_turn(monkeypatch, capsys, repo)
    state_dir, key, _stop = _stop_state(repo)
    assert enrollment.stop_recorded(state_dir, key)

    _plugin_turn(monkeypatch, capsys, repo, stop=False)

    assert not enrollment.stop_recorded(state_dir, key)


def test_the_manifest_timeout_is_what_grok_applies():
    assert groksettings.manifest_timeout(ROOT) == claudesettings.HANDLER_TIMEOUT
    assert groksettings.manifest_timeout(ROOT / "nowhere") is None


def _enroll_long(tmp_path, monkeypatch):
    repo = _enroll(tmp_path, monkeypatch)
    policy = enrollment.load_policy(repo)
    long = claudesettings.HANDLER_TIMEOUT + 600
    enrollment.save_policy(enrollment.Policy(
        repo=policy.repo, verifier_argv=policy.verifier_argv, census=False,
        timeout=long - 15, hook_timeout=long,
    ))
    return repo


def test_the_plugin_fails_closed_where_its_timeout_is_short(tmp_path, monkeypatch, capsys):
    # Grok would kill the verifier mid-run, and a killed hook lets it through.
    repo = _enroll_long(tmp_path, monkeypatch)

    prompt = _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "UserPromptSubmit"],
        _payload("user_prompt_submit.json", repo),
    )
    stop = _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "Stop"], _payload("stop.json", repo),
    )
    closing = _main(
        monkeypatch, capsys, [groksettings.PLUGIN_VENDOR, "Stop"],
        _payload("stop_session_end.json", repo),
    )

    assert prompt[0] == hookadapter.BLOCK and "hook_timeout" in prompt[2]
    assert "install-hooks --agent grok" in prompt[2]
    assert stop[0] == hookadapter.BLOCK and "Nothing was verified" in stop[2]
    assert closing[0] == hookadapter.ALLOW
    assert enrollment.load_binding(groksettings.VENDOR, SESSION) is None


def test_status_reports_a_short_grok_plugin(tmp_path, monkeypatch):
    repo = _enroll_long(tmp_path, monkeypatch)
    installed = _install_grok_plugin()
    status = [sys.executable, str(ROOT / "theustad.py"), "status", "--repo", str(repo)]

    result = subprocess.run(status, capture_output=True, text=True, env=os.environ, check=False)

    assert f"GROK_PLUGIN short {installed}" in result.stdout


def test_a_malformed_grok_registry_is_not_an_install(monkeypatch):
    home = groksettings.grok_home()
    (home / "installed-plugins").mkdir(parents=True)
    (home / "installed-plugins" / "registry.json").write_text(json.dumps({
        "repos": {"a": {"path": 7, "plugins": {"theustad": {}}},
                  "b": {"path": "/x", "plugins": ["theustad"]}, "c": "x"},
    }))

    assert groksettings.plugin_paths() == []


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
    assert f"GROK_PLUGIN installed-unverified {installed}" in after.stdout
