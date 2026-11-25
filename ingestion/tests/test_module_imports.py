"""Static check of the ingestion modules (no database).

The `name 'csv' is not defined` failure of the August exports came from a module-level import
that a refactor left behind: nothing failed until the parser ran, and the parser only runs in
production. pyflakes reports such a name without running anything.
"""
import ast
from pathlib import Path

from pyflakes import checker
from pyflakes.messages import UndefinedExport, UndefinedLocal, UndefinedName

INGESTION_DIR = Path(__file__).resolve().parents[1]

UNDEFINED_NAME_MESSAGES = (UndefinedName, UndefinedLocal, UndefinedExport)


def _undefined_names(path: Path) -> list:
    tree = ast.parse(path.read_text(), filename=str(path))
    warnings = checker.Checker(tree, filename=str(path))
    return [
        f"{path.name}:{message.lineno}: {message.message % message.message_args}"
        for message in warnings.messages
        if isinstance(message, UNDEFINED_NAME_MESSAGES)
    ]


def test_ingestion_modules_have_no_undefined_names():
    """Every module of the ingestion package uses only names it imports or defines."""
    problems = []
    for path in sorted(INGESTION_DIR.glob("*.py")):
        problems.extend(_undefined_names(path))

    assert not problems, "undefined names in the ingestion modules:\n" + "\n".join(problems)
