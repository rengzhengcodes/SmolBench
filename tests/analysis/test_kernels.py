"""Pin the analysis' statistical kernels.

They are pinned against brute force and reference libraries.
"""

from itertools import product

import numpy as np
import pytest
from scipy.stats import binomtest, chi2
from statsmodels.stats.contingency_tables import StratifiedTable
from statsmodels.stats.multitest import multipletests

from tests.analysis._trees import (
    N_PRIMARY,
    N_REPLICATES,
    multiplicity_sim,
    study_design,
)


def test_signflip_exact_p_matches_enumeration() -> None:
    rng = np.random.default_rng(101)
    signs = np.array(list(product((-1, 1), repeat=8)))
    for _ in range(20):
        diffs = rng.integers(-6, 7, size=8)
        expected = np.count_nonzero(
            np.abs(signs @ diffs) >= abs(diffs.sum())
        ) / len(signs)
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


def _landis_gcmh(counts: np.ndarray) -> float:
    """Landis, Heyman & Koch (1978) general-association statistic.

    It is the statistic of a (row, column, stratum) table.
    """
    n_i, n_j, _ = counts.shape
    t_vec = np.zeros((n_i - 1) * (n_j - 1))
    cov = np.zeros((t_vec.size, t_vec.size))
    for table in np.moveaxis(counts, 2, 0):
        total = table.sum()
        p, q = table.sum(axis=1) / total, table.sum(axis=0) / total
        t_vec += (table - total * np.outer(p, q))[:-1, :-1].ravel()
        v_rows = (np.diag(p) - np.outer(p, p))[:-1, :-1]
        v_cols = (np.diag(q) - np.outer(q, q))[:-1, :-1]
        cov += total**2 / (total - 1) * np.kron(v_rows, v_cols)
    return float(t_vec @ np.linalg.solve(cov, t_vec))


def test_gcmh_stat_matches_landis_form() -> None:
    rng = np.random.default_rng(303)
    for _ in range(10):
        n, k = int(rng.integers(5, 40)), int(rng.integers(2, 20))
        shape = (1, study_design.N_RUNGS, 1)
        succ = rng.binomial(
            n, rng.uniform(0.2, 0.9, size=shape), size=shape[:2] + (k,)
        )
        counts = np.stack([succ[0], n - succ[0]], axis=1)
        ours = study_design.gcmh_stat(succ, n)[0]
        assert np.isclose(ours, _landis_gcmh(counts), atol=1e-8), (ours, counts)


def test_gcmh_stat_is_calibrated_under_the_null() -> None:
    rng = np.random.default_rng(404)
    n_seeds, k, n_sims = 30, 18, 2000
    rates = rng.uniform(0.3, 0.9, size=(1, 1, k))
    succ = rng.binomial(n_seeds, rates, size=(n_sims, study_design.N_RUNGS, k))
    critical = chi2.isf(study_design.ALPHA, df=study_design.N_RUNGS - 1)
    rejected = study_design.gcmh_stat(succ, n_seeds) > critical
    assert 0.03 <= rejected.mean() <= 0.07, rejected.mean()


def test_one_exact_mcnemar_serves_every_call_site_and_matches_binomtest() -> (
    None
):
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
    assert multiplicity_sim.mcnemar_exact_p is study_design.mcnemar_exact_p


def test_trend_stat_matches_the_single_stratum_closed_form() -> None:
    """With one stratum the Mantel trend statistic is ``(N - 1) r**2``.

    This is for rung scores 1..N_RUNGS.
    """
    rng = np.random.default_rng(5)
    n = N_REPLICATES
    shape = (1, study_design.N_RUNGS, 1)
    x = np.repeat(np.arange(1, study_design.N_RUNGS + 1), n)
    for _ in range(20):
        succ = rng.binomial(n, rng.uniform(0.2, 0.9, size=shape), size=shape)
        y = np.concatenate(
            [[1] * int(s) + [0] * (n - int(s)) for s in succ[0, :, 0]]
        )
        r = np.corrcoef(x, y)[0, 1]
        ours = multiplicity_sim.trend_stat(succ, n)[0]
        assert np.isclose(ours, (x.size - 1) * r * r, atol=1e-9), (ours, succ)


def test_apply_corrections_matches_statsmodels_with_one_inclusive_boundary():
    alpha = study_design.ALPHA
    rng = np.random.default_rng(7)
    pv = np.vstack(
        [
            rng.uniform(0, 1, size=(40, 6)),
            rng.uniform(0, 0.02, size=(10, 6)),
            np.array([[0.001, 0.011, 0.021, 0.031, 0.041, 0.9]]),
        ]
    )
    got = study_design.apply_corrections(pv, alpha)
    methods = {
        "Bonferroni": "bonferroni",
        "Holm": "holm",
        "Hochberg": "simes-hochberg",
        "BH": "fdr_bh",
    }
    for name, method in methods.items():
        for row, mask in zip(pv, got[name]):
            expected = multipletests(row, alpha=alpha, method=method)[0]
            assert list(mask) == list(expected), (name, row.tolist())
    # A p-value sitting exactly on its threshold is rejected.
    m = 4
    pv = np.array(
        [
            [alpha / m, alpha / (m - 1), 0.5, 0.9],
            [alpha * 1 / m, alpha * 2 / m, alpha * 3 / m, alpha * 4 / m],
        ]
    )
    got = study_design.apply_corrections(pv, alpha)
    assert list(got["Bonferroni"][0]) == [True, False, False, False]
    assert list(got["Holm"][0]) == [True, True, False, False]
    assert list(got["Hochberg"][0]) == [True, True, False, False]
    assert list(got["BH"][1]) == [True, True, True, True]


@pytest.mark.parametrize("method", ("Holm", "Hochberg", "BH"))
def test_rejection_sets_do_not_depend_on_contrast_build_order(
    method: str,
) -> None:
    alpha = study_design.ALPHA
    rng = np.random.default_rng(7)
    tie_rng = np.random.default_rng(20260905)
    # Sign-flip floors at study and half depth, ALPHA, the primary share, and
    # tie-prone values.
    pool = np.array(
        [
            2 / 2**N_REPLICATES,
            2 / 2**16,
            1.0,
            alpha,
            alpha / N_PRIMARY,
            1e-8,
            0.5,
            0.02,
        ]
    )
    for i in range(60):
        m = int(tie_rng.integers(2, 80))
        pvals = (
            np.round(tie_rng.random(m), 2)
            if i % 3 == 0
            else tie_rng.choice(pool, size=m)
        )
        perm = rng.permutation(pvals.size)
        base, permuted = (
            study_design.apply_corrections(p[None], alpha)[method][0]
            for p in (pvals, pvals[perm])
        )
        assert np.array_equal(permuted, base[perm]), (pvals, perm)
