"""Reproduction of the induction table: ``repro``, ``induction_results.py``."""

import json
import re
from collections import defaultdict
from pathlib import Path
from unittest.mock import Mock, call

import boto3
import pytest
from botocore.exceptions import ParamValidationError

from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.io.result_files import yaml_dumps, yaml_loads
from smolbench.experiments.run_config import load_run, parse_seeds
from smolbench.induction import repro
from smolbench.induction.periodic import ABLATION_CONDITIONS
from smolbench.io.tables import fmt_delta
from tests._paths import NOTEBOOKS, REPO_ROOT, load_by_path
from tests.fakes import FakeAws, _argv, set_fake_key

ARMS = ("intens", "noise_intens", "extens")
# Right answers of 9 at seed 0; one fewer per later seed.
CORRECT = dict(zip(ARMS, (9, 6, 3)))
STAMP = "20260811T065805Z"
# ``repro.report`` before the ablation arm existed, on the glm-4.7 runs of
# ``CORRECT``.
REPORT_WITHOUT_REVIEW = (
    "== glm-4.7: 3 seeds\n"
    "                          mean     sd        published\n"
    "   intens                0.889  0.111     0.959  0.062\n"
    "   noise_intens          0.556  0.111     0.789  0.236\n"
    "   extens                0.222  0.111     0.889  0.065\n"
    "   intens-extens         +66.7             +7.0\n"
    "   noise_intens-extens   +33.4            -10.0"
)


def _write(data, model, seed, arm, correct, stamp=STAMP, null=0):
    path = data / "induction" / model / f"seed={seed}" / f"{arm}--{stamp}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    scores = [1] * correct + [None] * null + [0] * (9 - correct - null)
    path.write_text(
        yaml_dumps({"marks": [{"score": score} for score in scores]})
    )
    return path


@pytest.fixture(name="data")
def fixture_data(tmp_path):
    """Two models x 3 seeds x 4 arms, one intens run re-collected twice."""
    for model in ("gemma-4-e2b", "glm-4.7"):
        for seed in range(3):
            _write(tmp_path, model, seed, "zero", 0)
            for arm, correct in CORRECT.items():
                _write(tmp_path, model, seed, arm, correct - seed)
    superseded = _write(
        tmp_path, "gemma-4-e2b", 0, "intens", 0, stamp="20260101T000000Z"
    )
    superseded.with_suffix(".superseded").write_text("{}")
    _write(tmp_path, "gemma-4-e2b", 0, "intens", 1, stamp="20260901T000000Z")
    return tmp_path


@pytest.fixture(name="mod", scope="module")
def _mod():
    return load_by_path(
        "notebooks/induction/analysis/induction_results.py", "induction_results"
    )


def test_protocol_record_is_complete():
    proto = repro.load_protocol()
    assert proto["arms"] == list(ARMS)
    assert proto["seeds"] == "0-29"
    assert parse_seeds(proto["seeds"]) == list(range(30))
    assert len(proto["models"]) == 16
    assert list(proto["seed_digests"]) == list(proto["models"])
    for key, entry in proto["models"].items():
        spec, results = EC2_DEPLOY_SPECS[key], entry["results"]
        assert entry["hf_model_id"] == spec["hf_model_id"], key
        args = spec["vllm_args"]
        assert entry["revision"] == args[args.index("--revision") + 1], key
        for a, b in repro.DELTAS:
            computed = repro.delta(results[a]["mean"], results[b]["mean"])
            assert f"{computed:.1f}" == f"{results[f"{a}-{b}"]:.1f}", key
        assert sorted(map(int, proto["seed_digests"][key])) == list(range(30))


def test_selection_scoring_cells_and_report(data):
    """The earliest run not superseded wins; a null score is wrong."""
    runs = repro.select_runs(data, ARMS)
    assert len(runs) == 2 * 3 * 3 and not any(arm == "zero" for *_, arm in runs)
    assert runs["gemma-4-e2b", 0, "intens"].name == f"intens--{STAMP}.yaml"
    cells = repro.load_cells(data)
    assert cells["glm-4.7", "extens"] == {0: 3 / 9, 1: 2 / 9, 2: 1 / 9}
    mean, sd = repro.cell_stats(cells["glm-4.7", "intens"])
    assert mean == pytest.approx(8 / 9) and sd == pytest.approx(1 / 9)
    assert repro.delta(0.9484, 0.1151) == pytest.approx(83.3)
    text = repro.report(data)
    assert text.index("== gemma-4-e2b") < text.index("== glm-4.7")
    assert "0.948  0.100" in text and "+83.3" in text
    nulls = _write(data, "m", 0, "intens", 4, null=2)
    assert repro.replicate_accuracy(nulls) == 4 / 9
    short = data / "short.yaml"
    short.write_text(yaml_dumps({"marks": [{"score": 1}]}))
    with pytest.raises(ValueError, match="1 marks, expected 9"):
        repro.replicate_accuracy(short)


def test_selection_reads_seed_folders_by_their_number(data):
    """A padded folder keeps its path on disk; a file is no folder."""
    model = data / "induction" / "glm-4.7"
    (model / "seed=2").rename(model / "seed=02")
    (model / "seed=3").touch()
    runs = repro.select_runs(data, ARMS)
    assert len(runs) == 2 * 3 * 3 and all(map(Path.is_file, runs.values()))
    assert runs["glm-4.7", 2, "intens"].parent.name == "seed=02"
    (model / "seed=x").mkdir()  # refused even when empty
    message = "glm-4.7/seed=x: seed directory name must be seed=<int>"
    with pytest.raises(ValueError, match=message):
        repro.select_runs(data, ARMS)


def test_check_data_finds_changed_and_missing_runs_but_ignores_the_ablation_arm(
    data, monkeypatch
):
    runs = repro.select_runs(data, ARMS)
    digests = {
        str(s): repro.seed_digest({a: runs["glm-4.7", s, a] for a in ARMS})
        for s in range(3)
    }
    proto = dict(repro.load_protocol(), seed_digests={"glm-4.7": digests})
    monkeypatch.setattr(repro, "load_protocol", lambda: proto)
    assert not repro.check_data(data)
    for seed in range(3):
        _write(data, "glm-4.7", seed, "related_intens", 4)
    assert not repro.check_data(data)  # the published digests stand
    _write(data, "glm-4.7", 1, "extens", 9)
    runs["glm-4.7", 2, "noise_intens"].unlink()
    assert repro.check_data(data) == [
        "glm-4.7/seed=1: digest differs from the published runs",
        "glm-4.7/seed=2: missing noise_intens",
    ]


def test_fetch_keeps_the_layout_and_resumes(tmp_path):
    key = "runs/induction/m/seed=0/intens--x.yaml"
    client = FakeAws({key: b"abc", "runs/other/k": b"no"})
    assert repro.fetch(tmp_path, "b", "runs", client) == (1, 0)
    assert (tmp_path / key.removeprefix("runs/")).read_bytes() == b"abc"
    assert repro.fetch(tmp_path, "b", "runs", client) == (0, 1)
    assert [sent["Key"] for sent in client.sent("get_object")] == [key]


def test_an_empty_bucket_name_is_refused_and_not_read_as_the_public_bucket(
    tmp_path, monkeypatch
):
    set_fake_key(monkeypatch)
    # Port 9 has no listener: a request that boto3 lets through stays local.
    client = boto3.client("s3", "us-west-2", endpoint_url="http://127.0.0.1:9")
    monkeypatch.setattr(repro, "s3_client", lambda *args: client)
    argv = _argv(tmp_path, command="fetch", out=tmp_path / "o", bucket="")
    with pytest.raises(ParamValidationError, match='Invalid bucket name ""'):
        repro.main(argv)


def test_only_the_public_bucket_is_read_without_credentials(monkeypatch):
    monkeypatch.setattr(
        repro.objects, "bulk_client", lambda *args, **kw: (*args, kw)
    )
    public = repro.load_protocol()["bucket"]
    assert repro.s3_client(public, "r") == ("r", 32, {"anonymous": True})
    assert repro.s3_client("mine", None) == (None, 32, {"anonymous": False})


def test_an_unknown_spread_or_a_missing_cell_is_refused(mod):
    with pytest.raises(ValueError, match="unknown spread '3sd'"):
        mod.spread_of(0.1, 30, "3sd")
    cells = {("glm-4.7", arm): {0: 0.5, 1: 0.25} for arm in ARMS}
    for part, key in (("arms", "noise_intens"), ("deltas", "intens-extens")):
        summary = mod.summarise(cells)
        assert summary["glm-4.7"]["n"] == 2
        del summary["glm-4.7"][part][key]
        with pytest.raises(KeyError, match=key):
            mod.markdown_table(summary)
    for empty in ({}, None):
        summary = mod.summarise(cells)
        summary["glm-4.7"]["arms"]["extens"] = empty
        with pytest.raises(KeyError, match="extens"):
            mod.markdown_table(summary)
    # The first arm's fault is the one reported, whatever a later arm lacks.
    summary = mod.summarise(cells)
    del summary["glm-4.7"]["arms"][ARMS[-1]]
    with pytest.raises(KeyError, match="'3sd'"):
        mod.markdown_table(summary, spread="3sd")
    del cells["glm-4.7", "noise_intens"]
    missing = re.escape("('glm-4.7', 'noise_intens')")
    # A mapping that makes up an empty cell when asked for it is refused too.
    for lacking in (cells, defaultdict(dict, cells)):
        with pytest.raises(KeyError, match=missing):
            mod.summarise(lacking)


def test_results_script_checks_the_data_then_writes_the_tables(
    mod, data, tmp_path, capsys
):
    assert mod.spread_of(0.1, 30, "ci") == pytest.approx(2.045 * 0.1 / 30**0.5)
    assert mod.spread_of(0.1, 30, "2sd") == pytest.approx(0.2)
    assert mod.spread_of(0.1, 4, "ci") == pytest.approx(3.182 * 0.1 / 2)
    assert fmt_delta(-0.4) == "$-0.4$" and fmt_delta(3.0) == "3.0"
    out = tmp_path / "out"
    keys = {"data": data, "out": out}
    assert mod.ARMS == ARMS and mod.main(_argv(tmp_path, **keys)) == 1
    assert "set skip_check: true" in capsys.readouterr().out
    assert mod.main(_argv(tmp_path, **keys, skip_check=True)) == 0
    tex = (out / "induction_table.tex").read_text(encoding="utf-8")
    assert tex.startswith(
        "% The induction table in the ICLR 2027 submission was improperly "
        "captioned."
    )
    for suffix in ("", "-2sd", "-ci95"):
        assert tex.count(f"tab:induction-results{suffix}}}") == 1
    assert "over 3 seeds" in tex and tex.count(r"\addlinespace") == 3
    assert r"Gemma4 E2B-it & $\mathbf{0.889 \pm 0.111}$ &" in tex
    text = (out / "induction_summary.json").read_text(encoding="utf-8")
    summary = json.loads(text)
    assert "improperly captioned" in summary["note"]
    assert list(summary["spreads"]) == ["sd", "2sd", "ci"]
    assert list(summary["models"]) == ["gemma-4-e2b", "glm-4.7"]
    deltas = summary["models"]["glm-4.7"]["deltas"]
    assert deltas["intens-extens"] == pytest.approx(66.7)
    assert "0 of 16 cells match" in capsys.readouterr().out
    committed = NOTEBOOKS / "induction" / "analysis" / "configs" / "iclr.yaml"
    assert not load_run(committed, "table", mod.TableRun).skip_check


def test_the_commands_run_from_a_run_file(data, tmp_path, monkeypatch, capsys):
    def main(**keys):
        return repro.main(_argv(tmp_path, **keys)), capsys.readouterr().out

    path = REPO_ROOT / "smolbench/induction/configs/iclr.yaml"
    runs = {
        name: load_run(path, name, repro.ReproRun)
        for name in yaml_loads(path.read_text())["runs"]
    }
    assert {run.command for run in runs.values()} == set(repro.COMMANDS)
    assert repro.main([str(path), "models"]) == 0
    assert "glm-4.7" in capsys.readouterr().out
    status, text = main(command="report", data=data)
    assert status == 0 and "== glm-4.7: 3 seeds" in text
    assert main(command="check-data", data=data)[0] == 1
    fetch = Mock(return_value=(0, 0))
    monkeypatch.setattr(repro, "s3_client", lambda *args: args)
    monkeypatch.setattr(repro, "fetch", fetch)
    assert main(command="fetch", out="o")[0] == 0
    assert main(command="fetch", out="o", bucket="b", prefix="/runs/")[0] == 0
    proto = repro.load_protocol()
    public = (proto["bucket"], proto["region"])
    assert fetch.call_args_list == [
        call(Path("o"), public[0], "", public),
        call(Path("o"), "b", "runs", ("b", None)),
    ]
    with pytest.raises(SystemExit, match="command|out"):
        repro.main([])
    for keys in ({"command": "fetch"}, {"command": "models", "out": "o"}):
        with pytest.raises(SystemExit, match="command|out"):
            main(**keys)


def test_review_arm_is_reported_when_present_but_not_in_the_published_protocol(
    tmp_path,
):
    arm = "related_intens"
    assert repro.ABLATION_ARMS == tuple(ABLATION_CONDITIONS) == (arm,)
    assert arm not in repro.load_protocol()["arms"]
    for seed in range(3):
        for published, correct in CORRECT.items():
            _write(tmp_path, "glm-4.7", seed, published, correct - seed)
    assert repro.report(tmp_path) == REPORT_WITHOUT_REVIEW
    published = {("glm-4.7", name) for name in ARMS}
    assert set(repro.load_cells(tmp_path)) == published
    for seed in range(3):
        _write(tmp_path, "glm-4.7", seed, arm, 5 - seed)
    accuracy = {0: 5 / 9, 1: 4 / 9, 2: 3 / 9}
    assert repro.load_cells(tmp_path)["glm-4.7", arm] == pytest.approx(accuracy)
    assert set(repro.load_cells(tmp_path, arms=ARMS)) == published
    lines = repro.report(tmp_path).splitlines()
    assert set(REPORT_WITHOUT_REVIEW.splitlines()) <= set(lines)
    rows = {line.split()[0]: line.split()[1:] for line in lines}
    assert rows[arm] == ["0.444", "0.111"], "no published value exists"
    assert rows[f"{arm}-extens"] == ["+22.2"]
    assert list(rows).index(arm) > list(rows).index("extens")
