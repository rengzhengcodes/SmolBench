"""Audit induction seed coverage against the configured model and arm grid.

Exits 1 for an empty grid or any missing or unexpected seed.
    scripts/results/audit_run_completeness.py
"""

import logging
import os
import pathlib
from typing import Optional, Sequence

from dotenv import load_dotenv

from smolbench.io.results_store import S3ResultsStore, resolve_results_location
from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.common.study_config import load_study_config, roster_keys, tag_for
from smolbench.induction.periodic import CONDITIONS

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

#: The induction driver's environment file; it can redirect the results bucket.
INDUCTION_KEYS_ENV = REPO_ROOT / "notebooks" / "induction" / "keys.env"

#: Induction study ``S3ResultsStore.experiment`` segment.
INDUCTION_EXPERIMENT = "induction"


def _induction_store() -> S3ResultsStore:
    """Build the S3ResultsStore used to list induction seeds.

    Region follows SMOLBENCH_RESULTS_S3_REGION, then AWS_REGION.
    """
    bucket, base_prefix = resolve_results_location()
    region = (
        os.environ.get("SMOLBENCH_RESULTS_S3_REGION")
        or os.environ.get("AWS_REGION")
        or None
    )
    return S3ResultsStore(
        bucket=bucket,
        base_prefix=base_prefix,
        experiment=INDUCTION_EXPERIMENT,
        region=region,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Audit induction seed coverage against the configured model and arm grid.

    Walks the configured grid so absent S3 cells are reported; backend errors propagate
    rather than reading as zero seeds.

    Returns:
        1 for an empty grid or any missing or unexpected seed, else 0.
    """
    run_from_argv(RunModel, argv)  # takes no parameters
    logging.basicConfig(level=logging.INFO)  # shows the default-bucket notice
    load_dotenv(INDUCTION_KEYS_ENV, verbose=True)

    cells = [(model, arm) for model in roster_keys() for arm in CONDITIONS]
    print("\nINDUCTION seed coverage:")
    if not cells:
        print("\n*** AUDITED NOTHING: the induction model/arm grid was empty ***")
        print("An empty grid is not a pass. Check the configured induction roster.")
        return 1

    study = load_study_config().study
    expected = set(range(study.base_seed, study.base_seed + study.n_replicates))
    store = _induction_store()
    faults = 0
    for model, arm in cells:
        landed = set(store.list_seeds(model, tag_for(model), arm))
        if landed != expected:
            faults += 1
            print(
                f"  FAULT {model} {arm}: missing seeds {sorted(expected - landed)}, "
                f"unexpected seeds {sorted(landed - expected)}"
            )

    if faults:
        print(f"\n*** COMPLETENESS FAULTS in {faults} of {len(cells)} (model, arm) cells ***")
        return 1
    print(
        f"  ok: every (model, arm) of the {len(cells)} examined has seeds "
        f"{min(expected)}..{max(expected)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
