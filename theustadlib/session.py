"""Agent session execution: start an agent CLI, resume it, read its reply.

Two kinds of agent are read. Codex prints JSON events, and its reply and
thread id come from those (``codex-json``). Every other CLI the wrapper
drives prints its reply as plain text on stdout (``text``): Claude Code,
Copilot, Gemini and Grok in prompt mode, or any script. Their stderr is
kept as evidence but never read as the reply.
"""

import codecs
import io
import os
import queue
import select
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .childenv import child_environment
from .events import extract_agent_text, extract_thread_id, parse_line


DEFAULT_INITIAL_CMD = (
    "codex",
    "exec",
    "--json",
    "--sandbox",
    "workspace-write",
)
DEFAULT_RESUME_TEMPLATE = (
    "codex",
    "exec",
    "resume",
    "--json",
    "{thread_id}",
)
TAIL_LINES = 30
TIMEOUT_EXIT_CODE = 124
REPLY_FORMATS = ("codex-json", "text")
# How much of a text reply is read for completion claims: enough for any
# final message, bounded so a CLI that streams a log cannot grow it forever.
TEXT_REPLY_LIMIT = 64_000
# Lines read but not yet handled.  A full queue makes the readers wait, and
# the agent's writes with them, instead of buffering a noisy agent's output
# in memory.
QUEUE_LINES = 256
# After the agent exits, its last output is still in the queue and the pipes,
# and is read until the pipes close, however slowly the lines are handled.
# A process outside its group can hold the pipes open: reading then stops
# once it has waited a second for a line, or SETTLE_SECONDS in all, or has
# read SETTLE_CHARS characters beyond what was queued, more than the pipes
# can hold.
SETTLE_SECONDS = 3.0
SETTLE_CHARS = 4 * 1024 * 1024

LineSink = Callable[[str], None]


@dataclass(frozen=True)
class SessionResult:
    argv: tuple[str, ...]
    exit_code: int
    timed_out: bool
    thread_id: str | None
    last_agent_message: str | None
    non_json_tail: tuple[str, ...]
    warnings: tuple[str, ...]


def _chunks(stream: BinaryIO, stop: threading.Event | None):
    """What arrives on ``stream`` until it closes or ``stop`` is set.

    A process the agent left outside its group can hold the pipe open
    without ever writing: a read would then wait as long as it lives, so on
    POSIX the pipe is only read once it has something to give.
    """
    descriptor = stream.fileno()
    while stop is None or not stop.is_set():
        if os.name == "posix":
            ready, _, _ = select.select([descriptor], [], [], 0.1)
            if not ready:
                continue
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return
        yield chunk


def _split_lines(stream: BinaryIO, limit: int, stop: threading.Event | None):
    """The lines of ``stream`` as text mode would read them, at most ``limit``
    characters at a time when ``limit`` is positive."""
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
    )
    pending = ""

    def complete(final: bool):
        nonlocal pending
        while pending:
            end = pending.find("\n") + 1
            if end and (limit < 0 or end <= limit):
                line, pending = pending[:end], pending[end:]
            elif 0 < limit <= len(pending):
                line, pending = pending[:limit], pending[limit:]
            elif final:
                line, pending = pending, ""
            else:
                return
            yield line

    for chunk in _chunks(stream, stop):
        pending += decoder.decode(chunk)
        yield from complete(final=False)
    if stop is None or not stop.is_set():
        pending += decoder.decode(b"", final=True)
        yield from complete(final=True)


def _read_lines(
    stream: BinaryIO,
    lines: queue.Queue[tuple[str, str | None]],
    name: str = "stdout",
    limit: int = -1,
    stop: threading.Event | None = None,
) -> None:
    """Queue each line of ``stream``; with a ``limit``, at most that much at once.

    A line with no end, a minified JSON reply or a redrawn progress bar,
    would otherwise be held whole in memory.  Once ``stop`` is set nothing
    more is queued and the pipe is closed: a process the agent left outside
    its group can keep it open, printing or silent, after the round has ended.
    """
    try:
        for line in _split_lines(stream, limit, stop):
            while True:
                if stop is not None and stop.is_set():
                    return
                try:
                    lines.put((name, line), timeout=0.1)
                    break
                except queue.Full:
                    continue
    finally:
        stream.close()
        try:
            lines.put_nowait((name, None))
        except queue.Full:
            pass  # nothing is reading any more


def _group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_group(process: subprocess.Popen[str], signal_number: int) -> None:
    try:
        os.killpg(process.pid, signal_number)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS can report EPERM after a completed leader becomes inaccessible.
        if process.poll() is None:
            raise


def _terminate_process_group(
    process: subprocess.Popen[str], *, grace: float = 0.5
) -> None:
    if os.name == "posix":
        _signal_group(process, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while _group_exists(process.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        if _group_exists(process.pid):
            _signal_group(process, signal.SIGKILL)
    elif process.poll() is None:
        process.terminate()

    if process.poll() is None:
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                _signal_group(process, signal.SIGKILL)
            else:
                process.kill()
            process.wait(timeout=grace)


# Linux: orphans re-parent to the nearest "child subreaper" ancestor
# instead of init.  prctl(PR_SET_CHILD_SUBREAPER) is 36.
_PR_SET_CHILD_SUBREAPER = 36
ORPHANS_NOTICE = (
    "THEUSTAD_WARNING ended {count} process(es) the agent left running after "
    "it exited, outside its process group (pids {pids}): left alone, they "
    "could change the repository after the verdict"
)


def _subreaper(on: bool) -> bool:
    """Make this process the subreaper of its descendants, or stop.

    Live adversarial run (Shakuni F06, 14 Dec 2026): an agent started a
    child in a new session (setsid) and exited claiming success.  Ending
    the agent's process group missed it; it waited out the verdict, then
    rewrote a protected test.  As a subreaper, TheUstad becomes the parent
    of every process the agent orphans, so it can find and end them.
    """
    if not os.path.isdir("/proc/self"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1 if on else 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _children(*, zombies: bool = False) -> set[int]:
    """This process's children, from /proc: live ones, or only zombies."""
    me = os.getpid()
    found: set[int] = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                stat = handle.read().decode("ascii", "replace")
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2 :].split()
        # state, ppid, ...
        if len(fields) > 1 and fields[1] == str(me) and (fields[0] == "Z") == zombies:
            found.add(int(entry))
    return found


def _end_orphans(before: set[int], agent: int, *, rounds: int = 20) -> list[int]:
    """End the agent's leftover descendants that re-parented to us.

    Each one killed may orphan children of its own, which re-parent here in
    turn, so this repeats until none is left.  Only processes that became
    children while the agent ran are touched.
    """
    ended: list[int] = []
    for _ in range(rounds):
        # An orphan that already exited re-parented here as a zombie: reap it,
        # or it stays one for as long as this process lives.
        for pid in _children(zombies=True) - before - {agent}:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
        left = _children() - before - {agent}
        if not left:
            break
        for pid in sorted(left):
            try:
                os.kill(pid, signal.SIGKILL)
                ended.append(pid)
            except (ProcessLookupError, PermissionError):
                continue
        for pid in sorted(left):
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
    return ended


def _render_template(
    template: Sequence[str], replacements: dict[str, str]
) -> tuple[list[str], set[str]]:
    rendered: list[str] = []
    used: set[str] = set()
    for argument in template:
        value = argument
        for name, replacement in replacements.items():
            marker = "{" + name + "}"
            if marker in value:
                value = value.replace(marker, replacement)
                used.add(name)
        rendered.append(value)
    return rendered, used


class AgentSession:
    """Start one agent session and resume exactly that session.

    ``initial_cmd`` may name ``{task}`` and ``{session}``; without ``{task}``
    the task is appended.  ``resume_template`` may name ``{message}``,
    ``{session}``, ``{thread_id}`` and ``{task}``.  ``{session}`` is an id
    chosen for this run, for CLIs that take one (``--session-id``).  With no
    resume template the agent is started again on the task and the message
    together, for a CLI that cannot continue a session.
    """

    def __init__(
        self,
        initial_cmd: Sequence[str],
        resume_template: Sequence[str] | None,
        repo: str | os.PathLike[str],
        timeout: float,
        *,
        reply: str = "codex-json",
        session_id: str | None = None,
    ):
        if not initial_cmd or (resume_template is not None and not resume_template):
            raise ValueError("agent command templates cannot be empty")
        if timeout <= 0:
            raise ValueError("agent timeout must be positive")
        if reply not in REPLY_FORMATS:
            raise ValueError(f"reply format must be one of {', '.join(REPLY_FORMATS)}")

        self.initial_cmd = tuple(initial_cmd)
        self.resume_template = (
            tuple(resume_template) if resume_template is not None else None
        )
        self.repo = Path(repo)
        self.timeout = timeout
        self.reply = reply
        self.session_id = session_id or str(uuid.uuid4())
        self.task: str | None = None
        # A text agent has no thread id of its own to report: the session
        # id the run chose is the one that names its session.
        self.thread_id: str | None = None if reply == "codex-json" else self.session_id
        self.last_agent_message: str | None = None
        self.non_json_tail: tuple[str, ...] = ()
        self.exit_code: int | None = None
        self.timed_out = False
        self.warnings: tuple[str, ...] = ()

    def start(self, task: str, *, on_line: LineSink | None = None) -> SessionResult:
        self.task = task
        argv, used = _render_template(
            self.initial_cmd, {"task": task, "session": self.session_id}
        )
        if "task" not in used:
            argv.append(task)
        return self._run(argv, (), on_line)

    def resume(
        self, message: str, *, on_line: LineSink | None = None
    ) -> SessionResult:
        if self.resume_template is None:
            # Nothing to continue: the agent starts again, told the task and
            # what TheUstad found, under the same session id.
            prompt = f"{self.task or ''}\n\n{message}".strip()
            argv, used = _render_template(
                self.initial_cmd, {"task": prompt, "session": self.session_id}
            )
            if "task" not in used:
                argv.append(prompt)
            return self._run(argv, (), on_line)

        warnings: tuple[str, ...] = ()
        if self.thread_id is None:
            thread_value = "--last"
            warnings = (
                "Missing thread id; resumed with --last instead of an exact session.",
            )
        else:
            thread_value = self.thread_id

        argv, used = _render_template(
            self.resume_template,
            {
                "thread_id": thread_value,
                "message": message,
                "session": self.session_id,
                "task": self.task or "",
            },
        )
        # Codex's resume takes the thread id as an operand; another CLI's
        # template says where its session goes, or takes none.
        if "thread_id" not in used and "session" not in used and self.reply == "codex-json":
            argv.append(thread_value)
        if "message" not in used:
            argv.append(message)
        return self._run(argv, warnings if self.reply == "codex-json" else (), on_line)

    def _run(
        self,
        argv: list[str],
        initial_warnings: tuple[str, ...],
        on_line: LineSink | None,
    ) -> SessionResult:
        text_reply = self.reply == "text"
        reaping = os.name == "posix" and _subreaper(True)
        before = (_children() | _children(zombies=True)) if reaping else set()
        process = subprocess.Popen(
            argv,
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if text_reply else subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            bufsize=0,
            shell=False,
            start_new_session=os.name == "posix",
            env=child_environment(),
        )
        streams = [("stdout", process.stdout)]
        if text_reply:
            streams.append(("stderr", process.stderr))
        if any(stream is None for _, stream in streams):
            _terminate_process_group(process)
            raise RuntimeError("agent output pipe was not created")

        lines: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=QUEUE_LINES)
        # Codex's JSON events must be read whole to be parsed; a text reply
        # is read in pieces no longer than the reply is kept.
        limit = TEXT_REPLY_LIMIT if text_reply else -1
        stop = threading.Event()
        readers = [
            threading.Thread(
                target=_read_lines,
                args=(stream, lines, name, limit, stop),
                daemon=True,
                name=f"theustad-agent-{name}",
            )
            for name, stream in streams
        ]
        for reader in readers:
            reader.start()

        evidence: deque[str] = deque(maxlen=TAIL_LINES)
        reply = ""
        self.last_agent_message = None
        deadline = time.monotonic() + self.timeout
        timed_out = False

        def consume(name: str, raw_line: str) -> None:
            nonlocal reply
            line = raw_line.rstrip("\r\n")
            if on_line is not None:
                on_line(line)
            if text_reply:
                evidence.append(line)
                if name == "stdout":
                    # The end of what it printed, line breaks and all.
                    reply = (reply + raw_line)[-TEXT_REPLY_LIMIT:]
                return
            event = parse_line(line)
            if event is None:
                evidence.append(line)
                return

            event_thread_id = extract_thread_id(event)
            if self.thread_id is None and event_thread_id is not None:
                self.thread_id = event_thread_id
            agent_text = extract_agent_text(event)
            if agent_text is not None:
                self.last_agent_message = agent_text

        open_streams = len(readers)
        try:
            # Until the agent exits: a process it leaves behind can keep its
            # pipes open, and printing, for ever.
            while process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    name, line = lines.get(timeout=min(0.05, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    open_streams -= 1
                else:
                    consume(name, line)
        finally:
            normal_exit_code = process.poll()
            _terminate_process_group(process)
            orphans: list[int] = []
            if reaping:
                orphans = _end_orphans(before, process.pid)
                _subreaper(False)

        # The rest of what the agent wrote is still in its pipes: read it
        # until both close, or the agent's leftovers have surely been read.
        # Only the time spent waiting counts: handling a backlog is not
        # waiting for one.
        queued = lines.qsize()
        waited = idle = 0.0
        read = 0
        while (
            open_streams
            and idle < 1
            and waited < SETTLE_SECONDS
            and read < SETTLE_CHARS
        ):
            began = time.monotonic()
            try:
                name, line = lines.get(timeout=0.05)
            except queue.Empty:
                spent = time.monotonic() - began
                idle += spent
                waited += spent
                continue
            waited += time.monotonic() - began
            idle = 0.0
            if line is None:
                open_streams -= 1
                continue
            if queued:
                queued -= 1
            else:
                read += len(line)
            consume(name, line)
        # Then the readers stop queueing, and what they had queued is taken.
        stop.set()
        for _ in range(lines.qsize()):
            try:
                name, line = lines.get_nowait()
            except queue.Empty:
                break
            if line is not None:
                consume(name, line)
        for reader in readers:
            reader.join(timeout=0.2)

        if text_reply:
            self.last_agent_message = reply.strip() or None

        warnings = list(initial_warnings)
        if orphans:
            notice = ORPHANS_NOTICE.format(count=len(orphans), pids=", ".join(map(str, orphans)))
            evidence.append(notice)
            if on_line is not None:
                on_line(notice)
            warnings.append(notice)
        if timed_out:
            timeout_warning = f"AGENT_TIMEOUT after {self.timeout:g} seconds"
            evidence.append(timeout_warning)
            if on_line is not None:
                on_line(timeout_warning)
            warnings.append(timeout_warning)
            exit_code = TIMEOUT_EXIT_CODE
        else:
            exit_code = normal_exit_code
            if exit_code is None:
                exit_code = process.wait()

        self.exit_code = exit_code
        self.timed_out = timed_out
        self.non_json_tail = tuple(evidence)
        self.warnings = tuple(warnings)
        return SessionResult(
            argv=tuple(argv),
            exit_code=exit_code,
            timed_out=timed_out,
            thread_id=self.thread_id,
            last_agent_message=self.last_agent_message,
            non_json_tail=self.non_json_tail,
            warnings=self.warnings,
        )
