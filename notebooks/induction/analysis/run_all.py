"""Run the design scripts in one process: the sizing report, then optionally the simulation.

``multiplicity_sim`` is costly, so it runs only behind ``--with-sim``; it reads the
tree only for PART 2's measured design effect and writes its checkpoint beside it.
"""

import argparse
import sys
from pathlib import Path
from typing import Optional

# The sibling scripts import each other by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import power_analysis
import study_design


def main(
    argv: Optional[list[str]] = None,
    results_dir: Path = study_design.RESULTS_DIR,
) -> int:
    """Run the scripts in order, each under a banner that attributes its output.

    Args:
        results_dir: Results tree handed to every script.

    Returns:
        Zero; every failure propagates as an exception.
    """
    parser = argparse.ArgumentParser(
        prog="run_all.py",
        description="Run power_analysis, the study's sizing report.",
    )
    parser.add_argument(
        "--with-sim",
        action="store_true",
        help=(
            "Also run multiplicity_sim.main() last. Off by default: it is a "
            "slow Monte Carlo study, not a report on this study's data."
        ),
    )
    chain = [power_analysis]
    if parser.parse_args(argv).with_sim:
        # Imported on request: its import-time SCENARIO_RUNGS check and cost
        # belong to the simulation, not to the sizing report.
        import multiplicity_sim

        chain.append(multiplicity_sim)

    for module in chain:
        print(f"\n{'=' * 78}\n{module.__name__}\n{'=' * 78}", flush=True)
        module.main(results_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
