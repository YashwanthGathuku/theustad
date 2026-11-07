import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_readme_uses_canonical_release_links_and_commands():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    required = (
        "# TheUstad",
        'Codex says "done." TheUstad checks whether that is true.',
        "https://github.com/YashwanthGathuku/theustad.git",
        "$theustad:doctor",
        "$theustad:run",
        "$theustad:audit",
        "python theustad.py --repo",
        "theustad@personal",
        "THEUSTAD_PYTHON",
        "Linux, macOS, or WSL 2",
        "PASS_NO_CLAIM",
        "custom verifier",
        "WSL-native",
        "[PolyForm Noncommercial License 1.0.0](LICENSE)",
        "theustad-verify",
    )
    for value in required:
        assert value in text


def test_current_docs_use_only_theustad_commands():
    for relative in ("README.md", "docs/PLUGIN_GUIDE.md", "docs/demo/README.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert "git clone https://github.com/YashwanthGathuku/theustad" in text or relative != "README.md"
        assert "theustad" in text.lower()


def test_docs_state_honesty_boundaries():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "does not make software 100% correct" in text
    assert "deterministic scripted adversarial rehearsal" in text
    assert "explicit custom verifier" in text
    assert "automatic framework detection" not in text


def test_ci_covers_supported_platforms_with_pinned_actions():
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    for runner in ("ubuntu-latest", "macos-latest", "windows-latest"):
        assert runner in workflow
    assert re.search(r"actions/checkout@[0-9a-f]{40}", workflow)
    assert re.search(r"actions/setup-python@[0-9a-f]{40}", workflow)
    assert "> /dev/null" not in workflow
    assert "actions/workflows/tests.yml/badge.svg" in readme


def test_public_docs_carry_no_beta_placeholders_or_old_licenses():
    """The release is public: no waitlist, no closed-beta wording, and no
    license other than the one in LICENSE."""
    retired = ("<WAITLIST_URL>", "private beta", "beta users", "MIT License", "LicenseRef-Proprietary")
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
        if path.name == "HARDENING_1_1.md":
            continue  # the findings record says what was there before
        text = path.read_text(encoding="utf-8")
        for value in retired:
            assert value not in text, (path.name, value)
