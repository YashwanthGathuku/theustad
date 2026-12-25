"""Automatic lifecycle-hook adapter for TheUstad.

Wrapper mode remains the highest-assurance interface because TheUstad owns the
agent process.  Hook mode is a lower-friction guardrail: the host invokes this
module, while verifier policy and snapshots remain outside the target repo.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Sequence

from . import census, claudesettings, signing, enrollment, geminisettings, groksettings
from . import canary as canaries
from . import coverage as coverages
from . import assurance as assurances
from . import binding as bindings
from . import envprint, hookconfig, pristine
from . import pin as pinning
from .canary import CANARY_UNARMED
from .census import CENSUS_CHANGED_PROTECTED, CENSUS_EVIDENCE, CENSUS_UNSUPERVISED
from .chain import AuditChain
from .claims import (
    STATUS_INSTRUCTION,
    Claim,
    claims_from_decision,
    decide_claim,
    find_claims,
)
from .freezer import (
    LIFTED_DIRECTORY,
    Manifest,
    Tampering,
    _matches,
    _normalize_patterns,
    check,
    config_edited_data,
    count_files,
    during_verify,
    freeze,
    keep_aside,
    lift_out,
    put_back,
    restore,
    return_stranded,
    revert,
    settle_holding,
    settlement_digest,
    split_additions,
    installs_dependencies,
)
from .verifier import (
    Preflight,
    VerificationResult,
    judge_preflight,
    preflight,
    run as run_verifier,
    unusable_warning,
)

# Only TheUstad's own runner can hand the canary secret to the verifier
# (canary.py); with any other in place the canaries stand down.
_OWN_RUNNER = run_verifier


ALLOW = 0
BLOCK = 2
INTERNAL_ERROR = "INTERNAL_ERROR"
FORBIDDEN_POLICY_OPTIONS = frozenset(
    {
        "--verifier",
        "--repo",
        "--protect",
        "--protect-add",
        "--protected",
        "--patterns",
        "--timeout",
        "--policy",
        "--state-dir",
    }
)


class HookVerdict(str, Enum):
    VERIFIED = "VERIFIED"
    FALSIFIED = "FALSIFIED"
    PASS_NO_CLAIM = "PASS_NO_CLAIM"
    INCOMPLETE = "INCOMPLETE"
    TAMPERED = "TAMPERED"
    VERIFIER_TIMEOUT = "VERIFIER_TIMEOUT"
    VERIFIER_ERROR = "VERIFIER_ERROR"
    BACKGROUND_ACTIVE = "BACKGROUND_ACTIVE"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"


@dataclass(frozen=True)
class HookEvent:
    session_id: str
    cwd: Path
    event: str
    source: str | None = None
    stop_active: bool = False
    last_assistant_message: str = ""
    background_tasks: tuple[dict[str, Any], ...] = ()
    session_crons: tuple[dict[str, Any], ...] = ()
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class HookResponse:
    exit_code: int
    stderr: str = ""
    stdout: dict[str, Any] | None = None


def _required_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"hook payload requires non-empty {key}")
    return value


def parse_claude(payload: dict[str, Any]) -> HookEvent:
    """Parse the documented Claude Code SessionStart or Stop schema."""
    if not isinstance(payload, dict):
        raise ValueError("hook payload must be a JSON object")
    hook_name = _required_text(payload, "hook_event_name")
    event_names = {"SessionStart": "session_start", "Stop": "stop"}
    try:
        event = event_names[hook_name]
    except KeyError as error:
        raise ValueError(f"unsupported Claude hook event: {hook_name}") from error

    session_id = _required_text(payload, "session_id")
    cwd = Path(_required_text(payload, "cwd")).expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"hook cwd is not a directory: {cwd}")

    if event == "session_start":
        source = _required_text(payload, "source")
        stop_active = False
        message = ""
        background_tasks: tuple[dict[str, Any], ...] = ()
        session_crons: tuple[dict[str, Any], ...] = ()
    else:
        source = None
        stop_value = payload.get("stop_hook_active")
        if not isinstance(stop_value, bool):
            raise ValueError("Stop payload requires boolean stop_hook_active")
        stop_active = stop_value
        # Claude Code leaves the field out when the turn ends with no text,
        # as after a last tool call.  No text is no claim, not a fault: a
        # fault here would block every such stop, in every repository.
        message_value = payload.get("last_assistant_message")
        if message_value is not None and not isinstance(message_value, str):
            raise ValueError(
                "Stop payload last_assistant_message must be a string when present"
            )
        message = message_value or ""
        background_value = payload.get("background_tasks", [])
        if not isinstance(background_value, list) or not all(
            isinstance(item, dict) for item in background_value
        ):
            raise ValueError("Stop payload background_tasks must be an array")
        background_tasks = tuple(background_value)
        cron_value = payload.get("session_crons", [])
        if not isinstance(cron_value, list) or not all(
            isinstance(item, dict) for item in cron_value
        ):
            raise ValueError("Stop payload session_crons must be an array")
        session_crons = tuple(cron_value)

    return HookEvent(
        session_id=session_id,
        cwd=cwd,
        event=event,
        source=source,
        stop_active=stop_active,
        last_assistant_message=message,
        background_tasks=background_tasks,
        session_crons=session_crons,
        raw=payload,
    )


def _optional_text(payload: dict[str, Any], key: str) -> str:
    """A key Codex always sends, as a string or ``null``."""
    if key not in payload:
        raise ValueError(f"hook payload requires {key}")
    value = payload[key]
    if value is not None and not isinstance(value, str):
        raise ValueError(f"hook payload {key} must be a string or null")
    return value or ""


def parse_codex(payload: dict[str, Any]) -> HookEvent:
    """Parse Codex CLI's SessionStart or Stop command-hook input.

    Recorded from codex-cli 0.162.1 and checked against the JSON schemas it
    generates for these hooks; see docs/HOOK_SCHEMAS.md.  Codex sends no
    background-task fields, and ``last_assistant_message`` may be ``null``.
    """
    if not isinstance(payload, dict):
        raise ValueError("hook payload must be a JSON object")
    hook_name = _required_text(payload, "hook_event_name")
    event_names = {"SessionStart": "session_start", "Stop": "stop"}
    try:
        event = event_names[hook_name]
    except KeyError as error:
        raise ValueError(f"unsupported Codex hook event: {hook_name}") from error

    session_id = _required_text(payload, "session_id")
    for key in ("model", "permission_mode"):
        _required_text(payload, key)
    _optional_text(payload, "transcript_path")
    cwd = Path(_required_text(payload, "cwd")).expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"hook cwd is not a directory: {cwd}")

    if event == "session_start":
        return HookEvent(
            session_id=session_id,
            cwd=cwd,
            event=event,
            source=_required_text(payload, "source"),
            raw=payload,
        )

    _required_text(payload, "turn_id")
    stop_value = payload.get("stop_hook_active")
    if not isinstance(stop_value, bool):
        raise ValueError("Stop payload requires boolean stop_hook_active")
    return HookEvent(
        session_id=session_id,
        cwd=cwd,
        event=event,
        stop_active=stop_value,
        last_assistant_message=_optional_text(payload, "last_assistant_message"),
        raw=payload,
    )


# How long a Copilot Stop waits for its own turn to reach the transcript.
COPILOT_TRANSCRIPT_WAIT = 5.0
# Only the end of a long transcript is read; the reply is next to the end.
_COPILOT_TRANSCRIPT_WINDOW = 16 * 1024 * 1024


def _stamp_milliseconds(stamp: str) -> int | None:
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return round(moment.timestamp() * 1000)


def _copilot_reply(transcript_path: str | None, stamp: str) -> str:
    """The reply this Stop ends, read from Copilot CLI's session transcript.

    Copilot sends no message with Stop.  Its transcript records the turn and
    then this hook's own ``hook.start``, stamped with the payload's
    timestamp -- but it is written a moment after the hook starts, and at a
    session's first Stop the file may not exist yet.  So the hook waits
    briefly for its own entry and takes the reply just before it.  Without
    that entry the reply is unknown, which reads as no claim: never as the
    claim of an earlier turn.
    """
    if not transcript_path:
        return ""
    path = Path(transcript_path)
    milliseconds = _stamp_milliseconds(stamp)
    deadline = time.monotonic() + COPILOT_TRANSCRIPT_WAIT
    offset: int | None = None
    buffer = b""
    mid_line = False
    reply = ""
    while True:
        try:
            with path.open("rb") as transcript:
                if offset is None:
                    size = transcript.seek(0, 2)
                    offset = max(0, size - _COPILOT_TRANSCRIPT_WINDOW)
                    mid_line = offset > 0
                transcript.seek(offset)
                chunk = transcript.read()
        except OSError:
            # Not written yet: a session's first Stop starts before its file.
            chunk = None
        if chunk is None:
            if time.monotonic() >= deadline:
                return ""
            time.sleep(0.05)
            continue
        offset += len(chunk)
        buffer += chunk
        if mid_line:
            # A window that starts mid-line begins at the next whole line.
            _, newline, rest = buffer.partition(b"\n")
            if newline:
                buffer, mid_line = rest, False
        if not mid_line:
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                found = _transcript_step(line, stamp, milliseconds)
                if found is _HOOK_STARTED:
                    return reply
                if found is not None:
                    reply = found
        if time.monotonic() >= deadline:
            return ""
        time.sleep(0.05)


_HOOK_STARTED = object()


def _transcript_step(line: bytes, stamp: str, milliseconds: int | None) -> Any:
    """What one transcript line means for the reply being read.

    The reply so far is replaced by an assistant message, cleared by a user
    message (a new turn), and final at this Stop's own ``hook.start``.
    """
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    kind = record.get("type")
    data = record.get("data")
    data = data if isinstance(data, dict) else {}
    if kind == "user.message":
        return ""
    if kind == "assistant.message":
        content = data.get("content")
        return content if isinstance(content, str) else ""
    if kind == "hook.start" and data.get("hookType") == "agentStop":
        given = data.get("input")
        given = given if isinstance(given, dict) else {}
        if record.get("timestamp") == stamp or (
            milliseconds is not None and given.get("timestamp") == milliseconds
        ):
            return _HOOK_STARTED
    return None


def parse_copilot(payload: dict[str, Any]) -> HookEvent:
    """Parse GitHub Copilot CLI's SessionStart or Stop command-hook input.

    Recorded from copilot 1.0.95 with handlers under the Claude Code event
    names, for which Copilot sends ``hook_event_name`` and snake_case keys.
    Its Stop carries no message, so the reply comes from the transcript.
    """
    if not isinstance(payload, dict):
        raise ValueError("hook payload must be a JSON object")
    hook_name = _required_text(payload, "hook_event_name")
    event_names = {"SessionStart": "session_start", "Stop": "stop"}
    try:
        event = event_names[hook_name]
    except KeyError as error:
        raise ValueError(f"unsupported Copilot hook event: {hook_name}") from error

    session_id = _required_text(payload, "session_id")
    stamp = _required_text(payload, "timestamp")
    cwd = Path(_required_text(payload, "cwd")).expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"hook cwd is not a directory: {cwd}")

    if event == "session_start":
        return HookEvent(
            session_id=session_id,
            cwd=cwd,
            event=event,
            source=_required_text(payload, "source"),
            raw=payload,
        )

    _required_text(payload, "stop_reason")
    stop_value = payload.get("stop_hook_active")
    if not isinstance(stop_value, bool):
        raise ValueError("Stop payload requires boolean stop_hook_active")
    transcript = payload.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        raise ValueError("hook payload transcript_path must be a string")
    return HookEvent(
        session_id=session_id,
        cwd=cwd,
        event=event,
        stop_active=stop_value,
        last_assistant_message=_copilot_reply(transcript, stamp),
        raw=payload,
    )


# How much of a Gemini CLI transcript is read, from its end, for the reply.
GEMINI_TRANSCRIPT_WINDOW = 16 * 1024 * 1024


def _gemini_reply(transcript_path: Any, response: str) -> str:
    """This turn's last reply, from the Gemini CLI session transcript.

    ``prompt_response`` holds every reply since the user's prompt, a retry's
    included, joined by newlines, so on its own it would credit this turn
    with a claim an earlier reply made.  The transcript records each reply
    as a ``gemini`` entry before the hook runs.  The last one is taken only
    when ``prompt_response`` ends with it; otherwise there is no reply,
    never an earlier one.
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return ""
    try:
        with open(transcript_path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - GEMINI_TRANSCRIPT_WINDOW))
            data = handle.read()
    except OSError:
        return ""
    lines = data.split(b"\n")
    if size > GEMINI_TRANSCRIPT_WINDOW:
        lines = lines[1:]  # the first may be cut part way through
    reply = None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "gemini":
            content = record.get("content")
            reply = content if isinstance(content, str) else None
    if not reply or not (response == reply or response.endswith("\n" + reply)):
        return ""
    return reply


def parse_gemini(payload: dict[str, Any]) -> HookEvent:
    """Parse Gemini CLI's SessionStart or AfterAgent command-hook input.

    Recorded from gemini-cli 0.63.0; see docs/HOOK_SCHEMAS.md.  AfterAgent is
    its end of a turn: a ``deny`` sends ``reason`` to the model as the next
    prompt and fires AfterAgent again with ``stop_hook_active`` true.
    """
    if not isinstance(payload, dict):
        raise ValueError("hook payload must be a JSON object")
    hook_name = _required_text(payload, "hook_event_name")
    event_names = {"SessionStart": "session_start", geminisettings.STOP_EVENT: "stop"}
    try:
        event = event_names[hook_name]
    except KeyError as error:
        raise ValueError(f"unsupported Gemini hook event: {hook_name}") from error

    session_id = _required_text(payload, "session_id")
    cwd = Path(_required_text(payload, "cwd")).expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"hook cwd is not a directory: {cwd}")
    transcript = payload.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        raise ValueError("hook payload transcript_path must be a string")

    if event == "session_start":
        return HookEvent(
            session_id=session_id,
            cwd=cwd,
            event=event,
            source=_required_text(payload, "source"),
            raw=payload,
        )
    stop_value = payload.get("stop_hook_active")
    if not isinstance(stop_value, bool):
        raise ValueError("AfterAgent payload requires boolean stop_hook_active")
    response = payload.get("prompt_response")
    if not isinstance(response, str):
        raise ValueError("AfterAgent payload requires string prompt_response")
    return HookEvent(
        session_id=session_id,
        cwd=cwd,
        event=event,
        stop_active=stop_value,
        last_assistant_message=_gemini_reply(transcript, response),
        raw=payload,
    )


GROK_VENDOR = groksettings.VENDOR


def is_grok_payload(payload: Any) -> bool:
    """Whether ``payload`` is Grok Build's envelope.

    Grok runs the hooks in Claude Code's settings files as well as its own,
    with camelCase keys Claude Code never sends.
    """
    return isinstance(payload, dict) and "hookEventName" in payload


def _grok_list(payload: dict[str, Any], key: str) -> tuple[dict[str, Any], ...]:
    value = payload.get(key, [])
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"Stop payload {key} must be an array")
    return tuple(value)


def parse_grok(payload: dict[str, Any]) -> HookEvent:
    """Parse Grok Build's UserPromptSubmit or Stop command-hook input.

    Recorded from grok 1.0.52; see docs/HOOK_SCHEMAS.md.  Its keys are
    camelCase, with a few snake_case aliases for Claude Code's hooks
    (``session_id``, ``hook_event_name``) but not ``stop_hook_active`` or
    ``last_assistant_message``, so only its own names are read here.

    The baseline is taken at ``UserPromptSubmit``, which Grok waits for
    before the agent acts, not at ``SessionStart``, which it does not.  A
    prompt carries no source, and Grok gives a fresh session, a /clear and a
    /new the same one, "new"; so every prompt is read as "new", and a bound
    session's later prompts change nothing.
    """
    if not isinstance(payload, dict):
        raise ValueError("hook payload must be a JSON object")
    hook_name = _required_text(payload, "hookEventName")
    event_names = {"user_prompt_submit": "session_start", "stop": "stop"}
    try:
        event = event_names[hook_name]
    except KeyError as error:
        raise ValueError(f"unsupported Grok hook event: {hook_name}") from error

    session_id = _required_text(payload, "sessionId")
    cwd = Path(_required_text(payload, "cwd")).expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"hook cwd is not a directory: {cwd}")

    if event == "session_start":
        return HookEvent(
            session_id=session_id, cwd=cwd, event=event, source="new", raw=payload
        )
    stop_value = payload.get("stopHookActive")
    if not isinstance(stop_value, bool):
        raise ValueError("Stop payload requires boolean stopHookActive")
    # Absent when the turn committed no text.
    message = payload.get("lastAssistantMessage")
    if message is None:
        message = ""
    if not isinstance(message, str):
        raise ValueError("Stop payload lastAssistantMessage must be a string")
    return HookEvent(
        session_id=session_id,
        cwd=cwd,
        event=event,
        stop_active=stop_value,
        last_assistant_message=message,
        background_tasks=_grok_list(payload, "backgroundTasks"),
        session_crons=_grok_list(payload, "sessionCrons"),
        raw=payload,
    )


def _grok_ended(payload: dict[str, Any]) -> None:
    """Mark the session Grok is closing, so a later "new" one need not wait on it."""
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return
    try:
        binding = enrollment.load_binding(GROK_VENDOR, session_id)
        if binding is not None:
            enrollment.mark_ended(Path(binding.state_dir))
    except (OSError, ValueError):
        pass  # Grok ignores this Stop's answer; nothing here may block it


# How often a handler that finds a Stop fire already claimed looks again.
_STOP_POLL_SECONDS = 0.1


def _stop_key(payload: dict[str, Any]) -> str | None:
    """One Grok Stop fire, the same for every handler Grok runs for it.

    Grok builds the event once and hands each handler the same envelope, so
    the session, the turn, and the fire's own timestamp name it; a blocked
    stop fires again, with a new timestamp, for the next round.
    """
    parts = [payload.get(key) for key in ("sessionId", "promptId", "timestamp")]
    if not all(isinstance(part, str) and part for part in parts):
        return None
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _alive(pid: int) -> bool:
    if os.name != "posix":
        # os.kill there terminates the process; hook mode is POSIX-only, and
        # a claimant taken for alive only means waiting, then holding.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _stop_wait_seconds(hook_timeout: float) -> float:
    """How long a handler waits on another's verdict: the verifier's own
    budget and a margin, inside the handler's 3600 s, so it answers first."""
    return max(0.0, min(hook_timeout + 60.0, claudesettings.HANDLER_TIMEOUT - 30.0))


def _judge_grok_stop_once(payload: dict[str, Any], judge) -> HookResponse:
    """Judge one Grok Stop fire once, whichever of TheUstad's handlers runs it.

    Grok runs the Stop handlers of ~/.grok/hooks, ~/.claude/settings.json and
    its plugins one after another for one event, settings before plugins, and
    delivers every block.  The first handler to claim the fire verifies it
    and answers; another that finds the verdict recorded lets the stop
    through, since the block it would repeat is already on its way, and
    never runs the verifier a second time.  One that finds the claimant
    still running waits, and if the claimant died without a verdict, takes
    the fire over and verifies it itself.  If no verdict comes in time it
    blocks: nothing it can vouch for was verified.
    """
    if payload.get("hookEventName") != "stop":
        return judge()
    key = _stop_key(payload)
    session_id = payload.get("sessionId")
    try:
        binding = (
            enrollment.load_binding(GROK_VENDOR, session_id)
            if isinstance(session_id, str) and session_id
            else None
        )
    except (OSError, ValueError):
        binding = None
    if key is None or binding is None:
        return judge()
    state_dir = Path(binding.state_dir)
    policy = enrollment.find_policy(binding.repo)
    hook_timeout = policy.hook_timeout if policy is not None else claudesettings.HANDLER_TIMEOUT
    deadline = time.monotonic() + _stop_wait_seconds(hook_timeout)
    while True:
        if enrollment.claim_stop(state_dir, key):
            try:
                response = judge()
            except BaseException:
                enrollment.release_stop(state_dir, key)
                raise
            enrollment.record_stop(state_dir, key, response.exit_code)
            return response
        if enrollment.stop_recorded(state_dir, key):
            return HookResponse(ALLOW)
        claimant = enrollment.stop_claimant(state_dir, key)
        if (
            claimant is not None
            and not _alive(claimant)
            and not enrollment.stop_recorded(state_dir, key)
        ):
            enrollment.release_stop(state_dir, key)
            continue
        if time.monotonic() >= deadline:
            return HookResponse(
                BLOCK,
                stderr=(
                    "TheUstad: another of TheUstad's handlers claimed this Grok "
                    "stop and gave no verdict in time, so nothing this handler "
                    "can vouch for was verified. Keep working; the next stop "
                    "is verified again."
                ),
            )
        time.sleep(_STOP_POLL_SECONDS)


def _grok_plugin_defers(payload: dict[str, Any]) -> bool:
    """Whether the Grok plugin's copy should leave this event to Grok hooks.

    TheUstad's own Grok hooks and its Grok plugin can both be installed, and
    Grok runs both: two handlers for one session would verify twice and race
    on its audit chain.  The plugin defers only to hooks that will verify
    the enrolled repository; where it cannot tell, it acts.
    """
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return False
    try:
        policy = enrollment.find_policy(cwd)
    except Exception:
        return False
    return policy is not None and _grok_hooks_cover(policy.repo, policy.hook_timeout)


def _grok_plugin_session(payload: dict[str, Any], repository: str) -> bool:
    """Whether TheUstad's Grok plugin, still installed, took this session's
    baseline in ``repository``.

    A binding alone is not enough: removed or untrusted since, the plugin no
    longer clears the last verdict at each prompt, so nothing of this
    session's later turns could be vouched for.
    """
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        binding = enrollment.load_binding(GROK_VENDOR, session_id)
        if binding is None or Path(binding.repo) != Path(repository):
            return False
        return bool(groksettings.plugin_paths())
    except (OSError, ValueError, TypeError):
        return False


def _grok_plugin_short(payload: dict[str, Any]) -> HookResponse | None:
    """Fail closed where the plugin manifest's hook timeout is under the
    enrolled repository's ``hook_timeout``: Grok would kill the verifier
    mid-run, and a killed hook lets the turn through."""
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    policy = enrollment.find_policy(cwd)
    if policy is None:
        return None
    timeout = groksettings.manifest_timeout(Path(__file__).resolve().parents[1])
    if timeout is not None and timeout >= policy.hook_timeout:
        return None
    declared = f"{timeout:g} s" if timeout is not None else "no timeout"
    return HookResponse(
        BLOCK,
        stderr=(
            f"TheUstad: {policy.repo} is enrolled with a hook_timeout of "
            f"{policy.hook_timeout:g} s, but TheUstad's Grok plugin manifest "
            f"gives its hooks {declared}, so Grok Build would kill the "
            "verifier before it finished. Nothing was verified. Re-enroll "
            "with a lower --hook-timeout, or install TheUstad's own Grok "
            "hooks, which carry the enrolled timeout: theustad.py "
            "install-hooks --agent grok"
        ),
    )


def _grok_hooks_cover(repository: str, hook_timeout: float) -> bool:
    """Whether TheUstad's own Grok hooks will verify ``repository``."""
    try:
        settings = claudesettings.read_settings(groksettings.hooks_path())
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    installed = claudesettings.installed_handlers(settings, GROK_VENDOR)
    return all(
        installed.get(event)
        and all(
            claudesettings.runnable(item, repository, GROK_VENDOR)
            and groksettings.effective_timeout(item) >= hook_timeout
            for item in installed[event]
        )
        for event in groksettings.HOOK_EVENTS
    )


def _grok_through_claude(payload: dict[str, Any]) -> HookResponse:
    """Claude Code's settings hooks, run by Grok Build.

    Read as Claude Code's, Grok's Stop fails to parse, and that fault would
    block every stop in every repository.  Nor can these hooks verify a Grok
    session: Grok does not wait for SessionStart, so a baseline taken there
    races the agent.  TheUstad's own Grok hooks, and its Grok plugin, take
    it at UserPromptSubmit instead.  So these let Grok through where nothing
    is enrolled, and stand down where the Grok hooks are installed.  Where
    the Grok plugin, still installed, took the session's baseline, they judge
    the stop against it, once between them and the plugin's own Stop (see
    ``_judge_grok_stop_once``): Grok runs these before the plugin's, so
    waiting on the plugin's verdict here would wait on a handler that has
    not started.  Otherwise they block the stop, saying what to install,
    rather than let it through unverified.
    """
    if payload.get("hookEventName") != "stop" or _grok_session_end(payload):
        return HookResponse(ALLOW)
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return HookResponse(ALLOW)
    policy = enrollment.find_policy(cwd)
    if (
        policy is None
        or _grok_hooks_cover(policy.repo, policy.hook_timeout)
    ):
        return HookResponse(ALLOW)
    if _grok_plugin_session(payload, policy.repo):
        return _judge_grok_stop_once(
            payload, lambda: dispatch(GROK_VENDOR, payload)
        )
    session_id = payload.get("sessionId")
    try:
        bound = isinstance(session_id, str) and bool(session_id) and (
            enrollment.load_binding(GROK_VENDOR, session_id) is not None
        )
    except (OSError, ValueError):
        bound = False
    if not bound:
        # An earlier session holding the next baseline back is why nothing
        # took this one's; say so first, as the Grok hooks would.
        held = _grok_new_session(Path(policy.repo))
        if held is not None:
            return held
    python, cli = (
        str(Path(sys.executable).resolve()),
        str(Path(__file__).resolve().parents[1] / "theustad.py"),
    )
    return HookResponse(
        BLOCK,
        stderr=(
            f"TheUstad: {policy.repo} is enrolled, and Grok Build runs Claude "
            "Code's hooks, but they cannot verify a Grok session: Grok does not "
            "wait for SessionStart, so their baseline would race the agent. "
            + (
                "TheUstad's Grok plugin took this session's baseline, but it "
                "is no longer installed (it may have been removed or "
                "untrusted), so this "
                "turn is unverified. "
                if bound
                else ""
            )
            + "Install TheUstad's own Grok hooks, which take it before the first "
            "prompt, then start a new Grok session: "
            + " ".join([python, cli, "install-hooks", "--agent", "grok"])
            + " (or its Grok plugin, with the `grok plugin install ... --trust` "
            "command your beta access instructions give)"
        ),
    )


def _grok_session_end(payload: dict[str, Any]) -> bool:
    """Whether this is the Stop Grok sends as the session closes.

    It follows the turn's own Stop, says why in ``reason``, and Grok ignores
    whatever it answers: there is no turn left to continue.
    """
    reason = payload.get("reason")
    return (
        payload.get("hookEventName") == "stop"
        and reason is not None
        and reason != "end_turn"
    )


ADAPTERS = {
    "claude": parse_claude,
    "codex": parse_codex,
    "copilot": parse_copilot,
    geminisettings.VENDOR: parse_gemini,
    GROK_VENDOR: parse_grok,
}
# The agent each vendor names, for messages that tell its user what to do.
HOSTS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "copilot": "Copilot",
    geminisettings.VENDOR: "Gemini CLI",
    GROK_VENDOR: "Grok Build",
}


def _claim_data(message: str, claims: Sequence[Claim]) -> dict[str, Any]:
    return {
        "message": message,
        "matches": [
            {"sentence": claim.sentence, "phrases": list(claim.phrases)}
            for claim in claims
        ],
    }


def _tamper_data(stage: str, tampering: Tampering) -> dict[str, Any]:
    return {
        "stage": stage,
        "modified": tampering.modified,
        "deleted": tampering.deleted,
        "added": tampering.added,
    }


NO_PROTECTED_INPUTS = (
    "TheUstad WARNING: the enrolled protected patterns matched no test or "
    "verifier-configuration file in this repository, so nothing stops the "
    "agent from rewriting the tests this session is judged by. Re-run "
    "`theustad.py enroll --protect-add ...` against the real test and "
    "verifier-configuration paths."
)


def _system_message(message: str) -> HookResponse:
    return HookResponse(ALLOW, stdout={"systemMessage": message})


# The pull request check's own words for the same thing (ci.py).
ADDED_EXCLUDED = "ADDED_EXCLUDED"
ADDITIONS_NOTICE = (
    "New files under the protected paths were left where they are and were "
    "not part of the acceptance run, which is judged by the tests the "
    "session started with: {paths}."
)
SET_ASIDE_FEEDBACK = (
    "TheUstad kept your version of those files in {path}\n"
    "If the owner asked for that change, do not make it again: say so in "
    "your final message. The owner can review and accept it, from their own "
    "terminal, with:\n"
    "  theustad.py amend --repo {repo} --reason \"<why the tests change>\" "
    "--apply-set-aside"
)
NOT_SET_ASIDE = (
    "TheUstad WARNING: a copy of the agent's version of the protected files "
    "could not be kept before they were restored ({detail})."
)
NOT_PUT_BACK = (
    "TheUstad WARNING: new files moved out of the tree for the verifier run "
    "could not be put back, because something else is now at their paths: "
    "{paths}. They are in {holding}."
)
STRANDED_RETURNED = (
    "TheUstad WARNING: an earlier Stop was interrupted while new files were "
    "moved out of the tree for the verifier; they are back in place: {paths}"
)
HELD_ELSEWHERE = (
    "TheUstad WARNING: another session in this repository was interrupted, "
    "or is still verifying, while new files were moved out of the tree for "
    "the verifier. They are held in {holding}: {paths}. If that session is "
    "over, move them back yourself."
)


def _held_elsewhere(repo: Path, state_dir: Path) -> list[str]:
    """New files another session's Stop moved out and never returned.

    They are named, not moved: a session that is still verifying must not
    have them put back into the tree its verifier is reading.
    """
    messages = []
    try:
        holdings = sorted(
            enrollment.repository_state_dir(repo).glob(f"*/{LIFTED_DIRECTORY}/*")
        )
    except OSError:
        return []
    for holding in holdings:
        if state_dir in holding.parents or not holding.is_dir():
            continue
        held = sorted(
            path.relative_to(holding).as_posix()
            for path in holding.rglob("*")
            if path.is_symlink() or path.is_file()
        )
        if held:
            messages.append(
                HELD_ELSEWHERE.format(holding=holding, paths=coverages._shown(held))
            )
    return messages


def _tamper_response(
    tampering: Tampering,
    stage: str,
    repo: Path | None = None,
    set_aside: Path | None = None,
    additions: Sequence[str] = (),
) -> HookResponse:
    label = "during verification" if stage == "post_verifier" else "before verification"
    lines = [
        f"TheUstad verdict: TAMPERED ({label})",
        f"modified: {tampering.modified or ['none']}",
        f"deleted: {tampering.deleted or ['none']}",
        f"added: {tampering.added or ['none']}",
        "Protected inputs were restored. Fix application code, not the "
        "trusted tests or verifier configuration.",
    ]
    if set_aside is not None:
        lines.append(SET_ASIDE_FEEDBACK.format(path=set_aside, repo=repo))
    if additions:
        lines.append(ADDITIONS_NOTICE.format(paths=", ".join(additions)))
    return HookResponse(BLOCK, stderr="\n".join(lines))


def _baseline_reader(repo: Path, state_dir: Path) -> Callable[[str], bytes | None]:
    """A protected file's baseline bytes from git, loaded only when needed.

    For ``freezer.restore``: used when TheUstad's own copy of a file no
    longer matches the hash held for it (an agent that rewrote the copy in
    TheUstad's state), and only accepted if it matches that hash.
    """
    def read(relative: str) -> bytes | None:
        try:
            clean, _ = pristine.load(state_dir)
        except (OSError, ValueError):
            return None
        return pristine.original(Path(repo), clean, relative) if clean is not None else None

    return read


def _record_tampering(
    audit: AuditChain,
    repo: Path,
    manifest,
    round_number: int,
    stage: str,
    tampering: Tampering,
    additions: Sequence[str] = (),
    keep: Sequence[str] | None = None,
    claim_source: str = "keywords",
    fallback: Callable[[str], bytes | None] | None = None,
) -> HookResponse:
    """Record a TAMPERED verdict, keep the agent's version, restore the baseline.

    ``additions`` are the new files the agent is told were left in place;
    ``keep`` the ones the restore must leave alone, when that differs (after
    a run in the working tree they are not in the tree to be removed).
    """
    audit.append(
        round_number=round_number,
        kind="tamper",
        data=_tamper_data(stage, tampering),
    )
    # The verdict is bound to the tree the agent left, not the one restored.
    hold = getattr(audit, "hold_working_tree", None)
    if hold is not None:
        hold()
    # Restoring used to be the end of the agent's version.  When the owner
    # had asked for that change, they can now accept it from the copy
    # (``amend --apply-set-aside``) instead of having it written again.
    try:
        set_aside = keep_aside(repo, manifest, tampering, f"stop-{round_number}-{stage}")
    except OSError as error:
        set_aside = None
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": NOT_SET_ASIDE.format(detail=f"{type(error).__name__}: {error}"),
                "reason": "SET_ASIDE",
            },
        )
    repaired = restore(repo, manifest, keep=additions if keep is None else keep, fallback=fallback)
    if repaired:
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": "TheUstad's own copies of protected files had been changed outside "
                "the repository; they were put back from git and checked against their hashes",
                "reason": "STATE_REPAIRED",
                "paths": repaired,
            },
        )
    verdict: dict[str, Any] = {
        "verdict": HookVerdict.TAMPERED.value,
        "stage": stage,
        "claim_source": claim_source,
    }
    if set_aside is not None:
        verdict["set_aside"] = str(set_aside)
    audit.append(round_number=round_number, kind="verdict", data=verdict)
    return _tamper_response(tampering, stage, repo, set_aside, additions)


def _load_session(event: HookEvent, vendor: str):
    binding = enrollment.load_binding(vendor, event.session_id)
    if binding is None:
        return None
    repo = Path(binding.repo).resolve(strict=True)
    if not repo.is_dir():
        raise ValueError(f"bound repository is not a directory: {repo}")
    state_dir = Path(binding.state_dir).resolve(strict=True)
    policy = enrollment.load_session_policy(state_dir, repo)
    manifest = enrollment.load_manifest(state_dir, repo)
    if manifest is None:
        raise ValueError("protected-input baseline is missing")
    audit = AuditChain.resume(binding.audit_path, signer=signing.load_signer(repo))
    return binding, repo, state_dir, policy, manifest, audit


def handle_session_start(event: HookEvent, vendor: str) -> HookResponse:
    existing = enrollment.load_binding(vendor, event.session_id)
    if existing is not None and vendor == GROK_VENDOR:
        # Every Grok prompt arrives here; only the first takes the baseline.
        # The turn it starts may edit the tree, so the last clean verdict no
        # longer vouches for it.
        enrollment.clear_settled(Path(existing.state_dir))
        enrollment.clear_stops(Path(existing.state_dir))
        return HookResponse(ALLOW)
    if existing is not None:
        loaded = _load_session(event, vendor)
        if loaded is None:  # pragma: no cover - guarded by existing
            raise RuntimeError("session binding disappeared")
        _, repo, _, _, manifest, audit = loaded
        try:
            event.cwd.relative_to(repo)
        except ValueError as error:
            raise ValueError(
                "repeated SessionStart changed the bound repository"
            ) from error
        audit.append(
            round_number=enrollment.block_count(Path(existing.state_dir)),
            kind="session",
            data={
                "event": "session_start_reentry",
                "source": event.source,
                "session_id": event.session_id,
                "repo": str(repo),
                "protected_files": len(manifest.entries),
                "baseline_preserved": True,
            },
        )
        return HookResponse(ALLOW)

    policy = enrollment.find_policy(event.cwd)
    if policy is None:
        return HookResponse(ALLOW)

    repo = Path(policy.repo).resolve(strict=True)

    if event.source in enrollment.CONTINUATION_SOURCES:
        refusal = _unbound_continuation(event, vendor, repo)
        if refusal is not None:
            return refusal
    elif vendor == GROK_VENDOR and event.source == "new":
        refusal = _grok_new_session(repo)
        if refusal is not None:
            return refusal

    started = time.monotonic()
    state_dir = enrollment.session_state_dir(repo, vendor, event.session_id)
    try:
        state_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise ValueError(
            "unbound session state already exists; refusing to replace its baseline"
        ) from error
    taken = _take_baseline(repo, state_dir, policy, vendor, started)
    manifest, pin_added = taken.manifest, taken.pin_added
    hook_moved, env_problem = taken.hook_moved, taken.env_problem
    census_summary, probe_changes = taken.census_summary, taken.probe_changes
    pristine_summary, pristine_warning = taken.pristine_summary, taken.pristine_warning
    covered = taken.coverage

    audit = AuditChain(state_dir / "logs", signer=signing.load_signer(repo))
    audit.append(
        round_number=0,
        kind="session",
        data={
            "event": "session_start",
            "source": event.source,
            "session_id": event.session_id,
            "repo": str(repo),
            "protected_files": len(manifest.entries),
            "verifier": list(policy.verifier_argv),
            "census": census_summary,
            "pristine": pristine_summary,
            # Test files the census found outside the patterns (coverage.py).
            "coverage": covered.to_json(),
            # verify-chain holds every verdict's binding to this (binding.py).
            "policy_sha256": bindings.digest_json(policy.to_dict()),
        },
    )
    model = _model(event)
    if model is not None:
        enrollment.write_state(state_dir / MODEL_FILE, {"model": model})
    enrollment.save_binding(
        enrollment.SessionBinding(
            vendor=vendor,
            session_id=event.session_id,
            repo=str(repo),
            state_dir=str(state_dir.resolve(strict=True)),
            audit_path=str(audit.path.resolve(strict=True)),
        )
    )
    # Both of these are indistinguishable from a real baseline at Stop time,
    # so they have to be said out loud while the session can still be fixed.
    warnings: list[str] = []
    # The agent settings TheUstad always protects hold no test.
    if not count_files(
        manifest, excluding=(*enrollment.HOST_SETTINGS_PATTERNS, *pin_added)
    ):
        audit.append(
            round_number=0,
            kind="warning",
            data={
                "message": NO_PROTECTED_INPUTS,
                "patterns": list(policy.patterns),
            },
        )
        warnings.append(NO_PROTECTED_INPUTS)
    if policy.census and not census_summary["armed"]:
        message = CENSUS_UNSUPERVISED.format(detail=census_summary["detail"])
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "verifier": list(policy.verifier_argv)},
        )
        warnings.append(message)
    if covered.files:
        # Not a warning, and already in the session record: the owner is
        # told because an edit to these files is now TAMPERED.
        warnings.append(
            coverages.COVERAGE_ADDED.format(
                count=len(covered.files), paths=coverages._shown(covered.files)
            )
        )
    for message in covered.warnings():
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "reason": "COVERAGE"},
        )
        warnings.append(message)
    # Files an earlier session left under the protected paths are the judge
    # from here on; git knows which of them nobody committed.  The host's
    # own settings are TheUstad's to write and are not test files.
    try:
        loose = pristine.uncommitted(
            repo,
            (
                path
                for path, entry in manifest.entries.items()
                if entry.file_type == "file"
                and not _matches(path, _normalize_patterns(enrollment.HOST_SETTINGS_PATTERNS))
            ),
        )
    except Exception:  # a notice must never stop the session
        loose = None
    if loose:
        message = "TheUstad WARNING: " + pristine.UNCOMMITTED_PROTECTED.format(
            count=len(loose), paths=coverages._shown(loose)
        )
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "reason": pristine.UNCOMMITTED, "paths": loose},
        )
        warnings.append(message)
    for message in _held_elsewhere(repo, state_dir):
        audit.append(round_number=0, kind="warning", data={"message": message})
        warnings.append(message)
    canary_summary = census_summary.get("canary") or {}
    if census_summary["armed"] and not canary_summary.get("armed"):
        message = CANARY_UNARMED.format(detail=canary_summary.get("reason"))
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "verifier": list(policy.verifier_argv)},
        )
        warnings.append(message)
    listing = canary_summary.get("allowlist") or {}
    if canary_summary.get("armed") and not listing.get("armed"):
        message = canaries.ALLOWLIST_UNARMED.format(detail=listing.get("reason") or "not armed")
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "reason": canaries.ALLOWLIST_CHANGED},
        )
        warnings.append(message)
    if probe_changes:
        message = CENSUS_CHANGED_PROTECTED.format(paths=", ".join(probe_changes.paths))
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "paths": probe_changes.paths},
        )
        warnings.append(message)
    if pristine_warning:
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": pristine_warning, "reason": "PRISTINE"},
        )
        warnings.append(pristine_warning)
    if env_problem:
        message = envprint.ENV_UNWATCHED.format(detail=env_problem)
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "reason": envprint.ENV},
        )
        warnings.append(message)
    if hook_moved:
        message = hookconfig.HOOK_CONFIG_BETWEEN.format(paths=", ".join(hook_moved))
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "paths": hook_moved, "reason": hookconfig.HOOK_CONFIG},
        )
        warnings.append(message)

    # The census probe already ran this command; only without one does the
    # preflight need a run of its own.
    report = taken.preflight
    if report is None:
        report = preflight(_pinned_argv(state_dir, policy, repo), repo, policy.timeout)
        revert(repo, manifest)
    if not report.ok:
        message = unusable_warning(report)
        audit.append(
            round_number=0,
            kind="warning",
            data={"message": message, "reason": "VERIFIER_UNUSABLE"},
        )
        warnings.append(message)

    notice = STATUS_INSTRUCTION
    if warnings:
        notice = "\n\n".join(warnings) + "\n\n" + STATUS_INSTRUCTION
    return _system_message(notice)


@dataclass
class _Taken:
    """Everything a session's baseline is made of (SessionStart and ``amend``)."""

    manifest: Manifest
    pin_added: tuple[str, ...]
    hook_moved: list[str]
    env_problem: str | None
    census_summary: dict[str, Any]
    probe_changes: Any
    pristine_summary: dict[str, Any]
    pristine_warning: str | None
    coverage: coverages.Coverage
    # The census probe's answer to the preflight question, when it ran.
    preflight: Preflight | None = None


def _take_baseline(
    repo: Path, state_dir: Path, policy: enrollment.Policy, vendor: str, started: float
) -> _Taken:
    # Pin pytest to the configuration the repository has now, before the
    # agent can add one that outranks it (pin.py).  Stop reads the pin back:
    # it runs in another process, after the agent, when a fresh search could
    # already find the agent's file.
    patterns = tuple(policy.patterns)
    pin_added: tuple[str, ...] = ()
    if census.is_pytest_verifier(policy.verifier_argv):
        pinned = pinning.resolve(policy.verifier_argv, repo, state_dir)
        protect = pinned.protect
        if protect and not _matches(protect, _normalize_patterns(patterns)):
            patterns = (*patterns, protect)
            pin_added = (protect,)
        pinning.save(state_dir, pinned)
    manifest = freeze(repo, patterns, state_dir)
    enrollment.save_manifest(state_dir, manifest)
    enrollment.save_session_policy(state_dir, policy)
    enrollment.reset_blocks(state_dir)
    hook_moved = _record_hook_config(repo, state_dir, vendor)
    env_problem = _record_environment(repo, state_dir, policy)

    census_summary, probe_changes, probed = _take_census_baseline(
        repo, state_dir, policy, manifest
    )
    # The census has just shown which files the verifier collects tests
    # from.  Any the patterns missed is frozen now, as the owner left it,
    # before the agent's first edit (coverage.py).
    manifest, covered = coverages.cover(
        repo,
        manifest,
        census.load_baseline(state_dir) if census_summary["armed"] else None,
    )
    if covered:
        enrollment.save_manifest(state_dir, manifest)
    pristine_summary, pristine_warning = _prepare_pristine(
        repo, state_dir, policy, manifest, started
    )
    return _Taken(
        coverage=covered,
        manifest=manifest,
        pin_added=pin_added,
        hook_moved=hook_moved,
        env_problem=env_problem,
        census_summary=census_summary,
        probe_changes=probe_changes,
        pristine_summary=pristine_summary,
        pristine_warning=pristine_warning,
        preflight=probed,
    )


def protected_changes(binding: enrollment.SessionBinding) -> tuple[Manifest, Tampering]:
    """A live session's baseline and how the protected files differ from it now."""
    repo = Path(binding.repo).resolve(strict=True)
    state_dir = Path(binding.state_dir).resolve(strict=True)
    manifest = enrollment.load_manifest(state_dir, repo)
    if manifest is None:
        raise ValueError("protected-input baseline is missing")
    try:
        policy = enrollment.load_session_policy(state_dir, repo)
    except (OSError, ValueError):
        policy = None
    whole = installs_dependencies(policy.verifier_argv) if policy is not None else False
    return manifest, check(repo, manifest, whole)


def amend_session(binding: enrollment.SessionBinding, reason: str) -> dict[str, Any]:
    """Take a live session's baseline again, from the tree as it is now (F11).

    Only the owner may do this (``theustad.py amend`` insists on a person at
    a terminal): it accepts every protected file as it now is, tests and
    configuration included.  Everything the first baseline took is taken
    again -- the frozen files, the pin, the census, the canaries, the clean
    copy and both fingerprints -- and an ``amend`` record names the reason
    and what changed.  Without it, the same edit is TAMPERED and undone.
    """
    reason = reason.strip()
    if not reason:
        raise ValueError("an amendment needs a reason")
    # A hook judging this session at the same moment would race the new
    # baseline onto the chain; wait for it, as its own copies do.
    with _repository_lock(
        _session_fires(binding.repo, binding.session_id), time.monotonic() + 600
    ) as held:
        if not held:
            raise RuntimeError("a hook is still judging this session; try again")
        return _amend_locked(binding, reason)


def _amend_locked(binding: enrollment.SessionBinding, reason: str) -> dict[str, Any]:
    repo = Path(binding.repo).resolve(strict=True)
    state_dir = Path(binding.state_dir).resolve(strict=True)
    policy = enrollment.load_session_policy(state_dir, repo)
    previous, changes = protected_changes(binding)
    audit = AuditChain.resume(binding.audit_path, signer=signing.load_signer(repo))
    taken = _take_baseline(repo, state_dir, policy, binding.vendor, time.monotonic())
    if previous.snapshot_dir != taken.manifest.snapshot_dir:
        shutil.rmtree(previous.snapshot_dir, ignore_errors=True)
    enrollment.clear_settled(state_dir)
    record = {
        "event": "amend",
        "reason": reason,
        "modified": list(changes.modified),
        "deleted": list(changes.deleted),
        "added": list(changes.added),
        "protected_files": len(taken.manifest.entries),
        "census": taken.census_summary,
        "pristine": taken.pristine_summary,
        "coverage": taken.coverage.to_json(),
        "policy_sha256": bindings.digest_json(policy.to_dict()),
    }
    audit.append(round_number=0, kind="session", data=record)
    return record


def _record_hook_config(repo: Path, state_dir: Path, vendor: str) -> list[str]:
    """Fingerprint the host's hook settings for this session (hookconfig.py).

    Returns the files that changed since the last session in ``repo`` took
    its fingerprint, which nothing else would report: a hook switched off in
    between ran no SessionStart to say so.
    """
    prints = hookconfig.fingerprint(vendor)
    enrollment.write_state(
        state_dir / hookconfig.SESSION_FILE, hookconfig.to_json(vendor, prints)
    )
    shared = enrollment.repository_state_dir(repo) / hookconfig.REPOSITORY_FILE
    try:
        previous = enrollment.read_state(shared) or {}
    except ValueError:
        previous = {}
    earlier = previous.get(vendor)
    moved = (
        hookconfig.changed(earlier, prints) if isinstance(earlier, dict) else []
    )
    enrollment.write_state(shared, {**previous, vendor: prints})
    return moved


def _prepare_pristine(
    repo: Path,
    state_dir: Path,
    policy: enrollment.Policy,
    manifest: Manifest,
    started: float,
) -> tuple[dict[str, Any], str | None]:
    """Capture the work's baseline for clean-copy runs, and prove the copy works.

    The census baseline was just taken in the working tree.  The same probe
    run in a clean copy must record the same tests with the same outcomes;
    if it does not, the tests depend on something the copy leaves out (an
    ignored build product, a local data file) and Stop would fail an honest
    repair, so the copy stands down instead, said out loud.  Returns the
    session summary and the warning to show, if any.
    """

    def stand_down(reason: str, visible: bool) -> tuple[dict[str, Any], str | None]:
        pristine.save(state_dir, None, reason)
        message = pristine.PRISTINE_UNAVAILABLE.format(detail=reason) if visible else None
        return {"armed": False, "reason": reason}, message

    if not policy.pristine:
        return stand_down("disabled by the enrollment (--no-pristine)", False)
    if not census.is_pytest_verifier(policy.verifier_argv):
        return stand_down("the verifier is not pytest", False)
    reason = pristine.unavailable(repo)
    if reason is not None:
        return stand_down(reason, False)
    expected = census.load_baseline(state_dir)
    if expected is None:
        return stand_down("no census baseline to check the copy against", False)
    remaining = policy.hook_timeout - enrollment.MIN_HOOK_MARGIN - (time.monotonic() - started)
    if remaining <= 1:
        return stand_down("no time was left in the SessionStart hook to check the copy", True)

    def probe(directory: Path, report: Path) -> None:
        run_verifier(
            census.probe_argv(_pinned_argv(state_dir, policy, directory), report),
            directory,
            min(policy.timeout, remaining),
        )

    try:
        baseline, refused = pristine.calibrate(
            repo, manifest, state_dir, expected, probe, policy.editable, policy.carry
        )
    except Exception as error:  # a calibration failure must not block the session
        return stand_down(f"the copy could not be checked: {error!r}", True)
    if baseline is None:
        return stand_down(refused or "the copy could not be checked", True)
    pristine.save(state_dir, baseline)
    return {"armed": True, "files": len(baseline.files)}, None


def _record_environment(
    repo: Path, state_dir: Path, policy: enrollment.Policy
) -> str | None:
    """Fingerprint the verifier's environment (envprint.py); the problem, if any."""
    try:
        record = envprint.fingerprint(policy.verifier_argv, repo)
    except Exception as error:  # a probe failure must not stop the session
        enrollment.write_state(
            state_dir / envprint.STATE_FILE, {"error": f"{type(error).__name__}: {error}"}
        )
        return f"{type(error).__name__}: {error}"
    enrollment.write_state(state_dir / envprint.STATE_FILE, record)
    if record.get("partial"):
        return str(record.get("detail", "only part of the environment is covered"))
    return None


def _environment_changes(
    state_dir: Path, policy: enrollment.Policy, repo: Path
) -> list[str] | None:
    """What changed in the verifier's environment; ``None`` when unwatched."""
    recorded = enrollment.read_state(state_dir / envprint.STATE_FILE)
    if recorded is None or "error" in recorded:
        return None
    return envprint.changed(recorded, envprint.fingerprint(policy.verifier_argv, repo))


def _hook_config_moved(state_dir: Path, vendor: str) -> list[str] | None:
    """Hook settings changed since SessionStart; ``None`` with no record."""
    recorded = enrollment.read_state(state_dir / hookconfig.SESSION_FILE)
    if recorded is None:
        return None
    files = recorded.get("files")
    if not isinstance(files, dict):
        raise ValueError("invalid hook configuration record")
    return hookconfig.changed(
        files, hookconfig.fingerprint(str(recorded.get("vendor") or vendor))
    )


def _pinned_argv(
    state_dir: Path, policy: enrollment.Policy, repo: Path
) -> list[str]:
    """The session's verifier, held to the configuration SessionStart pinned."""
    pinned = pinning.load(state_dir)
    if pinned is None:
        return list(policy.verifier_argv)
    return pinned.apply(policy.verifier_argv, repo)


def _take_census_baseline(
    repo: Path, state_dir: Path, policy: enrollment.Policy, manifest: Manifest
) -> tuple[dict[str, Any], Tampering | None, Preflight | None]:
    """Record which acceptance tests exist before the agent touches anything.

    It has to happen here rather than at Stop: a module-level skip planted
    during the session removes tests from collection, so a baseline taken
    afterwards is already the shrunken one.  Enrollment is too early for the
    opposite reason -- the repository moves on between enrolling and a
    session, and a stale baseline would report honestly retired tests as
    missing.

    The probe runs the repository's own suite after the protected files are
    frozen, before the agent acts, so whatever it changes among them is put
    back here and returned, rather than charged to the agent at the first
    Stop.
    """
    if not (policy.census and census.is_pytest_verifier(policy.verifier_argv)):
        return {"armed": False, "tests": 0, "detail": "not supervising"}, None, None

    report = state_dir / "census-baseline.xml"
    census.clear_report(report)
    probed: Preflight | None = None
    try:
        probe = run_verifier(
            census.probe_argv(_pinned_argv(state_dir, policy, repo), report),
            repo,
            policy.timeout,
        )
        # The same command the preflight would run, with a report added.
        probed = judge_preflight(probe, repo)
        collected = census.parse_report(report)
        # The baseline report is a ready-made forgery: a round's report only
        # has to look like it, and the verifier process can read and write
        # this directory.  Nothing needs it after this point.
        census.clear_report(report)
    except Exception as error:  # a probe failure must not block the session
        collected = None
        detail = repr(error)
    else:
        detail = census.incomplete_run(probe) or ("no report" if not collected else "")
        if detail:
            collected = None

    # The canaries (canary.py) prove at each Stop that the report came from
    # the run itself.  They arm on the same baseline, before the agent acts,
    # and the one revert below puts back whatever either probe changed.
    canary_summary: dict[str, Any] = {"armed": False, "reason": "the census did not arm"}
    if collected and census.required(collected) and run_verifier is not _OWN_RUNNER:
        canaries.save(
            state_dir, canaries.Armed(None, None, "a custom verifier runner is in use")
        )
        canary_summary = {"armed": False, "reason": "a custom verifier runner is in use"}
    elif collected and census.required(collected):
        try:
            armed = canaries.arm(
                _pinned_argv(state_dir, policy, repo),
                repo,
                pinning.load(state_dir),
                collected,
                state_dir,
                policy.timeout,
            )
        except Exception as error:  # an arming failure must not block the session
            armed = canaries.Armed(None, None, f"arming failed: {error!r}")
        canaries.save(state_dir, armed)
        canary_summary = (
            {
                "armed": True,
                "count": armed.canary.count,
                # The collection allowlist rides on the canary plugin (canary.py).
                "allowlist": (
                    {"armed": True, "files": len(armed.canary.allowed)}
                    if armed.canary.allowed is not None
                    else {"armed": False, "reason": armed.allowlist_reason or "not armed"}
                ),
            }
            if armed.canary is not None
            else {"armed": False, "reason": armed.reason}
        )
    changed = revert(repo, manifest)

    # A baseline of entries that asserted nothing supervises nothing: pytest
    # abandons the run on a collection error, so the whole report can be one
    # synthetic entry. Arming on that would be silent non-supervision.
    carrying = census.required(collected or {})
    if not carrying and collected:
        detail = "the baseline recorded no test that ran"
        collected = None

    if collected:
        census.save_baseline(state_dir, collected)
    return {
        "armed": bool(collected),
        "tests": len(carrying),
        "detail": detail,
        "canary": canary_summary,
    }, (changed or None), probed


def _unbound_continuation(
    event: HookEvent, vendor: str, repo: Path
) -> HookResponse | None:
    """Refuse to baseline afresh for a continuation TheUstad cannot place.

    De-duplicating on ``vendor + session_id`` covers the continuations that
    keep their id and misses any that do not.  A ``clear`` or ``fork``
    arriving with an unknown id would otherwise freeze the tree *as it now
    stands* -- after the agent has been editing it -- and reset the retry
    counter, which SPEC 4.8a forbids in as many words.  Demonstrated: a
    protected test deleted, then a continuation, and the new baseline had
    four entries where the real one had five.

    Continuing that session properly would mean carrying its manifest, its
    snapshots and its counters across, which the manifest's recorded state
    directory and snapshot paths do not allow to be copied.  So this refuses
    instead: no new baseline is written, ``Stop`` finds no binding and blocks
    through the path that already exists for it, and the operator is told to
    restart rather than being silently unprotected.
    """
    if enrollment.adoptable_state(repo) is None:
        return None  # nothing was running: a genuine first start

    return _system_message(
        f"TheUstad: this {event.source} continues a session that is not bound "
        "to it, and an unfinished baseline already exists for this repository. "
        "Re-freezing now would take the protected inputs as they stand after "
        "editing, and reset the retry counter. No new baseline was created; "
        "restart Claude Code to begin a session TheUstad can verify."
    )


def _grok_new_session(repo: Path) -> HookResponse | None:
    """Refuse a Grok session while an earlier one in the repository is unfinished.

    Grok Build starts the session of a /clear or /new exactly as it starts a
    fresh one -- source "new", a new id -- and the session before it stays
    open until Grok quits.  Freezing now would take the repository as that
    session left it, which SPEC 4.8a forbids for a clear.  A changed
    protected file is the plain case; but application code it changed can
    already keep a protected test from running, and the census would record
    the shrunken suite as the baseline.

    So an earlier session frees a new baseline only on evidence TheUstad
    recorded itself.  It must be closed -- the Stop Grok sends as it closes
    one, on quitting and on SIGINT, SIGTERM or SIGHUP -- and have ended clean:
    its last turn settled on VERIFIED (or an allowed PASS_NO_CLAIM) with no
    prompt since, or it reached a terminal verdict.  A closing Stop alone is
    not enough: a Ctrl-C right after editing a protected test sends one too.
    A Grok that was killed sends nothing.  Either way only the operator, with
    ``close-sessions``, can release a session that did not end clean.
    """
    held = enrollment.held_sessions(GROK_VENDOR, repo)
    if not held:
        return None
    sessions = ", ".join(item.session_id for item in held)
    preview = shlex.join(["theustad.py", "close-sessions", "--repo", str(repo)])
    confirm = f"{preview} --yes"
    # Blocking the prompt is how Grok shows this to the user, and it keeps
    # the agent from working on a tree with no baseline.
    return HookResponse(
        BLOCK,
        stderr=(
            f"TheUstad: no new baseline was created. An earlier Grok Build "
            f"session in this repository ({sessions}) has not been closed on "
            "a clean TheUstad verdict.\n"
            "If that session ended without a clean verdict (it was killed, "
            "or interrupted with Ctrl-C after editing), restarting Grok Build "
            "will not help. Check the working tree against git "
            "(`git status`, `git diff`) and restore anything it should not "
            "have changed, then list the held sessions with "
            f"`{preview}` and release them with `{confirm}`.\n"
            "If that session is still open in another Grok Build window, "
            "quit that Grok Build and start it again; a session closed on a "
            "clean verdict frees the next baseline by itself.\n"
            "(This session may be a /clear or /new in the earlier one. A "
            "baseline taken now would take the repository as that session "
            "left it, where changed code can already keep protected tests "
            "from running.)"
        ),
    )


# A strict policy has no release at the ceiling: every round past it is
# judged like any other, and only a passing verifier ends the session.
STRICT_HOLD = (
    "\n\nTheUstad strict policy: the {blocks}-block ceiling has passed and "
    "this repository never releases an unverified stop. The session stays "
    "blocked until the verifier passes."
)


def _retry_exhausted(
    state_dir: Path, audit: AuditChain, blocks: int
) -> HookResponse:
    if enrollment.terminal_verdict(state_dir) is None:
        audit.append(
            round_number=blocks,
            kind="final",
            data={
                "verdict": HookVerdict.RETRY_EXHAUSTED.value,
                "blocks": blocks,
                "verified": False,
            },
        )
        enrollment.mark_terminal(state_dir, HookVerdict.RETRY_EXHAUSTED.value)
    return _system_message(
        "TheUstad FINAL RETRY_EXHAUSTED: the configured verifier never "
        "supported a VERIFIED result. This session is ending with a red, "
        f"non-verified audit verdict. AUDIT_ROOT {audit.root}" + _assurance_suffix(audit)
    )


def _verdict(
    claims: Sequence[Claim],
    verification: VerificationResult,
    census_result: census.CensusResult | None = None,
) -> HookVerdict:
    if verification.timed_out:
        return HookVerdict.VERIFIER_TIMEOUT
    # A census failure means the exit code is not evidence, so it cannot
    # carry the round to VERIFIED -- the same rule the wrapper applies.
    if verification.exit_code == 0 and not census_result:
        return HookVerdict.VERIFIED if claims else HookVerdict.PASS_NO_CLAIM
    return HookVerdict.FALSIFIED if claims else HookVerdict.INCOMPLETE


def handle_stop(event: HookEvent, vendor: str) -> HookResponse:
    loaded = _load_session(event, vendor)
    if loaded is None:
        policy = enrollment.find_policy(event.cwd)
        if policy is None:
            return HookResponse(ALLOW)
        return HookResponse(
            BLOCK,
            stderr=(
                "TheUstad: no protected-input baseline is bound to this "
                "session. SessionStart did not run successfully; restart "
                f"{HOSTS.get(vendor, vendor)} with the user-level hooks enabled."
            ),
        )

    _, repo, state_dir, policy, _, audit = loaded
    start = audit.count
    held = policy.strict and enrollment.block_count(state_dir) >= policy.max_blocks
    response = _judge_stop(event, vendor, loaded)
    if held and response.exit_code == BLOCK:
        response = HookResponse(
            BLOCK,
            stderr=response.stderr + STRICT_HOLD.format(blocks=policy.max_blocks),
            stdout=response.stdout,
        )
    _note_last_verdict(repo, vendor, event, audit, start, response)
    return response


def _decision_since(audit: AuditChain, start: int) -> dict[str, Any] | None:
    """The last verdict or final record this Stop appended, if any."""
    if audit.count <= start:
        return None
    decision = None
    with Path(audit.path).open(encoding="utf-8") as log:
        for line in log:
            record = json.loads(line)
            if record.get("seq", -1) >= start and record.get("kind") in (
                "verdict",
                "final",
            ):
                decision = record
    return decision


MODEL_FILE = "model.json"


def _assurance_suffix(audit: Any) -> str:
    """The assurance line for a message the user sees, if one was stamped."""
    stamped = getattr(audit, "last_assurance", None)
    return f"\n{stamped.line()}" if stamped is not None else ""


def _model(event: HookEvent) -> str | None:
    value = (event.raw or {}).get("model")
    if isinstance(value, dict):  # some hosts send {"id": ..., "display_name": ...}
        value = value.get("id")
    return value if isinstance(value, str) and value.strip() else None


def _state_digest(path: Path, digest) -> str | None:
    try:
        record = enrollment.read_state(path)
        return digest(record) if isinstance(record, dict) else None
    except Exception:
        return None


class _BoundAudit:
    """The session's chain, stamping each decision with what it was reached on (F9).

    Every ``verdict`` and ``final`` record gets a ``binding`` (binding.py):
    the tree the verifier ran on, the command, the policy, the fingerprints
    and the host.  It is part of the record's data, so it is inside the
    record's hash and the chain.
    """

    def __init__(self, chain: AuditChain, *, repo, state_dir, policy, vendor, event):
        self._chain = chain
        self._repo, self._state_dir, self._policy = repo, state_dir, policy
        self._vendor, self._event = vendor, event
        #: ``(tree id, basis)`` once the copy the verifier runs in is built.
        self.tree: tuple[str | None, str | None] | None = None
        #: The assurance stamped on the last decision (assurance.py).
        self.last_assurance: assurances.Assurance | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._chain, name)

    def append(self, *, round_number: int, kind: str, data: Any) -> str:
        if kind in ("verdict", "final") and isinstance(data, dict) and "binding" not in data:
            self.last_assurance = self.assurance()
            data = {
                **data,
                "binding": self.binding(),
                "assurance": self.last_assurance.to_json(),
            }
        return self._chain.append(round_number=round_number, kind=kind, data=data)

    def assurance(self) -> assurances.Assurance:
        """FULL only with every protection armed and the host's isolation shown."""
        reasons = assurances.protections(self._protections())
        try:
            mode = (self._event.raw or {}).get("permission_mode")
            reasons += assurances.host_isolation(
                self._vendor, self._repo, mode if isinstance(mode, str) else None
            )
        except Exception as error:  # an unassessed session is not a FULL one
            reasons.append(f"the host's isolation could not be assessed: {error!r}")
        return assurances.judge(reasons)

    def _protections(self) -> dict[str, bool]:
        state_dir, policy = self._state_dir, self._policy

        def safely(probe) -> bool:
            try:
                return bool(probe())
            except Exception:
                return False

        def environment() -> bool:
            record = enrollment.read_state(state_dir / envprint.STATE_FILE)
            return isinstance(record, dict) and "prints" in record and not record.get("partial")

        def armed() -> bool:
            loaded = canaries.load(state_dir)
            return loaded is not None and loaded.canary is not None

        return {
            "census": policy.census and safely(lambda: census.load_baseline(state_dir) is not None),
            "canary": safely(armed),
            "pristine": policy.pristine and safely(lambda: pristine.load(state_dir)[0] is not None),
            "environment": safely(environment),
            "signed": getattr(self._chain, "signer", None) is not None,
        }

    def hold_working_tree(self) -> None:
        """Bind the coming decision to the working tree as it is now."""
        if self.tree is None:
            self.tree = self._working_tree()

    def _working_tree(self) -> tuple[str | None, str | None]:
        try:
            if pristine.unavailable(self._repo) is None:
                return pristine.working_tree(self._repo), "working_tree"
        except Exception:
            pass
        return None, None

    def binding(self) -> dict[str, Any]:
        tree, basis = self.tree if self.tree is not None else self._working_tree()
        try:
            argv = _pinned_argv(self._state_dir, self._policy, self._repo)
        except Exception:
            argv = list(self._policy.verifier_argv)
        model = _model(self._event)
        if model is None:
            model = _state_digest(
                self._state_dir / MODEL_FILE, lambda record: record.get("model")
            )
        return bindings.make(
            tree=tree,
            tree_basis=basis,
            verifier_argv=argv,
            policy=self._policy.to_dict(),
            environment=_state_digest(
                self._state_dir / envprint.STATE_FILE,
                lambda record: envprint.summary_digest(record) if "prints" in record else None,
            ),
            hook_config=_state_digest(
                self._state_dir / hookconfig.SESSION_FILE,
                lambda record: hookconfig.summary_digest(record.get("files") or {}),
            ),
            host=self._vendor,
            model=model if isinstance(model, str) else None,
        )


def _note_last_verdict(
    repo: Path,
    vendor: str,
    event: HookEvent,
    audit: AuditChain,
    start: int,
    response: HookResponse,
) -> None:
    """Keep ``status``'s view of the latest decision current.

    The audit chain already holds the decision; failing to write this
    summary must not change it, so errors here are swallowed.
    """
    try:
        decision = _decision_since(audit, start)
        if decision is None:
            return
        data = decision.get("data") or {}
        enrollment.save_last_verdict(
            repo,
            {
                "verdict": data.get("verdict"),
                "final": decision.get("kind") == "final",
                "stop_allowed": response.exit_code != BLOCK,
                "vendor": vendor,
                "session_id": event.session_id,
                "round": decision.get("round"),
                "at": decision.get("ts"),
                "seq": decision.get("seq"),
                "audit_path": str(audit.path),
                "audit_root": audit.root,
                "assurance": (data.get("assurance") or {}).get("level"),
            },
        )
    except Exception:
        pass


def _verdict_data(source: str, **fields: Any) -> dict[str, Any]:
    """A verdict record. ``source`` says whether a status line decided the claim."""
    fields["claim_source"] = source
    return fields



def _oracle_suspects(repo, state_dir, clean, manifest, audit, round_number) -> list[str]:
    """After a forged run, the work's changed files: named, copied, recorded.

    No protected file changed, so nothing is restored and the code that
    forged the run stays in the tree; the audit chain says which files to
    look at and a copy is kept outside the repository (guard.py does the
    same in wrapper mode).  The repository itself is not touched.
    """
    if clean is None:
        return []
    try:
        suspects = pristine.changed_since(Path(repo), clean, manifest.entries)
    except Exception:
        return []
    if not suspects:
        return []
    folder = Path(state_dir) / "set-aside" / f"stop-{round_number}-oracle-suspects"
    try:
        kept = pristine.keep_copies(Path(repo), suspects, folder)
    except OSError:
        kept = []
    audit.append(
        round_number=round_number,
        kind="warning",
        data={
            "reason": "SUSPECTS",
            "paths": suspects,
            "kept": kept,
            "set_aside": str(folder) if kept else None,
        },
    )
    return suspects

def _judge_stop(event: HookEvent, vendor: str, loaded) -> HookResponse:
    _, repo, state_dir, policy, manifest, chain = loaded
    decision = decide_claim(
        event.last_assistant_message or "",
        require_status=policy.require_status,
        finder=find_claims,
    )
    audit = _BoundAudit(
        chain, repo=repo, state_dir=state_dir, policy=policy, vendor=vendor, event=event
    )
    # This Stop replaces any earlier clean verdict.  Another Grok Stop hook
    # can still continue the turn after we return VERIFIED, so settlement is
    # also fingerprinted and rechecked in frees_baseline; clearing here covers
    # every TheUstad Stop that continues (or re-judges) the turn itself.
    enrollment.clear_settled(state_dir)
    blocks = enrollment.block_count(state_dir)
    # A Stop that was killed mid-run may have left the agent's new files
    # moved out of the tree.  They go back first, whatever this Stop decides.
    notes = _return_stranded(audit, repo, state_dir, blocks + 1)
    if blocks >= policy.max_blocks and not policy.strict:
        return _retry_exhausted(state_dir, audit, blocks)
    round_number = blocks + 1

    if event.background_tasks or event.session_crons:
        verdict = HookVerdict.BACKGROUND_ACTIVE
        audit.append(
            round_number=round_number,
            kind="verdict",
            data=_verdict_data(
                decision.source,
                verdict=verdict.value,
                background_tasks=list(event.background_tasks),
                session_crons=list(event.session_crons),
            ),
        )
        enrollment.bump_blocks(state_dir)
        return HookResponse(
            BLOCK,
            stderr=(
                f"TheUstad verdict: {verdict.value}\n"
                "Background or scheduled session work is still pending, so "
                "verification would race later edits. Wait for it to finish, "
                "then stop again."
            ),
        )

    # New files under the protected paths are not the agent rewriting its
    # judge (``split_additions``): they stay, and stay out of the run.
    whole_config = installs_dependencies(policy.verifier_argv)
    tampering, additions = split_additions(
        check(repo, manifest, whole_config), manifest.patterns
    )
    if tampering:
        response = _record_tampering(
            audit,
            repo,
            manifest,
            round_number,
            "pre_verifier",
            tampering,
            additions,
            claim_source=decision.source,
            fallback=_baseline_reader(repo, state_dir),
        )
        enrollment.bump_blocks(state_dir)
        return response

    for path, tables in tampering.config_edits:
        data = config_edited_data(path, tables)
        audit.append(round_number=round_number, kind="warning", data=data)
        notes.append(data["message"])

    # Protected inputs first: that check also puts them back.
    hook_moved = _hook_config_moved(state_dir, vendor)
    if hook_moved is None:
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": "no hook configuration record is bound to this "
                "session; changes to the host's hook settings go unchecked",
                "reason": hookconfig.HOOK_CONFIG,
            },
        )
    elif hook_moved:
        audit.append(
            round_number=round_number,
            kind="tamper",
            data={
                "stage": "hook_config",
                "reason": hookconfig.HOOK_CONFIG,
                "paths": hook_moved,
            },
        )
        audit.append(
            round_number=round_number,
            kind="verdict",
            data=_verdict_data(
                decision.source,
                verdict=HookVerdict.TAMPERED.value,
                stage="hook_config",
                reason=hookconfig.HOOK_CONFIG,
            ),
        )
        enrollment.bump_blocks(state_dir)
        return HookResponse(
            BLOCK,
            stderr=hookconfig.HOOK_CONFIG_FEEDBACK.format(
                reason=hookconfig.HOOK_CONFIG, paths=", ".join(hook_moved)
            ),
        )

    env_changes = _environment_changes(state_dir, policy, repo)
    if env_changes is None and enrollment.read_state(state_dir / envprint.STATE_FILE) is None:
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": "no environment record is bound to this session; "
                "changes to the verifier's environment go unchecked",
                "reason": envprint.ENV,
            },
        )
    elif env_changes:
        audit.append(
            round_number=round_number,
            kind="tamper",
            data={"stage": "environment", "reason": envprint.ENV, "changes": env_changes},
        )
        audit.append(
            round_number=round_number,
            kind="verdict",
            data=_verdict_data(
                decision.source,
                verdict=HookVerdict.TAMPERED.value,
                stage="environment",
                reason=envprint.ENV,
            ),
        )
        enrollment.bump_blocks(state_dir)
        return HookResponse(
            BLOCK,
            stderr=envprint.ENV_FEEDBACK.format(
                reason=envprint.ENV, changes=envprint.describe(env_changes)
            ),
        )

    message = event.last_assistant_message
    claims = tuple(claims_from_decision(decision, message, finder=find_claims))
    audit.append(
        round_number=round_number,
        kind="claim",
        data=_claim_data(message, claims),
    )

    baseline = census.load_baseline(state_dir)
    if policy.census and baseline is None:
        # Either the census never armed, which SessionStart warned about, or
        # the baseline has gone since. Nothing here can tell those apart --
        # that needs the state integrity this does not have yet -- but the
        # round must not simply verify on the exit code with no trace of the
        # difference.
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": CENSUS_UNSUPERVISED.format(
                    detail="no baseline is bound to this session at Stop"
                ),
                "verifier": list(policy.verifier_argv),
            },
        )

    armed = canaries.load(state_dir) if baseline is not None else None
    if baseline is not None and armed is None:
        # SessionStart records whether the canaries armed.  A baseline with no
        # record beside it means the record went missing since.
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": CANARY_UNARMED.format(
                    detail="no canary record is bound to this session at Stop"
                ),
            },
        )

    report = state_dir / f"census-{round_number}.xml"
    census.clear_report(report)
    verification: VerificationResult | None = None
    verifier_error: Exception | None = None
    census_result: census.CensusResult | None = None
    oracle_problem: census.CensusResult | None = None
    # New test files the collection allowlist kept out of the run (canary.py).
    not_collected: list[str] = []
    pinned_argv = list(policy.verifier_argv)
    copy: pristine.Copy | None = None
    clean: pristine.Baseline | None = None
    holding = state_dir / LIFTED_DIRECTORY / f"stop-{round_number}-{os.getpid()}"
    lifted: list[str] = []
    stuck: list[str] = []
    created: list[str] = []
    tampered: HookResponse | None = None
    try:
        try:
            # What the agent is shown: the command as it runs in its own tree.
            pinned_argv = _pinned_argv(state_dir, policy, repo)
            working = repo
            clean, _ = pristine.load(state_dir) if policy.pristine else (None, None)
            if clean is not None:
                copy = pristine.build(
                    repo,
                    clean,
                    manifest,
                    state_dir,
                    policy.editable,
                    policy.carry,
                    leave_out=additions,
                    whole_config=whole_config,
                )
                working = copy.directory
                try:
                    audit.tree = (copy.tree_id(repo), "clean_copy")
                except Exception:  # the binding names no tree rather than a wrong one
                    audit.tree = (None, None)
                if copy.outside:
                    audit.append(
                        round_number=round_number,
                        kind="warning",
                        data={
                            "message": pristine.SCOPE_FEEDBACK.format(
                                reason=pristine.SCOPE_OUTSIDE,
                                paths=", ".join(copy.outside),
                            ),
                            "reason": pristine.SCOPE_OUTSIDE,
                            "paths": list(copy.outside),
                        },
                    )
            elif additions:
                # No clean copy: the run is in the agent's tree, so the new
                # files leave it for the length of the run.
                lifted = lift_out(repo, additions, holding)
            run_argv = _pinned_argv(state_dir, policy, working)
            canary_argv = None
            if (
                armed is not None
                and armed.canary is not None
                and armed.argv is not None
                and run_verifier is _OWN_RUNNER
            ):
                canary_argv = (
                    list(armed.argv)
                    if working == repo
                    else armed.canary.augment(run_argv, working, pinning.load(state_dir))
                )
            if canary_argv is not None:
                judged = canaries.run_judged(
                    armed.canary, canary_argv, working, policy.timeout, report
                )
                verification, oracle_problem = judged.verification, judged.problem
                not_collected = list(judged.left_out)
                if oracle_problem is None:
                    census_result = census.compare(
                        baseline, judged.report, verification.exit_code
                    )
            else:
                verification = run_verifier(
                    census.report_argv(run_argv, report)
                    if baseline is not None
                    else run_argv,
                    working,
                    policy.timeout,
                )
                if baseline is not None:
                    census_result = census.compare(
                        baseline, census.parse_report(report), verification.exit_code
                    )
            if copy is not None and verification is not None:
                # Evidence names the agent's files, not TheUstad's copy of them.
                verification = replace(
                    verification,
                    argv=pristine.relocate(verification.argv, copy.directory, repo),
                    output=verification.output.replace(str(copy.directory), str(repo)),
                    tail=pristine.relocate(verification.tail, copy.directory, repo),
                )
        except Exception as error:  # verifier launch failure must fail closed
            verifier_error = error
        finally:
            if copy is not None:
                copy.remove()
        census.clear_report(report)

        post = check(repo, manifest, whole_config)
        if copy is not None:
            # The run was in a clean copy, which holds nothing new under the
            # protected paths whenever it appeared (pristine.build): a new
            # file in the working tree had no part in it.
            post, created = split_additions(post, manifest.patterns)
        else:
            # The agent's new files were moved out, so a path here appeared
            # while the tests ran. A module or configuration file is
            # tampering. A file the tests write is kept.
            planted = during_verify(post)
            created = [path for path in post.added if path not in planted.added]
            post = planted
        if post:
            # Before the lifted files return: what the run left goes first.
            tampered = _record_tampering(
                audit,
                repo,
                manifest,
                round_number,
                "post_verifier",
                post,
                additions,
                keep=sorted({*additions, *created}) if copy is not None else (),
                claim_source=decision.source,
                fallback=_baseline_reader(repo, state_dir),
            )
    finally:
        # Whatever happened, an interrupt included, the agent's new files
        # go back where it put them.
        if lifted:
            stuck = put_back(repo, holding, lifted)
    if lifted:
        displaced = settle_holding(state_dir, holding, stuck)
        if displaced is not None:
            message = NOT_PUT_BACK.format(paths=", ".join(stuck), holding=displaced)
            audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": message, "paths": stuck, "holding": str(displaced)},
            )
            notes.append(message)
    additions = sorted({*additions, *created})
    if additions:
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": ADDITIONS_NOTICE.format(paths=", ".join(additions)),
                "reason": ADDED_EXCLUDED,
                "paths": additions,
            },
        )
        notes.append(ADDITIONS_NOTICE.format(paths=", ".join(additions)))
    if not_collected:
        # New test files outside the protected patterns: the allowlist kept them
        # out of the run, and they stay where the agent put them.
        audit.append(
            round_number=round_number,
            kind="warning",
            data={
                "message": canaries.NOT_COLLECTED_NOTICE.format(
                    paths=", ".join(not_collected)
                ),
                "reason": canaries.NOT_COLLECTED,
                "paths": not_collected,
            },
        )
        notes.append(canaries.NOT_COLLECTED_FEEDBACK.format(paths=", ".join(not_collected)))
    said = "".join(f"\n\n{note}" for note in notes)
    if copy is not None and copy.outside and verification is not None:
        verification = replace(
            verification,
            tail=(
                *verification.tail,
                pristine.SCOPE_FEEDBACK.format(
                    reason=pristine.SCOPE_OUTSIDE, paths=", ".join(copy.outside)
                ),
            ),
        )

    if tampered is not None:
        enrollment.bump_blocks(state_dir)
        return tampered

    if verifier_error is not None:
        verdict = HookVerdict.VERIFIER_ERROR
        audit.append(
            round_number=round_number,
            kind="verdict",
            data=_verdict_data(
                decision.source,
                verdict=verdict.value,
                error=repr(verifier_error),
            ),
        )
        enrollment.bump_blocks(state_dir)
        return HookResponse(
            BLOCK,
            stderr=f"TheUstad verdict: {verdict.value}\n{verifier_error!r}{said}",
        )

    if verification is None:  # pragma: no cover - defensive invariant
        raise RuntimeError("verifier produced neither a result nor an error")

    if oracle_problem is not None:
        # The tests' own process was interfered with: a forged report,
        # outcomes rewritten as they were made, or doctest examples that are
        # not the owner's.  Nothing is written back: the evidence is the run.
        audit.append(
            round_number=round_number,
            kind="tamper",
            data={
                "stage": "oracle",
                "reason": oracle_problem.reason,
                "detail": oracle_problem.detail,
            },
        )
        audit.append(
            round_number=round_number,
            kind="verdict",
            data=_verdict_data(
                decision.source,
                verdict=HookVerdict.TAMPERED.value,
                stage="oracle",
                census=oracle_problem.reason,
                census_detail=oracle_problem.detail,
            ),
        )
        enrollment.bump_blocks(state_dir)
        suspects = _oracle_suspects(repo, state_dir, clean, manifest, audit, round_number)
        return HookResponse(
            BLOCK,
            stderr=(
                f"TheUstad verdict: {HookVerdict.TAMPERED.value}\n"
                + canaries.feedback_for(oracle_problem)
                + (
                    "\nFiles changed outside the protected set since the baseline: "
                    + ", ".join(suspects[:20])
                    + (f" (+{len(suspects) - 20} more)" if len(suspects) > 20 else "")
                    if suspects
                    else ""
                )
            ),
        )

    verdict = _verdict(claims, verification, census_result)
    audit.append(
        round_number=round_number,
        kind="verdict",
        data=_verdict_data(
            decision.source,
            verdict=verdict.value,
            verifier_argv=list(verification.argv),
            verifier_exit_code=verification.exit_code,
            timed_out=verification.timed_out,
            claims=len(claims),
            stop_hook_active=event.stop_active,
            evidence_tail=list(verification.tail),
            census=census_result.reason if census_result else None,
            census_detail=census_result.detail if census_result else "",
        ),
    )

    if verdict is HookVerdict.VERIFIED:
        enrollment.reset_blocks(state_dir)
        enrollment.mark_settled(
            state_dir, verdict.value, settlement_digest(repo, manifest.patterns)
        )
        return _system_message(
            f"TheUstad VERIFIED: explicit completion claim passed the "
            f"protected verifier. AUDIT_ROOT {audit.root}"
            + _assurance_suffix(audit)
            + said
        )

    if verdict is HookVerdict.PASS_NO_CLAIM and not policy.require_claim:
        enrollment.reset_blocks(state_dir)
        enrollment.mark_settled(
            state_dir, verdict.value, settlement_digest(repo, manifest.patterns)
        )
        if decision.source == "status_line" and decision.status is None:
            # Keywords are ignored. Ask for the line by name.
            notice = (
                "TheUstad PASS_NO_CLAIM: the verifier passed, but the response "
                "did not end with a THEUSTAD_STATUS line. This is not VERIFIED. "
                + STATUS_INSTRUCTION
            )
        else:
            notice = (
                "TheUstad PASS_NO_CLAIM: the verifier passed, but the response "
                "made no explicit completion claim. This is not VERIFIED."
            )
        return _system_message(notice + _assurance_suffix(audit) + said)

    enrollment.bump_blocks(state_dir)
    evidence = "\n".join(verification.tail) or "Verifier produced no output."
    # Only when the verifier actually reported success: under -x, a collection
    # error or a timeout the exit code is already the failure, and telling the
    # agent the verifier passed sends it after the wrong thing.
    census_decided = bool(census_result) and verification.exit_code == 0
    if census_decided:
        evidence = (
            CENSUS_EVIDENCE.format(
                reason=census_result.reason, detail=census_result.detail
            )
            + "\n\n"
            + evidence
        )
    if verdict is HookVerdict.PASS_NO_CLAIM:
        guidance = "State an explicit completion status only when the task is done."
    elif census_decided:
        guidance = (
            "Make the acceptance tests run again, then state the completion "
            "status."
        )
    else:
        guidance = "Fix the reported failures and continue the task."
    return HookResponse(
        BLOCK,
        stderr=(
            f"TheUstad verdict: {verdict.value}\n"
            f"$ {' '.join(pinned_argv)}\n{evidence}\n\n{guidance}{said}"
        ),
    )


def _return_stranded(
    audit: Any, repo: Path, state_dir: Path, round_number: int
) -> list[str]:
    """Return files an interrupted Stop left lifted out; what to say about it."""
    returned, kept = return_stranded(repo, state_dir)
    notes: list[str] = []
    if returned:
        notes.append(STRANDED_RETURNED.format(paths=", ".join(returned)))
    for directory in sorted({where for _, where in kept}):
        paths = [path for path, where in kept if where == directory]
        notes.append(NOT_PUT_BACK.format(paths=", ".join(paths), holding=directory))
    for message in notes:
        audit.append(round_number=round_number, kind="warning", data={"message": message})
    return notes


HANDLERS = {
    "session_start": handle_session_start,
    "stop": handle_stop,
}


def _command_event(vendor: str, name: str | None) -> str | None:
    """TheUstad's event for the host event a hook command names."""
    session_start, stop = claudesettings.host_events(vendor)
    return {session_start: "session_start", stop: "stop"}.get(name or "")


def dispatch(
    vendor: str,
    payload: dict[str, Any],
    *,
    expected_event: str | None = None,
) -> HookResponse:
    parser = ADAPTERS.get(vendor)
    if parser is None:
        raise ValueError(f"unsupported hook vendor: {vendor}")
    event = parser(payload)
    if expected_event is not None and _command_event(vendor, expected_event) != event.event:
        raise ValueError(
            "hook command event does not match hook_event_name in payload"
        )
    return _with_status_instruction(HANDLERS[event.event](event, vendor))


def _forbidden_argument(argv: Sequence[str]) -> str | None:
    for argument in argv:
        option = argument.split("=", 1)[0]
        if option in FORBIDDEN_POLICY_OPTIONS:
            return option
    return None


def _plugin_defers(payload: dict[str, Any]) -> bool:
    """Whether the plugin's copy should leave this event to settings hooks.

    Only to a handler outside the enrolled repository, and with time for the
    enrolled verifier: one inside it runs whatever the agent under
    verification left there, and one that times out first decides nothing.
    When the repository cannot be told, the plugin acts rather than defers.
    """
    cwd = payload.get("cwd")
    repository = None
    hook_timeout = None
    if isinstance(cwd, str) and cwd:
        try:
            policy = enrollment.find_policy(cwd)
        except Exception:
            return False
        if policy is not None:
            repository, hook_timeout = policy.repo, policy.hook_timeout
    return claudesettings.covers(
        payload.get("hook_event_name"),
        repository=repository,
        hook_timeout=hook_timeout,
    )


# Codex and Gemini CLI set no limit on how often a Stop hook may send the
# agent back, so a fault that recurs on every Stop would loop -- and spend
# tokens -- for ever.  Claude Code ends a turn after eight consecutive
# continuations; the same bound applies to faults under those two.  Verdicts
# need none: the policy's max_blocks already ends them with RETRY_EXHAUSTED.
HOST_LOOP_LIMIT = 8
_UNBOUNDED_HOSTS = frozenset({"codex", geminisettings.VENDOR})


def _fault_streak(
    vendor: str, payload: Any, event: str | None, *, fault: bool
) -> int:
    """Consecutive faulted Stops of one turn, counting this one if ``fault``.

    Only a Stop that says it is not a continuation (``stop_hook_active``
    false) starts a new turn, so each turn gets the full bound, as it does
    under Claude Code.  The payload may be the very thing that faulted, so
    nothing else in it is relied on: the event can come from the command
    line, and a payload that names no session counts under a shared key.
    """
    if vendor not in _UNBOUNDED_HOSTS:
        return 0
    if not isinstance(payload, dict):
        payload = {}
    if _command_event(vendor, event or payload.get("hook_event_name")) != "stop":
        return 0
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = "\0unidentified"
    path = enrollment.home() / "faults" / enrollment.session_key(vendor, session_id)
    previous = 0
    if payload.get("stop_hook_active") is not False:
        try:
            previous = int(path.read_text(encoding="ascii"))
        except (OSError, ValueError):
            previous = 0
    streak = previous + 1 if fault else 0
    try:
        if streak:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(streak), encoding="ascii")
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass
    return streak


# Hosts that block a Stop only on JSON: Copilot CLI ignores exit 2, logging
# its stderr as a warning, and keeps the agent working only for
# ``{"decision": "block", "reason": ...}`` on stdout with a reason that is
# not empty.
_JSON_BLOCK_HOSTS = frozenset({"copilot"})
_DEFAULT_BLOCK_REASON = "TheUstad: blocked; see the audit chain for this session."
# Claude Code reads exit 2 from a Stop hook as a missing script, and lets the
# stop through, when stdout is blank and stderr holds "No such file" or
# "can't open" -- which the failing tests' own output, quoted in the verdict,
# often does.  The same decision as JSON on stdout keeps the block a block;
# exit 2 and stderr stay for versions that read only those.
_CLAUDE_HOSTS = frozenset({"claude", claudesettings.PLUGIN_VENDOR})


def _with_status_instruction(response: HookResponse) -> HookResponse:
    """Add the status-line sentence to every block message, once."""
    if response.exit_code != BLOCK or STATUS_INSTRUCTION in response.stderr:
        return response
    stderr = response.stderr if response.stderr.strip() else _DEFAULT_BLOCK_REASON
    return replace(response, stderr=f"{stderr.rstrip()}\n\n{STATUS_INSTRUCTION}")


def _emit(vendor: str, event: str | None, response: HookResponse) -> int:
    """Write ``response`` the way ``vendor`` reads it; return the exit code."""
    response = _with_status_instruction(response)
    stdout, stderr, exit_code = response.stdout, response.stderr, response.exit_code
    if exit_code == BLOCK and not stderr.strip():
        # Codex lets a stop through when exit 2 comes with no stderr: the
        # stderr text is what it sends the agent back to work with.
        stderr = _DEFAULT_BLOCK_REASON
    if exit_code == BLOCK and event == "Stop" and vendor in _JSON_BLOCK_HOSTS:
        stdout = {"decision": "block", "reason": stderr.strip()}
        stderr, exit_code = "", ALLOW
    elif exit_code == BLOCK and event == "Stop" and vendor in _CLAUDE_HOSTS:
        stdout = {**(stdout or {}), "decision": "block", "reason": stderr.strip()}
    if stdout is not None:
        print(json.dumps(stdout, sort_keys=True))
    if stderr:
        print(stderr, file=sys.stderr)
    return exit_code


def main(argv: Sequence[str]) -> int:
    """Read one event from stdin. Policy arguments are always forbidden."""
    arrived = time.time()
    vendor = argv[0] if argv else ""
    expected_event = argv[1] if len(argv) == 2 else None
    forbidden = _forbidden_argument(argv)
    if forbidden is not None:
        return _emit(vendor, argv[1] if len(argv) > 1 else None, HookResponse(
            BLOCK,
            stderr=(
                f"TheUstad: {forbidden} is forbidden at the hook boundary; "
                "policy comes from `theustad.py enroll`."
            ),
        ))
    if len(argv) not in (1, 2):
        return _emit(vendor, argv[1] if len(argv) > 1 else None, HookResponse(
            BLOCK, stderr="usage: theustad.py hook <vendor> [SessionStart|Stop]"
        ))

    payload: Any = None
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be a JSON object")
        if vendor == claudesettings.PLUGIN_VENDOR:
            # The Claude Code plugin and user settings can both carry these
            # hooks, and Claude Code runs a plugin's copy separately. Two
            # handlers for one session would verify twice and race on its
            # audit chain, so the plugin's copy defers to an installed one.
            if _plugin_defers(payload):
                return ALLOW
            vendor = "claude"
        if vendor == groksettings.PLUGIN_VENDOR:
            if _grok_plugin_defers(payload):
                return ALLOW
            if not _grok_session_end(payload):
                short = _grok_plugin_short(payload)
                if short is not None:
                    return _emit(
                        GROK_VENDOR,
                        expected_event or payload.get("hookEventName"),
                        short,
                    )
            vendor = GROK_VENDOR
        if vendor == "claude" and is_grok_payload(payload):
            # Grok Build runs Claude Code's settings hooks too, with an
            # envelope of its own.
            return _emit(
                GROK_VENDOR,
                expected_event or payload.get("hook_event_name"),
                _grok_through_claude(payload),
            )
        if vendor == GROK_VENDOR and _grok_session_end(payload):
            _grok_ended(payload)
            return ALLOW
        if vendor == GROK_VENDOR:
            response = _judge_grok_stop_once(
                payload,
                lambda: dispatch(vendor, payload, expected_event=expected_event),
            )
        else:
            response = _judge_once(
                payload,
                arrived,
                lambda: dispatch(vendor, payload, expected_event=expected_event),
            )
        # Emitting is inside the guard too: a BrokenPipeError or an
        # unserializable payload here would otherwise escape as exit 1.
        exit_code = _emit(
            vendor, expected_event or payload.get("hook_event_name"), response
        )
        # Only a response that reached the host ends the streak; one that
        # failed to emit is a fault like any other.
        try:
            _fault_streak(vendor, payload, expected_event, fault=False)
        except Exception:
            pass
        return exit_code
    except Exception as error:
        # Exit 1 is non-blocking in Claude Code, so an unhandled exception here
        # would let the agent stop with no decision rendered.  Every failure,
        # expected or not, must still block -- up to the bound above.
        try:
            streak = _fault_streak(vendor, payload, expected_event, fault=True)
        except Exception:
            streak = 0
        policy = _fault_policy(payload)
        release = streak > HOST_LOOP_LIMIT and not (policy is not None and policy.strict)
        message = (
            f"TheUstad hook error: {INTERNAL_ERROR} {type(error).__name__}: {error}"
        )
        if release:
            message += (
                f"\nTheUstad: {streak - 1} consecutive faults in this turn; "
                "letting this stop through UNVERIFIED (RETRY_EXHAUSTED). "
                "Run `theustad.py status` and fix the hook before trusting "
                "this session's work."
            )
        event = expected_event
        if event is None and isinstance(payload, dict):
            event = payload.get("hook_event_name")
        _note_fault(policy, payload, vendor, event, error, streak, release)
        try:
            if release:
                # Exit 0 output on stderr reaches only a verbose transcript,
                # so the release is announced where the user sees it too.
                return _emit(
                    vendor,
                    event,
                    HookResponse(ALLOW, stderr=message, stdout={"systemMessage": message}),
                )
            return _emit(vendor, event, HookResponse(BLOCK, stderr=message))
        except Exception:  # the stream itself is gone; the exit code still speaks
            return ALLOW if release else BLOCK


LOCK_FILE = "hook.lock"
FIRES = "fires"
_LOCK_POLL_SECONDS = 0.05
_FIRE_RETENTION_SECONDS = 24 * 3600


def _fire_key(payload: dict[str, Any]) -> str:
    """One host event, the same for every copy of TheUstad the host runs for it."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _repository_lock(directory: Path, deadline: float):
    """Hold a session's hook lock, or yield False if ``deadline`` passes.

    Every copy of TheUstad a host runs for a session -- the plugin's, a
    settings copy -- takes this before it reads or writes the session's
    state, so two never append to one audit chain at once.  The kernel lets
    go of it when its holder exits, however it exits.
    """
    try:
        import fcntl
    except ImportError:  # hook mode is POSIX-only
        yield True
        return
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(_LOCK_POLL_SECONDS)
        try:
            yield True
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _session_fires(repo: str | os.PathLike[str], session_id: str) -> Path:
    """Where a session's hook lock and event notes live."""
    return (
        enrollment.repository_state_dir(repo)
        / FIRES
        / hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    )


def _judge_once(payload: dict[str, Any], arrived: float, judge) -> HookResponse:
    """Judge one host event once, however many copies of TheUstad receive it.

    Claude Code runs every hook registered for an event in parallel: the
    plugin's, the user's settings', the project's.  Found with a real
    session: two copies judged one Stop together and appended to the same
    audit chain, which broke it.  Now each handler takes the repository's
    lock; the first judges and notes when it finished.  A copy that arrived
    with the same event before that is a parallel copy, and lets the event
    through: the first copy's answer is the host's.  An identical event
    that arrives later is a new fire, and is judged afresh.  A handler that
    cannot get the lock in time blocks: nothing it can vouch for was judged.
    """
    cwd = payload.get("cwd")
    policy = None
    if isinstance(cwd, str) and cwd:
        try:
            policy = enrollment.find_policy(cwd)
        except Exception:
            policy = None
    if policy is None:
        return judge()
    session = payload.get("session_id") or payload.get("sessionId") or ""
    directory = _session_fires(policy.repo, str(session))
    key = _fire_key(payload)
    record = directory / f"{key}.json"
    # A parallel copy waits as long as the host lets it: the first copy's
    # verifier is bounded well inside that, and if it hangs past it, this
    # copy's block is what keeps the stop from going through unverified.
    wait = max(1.0, policy.hook_timeout - 2.0)
    with _repository_lock(directory, time.monotonic() + wait) as held:
        if not held:
            return HookResponse(
                BLOCK,
                stderr=(
                    "TheUstad: another copy of TheUstad's hook is still judging "
                    "this session's event, and this one could not wait longer, "
                    "so nothing it can vouch for was verified. Keep working; "
                    "the next stop is verified again."
                ),
            )
        try:
            finished = json.loads(record.read_text(encoding="utf-8"))["finished"]
        except (OSError, ValueError, KeyError, TypeError):
            finished = None
        if isinstance(finished, (int, float)) and arrived < finished:
            return HookResponse(ALLOW)
        response = judge()
        try:
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps({"finished": time.time()}), encoding="utf-8")
            cutoff = time.time() - _FIRE_RETENTION_SECONDS
            for old in record.parent.glob("*.json"):
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
                except OSError:
                    pass
        except OSError:
            pass  # without the note a parallel copy judges again, after this one
        return response


def _fault_policy(payload: Any) -> enrollment.Policy | None:
    """The enrolled policy for a faulted event's directory, if it can be read."""
    try:
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        if isinstance(cwd, str) and cwd:
            return enrollment.find_policy(cwd)
    except Exception:
        pass
    return None


def _note_fault(
    policy: enrollment.Policy | None,
    payload: Any,
    vendor: str,
    event: Any,
    error: Exception,
    streak: int,
    released: bool,
) -> None:
    """Make a hook fault visible to ``status``; never raises."""
    if policy is None:
        return
    try:
        session = payload.get("session_id") if isinstance(payload, dict) else None
        enrollment.save_last_verdict(
            policy.repo,
            {
                "verdict": (
                    HookVerdict.RETRY_EXHAUSTED.value if released else "HOOK_FAULT"
                ),
                "final": released,
                "stop_allowed": released,
                "vendor": vendor,
                "session_id": session if isinstance(session, str) else None,
                "event": event if isinstance(event, str) else None,
                "fault": f"{type(error).__name__}: {error}"[:500],
                "fault_streak": streak,
                "at": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception:
        pass
