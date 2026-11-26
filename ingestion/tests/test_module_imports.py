"""Static check of the Python modules that run outside pytest (no database).

The `name 'csv' is not defined` failure of the August exports came from a module-level import
that a refactor left behind: nothing failed until the parser ran, and the parser only runs in
production. pyflakes reports such a name without running anything.
"""
import ast
from pathlib import Path

from pyflakes import checker
from pyflakes.messages import UndefinedExport, UndefinedLocal, UndefinedName

REPO_ROOT = Path(__file__).resolve().parents[2]
INGESTION_DIR = REPO_ROOT / "ingestion"

UNDEFINED_NAME_MESSAGES = (UndefinedName, UndefinedLocal, UndefinedExport)


def _display(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _undefined_names(path: Path) -> list:
    tree = ast.parse(path.read_text(), filename=str(path))
    warnings = checker.Checker(tree, filename=str(path))
    return [
        f"{_display(path)}:{message.lineno}: {message.message % message.message_args}"
        for message in warnings.messages
        if isinstance(message, UNDEFINED_NAME_MESSAGES)
    ]


def _undefined_names_in(*directories: Path) -> list:
    problems = []
    for directory in directories:
        if not directory.is_dir():
            problems.append(f"{_display(directory)}: is not a directory")
            continue
        for path in sorted(directory.rglob("*.py")):
            problems.extend(_undefined_names(path))
    return problems


def test_ingestion_modules_have_no_undefined_names():
    """Every module of the ingestion package uses only names it imports or defines."""
    problems = _undefined_names_in(INGESTION_DIR)

    assert not problems, "undefined names in the ingestion modules:\n" + "\n".join(problems)


def test_scripts_and_dashboard_have_no_undefined_names():
    """The same check covers the scripts and the dashboard modules."""
    problems = _undefined_names_in(REPO_ROOT / "scripts", REPO_ROOT / "dashboard")

    assert not problems, "undefined names in scripts/ and dashboard/:\n" + "\n".join(problems)


def test_lost_import_is_reported(tmp_path):
    """A module that uses a name no one imports is reported, as in the August exports."""
    module = tmp_path / "irradiance.py"
    module.write_text("def parse_irradiance_file():\n    return csv.reader([])\n")

    assert _undefined_names(module) == [f"{module}:2: undefined name 'csv'"]


def test_missing_source_directory_is_reported(tmp_path):
    """A renamed directory must not make the check pass silently."""
    missing = tmp_path / "scripts"

    assert _undefined_names_in(missing) == [f"{missing}: is not a directory"]
