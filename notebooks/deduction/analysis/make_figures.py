"""Write every Horn table and figure from the released results folder.

    python notebooks/deduction/analysis/make_figures.py notebooks/deduction/analysis/configs/iclr.yaml figures

Checks the folder against its ``MANIFEST.json``, then runs ``horn_results.py`` (tables,
summary, ladder figures), ``horn_routes.py`` (proof routes) and
``horn_reasoning_figure.py`` (reasoning length) under each scoring mode. Outputs go to
``<out>/iclr/`` (as submitted) and ``<out>/default/``. ``FiguresRun`` lists the keys of a run.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
for p in (str(REPO), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

# pylint: disable=wrong-import-position
import horn_reasoning_figure  # noqa: E402
import horn_results  # noqa: E402
import horn_routes  # noqa: E402

from smolbench.experiments.run_config import RunModel, run_from_argv  # noqa: E402
from smolbench.deduction.horn.extract import SCORING_MODES  # noqa: E402
from smolbench.deduction.horn.repro import check_data  # noqa: E402


class FiguresRun(RunModel):
    """The keys of this script."""

    #: The released results folder.
    data: horn_results.FilePath
    out: horn_results.FilePath = horn_results.OUT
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
