import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_readme_uses_canonical_release_links_and_commands():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    required = (
        "# TheUstad",
        'Codex says "done." TheUstad checks whether that is true.',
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
        "private beta",
        "<WAITLIST_URL>",
        "theustad-verify",
    )
    for value in required:
        assert value in text


def test_current_docs_use_only_theustad_commands():
    for relative in ("README.md", "docs/PLUGIN_GUIDE.md", "docs/demo/README.md"):
        text = (ROOT / relative).read_text(encoding="utf-8")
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
    # Closed beta: no public Actions badge.
    assert "badge.svg" not in readme


def test_docs_give_no_public_install_path():
    public = (
        "git clone https://github.com/YashwanthGathuku/theustad",
        "git+https://github.com/YashwanthGathuku/theustad",
        "grok plugin install YashwanthGathuku/theustad",
        "marketplace add YashwanthGathuku/theustad",
        "MIT License",
        "uses: YashwanthGathuku/theustad@",
    )
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
        text = path.read_text(encoding="utf-8")
        for value in public:
            assert value not in text, (path.name, value)
