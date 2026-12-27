"""The repository's path anchors, a script loader and a notebook-cell finder.

Import the anchors instead of counting ``Path(__file__).resolve().parents[N]``,
which silently breaks when a test file moves to another directory depth.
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
    """Execute ``path`` (relative to the repository root) as module ``name``.

    It enters ``sys.modules`` first because a PEP 563 dataclass resolves its own
    module there. ``snapshot_env`` restores ``os.environ`` after a script that
    calls ``load_dotenv`` or sets ``EC2_*`` defaults at module scope;
    ``on_path`` first puts the file's folder on ``sys.path``, for a script that
    imports its siblings.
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
    """The one cell containing ``needle``; an index could silently drift."""
    sources = ["".join(cell["source"]) for cell in nb["cells"]]
    hits = [source for source in sources if needle in source]
    assert (
        len(hits) == 1
    ), f"expected exactly one cell containing {needle!r}, got {len(hits)}"
    return hits[0]
