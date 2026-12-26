"""Tests of the analysis driver.

They cover script order, the ``with_sim`` gate, and loading the scripts by
path.
"""

import os
import subprocess
import sys

import pytest

from tests._paths import NOTEBOOKS, REPO_ROOT
from tests.analysis._trees import (
    multiplicity_sim,
    power_analysis,
    run_all,
    run_captured,
)


def test_the_simulation_runs_only_when_the_run_file_asks(monkeypatch, tmp_path):
    calls, config = [], str(
        NOTEBOOKS / "induction" / "analysis" / "configs" / "run_all.yaml"
    )
    for module in (power_analysis, multiplicity_sim):
        monkeypatch.setattr(
            module,
            "main",
            lambda results_dir, name=module.__name__: calls.append(
                (name, results_dir)
            ),
        )
    out = run_captured(lambda: run_all.main([], results_dir=tmp_path))
    assert calls == [("power_analysis", tmp_path)]
    assert "\npower_analysis\n" in out
    calls.clear()
    out = run_captured(
        lambda: run_all.main([config, "with-sim"], results_dir=tmp_path)
    )
    assert calls == [
        ("power_analysis", tmp_path),
        ("multiplicity_sim", tmp_path),
    ]
    assert out.index("\npower_analysis\n") < out.index("\nmultiplicity_sim\n")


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
