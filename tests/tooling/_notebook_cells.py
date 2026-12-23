"""Shared helpers for ``statistical_analyses.ipynb`` cell tests (holds no tests)."""

import contextlib
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

from tests._paths import NOTEBOOKS, REPO_ROOT

STATS_NB = NOTEBOOKS / "statistical_analyses.ipynb"


def load_notebook() -> dict:
    """Parse ``statistical_analyses.ipynb``."""
    return json.loads(STATS_NB.read_text())


def cell_source(nb: dict, needle: str) -> str:
    """Return the unique cell containing `needle`; indexes can silently drift."""
    hits = ["".join(c["source"]) for c in nb["cells"] if needle in "".join(c["source"])]
    assert len(hits) == 1, f"expected exactly one cell containing {needle!r}, got {len(hits)}"
    return hits[0]


def run_cell(source: str, namespace: dict, cwd: Path = REPO_ROOT) -> str:
    """Execute one cell from `cwd` in `namespace`; return what it printed."""
    sink = io.StringIO()
    with patch.object(sys, "path", list(sys.path)):
        with contextlib.chdir(cwd), contextlib.redirect_stdout(sink):
            exec(compile(source, str(STATS_NB), "exec"), namespace)  # pylint: disable=exec-used
    return sink.getvalue()
