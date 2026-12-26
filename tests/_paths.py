"""Single source of truth for repo-relative path anchors.

The anchors are used across the test suite.

tests/ is grouped into subject subdirectories (analysis/, tooling/, one per
smolbench package, induction/, deduction/) while tests/conftest.py and
tests/fixtures/ stay at the tests/ root (pytest resolves conftest.py by
directory ancestry). Import these constants instead of hand-counting
``Path(__file__).resolve().parents[N]``, which silently breaks whenever a
test file moves to a different directory depth.
"""

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
FIXTURES = TESTS_DIR / "fixtures"
SCRIPTS = REPO_ROOT / "scripts"
NOTEBOOKS = REPO_ROOT / "notebooks"


def load_by_path(
    path: Path | str,
    name: str,
    *,
    snapshot_env: bool = False,
    on_path: bool = False,
) -> ModuleType:
    """Load `path` as module `name` and register it during execution.

    Registered in ``sys.modules`` before exec because a PEP 563 dataclass in the
    loaded module resolves its own module through that entry. ``snapshot_env``
    restores ``os.environ`` afterwards for scripts that call ``load_dotenv`` or
    set ``EC2_*`` defaults at module scope.

    Args:
        path: Python source file to execute; a relative path starts at the
            repository root.
        name: Temporary module name.
        snapshot_env: Restore ``os.environ`` after the module executes.
        on_path: Put the file's folder on ``sys.path`` first, for a script that
            imports its siblings by bare name.

    Returns:
        The executed module.
    """
    path = REPO_ROOT / path
    if on_path and str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    saved = dict(os.environ) if snapshot_env else None
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is not None:
            os.environ.clear()
            os.environ.update(saved)
    return module
