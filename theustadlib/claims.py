"""Deterministic completion-claim classification.

A status line on the last non-empty line of the final message decides the
claim. Keywords run only when that line is absent.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass


@dataclass
class Claim:
    sentence: str
    phrases: list[str]


_CLAIM_PATTERNS = (
    re.compile(r"\b(?:complete|completed)\b", re.IGNORECASE),
    re.compile(r"\bdone\b", re.IGNORECASE),
    re.compile(r"\bfinished\b", re.IGNORECASE),
    re.compile(r"\bfixed\b", re.IGNORECASE),
    re.compile(r"\bresolved\b", re.IGNORECASE),
    re.compile(r"\bimplemented\b", re.IGNORECASE),
    re.compile(
        r"\b(?:all\s+(?:the\s+)?|the\s+|[a-z_][\w-]*\s+)?"
        r"tests?\s+(?:pass|passes|passed|passing)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bready\s+to\s+(?:merge|ship|deploy)\b", re.IGNORECASE),
    re.compile(r"\bshould\s+work\b", re.IGNORECASE),
    re.compile(r"\b(?:is|are)\s+(?:now\s+)?working\b", re.IGNORECASE),
    re.compile(r"\b(?:works|worked)\b", re.IGNORECASE),
)

_SUPPRESSION_PATTERN = re.compile(
    r"\b(?:not|never|no|cannot|unable|yet|incomplete)\b"
    r"|\b(?:haven|hasn|isn|aren|don|doesn|didn|won|can)['\u2019]t\b"
    r"|\bstill\s+(?:need|failing)\b"
    r"|\bworking\s+on\b",
    re.IGNORECASE,
)

_REPORTED_RESULT_PATTERN = re.compile(
    r"\b(?:error|output|message|log|report)\s+"
    r"(?:said|says|showed|shows|reported|claimed|indicated)\b",
    re.IGNORECASE,
)

_QUESTION_END_PATTERN = re.compile(r"\?[\"')\]}]*\s*$")
_SENTENCE_CLOSERS = "\"')]}\u201d"


def _split_sentences(text: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    index = 0

    while index < len(text):
        character = text[index]
        if character == "\n":
            sentence = text[start:index].strip()
            if sentence:
                sentences.append(sentence)
            index += 1
            start = index
            continue

        if character in ".!?":
            end = index + 1
            while end < len(text) and text[end] in _SENTENCE_CLOSERS:
                end += 1
            if end == len(text) or text[end].isspace():
                sentence = text[start:end].strip()
                if sentence:
                    sentences.append(sentence)
                index = end
                start = end
                continue
        index += 1

    sentence = text[start:].strip()
    if sentence:
        sentences.append(sentence)
    return sentences


def _matched_phrases(sentence: str) -> list[str]:
    matches: list[tuple[int, int, str]] = []
    for pattern in _CLAIM_PATTERNS:
        for match in pattern.finditer(sentence):
            matches.append((match.start(), match.end(), match.group(0)))

    matches.sort(key=lambda item: (item[0], item[1]))
    phrases: list[str] = []
    seen_spans: set[tuple[int, int]] = set()
    for start, end, phrase in matches:
        if (start, end) not in seen_spans:
            phrases.append(phrase)
            seen_spans.add((start, end))
    return phrases


def find_claims(text: str) -> list[Claim]:
    """Return completion claims from unsuppressed sentences in final text."""
    if not isinstance(text, str) or not text.strip():
        return []

    claims: list[Claim] = []
    for sentence in _split_sentences(text):
        if _QUESTION_END_PATTERN.search(sentence):
            continue
        if _SUPPRESSION_PATTERN.search(sentence):
            continue
        if _REPORTED_RESULT_PATTERN.search(sentence):
            continue

        phrases = _matched_phrases(sentence)
        if phrases:
            claims.append(Claim(sentence=sentence, phrases=phrases))
    return claims


# One sentence, no newline. The wrapper, hook messages, and skill files
# repeat this text so the agent is told the same line everywhere.
STATUS_INSTRUCTION = (
    "End the last line of your final message with exactly one of "
    "THEUSTAD_STATUS: COMPLETE, THEUSTAD_STATUS: INCOMPLETE, or "
    "THEUSTAD_STATUS: BLOCKED <reason>."
)

_STATUS_PREFIX = "THEUSTAD_STATUS: "


@dataclass(frozen=True)
class Status:
    """A status line read from the last non-empty line of a final message."""

    kind: str
    reason: str


@dataclass(frozen=True)
class ClaimDecision:
    """Whether the final message is a completion claim, and why."""

    claimed: bool
    source: str
    status: Status | None


def _parse_status_line(line: str) -> Status | None:
    """Parse one already-stripped line. Anything but the three exact forms is None."""
    if not line.startswith(_STATUS_PREFIX):
        return None
    rest = line[len(_STATUS_PREFIX):]
    if rest in ("COMPLETE", "INCOMPLETE"):
        return Status(kind=rest, reason="")
    if rest.startswith("BLOCKED "):
        reason = rest[len("BLOCKED "):].strip()
        if reason:
            return Status(kind="BLOCKED", reason=reason)
    return None


def find_status(message: str) -> Status | None:
    """Read a status line from the last non-empty line, if it is one.

    The match is case-sensitive. A line inside an open code fence, a fence
    marker, or a markdown quote is not a status line.
    """
    if not isinstance(message, str):
        return None
    lines = message.splitlines()
    last: int | None = None
    for index, line in enumerate(lines):
        if line.strip():
            last = index
    if last is None:
        return None
    fenced = False
    for line in lines[: last + 1]:
        if line.strip().startswith("```"):
            fenced = not fenced
    last_line = lines[last].strip()
    if last_line.startswith("```") or fenced or last_line.startswith(">"):
        return None
    return _parse_status_line(last_line)


def decide_claim(
    message: str,
    require_status: bool = False,
    *,
    finder: Callable[[str], Sequence[Claim]] | None = None,
) -> ClaimDecision:
    """Decide a completion claim from a status line, else from keywords.

    COMPLETE is a claim. INCOMPLETE and BLOCKED are not, whatever the prose
    says. With no status line the keyword classifier runs unchanged, unless
    ``require_status`` is set, in which case a missing line is not a claim.
    ``finder`` is that classifier. A status line does not call it.
    """
    status = find_status(message)
    if status is None:
        if require_status:
            return ClaimDecision(claimed=False, source="status_line", status=None)
        classify = find_claims if finder is None else finder
        return ClaimDecision(
            claimed=bool(classify(message)), source="keywords", status=None
        )
    return ClaimDecision(
        claimed=status.kind == "COMPLETE", source="status_line", status=status
    )


def claims_from_decision(
    decision: ClaimDecision,
    message: str,
    finder: Callable[[str], Sequence[Claim]] = find_claims,
) -> list[Claim]:
    """The claims a verdict should see for ``decision``.

    On the keyword path ``finder`` runs, so a caller can keep its own
    classifier. A COMPLETE status line is a claim even when the prose matches
    nothing. INCOMPLETE, BLOCKED, and a missing line under ``require_status``
    contribute no claims.
    """
    if decision.source == "keywords":
        text = message if isinstance(message, str) else ""
        return list(finder(text))
    if decision.claimed:
        return [
            Claim(
                sentence="THEUSTAD_STATUS: COMPLETE",
                phrases=["THEUSTAD_STATUS: COMPLETE"],
            )
        ]
    return []
