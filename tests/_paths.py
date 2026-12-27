"""Single source of truth for repo-relative path anchors.

The anchors are used across the test suite, as are the two helpers that load a
script by its path and find a notebook cell by its text.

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
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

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
    with patch.dict(os.environ) if snapshot_env else nullcontext():
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def cell_source(nb: dict, needle: str) -> str:
    """Return the unique cell containing `needle`.

    Indexes can silently drift.
    """
    sources = ["".join(cell["source"]) for cell in nb["cells"]]
    hits = [source for source in sources if needle in source]
    assert (
        len(hits) == 1
    ), f"expected exactly one cell containing {needle!r}, got {len(hits)}"
    return hits[0]
