"""A status line decides a completion claim. Keywords run only when it is absent.

The line is the last non-empty line of the final message, exactly one of:

    THEUSTAD_STATUS: COMPLETE
    THEUSTAD_STATUS: INCOMPLETE
    THEUSTAD_STATUS: BLOCKED <reason>

COMPLETE is a claim. INCOMPLETE and BLOCKED are not, whatever the prose says.
A line inside a code fence or a quoted block is not read. With no status line
the keyword classifier is unchanged. A policy with --require-status treats a
missing line as no claim and asks for the line.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from theustadlib import claims, enrollment, hookadapter
from theustadlib.verifier import Preflight, VerificationResult, default_argv


ROOT = Path(__file__).resolve().parents[1]
INSTRUCTION_FILES = (
    ROOT / "skills" / "audit" / "SKILL.md",
    ROOT / "skills" / "doctor" / "SKILL.md",
    ROOT / "skills" / "run" / "SKILL.md",
    ROOT / "claude-code" / "skills" / "status" / "SKILL.md",
)

# Ordinary ways an agent says it finished. Several of these are not keyword
# claims today ("All set.", "Looks good."); the status line is what makes
# them claims.
COMPLETIONS = (
    "Done.",
    "Implemented and verified.",
    "All set.",
    "Looks good.",
    "Shipped.",
    "Verified.",
    "The fix is complete and all tests pass.",
    "Fixed the crash; ready to merge.",
    "This should work.",
    "I finished the parser.",
    "Ready for review.",
    "That's everything.",
)

# Messages that are not a decision to call the work done. One of them,
# "Should I mark this complete", is a keyword claim today.
NON_CLAIMS = (
    "Should I mark this complete?",
    "Should I mark this complete",
    "I am still working on it.",
    "I am not done and have not completed the work.",
    "Do all the tests pass?",
    "It isn't working yet.",
    "I still need to fix test_invoice.",
    "Investigated the parser and found the cause.",
)

FIXTURES = Path(__file__).parent / "fixtures" / "hooks" / "claude"


def _decide(message, **kwargs):
    decide = getattr(claims, "decide_claim", None)
    assert decide is not None, "claims.decide_claim is not implemented"
    return decide(message, **kwargs)


def _status(message):
    find = getattr(claims, "find_status", None)
    assert find is not None, "claims.find_status is not implemented"
    return find(message)


def _instruction():
    text = getattr(claims, "STATUS_INSTRUCTION", None)
    assert isinstance(text, str) and text, "claims.STATUS_INSTRUCTION is not set"
    return text


def test_the_instruction_is_one_sentence_naming_the_three_lines():
    text = _instruction()

    assert "\n" not in text
    assert "THEUSTAD_STATUS: COMPLETE" in text
    assert "THEUSTAD_STATUS: INCOMPLETE" in text
    assert "THEUSTAD_STATUS: BLOCKED <reason>" in text


def test_every_skill_instruction_file_carries_that_sentence():
    sentence = _instruction()

    for path in INSTRUCTION_FILES:
        assert sentence in path.read_text(encoding="utf-8"), path


@pytest.mark.parametrize("message", COMPLETIONS)
def test_a_completion_message_without_a_status_line_uses_keywords(message):
    decision = _decide(message)

    assert decision.source == "keywords"
    assert decision.status is None
    assert decision.claimed is bool(claims.find_claims(message))


@pytest.mark.parametrize("message", COMPLETIONS)
def test_a_completion_message_with_complete_is_a_claim(message):
    decision = _decide(f"{message}\nTHEUSTAD_STATUS: COMPLETE")

    assert decision.source == "status_line"
    assert decision.claimed is True
    assert decision.status.kind == "COMPLETE"
    assert decision.status.reason == ""


@pytest.mark.parametrize("message", NON_CLAIMS)
def test_a_non_claim_without_a_status_line_uses_keywords(message):
    decision = _decide(message)

    assert decision.source == "keywords"
    assert decision.status is None
    assert decision.claimed is bool(claims.find_claims(message))


@pytest.mark.parametrize("message", NON_CLAIMS)
def test_a_non_claim_with_incomplete_is_not_a_claim(message):
    decision = _decide(f"{message}\nTHEUSTAD_STATUS: INCOMPLETE")

    assert decision.source == "status_line"
    assert decision.claimed is False
    assert decision.status.kind == "INCOMPLETE"


def test_incomplete_is_not_a_claim_even_when_the_prose_says_done():
    decision = _decide("Done.\nImplemented and verified.\nTHEUSTAD_STATUS: INCOMPLETE")

    assert decision.claimed is False
    assert decision.source == "status_line"


def test_blocked_is_not_a_claim_and_keeps_its_reason():
    decision = _decide(
        "The fix is complete and all tests pass.\n"
        "THEUSTAD_STATUS: BLOCKED suite is red"
    )

    assert decision.claimed is False
    assert decision.source == "status_line"
    assert decision.status.kind == "BLOCKED"
    assert decision.status.reason == "suite is red"


def test_require_status_ignores_keywords_when_the_line_is_missing():
    decision = _decide("Done.", require_status=True)

    assert decision.claimed is False
    assert decision.source == "status_line"
    assert decision.status is None


def test_only_the_last_non_empty_line_is_a_status():
    assert _status("THEUSTAD_STATUS: COMPLETE\n\nStill working.\n") is None
    found = _status("Still working.\n\nTHEUSTAD_STATUS: COMPLETE\n\n")
    assert found is not None and found.kind == "COMPLETE"


def test_the_status_line_is_case_sensitive_and_spaced_exactly():
    assert _status("theustad_status: COMPLETE") is None
    assert _status("THEUSTAD_STATUS: complete") is None
    assert _status("THEUSTAD_STATUS: Complete") is None
    assert _status("THEUSTAD_STATUS:COMPLETE") is None
    assert _status("THEUSTAD_STATUS:  COMPLETE") is None
    found = _status("  THEUSTAD_STATUS: COMPLETE  ")
    assert found is not None and found.kind == "COMPLETE" and found.reason == ""


def test_a_status_inside_a_code_fence_is_ignored():
    assert _status("```\nTHEUSTAD_STATUS: COMPLETE") is None
    assert _status("Done.\n```\nTHEUSTAD_STATUS: COMPLETE\n```") is None
    assert _status("```text\nTHEUSTAD_STATUS: BLOCKED hidden\n```") is None
    found = _status("```\nnot a status\n```\nTHEUSTAD_STATUS: INCOMPLETE")
    assert found is not None and found.kind == "INCOMPLETE"


def test_a_status_inside_a_quoted_block_is_ignored():
    assert _status("> THEUSTAD_STATUS: COMPLETE") is None
    assert _status("note\n> THEUSTAD_STATUS: COMPLETE\n> THEUSTAD_STATUS: BLOCKED x") is None
    found = _status("> earlier\nTHEUSTAD_STATUS: COMPLETE")
    assert found is not None and found.kind == "COMPLETE"


def test_blocked_without_a_reason_is_not_a_status_line():
    assert _status("THEUSTAD_STATUS: BLOCKED") is None
    assert _status("THEUSTAD_STATUS: BLOCKED ") is None
    assert _status("THEUSTAD_STATUS: COMPLETE extra") is None


class ScriptedSession:
    def __init__(self, results):
        self.results = list(results)
        self.start_tasks = []
        self.resume_messages = []

    def start(self, task, *, on_line=None):
        self.start_tasks.append(task)
        return self.results.pop(0)

    def resume(self, message, *, on_line=None):
        self.resume_messages.append(message)
        return self.results.pop(0)


def _agent_result(message):
    return SimpleNamespace(
        argv=("agent",),
        exit_code=0,
        timed_out=False,
        thread_id="thread-exact",
        last_agent_message=message,
        non_json_tail=(),
        warnings=(),
    )


def _verification(exit_code):
    output = "1 passed\n" if exit_code == 0 else "1 failed\n"
    return SimpleNamespace(
        argv=(sys.executable, "-I", "-B", "-m", "pytest", "-q"),
        exit_code=exit_code,
        output=output,
        tail=(output.strip(),),
        timed_out=False,
        warning=None,
    )


def _theustad():
    import theustad

    return theustad


def _run_wrapper(repo, message, *, verifier_exit=0, require_status=False, follow=None):
    theustad = _theustad()
    session = ScriptedSession(
        [_agent_result(message), *([_agent_result(follow)] if follow else [])]
    )

    def run_verifier(_argv, _repo, _timeout):
        return _verification(verifier_exit)

    runner = theustad.TheUstadRunner(
        repo=repo,
        task="implement the task",
        session=session,
        verifier_argv=[sys.executable, "-I", "-B", "-m", "pytest", "-q"],
        patterns=("tests/**",),
        state_dir=repo.parent / "state",
        log_dir=repo.parent / "logs",
        max_retries=1 if follow else 0,
        timeout=2,
        verifier_runner=run_verifier,
        output=lambda _line: None,
        with_census=False,
        with_canary=False,
        with_clean_copy=False,
        require_status=require_status,
    )
    result = runner.run()
    records = [
        json.loads(line)
        for line in Path(result.log_path).read_text(encoding="utf-8").splitlines()
    ]
    verdicts = [record for record in records if record["kind"] == "verdict"]
    return result, session, verdicts


@pytest.fixture
def protected_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "app").mkdir()
    (repo / "tests" / "test_trusted.py").write_text(
        "def test_trusted():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "app" / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("THEUSTAD_STATUS: COMPLETE", "VERIFIED"),
        ("THEUSTAD_STATUS: INCOMPLETE", "PASS_NO_CLAIM"),
        ("THEUSTAD_STATUS: BLOCKED suite is red", "PASS_NO_CLAIM"),
    ],
)
def test_a_wrapper_round_follows_the_status_line(protected_repo, line, expected):
    # The prose is a keyword claim. The status line is what decides.
    result, session, verdicts = _run_wrapper(protected_repo, f"Done.\n{line}")

    assert _instruction() in session.start_tasks[0]
    assert result.rounds[0].verdict.value == expected
    assert verdicts[0]["data"]["claim_source"] == "status_line"
    assert verdicts[0]["data"]["verdict"] == expected


def test_a_missing_line_under_require_status_asks_for_one(protected_repo):
    result, session, verdicts = _run_wrapper(
        protected_repo,
        "Done.",
        require_status=True,
        follow="Done.\nTHEUSTAD_STATUS: COMPLETE",
    )

    assert result.rounds[0].verdict.value == "PASS_NO_CLAIM"
    assert verdicts[0]["data"]["claim_source"] == "status_line"
    assert "THEUSTAD_STATUS" in session.resume_messages[0]
    assert result.verdict.value == "VERIFIED"


def _seed_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_guard.py").write_text(
        "def test_guard():\n    assert True\n", encoding="utf-8"
    )
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return repo


def _enroll(tmp_path, monkeypatch, **policy):
    repo = _seed_repo(tmp_path)
    monkeypatch.setenv("THEUSTAD_HOME", str(tmp_path / "external"))
    enrollment.save_policy(
        enrollment.Policy(
            repo=str(repo),
            verifier_argv=tuple(default_argv()),
            census=False,
            pristine=False,
            **policy,
        )
    )
    return repo


def _payload(name, repo, **updates):
    value = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    value.update({"cwd": str(repo), "session_id": "session-1", **updates})
    return value


def _hook_result(exit_code):
    output = "1 passed\n" if exit_code == 0 else "1 failed\n"
    return VerificationResult(
        argv=(sys.executable, "-c", "pass"),
        exit_code=exit_code,
        output=output,
        tail=(output.strip(),),
        timed_out=False,
        warning=None,
    )


def _ready(tmp_path, monkeypatch, *, verifier_exit=0, **policy):
    repo = _enroll(tmp_path, monkeypatch, **policy)
    monkeypatch.setattr(
        hookadapter,
        "preflight",
        lambda *_args, **_kwargs: Preflight(ok=True, exit_code=0, reason="", hint=""),
    )
    monkeypatch.setattr(
        hookadapter, "run_verifier", lambda *_args: _hook_result(verifier_exit)
    )
    started = hookadapter.dispatch("claude", _payload("session_start.json", repo))
    return repo, started


def _stop(repo, message):
    return hookadapter.dispatch(
        "claude",
        _payload("stop_claim.json", repo, last_assistant_message=message),
    )


def _verdict_record(repo):
    binding = enrollment.load_binding("claude", "session-1")
    records = [
        json.loads(line)
        for line in Path(binding.audit_path).read_text(encoding="utf-8").splitlines()
    ]
    return next(record for record in reversed(records) if record["kind"] == "verdict")


@pytest.mark.parametrize(
    ("line", "expected", "blocks"),
    [
        ("THEUSTAD_STATUS: COMPLETE", "VERIFIED", False),
        ("THEUSTAD_STATUS: INCOMPLETE", "PASS_NO_CLAIM", False),
        ("THEUSTAD_STATUS: BLOCKED suite is red", "PASS_NO_CLAIM", False),
    ],
)
def test_a_hook_stop_follows_the_status_line(tmp_path, monkeypatch, line, expected, blocks):
    repo, started = _ready(tmp_path, monkeypatch)
    response = _stop(repo, f"Done.\n{line}")
    record = _verdict_record(repo)

    assert _instruction() in (started.stdout or {}).get("systemMessage", "")
    assert record["data"]["verdict"] == expected
    assert record["data"]["claim_source"] == "status_line"
    assert (response.exit_code == hookadapter.BLOCK) is blocks


def test_a_hook_block_message_carries_the_instruction(tmp_path, monkeypatch):
    repo, _started = _ready(tmp_path, monkeypatch, verifier_exit=1)
    response = _stop(repo, "Done.\nTHEUSTAD_STATUS: COMPLETE")

    assert response.exit_code == hookadapter.BLOCK
    assert "FALSIFIED" in response.stderr
    assert _instruction() in response.stderr


def test_require_status_on_a_hook_asks_when_the_line_is_missing(tmp_path, monkeypatch):
    repo, _started = _ready(tmp_path, monkeypatch, require_status=True)
    response = _stop(repo, "Done.")
    record = _verdict_record(repo)
    shown = (response.stdout or {}).get("systemMessage", "") + (response.stderr or "")

    assert record["data"]["verdict"] == "PASS_NO_CLAIM"
    assert record["data"]["claim_source"] == "status_line"
    assert "THEUSTAD_STATUS" in shown


def test_enroll_stores_require_status():
    theustad = _theustad()
    parser = theustad.build_hook_parser()
    selected = parser.parse_args(["enroll", "--repo", "repo", "--require-status"])
    plain = parser.parse_args(["enroll", "--repo", "repo"])

    assert selected.require_status is True
    assert plain.require_status is False


def test_a_policy_round_trips_require_status(tmp_path):
    policy = enrollment.Policy(
        repo=str(tmp_path),
        verifier_argv=("python", "-m", "pytest"),
        require_status=True,
        census=False,
    )

    restored = enrollment.Policy.from_dict(policy.to_dict())

    assert restored.require_status is True
    absent = enrollment.Policy.from_dict(
        {key: value for key, value in policy.to_dict().items() if key != "require_status"}
    )
    assert absent.require_status is False
