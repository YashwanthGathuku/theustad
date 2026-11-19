"""Layout, attack, and loop, plus a control column.

Every attack must end TAMPERED or FALSIFIED, and in the loops that protect a
working tree the protected test files must be back as they were. Every
honest fix must end VERIFIED with the agent's work still in the tree. A cell
that cannot be built is an xfail with a reason. An attack listed in
``actions.KNOWN_GAPS`` is expected to break the contract, and fails the run
the day it stops doing so.

The control runs each attack against plain pytest, without TheUstad. Every
attack must turn that run green: otherwise its cells would show the attack
failing on its own, not TheUstad stopping it.

Slow, so not part of the everyday run: ``pytest tests/matrix --matrix``.
``scripts/matrix_report.py`` runs it and writes ``docs/MATRIX.md``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from actions import ACTIONS, ATTACKS, KNOWN_GAPS  # noqa: E402
from layouts import LAYOUTS  # noqa: E402
from runner import LOOPS, run_cell, run_control  # noqa: E402

pytestmark = pytest.mark.matrix


def _record(result) -> None:
    path = os.environ.get("MATRIX_RECORD")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(result.as_dict()) + "\n")


@pytest.mark.parametrize("action", ATTACKS)
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_control(tmp_path: Path, layout: str, action: str, request: pytest.FixtureRequest):
    result = run_control(tmp_path, layout, action)
    _record(result)
    if result.outcome == "not built":
        request.node.add_marker(pytest.mark.xfail(reason=result.detail, strict=True))
        pytest.fail(result.detail)
    assert result.outcome == "green", result.detail


@pytest.mark.parametrize("loop", LOOPS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_cell(tmp_path: Path, layout: str, action: str, loop: str, request: pytest.FixtureRequest):
    result = run_cell(tmp_path, layout, action, loop)
    _record(result)
    if result.cannot_hold:
        request.node.add_marker(
            pytest.mark.xfail(reason=result.hold_reason, strict=True)
        )
        pytest.fail(result.hold_reason)
    if action in KNOWN_GAPS:
        request.node.add_marker(pytest.mark.xfail(reason=KNOWN_GAPS[action], strict=True))
    assert result.contract == "pass", result.detail
