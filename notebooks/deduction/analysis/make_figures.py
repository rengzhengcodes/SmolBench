"""Write every Horn table and figure from the released results folder.

    python notebooks/deduction/analysis/make_figures.py notebooks/deduction/analysis/configs/iclr.yaml figures

Checks the folder against its ``MANIFEST.json``, then runs ``horn_results.py`` (tables,
summary, ladder figures), ``horn_routes.py`` (proof routes) and
``horn_reasoning_figure.py`` (reasoning length) under each scoring mode. Outputs go to
``<out>/iclr/`` (as submitted) and ``<out>/default/``. ``FiguresRun`` lists the keys of a run.
"""

from __future__ import annotations

import sys
from typing import Annotated, Literal

from pydantic import Field

import horn_reasoning_figure
import horn_results
import horn_routes

from smolbench.experiments.run_config import FilePath, RunModel, run_from_argv
from smolbench.deduction.horn.extract import SCORING_MODES
from smolbench.deduction.horn.repro import check_data


class FiguresRun(RunModel):
    """The keys of this script."""

    #: The released results folder.
    data: FilePath
    out: FilePath = horn_results.OUT
    scoring: Annotated[list[Literal[SCORING_MODES]], Field(min_length=1)] = list(SCORING_MODES)
    #: Do not verify the MANIFEST checksums.
    skip_check: bool = False


def main(argv: list[str] | None = None) -> int:
    """Verify the data folder against MANIFEST.json and run all figure scripts.

    Args:
        argv: ``<config.yaml> <run-name>``; ``None`` reads ``sys.argv``.
    """
    a = run_from_argv(FiguresRun, argv)
    if not a.skip_check:
        problems = check_data(a.data)
        if problems:
            for p in problems:
                print(f"data: {p}")
            return 1
        print(f"data: {a.data} matches its MANIFEST")
    for mode in a.scoring:
        for script, model in (
            (horn_results, horn_results.ResultsRun),
            (horn_routes, horn_routes.RoutesRun),
            (horn_reasoning_figure, horn_results.HornRun),
        ):
            print(f"== {script.__name__} ({mode})", flush=True)
            rc = script.run(model(data=a.data, scoring=mode, out=a.out))
            if rc:
                return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
