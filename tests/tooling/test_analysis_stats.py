"""Statistical contracts of the family-ladder analysis scripts (offline)."""

import numpy as np
import pytest

from tests._paths import NOTEBOOKS
from tests.analysis._trees import power_analysis, study_design


def test_results_dir_is_the_store_mirror() -> None:
    for module in (study_design, power_analysis):
        assert (
            module.RESULTS_DIR == NOTEBOOKS / "induction" / "results"
        ), module.__name__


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
