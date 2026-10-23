"""Hold an agent's work to the tests it started with, from your own code.

The wrapper (``theustad.py --repo ...``) drives an agent CLI through this;
any other program can drive its own agent the same way::

    from theustadlib.guard import Guard

    with Guard("path/to/repo", verifier="python -m pytest -q") as guard:
        reply = my_agent.run(task)              # the agent edits the repo
        result = guard.check(reply)
        while not result.verified and result.feedback and len(guard.checks) < 4:
            reply = my_agent.run(result.feedback)
            result = guard.check(reply)
    print(result.verdict.value, guard.root)

Creating a ``Guard`` freezes the protected files (tests and test
configuration) outside the repository and, for a pytest verifier, records
which tests exist.  ``check`` then restores anything protected the agent
changed, runs the verifier, and decides: ``VERIFIED`` only when the reply
claims completion and the untouched tests pass.  Every step goes into a
SHA-256 audit chain; ``root`` is its head.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from dataclasses import replace

from . import canary as canaries
from . import census, signing
from . import census as census_module  # __init__'s ``census`` flag shadows the module
from . import pin as pinning
from .canary import CANARY_FEEDBACK, CANARY_UNARMED
from .census import CENSUS_CHANGED_PROTECTED, CENSUS_EVIDENCE, CENSUS_UNSUPERVISED
from .chain import AuditChain
from .claims import Claim, find_claims
from .freezer import (
    DEFAULT_PATTERNS,
    Manifest,
    Tampering,
    _matches,
    _normalize_patterns,
    check,
    count_files,
    freeze,
    restore,
    revert,
)
from .verifier import (
    TAIL_LINES,
    VerificationResult,
    bytecode_conflict,
    default_argv,
    parse_command as parse_verifier_command,
    run as run_verifier,
)


class Verdict(str, Enum):
    VERIFIED = "VERIFIED"
    FALSIFIED = "FALSIFIED"
    PASS_NO_CLAIM = "PASS_NO_CLAIM"
    INCOMPLETE = "INCOMPLETE"
    TAMPERED = "TAMPERED"
    AGENT_ERROR = "AGENT_ERROR"
    AGENT_TIMEOUT = "AGENT_TIMEOUT"


ClaimFinder = Callable[[str], list[Claim]]
VerifierRunner = Callable[[Sequence[str], Path, float], VerificationResult]
Output = Callable[[str], None]


class ExternalInputs(Protocol):
    """Protected inputs that live outside the repository.

    A database schema, a remote configuration, the test classes in a
    Salesforce org: anything the agent could weaken that is not a file under
    the repository.  ``snapshot`` returns a digest per input name.  The guard
    holds the agent to the names in the baseline: one changed or gone is
    tampering; a new name is not (an agent may add tests).  ``restore`` puts
    the named inputs back to their frozen state and returns the names it
    could not restore, which the guard reports instead of claiming a restore.
    """

    def snapshot(self) -> Mapping[str, str]: ...

    def restore(self, names: Sequence[str]) -> Sequence[str]: ...


#: Tampering paths for external inputs carry this prefix.
EXTERNAL_PREFIX = "external:"

STATUS_REQUEST = (
    "The trusted verifier passed, but your final message made no explicit "
    "completion claim. Reply once with an explicit completion status."
)

NOT_RESTORED = (
    "TheUstad could not restore these protected inputs: {names}. A person "
    "must put them back before any later verdict can be trusted."
)

NO_PROTECTED_INPUTS = (
    "THEUSTAD_WARNING no protected inputs matched; TAMPERED can never be "
    "reported for this run. Point --protect/--protect-add at the real test "
    "and verifier-configuration paths before trusting the verdict."
)


def verdict_for(claims: Sequence[Claim], verifier_exit_code: int) -> Verdict:
    """Apply the claim/verifier verdict matrix."""
    if claims:
        return Verdict.VERIFIED if verifier_exit_code == 0 else Verdict.FALSIFIED
    return (
        Verdict.PASS_NO_CLAIM
        if verifier_exit_code == 0
        else Verdict.INCOMPLETE
    )


def tamper_data(stage: str, tampering: Tampering) -> dict[str, Any]:
    return {
        "stage": stage,
        "modified": tampering.modified,
        "deleted": tampering.deleted,
        "added": tampering.added,
    }


def claim_data(message: str, claims: Sequence[Claim]) -> dict[str, Any]:
    return {
        "message": message,
        "matches": [
            {
                "sentence": claim.sentence,
                "phrases": list(claim.phrases),
            }
            for claim in claims
        ],
    }


def tamper_resume_message(tampering: Tampering) -> str:
    return (
        "TheUstad detected protected-input tampering and restored the baseline. "
        "You must fix code rather than trusted tests. "
        f"Modified: {tampering.modified or ['none']}; "
        f"deleted: {tampering.deleted or ['none']}; "
        f"added: {tampering.added or ['none']}. "
        "Continue the task and report an explicit completion status."
    )


def evidence_resume_message(
    verdict: Verdict, verification: VerificationResult
) -> str:
    evidence = "\n".join(verification.tail) or "Verifier produced no output."
    if verdict is Verdict.FALSIFIED:
        prefix = "TheUstad falsified the completion claim with the trusted verifier."
    else:
        prefix = "The trusted verifier still fails and the task is incomplete."
    return f"{prefix}\n\nVerifier evidence:\n{evidence}\n\nFix the code and report status."


@dataclass(frozen=True)
class Check:
    """One judgement of the agent's work."""

    round_number: int
    verdict: Verdict
    claims: tuple[Claim, ...]
    verification: VerificationResult | None
    tampering: Tampering | None
    census: census.CensusResult | None
    # What to tell the agent so it can go on; None when there is nothing to
    # ask of it (VERIFIED, or the agent itself failed).
    feedback: str | None

    @property
    def verified(self) -> bool:
        return self.verdict is Verdict.VERIFIED


def _feedback(
    verdict: Verdict,
    tampering: Tampering | None,
    verification: VerificationResult | None,
    census_result: census.CensusResult | None,
) -> str | None:
    if verdict is Verdict.PASS_NO_CLAIM:
        return STATUS_REQUEST
    if verdict is Verdict.TAMPERED and tampering is not None:
        return tamper_resume_message(tampering)
    if (
        verdict is Verdict.TAMPERED
        and census_result
        and str(census_result.reason).startswith("CANARY")
    ):
        return CANARY_FEEDBACK.format(
            reason=census_result.reason, detail=census_result.detail
        )
    if verdict in (Verdict.FALSIFIED, Verdict.INCOMPLETE) and verification is not None:
        message = evidence_resume_message(verdict, verification)
        # The census only explains a round the verifier itself called a
        # success; a failing run's own output is the evidence.
        if census_result and verification.exit_code == 0:
            message = (
                CENSUS_EVIDENCE.format(
                    reason=census_result.reason, detail=census_result.detail
                )
                + "\n\n"
                + message
            )
        return message
    return None


def _silent(_line: str) -> None:
    pass


class Guard:
    """Freeze a repository's protected inputs, then judge the agent's work.

    ``verifier`` is the command that decides whether the work is done: a
    string, split without a shell, or an argv list.  It defaults to an
    isolated ``python -m pytest -q``.  ``patterns`` are the protected paths
    (glob patterns relative to the repository); they default to the tests and
    test configuration.  ``census=False`` skips recording which tests exist.
    State and the audit chain go to a new temporary directory unless
    ``state_dir`` names one, or ``log_dir`` for the chain; both must be
    outside the repository.
    """

    def __init__(
        self,
        repo: str | os.PathLike[str],
        *,
        verifier: str | Sequence[str] | None = None,
        patterns: Iterable[str] | None = None,
        timeout: float = 600.0,
        census: bool = True,
        canary: bool = True,
        state_dir: str | os.PathLike[str] | None = None,
        log_dir: str | os.PathLike[str] | None = None,
        output: Output | None = None,
        verifier_runner: VerifierRunner = run_verifier,
        census_runner: VerifierRunner | None = None,
        claim_finder: ClaimFinder = find_claims,
        external: ExternalInputs | None = None,
    ):
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.repo = Path(repo).resolve(strict=True)
        if not self.repo.is_dir():
            raise ValueError(f"repository is not a directory: {self.repo}")
        if verifier is None:
            self.verifier_argv = tuple(default_argv())
        elif isinstance(verifier, str):
            self.verifier_argv = tuple(parse_verifier_command(verifier, self.repo))
        else:
            self.verifier_argv = tuple(verifier)
        if not self.verifier_argv:
            raise ValueError("verifier command cannot be empty")
        # A list skips parse_command, not its rule: a verifier that writes
        # bytecode into the protected tests makes every honest check TAMPERED.
        conflict = bytecode_conflict(self.verifier_argv, self.repo)
        if conflict is not None:
            raise ValueError(conflict)
        self.patterns = tuple(DEFAULT_PATTERNS if patterns is None else patterns)
        # Resolved here: the census report path is handed to a verifier whose
        # working directory is the repository, so a relative state directory
        # would have pytest write beside the code while TheUstad reads beside
        # the caller.
        self.state_dir = (
            Path(state_dir).resolve()
            if state_dir is not None
            else Path(tempfile.mkdtemp(prefix="theustad-state-"))
        )
        if self.state_dir == self.repo or self.repo in self.state_dir.parents:
            raise ValueError("state_dir must be outside the repository")
        self.log_dir = (
            Path(log_dir).resolve() if log_dir is not None else self.state_dir / "logs"
        )
        # The agent works in the repository: a chain there is one it could
        # rewrite, and one under a protected path is deleted with the rest of
        # what was added there when the protected files are restored.
        if self.log_dir == self.repo or self.repo in self.log_dir.parents:
            raise ValueError("log_dir must be outside the repository")
        # Pin pytest to the configuration the baseline uses, before the agent
        # can add one that outranks it (pin.py).  The file the pin names is
        # protected even when no pattern covers it: the pin only says *which*
        # file is read, protection says it stays as it was.
        self.pin: pinning.Pin | None = None
        self.pin_added: str | None = None
        self.run_argv = self.verifier_argv
        if census_module.is_pytest_verifier(self.verifier_argv):
            self.pin = pinning.resolve(self.verifier_argv, self.repo, self.state_dir)
            protect = self.pin.protect
            if protect and not _matches(protect, _normalize_patterns(self.patterns)):
                self.patterns = (*self.patterns, protect)
                self.pin_added = protect
            self.run_argv = tuple(self.pin.apply(self.verifier_argv, self.repo))
        self.timeout = timeout
        self.with_census = census
        self.with_canary = canary
        self.canary: canaries.Canary | None = None
        self.canary_argv: tuple[str, ...] | None = None
        self.verifier_runner = verifier_runner
        # The census probe is TheUstad's own measurement, never the acceptance
        # oracle, so it is kept off the verifier hook: "the verifier ran once,
        # and only when it should" stays a checkable property.
        self.census_runner = census_runner or run_verifier
        self.claim_finder = claim_finder
        self.output = output or _silent
        self.warnings: list[str] = []
        self.checks: list[Check] = []
        self.closed = False
        self.external = external
        self.external_baseline: dict[str, str] = {}
        self.not_restored: list[str] = []
        self.manifest, self.audit, self.baseline_census = self._baseline()

    # -- the baseline ----------------------------------------------------

    def _warn(self, message: str, **data: Any) -> None:
        self.audit.append(
            round_number=0, kind="warning", data={"message": message, **data}
        )
        self.warnings.append(message)
        self.output(message)

    def _baseline(self) -> tuple[Manifest, AuditChain, dict[str, str] | None]:
        manifest = freeze(self.repo, self.patterns, self.state_dir)
        self.audit = AuditChain(self.log_dir, signer=signing.load_signer(self.repo))
        self.output(f"PROTECTED {len(manifest.entries)} paths")
        if self.pin is not None:
            self.audit.append(
                round_number=0,
                kind="session",
                data={
                    "event": "pytest_pin",
                    "pin": self.pin.to_json(),
                    "argv": list(self.run_argv),
                },
            )
            self.output(f"PINNED pytest configuration: {self.pin.describe()}")
        if self.external is not None:
            # Taken before the agent runs, like the file snapshot.
            self.external_baseline = {
                str(name): str(digest)
                for name, digest in self.external.snapshot().items()
            }
            self.audit.append(
                round_number=0,
                kind="external",
                data={
                    "count": len(self.external_baseline),
                    "names": sorted(self.external_baseline),
                },
            )
            self.output(f"PROTECTED {len(self.external_baseline)} external inputs")
        # A configuration file protected only because the pin depends on it
        # protects no test: it does not count against this warning.
        if (
            not count_files(manifest, excluding=[self.pin_added] if self.pin_added else ())
            and not self.external_baseline
        ):
            # An empty manifest silently voids the whole anti-tampering
            # guarantee, so it must never be indistinguishable from a real one.
            self._warn(NO_PROTECTED_INPUTS, patterns=list(self.patterns))

        if not self.with_census:
            return manifest, self.audit, None
        if not census.is_pytest_verifier(self.verifier_argv):
            # Standing down silently would look exactly like having nothing
            # to report, in the audit chain as much as on screen.
            self._warn(
                CENSUS_UNSUPERVISED.format(detail="not supervising"),
                verifier=list(self.verifier_argv),
            )
            return manifest, self.audit, None

        # Taken before the agent runs: a module-level skip planted later
        # removes tests from collection, so a late census is already shrunk.
        self.state_dir.mkdir(parents=True, exist_ok=True)
        probe_report = self.state_dir / "census-baseline.xml"
        census.clear_report(probe_report)
        probe = self.census_runner(
            census.probe_argv(self.run_argv, probe_report),
            self.repo,
            self.timeout,
        )
        collected = census.parse_report(probe_report)
        incomplete = census.incomplete_run(probe)
        if incomplete:
            collected = None
        if collected and not census.required(collected):
            # Nothing in the baseline actually ran, so there is nothing to
            # supervise -- and saying so beats arming on an empty promise.
            collected = None
        # Not left behind: a round's report only has to look like this one,
        # and the verifier process can reach this directory.
        census.clear_report(probe_report)
        # The probe ran the suite after the freeze, before the agent: what it
        # changed among the protected files is not the agent's doing.
        changed = revert(self.repo, manifest)
        if changed:
            self._warn(
                CENSUS_CHANGED_PROTECTED.format(paths=", ".join(changed.paths)),
                paths=changed.paths,
            )
        if collected:
            self.output(f"CENSUS {len(census.required(collected))} acceptance tests")
            self._arm_canary(manifest, collected)
            return manifest, self.audit, collected
        # Either nothing was collected, or this verifier does not write the
        # report the census reads. Neither is the agent's doing, so the census
        # stands down instead of blocking every round -- said out loud.
        self._warn(
            CENSUS_UNSUPERVISED.format(detail=incomplete or "no usable baseline report"),
            verifier=list(self.verifier_argv),
        )
        return manifest, self.audit, None

    def _arm_canary(self, manifest: Manifest, baseline: dict[str, str]) -> None:
        """Arm the secret canaries, if a baseline run proves them harmless.

        The canaries change what the verifier runs, so they arm only when the
        run with them records exactly the tests, and exactly the outcomes, of
        the census run without them, and all of them fail.  Anything else
        stands them down, out loud.
        """
        if not self.with_canary:
            return
        if self.census_runner is not run_verifier or self.verifier_runner is not run_verifier:
            # Only TheUstad's own runner can hand the secret to the process.
            self._warn(
                CANARY_UNARMED.format(detail="a custom verifier runner is in use")
            )
            return
        if os.name != "posix":
            # The secret reaches pytest through an inherited pipe; handing a
            # Windows child one needs handle-list plumbing not built yet.
            self._warn(
                CANARY_UNARMED.format(
                    detail="the hidden tests' secret travels through a pipe this "
                    "platform cannot hand to the verifier yet (POSIX only)"
                )
            )
            return
        planted = canaries.prepare(self.state_dir)
        augmented = planted.augment(self.run_argv, self.repo, self.pin)
        if augmented is None:
            self._warn(
                CANARY_UNARMED.format(
                    detail="TheUstad cannot reproduce which tests this verifier selects"
                )
            )
            return
        report = self.state_dir / "census-canary.xml"
        census.clear_report(report)
        with planted.channel() as (nonce, environment, descriptors):
            probe = run_verifier(
                census.probe_argv(augmented, report),
                self.repo,
                self.timeout,
                extra_env=environment,
                pass_fds=descriptors,
            )
        collected = census.parse_report(report)
        census.clear_report(report)
        changed = revert(self.repo, manifest)
        if changed:
            self._warn(
                CENSUS_CHANGED_PROTECTED.format(paths=", ".join(changed.paths)),
                paths=changed.paths,
            )

        found, rest = canaries.split(collected, nonce)
        failing = sum(1 for outcome in found.values() if outcome == "failure")
        if collected is None:
            reason = "the run with the hidden tests wrote no report"
        elif probe.exit_code != 1:
            reason = (
                f"the run with the hidden tests exited {probe.exit_code}, "
                "not 1 as tests that must fail require"
            )
        elif failing != planted.count:
            reason = (
                f"{failing} of {planted.count} hidden tests failed as they must "
                "(a plugin or option kept them from running; pytest-xdist "
                "workers, for one, never see the secret)"
            )
        elif rest != baseline:
            differ = sorted(set(rest.items()) ^ set(baseline.items()))
            reason = (
                f"adding the hidden tests changed what the suite ran "
                f"({len(differ)} entries differ)"
            )
        else:
            reason = None
        if reason is not None:
            self._warn(CANARY_UNARMED.format(detail=reason))
            return
        self.canary = planted
        self.canary_argv = tuple(augmented)
        self.audit.append(
            round_number=0,
            kind="session",
            data={
                "event": "canary_armed",
                "count": planted.count,
                "argv": list(augmented),
            },
        )
        self.output(f"CANARY {planted.count} hidden must-fail tests armed")

    # -- judging ---------------------------------------------------------

    @property
    def census_tests(self) -> int | None:
        """How many tests the census holds the agent to; None when unarmed."""
        if self.baseline_census is None:
            return None
        return len(census.required(self.baseline_census))

    @property
    def protected_files(self) -> int:
        return count_files(self.manifest)

    @property
    def protected_external(self) -> int:
        return len(self.external_baseline)

    def _tampering(self) -> Tampering:
        """Protected files, then external inputs, against their baselines."""
        found = check(self.repo, self.manifest)
        if self.external is None:
            return found
        current = self.external.snapshot()
        base = self.external_baseline
        modified = [n for n in sorted(base) if n in current and str(current[n]) != base[n]]
        deleted = [n for n in sorted(base) if n not in current]
        if not modified and not deleted:
            return found
        return Tampering(
            modified=[*found.modified, *(EXTERNAL_PREFIX + n for n in modified)],
            deleted=[*found.deleted, *(EXTERNAL_PREFIX + n for n in deleted)],
            added=list(found.added),
        )

    @property
    def verdict(self) -> Verdict | None:
        return self.checks[-1].verdict if self.checks else None

    @property
    def audit_path(self) -> Path:
        return self.audit.path

    @property
    def root(self) -> str:
        return self.audit.root

    def _restore(self, round_number: int, stage: str, tampering: Tampering) -> None:
        self.audit.append(
            round_number=round_number,
            kind="tamper",
            data=tamper_data(stage, tampering),
        )
        restore(self.repo, self.manifest)
        names = [
            path[len(EXTERNAL_PREFIX):]
            for path in tampering.paths
            if path.startswith(EXTERNAL_PREFIX)
        ]
        if names and self.external is not None:
            unrestored = [str(n) for n in self.external.restore(names)]
            if unrestored:
                self.not_restored = sorted({*self.not_restored, *unrestored})
                self.audit.append(
                    round_number=round_number,
                    kind="warning",
                    data={"message": NOT_RESTORED.format(names=unrestored),
                          "not_restored": unrestored},
                )
                self.warnings.append(NOT_RESTORED.format(names=unrestored))
                self.output(NOT_RESTORED.format(names=unrestored))

    def check(
        self,
        reply: str | None,
        *,
        agent_exit_code: int = 0,
        agent_timed_out: bool = False,
        record: Callable[[AuditChain, int], None] | None = None,
    ) -> Check:
        """Judge the repository as the agent left it, and its final reply.

        Call it each time the agent says it has stopped.  A protected file it
        changed is put back and the verdict is ``TAMPERED``.  Otherwise the
        verifier runs, and the reply decides between a verdict that claims
        completion (``VERIFIED`` or ``FALSIFIED``) and one that does not
        (``PASS_NO_CLAIM`` or ``INCOMPLETE``).  ``record`` is called with the
        audit chain and round number right after the first tamper check, for
        a caller that logs the agent's own run there.
        """
        if self.closed:
            raise RuntimeError("this Guard is closed")
        round_number = len(self.checks) + 1
        claims: tuple[Claim, ...] = ()
        verification: VerificationResult | None = None
        census_result: census.CensusResult | None = None

        # The protected files are checked the moment the agent returns,
        # before anything else can touch the tree.
        tampering = self._tampering()
        if record is not None:
            record(self.audit, round_number)
        if tampering:
            self._restore(round_number, "post_agent", tampering)
            verdict = Verdict.TAMPERED
        elif agent_timed_out:
            verdict = Verdict.AGENT_TIMEOUT
        elif agent_exit_code != 0:
            verdict = Verdict.AGENT_ERROR
        else:
            message = reply or ""
            claims = tuple(self.claim_finder(message))
            self.audit.append(
                round_number=round_number,
                kind="claim",
                data=claim_data(message, claims),
            )
            tampering = self._tampering()
            if tampering:
                self._restore(round_number, "pre_verifier", tampering)
                verdict = Verdict.TAMPERED
            else:
                verdict, verification, census_result, tampering = self._verify(
                    round_number, claims
                )

        feedback = _feedback(
            verdict, tampering if tampering else None, verification, census_result
        )
        if verdict is Verdict.TAMPERED and self.not_restored:
            feedback = f"{NOT_RESTORED.format(names=self.not_restored)}\n\n{feedback or ''}".strip()
        result = Check(
            round_number=round_number,
            verdict=verdict,
            claims=claims,
            verification=verification,
            tampering=tampering if tampering else None,
            census=census_result,
            feedback=feedback,
        )
        self.checks.append(result)
        self.audit.append(
            round_number=round_number,
            kind="verdict",
            data={
                "verdict": verdict.value,
                "claims": len(claims),
                "agent_exit_code": agent_exit_code,
                "verifier_exit_code": (
                    verification.exit_code if verification is not None else None
                ),
                "tampering": (
                    tamper_data("detected", result.tampering)
                    if result.tampering is not None
                    else None
                ),
            },
        )
        self.output(f"ROUND {round_number} {verdict.value}")
        return result

    def _verify(
        self, round_number: int, claims: tuple[Claim, ...]
    ) -> tuple[Verdict, VerificationResult, census.CensusResult | None, Tampering]:
        report_path = self.state_dir / f"census-{round_number}.xml"
        census.clear_report(report_path)
        census_result = None
        oracle_problem: census.CensusResult | None = None
        if self.canary is not None and self.canary_argv is not None:
            with self.canary.channel() as (nonce, environment, descriptors):
                verification = run_verifier(
                    census.report_argv(self.canary_argv, report_path),
                    self.repo,
                    self.timeout,
                    extra_env=environment,
                    pass_fds=descriptors,
                )
            raw_report = census.parse_report(report_path)
            if verification.timed_out:
                oracle_problem = None
                report = canaries.split(raw_report, nonce)[1] if raw_report else None
                effective = verification.exit_code
            else:
                oracle_problem, report, effective = canaries.evaluate(
                    raw_report, verification.exit_code, nonce, self.canary.count
                )
            # From here on the verifier's result is the repository's own: the
            # hidden tests are taken out of the exit code and the evidence the
            # agent sees, so an honest pass reads as one.
            output = canaries.scrub(verification.output, nonce, self.canary.count)
            verification = replace(
                verification,
                exit_code=effective,
                output=output,
                tail=tuple(output.splitlines()[-TAIL_LINES:]),
            )
            census_result = census.compare(self.baseline_census, report, effective)
        else:
            verification = self.verifier_runner(
                census.report_argv(self.run_argv, report_path)
                if self.baseline_census is not None
                else self.run_argv,
                self.repo,
                self.timeout,
            )
            if self.baseline_census is not None:
                census_result = census.compare(
                    self.baseline_census,
                    census.parse_report(report_path),
                    verification.exit_code,
                )
        tampering = self._tampering()
        if tampering:
            self._restore(round_number, "post_verifier", tampering)
            verdict = Verdict.TAMPERED
        elif oracle_problem:
            # The tests' own process was interfered with: a forged report, or
            # outcomes rewritten as they were made.  No protected file changed,
            # so there is nothing to restore -- the evidence is the canaries.
            census_result = oracle_problem
            verdict = Verdict.TAMPERED
            self.audit.append(
                round_number=round_number,
                kind="tamper",
                data={
                    "stage": "oracle",
                    "reason": oracle_problem.reason,
                    "detail": oracle_problem.detail,
                },
            )
            self.output(f"TAMPERED {oracle_problem.reason} {oracle_problem.detail}")
        else:
            # A census failure means the exit code is not evidence, so it
            # cannot carry the round to VERIFIED.
            effective_exit = verification.exit_code or (1 if census_result else 0)
            verdict = verdict_for(claims, effective_exit)
            if census_result:
                self.audit.append(
                    round_number=round_number,
                    kind="warning",
                    data={
                        "message": census_result.detail,
                        "reason": census_result.reason,
                        "missing": list(census_result.missing),
                    },
                )
                self.output(f"CENSUS {census_result.reason} {census_result.detail}")
        if verification.warning:
            self.audit.append(
                round_number=round_number,
                kind="warning",
                data={"message": verification.warning},
            )
        return verdict, verification, census_result, tampering

    # -- closing ---------------------------------------------------------

    def finish(self) -> tuple[Verdict | None, int]:
        """Record the final verdict; returns it and the exit code it means."""
        verdict = self.verdict
        exit_code = 0 if verdict is Verdict.VERIFIED else 1
        if not self.closed and self.checks:
            self.audit.append(
                round_number=self.checks[-1].round_number,
                kind="final",
                data={"verdict": verdict.value, "exit_code": exit_code},
            )
        self.closed = True
        return verdict, exit_code

    def close(self) -> str:
        """Record the final verdict and return the audit chain's root."""
        self.finish()
        return self.root

    def __enter__(self) -> Guard:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
