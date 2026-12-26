"""Posterior-power and bootstrap estimators for the family-ladder study.

``notebooks/statistical_analyses.ipynb`` (section 2) is the caller.
"""

from __future__ import annotations

import math
import sys
from collections import Counter
from collections.abc import Sequence
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np
from scipy.stats import binomtest, norm

# The sibling scripts import each other by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The path line above must run before a sibling is imported.
# pylint: disable=wrong-import-position
from study_design import N_HARMONICS, Contrast, cmh_unpaired_p, design_effect

# pylint: enable=wrong-import-position

MIN_R_FOR_EQUIVALENCE = 5
DEFAULT_MEI = 0.05
BOOT_TAIL_TARGET = 50
BOOT_RESAMPLE_CAP = 200000
CLUSTER_SD = 1.4
CAL_N_SIM = 4000
CAL_CLUSTER_SDS = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, CLUSTER_SD)
_BOOT_CAP_WARNED: set[float] = set()

#: Independent streams make sweep drift measure Monte-Carlo error, not seed
#: luck.
B_GRID = (1_000, 5_000, 20_000, 50_000, 100_000, 200_000, 500_000)

#: Resamples drawn per batch, which bounds peak memory.
CHUNK = 2_000

#: 0.0005 cannot change a rate printed to 3 decimals.
DRIFT_TOL = 0.0005


def build_posterior_contrasts(
    models: Sequence[str], infos: Sequence[str]
) -> list[Contrast]:
    """Return label and two condition keys of every posterior-family contrast.

    Args:
        infos: Information-arm names.
    """
    out = []
    for info in infos:
        for model_a, model_b in combinations(models, 2):
            out.append(
                (
                    f"[{info}] {model_a} vs {model_b}",
                    (model_a, info),
                    (model_b, info),
                )
            )
    for model in models:
        for info_a, info_b in combinations(infos, 2):
            out.append(
                (
                    f"[{model}] {info_a} vs {info_b}",
                    (model, info_a),
                    (model, info_b),
                )
            )
    return out


def classify(
    p: float,
    ci_lo: float,
    ci_hi: float,
    mei: float,
    r_min: int,
    alpha: float,
) -> str:
    """Return ``DECIDED``, ``EQUIVALENT``, or ``UNDECIDED`` for one contrast.

    Args:
        mei: Minimum effect of interest.
        r_min: Smaller arm's replicate count.
        alpha: Decision threshold.
    """
    if p < alpha:
        return "DECIDED"
    if ci_lo > -mei and ci_hi < mei and r_min >= MIN_R_FOR_EQUIVALENCE:
        return "EQUIVALENT"
    return "UNDECIDED"


def boot_resamples(alpha: float) -> int:
    """Derive a bootstrap count from the two-sided interval level.

    Prints a warning once per ``alpha`` value when the derived count exceeds
    ``BOOT_RESAMPLE_CAP``.

    Args:
        alpha: Two-sided interval error rate.

    Returns:
        Derived count, bounded by ``BOOT_RESAMPLE_CAP``.
    """
    tail = alpha / 2
    wanted = math.ceil(BOOT_TAIL_TARGET / tail)
    if wanted <= BOOT_RESAMPLE_CAP:
        return wanted
    if alpha not in _BOOT_CAP_WARNED:
        _BOOT_CAP_WARNED.add(alpha)
        print(
            f"WARNING: alpha={alpha:.6g} wants {wanted} resamples for "
            f"{BOOT_TAIL_TARGET} draws in each tail; capping at "
            f"{BOOT_RESAMPLE_CAP}. The interval endpoints are NOT resolved to "
            "this alpha -- at the cap only "
            f"{BOOT_RESAMPLE_CAP * tail:.3g} resamples land in the tail an "
            "endpoint is read from. Raising the cap would not fix it: see the "
            "resample sweep below, where no B on B_GRID reaches DRIFT_TOL at "
            "this alpha, and the R = 30 block-count note beside it for why."
        )
    return BOOT_RESAMPLE_CAP


def paired_diff_ci(
    a: np.ndarray,
    b: np.ndarray,
    seed_idx: np.ndarray,
    alpha: float,
    n_boot: int | None = None,
    seed: int = 0,
) -> dict[str, Any]:
    """Bootstrap the paired BCa interval of ``a - b`` over replicate blocks.

    Each arm's resampled rate is a ratio because the cell count varies with the
    block draw; differencing within a resample cancels the shared draw.

    Args:
        a: First arm's outcome marks.
        b: Second arm's outcome marks.
        seed_idx: Replicate-block index aligned with both arms.
        alpha: Two-sided interval error rate.
        n_boot: Resample count, or ``None`` to derive it from ``alpha``.
        seed: Bootstrap random seed.

    Returns:
        Dict with keys ``diff``, BCa bounds ``lo`` and ``hi``, ``se``, and the
        percentile-``fallback`` flag.
    """
    n_boot = boot_resamples(alpha) if n_boot is None else n_boot
    blocks = [seed_idx == value for value in np.unique(seed_idx)]
    succ = np.array([[a[k].sum(), b[k].sum()] for k in blocks], dtype=float)
    size = np.array([k.sum() for k in blocks], dtype=float)
    n_blocks = len(blocks)

    rng = np.random.default_rng(seed)
    star = np.empty(n_boot)
    # Chunking avoids a roughly 90-GB intermediate at 500k resamples.
    for done in range(0, n_boot, CHUNK):
        idx = rng.integers(
            0, n_blocks, size=(min(CHUNK, n_boot - done), n_blocks)
        )
        rate = succ[idx].sum(axis=1) / size[idx].sum(axis=1)[:, None]
        star[done : done + CHUNK] = rate[:, 0] - rate[:, 1]

    hat = succ.sum(axis=0) / size.sum()
    diff = float(hat[0] - hat[1])
    # The BCa acceleration jackknifes replicate blocks.
    jack = (succ.sum(axis=0) - succ) / (size.sum() - size)[:, None]
    jack = jack[:, 0] - jack[:, 1]
    tails = np.array([alpha / 2, 1 - alpha / 2])
    prop = float(np.mean(star < diff))
    fallback = not 0.0 < prop < 1.0  # z0 undefined -> plain percentiles
    if not fallback:
        z0 = norm.ppf(prop)
        dev = jack.mean() - jack
        den = 6.0 * float(np.sum(dev**2)) ** 1.5
        accel = float(np.sum(dev**3)) / den if den > 0 else 0.0
        shifted = z0 + norm.ppf(tails)
        tails = norm.cdf(z0 + shifted / (1 - accel * shifted))
    lo, hi = np.percentile(star, 100 * tails)
    se = float(star.std(ddof=1))
    return {
        "diff": diff,
        "lo": float(lo),
        "hi": float(hi),
        "se": se,
        "fallback": fallback,
    }


def verdict(
    a: np.ndarray,
    b: np.ndarray,
    seed_idx: np.ndarray,
    harm_idx: np.ndarray,
    mei: float,
    alpha: float,
) -> tuple[str, float, dict[str, Any]]:
    """Test, bound, and classify one contrast.

    The interval is the ``1 - 2 * alpha`` one, the TOST convention.

    Args:
        a: First arm's outcome marks.
        b: Second arm's outcome marks.
        seed_idx: Replicate-block index aligned with both arms.
        harm_idx: Harmonic index aligned with both arms.
        mei: Minimum effect of interest.
        alpha: Decision threshold.

    Returns:
        `classify`'s state, the unpaired CMH p-value, and `paired_diff_ci`'s
        interval.
    """
    p = cmh_unpaired_p(a, b, harm_idx)
    ci = paired_diff_ci(a, b, seed_idx, 2 * alpha)
    r_min = np.unique(seed_idx).size
    return classify(p, ci["lo"], ci["hi"], mei, r_min, alpha), p, ci


def synth(
    rate: float,
    n_seeds: int,
    gen: np.random.Generator,
    cluster_sd: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Draw flat marks and their replicate indices.

    There are `N_HARMONICS` marks per replicate.

    Args:
        rate: Success probability (baseline/median probability on the logit
            scale when ``cluster_sd > 0``).
        n_seeds: Number of replicate blocks.
        cluster_sd: Standard deviation of the replicate-level logit offset.

    Returns:
        Flat Boolean marks and aligned replicate indices.

    Raises:
        ValueError: If ``cluster_sd`` is negative or clustering is requested at
            a boundary ``rate``.
    """
    if cluster_sd < 0:
        raise ValueError(f"synth: cluster_sd must be >= 0, got {cluster_sd}")
    if cluster_sd == 0:
        marks = gen.random((n_seeds, N_HARMONICS)) < rate
    else:
        if not 0.0 < rate < 1.0:
            raise ValueError(
                "synth: clustering applies the offset on the logit scale, so "
                f"rate must be strictly inside (0, 1), got {rate}"
            )
        offset = gen.normal(0.0, cluster_sd, size=n_seeds)
        p_rep = 1.0 / (1.0 + np.exp(-(np.log(rate / (1.0 - rate)) + offset)))
        marks = gen.random((n_seeds, N_HARMONICS)) < p_rep[:, None]
    return (marks.reshape(-1), np.repeat(np.arange(n_seeds), N_HARMONICS))


def resample_sweep(
    a: np.ndarray,
    b: np.ndarray,
    seed_idx: np.ndarray,
    alpha: float,
) -> list[dict[str, float | int | None]]:
    """Measure interval-endpoint drift over the `B_GRID` resample counts.

    Args:
        a: First arm's outcome marks.
        b: Second arm's outcome marks.
        seed_idx: Replicate-block index aligned with both arms.
        alpha: Two-sided interval error rate.

    Returns:
        Dicts per grid point with keys ``B``, ``lo``, ``hi``, ``drift``
        (``None`` for the first point), and ``expected_tail``.
    """
    rows: list[dict[str, float | int | None]] = []
    for index, n_boot in enumerate(B_GRID):
        ci = paired_diff_ci(a, b, seed_idx, alpha, n_boot, 1000 + index)
        row = {"B": n_boot, "lo": ci["lo"], "hi": ci["hi"], "drift": None}
        if rows:
            row["drift"] = max(abs(row[k] - rows[-1][k]) for k in ("lo", "hi"))
        row["expected_tail"] = n_boot * alpha / 2
        rows.append(row)
    return rows


def true_null(
    cluster_sd: float,
    n_sim: int,
    *,
    r: int,
    alpha: float,
    gen: np.random.Generator,
    mei: float | None = None,
) -> dict[str, Any]:
    """Tally verdicts and the false-DECIDED rate over true-null contrasts.

    The contrasts are simulated.

    ``DECIDED`` is ``p < alpha`` alone, so without ``mei`` no interval is
    bootstrapped and every other contrast counts as ``UNDECIDED``.

    Args:
        cluster_sd: Standard deviation of the replicate-level logit offset.
        n_sim: Number of simulated contrasts.
        r: Replicate blocks per arm.
        alpha: Decision threshold.
        mei: Minimum effect of interest, or ``None`` to skip the intervals.

    Returns:
        Dict with the inputs, ``verdicts``, ``decided`` count, false-DECIDED
        ``rate``, ``median_deff`` across measurable draws, exact 95% bounds
        ``ci_lo`` and ``ci_hi``, and whether ``ci_lo > alpha`` (``inflated``).

    Raises:
        ValueError: If no draw has a measurable design effect.
    """
    harm_idx = np.tile(np.arange(N_HARMONICS), r)
    verdicts: Counter[str] = Counter()
    deffs = []
    for _ in range(n_sim):
        a, seed_idx = synth(0.5, r, gen, cluster_sd)
        b, _ = synth(0.5, r, gen, cluster_sd)
        if mei is None:
            decided = cmh_unpaired_p(a, b, harm_idx) < alpha
            verdicts["DECIDED" if decided else "UNDECIDED"] += 1
        else:
            verdicts[verdict(a, b, seed_idx, harm_idx, mei, alpha)[0]] += 1
        deffs.append(design_effect(a, b, seed_idx, harm_idx))
    measurable = [deff for deff in deffs if deff is not None]
    if not measurable:
        raise ValueError(
            f"true_null: design_effect returned None for all {n_sim} draws at "
            f"cluster_sd={cluster_sd}, so the clustering this cell claims to "
            "measure cannot be verified"
        )
    n_decided = verdicts["DECIDED"]
    interval = binomtest(n_decided, n_sim).proportion_ci(0.95, method="exact")
    return {
        "cluster_sd": cluster_sd,
        "r": r,
        "alpha": alpha,
        "n_sim": n_sim,
        "verdicts": verdicts,
        "decided": n_decided,
        "rate": n_decided / n_sim,
        "median_deff": float(np.median(measurable)),
        "ci_lo": interval.low,
        "ci_hi": interval.high,
        "inflated": interval.low > alpha,
    }
