"""Name the induction study's driver and fleet log folder.

Both are for the lane and shard fleets. Kept apart from `lane_env` because
`run_shards.py` must not load its dotenv file.
"""

from __future__ import annotations

from pathlib import Path

from smolbench.common.paths import repo_root

REPO_ROOT: Path = repo_root()
DRIVER: Path = REPO_ROOT / "notebooks" / "induction" / "run_study.py"

# Anchor logs at the repo root because entry points may use any cwd.
LOG_DIR: Path = REPO_ROOT / "notebooks" / "induction" / "results" / "fleet_logs"
