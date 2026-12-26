"""Posterior bootstrap resolution and clustered-data behavior."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import ast
import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

from tests._paths import NOTEBOOKS, REPO_ROOT
from tests.analysis._trees import build_tree, power_analysis, study_design

# _trees puts the analysis folder on sys.path.
import posterior_power as stats  # isort: skip

STATS_NB = NOTEBOOKS / "statistical_analyses.ipynb"
N_HARM = study_design.N_HARMONICS
N_TESTS = len(
    stats.build_posterior_contrasts(study_design.MODELS, study_design.INFOS)
)
ALPHA_POSTERIOR = study_design.ALPHA / N_TESTS


def load_notebook() -> dict:
    """Parse ``statistical_analyses.ipynb``."""
    return json.loads(STATS_NB.read_text())


def cell_source(nb: dict, needle: str) -> str:
    """Return the unique cell containing `needle`.

    Indexes can silently drift.
    """
    sources = ["".join(cell["source"]) for cell in nb["cells"]]
    hits = [source for source in sources if needle in source]
    assert (
        len(hits) == 1
    ), f"expected exactly one cell containing {needle!r}, got {len(hits)}"
    return hits[0]


def run_cell(source: str, namespace: dict, cwd: Path = REPO_ROOT) -> str:
    """Execute one cell from `cwd` in `namespace`; return what it printed."""
    # dont_inherit: this file's __future__ import must not reach the cell.
    code = compile(source, str(STATS_NB), "exec", dont_inherit=True)
    sink = io.StringIO()
    with patch.object(sys, "path", list(sys.path)):
        with contextlib.chdir(cwd), contextlib.redirect_stdout(sink):
            # A notebook cell is source text that shares one namespace with the
            # other cells, so it has to be executed as such.
            exec(code, namespace)  # pylint: disable=exec-used
    return sink.getvalue()


@pytest.fixture(name="notebook_run", scope="module")
def fixture_notebook_run() -> SimpleNamespace:
    """Run every code cell in order; keep the names and the printouts.

    The cells run as saved (``RUN_HEAVY = False``).
    """
    namespace: dict = {}
    printed = {}
    for cell in load_notebook()["cells"]:
        if cell["cell_type"] == "code":
            source = "".join(cell["source"])
            printed[source] = run_cell(source, namespace)
    return SimpleNamespace(namespace=namespace, printed=printed)


@pytest.fixture(name="calibration", scope="module")
def fixture_calibration(notebook_run: SimpleNamespace) -> tuple[dict, str]:
    source = cell_source(load_notebook(), "CALIBRATED_DEFF_CEILING =")
    return notebook_run.namespace, notebook_run.printed[source]


def test_heavy_cells_are_gated_and_run_on_a_tree(
    notebook_run: SimpleNamespace, tmp_path: Path, monkeypatch: Any
) -> None:
    skipped = [
        out
        for out in notebook_run.printed.values()
        if out.startswith("skipped (RUN_HEAVY=False)")
    ]
    assert len(skipped) == 2, skipped
    build_tree(tmp_path, depth=6, rate=0.6, invalid=0.1)
    for module, name, value in (
        (stats, "BOOT_RESAMPLE_CAP", 2_000),
        (power_analysis, "N_SIMS", 200),
    ):
        monkeypatch.setattr(module, name, value)
    sized = []
    monkeypatch.setattr(
        power_analysis, "main", sized.append
    )  # the real sizing report takes minutes
    run_cell(
        cell_source(load_notebook(), "Induction replicate sizing."),
        dict(notebook_run.namespace, RUN_HEAVY=True, RESULTS_DIR=tmp_path),
    )
    assert sized == [tmp_path]
    power_analysis.replicates_needed.cache_clear()
    contrasts = stats.build_posterior_contrasts(
        study_design.MODELS[:1], study_design.INFOS
    )
    out = run_cell(
        cell_source(
            load_notebook(), "Posterior power over the collected block"
        ),
        dict(
            notebook_run.namespace,
            RUN_HEAVY=True,
            RESULTS_DIR=tmp_path,
            CONTRASTS=contrasts,
        ),
    )
    power_analysis.replicates_needed.cache_clear()
    verdicts, sizing = out.split("undecided -- replicates needed for 80% power")
    assert all(verdicts.count(label) == 1 for label, *_ in contrasts), verdicts
    assert "DECIDED 3   EQUIVALENT 0   UNDECIDED 3" in verdicts, verdicts
    rows = [
        line.split()
        for line in sizing.splitlines()[2:]
        if line.startswith(" ") and "R now" not in line
    ]
    assert len(rows) == 3 and all(row[-3] == "6" for row in rows), sizing
    limit = power_analysis.MAX_REPLICATES
    for cell in (cell for row in rows for cell in row[-2:]):
        assert cell == f">{limit}" or 1 <= int(cell) <= limit, sizing


def test_setup_refuses_to_guess_a_root_outside_a_checkout(
    tmp_path: Path,
) -> None:
    with pytest.raises(RuntimeError, match="no pyproject.toml at or above"):
        run_cell(
            cell_source(load_notebook(), "Anchor the repo"), {}, cwd=tmp_path
        )


def test_boot_resamples_follows_alpha_and_warns_once(capsys: Any) -> None:
    for alpha, expected in ((0.1, 1_000), (0.01, 10_000), (0.001, 100_000)):
        assert stats.boot_resamples(alpha) == expected, alpha
    for alpha in (0.1, 0.05, 0.01, 0.001, 0.0005):
        n_boot = stats.boot_resamples(alpha)
        if n_boot < stats.BOOT_RESAMPLE_CAP:
            assert n_boot * (alpha / 2) >= stats.BOOT_TAIL_TARGET, alpha
    capped_alpha = 2 * 0.05 / 966
    stats._BOOT_CAP_WARNED.clear()
    capsys.readouterr()
    assert stats.boot_resamples(capped_alpha) == 200_000
    warning = capsys.readouterr().out.replace(",", "").replace("_", "")
    assert "200000" in warning, warning
    assert "966000" in warning, warning
    stats.boot_resamples(
        capped_alpha
    )  # the real-data cell calls this 966 times; warn once
    assert capsys.readouterr().out == ""


def test_paired_diff_ci_uses_the_derived_count() -> None:
    a, b = np.random.default_rng(0).random((2, 6 * N_HARM)) < 0.5
    args = a, b, np.repeat(np.arange(6), N_HARM), 0.01
    assert stats.paired_diff_ci(*args) == stats.paired_diff_ci(
        *args, n_boot=stats.boot_resamples(0.01)
    )
    assert stats.paired_diff_ci(*args) != stats.paired_diff_ci(
        *args, n_boot=stats.boot_resamples(0.01) - 1
    )


def test_synth_draws_once_when_iid_and_hits_the_clustered_deff() -> None:
    # cluster_sd=0 takes one draw; extras shift the shared stream and can flip
    # EQUIVALENT.
    got, seed_idx = stats.synth(0.37, 11, np.random.default_rng(4))
    reference = np.random.default_rng(4)
    assert np.array_equal(
        got, (reference.random((11, N_HARM)) < 0.37).reshape(-1)
    )
    assert np.array_equal(seed_idx, np.repeat(np.arange(11), N_HARM))
    assert np.random.default_rng(4).random() != reference.random()

    def median_deff(sd: float) -> float:
        gen, deffs = np.random.default_rng(3), []
        for _ in range(40):
            a, seeds = stats.synth(0.5, 40, gen, sd)
            b, _ = stats.synth(0.5, 40, gen, sd)
            value = study_design.design_effect(
                a, b, seeds, np.tile(np.arange(N_HARM), 40)
            )
            if value is not None:
                deffs.append(value)
        return float(np.median(deffs))

    assert median_deff(0.0) == pytest.approx(1.0, abs=0.2)
    assert 2.5 <= median_deff(stats.CLUSTER_SD) <= 4.0, median_deff(
        stats.CLUSTER_SD
    )


def test_clustering_inflates_the_decided_rate_on_a_true_null() -> None:
    iid, clustered = (
        stats.true_null(
            sd,
            60,
            r=40,
            alpha=0.05,
            mei=0.15,
            gen=np.random.default_rng(20260904),
        )
        for sd in (0.0, stats.CLUSTER_SD)
    )
    assert sum(iid["verdicts"].values()) == 60, iid
    assert sum(clustered["verdicts"].values()) == 60, clustered
    # The diagnostic must MEASURE the clustering it reports, not assert it.
    assert iid["median_deff"] == pytest.approx(1.0, abs=0.2), iid
    assert 2.5 <= clustered["median_deff"] <= 4.0, clustered
    iid_decided = iid["verdicts"]["DECIDED"]
    assert iid_decided <= 0.10 * 60, iid
    assert clustered["verdicts"]["DECIDED"] >= 2 * max(iid_decided, 1), (
        iid,
        clustered,
    )
    assert (
        clustered["verdicts"]["EQUIVALENT"] < iid["verdicts"]["EQUIVALENT"]
    ), (iid, clustered)


def test_resample_sweep_shows_the_posterior_alpha_is_not_resolved() -> None:
    """No grid B reaches DRIFT_TOL, so cap B.

    500,000 gives 25.9 tail draws, not 50.
    """
    gen = np.random.default_rng(20260904)
    a, seed_idx = stats.synth(0.5, 30, gen)
    b, _ = stats.synth(0.5, 30, gen)
    alpha = 2 * ALPHA_POSTERIOR
    rows = stats.resample_sweep(a, b, seed_idx, alpha)
    assert [row["B"] for row in rows] == list(stats.B_GRID)
    assert rows[0]["drift"] is None, rows[0]
    drifts = [row["drift"] for row in rows[1:]]
    assert all(d is not None for d in drifts), rows
    assert max(drifts) > stats.DRIFT_TOL, drifts
    assert rows[-1]["B"] * alpha / 2 < stats.BOOT_TAIL_TARGET, rows[
        -1
    ]  # largest B under-fills the tail


def test_calibration_prints_inflation_at_study_r_and_alpha(
    calibration: tuple,
) -> None:
    namespace, out = calibration
    alpha, rows, lowered = (
        namespace["ALPHA_POSTERIOR"],
        namespace["CALIBRATION_ROWS"],
        out.lower(),
    )
    assert alpha == ALPHA_POSTERIOR
    assert namespace["STUDY_R"] == study_design.N_REPLICATES
    assert rows, "the calibration produced no rows"
    for row in rows:
        assert row["r"] == study_design.N_REPLICATES, row
        assert row["alpha"] == alpha, row
        assert row["decided"] <= row["n_sim"], row
    ceiling, study_row = namespace["CALIBRATED_DEFF_CEILING"], rows[-1]
    assert f"{ceiling:.2f}" in out, out[-1500:]
    assert f"{study_row["decided"]}/{study_row["n_sim"]}" in out, out[-1500:]
    # The detection floor, with the false DECIDEDs a nominal rung would be
    # expected to give.
    assert "detect" in lowered, out[-1500:]
    assert "expected" in lowered, out[-1500:]
    # At study deff ~3 the ceiling says DECIDED is invalid.
    assert 0.9 <= ceiling <= 2.0, ceiling
    assert study_row["median_deff"] >= 2.5, study_row
    assert ceiling < study_row["median_deff"] - 1.0, (ceiling, study_row)
    assert study_row["rate"] > 20 * alpha, (study_row, alpha)
    assert study_row["rate"] < 0.10, study_row  # still a tail, not a coin flip


def test_false_decided_rate_can_come_out_either_way() -> None:
    # 400 draws: a 200-draw ~2% control has a few-percent empty chance,
    # mimicking thin sampling.
    iid, clustered = (
        stats.true_null(
            sd,
            400,
            r=study_design.N_REPLICATES,
            alpha=ALPHA_POSTERIOR,
            gen=np.random.default_rng(20260906),
        )
        for sd in (0.0, stats.CLUSTER_SD)
    )
    assert iid["decided"] == 0, iid
    assert iid["median_deff"] == pytest.approx(1.0, abs=0.2), iid
    assert clustered["decided"] > 0, clustered
    assert clustered["rate"] > iid["rate"], (iid, clustered)


def test_notebook_text_keeps_the_calibration_beside_its_table(
    calibration: tuple,
) -> None:
    nb = load_notebook()
    # The self-test must report the clustered case, never assert it.
    source = cell_source(nb, "self-test PASSED")
    asserts = [
        ast.get_source_segment(source, n)
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Assert)
    ]
    offenders = [s for s in asserts if "cluster" in (s or "").lower()]
    assert not offenders, offenders

    sources = ["".join(c["source"]) for c in nb["cells"]]
    markdown = [
        s if c["cell_type"] == "markdown" else ""
        for c, s in zip(nb["cells"], sources)
    ]
    start = next(
        i
        for i, s in enumerate(markdown)
        if s.startswith("## Section 2 -- posterior power")
    )
    end = next(
        (
            i
            for i in range(start + 1, len(markdown))
            if markdown[i].startswith("## ")
        ),
        len(markdown),
    )
    table = next(
        i
        for i, s in enumerate(sources)
        if "Verdict distribution under clustering" in s
    )
    rate_cell = next(
        i for i, s in enumerate(sources) if "CALIBRATION_ROWS =" in s
    )
    assert start < table < rate_cell < end, (start, table, rate_cell, end)
    between = [
        i
        for i in range(table + 1, rate_cell)
        if nb["cells"][i]["cell_type"] != "markdown"
    ]
    assert (
        not between
    ), f"code cells {between} sit between the table and its calibration"

    joined = "\n".join(markdown[start:end])
    for token in (
        "design_effect",
        "multiplicity_sim",
        "B_GRID",
        "DRIFT_TOL",
        "R = 30",
    ):
        assert token in joined, f"posterior markdown never mentions {token!r}"
    for token in ("design effect", "calibrat", "valid"):
        assert (
            token in joined.lower()
        ), f"posterior markdown never mentions {token!r}"
    # The rule, not the number: reruns move hardcoded thresholds.
    literal = f"{calibration[0]["CALIBRATED_DEFF_CEILING"]:.2f}"
    assert (
        literal not in joined
    ), f"posterior markdown hardcodes the calibrated ceiling {literal}"
