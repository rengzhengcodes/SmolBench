"""Name the induction study's driver, results folders and fleet log folders.

All are for the lane and shard fleets. Kept apart from `lane_env` because
`run_shards.py` must not load its dotenv file.
"""

from __future__ import annotations

from pathlib import Path

from smolbench.common.paths import repo_root

REPO_ROOT: Path = repo_root()
DRIVER: Path = REPO_ROOT / "notebooks" / "induction" / "run_study.py"


def results_dir(experiment: str) -> Path:
    """Return the results folder that the driver uses for ``experiment``.

    Anchored at the repo root because entry points may use any cwd.
    """
    return REPO_ROOT / "notebooks" / experiment / "results"


def log_dir(experiment: str) -> Path:
    """Return the folder of ``experiment``'s fleet logs and supervisor state.

    One per experiment: a fleet that found the state of another would take its
    finished lanes for its own.
    """
    return results_dir(experiment) / "fleet_logs"
