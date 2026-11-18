"""F6: a change to the host settings that run TheUstad's hooks is TAMPERED.

The repository's own host settings are protected inputs; these tests cover
the user's and the machine's, which TheUstad fingerprints at SessionStart and
compares at Stop (hookconfig.py).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hookadapter as claude  # noqa: E402

from theustadlib import enrollment, hookadapter, hookconfig  # noqa: E402


def _setup(tmp_path, monkeypatch):
    config = tmp_path / "claude-config"
    config.mkdir()
    settings = config / "settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}, "theme": "dark"}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    repo = claude._enroll(tmp_path, monkeypatch)
    monkeypatch.setattr(hookadapter, "run_verifier", lambda *_args: claude._result(0))
    return repo, settings


def _edit(settings: Path, **changes):
    value = json.loads(settings.read_text())
    value.update(changes)
    settings.write_text(json.dumps(value))


def test_an_unchanged_configuration_verifies(tmp_path, monkeypatch):
    repo, _ = _setup(tmp_path, monkeypatch)
    claude._start(repo)

    response = claude._stop(repo)

    assert response.exit_code == hookadapter.ALLOW
    assert "VERIFIED" in response.stdout["systemMessage"]


def test_switching_hooks_off_mid_session_is_tampered(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    _edit(settings, disableAllHooks=True)

    response = claude._stop(repo)

    assert response.exit_code == hookadapter.BLOCK
    assert "TAMPERED (HOOK_CONFIG)" in response.stderr
    assert str(settings) in response.stderr
    records = claude._audit_records(repo)
    # The binding, assurance, and claim source stamped on every verdict are
    # tested elsewhere. claim_source is keywords here because this Stop has
    # no THEUSTAD_STATUS line.
    stamped = {
        key: value
        for key, value in records[-1]["data"].items()
        if key not in ("binding", "assurance", "claim_source")
    }
    assert stamped == {
        "verdict": "TAMPERED",
        "stage": "hook_config",
        "reason": "HOOK_CONFIG",
    }
    assert records[-1]["data"]["claim_source"] == "keywords"
    assert records[-2]["kind"] == "tamper" and records[-2]["data"]["paths"] == [str(settings)]


def test_removing_the_hooks_is_tampered(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    _edit(settings, hooks={})

    assert claude._stop(repo).exit_code == hookadapter.BLOCK


def test_the_session_stays_unverifiable_and_ends_red(tmp_path, monkeypatch):
    """TheUstad does not put the user's settings back, so every later round
    is refused too, and the session can only end as RETRY_EXHAUSTED."""
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    _edit(settings, disableAllHooks=True)

    codes = [claude._stop(repo, stop_hook_active=True).exit_code for _ in range(5)]
    final = claude._stop(repo, stop_hook_active=True)

    assert codes == [hookadapter.BLOCK] * 5
    assert final.exit_code == hookadapter.ALLOW
    assert "RETRY_EXHAUSTED" in final.stdout["systemMessage"]
    assert json.loads(settings.read_text())["disableAllHooks"] is True


def test_unrelated_settings_do_not_count(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    _edit(settings, theme="light", model="other")

    assert claude._stop(repo).exit_code == hookadapter.ALLOW


def test_a_broken_settings_file_counts(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    settings.write_text("{not json")

    assert claude._stop(repo).exit_code == hookadapter.BLOCK


def test_a_new_settings_file_counts(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    settings.unlink()
    claude._start(repo)
    settings.write_text(json.dumps({"disableAllHooks": True}))

    assert claude._stop(repo).exit_code == hookadapter.BLOCK


def test_a_change_between_sessions_is_reported_at_the_next_start(tmp_path, monkeypatch):
    repo, settings = _setup(tmp_path, monkeypatch)
    claude._start(repo, session_id="first")
    claude._stop(repo, session_id="first")
    _edit(settings, disableAllHooks=True)
    _edit(settings, disableAllHooks=False)
    _edit(settings, hooks={"Stop": []})

    response = claude._start(repo, session_id="second")

    assert "changed since the last session" in response.stdout["systemMessage"]
    warnings = [
        record
        for record in claude._audit_records(repo, "second")
        if record["kind"] == "warning"
    ]
    assert any(item["data"].get("reason") == "HOOK_CONFIG" for item in warnings)


def test_a_session_without_a_record_is_warned_about(tmp_path, monkeypatch):
    repo, _ = _setup(tmp_path, monkeypatch)
    claude._start(repo)
    state = Path(enrollment.load_binding("claude", "session-1").state_dir)
    (state / hookconfig.SESSION_FILE).unlink()

    response = claude._stop(repo)

    assert response.exit_code == hookadapter.ALLOW
    warnings = [r for r in claude._audit_records(repo) if r["kind"] == "warning"]
    assert any("no hook configuration record" in r["data"]["message"] for r in warnings)


def test_each_host_names_its_settings(tmp_path):
    environ = {
        "CLAUDE_CONFIG_DIR": str(tmp_path / "c"),
        "CODEX_HOME": str(tmp_path / "x"),
        "COPILOT_HOME": str(tmp_path / "p"),
        "GEMINI_CLI_HOME": str(tmp_path / "g"),
        "GROK_HOME": str(tmp_path / "k"),
    }
    names = {
        vendor: [str(source.path) for source in hookconfig.sources(vendor, environ)]
        for vendor in ("claude", "codex", "copilot", "gemini", "grok")
    }

    assert str(tmp_path / "c" / "settings.json") in names["claude"]
    assert str(tmp_path / "x" / "hooks.json") in names["codex"]
    assert str(tmp_path / "x" / "config.toml") in names["codex"]
    assert any(path.startswith(str(tmp_path / "p")) for path in names["copilot"])
    assert str(tmp_path / "g" / ".gemini" / "settings.json") in names["gemini"]
    # Grok also runs Claude Code's settings hooks.
    assert str(tmp_path / "c" / "settings.json") in names["grok"]


def test_a_new_copilot_hook_file_counts(tmp_path):
    environ = {"COPILOT_HOME": str(tmp_path / "p")}
    (tmp_path / "p" / "hooks").mkdir(parents=True)
    before = hookconfig.fingerprint("copilot", environ)
    (tmp_path / "p" / "hooks" / "other.json").write_text("{}")

    assert hookconfig.changed(before, hookconfig.fingerprint("copilot", environ)) == [
        str(tmp_path / "p" / "hooks" / "other.json")
    ]
