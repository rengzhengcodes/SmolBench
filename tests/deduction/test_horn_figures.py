"""The Horn tables and figures: ``make_figures.py`` on a results folder."""

import hashlib
import itertools
import json
import random
from statistics import fmean

import pytest

from smolbench.experiments.run_config import load_run
from smolbench.deduction.horn.cli import build_theory, write_seed
from smolbench.deduction.horn.render import ARMS, Tokenizer
from smolbench.deduction.horn.repro import check_data, seed_digest
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import _argv, write_rows

MODEL = "gemma-4-e2b"
ROWS = f"horn/rows/{MODEL}.jsonl"
SEED = "horn/prompts/m6/s0100"


@pytest.fixture(name="mf", scope="module")
def fixture_mf():
    path = "notebooks/deduction/analysis/make_figures.py"
    return load_by_path(path, "make_figures", on_path=True)


@pytest.fixture(name="data")
def fixture_data(tmp_path):
    """A results folder with one model: 4 arms x 12 seeds x 3 replicates."""
    rng = random.Random(0)
    rate = {"lem": 0.9, "pad": 0.7, "disc": 0.6, "both": 0.4}
    rows = []
    for rep, seed, arm in itertools.product(range(3), range(100, 112), ARMS):
        ok = rng.random() < rate[arm]
        scored = {
            "answer": "",
            "steps": 6,
            "route": "short",
            "reason": "",
            "ignored_lines": 0,
        }
        default = {
            **scored,
            "verdict": "success" if ok or arm == "both" else "invalid_step",
        }
        rows.append(
            {
                **scored,
                "verdict": "success" if ok else "invalid_step",
                "scoring_default": default,
                "model": MODEL,
                "spec_key": MODEL,
                "rung": "m6",
                "arm": arm,
                "seed": seed,
                "rep": rep,
                "prompt_tokens": 900,
                "completion_tokens": 2000 + 100 * ARMS.index(arm),
                "finish_reason": "stop",
                "content": "derive a(c) from f(c)\n",
                "reasoning": "",
                "scoring": "iclr",
                "source": "spot",
            }
        )
    folder = tmp_path / "data"
    body = write_rows(folder / ROWS, rows).read_bytes()
    prompts = folder / "horn" / "prompts" / "m6"
    write_seed(prompts, build_theory(100, 6), list(ARMS), Tokenizer())
    digests = {"100": seed_digest(folder / SEED)}
    sha256 = hashlib.sha256(body).hexdigest()
    manifest = {
        "files": {ROWS: {"sha256": sha256, "rows": len(rows)}},
        "prompts": {"m6": {"arms": list(ARMS), "digests": digests}},
    }
    (folder / "MANIFEST.json").write_text(json.dumps(manifest))
    return folder, rows


def test_check_data_catches_a_changed_file(data):
    folder, _ = data
    # An empty list exactly: ``None`` would also be falsy.
    problems = check_data(folder)
    assert isinstance(problems, list) and not problems
    path = folder / ROWS
    path.write_bytes(path.read_bytes() + b"\n")
    changed = f"{ROWS}: checksum differs from the MANIFEST"
    assert check_data(folder) == [changed]
    (folder / SEED / "pad" / "prompt.md").write_text("changed")
    differs = f"{SEED}: digest differs from the MANIFEST"
    assert check_data(folder) == [changed, differs]
    (folder / SEED / "disc" / "meta.json").unlink()
    assert check_data(folder) == [changed, f"{SEED}: meta.json missing"]


def test_make_figures_writes_both_scorings(mf, data, tmp_path):
    pytest.importorskip("matplotlib")
    folder, rows = data
    out = tmp_path / "out"
    assert mf.main(_argv(tmp_path, data=folder, out=out)) == 0
    for mode in ("iclr", "default"):
        summary = json.loads((out / mode / "horn_summary.json").read_text())
        arms = summary["models"][MODEL]["arms"]
        for arm in ARMS:
            per_seed = {}
            for row in (r for r in rows if r["arm"] == arm):
                cell = row if mode == "iclr" else row["scoring_default"]
                passed = per_seed.setdefault(row["seed"], [])
                passed.append(cell["verdict"] == "success")
            expected = fmean(map(fmean, per_seed.values()))
            assert arms[arm]["mean"] == pytest.approx(expected)
        for name in (
            "horn_table.tex",
            "horn_table_full.tex",
            "horn_ladder_arms.png",
            "horn_routes.md",
            "reasoning_length_increase.png",
        ):
            assert (out / mode / name).exists(), name
    # The last mode: every both cell passes under default in this fixture.
    assert arms["both"]["mean"] == 1.0


def test_make_figures_without_a_low_density_arm(mf, data, tmp_path):
    """Without ``both`` rows the routes figure has no model to plot."""
    pytest.importorskip("matplotlib")
    folder, rows = data
    write_rows(folder / ROWS, [r for r in rows if r["arm"] != "both"])
    out = tmp_path / "out"
    keys = {"data": folder, "out": out, "scoring": ["iclr"]}
    # The changed file fails the MANIFEST check.
    assert mf.main(_argv(tmp_path, **keys)) == 1
    assert mf.main(_argv(tmp_path, **keys, skip_check=True)) == 0
    assert (out / "iclr" / "horn_routes.png").exists()
    assert not (out / "default").exists()


def test_make_figures_refuses_a_rung_without_m_and_an_arm_with_one_seed(
    mf, data, tmp_path
):
    folder, rows = data
    write_rows(folder / ROWS, [{**r, "rung": "calib_m6"} for r in rows])
    models, _ = mf.horn_results.load_data(folder, "iclr")
    assert models[MODEL].m == 6
    keys = {"data": folder, "out": tmp_path / "out", "skip_check": True}
    pilot = [{**r, "rung": "pilot"} for r in rows]
    one_seed = [r for r in rows if r["arm"] != "pad" or r["seed"] == 100]
    for bad, message in (
        (pilot, "rung 'pilot'"),
        (one_seed, r"one seed only \[100\]"),
    ):
        write_rows(folder / ROWS, bad)
        with pytest.raises(ValueError, match=message):
            mf.main(_argv(tmp_path, **keys))


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_load_data_reads_a_row_with_a_unicode_line_separator(mf, data, sep):
    folder, rows = data
    want = mf.horn_results.load_data(folder, "iclr")
    marked = [{**r, "content": f"one{sep}two"} for r in rows]
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in marked)
    (folder / ROWS).write_text(text, encoding="utf-8")
    assert mf.horn_results.load_data(folder, "iclr") == want
    for damage in ("\n", "{torn"):  # a damaged file is still refused
        (folder / ROWS).write_text(text + damage, encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            mf.horn_results.load_data(folder, "iclr")


def test_the_markdown_table_does_not_depend_on_the_order_of_a_mapping(mf, data):
    """Cells stand under their own heading; a contrast without seeds is a dash.

    A summary read back from JSON may hold null in the fields of such a
    contrast.
    """
    folder, _ = data
    results = mf.horn_results
    models, _ = results.load_data(folder, "iclr")
    summary = results.summarise(models)
    want = results.markdown_table(summary)
    entry = summary[MODEL]
    for part in ("arms", "deltas"):
        entry[part] = dict(reversed(entry[part].items()))
    assert results.markdown_table(summary) == want
    entry["deltas"]["lem-both"] = {"n_seeds": 0, "mean": None, "p": None}
    row = results.markdown_table(summary).splitlines()[2]
    assert row.split(" | ")[8] == "—"
    # Bold wins over italic when one arm is both, as a NaN mean makes it.
    entry["arms"]["lem"]["mean"] = float("nan")
    entry["arms"] = {a: entry["arms"][a] for a in ARMS}
    row = results.markdown_table(summary).splitlines()[2]
    assert "| **nan" in row
    del entry["arms"]["disc"]
    with pytest.raises(KeyError, match="disc"):
        results.markdown_table(summary)
    # A null entry is a model that was not run.
    not_run = results.markdown_table({})
    assert results.markdown_table({MODEL: None}) == not_run


def test_the_ratios_follow_the_ladder_and_leave_out_other_models(mf, data):
    models, _ = mf.horn_results.load_data(data[0], "iclr")
    shuffled = ["not-in-the-ladder", *reversed(mf.horn_results.MODELS)]
    ratios = mf.horn_reasoning_figure.combined_ratios(
        {m: models[MODEL] for m in shuffled}
    )
    assert list(ratios) == list(mf.horn_results.PAPER_NAME.values())
    # Another model is read before it is left out, so a damaged one is refused.
    damaged = mf.horn_results.ModelRows(1, False, {"lem": [], "pad": []})
    with pytest.raises(KeyError, match="both"):
        mf.horn_reasoning_figure.combined_ratios({"not-in-the-ladder": damaged})


def test_the_figure_scripts_declare_their_runs(mf):
    config = REPO_ROOT / "notebooks/deduction/analysis/configs/iclr.yaml"
    run = load_run(config, "figures", mf.FiguresRun)
    assert run.scoring == ["iclr", "default"] and not run.skip_check
    assert mf.FiguresRun(data="d").out == mf.horn_results.OUT
    refused = [("scoring", []), ("scoring", ["x"])]
    for key, bad in (*refused, ("spread", "x"), ("no_figures", True)):
        with pytest.raises(ValueError, match=key):
            mf.FiguresRun(data="d", **{key: bad})
