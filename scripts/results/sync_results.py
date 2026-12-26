"""Sync one results directory down from the S3 log.

``SMOLBENCH_RESULTS_S3`` names the S3 log.
``ReplicateHarness.sync_down()`` is the primary path; this is the way outside a
notebook. One-way and destructive, as ``results_store.sync_down`` says.
    scripts/results/sync_results.py <config.yaml> <run-name>

``SyncRun`` lists the keys of a run, and ``configs/sync_results.yaml`` holds an
example.
"""

from collections.abc import Sequence
from pathlib import Path

from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.io.results_store import resolve_store, sync_down


class SyncRun(RunModel):
    """The keys of one sync."""

    #: Results directory in this repository, for example
    #: ``notebooks/induction/results``.
    results_dir: str
    #: Tag of each model to sync (an experiment's ``archetype_tags``).
    tags: dict[str, str]
    #: Namespace prefix of the result directory names, for example ``one_hop_``.
    prefix: str = ""


def main(argv: Sequence[str] | None = None) -> int:
    """Sync the results directory of one run.

    Print the number of files downloaded.

    Args:
        argv: ``<config.yaml> <run-name>``; defaults to ``sys.argv[1:]``.

    Returns:
        CLI status code. Errors in the run file raise ``SystemExit`` with
            code 1.
    """
    args = run_from_argv(SyncRun, argv)
    results_dir = Path(args.results_dir)
    store = resolve_store(results_dir, args.prefix)
    n = sync_down(results_dir, args.tags, args.prefix)
    print(f"{results_dir}: {n} downloaded from {store.describe()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
