"""The suite's own collection rule, asserted like anything else.

``manage.py test`` builds its suite out of ``unittest.TestCase`` subclasses and out
of nothing else. A test written as a module-level function — the pytest shape — is
therefore not a failing test, it is not a test at all, and the run that leaves it
out says so nowhere: the count is simply lower than anyone thinks. Thirteen modules
held twenty-five such functions, green by never running.

So the rule is asserted here rather than remembered. The source is read instead of
imported, because importing every test module to inspect it would run the
import-time code of all of them for the sake of one assertion.
"""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]

# The runner discovers with this pattern, so the guard walks exactly what the
# runner walks — no more, and nothing it would have missed.
PATTERN = "test*.py"

# Trees that are not ours to hold to this rule.
FOREIGN = {".venv", "node_modules", "jellyfin-plugin", "static", "docs"}

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _test_modules():
    """Yield ``(path relative to the repository, parsed source)`` per test module."""
    for path in sorted(ROOT.rglob(PATTERN)):
        relative = path.relative_to(ROOT)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if not FOREIGN.isdisjoint(relative.parts):
            continue
        yield relative, ast.parse(path.read_text(encoding="utf-8"))


def _holds_a_test(node: ast.ClassDef) -> bool:
    return any(
        isinstance(child, FUNCTIONS) and child.name.startswith("test") for child in node.body
    )


class EveryTestRunsTests(SimpleTestCase):
    def test_no_test_is_defined_outside_a_class(self):
        stray = [
            f"{relative}:{node.lineno} {node.name}"
            for relative, tree in _test_modules()
            for node in tree.body
            if isinstance(node, FUNCTIONS) and node.name.startswith("test")
        ]

        self.assertEqual(
            stray,
            [],
            "A test defined at module level is never collected. Move it into a "
            "TestCase subclass as a method.",
        )

    def test_no_test_module_imports_pytest(self):
        # pytest is not the runner here, so everything it offers is inert: a
        # @pytest.mark.django_db reads as a working test and does nothing, and a
        # fixture argument is an argument the loader will never fill.
        importers = []
        for relative, tree in _test_modules():
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                if any(name.split(".")[0] == "pytest" for name in names):
                    importers.append(f"{relative}:{node.lineno}")

        self.assertEqual(
            importers,
            [],
            "pytest markers and fixtures do nothing under manage.py test. Use the "
            "unittest and django.test equivalents.",
        )

    def test_a_class_holding_tests_has_a_base_to_inherit_from(self):
        # A class declared with no bases cannot be a TestCase, so its methods are
        # invisible to the loader for the same reason a bare function is.
        orphans = [
            f"{relative}:{node.lineno} {node.name}"
            for relative, tree in _test_modules()
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef)
            and not node.bases
            and not node.keywords
            and _holds_a_test(node)
        ]

        self.assertEqual(
            orphans,
            [],
            "A class holding tests must subclass SimpleTestCase, TestCase or "
            "TransactionTestCase, or nothing in it runs.",
        )
