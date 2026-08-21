"""Guard: no ``extra=`` key may collide with a reserved ``LogRecord`` attribute.

stdlib ``logging.Logger.makeRecord`` raises
``KeyError: Attempt to overwrite 'name' in LogRecord`` when ``extra`` contains a
reserved attribute name. It is a *runtime* failure on the logging line itself, so
it turns an informational log call into a crash — and it only fires when that
branch executes. The original instance of this bug was in the seed script and only
surfaced the first time a route was seeded.

A static scan is the right shape of test here. The alternative — sanitising keys
at runtime in ``get_logger`` — would silently rename a field and make log output
differ from what the call site reads like, which is worse than failing loudly in
CI.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

#: Attributes stdlib logging sets on every LogRecord. Passing any of these via
#: ``extra`` is a hard error at call time.
RESERVED_LOGRECORD_ATTRS = frozenset(
    """
    name msg args levelname levelno pathname filename module exc_info exc_text
    stack_info lineno funcName created msecs relativeCreated thread threadName
    processName process taskName message asctime
    """.split()
)

BACKEND_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCANNED_DIRS = ("app", "scripts", "simulator", "migrations")


def _python_files() -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for directory in SCANNED_DIRS:
        root = BACKEND_ROOT / directory
        if root.exists():
            files.extend(
                p for p in root.rglob("*.py") if ".venv" not in p.parts
            )
    return sorted(files)


def _collisions(path: pathlib.Path) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # pragma: no cover
        return []
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "extra" or not isinstance(keyword.value, ast.Dict):
                continue
            for key in keyword.value.keys:
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value in RESERVED_LOGRECORD_ATTRS
                ):
                    found.append((key.lineno, key.value))
    return found


def test_source_tree_was_scanned() -> None:
    """Guard the guard: a broken path would make this file vacuously pass."""
    files = _python_files()
    assert len(files) > 50, f"expected to scan the backend, found {len(files)} files"


@pytest.mark.parametrize(
    "path", _python_files(), ids=lambda p: str(p.relative_to(BACKEND_ROOT))
)
def test_no_reserved_logrecord_keys_in_extra(path: pathlib.Path) -> None:
    collisions = _collisions(path)
    assert not collisions, "\n".join(
        f"{path.relative_to(BACKEND_ROOT)}:{line} uses reserved LogRecord key "
        f"{key!r} in extra= — rename it (e.g. {key!r} -> 'route_{key}')"
        for line, key in collisions
    )
