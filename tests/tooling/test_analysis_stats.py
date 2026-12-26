"""Statistical contracts of the family-ladder analysis scripts (offline)."""

import itertools

import numpy as np
import pytest

from tests._paths import NOTEBOOKS
from tests.analysis._trees import multiplicity_sim, power_analysis, study_design

FLOOR_P = 2 / 2**30  # Sign-flip resolution floor for 30 seeds.


def _reject(pvals: np.ndarray, method: str) -> np.ndarray:
    """One family's rejection mask at the study's familywise level."""
    return study_design.apply_corrections(pvals[None], study_design.ALPHA)[
        method
    ][0]


def test_results_dir_is_the_store_mirror() -> None:
    for module in (study_design, power_analysis, multiplicity_sim):
        assert (
            module.RESULTS_DIR == NOTEBOOKS / "induction" / "results"
        ), module.__name__


# m=3 verdicts differ: Holm stops at the first failure, Hochberg steps up from
# 0.045.
@pytest.mark.parametrize(
    "method, stepped",
    [("Holm", [True, False, False]), ("Hochberg", [True] * 3)],
)
@pytest.mark.parametrize(
    "pvals",  # ties at the floor, and exact m=6 thresholds
    [
        [FLOOR_P] * 3 + [0.02, 0.02, 0.9],
        [0.05 / 6] * 2 + [0.05 / 4] * 2 + [0.3] * 2,
    ],
    ids=["floor-ties", "threshold-ties"],
)
def test_tie_order_invariance_and_stepping(
    method: str, stepped: list[bool], pvals: list[float]
) -> None:
    base = np.array(pvals, dtype=float)
    reject = _reject(base, method)
    for perm in map(list, itertools.permutations(range(base.size))):
        assert np.array_equal(_reject(base[perm], method), reject[perm]), perm
    assert _reject(np.array([0.01, 0.04, 0.045]), method).tolist() == stepped
    # Exact 0.05/4 ties reject; strict ``<`` would not.
    tie = np.array([0.0125, 0.0125, 0.0125, 0.9])
    assert _reject(tie, method).tolist() == [True, True, True, False]


@pytest.mark.parametrize(
    "diffs, expected",
    [
        ([2, 1], 2 / 4),
        ([3, 1, 1], 2 / 8),  # totals +-3 +-1 / +-5 +-3 +-3 +-1: only |T_obs|
        ([2, -1, 1], 6 / 8),  # |T| >= 2 in 6 of 8
        ([2, 1, 0], 2 / 4),  # a zero cluster doubles tail and denominator
        ([0, 0, 0], 1.0),  # |T_obs| = 0 matches all
    ],
)
def test_signflip_exact_p_matches_hand_enumeration(
    diffs: list[int], expected: float
) -> None:
    p = study_design.signflip_exact_p(diffs)
    assert p == pytest.approx(expected)
    assert p == pytest.approx(
        study_design.signflip_exact_p([-d for d in diffs])
    )  # sign-symmetric
    assert 0 < p <= 1
    if diffs:  # the observed assignment and its global negation always qualify
        assert p >= 2 / 2 ** len(diffs)


def test_signflip_exact_p_refuses_an_empty_family() -> None:
    with pytest.raises(ValueError, match="no per-seed differences"):
        study_design.signflip_exact_p([])


@pytest.mark.parametrize(
    "nb, nc", [(0, 0), (1, 0), (2, 3), (3, 1), (5, 1), (4, 4), (7, 2)]
)
def test_signflip_equals_mcnemar_for_every_singleton_split(
    nb: int, nc: int
) -> None:
    """With one item per cluster the sign-flip test is exact McNemar."""
    a = np.array([1] * nb + [0] * nc + [1, 0, 1, 0], dtype=bool)
    b = np.array([0] * nb + [1] * nc + [1, 0, 1, 0], dtype=bool)
    p = study_design.signflip_exact_p(
        study_design.seed_diffs(a, b, np.arange(a.size))
    )
    assert p == pytest.approx(study_design.mcnemar_exact_p(nb, nc))
    if (nb, nc) == (
        3,
        1,
    ):  # hand anchor: concordants cancel; |T| >= 2 for 1+4+4+1 = 10 of 16
        assert p == pytest.approx(0.625)


def test_paired_signal_reductions() -> None:
    """Per-seed differences sum to b - c, the McNemar discordant margin."""
    a = np.array([1, 1, 0, 1, 0, 0, 1, 1, 1], dtype=bool)  # 3 seeds of 3 items
    b = np.array([0, 1, 1, 1, 0, 1, 0, 1, 0], dtype=bool)
    nb, nc = int((a & ~b).sum()), int((~a & b).sum())
    diffs = study_design.seed_diffs(a, b, np.repeat(np.arange(3), 3))
    assert diffs == [0, -1, 2]  # per seed: (2-2), (1-2), (3-1)
    assert (nb, nc) == (3, 2)  # A wins items 0, 6, 8; B wins 2, 5
    assert sum(diffs) == nb - nc == 1
