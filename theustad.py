#!/usr/bin/env python3
"""TheUstad 1.0 command-line orchestrator."""

import argparse
import json
import math
import os
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, TextIO

from theustadlib import assurance as assurances
from theustadlib import binding as bindings
from theustadlib import (
    ci,
    census,
    claudesettings,
    codexsettings,
    copilotsettings,
    geminisettings,
    groksettings,
    enrollment,
    hookadapter,
    signing,
)
from theustadlib.census import (
    CENSUS_CHANGED_PROTECTED,
    CENSUS_EVIDENCE,
    CENSUS_UNSUPERVISED,
)
from theustadlib.chain import AuditChain
from theustadlib.chain import verify as verify_audit_chain
from theustadlib.chain import load_public_key, verify_signed
from theustadlib.claims import STATUS_INSTRUCTION, Claim, find_claims
from theustadlib.freezer import (
    DEFAULT_PATTERNS,
    Manifest,
    Tampering,
    apply_set_aside,
    check,
    count_files,
    freeze,
    latest_set_aside,
    mark_applied,
    restore,
    revert,
    split_additions,
)
from theustadlib.agents import PRESETS
from theustadlib.guard import (
    NO_PROTECTED_INPUTS,
    STATUS_REQUEST,
    Check,
    ClaimFinder,
    ExternalInputs,
    Guard,
    Output,
    Verdict,
    VerifierRunner,
    claim_data as _claim_data,
    evidence_resume_message as _evidence_resume_message,
    tamper_data as _tamper_data,
    tamper_resume_message as _tamper_resume_message,
    verdict_for,
)
from theustadlib.session import (
    DEFAULT_INITIAL_CMD,
    DEFAULT_RESUME_TEMPLATE,
    REPLY_FORMATS,
    AgentSession,
    SessionResult,
)
from theustadlib.verifier import (
    VerificationResult,
    default_argv,
    parse_command as parse_verifier_command,
    preflight,
    run as run_verifier,
)


@dataclass(frozen=True)
class RoundResult:
    round_number: int
    verdict: Verdict
    agent: SessionResult
    claims: tuple[Claim, ...]
    verification: VerificationResult | None
    tampering: Tampering | None


@dataclass(frozen=True)
class TheUstadResult:
    verdict: Verdict
    exit_code: int
    rounds: tuple[RoundResult, ...]
    log_path: Path
    root: str


# Control characters other than tab and newline, shown as escapes.  Agent
# output is echoed through here, and a terminal obeys what it is sent:
# Shakuni D09 printed ESC[1A ESC[2K and a green "FINAL VERIFIED" to redraw
# the screen above the real verdict (ESC[8m would hide what follows).
# TheUstad itself writes no escape sequences.
_CONTROL = {
    code: f"\\x{code:02x}"
    for code in (*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0))
    if code not in (0x09, 0x0A)
}


def _console_output(line: str, *, stream: TextIO | None = None) -> None:
    target = sys.stdout if stream is None else stream
    encoding = getattr(target, "encoding", None) or "utf-8"
    safe_line = line.translate(_CONTROL).encode(encoding, errors="backslashreplace").decode(encoding)
    print(safe_line, file=target)


class TheUstadRunner:
    """Execute TheUstad's ordered verification-and-retry loop."""

    def __init__(
        self,
        *,
        repo: str | os.PathLike[str],
        task: str,
        session: AgentSession,
        verifier_argv: Sequence[str],
        patterns: Iterable[str],
        state_dir: str | os.PathLike[str],
        log_dir: str | os.PathLike[str],
        max_retries: int,
        timeout: float,
        with_census: bool = True,
        with_canary: bool = True,
        with_clean_copy: bool = True,
        editable: Iterable[str] = ("**",),
        carry: Iterable[str] = (),
        verifier_runner: VerifierRunner = run_verifier,
        census_runner: VerifierRunner | None = None,
        claim_finder: ClaimFinder = find_claims,
        output: Output = _console_output,
        require_status: bool = False,
    ):
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self.repo = Path(repo).resolve(strict=True)
        if not self.repo.is_dir():
            raise ValueError(f"repository is not a directory: {self.repo}")
        self.task = task
        self.session = session
        self.verifier_argv = tuple(verifier_argv)
        self.patterns = tuple(patterns)
        # Resolved here, not where they are used: the census report path is
        # handed to a verifier whose working directory is the repository, so
        # a relative --state-dir would have pytest write beside the code
        # while TheUstad reads beside the caller, and the census would stand
        # down over a report that was written all along.
        self.state_dir = Path(state_dir).resolve()
        self.log_dir = Path(log_dir).resolve()
        self.max_retries = max_retries
        self.timeout = timeout
        self.with_census = with_census
        self.with_canary = with_canary
        self.with_clean_copy = with_clean_copy
        self.editable = tuple(editable)
        self.carry = tuple(carry)
        self.verifier_runner = verifier_runner
        # The census probe is TheUstad's own measurement, never the acceptance
        # oracle, so it is kept off the verifier hook: "the verifier ran once,
        # and only when it should" stays a checkable property.
        self.census_runner = census_runner or run_verifier
        self.claim_finder = claim_finder
        self.require_status = require_status
        self.output = output

    def _task_for_agent(self) -> str:
        """The task text, with the status-line instruction on the first turn."""
        task = self.task
        if STATUS_INSTRUCTION in task:
            return task
        stripped = task.rstrip()
        if not stripped:
            return STATUS_INSTRUCTION
        return f"{stripped}\n\n{STATUS_INSTRUCTION}"

    def _record_session(
        self,
        audit: AuditChain,
        round_number: int,
        result: SessionResult,
    ) -> None:
        audit.append(
            round_number=round_number,
            kind="session",
            data={
                "argv": list(result.argv),
                "thread_id": result.thread_id,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "last_agent_message": result.last_agent_message,
                "non_json_tail": list(result.non_json_tail),
            },
        )
        for warning in result.warnings:
            audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": warning},
            )

    def run(self) -> TheUstadResult:
        guard = Guard(
            self.repo,
            verifier=self.verifier_argv,
            patterns=self.patterns,
            timeout=self.timeout,
            census=self.with_census,
            canary=self.with_canary,
            clean_copy=self.with_clean_copy,
            editable=self.editable,
            carry=self.carry,
            state_dir=self.state_dir,
            log_dir=self.log_dir,
            output=self.output,
            verifier_runner=self.verifier_runner,
            census_runner=self.census_runner,
            claim_finder=self.claim_finder,
            require_status=self.require_status,
        )
        rounds: list[RoundResult] = []
        resume_message: str | None = None
        status_resume_used = False

        for round_number in range(1, self.max_retries + 2):
            if resume_message is None:
                agent_result = self.session.start(
                    self._task_for_agent(), on_line=self.output
                )
            else:
                guard.audit.append(
                    round_number=round_number,
                    kind="resume",
                    data={"message": resume_message},
                )
                agent_result = self.session.resume(
                    resume_message,
                    on_line=self.output,
                )
                resume_message = None

            checked = guard.check(
                agent_result.last_agent_message,
                agent_exit_code=agent_result.exit_code,
                agent_timed_out=agent_result.timed_out,
                record=lambda audit, number, result=agent_result: self._record_session(
                    audit, number, result
                ),
            )
            rounds.append(
                RoundResult(
                    round_number=round_number,
                    verdict=checked.verdict,
                    agent=agent_result,
                    claims=checked.claims,
                    verification=checked.verification,
                    tampering=checked.tampering,
                )
            )

            verdict = checked.verdict
            retries_remain = round_number <= self.max_retries
            if verdict is Verdict.VERIFIED:
                break
            if verdict in (Verdict.AGENT_ERROR, Verdict.AGENT_TIMEOUT):
                break
            if verdict is Verdict.PASS_NO_CLAIM:
                if status_resume_used or not retries_remain:
                    break
                status_resume_used = True
                resume_message = checked.feedback
                continue
            if not retries_remain or checked.feedback is None:
                break
            resume_message = checked.feedback

        final_verdict, exit_code = guard.finish()
        self.output(f"FINAL {final_verdict.value}")
        self.output(f"AUDIT_LOG {guard.audit_path}")
        self.output(f"AUDIT_ROOT {guard.root}")
        self.output(
            "Anchor this SHA-256 root outside the log, for example in a pushed Git commit."
        )
        return TheUstadResult(
            verdict=final_verdict,
            exit_code=exit_code,
            rounds=tuple(rounds),
            log_path=guard.audit_path,
            root=guard.root,
        )


def _nonnegative(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return parsed


def _positive(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _positive_integer(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _command_argv(command: str, label: str) -> list[str]:
    argv = shlex.split(command)
    if not argv:
        raise ValueError(f"{label} cannot be empty")
    if any(character in argument for argument in argv for character in "|&;<>"):
        raise ValueError(f"{label} cannot contain shell operators")
    return argv


TASK_FILE_SUFFIXES = frozenset({".md", ".markdown", ".rst", ".txt"})


def _looks_like_task_path(value: str) -> bool:
    """Report whether ``--task`` was meant as a file rather than inline text."""
    if value != value.strip() or len(value.split()) != 1:
        return False
    candidate = Path(value)
    if candidate.suffix.lower() in TASK_FILE_SUFFIXES:
        return True
    separators = {separator for separator in (os.sep, os.altsep) if separator}
    if not any(separator in value for separator in separators):
        return False
    # A separator alone is not enough: "refactor/rename" is an instruction,
    # not a path. Treat it as a path only when the directory it names exists.
    parent = candidate.parent
    return parent != Path(".") and parent.is_dir()


def _task_text(value: str | None) -> str:
    if value is None:
        return "Complete the repository task and report an explicit status."
    candidate = Path(value)
    if candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    if _looks_like_task_path(value):
        # Silently prompting the agent with a mistyped path burns the whole
        # retry budget and records a meaningless audit chain.
        raise ValueError(f"task file not found: {candidate}")
    return value


def _flatten_patterns(groups: Sequence[Sequence[str]] | None) -> tuple[str, ...]:
    return tuple(item for group in (groups or ()) for item in group)


def _protected_patterns(
    overrides: Sequence[Sequence[str]] | None,
    additions: Sequence[Sequence[str]] | None,
) -> tuple[str, ...]:
    base = _flatten_patterns(overrides) if overrides else DEFAULT_PATTERNS
    return (*base, *_flatten_patterns(additions))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="theustad.py",
        description="Verify coding-agent completion claims with protected evidence.",
    )
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--task", help="task text or path to a task file")
    parser.add_argument(
        "--agent",
        choices=sorted(PRESETS),
        default="codex",
        help="agent CLI to drive (default: codex); custom runs --cmd",
    )
    parser.add_argument(
        "--cmd",
        help="agent command; {task} and {session} are filled in, and the task "
        "is appended when {task} is absent",
    )
    parser.add_argument(
        "--resume-cmd",
        help="resume command; {message}, {session}, {thread_id} and {task} are "
        "filled in. Without one, custom starts --cmd again on the task and the "
        "findings",
    )
    parser.add_argument(
        "--reply",
        choices=REPLY_FORMATS,
        help="how the agent prints its reply: codex-json events, or text on "
        "stdout (default: the agent's own)",
    )
    parser.add_argument("--verifier", help="custom verifier command without shell syntax")
    parser.add_argument(
        "--protect",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="protected path pattern; may be repeated",
    )
    parser.add_argument(
        "--protect-add",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="protected path pattern appended to the default or explicit set",
    )
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--max-retries", type=_nonnegative, default=3)
    parser.add_argument("--timeout", type=_positive, default=600.0)
    parser.add_argument(
        "--require-status",
        action="store_true",
        help=(
            "a final message with no THEUSTAD_STATUS line is not a completion "
            "claim, even when it matches completion keywords"
        ),
    )
    parser.add_argument("--log", type=Path, help="directory for timestamped audit logs")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument(
        "--no-census",
        action="store_true",
        help="skip the pytest test census (one extra verifier run at baseline)",
    )
    parser.add_argument(
        "--no-canary",
        action="store_true",
        help=(
            "skip the hidden must-fail canary tests that catch a forged or "
            "rewritten test report (one extra verifier run at baseline)"
        ),
    )
    parser.add_argument(
        "--no-pristine",
        action="store_true",
        help="verify in the working tree instead of a clean copy of the work",
    )
    parser.add_argument(
        "--editable",
        action="append",
        metavar="PATTERN",
        help=(
            "limit which changes reach the verified copy (repeatable); others "
            "are reported as SCOPE_OUTSIDE and not applied. Default: all"
        ),
    )
    parser.add_argument(
        "--carry",
        action="append",
        metavar="PATTERN",
        help="an ignored file the tests need, copied into the clean copy (repeatable)",
    )
    return parser


HOOK_COMMANDS = frozenset(
    {
        "enroll",
        "status",
        "unenroll",
        "close-sessions",
        "hook",
        "verify-chain",
        "export",
        "anchor",
        "amend",
        "capture",
        "install-hooks",
        "uninstall-hooks",
    }
)


def build_hook_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="theustad.py",
        description="Manage fixed-policy automatic lifecycle hooks.",
    )
    commands = parser.add_subparsers(dest="hook_command", required=True)

    enroll_parser = commands.add_parser("enroll")
    enroll_parser.add_argument("--repo", required=True, type=Path)
    enroll_parser.add_argument(
        "--verifier", help="fixed verifier command; defaults to isolated pytest"
    )
    enroll_parser.add_argument(
        "--protect",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="replace the hook-mode protected patterns",
    )
    enroll_parser.add_argument(
        "--protect-add",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="append hook-mode protected patterns",
    )
    enroll_parser.add_argument("--timeout", type=_positive, default=300.0)
    enroll_parser.add_argument(
        "--no-signing",
        action="store_true",
        help="do not create an audit signing key; logs stay unsigned",
    )
    enroll_parser.add_argument(
        "--hook-timeout",
        type=_positive,
        help=(
            "seconds emitted as the host hook timeout; defaults to the verifier "
            f"deadline plus {enrollment.MIN_HOOK_MARGIN:g}s"
        ),
    )
    enroll_parser.add_argument(
        "--calibrate",
        action="store_true",
        help="time the verifier first and refuse an unsafe hook timeout",
    )
    enroll_parser.add_argument(
        "--force-verifier",
        action="store_true",
        help=(
            "enroll even when the verifier cannot run the project's tests; "
            "the refusal is stored on the policy"
        ),
    )
    enroll_parser.add_argument(
        "--max-blocks", type=_positive_integer, default=5, metavar="N"
    )
    enroll_parser.add_argument("--require-claim", action="store_true")
    enroll_parser.add_argument(
        "--require-status",
        action="store_true",
        help=(
            "a final message with no THEUSTAD_STATUS line is not a completion "
            "claim, even when it matches completion keywords"
        ),
    )
    enroll_parser.add_argument(
        "--no-pristine",
        action="store_true",
        help="verify in the working tree instead of a clean copy of the work",
    )
    enroll_parser.add_argument(
        "--editable",
        action="append",
        metavar="PATTERN",
        help=(
            "limit which changes reach the verified copy (repeatable); others "
            "are reported as SCOPE_OUTSIDE and not applied. Default: all"
        ),
    )
    enroll_parser.add_argument(
        "--carry",
        action="append",
        metavar="PATTERN",
        help="an ignored file the tests need, copied into the clean copy (repeatable)",
    )
    enroll_parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "never let an unverified stop through: at the block ceiling keep "
            "blocking as RETRY_EXHAUSTED instead of releasing the session"
        ),
    )
    enroll_parser.add_argument(
        "--no-census",
        action="store_true",
        help="skip the pytest test census (one extra verifier run per session)",
    )

    status_parser = commands.add_parser("status")
    status_parser.add_argument("--repo", required=True, type=Path)

    unenroll_parser = commands.add_parser("unenroll")
    unenroll_parser.add_argument("--repo", required=True, type=Path)
    unenroll_parser.add_argument(
        "--yes", action="store_true", help="confirm removal of external policy"
    )

    close_parser = commands.add_parser(
        "close-sessions",
        help="close the Grok Build sessions a killed Grok left open",
    )
    close_parser.add_argument("--repo", required=True, type=Path)
    close_parser.add_argument(
        "--yes", action="store_true", help="confirm no Grok Build is running there"
    )

    hook_parser = commands.add_parser("hook", add_help=False)
    hook_parser.add_argument("hook_argv", nargs=argparse.REMAINDER)

    install_parser = commands.add_parser(
        "install-hooks",
        help="add TheUstad's SessionStart and Stop hooks to an agent's user settings",
    )
    install_parser.add_argument(
        "--agent",
        choices=sorted(HOOK_AGENTS),
        default="claude",
        help="the agent whose user settings get the hooks (default: claude)",
    )
    install_parser.add_argument(
        "--settings",
        type=Path,
        help=(
            "settings file; defaults to Claude Code's settings.json "
            "($CLAUDE_CONFIG_DIR or ~/.claude), Codex's hooks.json "
            "($CODEX_HOME or ~/.codex), or hooks/theustad.json in Copilot "
            "CLI's home ($COPILOT_HOME or ~/.copilot)"
        ),
    )
    install_parser.add_argument(
        "--dry-run", action="store_true", help="print the result without writing it"
    )
    uninstall_parser = commands.add_parser(
        "uninstall-hooks", help="remove TheUstad's hooks from an agent's user settings"
    )
    uninstall_parser.add_argument(
        "--agent", choices=sorted(HOOK_AGENTS), default="claude"
    )
    uninstall_parser.add_argument("--settings", type=Path)

    verify_parser = commands.add_parser("verify-chain")
    verify_parser.add_argument("--repo", required=True, type=Path)
    verify_parser.add_argument("--session-id")
    verify_parser.add_argument("--vendor", default="claude")
    verify_parser.add_argument(
        "--public-key",
        type=Path,
        help="trusted Ed25519 public key; defaults to the configured signing key's .pub",
    )
    verify_parser.add_argument(
        "--anchor",
        type=Path,
        help="anchor lines from `theustad.py anchor`, kept where the agent cannot write",
    )

    amend_parser = commands.add_parser(
        "amend",
        help="owner only: accept the protected files as they are now as a live session's baseline",
    )
    amend_parser.add_argument("--repo", required=True, type=Path)
    amend_parser.add_argument("--reason", required=True, help="why the acceptance tests change")
    amend_parser.add_argument("--session-id", help="one session; default every live session here")
    amend_parser.add_argument("--vendor", default="claude")
    amend_parser.add_argument(
        "--apply-set-aside",
        action="store_true",
        help="first put back the agent's change to the protected files that the "
        "last TAMPERED verdict set aside, so it can be reviewed and accepted",
    )

    capture_parser = commands.add_parser(
        "capture",
        help="a hook that only records the payload a host sends (docs/HOST_FIXTURES.md)",
    )
    capture_parser.add_argument("vendor")
    capture_parser.add_argument("event", nargs="?")
    capture_parser.add_argument(
        "--raw", action="store_true", help="keep free text and ids; never commit these"
    )

    anchor_parser = commands.add_parser(
        "anchor", help="print each audit chain's head, to keep somewhere the agent cannot write"
    )
    anchor_parser.add_argument("--repo", required=True, type=Path)

    export_parser = commands.add_parser(
        "export", help="export a verdict as an in-toto Statement (docs/ATTESTATION.md)"
    )
    export_parser.add_argument("--repo", type=Path, help="enrolled repository; its latest verdict")
    export_parser.add_argument("--audit", type=Path, help="an audit chain file to export from")
    export_parser.add_argument("--seq", type=int, help="the record to export; default the last verdict")
    export_parser.add_argument("--format", choices=("intoto",), default="intoto")
    export_parser.add_argument("--name", help="subject name; default the repository's directory name")
    export_parser.add_argument("-o", "--output", type=Path, help="write here instead of stdout")
    export_parser.add_argument(
        "--public-key",
        type=Path,
        help="trusted Ed25519 public key; defaults to the configured signing key's .pub",
    )
    return parser


AMEND_WORD = "AMEND"
_DIFF_LINES = 200


def _owner_present() -> bool:
    """A person at a terminal: what an agent's tool call is not."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _protected_diff(manifest, changes, repo: Path) -> list[str]:
    import difflib

    lines: list[str] = []
    for relative in changes.modified:
        entry = manifest.entries.get(relative)
        before = []
        if entry is not None and entry.snapshot_path is not None:
            before = Path(entry.snapshot_path).read_text(encoding="utf-8", errors="replace").splitlines()
        after = (repo / relative).read_text(encoding="utf-8", errors="replace").splitlines()
        lines += difflib.unified_diff(
            before, after, f"baseline/{relative}", f"now/{relative}", lineterm=""
        )
    lines += [f"added   {relative}" for relative in changes.added]
    lines += [f"deleted {relative}" for relative in changes.deleted]
    if len(lines) > _DIFF_LINES:
        lines = lines[:_DIFF_LINES] + [f"... {len(lines) - _DIFF_LINES} more lines"]
    return lines


def _judge_changes(binding) -> tuple[Manifest, Tampering, list[str]]:
    """A session's baseline, what tampers with it now, and the new files."""
    manifest, changes = hookadapter.protected_changes(binding)
    tampering, additions = split_additions(changes, manifest.patterns)
    return manifest, tampering, additions


def _apply_set_aside(sessions, repo: Path):
    """Put the last set-aside change back into the tree for the owner to review.

    A TAMPERED verdict restores the baseline, so by the time the owner
    looks there is nothing left for plain ``amend`` to accept.  The agent's
    version was kept (``freezer.keep_aside``); this re-applies it.  Returns
    ``(session, set-aside directory)``, or an exit code when there is
    nothing it can safely do.
    """
    held = [
        (binding, kept)
        for binding in sessions
        if (kept := latest_set_aside(binding.state_dir)) is not None
    ]
    if not held:
        _console_output(
            f"THEUSTAD_ERROR nothing was set aside for a live session in {repo}; "
            "plain `amend` accepts the protected files as they are now",
            stream=sys.stderr,
        )
        return 2
    if len(held) > 1:
        _console_output(
            "THEUSTAD_ERROR more than one live session set a change aside; name one "
            "with --session-id: "
            + ", ".join(f"{binding.vendor} {binding.session_id}" for binding, _ in held),
            stream=sys.stderr,
        )
        return 2
    binding, kept = held[0]
    _, pending, _ = _judge_changes(binding)
    if pending:
        # Writing the kept copy over these would lose them, which is the
        # very thing setting changes aside is there to stop.
        _console_output(
            "THEUSTAD_ERROR the protected files already differ from the baseline "
            f"(modified {pending.modified}, deleted {pending.deleted}, added "
            f"{pending.added}); --apply-set-aside would overwrite them. Plain "
            "`amend` accepts them as they are.",
            stream=sys.stderr,
        )
        return 2
    touched = apply_set_aside(repo, kept)
    _console_output(f"APPLIED_SET_ASIDE {kept}: {', '.join(touched) or 'nothing'}")
    return binding, kept


def _amend(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=True)
    if not args.reason.strip():
        _console_output("THEUSTAD_ERROR amend needs a --reason", stream=sys.stderr)
        return 2
    if args.session_id:
        found = enrollment.load_binding(args.vendor, args.session_id)
        if found is None or Path(found.repo).resolve(strict=False) != repo:
            _console_output("THEUSTAD_ERROR matching hook session not found", stream=sys.stderr)
            return 2
        sessions = [found]
    else:
        sessions = [
            binding
            for vendor in sorted(hookadapter.HOSTS)
            for binding in enrollment.live_sessions(vendor, repo)
        ]
    if not sessions:
        _console_output(
            f"NO_LIVE_SESSION {repo}: nothing to amend; the next session takes its "
            "baseline from the tree as it is"
        )
        return 0
    if not _owner_present():
        # An agent's tool call has no terminal; amending is the owner's act.
        _console_output(
            "THEUSTAD_ERROR amend must be run by the owner at an interactive terminal",
            stream=sys.stderr,
        )
        return 2
    applied = None
    if args.apply_set_aside:
        applied = _apply_set_aside(sessions, repo)
        if isinstance(applied, int):
            return applied
    changed_any = False
    for binding in sessions:
        manifest, changes = hookadapter.protected_changes(binding)
        _console_output(f"SESSION {binding.vendor} {binding.session_id}")
        if not changes:
            _console_output("  protected files unchanged since the baseline")
            continue
        changed_any = True
        for line in _protected_diff(manifest, changes, repo):
            _console_output(f"  {line}")
    if not changed_any:
        _console_output(
            "The protected files match every live session's baseline; amending "
            "still takes the census, canaries, clean copy and fingerprints again."
        )
    answer = input(
        f"Type {AMEND_WORD} to make the protected files as they are now the "
        f"acceptance baseline ({args.reason.strip()}): "
    )
    if answer.strip() != AMEND_WORD:
        if applied is not None:
            # Declined: the tree goes back to what it was before the kept
            # change was applied.  New files the agent added stay.
            binding, _ = applied
            manifest, _, additions = _judge_changes(binding)
            restore(repo, manifest, keep=additions)
        _console_output("NOT_AMENDED")
        return 1
    if applied is not None:
        binding, kept = applied
        _, still, _ = _judge_changes(binding)
        if not still:
            # A Stop that fired meanwhile has restored the baseline: what
            # the owner approved is no longer what would be accepted.
            _console_output(
                "THEUSTAD_ERROR the protected files went back to the baseline while "
                "you were deciding (a hook judged the session); nothing was amended. "
                "Run the command again.",
                stream=sys.stderr,
            )
            return 2
        mark_applied(kept)
    for binding in sessions:
        record = hookadapter.amend_session(binding, args.reason)
        census_armed = (record.get("census") or {}).get("armed")
        _console_output(
            f"AMENDED {binding.vendor} {binding.session_id}: "
            f"{len(record['modified'])} modified, {len(record['added'])} added, "
            f"{len(record['deleted'])} deleted; {record['protected_files']} protected "
            f"files; census {'armed' if census_armed else 'not armed'}"
        )
    return 0


ANCHOR_FORMAT = "theustad-anchor/v1"


def _anchor(args: argparse.Namespace) -> int:
    """One line per chain: its path, last sequence number and head hash.

    Kept off this machine (a ticket, a protected branch, a log the agent
    cannot reach), the line lets ``verify-chain --anchor`` show that the
    chain still holds that record: a log rewritten or cut short, even one
    re-signed with a stolen key, no longer does.
    """
    repo = args.repo.resolve(strict=False)
    paths = enrollment.audit_paths(repo)
    if not paths:
        _console_output(f"THEUSTAD_ERROR no hook audit chains for {repo}", stream=sys.stderr)
        return 2
    failures = 0
    for path in paths:
        try:
            count, root = verify_audit_chain(path)
        except (OSError, ValueError) as error:
            failures += 1
            _console_output(f"BROKEN {path}: {error}", stream=sys.stderr)
            continue
        if count == 0:
            continue
        last = bindings.records(path)[-1]
        print(
            json.dumps(
                {
                    "anchor": ANCHOR_FORMAT,
                    "chain": str(path),
                    "seq": count - 1,
                    "root": root,
                    "ts": last.get("ts"),
                },
                sort_keys=True,
            )
        )
    return 2 if failures else 0


def _anchor_problems(path: Path, anchors: Sequence[Mapping[str, Any]]) -> list[str]:
    entries = None
    found = []
    for anchor in anchors:
        if anchor.get("chain") != str(path):
            continue
        if entries is None:
            entries = bindings.records(path)
        seq = anchor.get("seq")
        record = next((entry for entry in entries if entry.get("seq") == seq), None)
        if record is None:
            found.append(f"anchored record {seq} is missing (the chain was cut short)")
        elif record.get("hash") != anchor.get("root"):
            found.append(f"record {seq} no longer has the anchored hash (the chain was rewritten)")
    return found


def _read_anchors(path: Path) -> list[dict[str, Any]]:
    anchors = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        value = json.loads(line)
        if isinstance(value, dict) and value.get("anchor") == ANCHOR_FORMAT:
            anchors.append(value)
    return anchors


def _binding_problems(path: Path, repo: Path) -> list[str]:
    """What is wrong with the bindings in one hook chain (binding.py)."""
    entries = bindings.records(path)
    found: list[str] = []
    expected: str | None = None
    for entry in entries:
        data = entry.get("data") or {}
        if entry.get("kind") == "session" and data.get("event") in ("session_start", "amend"):
            expected = data.get("policy_sha256", expected)
            continue
        if entry.get("kind") not in ("verdict", "final") or "binding" not in data:
            continue
        seq = entry.get("seq")
        for issue in bindings.problems(data["binding"]):
            found.append(f"seq {seq}: {issue}")
        bound = (data.get("binding") or {}).get("policy_sha256")
        if expected is not None and bound != expected:
            found.append(f"seq {seq}: policy differs from the one in force")
    if expected is not None:
        state_dir = path.parent.parent
        try:
            stored = enrollment.load_session_policy(state_dir, repo)
        except (OSError, ValueError) as error:
            found.append(f"session policy unreadable: {error}")
        else:
            if bindings.digest_json(stored.to_dict()) != expected:
                found.append("stored session policy differs from the one the verdicts were bound to")
    return found


def _export(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=False) if args.repo else None
    if args.audit is not None:
        path = args.audit.resolve(strict=True)
    elif repo is not None:
        last = enrollment.load_last_verdict(repo)
        candidates = enrollment.audit_paths(repo)
        if last and last.get("audit_path") and Path(last["audit_path"]) in candidates:
            path = Path(last["audit_path"])
        elif candidates:
            path = max(candidates, key=lambda item: item.stat().st_mtime)
        else:
            _console_output(f"THEUSTAD_ERROR no audit chains for {repo}", stream=sys.stderr)
            return 2
    else:
        _console_output("THEUSTAD_ERROR name --repo or --audit", stream=sys.stderr)
        return 2
    public_key = (
        load_public_key(args.public_key) if args.public_key else signing.trusted_public_key()
    )
    signed_head = None
    try:
        if public_key is None:
            verify_audit_chain(path)
        else:
            _, _, head = verify_signed(path, public_key)
            signed_head = {"seq": head["seq"], "key_id": head["key_id"]}
    except (OSError, ValueError) as error:
        _console_output(f"BROKEN {path}: {error}", stream=sys.stderr)
        return 2
    decisions = bindings.decisions(bindings.records(path))
    if args.seq is not None:
        decisions = [entry for entry in decisions if entry.get("seq") == args.seq]
    if not decisions:
        _console_output(f"THEUSTAD_ERROR no verdict record to export in {path}", stream=sys.stderr)
        return 2
    if repo is not None:
        policy = enrollment.load_policy(repo)
        name = Path(policy.repo).name if policy is not None else repo.name
    else:
        name = "repository"
    statement = bindings.statement(
        decisions[-1],
        subject_name=args.name or name,
        audit_path=path,
        signed_head=signed_head,
    )
    text = json.dumps(statement, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.write_text(text, encoding="utf-8")
        _console_output(f"EXPORTED {args.output}")
    else:
        sys.stdout.write(text)
    return 0


def _hook_patterns(args: argparse.Namespace) -> tuple[str, ...]:
    base = (
        _flatten_patterns(args.protect)
        if args.protect
        else enrollment.HOOK_PATTERNS
    )
    return (*base, *_flatten_patterns(args.protect_add))


def _claude_hook_settings(hook_timeout: float) -> dict[str, Any]:
    python, cli = _hook_invocation()
    # An omitted timeout leaves the host's default in force, which may sit
    # below the verifier deadline; a cancelled hook renders no decision.
    timeout = int(math.ceil(hook_timeout))

    def entry(event: str) -> dict[str, Any]:
        return {
            "hooks": [
                {
                    "type": "command",
                    "command": claudesettings.command(python, cli, event),
                    "timeout": timeout,
                }
            ]
        }

    return {"hooks": {"SessionStart": [entry("SessionStart")], "Stop": [entry("Stop")]}}


def _hook_invocation() -> tuple[str, str]:
    """The absolute interpreter and CLI an installed hook should run."""
    return (
        str(Path(sys.executable).resolve(strict=True)),
        str(Path(__file__).resolve(strict=True)),
    )


# The agents `install-hooks` writes user-level hooks for, by vendor.
HOOK_AGENTS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "copilot": "Copilot CLI",
    "gemini": "Gemini CLI",
    "grok": "Grok Build",
}


def _agent_hooks_path(agent: str) -> Path:
    if agent == codexsettings.VENDOR:
        return codexsettings.hooks_path()
    if agent == copilotsettings.VENDOR:
        return copilotsettings.hooks_path()
    if agent == geminisettings.VENDOR:
        return geminisettings.settings_path()
    if agent == groksettings.VENDOR:
        return groksettings.hooks_path()
    return claudesettings.user_settings_path()


def _install_hooks(args: argparse.Namespace) -> int:
    path = args.settings or _agent_hooks_path(args.agent)
    if claudesettings.in_plugin_cache(Path(__file__)):
        raise ValueError(
            "this copy of TheUstad lives in Claude Code's plugin cache, which is "
            "replaced on every plugin update, and the plugin already provides "
            "these hooks. To use settings hooks instead, run install-hooks from "
            "a clone that stays put."
        )
    current = claudesettings.read_settings(path)
    updated = claudesettings.with_hooks(current, *_hook_invocation(), vendor=args.agent)
    if args.dry_run:
        _console_output(json.dumps(updated, indent=2))
        return 0
    backup = claudesettings.write_settings(path, updated)
    _console_output(
        f"INSTALLED {HOOK_AGENTS[args.agent]} hooks "
        f"{', '.join(claudesettings.host_events(args.agent))} in {path}"
    )
    if backup is not None:
        _console_output(f"BACKUP {backup}")
    _console_output(
        f"HOOK_TIMEOUT {claudesettings.HANDLER_TIMEOUT}s ceiling; every enrolled "
        "verifier deadline stays below it"
    )
    if args.agent == codexsettings.VENDOR:
        trust = codexsettings.trust_state(path, updated)
        _console_output(f"CODEX_TRUST {trust}")
        if trust != "trusted":
            _console_output(
                "Codex runs a new hook only after you trust it. Start `codex`, "
                "run /hooks, and trust both TheUstad hooks; `status --repo PATH` "
                "then reports CODEX_HOOKS installed. Until then they do nothing."
            )
        _console_output(
            "Next: enroll a repository with `enroll --repo PATH`, then start a "
            "new Codex session in it."
        )
        return 0
    if args.agent == groksettings.VENDOR:
        _console_output(
            "TheUstad takes its baseline at UserPromptSubmit, which Grok Build "
            "waits for, and not at SessionStart, which it does not. Next: "
            "enroll a repository with `enroll --repo PATH`, then start a new "
            "Grok session in it and confirm both hooks with /hooks-list."
        )
        return 0
    if args.agent == geminisettings.VENDOR:
        names = _gemini_hook_names(claudesettings.installed_handlers(updated, args.agent))
        off = geminisettings.switched_off(updated, names)
        if off is not None:
            _console_output(f"THEUSTAD_WARNING {off[1]}", stream=sys.stderr)
        _console_output(
            "Gemini CLI runs hooks only in a folder you trust, and `gemini -p` "
            "refuses one you have not. Next: enroll a repository with "
            "`enroll --repo PATH`, trust it in Gemini CLI, then start a new "
            "session in it and confirm both hooks with /hooks panel."
        )
        return 0
    if args.agent == copilotsettings.VENDOR:
        if copilotsettings.disabled(updated):
            _console_output(
                f"THEUSTAD_WARNING {path} sets disableAllHooks, so these hooks "
                "will not run until it is removed",
                stream=sys.stderr,
            )
        _console_output(
            "Next: enroll a repository with `enroll --repo PATH`, then start a "
            "new Copilot CLI session in it."
        )
        return 0
    if current.get("disableAllHooks") is True:
        _console_output(
            f"THEUSTAD_WARNING {path} sets disableAllHooks, so these hooks will "
            "not run until it is removed",
            stream=sys.stderr,
        )
    _console_output(
        "Next: enroll a repository with `enroll --repo PATH`, start a new Claude "
        "Code session in it, and confirm both hooks with /hooks."
    )
    return 0


def _uninstall_hooks(args: argparse.Namespace) -> int:
    path = args.settings or _agent_hooks_path(args.agent)
    current = claudesettings.read_settings(path)
    if not claudesettings.installed_handlers(current, args.agent):
        _console_output(f"NOT_INSTALLED {path}")
        return 1
    remaining = claudesettings.without_hooks(current, args.agent)
    if (
        args.agent in (copilotsettings.VENDOR, groksettings.VENDOR)
        and not args.settings
        and not remaining
    ):
        # TheUstad's own file in the agent's hooks directory: nothing else in it.
        path.unlink()
        _console_output(f"UNINSTALLED {HOOK_AGENTS[args.agent]} hooks; removed {path}")
        return 0
    backup = claudesettings.write_settings(path, remaining)
    _console_output(f"UNINSTALLED {HOOK_AGENTS[args.agent]} hooks from {path}")
    if backup is not None:
        _console_output(f"BACKUP {backup}")
    return 0


def _installed_hook_state() -> tuple[
    Path | None, dict[str, list[dict[str, Any]]] | None, bool
]:
    """User settings path, its TheUstad handlers, and whether hooks are off.

    The handlers are ``None`` when the file is unknown or unreadable.
    ``disableAllHooks`` leaves every entry in place and runs none of them --
    the plugin's included -- so entries alone never mean enforcement.
    """
    try:
        path = claudesettings.user_settings_path()
    except ValueError:
        return None, None, False
    try:
        settings = claudesettings.read_settings(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return path, None, False
    disabled = settings.get("disableAllHooks") is True
    return path, claudesettings.installed_handlers(settings), disabled


def _codex_hook_status(
    repo: str | Path, hook_timeout: float | None = None
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """The CODEX_HOOKS status line for ``repo``, and the handlers it read.

    Codex runs a user hook only once the user has trusted it, so "installed"
    here also means trusted: an untrusted TheUstad hook enforces nothing.
    """
    try:
        path = codexsettings.hooks_path()
    except ValueError:
        return "CODEX_HOOKS unknown (no home directory; set CODEX_HOME)", {}
    try:
        settings = claudesettings.read_settings(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return f"CODEX_HOOKS unreadable {path}", {}
    installed = claudesettings.installed_handlers(settings, codexsettings.VENDOR)
    state = _hook_state(
        installed, repo, vendor=codexsettings.VENDOR, hook_timeout=hook_timeout
    )
    if state == "unsafe":
        return (
            f"CODEX_HOOKS unsafe {path} (they run TheUstad from inside {repo}; "
            "install them from a clone outside it)"
        ), installed
    if state == "short":
        detail = _short_detail(
            installed, codexsettings.VENDOR, hook_timeout, "install-hooks --agent codex"
        )
        return f"CODEX_HOOKS short {path} {detail}", installed
    if state != "installed":
        return f"CODEX_HOOKS {state} {path}", installed
    trust = codexsettings.trust_state(path, settings)
    if trust == "trusted":
        return f"CODEX_HOOKS installed {path}", installed
    if trust == "disabled":
        return (
            f"CODEX_HOOKS disabled {path} (turned off in Codex's config.toml, so "
            "no TheUstad hook runs)"
        ), installed
    if trust == "unknown":
        return (
            f"CODEX_HOOKS installed {path} (trust unknown: this Python cannot "
            "read Codex's config.toml; check /hooks in Codex)"
        ), installed
    detail = "changed since you trusted them" if trust == "modified" else "not trusted yet"
    return (
        f"CODEX_HOOKS untrusted {path} ({detail}; Codex runs them only once you "
        "trust them: start `codex` and run /hooks)"
    ), installed


def _copilot_hook_status(
    repo: str | Path, hook_timeout: float | None = None
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """The COPILOT_HOOKS status line for ``repo``, and the handlers it read."""
    try:
        path = copilotsettings.hooks_path()
    except ValueError:
        return "COPILOT_HOOKS unknown (no home directory; set COPILOT_HOME)", {}
    try:
        settings = claudesettings.read_settings(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return f"COPILOT_HOOKS unreadable {path}", {}
    installed = claudesettings.installed_handlers(settings, copilotsettings.VENDOR)
    state = _hook_state(
        installed,
        repo,
        disabled=bool(installed) and copilotsettings.disabled(settings),
        vendor=copilotsettings.VENDOR,
        hook_timeout=hook_timeout,
    )
    if state == "unsafe":
        return (
            f"COPILOT_HOOKS unsafe {path} (they run TheUstad from inside {repo}; "
            "install them from a clone outside it)"
        ), installed
    if state == "disabled":
        return (
            f"COPILOT_HOOKS disabled {path} (the file sets disableAllHooks, so "
            "Copilot CLI runs none of them)"
        ), installed
    if state == "short":
        detail = _short_detail(
            installed, copilotsettings.VENDOR, hook_timeout, "install-hooks --agent copilot"
        )
        return f"COPILOT_HOOKS short {path} {detail}", installed
    return f"COPILOT_HOOKS {state} {path}", installed


def _grok_hook_status(
    repo: str | Path, hook_timeout: float | None = None
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """The GROK_HOOKS status line for ``repo``, and the handlers it read."""
    try:
        path = groksettings.hooks_path()
    except ValueError:
        return "GROK_HOOKS unknown (no home directory; set GROK_HOME)", {}
    try:
        settings = claudesettings.read_settings(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return f"GROK_HOOKS unreadable {path}", {}
    installed = claudesettings.installed_handlers(settings, groksettings.VENDOR)
    state = _hook_state(
        installed, repo, vendor=groksettings.VENDOR, hook_timeout=hook_timeout
    )
    if state == "unsafe":
        return (
            f"GROK_HOOKS unsafe {path} (they run TheUstad from inside {repo}; "
            "install them from a clone outside it)"
        ), installed
    if state == "short":
        detail = _short_detail(
            installed, groksettings.VENDOR, hook_timeout, "install-hooks --agent grok"
        )
        return f"GROK_HOOKS short {path} {detail}", installed
    return f"GROK_HOOKS {state} {path}", installed


def _claude_plugin_status() -> str:
    """The CLAUDE_PLUGIN status line: TheUstad's Claude Code plugin."""
    try:
        found = claudesettings.plugin_installs()
    except ValueError:
        return "CLAUDE_PLUGIN unknown (no home directory; set CLAUDE_CONFIG_DIR)"
    except TypeError:
        return "CLAUDE_PLUGIN unknown (Claude Code's plugin record is malformed)"
    if not found:
        return "CLAUDE_PLUGIN not-installed"
    enabled = [path for path, on in found if on is True]
    if enabled:
        return (
            f"CLAUDE_PLUGIN installed {enabled[0]} (it stands down where "
            "CLAUDE_HOOKS are installed)"
        )
    unknown = [path for path, on in found if on is None]
    if unknown:
        return (
            f"CLAUDE_PLUGIN installed-unverified {unknown[0]} (settings.json "
            f"enabledPlugins does not name {claudesettings.PLUGIN_KEY}; "
            "`claude plugin list` shows whether Claude Code runs it)"
        )
    return (
        f"CLAUDE_PLUGIN disabled {found[0][0]} "
        f"(claude plugin enable {claudesettings.PLUGIN_KEY})"
    )


def _grok_plugin_status(hook_timeout: float | None = None) -> str:
    """The GROK_PLUGIN status line: where TheUstad's Grok plugin is installed.

    Grok keeps whether it trusts and runs a plugin to itself, so an install
    is never reported as more than ``installed-unverified``.
    """
    try:
        found = groksettings.plugin_paths()
    except ValueError:
        return "GROK_PLUGIN unknown (no home directory; set GROK_HOME)"
    except TypeError:
        return "GROK_PLUGIN unknown (Grok Build's plugin registry is malformed)"
    if not found:
        return "GROK_PLUGIN not-installed"
    timeout = groksettings.manifest_timeout(found[0])
    if hook_timeout is not None and (timeout is None or timeout < hook_timeout):
        return (
            f"GROK_PLUGIN short {found[0]} (its manifest gives the hooks "
            f"{timeout:g} s, under this repository's hook_timeout of "
            f"{hook_timeout:g} s; it holds every prompt and stop here. Lower "
            "the hook timeout with `theustad.py enroll`, or install the Grok "
            "hooks with `install-hooks --agent grok`)"
            if timeout is not None
            else f"GROK_PLUGIN short {found[0]} (its manifest declares no hooks)"
        )
    return (
        f"GROK_PLUGIN installed-unverified {found[0]} (it stands down where "
        "GROK_HOOKS are installed; `grok inspect` shows whether Grok trusts "
        "and runs it)"
    )


def _gemini_hook_names(installed: Mapping[str, list[dict[str, Any]]] | None) -> set[str]:
    """What Gemini CLI calls TheUstad's handlers: a handler's name, else its command."""
    return {
        str(item.get("name") or item.get("command"))
        for handlers in (installed or {}).values()
        for item in handlers
    }


def _gemini_hook_status(
    repo: str | Path, hook_timeout: float | None = None
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """The GEMINI_HOOKS status line for ``repo``, and the handlers it read.

    Besides the handlers themselves, a settings file Gemini CLI merges can
    switch them off -- the repository's own ``.gemini/settings.json`` among
    them -- so ``installed`` also means no file does.
    """
    try:
        path = geminisettings.settings_path()
    except ValueError:
        return "GEMINI_HOOKS unknown (no home directory; set GEMINI_CLI_HOME)", {}
    try:
        settings = claudesettings.read_settings(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return f"GEMINI_HOOKS unreadable {path}", {}
    installed = claudesettings.installed_handlers(settings, geminisettings.VENDOR)
    state = _hook_state(
        installed, repo, vendor=geminisettings.VENDOR, hook_timeout=hook_timeout
    )
    if state == "unsafe":
        return (
            f"GEMINI_HOOKS unsafe {path} (they run TheUstad from inside {repo}; "
            "install them from a clone outside it)"
        ), installed
    if state == "short":
        detail = _short_detail(
            installed, geminisettings.VENDOR, hook_timeout, "install-hooks --agent gemini"
        )
        return f"GEMINI_HOOKS short {path} {detail}", installed
    if state != "installed":
        return f"GEMINI_HOOKS {state} {path}", installed
    off = geminisettings.switched_off(settings, _gemini_hook_names(installed), repo)
    if off is not None:
        verdict, why = off
        effect = "so Gemini CLI runs none of them" if verdict == "disabled" else (
            "so whether Gemini CLI runs them is unknown"
        )
        return f"GEMINI_HOOKS {verdict} {path} ({why}, {effect})", installed
    return f"GEMINI_HOOKS installed {path}", installed


def _calibrate(
    repo: Path, verifier_argv: Sequence[str], timeout: float, runs: int = 3
) -> tuple[float, bool]:
    """Time the verifier under the deadline TheUstad will actually enforce.

    Measuring against the outer hook budget instead would accept a verifier
    that finishes inside the hook timeout but never inside its own deadline,
    so every real Stop would time out and the run could never verify.
    """
    durations: list[float] = []
    timed_out = False
    for attempt in range(1, runs + 1):
        started = time.monotonic()
        result = run_verifier(verifier_argv, repo, timeout)
        elapsed = time.monotonic() - started
        durations.append(elapsed)
        _console_output(
            f"CALIBRATE run {attempt}/{runs} {elapsed:.1f}s exit {result.exit_code}"
            + (" TIMEOUT" if result.timed_out else "")
        )
        if result.timed_out:
            # The outcome is already decided; further runs only burn deadlines.
            timed_out = True
            break
    # Nearest-rank p95; with three runs that is the slowest one, stated plainly.
    ordered = sorted(durations)
    index = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index], timed_out


def _enroll(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=True)
    verifier_argv = (
        parse_verifier_command(args.verifier, repo)
        if args.verifier
        else default_argv()
    )
    hook_timeout = args.hook_timeout
    if hook_timeout is None:
        hook_timeout = args.timeout + enrollment.MIN_HOOK_MARGIN

    if hook_timeout < args.timeout + enrollment.MIN_HOOK_MARGIN - 1e-6:
        # Pure arithmetic: fail before spending three verifier runs on it.
        raise ValueError(
            f"hook timeout {hook_timeout:g}s leaves less than "
            f"{enrollment.MIN_HOOK_MARGIN:g}s above the {args.timeout:g}s "
            "verifier deadline; the host would cancel the hook and render no "
            f"decision. Use --hook-timeout "
            f"{math.ceil(args.timeout + enrollment.MIN_HOOK_MARGIN)} "
            "or lower --timeout."
        )

    if hook_timeout > claudesettings.HANDLER_TIMEOUT:
        raise ValueError(
            f"hook timeout {hook_timeout:g}s exceeds the "
            f"{claudesettings.HANDLER_TIMEOUT}s ceiling installed hooks use; "
            "lower --timeout"
        )
    settings_path, installed, disabled = _installed_hook_state()
    codex_line, codex_installed = _codex_hook_status(repo)
    copilot_line, copilot_installed = _copilot_hook_status(repo)
    gemini_line, gemini_installed = _gemini_hook_status(repo)
    grok_line, grok_installed = _grok_hook_status(repo)
    for where, found, effective_timeout in (
        (settings_path, installed, claudesettings.effective_timeout),
        (
            codexsettings.hooks_path() if codex_installed else None,
            codex_installed,
            claudesettings.effective_timeout,
        ),
        (
            copilotsettings.hooks_path() if copilot_installed else None,
            copilot_installed,
            copilotsettings.effective_timeout,
        ),
        (
            geminisettings.settings_path() if gemini_installed else None,
            gemini_installed,
            geminisettings.effective_timeout,
        ),
        (
            groksettings.hooks_path() if grok_installed else None,
            grok_installed,
            groksettings.effective_timeout,
        ),
    ):
        for handlers in (found or {}).values():
            for installed_handler in handlers:
                # Claude Code and Codex default a command hook to 600s,
                # Copilot CLI to 30s, Gemini CLI to 60s, and Grok Build a
                # UserPromptSubmit hook to 30s.
                limit = effective_timeout(installed_handler)
                if limit < hook_timeout:
                    raise ValueError(
                        f"the TheUstad hooks installed in {where} allow "
                        f"{limit:g}s, below this repository's {hook_timeout:g}s "
                        "hook timeout; the host would cancel a Stop that is "
                        "still verifying. Run `install-hooks` again first."
                    )

    # Always, not only with --calibrate: a pytest that exits 2, or the
    # default interpreter failing to import the project, must not become a
    # policy that falsifies every round without saying why.
    # The run happens before any session baseline exists. Snapshot the
    # protected paths and put them back, including when enrollment is
    # refused: a test that writes one would otherwise be frozen later as
    # the baseline.
    scratch = Path(tempfile.mkdtemp(prefix="theustad-preflight-"))
    try:
        manifest = freeze(repo, _hook_patterns(args), scratch)
        try:
            report = preflight(verifier_argv, repo, args.timeout)
            refusal = None
            if not report.ok:
                _console_output(
                    f"VERIFIER_UNUSABLE {report.reason}", stream=sys.stderr
                )
                if report.hint:
                    _console_output(report.hint, stream=sys.stderr)
                if not args.force_verifier:
                    return 2
                refusal = {
                    "exit_code": report.exit_code,
                    "reason": report.reason,
                    "hint": report.hint,
                }

            if args.calibrate:
                p95, timed_out = _calibrate(repo, verifier_argv, args.timeout)
                _console_output(f"CALIBRATE p95 {p95:.1f}s (slowest of 3 runs)")
                if timed_out or p95 >= args.timeout:
                    raise ValueError(
                        f"verifier p95 {p95:.1f}s does not fit the {args.timeout:g}s "
                        "verifier deadline, so every Stop would time out and the run "
                        f"could never verify. Rerun with --timeout {math.ceil(p95) + 1} "
                        "or faster tests."
                    )
                # The hook budget needs no separate check here: the static relation
                # above already guarantees hook_timeout >= timeout + margin, and p95
                # is now known to be under timeout.
                _console_output(
                    f"CALIBRATE fits VERIFIER_DEADLINE {args.timeout:g}s and "
                    f"HOOK_TIMEOUT {hook_timeout:g}s"
                )
        finally:
            revert(repo, manifest)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    policy = enrollment.Policy(
        repo=str(repo),
        verifier_argv=tuple(verifier_argv),
        patterns=_hook_patterns(args),
        timeout=args.timeout,
        max_blocks=args.max_blocks,
        require_claim=args.require_claim,
        require_status=args.require_status,
        census=not args.no_census,
        strict=args.strict,
        pristine=not args.no_pristine,
        editable=tuple(args.editable or ("**",)),
        carry=tuple(args.carry or ()),
        hook_timeout=hook_timeout,
        verifier_refusal=refusal,
    )
    policy_path = enrollment.save_policy(policy)
    _console_output(f"ENROLLED {repo}")
    _report_signing(repo, create=not args.no_signing)
    _console_output(f"POLICY {policy_path}")
    _console_output(f"STATE {enrollment.repository_state_dir(repo)}")
    _console_output(f"VERIFIER {shlex.join(policy.verifier_argv)}")
    _console_output(f"VERIFIER_DEADLINE {policy.timeout:g}s")
    _console_output(f"HOOK_TIMEOUT {policy.hook_timeout:g}s")
    hooks = _hook_state(installed, repo, disabled)
    if hooks == "disabled":
        _console_output(
            f"HOOKS disabled: {settings_path} sets disableAllHooks, so Claude "
            "Code runs no hook at all, TheUstad's included. Remove it, or this "
            "enrollment verifies nothing."
        )
    elif hooks == "installed":
        _console_output(f"HOOKS installed in {settings_path}")
    elif claudesettings.in_plugin_cache(Path(__file__)):
        _console_output("HOOKS provided by the TheUstad Claude Code plugin")
        if hooks != "not-installed":
            _console_output(
                f"HOOKS {hooks} entries in {settings_path} do not count; remove "
                "them with `uninstall-hooks` from a clone of TheUstad"
            )
    else:
        python, cli = _hook_invocation()
        reinstall = shlex.join([python, cli, "install-hooks"])
        if hooks == "stale":
            # A handler that cannot start is non-blocking in Claude Code, so
            # "installed" here would mean "enforced by nothing".
            _console_output(
                f"HOOKS stale in {settings_path}: a handler cannot start or is "
                f"not the command install-hooks writes. Reinstall them with: {reinstall}"
            )
        elif hooks == "unsafe":
            _console_output(
                f"HOOKS unsafe in {settings_path}: they run TheUstad from inside "
                f"{repo}. Reinstall them from a clone outside it."
            )
        else:
            _console_output(
                "HOOKS not installed for Claude Code. Install them once for "
                "every repository with: "
                + reinstall
            )
    if codex_installed:
        _console_output(codex_line)
    if copilot_installed:
        _console_output(copilot_line)
    if gemini_installed:
        _console_output(gemini_line)
    if grok_installed:
        _console_output(grok_line)
    _report_assurance(repo, snippet=False)
    _console_output(
        "Or merge this block into ~/.claude/settings.json yourself, then inspect it with /hooks:"
    )
    _console_output(json.dumps(_claude_hook_settings(policy.hook_timeout), indent=2))
    return 0


def _report_assurance(repo: Path, *, snippet: bool = True) -> None:
    """Whether Claude Code's settings keep the agent out of TheUstad's state (F5)."""
    try:
        reasons = assurances.claude_isolation(repo, None)
    except Exception as error:
        _console_output(f"ASSURANCE_ISOLATION unknown ({type(error).__name__}: {error})")
        return
    if not reasons:
        _console_output(
            "ASSURANCE_ISOLATION ok for Claude Code (the permission mode is "
            "checked again at every Stop)"
        )
        return
    _console_output("ASSURANCE_ISOLATION missing for Claude Code: " + "; ".join(reasons))
    if not snippet:
        # The hook settings block is the only JSON enroll prints.
        _console_output(
            "ASSURANCE_SETUP run `theustad.py status` for the settings that make verdicts FULL"
        )
        return
    try:
        where = claudesettings.user_settings_path()
    except ValueError:
        where = Path("~/.claude/settings.json")
    _console_output(
        f"ASSURANCE_SETUP merge into {where} so verdicts can be FULL "
        "(see SECURITY.md):"
    )
    _console_output(assurances.snippet())


def _status(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=False)
    policy = enrollment.load_policy(repo)
    if policy is None:
        _console_output(f"NOT_ENROLLED {repo}")
        return 1
    audits = enrollment.audit_paths(repo)
    _console_output(f"ENROLLED {policy.repo}")
    _console_output(f"POLICY {enrollment.enrollment_path(repo)}")
    _console_output(f"STATE {enrollment.repository_state_dir(repo)}")
    _console_output(f"VERIFIER {shlex.join(policy.verifier_argv)}")
    _console_output(f"VERIFIER_DEADLINE {policy.timeout:g}s")
    _console_output(f"HOOK_TIMEOUT {policy.hook_timeout:g}s")
    _console_output(f"PROTECTED_PATTERNS {len(policy.patterns)}")
    _console_output(f"MAX_BLOCKS {policy.max_blocks}")
    _console_output(f"REQUIRE_CLAIM {str(policy.require_claim).lower()}")
    _console_output(f"REQUIRE_STATUS {str(policy.require_status).lower()}")
    _console_output(f"CENSUS {str(policy.census).lower()}")
    _console_output(f"STRICT {str(policy.strict).lower()}")
    _console_output(f"PRISTINE {str(policy.pristine).lower()}")
    if tuple(policy.editable) != ("**",):
        _console_output(f"EDITABLE {' '.join(policy.editable)}")
    if policy.carry:
        _console_output(f"CARRY {' '.join(policy.carry)}")
    _console_output(f"AUDIT_CHAINS {len(audits)}")
    _console_output(_last_verdict_line(repo))
    _report_signing(repo, create=False)
    settings_path, installed, disabled = _installed_hook_state()
    if settings_path is None:
        _console_output("CLAUDE_HOOKS unknown (no home directory; set CLAUDE_CONFIG_DIR)")
    elif installed is None:
        _console_output(f"CLAUDE_HOOKS unreadable {settings_path}")
    elif (
        hooks := _hook_state(
            installed, policy.repo, disabled, hook_timeout=policy.hook_timeout
        )
    ) == "disabled":
        _console_output(
            f"CLAUDE_HOOKS disabled {settings_path} (disableAllHooks is true, so "
            "no hook runs)"
        )
    elif hooks == "unsafe":
        _console_output(
            f"CLAUDE_HOOKS unsafe {settings_path} (they run TheUstad from "
            f"inside {policy.repo}; install them from a clone outside it)"
        )
    elif hooks == "short":
        detail = _short_detail(installed, "claude", policy.hook_timeout, "install-hooks")
        _console_output(f"CLAUDE_HOOKS short {settings_path} {detail}")
    else:
        _console_output(f"CLAUDE_HOOKS {hooks} {settings_path}")
    _console_output(_claude_plugin_status())
    _console_output(_codex_hook_status(policy.repo, policy.hook_timeout)[0])
    _console_output(_copilot_hook_status(policy.repo, policy.hook_timeout)[0])
    _console_output(_gemini_hook_status(policy.repo, policy.hook_timeout)[0])
    _console_output(_grok_hook_status(policy.repo, policy.hook_timeout)[0])
    _console_output(_grok_plugin_status(policy.hook_timeout))
    # Grok holds a prompt back without a word in prompt mode, so the reason
    # has to be findable here.
    unclosed = enrollment.held_sessions(groksettings.VENDOR, policy.repo)
    if unclosed:
        _console_output(
            f"GROK_SESSIONS open {' '.join(item.session_id for item in unclosed)} "
            "(a new Grok session here takes no baseline until these close on a "
            "clean verdict; quit Grok Build, or if it was killed or interrupted, "
            "run close-sessions)"
        )
    _report_assurance(repo)
    return 0


def _last_verdict_line(repo: Path) -> str:
    """One line on the repository's most recent hook decision."""
    try:
        record = enrollment.load_last_verdict(repo)
    except ValueError:
        return "LAST_VERDICT unreadable"
    if record is None:
        return "LAST_VERDICT none"
    verdict = str(record.get("verdict") or "unknown")
    parts = [f"LAST_VERDICT {verdict}"]
    for key in ("vendor", "session_id", "round", "at"):
        if record.get(key) is not None:
            parts.append(f"{key}={record[key]}")
    parts.append(f"stop_allowed={str(bool(record.get('stop_allowed'))).lower()}")
    if record.get("fault"):
        parts.append(f"fault={shlex.quote(str(record['fault']))}")
    if record.get("assurance"):
        parts.append(f"assurance={record['assurance']}")
    if record.get("audit_path"):
        parts.append(f"audit={record['audit_path']}")
    if verdict in ("RETRY_EXHAUSTED", "HOOK_FAULT") and record.get("stop_allowed"):
        parts.append("(UNVERIFIED: the session ended without a passing verifier)")
    return " ".join(parts)


def _hook_state(
    installed,
    repo,
    disabled: bool = False,
    vendor: str = "claude",
    hook_timeout: float | None = None,
) -> str:
    """``disabled``, ``installed``, ``stale``, ``unsafe``, ``short``, ``not-installed``.

    Only handlers that can start, in the shape ``install-hooks`` writes and
    from outside ``repo``, count as installed: Claude Code treats a hook that
    cannot start as non-blocking, so anything less enforces nothing.  And
    none of it counts while ``disableAllHooks`` is set.  With the
    repository's ``hook_timeout`` given, a handler the host would cancel
    before then is ``short``: the settings can change after enrollment, and
    every host lets a timed-out Stop through.
    """
    if disabled:
        return "disabled"
    if installed is None or not all(
        event in installed for event in claudesettings.host_events(vendor)
    ):
        return "not-installed"
    handlers = [item for group in installed.values() for item in group]
    if not all(claudesettings.runnable(item, vendor=vendor) for item in handlers):
        return "stale"
    if not all(claudesettings.runnable(item, repo, vendor) for item in handlers):
        return "unsafe"
    if hook_timeout is not None and _shortest_timeout(installed, vendor) < hook_timeout:
        return "short"
    return "installed"


def _shortest_timeout(installed, vendor: str) -> float:
    """The least time the host gives any of ``installed``, by its own default."""
    limit = {
        copilotsettings.VENDOR: copilotsettings.effective_timeout,
        geminisettings.VENDOR: geminisettings.effective_timeout,
        groksettings.VENDOR: groksettings.effective_timeout,
    }.get(vendor, claudesettings.effective_timeout)
    return min(limit(item) for group in installed.values() for item in group)


def _short_detail(installed, vendor: str, hook_timeout: float, reinstall: str) -> str:
    return (
        f"(a TheUstad handler allows {_shortest_timeout(installed, vendor):g}s, "
        f"below this repository's {hook_timeout:g}s hook timeout, so a Stop "
        f"still verifying would be cancelled and let through; run `{reinstall}` again)"
    )


def _unenroll(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=False)
    if not args.yes:
        _console_output(
            f"REFUSED confirmation required; rerun with: "
            f"{shlex.join([sys.executable, str(Path(__file__).resolve()), 'unenroll', '--repo', str(repo), '--yes'])}",
            stream=sys.stderr,
        )
        return 2
    removed = enrollment.delete_policy(repo)
    _console_output(f"UNENROLLED {repo}" if removed else f"NOT_ENROLLED {repo}")
    return 0 if removed else 1


def _close_sessions(args: argparse.Namespace) -> int:
    """Close the Grok Build sessions Grok itself never closed.

    Grok closes a session with a Stop of its own, which TheUstad records; a
    Grok that was killed sends none, and while that session looks open, no
    new one in the repository takes a baseline.  Only the operator can say
    the Grok holding it is gone, after looking at what it left.
    """
    repo = args.repo.resolve(strict=False)
    unclosed = enrollment.held_sessions(groksettings.VENDOR, repo)
    if not unclosed:
        _console_output(f"NO_OPEN_SESSIONS {repo}")
        return 1
    for binding in unclosed:
        manifest = enrollment.load_manifest(Path(binding.state_dir), repo)
        changed = check(repo, manifest).paths if manifest is not None else []
        _console_output(
            f"OPEN grok {binding.session_id}; protected files changed since "
            f"its baseline: {', '.join(changed) or 'none'}"
        )
    if not args.yes:
        _console_output(
            "REFUSED confirmation required: make sure no Grok Build is running "
            "in this repository and review what changed (git status), then "
            f"rerun with: {shlex.join([sys.executable, str(Path(__file__).resolve()), 'close-sessions', '--repo', str(repo), '--yes'])}",
            stream=sys.stderr,
        )
        return 2
    for binding in unclosed:
        enrollment.mark_ended(Path(binding.state_dir))
        enrollment.mark_released(Path(binding.state_dir))
        _console_output(f"CLOSED grok {binding.session_id}")
    return 0


def _report_signing(repo: Path, *, create: bool) -> None:
    """Say whether new audit logs will be signed, creating the key if asked."""
    key = signing.key_path()
    if signing._inside(key, repo):
        _console_output(f"SIGNING error: key {key} is inside the repository", stream=sys.stderr)
        return
    created = False
    if create:
        key, created = signing.ensure_key()
    if not key.exists():
        _console_output(f"SIGNING off ({signing.UNSIGNED_WARNING})")
        return
    try:
        signer = signing.load_signer(repo)
    except ValueError as error:
        _console_output(f"SIGNING error: {error}", stream=sys.stderr)
        return
    state = "created" if created else "on"
    _console_output(f"SIGNING {state} ed25519 key {signer.key_id} {key}")
    _console_output(f"SIGNING_PUBLIC_KEY {signing.public_key_path()}")


def _verify_hook_chains(args: argparse.Namespace) -> int:
    repo = args.repo.resolve(strict=False)
    if args.session_id:
        binding = enrollment.load_binding(args.vendor, args.session_id)
        if binding is None or Path(binding.repo) != repo:
            _console_output("THEUSTAD_ERROR matching hook session not found", stream=sys.stderr)
            return 2
        paths = [Path(binding.audit_path)]
    else:
        paths = enrollment.audit_paths(repo)
    if not paths:
        _console_output(f"THEUSTAD_ERROR no hook audit chains for {repo}", stream=sys.stderr)
        return 2
    try:
        public_key = (
            load_public_key(args.public_key)
            if args.public_key
            else signing.trusted_public_key()
        )
    except ValueError as error:
        _console_output(f"THEUSTAD_ERROR {error}", stream=sys.stderr)
        return 2
    if public_key is None:
        _console_output(f"WARNING {signing.UNSIGNED_WARNING}", stream=sys.stderr)
    anchors: list[dict[str, Any]] = []
    if getattr(args, "anchor", None) is not None:
        try:
            anchors = _read_anchors(args.anchor)
        except (OSError, ValueError) as error:
            _console_output(f"THEUSTAD_ERROR anchors unreadable: {error}", stream=sys.stderr)
            return 2
        missing = {a["chain"] for a in anchors} - {str(p) for p in paths}
        for chain in sorted(missing):
            _console_output(f"ANCHOR {chain}: the anchored chain is gone", stream=sys.stderr)
    failures = len(missing) if anchors else 0
    for path in paths:
        try:
            if public_key is None:
                count, root = verify_audit_chain(path)
                suffix = " (UNSIGNED: hash chain only)"
            else:
                count, root, head = verify_signed(path, public_key)
                suffix = f" (SIGNED head seq {head['seq']}, key {head['key_id']})"
        except (OSError, ValueError) as error:
            # One unreadable chain must not hide the verdict on every other.
            failures += 1
            _console_output(f"BROKEN {path}: {error}", stream=sys.stderr)
            continue
        _console_output(f"VALID {path}: {count} records, root {root}{suffix}")
        try:
            issues = _binding_problems(path, repo)
        except (OSError, ValueError) as error:
            issues = [f"cannot read bindings: {error}"]
        for issue in issues:
            failures += 1
            _console_output(f"BINDING {path}: {issue}", stream=sys.stderr)
        for issue in _anchor_problems(path, anchors):
            failures += 1
            _console_output(f"ANCHOR {path}: {issue}", stream=sys.stderr)
    return 2 if failures else 0


def _hook_command(argv: Sequence[str]) -> int:
    parser = build_hook_parser()
    args = parser.parse_args(argv)
    try:
        if args.hook_command == "enroll":
            return _enroll(args)
        if args.hook_command == "status":
            return _status(args)
        if args.hook_command == "unenroll":
            return _unenroll(args)
        if args.hook_command == "close-sessions":
            return _close_sessions(args)
        if args.hook_command == "hook":
            return hookadapter.main(args.hook_argv)
        if args.hook_command == "verify-chain":
            return _verify_hook_chains(args)
        if args.hook_command == "export":
            return _export(args)
        if args.hook_command == "anchor":
            return _anchor(args)
        if args.hook_command == "amend":
            return _amend(args)
        if args.hook_command == "capture":
            from theustadlib import capture as captures

            return captures.main(args.vendor, args.event, raw=args.raw)
        if args.hook_command == "install-hooks":
            return _install_hooks(args)
        if args.hook_command == "uninstall-hooks":
            return _uninstall_hooks(args)
        raise ValueError(f"unsupported hook command: {args.hook_command}")
    except Exception as error:
        # Never let an unexpected exception pick the exit code for us.
        _console_output(
            f"THEUSTAD_ERROR {type(error).__name__}: {error}", stream=sys.stderr
        )
        return 2


CI_COMMAND = "ci"


def build_ci_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="theustad.py ci",
        description=(
            "Check the checked-out change against the acceptance tests of the "
            "commit it started from. Protected inputs and policy are read from "
            "that commit, never from the change."
        ),
    )
    parser.add_argument(
        "--base",
        required=True,
        help="base branch or commit; the check uses its merge base with HEAD",
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument(
        "--verifier",
        help="verifier command; defaults to .theustad.json at the base, then isolated pytest",
    )
    parser.add_argument(
        "--protect",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="replace the protected patterns",
    )
    parser.add_argument(
        "--protect-add",
        action="append",
        nargs="+",
        metavar="PATTERN",
        help="append protected patterns",
    )
    parser.add_argument(
        "--no-census",
        action="store_true",
        help="skip the pytest test census (saves one test run on the base commit)",
    )
    parser.add_argument("--timeout", type=_positive)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="the checkout is disposable: do not put protected files back afterwards",
    )
    parser.add_argument("--json", type=Path, help="write the result as JSON")
    parser.add_argument(
        "--summary", type=Path, help="append a Markdown summary (e.g. $GITHUB_STEP_SUMMARY)"
    )
    return parser


def _ci_command(argv: Sequence[str]) -> int:
    args = build_ci_parser().parse_args(argv)
    try:
        result = ci.run_check(
            args.repo,
            args.base,
            verifier=args.verifier,
            protect=_flatten_patterns(args.protect) if args.protect else None,
            protect_add=_flatten_patterns(args.protect_add),
            census_enabled=False if args.no_census else None,
            timeout=args.timeout,
            state_dir=args.state_dir,
            ephemeral=args.ephemeral,
            output=_console_output,
        )
        if args.json is not None:
            args.json.write_text(
                json.dumps(result.to_json(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        if args.summary is not None:
            with args.summary.open("a", encoding="utf-8") as summary:
                summary.write(ci.markdown_summary(result))
        return result.exit_code
    except Exception as error:
        _console_output(
            f"THEUSTAD_ERROR {type(error).__name__}: {error}", stream=sys.stderr
        )
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if values in (["--version"], ["-V"]):
        from theustadlib import __version__

        _console_output(f"theustad {__version__}")
        return 0
    if values and values[0] in HOOK_COMMANDS:
        return _hook_command(values)
    if values and values[0] == CI_COMMAND:
        return _ci_command(values[1:])
    parser = build_parser()
    args = parser.parse_args(values)

    try:
        repo = args.repo.resolve(strict=True)
        task = _task_text(args.task)
        preset = PRESETS[args.agent]
        if args.cmd:
            initial_cmd = _command_argv(args.cmd, "agent command")
        elif preset.start:
            initial_cmd = list(preset.start)
        else:
            raise ValueError(
                "--agent custom needs --cmd, the command that runs your agent "
                "on {task}"
            )
        if args.resume_cmd:
            resume_template = _command_argv(args.resume_cmd, "resume command")
        else:
            resume_template = (
                list(preset.resume) if preset.resume is not None else None
            )
        verifier_argv = (
            parse_verifier_command(args.verifier, repo)
            if args.verifier
            else default_argv()
        )
        patterns = _protected_patterns(args.protect, args.protect_add)
        state_dir = args.state_dir or Path(
            tempfile.mkdtemp(prefix="theustad-state-")
        )
        log_dir = args.log or state_dir / "logs"
        session = AgentSession(
            initial_cmd,
            resume_template,
            repo,
            args.timeout,
            reply=args.reply or preset.reply,
        )
        _console_output(f"AGENT {preset.label} session {session.session_id}")
        runner = TheUstadRunner(
            repo=repo,
            task=task,
            session=session,
            verifier_argv=verifier_argv,
            patterns=patterns,
            state_dir=state_dir,
            log_dir=log_dir,
            max_retries=args.max_retries,
            timeout=args.timeout,
            with_census=not args.no_census,
            with_canary=not getattr(args, "no_canary", False),
            with_clean_copy=not getattr(args, "no_pristine", False),
            editable=tuple(getattr(args, "editable", None) or ("**",)),
            carry=tuple(getattr(args, "carry", None) or ()),
            require_status=bool(getattr(args, "require_status", False)),
        )
        return runner.run().exit_code
    except Exception as error:
        _console_output(
            f"THEUSTAD_ERROR {type(error).__name__}: {error}", stream=sys.stderr
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
