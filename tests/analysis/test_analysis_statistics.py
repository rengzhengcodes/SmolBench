"""Contracts for the design gates, the marks loader and the sizing scans.

Also for the multiplicity simulation.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import hashlib
import inspect
import json
import operator
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import chi2, norm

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
    multiplicity_sim,
    power_analysis,
    study_design,
)
from tests.fakes import raiser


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
    # The eq_R search starts at study depth and only ever advances beyond it.
    grid = multiplicity_sim.EQ_R_GRID
    assert grid[0] == study.n_replicates and list(grid) == sorted(set(grid))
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


def test_monte_carlo_main_routes_default_output_to_explicit_results_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(1, 6):
        monkeypatch.setattr(
            multiplicity_sim,
            f"part{i}",
            lambda rng, *_a, part=i: {"part": part, "draw": rng.random()},
        )
    multiplicity_sim.main(results_dir=tmp_path)
    target = tmp_path / multiplicity_sim.OUT_NAME
    assert target.exists()
    # Each part draws from its own SEED + part-number stream.
    assert json.loads(target.read_text()) == {
        f"part{i}": {
            "part": i,
            "draw": np.random.default_rng(study_design.SEED + i).random(),
        }
        for i in range(1, 6)
    }
    default = (
        inspect.signature(multiplicity_sim.main)
        .parameters["results_dir"]
        .default
    )
    assert default is study_design.RESULTS_DIR


def test_dump_creates_the_directory_and_keeps_the_checkpoint_when_a_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "results" / multiplicity_sim.OUT_NAME
    multiplicity_sim.dump({"first": 1}, target, "first")
    monkeypatch.setattr(
        multiplicity_sim.json,
        "dump",
        raiser(RuntimeError("simulated checkpoint failure")),
    )
    with pytest.raises(RuntimeError, match="simulated checkpoint failure"):
        multiplicity_sim.dump({"second": 2}, target, "second")
    assert json.loads(target.read_text()) == {"first": 1}
    assert [p.name for p in target.parent.iterdir()] == [
        target.name
    ]  # no temp file left behind


def test_part5_prices_the_trend_test_in_the_same_family_as_part4() -> None:
    alpha = multiplicity_sim.ALPHA
    part5 = multiplicity_sim.part5(np.random.default_rng(0), n_sims=200)
    assert part5["alpha_trend_studywide"] == pytest.approx(
        alpha / multiplicity_sim.N_REDUCED
    )
    assert part5["alpha_trend_only"] == pytest.approx(
        alpha / multiplicity_sim.N_LADDERS
    )
    assert part5["alpha_pairwise"] == pytest.approx(
        alpha / multiplicity_sim.N_PRIMARY
    )
    for row in part5["rows"]:
        assert "trend_studywide" in row and "trend_trend_only_family" in row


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


def test_part2_reports_every_icc_and_its_design_effect(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # main() seeds part2 from SEED + 2; the empty tmp_path keeps synced lanes
    # out.
    rng = np.random.default_rng(study_design.SEED + 2)
    out = multiplicity_sim.part2(rng, tmp_path, n_sims=200, search_sims=100)
    printed = capsys.readouterr().out
    icc_keys = [str(icc) for icc in multiplicity_sim.ICC_GRID]
    assert set(out["icc"]) == set(icc_keys)
    for icc_key, block in out["icc"].items():
        assert block["rows"] and "nulls" in block
        assert {row["icc"] for row in block["rows"]} == {float(icc_key)}
        assert f"icc={icc_key}" in printed, printed[:400]
    deffs = [out["icc"][k]["design_effect_simulated"] for k in icc_keys]
    assert all(isinstance(d, float) for d in deffs), deffs
    assert 0.8 < deffs[0] < 1.3, deffs
    assert deffs[0] < deffs[1] < deffs[2], deffs


def test_paired_marks_draws_are_pinned() -> None:
    n_sims, args = 64, (0.9, 0.8, 0.5, 64, N_REPLICATES)
    rng, reference = np.random.default_rng(7), np.random.default_rng(7)
    marks_a, marks_b = multiplicity_sim.paired_marks(*args, rng, icc=0.0)
    # icc=0 draws the two item latents only, leaving the stream where the
    # un-clustered draw does.
    z1, z2 = reference.standard_normal(
        (2, n_sims, N_REPLICATES, N_HARMONICS), dtype=np.float32
    )
    assert rng.bit_generator.state == reference.bit_generator.state
    assert np.array_equal(marks_a, z1 < norm.ppf(0.9))
    assert np.array_equal(
        marks_b, 0.5 * z1 + np.sqrt(0.75) * z2 < norm.ppf(0.8)
    )
    # Then a positive icc draws one replicate latent per arm.
    clustered = multiplicity_sim.paired_marks(
        *args, np.random.default_rng(7), icc=0.4
    )
    digest = hashlib.sha256(
        b"".join(np.packbits(marks).tobytes() for marks in clustered)
    ).hexdigest()
    assert digest[:16] == "fedea427b0724ac3"


def _within_replicate_phi(marks: np.ndarray) -> float:
    """Mean ``np.corrcoef`` over distinct item pairs.

    It is a reference independent of ``_binary_phi``.
    """
    corr = np.corrcoef(marks.reshape(-1, marks.shape[-1]).astype(float).T)
    return float(corr[np.triu_indices(marks.shape[-1], 1)].mean())


def test_icc_clusters_items_without_moving_rates_or_diluting_the_pairing() -> (
    None
):
    def draw(
        p_a: float, p_b: float, rho: float, seed: int, icc: float
    ) -> tuple[np.ndarray, np.ndarray]:
        return multiplicity_sim.paired_marks(
            p_a,
            p_b,
            rho,
            400,
            N_REPLICATES,
            np.random.default_rng(seed),
            icc=icc,
        )

    flat, clustered = (draw(0.9, 0.8, 0.5, 11, icc) for icc in (0.0, 0.4))
    assert abs(_within_replicate_phi(flat[0])) < 0.02
    assert _within_replicate_phi(clustered[0]) > 0.10
    for marks, rate in zip((*flat, *clustered), (0.9, 0.8) * 2):
        assert abs(marks.mean() - rate) < 0.01
    # The replicate latent is arm-specific: at rho=0 the arms stay uncorrelated.
    marks_a, marks_b = draw(0.9, 0.9, 0.0, 13, 0.4)
    assert (
        abs(
            np.corrcoef(
                marks_a.mean(axis=2).ravel(), marks_b.mean(axis=2).ravel()
            )[0, 1]
        )
        < 0.05
    )
    assert _within_replicate_phi(marks_a) > 0.10
    # icc keeps the requested rho; a dilution to (1 - icc) * rho = 0.36 would
    # move phi far more.
    phi_flat, phi_clustered, phi_diluted = (
        np.corrcoef(
            np.asarray(draw(0.7, 0.7, rho, seed, icc), dtype=float).reshape(
                2, -1
            )
        )[0, 1]
        for rho, seed, icc in ((0.6, 17, 0.0), (0.6, 19, 0.4), (0.36, 17, 0.0))
    )
    assert phi_flat > 0.3
    assert abs(phi_clustered - phi_flat) < 0.03
    assert phi_flat - phi_diluted > 0.1


def test_paired_powers_fast_path_and_mcnemar_inflation_under_clustering() -> (
    None
):
    args = (0.95, 0.05, 0.5, N_REPLICATES, 400)
    full, fast = (
        multiplicity_sim._paired_powers(
            *args, np.random.default_rng(11), stats=stats
        )
        for stats in (True, False)
    )
    assert full[:2] == (0.0375, 0.0875)
    assert fast == (*full[:2], None, None)
    flat, clustered = (
        multiplicity_sim._paired_powers(
            0.90,
            0.0,
            0.5,
            N_REPLICATES,
            4000,
            np.random.default_rng(17),
            stats=False,
            icc=icc,
        )[1]
        for icc in (0.0, 0.4)
    )
    assert clustered > max(flat, study_design.ALPHA_PRIMARY)


@pytest.mark.parametrize("match_rung", (0, 1))
def test_part2_searches_eq_r_from_the_first_matching_rung(
    match_rung: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_powers(
        unused_p_a: float,
        unused_delta: float,
        unused_rho: float,
        reps: int,
        *_args: object,
        stats: bool = True,
        icc: float = 0.0,
    ) -> tuple:
        """A paired gain that unpaired testing matches from `match_rung` on.

        The gain is at study depth.
        """
        del icc  # Unused: part2 passes it by keyword.
        if stats:
            return 0.50, 0.80, 0.1, 0.9
        if match_rung == 1 and reps == N_REPLICATES:
            return 0.50, 0.0, None, None
        return 0.80 - multiplicity_sim.EQ_R_TOL / 2, 0.0, None, None

    monkeypatch.setattr(multiplicity_sim, "_paired_powers", fake_powers)
    out = multiplicity_sim.part2(
        np.random.default_rng(2), tmp_path, n_sims=50, search_sims=50
    )
    for row in out["icc"]["0.0"]["rows"]:
        assert row["eq_R"] == multiplicity_sim.EQ_R_GRID[match_rung]
        assert row["eq_r_advanced"] is (match_rung == 1)


def test_study_design_effect_ignores_a_checkpoint_without_replicates(
    tmp_path: Path,
) -> None:
    (tmp_path / multiplicity_sim.OUT_NAME).write_text("{}", encoding="utf-8")
    assert multiplicity_sim.study_design_effect(tmp_path) is None


def test_study_design_effect_refuses_a_tree_too_thin_to_measure(
    tmp_path: Path,
) -> None:
    build_tree(tmp_path, depth=2)
    with pytest.raises(SystemExit, match=f"{tmp_path} has a measurable"):
        multiplicity_sim.study_design_effect(tmp_path)


@pytest.mark.parametrize(
    "part, kwargs, digest",
    [
        ("part1", {"n_sims": 400, "step": 0.02}, "cd362c459124c474"),
        (
            "part2",
            {"n_sims": 100, "search_sims": 50, "null_sims": 200},
            "33538ca5dc1d825d",
        ),
        ("part3", {"n_sims": 400, "chunk": 200}, "f650893f54c10e40"),
        ("part4", {"n_sims": 60}, "2c7420db58f3bff3"),
        ("part5", {"n_sims": 300}, "db3768ec3c04a187"),
    ],
)
def test_simulation_numbers_are_pinned(
    part: str, kwargs: dict, digest: str, tmp_path: Path
) -> None:
    """Each part's whole result at a fixed seed.

    The pinned result is taken from the code the multiplicity plan was chosen
    with.
    """
    if part == "part2":
        kwargs = {"results_dir": tmp_path, **kwargs}
    out = getattr(multiplicity_sim, part)(
        np.random.default_rng(int(part[-1])), **kwargs
    )
    # Six decimals: the draws and counts are exact, a mean's last bits depend
    # on the CPU.
    rounded = json.loads(
        json.dumps(out, default=float), parse_float=lambda x: round(float(x), 6)
    )
    text = json.dumps(rounded, sort_keys=True)
    assert hashlib.sha256(text.encode()).hexdigest()[:16] == digest, text
