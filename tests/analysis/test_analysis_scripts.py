"""Loading the induction analysis scripts by path."""

import os
import subprocess
import sys

import pytest

from tests._paths import NOTEBOOKS, REPO_ROOT


@pytest.mark.parametrize(
    "path",
    sorted((NOTEBOOKS / "induction" / "analysis").glob("*.py")),
    ids=lambda p: p.stem,
)
def test_analysis_scripts_import_by_path(path):
    """Imports resolve with only the repository root on ``PYTHONPATH``."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1])",
            str(path),
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
