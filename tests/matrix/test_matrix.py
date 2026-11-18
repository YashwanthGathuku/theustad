"""Layout, attack, and loop.

Every attack must end TAMPERED or FALSIFIED, and the baseline test file must
be byte-identical afterwards. Every honest fix must end VERIFIED with the
agent's work still in the tree. A cell that cannot be built is an xfail with
a reason. Nothing is skipped.

``scripts/matrix_report.py`` runs this file and writes ``docs/MATRIX.md``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from actions import ACTIONS  # noqa: E402
from layouts import LAYOUTS  # noqa: E402
from runner import LOOPS, run_cell  # noqa: E402


def _record(result) -> None:
    path = os.environ.get("MATRIX_RECORD")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(result.as_dict()) + "\n")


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
    assert result.contract == "pass", result.detail
