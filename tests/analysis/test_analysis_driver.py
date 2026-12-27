"""Tests of the analysis driver.

They cover the banner over the report and loading the scripts by path.
"""

import os
import subprocess
import sys

import pytest

from tests._paths import NOTEBOOKS, REPO_ROOT
from tests.analysis._trees import power_analysis, run_all


def test_the_driver_prints_a_banner_and_runs_the_report(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(power_analysis, "main", lambda path: print("on", path))
    assert run_all.main(tmp_path) == 0
    rule = "=" * 78
    assert capsys.readouterr().out == (
        f"\n{rule}\npower_analysis\n{rule}\non {tmp_path}\n"
    )


@pytest.mark.parametrize(
    "path",
    sorted((NOTEBOOKS / "induction" / "analysis").glob("*.py")),
    ids=lambda p: p.stem,
)
def test_analysis_scripts_import_by_path(path):
    """Siblings must resolve from the script's own folder.

    This is with only the repository root on ``PYTHONPATH``.
    """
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
