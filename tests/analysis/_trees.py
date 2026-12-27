"""Synthetic results trees and script handles shared by the analysis tests.

This is not a conftest, to not shadow.
"""

import hashlib
import sys
from itertools import product
from pathlib import Path

import numpy as np

from smolbench.io.result_files import write_marks
from tests._paths import NOTEBOOKS
from tests.fakes import compliant_marks

sys.path.insert(0, str(NOTEBOOKS / "induction" / "analysis"))

# The scripts below are importable only after the sys.path line above.
# pylint: disable=wrong-import-position
import power_analysis
import run_all
import study_design

# pylint: enable=wrong-import-position

# The scripts are re-exported to the tests.
__all__ = ["build_tree", "power_analysis", "run_all", "study_design"]


def build_tree(
    root: Path, depth: int, rate: float = 0.90, invalid: float = 0.0
) -> None:
    """Write ``{model}_{info}/rep_{seed}.yaml`` for every cell.

    A cell is `rate` correct, 0.10 on the zero arm.
    """
    n = study_design.N_HARMONICS
    for model, info in product(study_design.MODELS, study_design.INFOS):
        cell_dir = root / f"{model}_{info}"
        cell_dir.mkdir(parents=True, exist_ok=True)
        for seed in range(depth):
            # Not hash(), which is randomized: report assertions must be
            # reproducible.
            digest = hashlib.blake2b(
                f"{model}/{info}/{seed}".encode(), digest_size=4
            ).digest()
            rng = np.random.default_rng(int.from_bytes(digest, "big"))
            right = rng.random(n) < (0.10 if info == "zero" else rate)
            null = rng.random(n) < invalid
            rows = (
                (f"q{i}", i, str(i), None if null[i] else int(right[i]))
                for i in range(n)
            )
            marks = compliant_marks("stub-model", rows)
            write_marks(marks, cell_dir / f"rep_{seed}.yaml")
