"""The Horn tables and figures from a released results folder.

The script that makes them is ``make_figures.py``.
"""

import hashlib
import itertools
import json
import random

import pytest

from smolbench.experiments.run_config import load_run
from smolbench.deduction.horn.cli import build_theory, write_seed
from smolbench.deduction.horn.render import ARMS, Tokenizer
from smolbench.deduction.horn.repro import check_data, seed_digest
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import write_rows

MODEL = "gemma-4-e2b"
MAKE_FIGURES = "notebooks/deduction/analysis/make_figures.py"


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
    folder, rel = tmp_path / "data", f"horn/rows/{MODEL}.jsonl"
    body = write_rows(folder / rel, rows).read_bytes()
    prompts = folder / "horn" / "prompts" / "m6"
    write_seed(prompts, build_theory(100, 6), list(ARMS), Tokenizer())
    manifest = {
        "files": {
            rel: {"sha256": hashlib.sha256(body).hexdigest(), "rows": len(rows)}
        },
        "prompts": {
            "m6": {
                "arms": list(ARMS),
                "digests": {"100": seed_digest(prompts / "s0100")},
            }
        },
    }
    (folder / "MANIFEST.json").write_text(json.dumps(manifest))
    return folder, rows


def test_check_data_catches_a_changed_file(data):
    folder, _ = data
    # An empty list exactly: ``None`` would also be falsy.
    problems = check_data(folder)
    assert isinstance(problems, list) and not problems
    path = folder / "horn" / "rows" / f"{MODEL}.jsonl"
    path.write_bytes(path.read_bytes() + b"\n")
    assert check_data(folder) == [
        f"horn/rows/{MODEL}.jsonl: checksum differs from the MANIFEST"
    ]
    (
        folder / "horn" / "prompts" / "m6" / "s0100" / "pad" / "prompt.md"
    ).write_text("changed")
    assert check_data(folder)[1:] == [
        "horn/prompts/m6/s0100: digest differs from the MANIFEST"
    ]
    (
        folder / "horn" / "prompts" / "m6" / "s0100" / "disc" / "meta.json"
    ).unlink()
    assert check_data(folder)[1:] == [
        "horn/prompts/m6/s0100: meta.json missing"
    ]


def _argv(tmp_path, **keys):
    """The command line of a run file whose one entry holds ``keys``."""
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps({"runs": {"one": keys}}))
    return [str(config), "one"]


def test_make_figures_writes_both_scorings(data, tmp_path):
    pytest.importorskip("matplotlib")
    folder, rows = data
    out = tmp_path / "out"
    make_figures = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    assert (
        make_figures.main(_argv(tmp_path, data=str(folder), out=str(out))) == 0
    )
    for mode in ("iclr", "default"):
        arms = json.loads((out / mode / "horn_summary.json").read_text())[
            "models"
        ][MODEL]["arms"]
        for arm in ARMS:
            per_seed = {}
            for row in (r for r in rows if r["arm"] == arm):
                verdict = (
                    row["verdict"]
                    if mode == "iclr"
                    else row["scoring_default"]["verdict"]
                )
                per_seed.setdefault(row["seed"], []).append(
                    verdict == "success"
                )
            expected = sum(sum(v) / len(v) for v in per_seed.values()) / len(
                per_seed
            )
            assert arms[arm]["mean"] == pytest.approx(expected)
        for name in (
            "horn_table.tex",
            "horn_table_full.tex",
            "horn_ladder_arms.png",
            "horn_routes.md",
            "reasoning_length_increase.png",
        ):
            assert (out / mode / name).exists(), name
        if mode == "default":
            assert (
                arms["both"]["mean"] == 1.0
            )  # every both cell passes under default in this fixture


def test_make_figures_without_a_low_density_arm(data, tmp_path):
    """A folder without ``both`` rows gives the routes figure no model to plot.

    A partial folder can lack these rows.
    """
    pytest.importorskip("matplotlib")
    folder, rows = data
    write_rows(
        folder / "horn" / "rows" / f"{MODEL}.jsonl",
        [r for r in rows if r["arm"] != "both"],
    )
    make_figures = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    out = tmp_path / "out"
    keys = {"data": str(folder), "out": str(out), "scoring": ["iclr"]}
    assert (
        make_figures.main(_argv(tmp_path, **keys)) == 1
    ), "the changed file fails the MANIFEST check"
    assert make_figures.main(_argv(tmp_path, **keys, skip_check=True)) == 0
    assert (out / "iclr" / "horn_routes.png").exists() and not (
        out / "default"
    ).exists()


def test_make_figures_refuses_a_rung_without_a_chain_length(data, tmp_path):
    folder, rows = data
    path = folder / "horn" / "rows" / f"{MODEL}.jsonl"
    make_figures = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    write_rows(path, [{**r, "rung": "calib_m6"} for r in rows])
    models, _ = make_figures.horn_results.load_data(folder, "iclr")
    assert models[MODEL].m == 6
    write_rows(path, [{**r, "rung": "pilot"} for r in rows])
    keys = {
        "data": str(folder),
        "out": str(tmp_path / "out"),
        "skip_check": True,
    }
    with pytest.raises(ValueError, match="rung 'pilot'"):
        make_figures.main(_argv(tmp_path, **keys))


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_load_data_reads_a_row_with_a_unicode_line_separator(data, sep):
    folder, rows = data
    path = folder / "horn" / "rows" / f"{MODEL}.jsonl"
    make_figures = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    want = make_figures.horn_results.load_data(folder, "iclr")
    marked = [{**r, "content": f"one{sep}two"} for r in rows]
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in marked)
    path.write_text(text, encoding="utf-8")
    assert make_figures.horn_results.load_data(folder, "iclr") == want
    for damage in ("\n", "{torn"):  # a damaged file is still refused
        path.write_text(text + damage, encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            make_figures.horn_results.load_data(folder, "iclr")


def test_make_figures_refuses_an_arm_with_one_seed(data, tmp_path):
    folder, rows = data
    path = folder / "horn" / "rows" / f"{MODEL}.jsonl"
    write_rows(path, [r for r in rows if r["arm"] != "pad" or r["seed"] == 100])
    make_figures = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    keys = {
        "data": str(folder),
        "out": str(tmp_path / "out"),
        "skip_check": True,
    }
    with pytest.raises(ValueError, match=r"one seed only \[100\]"):
        make_figures.main(_argv(tmp_path, **keys))


def test_the_figure_scripts_declare_their_runs():
    folder = REPO_ROOT / "notebooks" / "deduction" / "analysis"
    mf = load_by_path(MAKE_FIGURES, "make_figures", on_path=True)
    run = load_run(folder / "configs" / "iclr.yaml", "figures", mf.FiguresRun)
    assert run.scoring == ["iclr", "default"] and not run.skip_check
    assert mf.FiguresRun(data="d").out == mf.horn_results.OUT
    for bad in (
        {"scoring": []},
        {"scoring": ["x"]},
        {"spread": "x"},
        {"no_figures": True},
    ):
        with pytest.raises(ValueError, match=next(iter(bad))):
            mf.FiguresRun(data="d", **bad)
