"""Pre-registered induction design.

Roster, contrast tiers, correction thresholds and the batched multiplicity
corrections, the CMH/McNemar/GCMH/sign-flip kernels the tiers are evaluated
with, and the marks loader.
"""

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import combinations, product
from pathlib import Path
from typing import Optional, Union

import numpy as np
from scipy.stats import binom, chi2

from smolbench.common.paths import repo_root
from smolbench.io.results_store import LocalResultsStore, ReplicateAddress
from smolbench.common.study_config import load_study_config
from smolbench.induction.periodic import CONDITIONS

# The committed study_config.toml, the same declaration run_study.py collects
# with; each value's rationale is written beside it there.
_CONFIG = load_study_config()

SEED = _CONFIG.analysis.seed
ALPHA = _CONFIG.analysis.alpha
POWER_TARGETS = _CONFIG.analysis.power_targets
#: TOST equivalence margins.
EQUIVALENCE_DELTAS = _CONFIG.analysis.equivalence_deltas

# Analysis tags in ladder order, which is the roster's declaration order.
FAMILIES: dict[str, tuple[str, ...]] = {
    family: tuple(_CONFIG.roster.tags[key] for key in rungs)
    for family, rungs in _CONFIG.roster.families.items()
}
MODELS = tuple(rung for rungs in FAMILIES.values() for rung in rungs)

# Arm names in the order run_study collects them.
INFOS = tuple(CONDITIONS)
# Mirrors ``Experiment.results_dir``: notebooks/<study>/results is the path
# ``experiment_name`` parses into the S3 key, so it derives from the study name.
RESULTS_DIR = repo_root() / "notebooks" / "induction" / "results"
BASE_SEED = _CONFIG.study.base_seed
N_REPLICATES = _CONFIG.study.n_replicates
N_HARMONICS = _CONFIG.study.n_harmonics

N_RUNGS = _CONFIG.roster.n_rungs
N_INFOS = len(INFOS)
N_FAMILIES = len(FAMILIES)
N_LADDERS = N_FAMILIES * N_INFOS
N_LADDER_CONTRASTS = N_LADDERS * math.comb(N_RUNGS, 2)
N_INFO_CONTRASTS = len(MODELS) * math.comb(N_INFOS, 2)
N_PRIMARY = N_LADDER_CONTRASTS + N_INFO_CONTRASTS
ALPHA_PRIMARY = ALPHA / N_PRIMARY

#: BH's FDR level is the familywise level; a separate knob would need its own derivation.
Q_SECONDARY = ALPHA
N_SECONDARY = N_RUNGS * math.comb(N_FAMILIES, 2)
# Size BH contrasts at the conservative rank-1 threshold.
ALPHA_SECONDARY = Q_SECONDARY / N_SECONDARY

ALPHA_OMNIBUS = ALPHA / N_FAMILIES

#: ``(model, info)`` naming one condition lane.
CellKey = tuple[str, str]
#: ``(label, cell_a, cell_b)``: the two cells a pairwise contrast compares.
Contrast = tuple[str, CellKey, CellKey]


def mcnemar_exact_p(
    b: Union[int, np.ndarray], c: Union[int, np.ndarray]
) -> Union[float, np.ndarray]:
    """Compute two-sided exact McNemar p-values.

    Returns 1.0 when there are no discordant pairs.

    Args:
        b: First discordant count.
        c: Second discordant count.

    Returns:
        Exact two-sided conditional p-values.
    """
    nd = b + c
    # NumPy evaluates both branches.
    p = 2.0 * binom.cdf(np.minimum(b, c), np.maximum(nd, 1), 0.5)
    # Doubling the one-sided tail exceeds 1 when b == c.
    p = np.where(nd == 0, 1.0, np.clip(p, 0.0, 1.0))
    # Preserve scalar output for serialization.
    return p[()] if p.ndim == 0 else p


def cmh_stat(
    succ_a: np.ndarray, succ_b: np.ndarray, n: Union[int, np.ndarray]
) -> np.ndarray:
    """Compute the continuity-corrected 2 x 2 x K CMH statistic.

    Stratifies by harmonic; generalized CMH is distinct. Conditions require equal
    trial counts per stratum.

    Args:
        succ_a: Success counts for the first condition, shaped ``(..., K)``.
        succ_b: Success counts for the second condition, shaped ``(..., K)``.
        n: Trial count per condition and stratum.

    Returns:
        One statistic per leading batch index.
    """
    n = np.asarray(n)
    big_n = 2 * n
    m1 = succ_a + succ_b
    m0 = big_n - m1
    expect = m1 * n / big_n
    var = (n * n * m1 * m0) / (big_n * big_n * (big_n - 1))
    num = np.clip(np.abs((succ_a - expect).sum(axis=-1)) - 0.5, 0.0, None) ** 2
    denom = var.sum(axis=-1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(denom > 0, num / denom, 0.0)


def cmh_p(
    succ_a: np.ndarray, succ_b: np.ndarray, n: Union[int, np.ndarray]
) -> np.ndarray:
    """Compute the two-sided chi-square (df=1) p-value of ``cmh_stat``.

    Args:
        succ_a: Success counts for the first condition, shaped ``(..., K)``.
        succ_b: Success counts for the second condition, shaped ``(..., K)``.
        n: Trial count per condition and stratum.

    Returns:
        Two-sided chi-square (df=1) p-value per leading batch index.
    """
    return chi2.sf(cmh_stat(succ_a, succ_b, n), df=1)


def reject_rate(stat: np.ndarray, alpha: float, df: int) -> float:
    """Fraction of simulations rejecting at `alpha` on a chi-square statistic."""
    return float((stat > chi2.isf(alpha, df)).mean())


def gcmh_stat(succ: np.ndarray, n_per_stratum: int) -> np.ndarray:
    """Compute generalized-CMH statistics for ``N_RUNGS``-rung families.

    Uniform rung and stratum trials permit the fixed covariance shortcut.
    Singular batches return zero because their residual is zero.

    Args:
        succ: Success counts with shape ``(n_sims, N_RUNGS, K)``.
        n_per_stratum: Trials per rung and stratum.

    Returns:
        GCMH statistics.

    Raises:
        ValueError: If axis 1 is not length ``N_RUNGS`` or ``n_per_stratum`` is less than 1.
    """
    n_rungs = succ.shape[1]
    if n_rungs != N_RUNGS:
        raise ValueError(
            f"gcmh_stat assumes {N_RUNGS} rungs (ladder-of-{N_RUNGS} families); "
            f"got axis-1 size {n_rungs}"
        )
    if n_per_stratum < 1:
        raise ValueError(f"n_per_stratum must be >= 1, got {n_per_stratum}")
    df = n_rungs - 1

    n = float(n_per_stratum)
    total_n = n_rungs * n

    total_succ = succ.sum(axis=1)
    # Drop the redundant category.
    t_vec = (succ - (total_succ / n_rungs)[:, None, :])[:, :df, :].sum(axis=2)

    p = n / total_n
    common = total_succ * (total_n - total_succ) / (total_n - 1.0)
    shape = np.full((df, df), -p * p)
    np.fill_diagonal(shape, p * (1.0 - p))
    sigma = common.sum(axis=1)[:, None, None] * shape[None, :, :]
    # pinv: a stratum with every rung at ceiling makes sigma singular; the
    # generalized inverse keeps the Wald form defined there.
    return np.einsum("sd,sde,se->s", t_vec, np.linalg.pinv(sigma), t_vec)


def build_primary_contrasts() -> list[Contrast]:
    """Build PRIMARY ladder and information contrasts.

    Keep ladder contrasts first: the report and multiplicity_sim's PART 4 slice at that boundary.
    """
    ladders = [
        (
            f"[{family} ladder | {info}] {rung_a} vs {rung_b}",
            (rung_a, info),
            (rung_b, info),
        )
        for family, rungs in FAMILIES.items()
        for info in INFOS
        for rung_a, rung_b in combinations(rungs, 2)
    ]
    infos = [
        (f"[{model}] {info_a} vs {info_b}", (model, info_a), (model, info_b))
        for model in MODELS
        for info_a, info_b in combinations(INFOS, 2)
    ]
    return ladders + infos


def build_secondary_contrasts() -> list[Contrast]:
    """Build SECONDARY size-matched, cross-family contrasts.

    Use only ``intens`` and group by rung level.
    """
    return [
        (
            f"[rung {r} | intens] {FAMILIES[fam_a][r]} vs {FAMILIES[fam_b][r]}",
            (FAMILIES[fam_a][r], "intens"),
            (FAMILIES[fam_b][r], "intens"),
        )
        for r in range(N_RUNGS)
        for fam_a, fam_b in combinations(FAMILIES, 2)
    ]


def _stepup(ok: np.ndarray) -> np.ndarray:
    """Reject every sorted position at or below the last threshold-satisfying one.

    Args:
        ok: Threshold-satisfied mask in sorted-p order, one family per row.

    Returns:
        Rejection mask in sorted-p order.
    """
    return np.logical_or.accumulate(ok[:, ::-1], axis=1)[:, ::-1]


def _unsort(rejected: np.ndarray, order: np.ndarray) -> np.ndarray:
    """Scatter a sorted-position mask back to the input column order.

    Args:
        rejected: Rejection mask in sorted-p order.
        order: The ``np.argsort(pv, axis=1)`` indices that produced that order.

    Returns:
        Rejection mask in input column order.
    """
    out = np.zeros_like(rejected)
    np.put_along_axis(out, order, rejected, axis=1)
    return out


def apply_corrections(pv: np.ndarray, alpha: float) -> dict[str, np.ndarray]:
    """Apply Bonferroni, Holm, Hochberg, and BH corrections.

    Vectorized over rows because ``multiplicity_sim`` corrects thousands of
    simulated families per call, which ``statsmodels.stats.multitest.multipletests``
    (one family per call) cannot do at that volume;
    ``test_apply_corrections_matches_statsmodels_with_one_inclusive_boundary`` pins
    row-wise agreement.

    Args:
        pv: Two-dimensional p-value families, one family per row.
        alpha: Familywise error-rate or false-discovery-rate level.

    Returns:
        Rejection masks in the original column order.

    Raises:
        ValueError: If ``pv`` is not two-dimensional.
    """
    if pv.ndim != 2:
        raise ValueError(f"pv must be two-dimensional, got shape {pv.shape}")
    m = pv.shape[1]
    order = np.argsort(pv, axis=1)
    sortedp = np.take_along_axis(pv, order, axis=1)
    ranks = np.arange(1, m + 1)
    # Holm steps down and Hochberg steps up through the same thresholds.
    fwer_ok = sortedp <= alpha / (m - ranks + 1)
    return {
        "Bonferroni": pv <= alpha / m,
        "Holm": _unsort(np.logical_and.accumulate(fwer_ok, axis=1), order),
        "Hochberg": _unsort(_stepup(fwer_ok), order),
        "BH": _unsort(_stepup(sortedp <= alpha * ranks / m), order),
    }


@dataclass(frozen=True)
class CellMarks:
    """Two views of the parsed marks, each keyed ``(model, info)`` then seed."""

    correct: dict[CellKey, dict[int, np.ndarray]]
    valid: dict[CellKey, dict[int, np.ndarray]]


def load_marks(
    results_dir: Path = RESULTS_DIR, only_seed: Optional[int] = None
) -> CellMarks:
    """Read replicates into per-condition maps.

    Args:
        results_dir: Root of the synced ``<model>_<info>/rep_<seed>.yaml`` tree.
        only_seed: Read this replicate alone, ignoring every other seed in the lanes.

    Returns:
        Correct and valid maps for every roster cell.

    Raises:
        SystemExit: If a lane has no replicate seeds, an unexpected seed, or a
            replicate without exactly ``N_HARMONICS`` marks.
    """
    views = CellMarks({}, {})
    store = LocalResultsStore(results_dir)
    expected = set(_CONFIG.study.all_seeds)
    wanted = "" if only_seed is None else f" with seed {only_seed}"
    for model, info in product(MODELS, INFOS):
        seeds = store.list_seeds(None, model, info)
        if only_seed is not None:
            seeds = [seed for seed in seeds if seed == only_seed]
        lane = store.path(ReplicateAddress(tag=model, info=info, seed=BASE_SEED)).parent
        if not seeds:
            # Gate on seeds: missing and empty lanes both lack usable data.
            raise SystemExit(
                f"No replicates{wanted} for ({model}, {info}); no rep_{{seed}}.yaml "
                f"files in\n  {lane}\nCall "
                "InductionExperiment.harness.sync_down() first."
            )
        unexpected = sorted(set(seeds) - expected)
        if unexpected:
            raise SystemExit(
                f"Unexpected replicate seeds in {lane}: {unexpected}; "
                f"expected {min(expected)}–{max(expected)}"
            )
        cell = (model, info)
        views.correct[cell], views.valid[cell] = {}, {}
        for seed in seeds:
            addr = ReplicateAddress(tag=model, info=info, seed=seed)
            scores = [m.score for m in store.load_marks(addr).marks]
            if len(scores) != N_HARMONICS:
                raise SystemExit(
                    f"Replicate {store.path(addr)} has {len(scores)} marks, "
                    f"expected {N_HARMONICS}; collection failed"
                )
            views.correct[cell][seed] = np.array([s == 1 for s in scores])
            views.valid[cell][seed] = np.array([s is not None for s in scores])
    return views


def common_seeds(marks: CellMarks, *keys: CellKey) -> list[int]:
    """Return sorted replicate seeds present in every cell of ``keys``.

    Args:
        marks: Parsed marks from ``load_marks``.
        *keys: Cells to intersect; at least one.

    Returns:
        Seeds present in every cell, ascending.
    """
    return sorted(set.intersection(*(set(marks.correct[k]) for k in keys)))


def aligned(
    marks: CellMarks, key_a: CellKey, key_b: CellKey
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build item-matched vectors for one contrast.

    Args:
        marks: Parsed marks from ``load_marks``.
        key_a: First cell being compared.
        key_b: Second cell being compared.

    Returns:
        Matched correct marks of each arm, then seed-index and harmonic-index arrays.

    Raises:
        SystemExit: If the two cells share no replicate seed.
    """
    seeds = common_seeds(marks, key_a, key_b)
    if not seeds:
        # Empty overlap is a data failure, not a NumPy error.
        raise SystemExit(
            f"No common seeds between {key_a} and {key_b}; one lane has no "
            "usable replicates -- re-run sync_down()."
        )
    a = np.array([marks.correct[key_a][s] for s in seeds])
    b = np.array([marks.correct[key_b][s] for s in seeds])
    seed_idx, harm_idx = np.indices(a.shape)
    return a.ravel(), b.ravel(), seed_idx.ravel(), harm_idx.ravel()


def seed_diffs(a: np.ndarray, b: np.ndarray, seed_idx: np.ndarray) -> list[int]:
    """Return one arm difference per seed.

    Args:
        a: First arm's matched marks.
        b: Second arm's matched marks.
        seed_idx: Replicate index for each matched mark.

    Returns:
        Arm differences, one per unique seed.
    """
    d = a.astype(np.int64) - b.astype(np.int64)
    return [int(d[seed_idx == s].sum()) for s in np.unique(seed_idx)]


def signflip_exact_p(diffs: Iterable[int]) -> float:
    """Compute an exact seed-level two-sided sign-flip p-value.

    Seeds, not marks, are independent because harmonic items share a seed.

    Args:
        diffs: Per-seed arm differences.

    Returns:
        Exact two-sided sign-flip p-value.
    """
    diffs = [int(d) for d in diffs]
    if not diffs:
        return 1.0
    dist: dict[int, int] = {0: 1}
    for d in diffs:
        nxt: dict[int, int] = defaultdict(int)
        for total, weight in dist.items():
            nxt[total + d] += weight
            nxt[total - d] += weight
        dist = nxt
    observed = abs(sum(diffs))
    tail = sum(w for total, w in dist.items() if abs(total) >= observed)
    return tail / 2 ** len(diffs)


def cmh_unpaired_p(a: np.ndarray, b: np.ndarray, harm_idx: np.ndarray) -> float:
    """Compute continuity-corrected CMH p-value by harmonic stratum.

    Args:
        a: First arm's matched marks.
        b: Second arm's matched marks.
        harm_idx: Harmonic index for each matched mark.

    Returns:
        P-value of the continuity-corrected 2x2xK CMH test.
    """
    strata = np.unique(harm_idx)
    if strata.size == 0:
        return 1.0
    counts = np.array([(harm_idx == k).sum() for k in strata])
    succ_a = np.array([a[harm_idx == k].sum() for k in strata])
    succ_b = np.array([b[harm_idx == k].sum() for k in strata])
    return float(cmh_p(succ_a, succ_b, counts))


def design_effect(
    a: np.ndarray, b: np.ndarray, seed_idx: np.ndarray, harm_idx: np.ndarray
) -> Optional[float]:
    """Return observed over independence-assumed variance.

    Returns ``None`` for unmeasurable cases (fewer than three seeds, or
    non-finite or non-positive assumed variance) so NaNs cannot pass filters.

    Args:
        a: First arm's matched marks.
        b: Second arm's matched marks.
        seed_idx: Replicate index for each matched mark.
        harm_idx: Harmonic index for each matched mark.

    Returns:
        Observed over independence-assumed variance ratio, or ``None``.
    """
    diffs = seed_diffs(a, b, seed_idx)
    # A two-seed variance has one degree of freedom: the ratio would be noise,
    # not a measurement, so it is reported as unmeasurable.
    if len(diffs) < 3:
        return None
    observed = np.var(diffs, ddof=1)
    d = a.astype(float) - b.astype(float)
    assumed = float(np.sum([d[harm_idx == k].var(ddof=1) for k in np.unique(harm_idx)]))
    if not np.isfinite(assumed) or assumed <= 0:
        return None
    return float(observed / assumed)


def labeled_rows(marks: CellMarks, contrasts: Iterable[Contrast]) -> list[dict]:
    """Compute every paired statistic of a contrast family, one row per contrast.

    Args:
        marks: Parsed marks from ``load_marks``.
        contrasts: ``(label, key_a, key_b)`` triples as built by
            ``build_primary_contrasts``.

    Returns:
        One dict per contrast with keys ``label``, ``key_a``, ``key_b``, ``n``,
        ``acc_a``, ``acc_b``, ``b``, ``c``, ``disc``, ``seeds`` (sorted common
        seeds), ``n_seeds``, ``p_item`` (exact McNemar), ``p_unpaired``
        (harmonic-stratified CMH), ``p_cluster`` (seed sign-flip), and ``de``
        (``design_effect``).
    """
    rows = []
    for label, key_a, key_b in contrasts:
        a, b, sidx, hidx = aligned(marks, key_a, key_b)
        nb, nc = int((a & ~b).sum()), int((~a & b).sum())
        rows.append(
            {
                "label": label,
                "key_a": key_a,
                "key_b": key_b,
                "n": a.size,
                "acc_a": float(a.mean()),
                "acc_b": float(b.mean()),
                "b": nb,
                "c": nc,
                "disc": (nb + nc) / a.size,
                "seeds": common_seeds(marks, key_a, key_b),
                "n_seeds": int(np.unique(sidx).size),
                "p_item": mcnemar_exact_p(nb, nc),
                "p_unpaired": cmh_unpaired_p(a, b, hidx),
                "p_cluster": signflip_exact_p(seed_diffs(a, b, sidx)),
                "de": design_effect(a, b, sidx, hidx),
            }
        )
    return rows
