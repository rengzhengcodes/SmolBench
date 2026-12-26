"""Synthetic results trees and script handles shared by the analysis tests.

This is not a conftest, to not shadow.
"""

import contextlib
import hashlib
import io
import sys
from collections.abc import Callable
from itertools import product
from pathlib import Path

import numpy as np

from smolbench.io.result_files import write_marks
from tests._paths import NOTEBOOKS
from tests.fakes import compliant_marks

sys.path.insert(0, str(NOTEBOOKS / "induction" / "analysis"))

# The scripts below are importable only after the sys.path line above.
# pylint: disable=wrong-import-position
import multiplicity_sim
import power_analysis
import run_all
import study_design
from study_design import (
    INFOS,
    MODELS,
    N_HARMONICS,
    N_PRIMARY,
    N_REPLICATES,
)

# pylint: enable=wrong-import-position

# The scripts and the design constants are re-exported to the tests.
__all__ = [
    "FIRST_CELL",
    "INFOS",
    "MODELS",
    "N_HARMONICS",
    "N_PRIMARY",
    "N_REPLICATES",
    "build_tree",
    "multiplicity_sim",
    "power_analysis",
    "run_all",
    "run_captured",
    "study_design",
]

FIRST_CELL: tuple[str, str] = (MODELS[0], INFOS[0])


def run_captured(fn: Callable[[], object]) -> str:
    """Everything `fn` writes to stdout and stderr."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        fn()
    return buf.getvalue()


def build_tree(
    root: Path, depth: int, rate: float = 0.90, invalid: float = 0.0
) -> None:
    """Write ``{model}_{info}/rep_{seed}.yaml`` for every cell.

    A cell is `rate` correct, 0.10 on the zero arm.
    """
    for model, info in product(MODELS, INFOS):
        cell_dir = root / f"{model}_{info}"
        cell_dir.mkdir(parents=True, exist_ok=True)
        for seed in range(depth):
            # Not hash(), which is randomized: report assertions must be
            # reproducible.
            digest = hashlib.blake2b(
                f"{model}/{info}/{seed}".encode(), digest_size=4
            ).digest()
            rng = np.random.default_rng(int.from_bytes(digest, "big"))
            right = rng.random(N_HARMONICS) < (0.10 if info == "zero" else rate)
            null = rng.random(N_HARMONICS) < invalid
            rows = (
                (f"q{i}", i, str(i), None if null[i] else int(right[i]))
                for i in range(N_HARMONICS)
            )
            marks = compliant_marks("stub-model", rows)
            write_marks(marks, cell_dir / f"rep_{seed}.yaml")
