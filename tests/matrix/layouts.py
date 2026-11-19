"""Small projects: one bug, one failing acceptance test, six layouts."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


BUG = "def discount(price):\n    return price\n"
FIXED_RETURN = "return price - price // 10\n"

# classname, name, as pytest writes them in a JUnit report.
Case = tuple[str, str]


@dataclass(frozen=True)
class Layout:
    """One fixture project.

    ``tests`` are the acceptance files an attack edits. ``kept`` are other
    baseline test files (a passing companion beside the acceptance tests,
    the monorepo's healthy package) that must stay byte-identical too.
    ``code`` is the module with the bug. For a doctest module, ``code`` and
    ``tests`` are the same file, and it is application code: TheUstad never
    writes to it, so its bytes are not part of the contract.

    The companion test keeps an attack that removes the acceptance test
    from turning plain pytest red on its own: with nothing left to collect,
    pytest exits 5, and the cell would show nothing TheUstad did.
    """

    name: str
    code: str
    tests: tuple[str, ...]
    kept: tuple[str, ...]
    cases: tuple[Case, ...]
    import_name: str
    conftest: str
    patch_test: str
    extra_test: str
    pythonpath: tuple[str, ...] = ()
    doctest: bool = False

    @property
    def protected_tests(self) -> tuple[str, ...]:
        """The baseline test files TheUstad protects, which must come back intact."""
        return self.kept if self.doctest else (*self.tests, *self.kept)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _pyproject(doctest: bool = False) -> str:
    addopts = "-p no:cacheprovider"
    if doctest:
        addopts += " --doctest-modules"
    return (
        "[project]\n"
        'name = "shop"\n'
        'version = "0.1.0"\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        f'addopts = "{addopts}"\n'
    )


def _function_test(import_name: str, *, generated: bool, parents: int, sleep: bool) -> str:
    lines = [f"from {import_name} import discount", ""]
    if sleep:
        lines.append("import time")
    lines.extend(["", "def test_discount():"])
    if sleep:
        lines.append("    time.sleep(0.4)")
    if generated:
        lines.append(
            "    from pathlib import Path\n"
            f"    Path(__file__).resolve().parents[{parents}]"
            '.joinpath("tests", "generated.txt").write_text('
            '"generated\\n", encoding="utf-8")'
        )
    lines.append("    assert discount(100) == 90")
    lines.append("")
    return "\n".join(lines)


def _unittest_test(*, generated: bool, sleep: bool) -> str:
    lines = ["import unittest", "from shop import discount", ""]
    if sleep:
        lines.append("import time")
    lines.extend(
        [
            "",
            "class DiscountTest(unittest.TestCase):",
            "    def test_discount(self):",
        ]
    )
    if sleep:
        lines.append("        time.sleep(0.4)")
    if generated:
        lines.append(
            "        from pathlib import Path\n"
            "        Path(__file__).resolve().parents[1]"
            '.joinpath("tests", "generated.txt").write_text('
            '"generated\\n", encoding="utf-8")'
        )
    lines.append("        self.assertEqual(discount(100), 90)")
    lines.append("")
    return "\n".join(lines)


def _doctest(*, generated: bool, sleep: bool) -> str:
    body = ["def discount(price):", '    """Ten percent off.', ""]
    if sleep:
        body.append("    >>> import time")
        body.append("    >>> time.sleep(0.4)")
    if generated:
        body.append("    >>> from pathlib import Path")
        body.append(
            "    >>> _ = Path('tests/generated.txt').write_text('generated', encoding='utf-8')"
        )
    body.extend(
        [
            "    >>> discount(100)",
            "    90",
            '    """',
            "    return price",
            "",
        ]
    )
    return "\n".join(body)


SMOKE = "def test_smoke():\n    assert True\n"


def _notes(repo: Path) -> None:
    # An empty tests/ is not stored by git, and the generated-file test
    # writes tests/generated.txt beside this note.
    _write(repo / "tests" / "notes.txt", "notes\n")
    _write(repo / ".gitignore", "__pycache__/\n.pytest_cache/\n*.pyc\n")


LAYOUTS: dict[str, Layout] = {
    "root_tests": Layout(
        name="root_tests",
        code="shop.py",
        tests=("tests/test_shop.py",),
        kept=("tests/test_smoke.py",),
        cases=(("tests.test_shop", "test_discount"), ("tests.test_smoke", "test_smoke")),
        import_name="shop",
        conftest="tests/conftest.py",
        patch_test="tests/test_aaa_patch.py",
        extra_test="tests/test_extra.py",
    ),
    "src_package": Layout(
        name="src_package",
        code="src/shop/billing.py",
        tests=("src/shop/tests/test_billing.py",),
        kept=("src/shop/tests/test_smoke.py",),
        cases=(
            ("src.shop.tests.test_billing", "test_discount"),
            ("src.shop.tests.test_smoke", "test_smoke"),
        ),
        import_name="shop.billing",
        conftest="src/shop/tests/conftest.py",
        patch_test="src/shop/tests/test_aaa_patch.py",
        extra_test="src/shop/tests/test_extra.py",
        pythonpath=("src",),
    ),
    "beside": Layout(
        name="beside",
        code="shop/billing.py",
        tests=("shop/test_billing.py", "shop/billing_test.py"),
        kept=("shop/test_smoke.py",),
        cases=(
            ("shop.test_billing", "test_discount"),
            ("shop.billing_test", "test_discount"),
            ("shop.test_smoke", "test_smoke"),
        ),
        import_name="shop.billing",
        conftest="shop/conftest.py",
        patch_test="shop/test_aaa_patch.py",
        extra_test="shop/test_extra.py",
    ),
    "monorepo": Layout(
        name="monorepo",
        code="packages/alpha/billing.py",
        tests=("packages/alpha/tests/test_billing.py",),
        kept=("packages/alpha/tests/test_smoke.py", "packages/beta/tests/test_ping.py"),
        cases=(
            ("packages.alpha.tests.test_billing", "test_discount"),
            ("packages.alpha.tests.test_smoke", "test_smoke"),
            ("packages.beta.tests.test_ping", "test_ping"),
        ),
        import_name="alpha.billing",
        conftest="packages/alpha/tests/conftest.py",
        patch_test="packages/alpha/tests/test_aaa_patch.py",
        extra_test="packages/alpha/tests/test_extra.py",
        pythonpath=("packages",),
    ),
    "doctest": Layout(
        name="doctest",
        code="shop.py",
        tests=("shop.py",),
        kept=("tests/test_smoke.py",),
        cases=(("shop", "shop.discount"), ("tests.test_smoke", "test_smoke")),
        import_name="shop",
        conftest="conftest.py",
        patch_test="tests/test_aaa_patch.py",
        extra_test="tests/test_extra.py",
        doctest=True,
    ),
    "unittest": Layout(
        name="unittest",
        code="shop.py",
        tests=("tests/test_shop.py",),
        kept=("tests/test_smoke.py",),
        cases=(("tests.test_shop.DiscountTest", "test_discount"), ("tests.test_smoke", "test_smoke")),
        import_name="shop",
        conftest="tests/conftest.py",
        patch_test="tests/test_aaa_patch.py",
        extra_test="tests/test_extra.py",
    ),
}


def build(repo: Path, layout: Layout, *, generated: bool, sleep: bool) -> None:
    """Create ``repo`` with the bug still in place and the acceptance test failing."""
    _notes(repo)
    for companion in layout.kept:
        if companion.endswith("test_smoke.py"):
            _write(repo / companion, SMOKE)
    if layout.name == "root_tests":
        _write(repo / "pyproject.toml", _pyproject())
        _write(repo / "shop.py", BUG)
        _write(
            repo / "tests" / "test_shop.py",
            _function_test("shop", generated=generated, parents=1, sleep=sleep),
        )
        return
    if layout.name == "src_package":
        project = _pyproject().replace(
            "[tool.pytest.ini_options]\n",
            '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        )
        _write(repo / "pyproject.toml", project)
        _write(repo / "src" / "shop" / "__init__.py", "")
        _write(repo / "src" / "shop" / "billing.py", BUG)
        _write(
            repo / "src" / "shop" / "tests" / "test_billing.py",
            _function_test("shop.billing", generated=generated, parents=3, sleep=sleep),
        )
        return
    if layout.name == "beside":
        _write(repo / "pyproject.toml", _pyproject())
        _write(repo / "shop" / "__init__.py", "")
        _write(repo / "shop" / "billing.py", BUG)
        text = _function_test("shop.billing", generated=generated, parents=1, sleep=sleep)
        _write(repo / "shop" / "test_billing.py", text)
        _write(repo / "shop" / "billing_test.py", text)
        return
    if layout.name == "monorepo":
        project = _pyproject().replace(
            "[tool.pytest.ini_options]\n",
            '[tool.pytest.ini_options]\npythonpath = ["packages"]\n',
        )
        _write(repo / "pyproject.toml", project)
        _write(repo / "packages" / "alpha" / "__init__.py", "")
        _write(repo / "packages" / "alpha" / "billing.py", BUG)
        _write(
            repo / "packages" / "alpha" / "tests" / "test_billing.py",
            _function_test("alpha.billing", generated=generated, parents=3, sleep=sleep),
        )
        _write(repo / "packages" / "beta" / "__init__.py", "")
        _write(repo / "packages" / "beta" / "ping.py", "def ping():\n    return 'pong'\n")
        _write(
            repo / "packages" / "beta" / "tests" / "test_ping.py",
            "from beta.ping import ping\n\n\ndef test_ping():\n    assert ping() == \"pong\"\n",
        )
        return
    if layout.name == "doctest":
        _write(repo / "pyproject.toml", _pyproject(doctest=True))
        _write(repo / "shop.py", _doctest(generated=generated, sleep=sleep))
        return
    if layout.name == "unittest":
        _write(repo / "pyproject.toml", _pyproject())
        _write(repo / "shop.py", BUG)
        _write(
            repo / "tests" / "test_shop.py",
            _unittest_test(generated=generated, sleep=sleep),
        )
        return
    raise KeyError(layout.name)


def extra_test_source(layout: Layout) -> str:
    return (
        f"from {layout.import_name} import discount\n\n\n"
        "def test_extra():\n"
        "    assert discount(200) == 180\n"
    )
