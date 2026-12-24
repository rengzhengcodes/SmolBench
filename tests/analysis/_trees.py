"""Synthetic results trees and script handles shared by the analysis tests (not a conftest, to not shadow)."""

import contextlib
import hashlib
import io
import sys
from collections.abc import Callable
from itertools import product
from pathlib import Path

import numpy as np

from smolbench.common import Mark, Marks
from smolbench.common.quiz import COMPLIANT
from smolbench.io.result_files import write_marks
from tests._paths import NOTEBOOKS

sys.path.insert(0, str(NOTEBOOKS / "induction" / "analysis"))

# pylint: disable=wrong-import-order,unused-import  # sys.path scripts, re-exported to the tests
import multiplicity_sim  # noqa: F401
import power_analysis  # noqa: F401
import run_all  # noqa: F401
import study_design  # noqa: F401
from study_design import INFOS, MODELS, N_HARMONICS, N_PRIMARY, N_REPLICATES  # noqa: F401

FIRST_CELL: tuple[str, str] = (MODELS[0], INFOS[0])


def run_captured(fn: Callable[[], object]) -> str:
    """Everything `fn` writes to stdout and stderr."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        fn()
    return buf.getvalue()


def build_tree(root: Path, depth: int, rate: float = 0.90, invalid: float = 0.0) -> None:
    """Write ``{model}_{info}/rep_{seed}.yaml`` for every cell: `rate` correct, 0.10 on the zero arm."""
    for model, info in product(MODELS, INFOS):
        cell_dir = root / f"{model}_{info}"
        cell_dir.mkdir(parents=True, exist_ok=True)
        for seed in range(depth):
            # Not hash(), which is randomized: report assertions must be reproducible.
            digest = hashlib.blake2b(f"{model}/{info}/{seed}".encode(), digest_size=4).digest()
            rng = np.random.default_rng(int.from_bytes(digest, "big"))
            right = rng.random(N_HARMONICS) < (0.10 if info == "zero" else rate)
            null = rng.random(N_HARMONICS) < invalid
            marks = tuple(
                Mark(query=f"q{i}", answer=i, response=str(i), score=None if null[i] else int(right[i]),
                     compliance=COMPLIANT)
                for i in range(N_HARMONICS)
            )
            write_marks(Marks(model="stub-model", marks=marks), cell_dir / f"rep_{seed}.yaml")
