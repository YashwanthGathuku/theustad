"""F12: one version, said the same way everywhere a release names it."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from theustadlib import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_the_package_and_the_project_agree():
    declared = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M)
    assert declared and declared.group(1) == __version__


def test_the_cli_reports_it():
    shown = subprocess.run(
        [sys.executable, str(ROOT / "theustad.py"), "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert shown.returncode == 0
    assert shown.stdout.strip() == f"theustad {__version__}"


def test_the_changelog_has_an_entry_for_it():
    assert f"## {__version__}" in (ROOT / "CHANGELOG.md").read_text()


def test_the_security_policy_covers_it():
    policy = (ROOT / "SECURITY.md").read_text()
    major_minor = ".".join(__version__.split(".")[:2])
    assert f"| {major_minor}.x | yes |" in policy
    assert "Report a vulnerability" in policy
