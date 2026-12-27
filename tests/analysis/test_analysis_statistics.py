"""Contracts for the design gates, the marks loader and the sizing scans."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import operator
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import chi2

from smolbench.common import study_config
from smolbench.io.result_files import read_marks, write_marks
from tests.analysis._trees import (
    FIRST_CELL,
    INFOS,
    MODELS,
    N_HARMONICS,
    N_PRIMARY,
    N_REPLICATES,
    build_tree,
    power_analysis,
    study_design,
)


def test_design_comes_from_the_study_config() -> None:
    config = study_config.load_study_config()
    study, analysis = config.study, config.analysis
    assert study_design.MODELS == tuple(
        study_config.tag_for(key) for key in study_config.roster_keys()
    )
    assert study_design.FAMILIES == {
        family: tuple(study_config.tag_for(key) for key in rungs)
        for family, rungs in config.roster.families.items()
    }
    assert (N_REPLICATES, study_design.BASE_SEED) == (
        study.n_replicates,
        study.base_seed,
    )
    assert (N_HARMONICS, study_design.N_RUNGS) == (
        study.n_harmonics,
        config.roster.n_rungs,
    )
    assert (study_design.SEED, study_design.ALPHA) == (
        analysis.seed,
        analysis.alpha,
    )
    assert study_design.POWER_TARGETS == analysis.power_targets
    assert study_design.EQUIVALENCE_DELTAS == analysis.equivalence_deltas
    # The contrast counts are the denominators the thresholds are priced at.
    assert len(study_design.build_primary_contrasts()) == N_PRIMARY == 210
    assert (
        len(study_design.build_secondary_contrasts())
        == study_design.N_SECONDARY
        == 63
    )
    assert study_design.ALPHA_PRIMARY == analysis.alpha / 210
    assert study_design.ALPHA_SECONDARY == analysis.alpha / 63
    assert study_design.ALPHA_OMNIBUS == analysis.alpha / 7


def test_load_marks_rejects_an_extra_seed_and_a_partial_replicate(
    tmp_path: Path,
) -> None:
    build_tree(tmp_path, depth=2)
    cell_dir = tmp_path / "_".join(FIRST_CELL)
    path = cell_dir / "rep_0.yaml"
    shutil.copyfile(
        path, cell_dir / "rep_bogus.yaml"
    )  # an unparsable filename is skipped
    assert sorted(study_design.load_marks(tmp_path).correct[FIRST_CELL]) == [
        0,
        1,
    ]
    extra = path.rename(cell_dir / f"rep_{N_REPLICATES}.yaml")
    with pytest.raises(SystemExit, match=str(N_REPLICATES)):
        study_design.load_marks(tmp_path)
    extra.rename(path)
    marks = read_marks(path)
    write_marks(replace(marks, marks=marks.marks[:-1]), path)
    with pytest.raises(SystemExit, match=rf"{path}.*{N_HARMONICS}"):
        study_design.load_marks(tmp_path)


def test_the_pilot_loader_reads_only_the_base_seed(tmp_path: Path) -> None:
    build_tree(tmp_path, depth=2)
    cell_dir = tmp_path / "_".join(FIRST_CELL)
    (cell_dir / "rep_1.yaml").write_text(
        "not a replicate"
    )  # beyond the pilot: never opened
    outcomes = power_analysis.load_outcomes(tmp_path)
    assert list(outcomes) == [
        (model, info) for model in MODELS for info in INFOS
    ]
    expected = [
        float(mark.score == 1)
        for mark in read_marks(cell_dir / "rep_0.yaml").marks
    ]
    assert (
        outcomes[FIRST_CELL].tolist() == expected
        and outcomes[FIRST_CELL].dtype == float
    )
    (cell_dir / "rep_0.yaml").unlink()
    with pytest.raises(SystemExit, match="with seed 0"):
        power_analysis.load_outcomes(tmp_path)


def test_aligned_pairs_cells_on_their_common_seeds() -> None:
    key_a, key_b, key_c = ("a", "intens"), ("b", "intens"), ("c", "intens")
    gen = np.random.default_rng(1)
    cells = {
        key: {seed: gen.random(N_HARMONICS) < 0.5 for seed in seeds}
        for key, seeds in (
            (key_a, (0, 1, 2)),
            (key_b, (1, 2, 3)),
            (key_c, (4,)),
        )
    }
    marks = study_design.CellMarks(cells, {})
    a, b, seed_idx, harm_idx = study_design.aligned(marks, key_a, key_b)
    assert a.tolist() == [*cells[key_a][1], *cells[key_a][2]]
    assert b.tolist() == [*cells[key_b][1], *cells[key_b][2]]
    assert seed_idx.tolist() == [0] * N_HARMONICS + [1] * N_HARMONICS
    assert harm_idx.tolist() == [*range(N_HARMONICS)] * 2
    row = study_design.labeled_rows(marks, [("x", key_a, key_b)])[0]
    assert (row["seeds"], row["n"], row["de"]) == (
        [1, 2],
        2 * N_HARMONICS,
        None,
    )  # two seeds: unmeasurable
    with pytest.raises(SystemExit, match="No common seeds"):
        study_design.aligned(marks, key_a, key_c)


def test_replicates_needed_is_memoized_on_its_rate_vectors() -> None:
    power_analysis.replicates_needed.cache_clear()
    a, b = np.full(N_HARMONICS, 0.9), np.full(N_HARMONICS, 0.5)
    first = power_analysis.replicates_needed(tuple(a), tuple(b))
    assert (
        power_analysis.replicates_needed(tuple(a.copy()), tuple(b.copy()))
        == first
    )
    # methodcaller: pylint takes a direct cache_info() for a call of the
    # function.
    info = operator.methodcaller("cache_info")(power_analysis.replicates_needed)
    assert info.hits == 1 and info.misses == 1, info


def test_sizing_answers_are_pinned() -> None:
    """R(80%), R(90%), TOST R, Fisher and gate power at the study seed.

    The values are as the procedure was sized with.
    """
    pilot_a = power_analysis.shrunk_rates(
        np.array([1, 1, 0, 1, 1, 1, 0, 1, 1.0])
    )
    pilot_b = power_analysis.shrunk_rates(
        np.array([1, 0, 0, 1, 0, 1, 0, 1, 0.0])
    )
    flat_a, flat_b = (0.75,) * 9, (0.55,) * 9
    for rates_a, rates_b, alpha, expected in (
        (flat_a, flat_b, study_design.ALPHA_PRIMARY, (27, 33)),
        (flat_a, flat_b, study_design.ALPHA_SECONDARY, (24, 29)),
        (tuple(pilot_a), tuple(pilot_b), study_design.ALPHA_PRIMARY, (9, 10)),
        ((1.0,) * 9, (0.5,) * 9, study_design.ALPHA_PRIMARY, (4, 4)),
        ((0.70,) * 9, (0.68,) * 9, study_design.ALPHA_PRIMARY, (None, None)),
    ):
        needed = power_analysis.replicates_needed(rates_a, rates_b, alpha)
        assert needed == dict(zip((0.8, 0.9), expected)), (
            rates_a,
            rates_b,
            alpha,
        )

    def rng() -> np.random.Generator:
        return np.random.default_rng(study_design.SEED)

    assert [
        [
            power_analysis.equivalence_replicates(
                np.full(9, a), np.full(9, b), delta, rng(), alpha=0.05 / 3
            )
            for delta in study_design.EQUIVALENCE_DELTAS
        ]
        for a, b in ((0.9, 0.86), (1.0, 1.0), (0.6, 0.6))
    ] == [[28, 13, 8], [4, 2, 2], [62, 28, 15]]
    assert power_analysis.fisher_check(pilot_a, pilot_b, 20, rng()) == 0.9996
    family, rungs = next(iter(study_design.FAMILIES.items()))
    rates = {
        (rung, info): np.full(9, 0.6 + 0.1 * i)
        for i, rung in enumerate(rungs)
        for info in INFOS
    }
    assert power_analysis.omnibus_power(rates, family, 3, rng()) == 0.5968


def test_replicates_needed_uses_common_random_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every R reads a prefix of the same two nested Bernoulli streams.

    There is one stream per arm.
    """
    streams, curves = [], []
    draw, cross = (
        power_analysis._cumulative_successes,
        power_analysis._sustained_crossing,
    )
    monkeypatch.setattr(
        power_analysis,
        "_cumulative_successes",
        lambda *args: streams.append(draw(*args)) or streams[-1],
    )
    monkeypatch.setattr(
        power_analysis,
        "_sustained_crossing",
        lambda curve, target: curves.append(curve) or cross(curve, target),
    )
    power_analysis.replicates_needed.cache_clear()
    rates_a, rates_b = (0.75,) * N_HARMONICS, (0.55,) * N_HARMONICS
    needed = power_analysis.replicates_needed(rates_a, rates_b)
    reference = np.random.default_rng(study_design.SEED)
    shape = (power_analysis.N_SIMS, power_analysis.MAX_REPLICATES, N_HARMONICS)
    # Strict: two draws in all, not fresh ones per R.
    for cum, rate in zip(streams, (0.75, 0.55), strict=True):
        assert np.array_equal(
            cum,
            np.cumsum(reference.random(shape, dtype=np.float32) < rate, axis=1),
        )
    curve = curves[0]
    assert list(curve) == list(range(1, power_analysis.MAX_REPLICATES + 1))
    crit = chi2.isf(study_design.ALPHA_PRIMARY, df=1)
    for r in (1, 5, N_REPLICATES, power_analysis.MAX_REPLICATES):
        stat = study_design.cmh_stat(
            *(cum[:, r - 1].astype(np.int64) for cum in streams),
            r,
        )
        assert curve[r] == float((stat > crit).mean()), r
    for target, r_hit in needed.items():
        assert r_hit == 1 + max(r for r in curve if curve[r] < target)


def test_sizing_crossings_are_sustained_not_first_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def noisy(n: int) -> float:
        """First reaches 80% at R=5, but dips back below it at R=7."""
        return 0.79 if n == 7 else 0.85 if n >= 5 else 0.1

    n_sims = power_analysis.N_SIMS
    rates = np.full(N_HARMONICS, 0.5)
    monkeypatch.setattr(
        power_analysis,
        "cmh_stat",
        lambda _a, _b, n: np.where(
            np.arange(n_sims) < round(noisy(n) * n_sims), 1e6, 0.0
        ),
    )
    power_analysis.replicates_needed.cache_clear()
    try:
        needed = power_analysis.replicates_needed(tuple(rates), tuple(rates))
    finally:
        # the fake's answer must not stay cached
        power_analysis.replicates_needed.cache_clear()
    assert needed == {0.8: 8, 0.9: None}
    curve = {n: noisy(n) for n in range(1, power_analysis.MAX_REPLICATES + 1)}
    monkeypatch.setattr(
        power_analysis, "_equivalence_power_curve", lambda *_a: curve
    )
    assert (
        power_analysis.equivalence_replicates(
            rates, rates, 0.5, np.random.default_rng(0)
        )
        == 8
    )


def test_equivalence_sizing_pools_successes_and_sizes_true_ties() -> None:
    # Pooled, the Agresti-Caffo half-width at R=10 is ~0.025 < 0.05; unpooled
    # counts give ~0.08.
    curve = power_analysis._equivalence_power_curve(
        np.ones(N_HARMONICS),
        0.05,
        np.random.default_rng(0),
        study_design.ALPHA,
        200,
    )
    assert curve[10] == 1.0
    # A true tie needs more than one replicate: saturated arms still have a
    # nonzero width.
    for rate, delta, upper in ((1.0, 0.05, 10), (0.5, 0.5, 5)):
        rates = np.full(N_HARMONICS, rate)
        result = power_analysis.equivalence_replicates(
            rates, rates, delta, np.random.default_rng(0), n_sims=500
        )
        assert isinstance(result, int) and 1 < result <= upper


def test_censored_contrasts_are_counted_and_rendered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_results(contrasts: list, *_args: object) -> list:
        """Size every contrast except the first, which stays censored."""
        first, second = power_analysis.POWER_TARGETS[:2]
        return [
            (
                name,
                key_a,
                key_b,
                {first: None if i == 0 else 10 + i % 5, second: None},
                {},
            )
            for i, (name, key_a, key_b) in enumerate(contrasts)
        ]

    monkeypatch.setattr(power_analysis, "_compute_sizing_results", fake_results)
    data = power_analysis.primary_contrasts_table({}, {})
    assert len(data["results"]) == N_PRIMARY
    assert data["n_censored"] == 1
    assert data["r_star"] == 14

    def render(n_censored: int) -> str:
        primary = {
            "results": [()] * N_PRIMARY,
            "r_star": 40,
            "n_censored": n_censored,
        }
        power_analysis.render_recommended_replicates(primary)
        return capsys.readouterr().out

    out = render(3)
    assert (
        "CENSORED" in out
        and f"3 of {N_PRIMARY}" in out
        and f"{N_PRIMARY - 3} of {N_PRIMARY}" in out
    ), out
    assert "fully powered" in render(0)


@pytest.mark.filterwarnings(
    "error"
)  # separation makes statsmodels warn per IRLS step; none may escape
def test_interaction_diagnostic_is_defined_under_separation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    designs = []
    fit_glm = power_analysis.sm.GLM

    def recording_glm(endog: np.ndarray, exog: np.ndarray, **kwargs: object):
        designs.append(exog)
        return fit_glm(endog, exog, **kwargs)

    monkeypatch.setattr(power_analysis.sm, "GLM", recording_glm)
    monkeypatch.setattr(power_analysis, "N_SIMS_OMNIBUS_DIAGNOSTIC", 5)
    rates = {(m, i): np.ones(N_HARMONICS) for m in MODELS for i in INFOS}
    power = power_analysis.omnibus_interaction_power(rates, N_REPLICATES)
    assert isinstance(power, float) and 0.0 <= power <= 1.0
    # A design that lost interaction columns would only read as low power.
    null_rank, full_rank = map(np.linalg.matrix_rank, designs[:2])
    assert null_rank == len(MODELS) + len(INFOS) + N_HARMONICS - 2
    assert full_rank - null_rank == power_analysis.DF_INTERACTION
