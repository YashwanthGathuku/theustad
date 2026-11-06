"""F5: every hook verdict says how far it can be trusted.

TheUstad's state lives in the agent's own OS account, so its guarantees
hold only when the host keeps the agent out of that state.  Each verdict is
stamped FULL only with evidence of that (Claude Code's sandbox and
permission settings) and with all of TheUstad's own protections armed;
otherwise DEGRADED, with every missing piece named.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hook_census as hooks  # noqa: E402
import test_pristine as clean  # noqa: E402

from theustadlib import assurance  # noqa: E402

posix_only = pytest.mark.skipif(os.name != "posix", reason="Claude Code's sandbox is POSIX only")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home directory with TheUstad's state in its default place."""
    root = tmp_path / "home"
    (root / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("THEUSTAD_SIGNING_KEY", raising=False)
    monkeypatch.setenv("THEUSTAD_HOME", str(root / ".theustad"))
    return root


def _settings(home: Path, value: dict) -> None:
    (home / ".claude" / "settings.json").write_text(json.dumps(value), encoding="utf-8")


def _reasons(home: Path, mode: str | None = "default") -> list[str]:
    repo = home.parent / "repo"
    repo.mkdir(exist_ok=True)
    return assurance.claude_isolation(repo, mode)


@posix_only
def test_with_no_settings_every_gap_is_named(home):
    reasons = _reasons(home)

    assert any("sandbox is not enabled" in reason for reason in reasons)
    assert any("file tools can edit TheUstad's state" in reason for reason in reasons)
    assert any("signing key can be read" in reason for reason in reasons)


@posix_only
def test_the_recommended_settings_are_enough(home):
    _settings(home, assurance.recommended_settings())

    assert _reasons(home) == []
    assert assurance.recommended_settings()["permissions"]["deny"] == [
        "Edit(~/.theustad/**)",
        "Read(~/.theustad/keys/**)",
    ]


@posix_only
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda s: s["sandbox"].pop("allowUnsandboxedCommands"), "retried outside the sandbox"),
        (lambda s: s["sandbox"].pop("failIfUnavailable"), "silently be unavailable"),
        (lambda s: s["sandbox"].update(excludedCommands=["docker *"]), "excludedCommands"),
        (lambda s: s["sandbox"].update(filesystem={"disabled": True}), "filesystem isolation"),
        (
            # Edit deny rules also feed the sandbox's denyWrite, so the allow
            # only opens the state once the deny is gone.
            lambda s: (
                s["sandbox"].update(filesystem={"allowWrite": ["~/.theustad"]}),
                s["permissions"]["deny"].pop(0),
            ),
            "may write TheUstad's state",
        ),
        (
            lambda s: s["sandbox"].update(
                filesystem={"allowRead": ["~/.theustad/keys/audit_signing.key"]}
            ),
            "signing key can be read",
        ),
        (lambda s: s["permissions"]["deny"].pop(0), "file tools can edit"),
        (lambda s: s["permissions"].update(allow=["Edit(~/**/x)"]), "wildcard"),
    ],
)
def test_each_missing_piece_degrades(home, change, expected):
    settings = assurance.recommended_settings()
    change(settings)
    _settings(home, settings)

    reasons = _reasons(home)

    assert any(expected in reason for reason in reasons), reasons


@posix_only
def test_a_deny_rule_holds_inside_an_allowed_write(home):
    settings = assurance.recommended_settings()
    settings["sandbox"]["filesystem"] = {"allowWrite": ["~/"]}
    _settings(home, settings)

    assert _reasons(home) == []


@posix_only
def test_bypass_permissions_degrades(home):
    _settings(home, assurance.recommended_settings())

    assert _reasons(home, "bypassPermissions") == ["the session runs in bypassPermissions mode"]


@posix_only
def test_project_local_rules_count(home):
    settings = assurance.recommended_settings()
    rules = settings.pop("permissions")
    _settings(home, settings)
    repo = home.parent / "repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": rules}))

    assert assurance.claude_isolation(repo, "default") == []


def test_other_hosts_are_not_assessed_yet(tmp_path):
    assert assurance.host_isolation("codex", tmp_path, None) == [
        "TheUstad does not assess codex's isolation yet"
    ]


def test_the_level_and_its_line():
    assert assurance.judge([]).to_json() == {"level": "FULL", "reasons": []}
    degraded = assurance.judge(["a", "b", "a", "c", "d"])
    assert degraded.level == "DEGRADED" and degraded.reasons == ("a", "b", "c", "d")
    assert degraded.line() == "ASSURANCE DEGRADED: a; b; c; and 1 more (see `theustad.py status`)"
    assert assurance.protections(
        {"census": True, "canary": True, "pristine": False, "environment": True, "signed": True}
    ) == ["the verifier runs in the working tree, not a clean copy"]


# --- hook mode --------------------------------------------------------------------


def _verdict(session):
    return [entry for entry in session.audit() if entry["kind"] == "verdict"][-1]


def test_a_hook_verdict_is_stamped_degraded_with_its_reasons(tmp_path):
    session = hooks._Session(tmp_path)  # not a git tree: no clean copy

    response = session.stop(hooks.HONEST)

    assert response.returncode == 0, response.stderr
    stamped = _verdict(session)["data"]["assurance"]
    assert stamped["level"] == "DEGRADED"
    assert "the verifier runs in the working tree, not a clean copy" in stamped["reasons"]
    assert "ASSURANCE DEGRADED" in json.loads(response.stdout)["systemMessage"]


@posix_only
def test_a_fully_isolated_session_is_stamped_full(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    env = {
        "HOME": str(home),
        "THEUSTAD_HOME": str(home / ".theustad"),
    }
    previous = {key: os.environ.get(key) for key in (*env, "CLAUDE_CONFIG_DIR", "THEUSTAD_SIGNING_KEY")}
    os.environ.update(env)
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    os.environ.pop("THEUSTAD_SIGNING_KEY", None)
    try:
        _settings(home, assurance.recommended_settings())
        session = clean._GitSession(tmp_path, home=home / ".theustad")

        response = session.stop(hooks.HONEST)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    assert response.returncode == 0, response.stderr
    stamped = _verdict(session)["data"]["assurance"]
    assert stamped == {"level": "FULL", "reasons": []}, stamped
    assert "ASSURANCE FULL" in json.loads(response.stdout)["systemMessage"]


# --- anchors ----------------------------------------------------------------------


def test_an_anchor_catches_a_chain_cut_short(tmp_path):
    """Unsigned, a chain cut at the end still verifies; the anchor kept
    elsewhere is what shows the records that went missing."""
    session = hooks._Session(tmp_path, "--no-signing")
    session.stop(hooks.HONEST)
    anchored = session._run("anchor", "--repo", str(session.repo))
    assert anchored.returncode == 0, anchored.stderr
    kept = tmp_path / "anchors.jsonl"
    kept.write_text(anchored.stdout)
    assert session._run(
        "verify-chain", "--repo", str(session.repo), "--anchor", str(kept)
    ).returncode == 0

    log = next(session.home.rglob("*.jsonl"))
    log.write_text("".join(log.read_text().splitlines(keepends=True)[:-2]))

    assert session.chain_is_valid()
    checked = session._run("verify-chain", "--repo", str(session.repo), "--anchor", str(kept))
    assert checked.returncode == 2
    assert "ANCHOR" in checked.stderr and "cut short" in checked.stderr
