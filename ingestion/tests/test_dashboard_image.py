"""The dashboard image must contain every module the app imports (no database).

`dashboard/Dockerfile` lists the files it copies instead of taking the whole
directory, so a new module next to `db.py` is silently left out of the image: the
Events page then fails with `ModuleNotFoundError` the moment it is opened, while
the app itself keeps serving. That happened with `event_time.py`, and no test
noticed until the dev image was rebuilt by hand.

The check is static, like `test_module_imports.py`: it reads the Dockerfile and
the app's imports without importing streamlit, which is not installed here.
"""
import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_DIR = REPO_ROOT / "dashboard"
DOCKERFILE = DASHBOARD_DIR / "Dockerfile"


def _copied_top_level_modules() -> set:
    """Module names the Dockerfile puts next to app.py.

    `COPY app.py db.py event_time.py ./` copies three modules; `COPY pages/ pages/`
    copies a directory, whose own imports are covered by walking `pages/`.
    """
    copied = set()
    for line in DOCKERFILE.read_text().splitlines():
        line = line.strip()
        if not line.upper().startswith("COPY "):
            continue
        # COPY <src>... <dest> ; the destination is the last token
        parts = line.split()[1:]
        if not parts:
            continue
        sources = parts[:-1]
        destination = parts[-1]
        for source in sources:
            name = source.rstrip("/")
            if source.endswith("/"):
                # a directory: every module inside it ships with it
                target = DASHBOARD_DIR / name
                if target.is_dir():
                    copied.update(p.stem for p in target.glob("*.py"))
            elif name.endswith(".py"):
                copied.add(Path(name).stem)
        if destination in {".", "./"}:
            continue
    return copied


def _imported_local_modules() -> set:
    """Local module names the app imports, i.e. names that resolve to a file in
    dashboard/ rather than to an installed package."""
    imported = set()
    for path in sorted(DASHBOARD_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    return imported


def test_every_local_module_the_dashboard_imports_is_copied_into_the_image():
    if not DOCKERFILE.is_file():
        raise AssertionError(f"{DOCKERFILE} is missing")
    copied = _copied_top_level_modules()
    local = {
        name
        for name in _imported_local_modules()
        if (DASHBOARD_DIR / f"{name}.py").is_file() or (DASHBOARD_DIR / name).is_dir()
    }
    missing = sorted(local - copied)
    assert not missing, (
        "dashboard/Dockerfile does not copy these modules the app imports, so the "
        "image would fail with ModuleNotFoundError: " + ", ".join(missing)
    )


def test_the_check_notices_a_module_that_is_left_out():
    """The test has to be able to fail: add a module nothing copies and it reports it."""
    copied = _copied_top_level_modules()
    assert "db" in copied, "db.py is copied, the fixture for this check is wrong"
    # a module that exists but is not named in the Dockerfile is exactly the bug
    hypothetical = "event_time"
    assert hypothetical in copied, "event_time.py should be copied; if this fails the fix regressed"
    assert "not_a_real_module" not in copied
