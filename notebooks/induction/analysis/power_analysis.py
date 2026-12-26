"""Power analysis for the harmonic-stratified family-ladder study.

Tier-2 ladder contrasts require their family's omnibus gate; Tier 3 uses rank-1
BH sizing. Rates shrink toward condition means because sparse pilot harmonics
can degenerate.

Every sizing here powers the pre-registered harmonic-stratified CMH test on
independent per-harmonic Bernoulli streams. The study's PRIMARY inference is the
exact seed-level sign-flip (`study_design.signflip_exact_p`), whose power
depends on within-seed dependence a one-replicate pilot cannot estimate; these
tables are therefore the pre-registration sizing check and a descriptive
sensitivity analysis, not a power statement about the sign-flip test.
"""

import functools
import sys
import warnings
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Optional

import numpy as np
import statsmodels.api as sm
from scipy.stats import fisher_exact, norm
from statsmodels.tools.sm_exceptions import PerfectSeparationWarning

# The sibling scripts import each other by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The path line above must run before a sibling is imported.
# pylint: disable=wrong-import-position
from study_design import (
    ALPHA,
    ALPHA_OMNIBUS,
    ALPHA_PRIMARY,
    ALPHA_SECONDARY,
    BASE_SEED,
    EQUIVALENCE_DELTAS,
    FAMILIES,
    INFOS,
    MODELS,
    N_FAMILIES,
    N_HARMONICS,
    N_INFOS,
    N_LADDER_CONTRASTS,
    N_PRIMARY,
    N_REPLICATES,
    N_RUNGS,
    N_SECONDARY,
    POWER_TARGETS,
    Q_SECONDARY,
    RESULTS_DIR,
    SEED,
    CellKey,
    Contrast,
    build_primary_contrasts,
    build_secondary_contrasts,
    cmh_stat,
    gcmh_stat,
    load_marks,
    reject_rate,
)

# pylint: enable=wrong-import-position

N_SIMS = 10_000  # Monte Carlo SE of a power estimate <= 0.005.
#: 200 keeps two GLM passes affordable (worst-case MC SE 0.035).
N_SIMS_OMNIBUS_DIAGNOSTIC = 200
#: Search ceiling only: still-unpowered contrasts are censored, not sized.
MAX_REPLICATES = 200
#: R(80%) above which a PRIMARY contrast is reported as a near tie; a report
#: grouping, not an inferential threshold (saturated rates give R=1).
NEAR_TIE_R = 20
#: c in p_k = (y_k + c*p_bar)/(1+c); c=1 pulls a one-replicate rate halfway to
#: its mean.
SHRINKAGE = 1.0
#: The power every recommendation and TOST search aims at, and its printed form.
SIZING_TARGET = POWER_TARGETS[0]
SIZING_PCT = f"{SIZING_TARGET:.0%}"

# Degrees of freedom of the model-by-info interaction diagnostic.
DF_INTERACTION = (len(MODELS) - 1) * (N_INFOS - 1)

#: One length-`N_HARMONICS` vector per ``(model tag, info)`` cell: pilot marks
#: or per-harmonic rates.
CellVectors = dict[CellKey, np.ndarray]


def load_outcomes(results_dir: Path = RESULTS_DIR) -> CellVectors:
    """Return `N_HARMONICS` 0/1 pilot outcomes per ``(model, info)`` cell.

    Only ``Mark.score`` is read: a harmonic counts as a success when its score
    is 1.

    Args:
        results_dir: Local results tree in the ``rep_<seed>.yaml`` layout.

    Raises:
        SystemExit: If a pilot replicate is missing or does not have
            `N_HARMONICS` marks.
    """
    pilot = load_marks(results_dir, only_seed=BASE_SEED)
    return {
        cell: reps[BASE_SEED].astype(float)
        for cell, reps in pilot.correct.items()
    }


def shrunk_rates(y: np.ndarray) -> np.ndarray:
    """Per-harmonic rates shrunk toward the condition mean."""
    return (y + SHRINKAGE * y.mean()) / (1.0 + SHRINKAGE)


#: Power target -> smallest R from which power stays at or above it; ``None``
#: when the target is not sustained within `MAX_REPLICATES`.
_Needed = Mapping[float, Optional[int]]


def _cumulative_successes(
    rng: np.random.Generator, rates: np.ndarray, n_sims: int
) -> np.ndarray:
    """Return cumulative successes of one Bernoulli stream per harmonic.

    Each stream is `MAX_REPLICATES` long.

    Returns:
        Cumulative successes shaped ``(n_sims, MAX_REPLICATES, rates.size)``.
    """
    trials = (
        rng.random((n_sims, MAX_REPLICATES, rates.size), dtype=np.float32)
        < rates
    )
    return np.cumsum(trials, axis=1, dtype=np.int16)


@functools.lru_cache(maxsize=None)
def replicates_needed(
    rates_a: tuple[float, ...],
    rates_b: tuple[float, ...],
    alpha: float = ALPHA_PRIMARY,
) -> _Needed:
    """Return the smallest sustained replicate count for each power target.

    Memoized on the rate tuples (hence tuples, not arrays) and seeded per scan,
    so cache hits and recomputations agree; the mapping is read-only because
    the cache hands every caller the same object. Common random numbers: the
    R-replicate design is the first R trials of one `MAX_REPLICATES`-long
    Bernoulli stream per harmonic and arm, so successive R share their noise and
    sampling error cannot reorder neighbouring R. Each target's R is the
    `_sustained_crossing`, so the maximum over contrasts powers every contrast
    at that R.

    Args:
        alpha: Per-test significance threshold.

    Raises:
        ValueError: If `rates_a` and `rates_b` differ in length.
    """
    if len(rates_a) != len(rates_b):
        raise ValueError(
            f"rates_a and rates_b must have the same length, got "
            f"{len(rates_a)} and {len(rates_b)}"
        )
    rng = np.random.default_rng(SEED)
    cum_a = _cumulative_successes(rng, np.asarray(rates_a), N_SIMS)
    cum_b = _cumulative_successes(rng, np.asarray(rates_b), N_SIMS)
    curve: dict[int, float] = {}
    for n_reps in range(1, MAX_REPLICATES + 1):
        stat = cmh_stat(
            cum_a[:, n_reps - 1].astype(np.int64),
            cum_b[:, n_reps - 1].astype(np.int64),
            n_reps,
        )
        curve[n_reps] = reject_rate(stat, alpha, 1)
    return MappingProxyType(
        {t: _sustained_crossing(curve, t) for t in POWER_TARGETS}
    )


def _sustained_crossing(
    curve: dict[int, float], target: float
) -> Optional[int]:
    """Return the smallest R from which `curve` stays at or above `target`.

    A first noisy crossing could dip back below the target at a larger R set by
    another contrast; the sustained crossing cannot.

    Args:
        curve: Power at each R in ``1..MAX_REPLICATES``.

    Returns:
        Smallest sustaining R, or ``None`` when `curve` ends below `target`.
    """
    below = [n_reps for n_reps, power in curve.items() if power < target]
    needed = 1 + max(below, default=0)
    return needed if needed <= MAX_REPLICATES else None


def fisher_check(
    rates_a: np.ndarray,
    rates_b: np.ndarray,
    n_reps: int,
    rng: np.random.Generator,
) -> float:
    """Cross-check power with pooled two-sided Fisher tests.

    Each distinct count pair is tested once to limit SciPy calls.

    Args:
        n_reps: Replicates per harmonic.

    Returns:
        Fraction of `N_SIMS` simulations rejecting at `ALPHA_PRIMARY`.
    """
    total = n_reps * N_HARMONICS
    succ_a = rng.binomial(n_reps, rates_a, size=(N_SIMS, rates_a.size)).sum(
        axis=1
    )
    succ_b = rng.binomial(n_reps, rates_b, size=(N_SIMS, rates_b.size)).sum(
        axis=1
    )
    pairs, counts = np.unique(
        np.column_stack([succ_a, succ_b]), axis=0, return_counts=True
    )
    rejected = [
        fisher_exact([[ka, total - ka], [kb, total - kb]])[1] <= ALPHA_PRIMARY
        for ka, kb in pairs
    ]
    return float(counts[rejected].sum() / N_SIMS)


def _equivalence_power_curve(
    common: np.ndarray,
    delta: float,
    rng: np.random.Generator,
    alpha: float,
    n_sims: int,
) -> dict[int, float]:
    """Estimate nested Agresti–Caffo equivalence power at every replicate count.

    Args:
        common: Per-harmonic rates both arms are simulated at.
        delta: Equivalence margin.
        alpha: One-sided test significance threshold.

    Returns:
        Power at each R in ``1..MAX_REPLICATES``.
    """
    z = norm.isf(alpha)
    cum_a = _cumulative_successes(rng, common, n_sims)
    cum_b = _cumulative_successes(rng, common, n_sims)
    # Adjusted trials at every R; the successes are pooled over harmonics to
    # match, which leaves shape ``(n_sims, MAX_REPLICATES)``.
    n = np.arange(1, MAX_REPLICATES + 1) * N_HARMONICS + 2
    adj_a = (cum_a.sum(axis=2, dtype=np.int64) + 1) / n
    adj_b = (cum_b.sum(axis=2, dtype=np.int64) + 1) / n
    diff = adj_a - adj_b
    se = np.sqrt(adj_a * (1 - adj_a) / n + adj_b * (1 - adj_b) / n)
    power = ((diff + z * se < delta) & (diff - z * se > -delta)).mean(axis=0)
    return dict(zip(range(1, MAX_REPLICATES + 1), power.tolist()))


def equivalence_replicates(
    rates_a: np.ndarray,
    rates_b: np.ndarray,
    delta: float,
    rng: np.random.Generator,
    alpha: float = ALPHA,
    n_sims: int = N_SIMS,
) -> Optional[int]:
    """Find the smallest R for TOST equivalence power at `SIZING_TARGET`.

    Simulate both arms at their mean because this tests a true tie.
    The interval is Agresti–Caffo: one success and one failure are added to each
    arm, and both the centre and the standard error use those adjusted
    proportions, so a saturated arm never yields a zero-width interval.
    Power uses common random numbers across nested replicate counts and the
    `_sustained_crossing` of `SIZING_TARGET`.

    Args:
        delta: Equivalence margin.
        alpha: One-sided test significance threshold.

    Returns:
        Smallest replicate count reaching the requested power, or ``None``.
    """
    common = (rates_a + rates_b) / 2.0
    curve = _equivalence_power_curve(common, delta, rng, alpha, n_sims)
    return _sustained_crossing(curve, SIZING_TARGET)


def omnibus_power(
    rates: CellVectors, family: str, n_reps: int, rng: np.random.Generator
) -> float:
    """Estimate a family's Tier-1 omnibus-gate power.

    Use uniform trials across rungs and strata because generalized CMH requires
    it.

    Args:
        rates: Shrunk-toward-mean rates keyed like `load_outcomes`'s return
            value.
        n_reps: Replicates per rung and stratum.

    Returns:
        Estimated omnibus-gate rejection fraction over `N_SIMS` simulations.
    """
    rungs = FAMILIES[family]
    # (N_RUNGS, K) with the K strata ordered info-major, harmonic-minor.
    cell_rates = np.array(
        [
            np.concatenate([rates[(rung, info)] for info in INFOS])
            for rung in rungs
        ]
    )
    succ = rng.binomial(n_reps, cell_rates, size=(N_SIMS, *cell_rates.shape))
    return reject_rate(gcmh_stat(succ, n_reps), ALPHA_OMNIBUS, N_RUNGS - 1)


def omnibus_interaction_power(rates: CellVectors, n_reps: int) -> float:
    """Estimate model-by-information interaction power.

    The ``DF_INTERACTION``-df test is diagnostic, not a gate. It is a likelihood
    ratio (deviance) test, not a Wald test, because separation is the norm here:
    a ceiling cell shrinks to exactly 1.0, so the interaction fit puts that cell
    at 1.0 with a divergent coefficient. The deviance still converges, so every
    simulation counts; statsmodels 0.14 fits such a model with a finite llf.

    Args:
        n_reps: Replicates per cell.

    Returns:
        Rejection fraction over `N_SIMS_OMNIBUS_DIAGNOSTIC` simulations.
    """
    # Isolate diagnostic draws from sizing draws.
    rng = np.random.default_rng(SEED + 1)
    # Dummy-coded designs, fixed across simulations: one row per cell,
    # model-major and harmonic-minor; dropping column 0 of each block makes
    # level 0 the reference.
    cells = [
        (m, i, k) for m in MODELS for i in INFOS for k in range(N_HARMONICS)
    ]
    m_idx, i_idx, k_idx = np.array(
        [(MODELS.index(m), INFOS.index(i), k) for m, i, k in cells]
    ).T
    model = np.eye(len(MODELS))[m_idx, 1:]
    info = np.eye(N_INFOS)[i_idx, 1:]
    harmonic = np.eye(N_HARMONICS)[k_idx, 1:]
    x_null = np.column_stack([np.ones(m_idx.size), model, info, harmonic])
    model_by_info = (model[:, :, None] * info[:, None, :]).reshape(
        m_idx.size, -1
    )
    x_full = np.column_stack([x_null, model_by_info])
    df_extra = x_full.shape[1] - x_null.shape[1]
    if df_extra != DF_INTERACTION:
        raise RuntimeError(
            f"interaction design gained {df_extra} df, expected "
            f"DF_INTERACTION={DF_INTERACTION}"
        )
    cell_rates = np.array([rates[(m, i)][k] for m, i, k in cells])

    lr = []
    for _ in range(N_SIMS_OMNIBUS_DIAGNOSTIC):
        succ = rng.binomial(n_reps, cell_rates)
        endog = np.column_stack([succ, n_reps - succ])
        # A fully separated draw only warns (once per IRLS step, hundreds per
        # sim) and still fits with a finite llf; nothing here raises.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", PerfectSeparationWarning)
            llf_null, llf_full = (
                sm.GLM(endog, x, family=sm.families.Binomial()).fit().llf
                for x in (x_null, x_full)
            )
        lr.append(2 * (llf_full - llf_null))
    return reject_rate(np.array(lr), ALPHA, df_extra)


#: A `Contrast` with its R per power target under the shrunk, then the pooled,
#: rates.
_SizingResult = tuple[str, CellKey, CellKey, _Needed, _Needed]


def _compute_sizing_results(
    contrasts: list[Contrast],
    rates: CellVectors,
    pooled: CellVectors,
    alpha: float,
) -> list[_SizingResult]:
    """Return per-contrast sizes under shrunk and pooled rates, in input order.

    Args:
        rates: Shrunk-toward-mean rates keyed by ``(model, info)`` cell.
        pooled: Condition-mean-only rates keyed the same way.
        alpha: Per-test significance threshold.
    """
    return [
        (
            name,
            key_a,
            key_b,
            replicates_needed(tuple(rates[key_a]), tuple(rates[key_b]), alpha),
            replicates_needed(
                tuple(pooled[key_a]), tuple(pooled[key_b]), alpha
            ),
        )
        for name, key_a, key_b in contrasts
    ]


def fmt_r(r: Optional[int]) -> str:
    """Format a replicate count.

    ``None`` means the scan cap was reached short of the target.
    """
    return f">{MAX_REPLICATES}" if r is None else str(r)


def _print_sizing_table(
    rows: list[_SizingResult],
    outcomes: CellVectors,
    captions: Mapping[int, str],
) -> None:
    """Print the sizing column header, then one line per contrast.

    Args:
        outcomes: Pilot 0/1 marks keyed by ``(model, info)`` cell, for the
            rates column.
        captions: Row index -> caption printed above that row, or after the
            last row when there are fewer.
    """
    label_w = max(len(name) for name, *_ in rows)
    header = (
        f"{"contrast":{label_w}s} {"rates":13s} "
        f"{f"R({SIZING_PCT})":>7s} {f"R({POWER_TARGETS[1]:.0%})":>7s} "
        f"{f"R{SIZING_PCT} pooled":>11s} {"extra questions":>15s}"
    )
    print(f"{header}\n{"-" * len(header)}")
    for i, row in enumerate(rows):
        if i in captions:
            print(captions[i])
        name, key_a, key_b, needed, needed_pooled = row
        r80, r90 = needed[SIZING_TARGET], needed[POWER_TARGETS[1]]
        # Questions beyond the pilot run: (R - 1) more runs of N_HARMONICS each.
        extra = "n/a" if r80 is None else str((r80 - 1) * N_HARMONICS)
        obs = f"{outcomes[key_a].mean():.2f} vs {outcomes[key_b].mean():.2f}"
        print(
            f"{name:{label_w}s} {obs:13s} {fmt_r(r80):>7s} {fmt_r(r90):>7s} "
            f"{fmt_r(needed_pooled[SIZING_TARGET]):>11s} {extra:>15s}"
        )
    for i, caption in captions.items():
        if i >= len(rows):
            print(caption)
    print()


def render_observed_accuracy(outcomes: CellVectors) -> None:
    """Print observed pilot accuracy by family, model, and information type."""
    print(
        f"Observed accuracy (n={N_HARMONICS}, one question per harmonic "
        f"k=1..{N_HARMONICS}; {len(MODELS)} models x {N_INFOS} infos):"
    )
    for family, rungs in FAMILIES.items():
        print(f"  {family}:")
        for model in rungs:
            row = "  ".join(
                f"{info}={outcomes[(model, info)].mean():.3f}" for info in INFOS
            )
            print(f"    {model:14s} {row}")
    print()


def render_design_banner() -> None:
    """Print the design banner.

    It gives the contrast tiers, their thresholds, and the sizing assumptions.
    """
    print(
        f"Design: three pre-registered contrast tiers over the "
        f"{N_FAMILIES}-family x {N_RUNGS}-rung "
        f"({len(MODELS)}-model) scaling grid (see module docstring):\n"
        f"  Tier 1 (family omnibus gates):  {N_FAMILIES} tests, "
        f"alpha = {ALPHA}/{N_FAMILIES} = {ALPHA_OMNIBUS:.5f} (Bonferroni)\n"
        f"  Tier 2 (PRIMARY pairwise):      {N_PRIMARY} tests, "
        f"alpha = {ALPHA}/{N_PRIMARY} = {ALPHA_PRIMARY:.6f} (Bonferroni)\n"
        f"  Tier 3 (SECONDARY pairwise):    {N_SECONDARY} tests, "
        f"Benjamini-Hochberg q = {Q_SECONDARY}, sized at the conservative "
        f"rank-1 threshold alpha = {Q_SECONDARY}/{N_SECONDARY} = "
        f"{ALPHA_SECONDARY:.6f} "
        "(an UPPER BOUND on the R BH will actually need)\n"
        f"{N_SIMS} sims per point, seed={SEED}.\n"
        "Sizing test: harmonic-stratified CMH on independent per-harmonic "
        "Bernoulli streams (the pre-registered sizing). The PRIMARY inference "
        "is the exact seed-level sign-flip (study_design.signflip_exact_p); "
        "all R figures below are descriptive sensitivity for that test, whose "
        "power also depends on within-seed dependence the R=1 pilot cannot "
        "estimate.\n"
        f"Assumed rates: per-harmonic outcomes shrunk toward condition mean "
        f"(c={SHRINKAGE}); 'pooled' column = sensitivity with "
        "condition-mean rates only.\n"
    )


def primary_contrasts_table(rates: CellVectors, pooled: CellVectors) -> dict:
    """Build PRIMARY sizing data and recommendation inputs.

    `r_star` is the smallest R that powers every contrast that is powerable
    within `MAX_REPLICATES`; `n_censored` counts the contrasts it leaves
    unpowered.

    Args:
        rates: Shrunk-rate assumption for PRIMARY sizing.
        pooled: Condition-mean-only sensitivity assumption.

    Returns:
        Dict with keys `results`, `r_star`, `n_censored`.

    Raises:
        SystemExit: If no PRIMARY contrast reaches `SIZING_TARGET` power within
            `MAX_REPLICATES`.
    """
    results = _compute_sizing_results(
        build_primary_contrasts(), rates, pooled, ALPHA_PRIMARY
    )
    needed = [n[SIZING_TARGET] for *_, n, unused_pooled in results]
    feasible = [r for r in needed if r is not None]
    if not feasible:
        raise SystemExit(
            f"No PRIMARY contrast reaches {SIZING_PCT} power within "
            f"R <= {MAX_REPLICATES}; the pilot cannot size R at all."
        )
    return {
        "results": results,
        "r_star": max(feasible),
        "n_censored": len(results) - len(feasible),
    }


def render_primary_contrasts_table(data: dict, outcomes: CellVectors) -> None:
    """Print the PRIMARY sizing table `primary_contrasts_table` returns."""
    results = data["results"]
    print(f"Tier 2 -- PRIMARY pairwise contrasts ({N_PRIMARY} tests):")
    captions = {
        0: "-- ladder contrasts (within family, across rungs) --",
        N_LADDER_CONTRASTS: (
            "\n-- info-arm contrasts (within model, across info types) --"
        ),
    }
    _print_sizing_table(results[:], outcomes, captions)


def render_omnibus_gates(rates: CellVectors, r_star: int) -> None:
    """Print each family's Tier 1 omnibus-gate power.

    The power is given at recommended R and at R=1.
    """
    print(
        "Tier 1 -- family omnibus gates: generalized CMH test "
        f"(df={N_RUNGS - 1}) of whether a family's {N_RUNGS} rungs differ at "
        f"all, stratified by harmonic x info (K={N_HARMONICS * N_INFOS}). "
        f"alpha = {ALPHA_OMNIBUS:.5f}.\n"
        "A family's omnibus gate must reject before that family's Tier-2 "
        "ladder contrasts are reported as gated (rather than ungated) -- an "
        "ungated ladder contrast risks chasing noise the family-level test "
        "says isn't there."
    )
    for family in FAMILIES:
        power_star = omnibus_power(
            rates, family, r_star, np.random.default_rng(SEED)
        )
        power_1 = omnibus_power(rates, family, 1, np.random.default_rng(SEED))
        print(
            f"  {family:8s} power(R={r_star}) = {power_star:.3f}   "
            f"power(R=1) = {power_1:.3f}"
        )
    print()


def render_secondary_contrasts_table(
    rates: CellVectors, pooled: CellVectors, outcomes: CellVectors
) -> None:
    """Print the Tier 3 SECONDARY sizing table.

    The sizes are given under the shrunk and the pooled rates.
    """
    results = _compute_sizing_results(
        build_secondary_contrasts(), rates, pooled, ALPHA_SECONDARY
    )
    print(
        f"Tier 3 -- SECONDARY pairwise contrasts ({N_SECONDARY} tests, "
        f"cross-family, size-matched, intens only):"
    )
    _print_sizing_table(results, outcomes, {})


def render_recommended_replicates(primary: dict) -> None:
    """Print the recommended-R section.

    It is printed from `primary_contrasts_table`'s result.
    """
    r_star, n_censored = primary["r_star"], primary["n_censored"]
    n_primary = len(primary["results"])
    print(
        f"Recommended replicates per condition: {r_star} -- the smallest "
        f"R at which every\n  PRIMARY contrast that is powerable within "
        f"R <= {MAX_REPLICATES} reaches {SIZING_PCT} "
        f"({n_primary - n_censored} of {n_primary}).\n"
        f"  = {r_star - 1} additional quiz runs "
        f"({(r_star - 1) * N_HARMONICS} more questions) per condition beyond "
        f"the existing pilot run."
    )
    if n_censored:
        print(
            f"  Whole-family sizing is CENSORED: {n_censored} of "
            f"{n_primary} PRIMARY contrasts never reached "
            f"{SIZING_PCT}\n  within "
            f"R <= {MAX_REPLICATES}, so no R in range powers the full family. "
            f"At R={r_star} they stay\n  underpowered and are reported as "
            f"such; the recommendation does not size them away."
        )
    else:
        print(
            f"  All {n_primary} PRIMARY contrasts reach "
            f"{SIZING_PCT} by "
            f"R={r_star}; the family is fully powered."
        )
    print(
        f"  The study itself collects R={N_REPLICATES} (study_config.toml "
        "[study].n_replicates, uniform across checkpoints); this prospective "
        "figure is the sizing check that decision was made against, not a "
        "superseding value.\n"
        "  This R powers the CMH sizing test, not the PRIMARY seed sign-flip; "
        "nine harmonics sharing a seed give R independent units, not 9R, so "
        "the sign-flip may need more replicates than shown here.\n"
        "  (Tier 3 / SECONDARY contrasts are exploratory and do not drive "
        "this recommendation -- see the Tier 3 table above for their own "
        "sizing.)\n"
    )


def render_equivalence_checks(
    primary_results: list[_SizingResult], rates: CellVectors, r_star: int
) -> None:
    """Print the Fisher cross-check and the TOST sizing.

    The cross-check is at `r_star`; the TOST sizing is for near-tie PRIMARY
    contrasts.

    Args:
        primary_results: PRIMARY sizing results in input order.
        rates: Shrunk rates keyed by model and information type.
        r_star: Replicate count for the Fisher cross-check.
    """
    label_w = max(len(name) for name, *_ in primary_results)
    print(
        f"Cross-check at R={r_star} (pooled two-sided Fisher exact, PRIMARY "
        f"alpha={ALPHA_PRIMARY:.6f}):"
    )
    for name, key_a, key_b, needed, unused_pooled in primary_results:
        if needed[SIZING_TARGET] is not None:
            p_fisher = fisher_check(
                rates[key_a], rates[key_b], r_star, np.random.default_rng(SEED)
            )
            print(f"  {name:{label_w}s} fisher power = {p_fisher:.3f}")

    near_ties = [
        (name, key_a, key_b)
        for name, key_a, key_b, needed, unused_pooled in primary_results
        if needed[SIZING_TARGET] is None or needed[SIZING_TARGET] > NEAR_TIE_R
    ]
    n_ties = len(near_ties)
    print()
    if not n_ties:
        print(
            f"No near-tie PRIMARY contrasts (all reached "
            f"{SIZING_PCT} power within "
            f"R({SIZING_PCT}) <= {NEAR_TIE_R}) -- skipping TOST equivalence "
            "sizing."
        )
        return
    # Correct the planned equivalence family.
    alpha_eq = ALPHA / n_ties
    eq_header = f"{"contrast":{label_w}s} " + " ".join(
        f"{f"R(d={d:.2f})":>10s}" for d in EQUIVALENCE_DELTAS
    )
    print(
        "Equivalence (TOST) sizing for near-tie PRIMARY contrasts, "
        f"assuming a true tie at the contrasts' mean rate (alpha="
        f"{ALPHA}/{n_ties} = {alpha_eq:.4f} per one-sided test, "
        f"Bonferroni over the {n_ties}-test family; "
        f"{SIZING_PCT} power):\n{eq_header}\n{"-" * len(eq_header)}"
    )
    for name, key_a, key_b in near_ties:
        cells = [
            equivalence_replicates(
                rates[key_a],
                rates[key_b],
                delta,
                np.random.default_rng(SEED),
                alpha=alpha_eq,
            )
            for delta in EQUIVALENCE_DELTAS
        ]
        print(
            f"{name:{label_w}s} " + " ".join(f"{fmt_r(c):>10s}" for c in cells)
        )


def render_interaction_diagnostic(rates: CellVectors, r_star: int) -> None:
    """Print `omnibus_interaction_power` at recommended R and at R=1."""
    print(
        f"\nOmnibus model x info-type interaction (logit LR test, harmonic "
        f"fixed effects, alpha={ALPHA}, df={DF_INTERACTION}, "
        f"{N_SIMS_OMNIBUS_DIAGNOSTIC} sims; design-level diagnostic, not a "
        f"gate) at R={r_star}: "
        f"power = {omnibus_interaction_power(rates, r_star):.3f}\n"
        "  ... at the current R=1: "
        f"power = {omnibus_interaction_power(rates, 1):.3f}"
    )


def main(results_dir: Path = RESULTS_DIR) -> None:
    """Run and print the family-ladder power analysis.

    Args:
        results_dir: Local results tree in the ``rep_<seed>.yaml`` layout.
    """
    outcomes = load_outcomes(results_dir)
    rates = {key: shrunk_rates(y) for key, y in outcomes.items()}
    pooled = {
        key: np.full(N_HARMONICS, y.mean()) for key, y in outcomes.items()
    }

    render_observed_accuracy(outcomes)
    render_design_banner()

    # Reuse PRIMARY results for gates and recommendation.
    primary = primary_contrasts_table(rates, pooled)
    r_star = primary["r_star"]

    render_omnibus_gates(rates, r_star)
    render_primary_contrasts_table(primary, outcomes)
    render_secondary_contrasts_table(rates, pooled, outcomes)
    render_recommended_replicates(primary)

    render_equivalence_checks(primary["results"], rates, r_star)
    render_interaction_diagnostic(rates, r_star)


if __name__ == "__main__":
    main()
