"""Reproduction of the ICLR Horn runs: ``repro``, ``stats`` and ``demo.py``."""

import json
import random

import pytest

from smolbench.experiments.run_config import load_run, parse_seeds
from smolbench.deduction.horn import bedrock_sweep, repro, sweep
from smolbench.deduction.horn.render import ARMS
from smolbench.deduction.horn.stats import (
    contrast,
    format_p,
    load_rows,
    pass_rate,
)
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import _argv, write_rows


def _load(name):
    return load_by_path(f"scripts/deduction/horn/{name}.py", name, on_path=True)


def _row(seed, rep, arm, verdict, rung="m2"):
    # Only the fields that ``stats`` documents: no reader may need another.
    row = {"model": "zai.glm-4.7", "spec_key": "glm-4.7", "rung": rung}
    return row | {"arm": arm, "seed": seed, "rep": rep, "verdict": verdict}


def test_parse_seeds():
    assert parse_seeds("100-102,200,101") == [100, 101, 102, 200]
    for bad in ("", "7-5", "1,", "-5", "1-2-3", "x"):
        with pytest.raises(ValueError, match="bad seed list"):
            parse_seeds(bad)


def test_protocol_record_is_complete():
    proto = repro.load_protocol()
    assert proto["seeds"] == "100-199" and proto["replicates"] == 3
    assert proto["arms"] == list(ARMS) and proto["scoring"] == "iclr"
    assert len(proto["models"]) == 16
    for key, model in proto["models"].items():
        assert str(model["m"]) in proto["rung_digests"], key
        assert set(model["results"]) == {"iclr", "default"}
        if model["backend"] == "vllm":
            assert len(model["revision"]) == 40
        else:
            assert model["bedrock_model_id"] and model["bedrock_region"]
    for digests in proto["rung_digests"].values():
        assert sorted(map(int, digests)) == parse_seeds("100-199")


def test_the_committed_runs_are_the_documented_commands(capsys):
    config = REPO_ROOT / "smolbench/deduction/horn/configs/repro.yaml"
    assert repro.main([str(config), "models"]) == 0
    assert "glm-4.7 " in capsys.readouterr().out
    run = load_run(config, "render", repro.ReproRun)
    assert (run.model, run.out) == ("glm-4.7", "rungs/m48")
    assert (run.m, run.seeds) == (None, None)
    for level in ({}, {"model": "glm-4.7", "m": 2}):
        with pytest.raises(ValueError, match="exactly one of model and m"):
            repro.RenderRun(command="render", out="o", **level)


def test_render_matches_the_served_rung(tmp_path):
    seeds = [100, 157]
    repro.render_rung(tmp_path, 2, seeds)
    # An empty list exactly: ``None`` would also be falsy.
    problems = repro.verify_rung(tmp_path, 2, seeds)
    assert isinstance(problems, list) and not problems
    (tmp_path / "s0157" / "pad" / "prompt.md").write_text("changed")
    assert repro.verify_rung(tmp_path, 2, seeds) == [
        "s0157: digest differs from the served rung"
    ]
    assert repro.verify_rung(tmp_path, 2, [101]) == ["s0101: missing"]
    unknown = repro.verify_rung(tmp_path, 5, seeds)[0]
    assert unknown.startswith("no recorded digests for m=5")


def _printed_run(tmp_path, capsys, **keys):
    """The printed command's module, and the run its schema reads."""
    assert repro.cmd_command(repro.CommandRun(command="command", **keys)) == 0
    printed = capsys.readouterr().out.split("<<'EOF'\n")[1]
    config, command = printed.split("EOF\n")
    python, flag, module, file, name = command.split()
    assert (python, flag) == ("python", "-m")
    (tmp_path / file).write_text(config)
    bedrock = "bedrock" in module
    schema = bedrock_sweep.BedrockRun if bedrock else sweep.EndpointRun
    return module, load_run(tmp_path / file, name, schema)


def test_commands_carry_the_protocol_settings(tmp_path, capsys):
    keys = {"model": "glm-4.7", "rung": "m48", "out": "rows.jsonl"}
    module, run = _printed_run(tmp_path, capsys, **keys)
    assert module == bedrock_sweep.__name__
    wanted = {"model": "zai.glm-4.7", "spec_key": "glm-4.7", "rung_dir": "m48"}
    wanted |= {
        "out": "rows.jsonl",
        "extra_fields": {"reasoning_effort": "high"},
    }
    wanted |= {"replicates": 3, "max_tokens": 131072, "temperature": 0.7}
    wanted |= {"seeds": list(range(100, 200)), "scoring": "iclr"}
    assert wanted.items() <= vars(run).items()
    model, endpoint = "qwen3.5-27b", "http://h:1/v1"
    keys = {"model": model, "rung": "r", "out": "o", "endpoint": endpoint}
    module, run = _printed_run(tmp_path, capsys, **keys)
    assert module == sweep.__name__
    assert (run.endpoint, run.model) == (endpoint, model)
    serve = repro.serve_command(model)
    assert serve[:3] == ["vllm", "serve", "Qwen/Qwen3.5-27B"]
    revision = repro.load_protocol()["models"][model]["revision"]
    assert serve[serve.index("--revision") + 1] == revision
    assert serve[serve.index("--max-num-seqs") + 1] == "256"
    assert "--enforce-eager" not in serve


def test_load_rows_dedupes_cells_and_keeps_rungs_apart(tmp_path):
    rows = [
        _row(1, 0, "lem", "success"),
        _row(1, 0, "both", "exception"),
        _row(1, 0, "both", "invalid_step"),
    ]
    first = write_rows(tmp_path / "a.jsonl", rows, torn="{torn")
    # A duplicate of the first file's cell: the first read wins.
    duplicate = _row(1, 0, "lem", "invalid_step")
    rows = [duplicate, _row(1, 0, "lem", "success", rung="m6")]
    second = write_rows(tmp_path / "b.jsonl", rows)
    cells, dropped = load_rows([first, second])
    assert cells[("glm-4.7", "m2")]["lem"][1] == [True]
    assert cells[("glm-4.7", "m2")]["both"][1] == [False]
    assert cells[("glm-4.7", "m6")]["lem"][1] == [True]
    assert dropped == {"exception": 1, "unparsable": 1, "duplicate": 1}


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_every_reader_keeps_a_row_with_a_unicode_line_separator(tmp_path, sep):
    """A row cut in two would never count, and every rerun would pay for it."""
    read_rows, path = _load("calibration_pick").read_rows, tmp_path / "a.jsonl"
    row = _row(1, 0, "lem", "success")
    row |= dict.fromkeys(("content", "reasoning"), f"one{sep}two")
    row["scoring"] = "default"
    whole = json.dumps(row, ensure_ascii=False) + "\n"
    assert sep in whole
    cells = {("glm-4.7", "m2"): {"lem": {1: [True]}}}
    key = ("zai.glm-4.7", "m2", "lem", 1, 0)
    for tail, dropped in (("", {}), ("\n", {}), ("{torn", {"unparsable": 1})):
        path.write_text(whole + tail, encoding="utf-8")
        assert load_rows([path]) == (cells, dropped)
        header = "== glm-4.7 m2: 1 cells, 1 seeds, scoring default"
        assert header in repro.report([path])
        assert sweep.done_keys(path) == {key}
        assert key in sweep.SkipSet([str(path)])
        if not dropped:
            assert read_rows(path) == [row]
    with pytest.raises(json.JSONDecodeError):
        read_rows(path)


def test_load_rows_cells_refuse_a_name_without_rows(tmp_path):
    path = write_rows(tmp_path / "a.jsonl", [_row(1, 0, "lem", "success")])
    cells, _ = load_rows([path])
    for wrong, look_up in [
        ("glm-4,7", lambda: cells[("glm-4,7", "m2")]),
        ("lemma", lambda: cells[("glm-4.7", "m2")]["lemma"]),
        ("2", lambda: cells[("glm-4.7", "m2")]["lem"][2]),
    ]:
        with pytest.raises(KeyError, match=wrong):
            look_up()
    assert cells == {("glm-4.7", "m2"): {"lem": {1: [True]}}}


def test_pass_rate_refuses_an_arm_without_rows():
    with pytest.raises(ValueError, match="the arm has no rows"):
        pass_rate({})


def test_pass_rate_and_contrast_are_seed_paired():
    lem = {1: [True, True], 2: [True, False]}
    both = {1: [False, False], 2: [True, False], 3: [True, True]}
    assert pass_rate(lem) == 75.0
    mean, lo, hi, p, n = contrast(lem, both, random.Random(0))
    # differences 100 and 0: every sign flip has the same |mean|, so the
    # exact p is 1
    assert (mean, n) == (50.0, 2) and lo <= mean <= hi and p == 1.0
    assert format_p(0.0, 100) == "p<5e-05" and format_p(0.5, 2) == "p=0.5000"


def test_report_compares_with_the_published_values(tmp_path):
    passed = {True: "success", False: "invalid_step"}
    rows = [
        _row(seed, 0, arm, passed[arm == "lem" or seed == 0], rung="m48")
        for seed in range(4)
        for arm in ARMS
    ]
    text = repro.report([write_rows(tmp_path / "rows.jsonl", rows)])
    assert "== glm-4.7 m48: 16 cells, 4 seeds, scoring iclr" in text
    assert "published" in text and "74.0" in text  # the published lem rate


def test_lock_rows_refuses_a_second_writer_and_drops_a_torn_line(tmp_path):
    out = tmp_path / "rows.jsonl"
    out.write_text('{"a": 1}\n{"b": ')
    fh = sweep.lock_rows(out)
    assert fh is not None
    assert out.read_text() == '{"a": 1}\n'
    # The file stays intact while it is locked.
    assert sweep.lock_rows(out) is None
    assert out.read_text() == '{"a": 1}\n'
    fh.close()


def test_demo_runs_end_to_end(tmp_path, capsys):
    keys = {"out": tmp_path, "m": 2, "seeds": "0-1", "style": "interleaved"}
    assert _load("demo").main(_argv(tmp_path, **keys)) == 0
    verdicts = {}
    for mode in ("iclr", "default"):
        path = tmp_path / f"rows_interleaved_{mode}.jsonl"
        lines = path.read_text().splitlines()
        assert len(lines) == 2 * len(ARMS)
        verdicts[mode] = {json.loads(line)["verdict"] for line in lines}
    assert verdicts["default"] == {"success"}
    assert "success" not in verdicts["iclr"]
    assert "== oracle m2" in capsys.readouterr().out
