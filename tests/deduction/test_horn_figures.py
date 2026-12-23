"""The Horn tables and figures from a released results folder (``make_figures.py``)."""

import hashlib
import itertools
import json
import random

import pytest

from smolbench.deduction.horn.cli import build_theory, write_seed
from smolbench.deduction.horn.render import ARMS, Tokenizer
from smolbench.deduction.horn.repro import check_data, seed_digest
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import write_rows

MODEL = "gemma-4-e2b"


@pytest.fixture()
def data(tmp_path):
    """A results folder with one model: 4 arms x 12 seeds x 3 replicates."""
    rng = random.Random(0)
    rate = {"lem": 0.9, "pad": 0.7, "disc": 0.6, "both": 0.4}
    rows = []
    for rep, seed, arm in itertools.product(range(3), range(100, 112), ARMS):
        ok = rng.random() < rate[arm]
        scored = {"answer": "", "steps": 6, "route": "short", "reason": "", "ignored_lines": 0}
        default = {**scored, "verdict": "success" if ok or arm == "both" else "invalid_step"}
        rows.append({**scored, "verdict": "success" if ok else "invalid_step", "scoring_default": default,
                     "model": MODEL, "spec_key": MODEL, "rung": "m6", "arm": arm, "seed": seed, "rep": rep,
                     "prompt_tokens": 900, "completion_tokens": 2000 + 100 * ARMS.index(arm),
                     "finish_reason": "stop", "content": "derive a(c) from f(c)\n", "reasoning": "",
                     "scoring": "iclr", "source": "spot"})
    folder, rel = tmp_path / "data", f"horn/rows/{MODEL}.jsonl"
    body = write_rows(folder / rel, rows).read_bytes()
    prompts = folder / "horn" / "prompts" / "m6"
    write_seed(prompts, build_theory(100, 6), list(ARMS), Tokenizer())
    manifest = {"files": {rel: {"sha256": hashlib.sha256(body).hexdigest(), "rows": len(rows)}},
                "prompts": {"m6": {"arms": list(ARMS), "digests": {"100": seed_digest(prompts / "s0100")}}}}
    (folder / "MANIFEST.json").write_text(json.dumps(manifest))
    return folder, rows


def test_check_data_catches_a_changed_file(data):
    folder, _ = data
    assert check_data(folder) == []
    path = folder / "horn" / "rows" / f"{MODEL}.jsonl"
    path.write_bytes(path.read_bytes() + b"\n")
    assert check_data(folder) == [f"horn/rows/{MODEL}.jsonl: checksum differs from the MANIFEST"]
    (folder / "horn" / "prompts" / "m6" / "s0100" / "pad" / "prompt.md").write_text("changed")
    assert check_data(folder)[1:] == ["horn/prompts/m6/s0100: digest differs from the MANIFEST"]
    (folder / "horn" / "prompts" / "m6" / "s0100" / "disc" / "meta.json").unlink()
    assert check_data(folder)[1:] == ["horn/prompts/m6/s0100: meta.json missing"]


def test_make_figures_writes_both_scorings(data, tmp_path):
    pytest.importorskip("matplotlib")
    folder, rows = data
    out = tmp_path / "out"
    script = REPO_ROOT / "notebooks" / "deduction" / "analysis" / "make_figures.py"
    make_figures = load_by_path(script, "make_figures", on_path=True)
    assert make_figures.main(["--data", str(folder), "--out", str(out)]) == 0
    for mode in ("iclr", "default"):
        arms = json.loads((out / mode / "horn_summary.json").read_text())["models"][MODEL]["arms"]
        for arm in ARMS:
            per_seed = {}
            for row in (r for r in rows if r["arm"] == arm):
                verdict = row["verdict"] if mode == "iclr" else row["scoring_default"]["verdict"]
                per_seed.setdefault(row["seed"], []).append(verdict == "success")
            expected = sum(sum(v) / len(v) for v in per_seed.values()) / len(per_seed)
            assert arms[arm]["mean"] == pytest.approx(expected)
        for name in ("horn_table.tex", "horn_table_full.tex", "horn_ladder_arms.png", "horn_routes.md",
                     "reasoning_length_increase.png"):
            assert (out / mode / name).exists(), name
        if mode == "default":
            assert arms["both"]["mean"] == 1.0  # every both cell passes under default in this fixture


def test_make_figures_without_a_low_density_arm(data, tmp_path):
    """A partial folder can lack ``both`` rows, which leaves the routes figure no model to plot."""
    pytest.importorskip("matplotlib")
    folder, rows = data
    write_rows(folder / "horn" / "rows" / f"{MODEL}.jsonl", [r for r in rows if r["arm"] != "both"])
    script = REPO_ROOT / "notebooks" / "deduction" / "analysis" / "make_figures.py"
    make_figures = load_by_path(script, "make_figures", on_path=True)
    out = tmp_path / "out"
    assert make_figures.main(["--data", str(folder), "--out", str(out), "--skip-check", "--scoring", "iclr"]) == 0
    assert (out / "iclr" / "horn_routes.png").exists()
