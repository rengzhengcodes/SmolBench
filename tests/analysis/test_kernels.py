"""Pin the statistical kernels against brute force and reference libraries."""

import numpy as np
import pytest
from scipy.stats import binomtest, chi2, permutation_test
from statsmodels.duration.survfunc import survdiff
from statsmodels.stats.contingency_tables import StratifiedTable

from tests._paths import NOTEBOOKS
from tests.analysis._trees import power_analysis, study_design


def test_results_dir_is_the_store_mirror() -> None:
    mirror = NOTEBOOKS / "induction" / "results"
    for module in (study_design, power_analysis):
        assert module.RESULTS_DIR == mirror, module.__name__


def test_signflip_exact_p_matches_scipy() -> None:
    rng = np.random.default_rng(101)
    for _ in range(20):
        diffs = rng.integers(-6, 7, size=8)
        expected = permutation_test(
            (diffs,), np.sum, permutation_type="samples", n_resamples=np.inf
        ).pvalue
        assert study_design.signflip_exact_p(diffs) == expected


def test_cmh_stat_matches_statsmodels() -> None:
    rng = np.random.default_rng(202)
    for _ in range(10):
        n, k = int(rng.integers(5, 30)), int(rng.integers(2, 8))
        succ_a = rng.binomial(n, rng.uniform(0.2, 0.9), size=k)
        succ_b = rng.binomial(n, rng.uniform(0.2, 0.9), size=k)
        tables = np.array([[succ_a, n - succ_a], [succ_b, n - succ_b]])
        reference = (
            StratifiedTable(tables).test_null_odds(correction=True).statistic
        )
        ours = study_design.cmh_stat(succ_a, succ_b, n)
        assert np.allclose(ours, reference, atol=1e-9), (ours, reference)


def test_cmh_unpaired_p_refuses_an_empty_comparison() -> None:
    marks = np.array([], dtype=bool)
    with pytest.raises(ValueError, match="no matched marks"):
        study_design.cmh_unpaired_p(marks, marks, np.array([], dtype=int))


def test_gcmh_stat_matches_the_stratified_log_rank_test() -> None:
    """With one event time, the stratified log-rank test is generalized CMH."""
    rng = np.random.default_rng(303)
    for _ in range(10):
        n, k = int(rng.integers(5, 40)), int(rng.integers(2, 20))
        shape = (1, study_design.N_RUNGS, 1)
        succ = rng.binomial(
            n, rng.uniform(0.2, 0.9, size=shape), size=shape[:2] + (k,)
        )
        marks = np.arange(n) < succ[0][:, :, None]
        rung, stratum, _ = np.indices(marks.shape)
        reference = survdiff(
            np.ones(marks.size),
            marks.ravel().astype(int),
            rung.ravel(),
            strata=stratum.ravel(),
        )[0]
        ours = study_design.gcmh_stat(succ, n)[0]
        assert np.isclose(ours, reference, atol=1e-8), (ours, reference, succ)


def test_gcmh_stat_is_calibrated_under_the_null() -> None:
    rng = np.random.default_rng(404)
    n_seeds, k, n_sims = 30, 18, 2000
    rates = rng.uniform(0.3, 0.9, size=(1, 1, k))
    succ = rng.binomial(n_seeds, rates, size=(n_sims, study_design.N_RUNGS, k))
    critical = chi2.isf(study_design.ALPHA, df=study_design.N_RUNGS - 1)
    rejected = study_design.gcmh_stat(succ, n_seeds) > critical
    assert 0.03 <= rejected.mean() <= 0.07, rejected.mean()


def test_mcnemar_exact_p_matches_binomtest() -> None:
    rng = np.random.default_rng(3)
    b = np.append(rng.integers(0, 40, 300), [0, 4, 0])
    c = np.append(rng.integers(0, 40, 300), [0, 4, 5])
    expected = [
        1.0 if n == 0 else binomtest(int(x), int(n), 0.5).pvalue
        for x, n in zip(b, b + c)
    ]
    np.testing.assert_allclose(
        study_design.mcnemar_exact_p(b, c), expected, atol=1e-12
    )
    assert study_design.mcnemar_exact_p(0, 0) == 1.0


def test_paired_signal_reductions() -> None:
    """Per-seed differences sum to b - c, the McNemar discordant margin."""
    a = np.array([1, 1, 0, 1, 0, 0, 1, 1, 1], dtype=bool)  # 3 seeds of 3 items
    b = np.array([0, 1, 1, 1, 0, 1, 0, 1, 0], dtype=bool)
    nb, nc = int((a & ~b).sum()), int((~a & b).sum())
    diffs = study_design.seed_diffs(a, b, np.repeat(np.arange(3), 3))
    assert diffs == [0, -1, 2]  # per seed: (2-2), (1-2), (3-1)
    assert (nb, nc) == (3, 2)  # A wins items 0, 6, 8; B wins 2, 5
    assert sum(diffs) == nb - nc == 1
