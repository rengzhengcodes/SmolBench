"""Run the design scripts in one process.

The sizing report runs first, then optionally the simulation.
``multiplicity_sim`` is costly, so it runs only with ``with_sim: true``
(``run_all.py notebooks/induction/analysis/configs/run_all.yaml with-sim``); it
reads the tree only for PART 2's measured design effect and writes its
checkpoint beside it.
"""

import sys
from pathlib import Path
from typing import Optional

from smolbench.experiments.run_config import RunModel, run_from_argv

# The sibling scripts import each other by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The path line above must run before a sibling is imported.
# pylint: disable=wrong-import-position
import power_analysis
import study_design

# pylint: enable=wrong-import-position


class AnalysisRun(RunModel):
    """The keys of this script."""

    #: Also run ``multiplicity_sim.main()`` last. Off by default: it is a slow
    #: Monte Carlo study, not a report on this study's data.
    with_sim: bool = False


def main(
    argv: Optional[list[str]] = None,
    results_dir: Path = study_design.RESULTS_DIR,
) -> int:
    """Run the scripts in order, each under a banner that attributes its output.

    Args:
        argv: ``[<config.yaml> <run-name>]``; ``None`` reads ``sys.argv``.
        results_dir: Results tree handed to every script.

    Returns:
        Zero; every failure propagates as an exception.
    """
    chain = [power_analysis]
    if run_from_argv(AnalysisRun, argv).with_sim:
        # Imported on request: its import-time SCENARIO_RUNGS check and cost
        # belong to the simulation, not to the sizing report.
        import multiplicity_sim  # pylint: disable=import-outside-toplevel

        chain.append(multiplicity_sim)

    for module in chain:
        print(f"\n{"=" * 78}\n{module.__name__}\n{"=" * 78}", flush=True)
        module.main(results_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
