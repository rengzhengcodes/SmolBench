"""Reproduction of the induction table (``induction.repro``, ``induction_results.py``)."""

import json

import pytest
import yaml

from smolbench.core.ec2.specs import EC2_DEPLOY_SPECS
from smolbench.induction import repro
from smolbench.induction.periodic import ABLATION_CONDITIONS
from tests._paths import NOTEBOOKS, load_by_path
from tests.fakes import FakeAws

ARMS = ("intens", "noise_intens", "extens")
CORRECT = dict(zip(ARMS, (9, 6, 3)))  # right answers of 9 at seed 0; one fewer per later seed
STAMP = "20260811T065805Z"
# ``repro.report`` before the ablation arm existed, on the glm-4.7 runs of ``CORRECT``.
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
    path.write_text(yaml.safe_dump({"marks": [{"score": score} for score in scores]}))
    return path


@pytest.fixture()
def data(tmp_path):
    """Two models x 3 seeds x 4 arms; gemma-4-e2b seed 0 intens re-collected twice."""
    for model in ("gemma-4-e2b", "glm-4.7"):
        for seed in range(3):
            _write(tmp_path, model, seed, "zero", 0)
            for arm, correct in CORRECT.items():
                _write(tmp_path, model, seed, arm, correct - seed)
    superseded = _write(tmp_path, "gemma-4-e2b", 0, "intens", 0, stamp="20260101T000000Z")
    superseded.with_suffix(".superseded").write_text("{}")
    _write(tmp_path, "gemma-4-e2b", 0, "intens", 1, stamp="20260901T000000Z")
    return tmp_path


def test_protocol_record_is_complete():
    proto = repro.load_protocol()
    assert proto["arms"] == list(ARMS) and repro.parse_seeds(proto["seeds"]) == list(range(30))
    assert repro.parse_seeds("0-2,7") == [0, 1, 2, 7]
    assert len(proto["models"]) == 16 and list(proto["seed_digests"]) == list(proto["models"])
    for key, entry in proto["models"].items():
        spec, results = EC2_DEPLOY_SPECS[key], entry["results"]
        assert entry["hf_model_id"] == spec["hf_model_id"], key
        assert entry["revision"] == spec["vllm_args"][spec["vllm_args"].index("--revision") + 1], key
        for a, b in repro.DELTAS:
            computed = repro.delta(results[a]["mean"], results[b]["mean"])
            assert f"{computed:.1f}" == f"{results[f'{a}-{b}']:.1f}", key
        assert sorted(map(int, proto["seed_digests"][key])) == list(range(30))


def test_selection_scoring_cells_and_report(data):
    """Superseded runs and the zero arm are skipped, the earliest run wins and a null score is wrong."""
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
    assert repro.replicate_accuracy(_write(data, "m", 0, "intens", 4, null=2)) == 4 / 9
    short = data / "short.yaml"
    short.write_text(yaml.safe_dump({"marks": [{"score": 1}]}))
    with pytest.raises(ValueError, match="1 marks, expected 9"):
        repro.replicate_accuracy(short)


def test_selection_reads_seed_folders_by_their_number(data):
    """A padded folder keeps its path on disk, a file is no folder and a bad name is refused."""
    model = data / "induction" / "glm-4.7"
    (model / "seed=2").rename(model / "seed=02")
    (model / "seed=3").touch()
    runs = repro.select_runs(data, ARMS)
    assert len(runs) == 2 * 3 * 3 and all(path.is_file() for path in runs.values())
    assert runs["glm-4.7", 2, "intens"].parent.name == "seed=02"
    (model / "seed=x").mkdir()  # refused even when empty
    with pytest.raises(ValueError, match="glm-4.7/seed=x: seed directory name must be seed=<int>"):
        repro.select_runs(data, ARMS)


def test_check_data_finds_changed_and_missing_runs_but_ignores_the_ablation_arm(data, monkeypatch):
    runs = repro.select_runs(data, ARMS)
    digests = {str(s): repro.seed_digest({a: runs["glm-4.7", s, a] for a in ARMS}) for s in range(3)}
    proto = dict(repro.load_protocol(), seed_digests={"glm-4.7": digests})
    monkeypatch.setattr(repro, "load_protocol", lambda: proto)
    assert not repro.check_data(data)
    for seed in range(3):
        _write(data, "glm-4.7", seed, "related_intens", 4)
    assert not repro.check_data(data), "a ablation-arm run must not disturb the published digests"
    _write(data, "glm-4.7", 1, "extens", 9)
    (data / "induction" / "glm-4.7" / "seed=2" / f"noise_intens--{STAMP}.yaml").unlink()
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
    assert [call["Key"] for call in client.sent("get_object")] == [key]


def test_results_script_checks_the_data_then_writes_the_tables(data, tmp_path, capsys):
    mod = load_by_path(NOTEBOOKS / "induction" / "analysis" / "induction_results.py", "induction_results")
    assert mod.spread_of(0.1, 30, "ci") == pytest.approx(2.045 * 0.1 / 30**0.5)
    assert mod.spread_of(0.1, 30, "2sd") == pytest.approx(0.2)
    assert mod.spread_of(0.1, 4, "ci") == pytest.approx(3.182 * 0.1 / 2)
    assert mod.fmt_delta(-0.4) == "$-0.4$" and mod.fmt_delta(3.0) == "3.0"
    out = tmp_path / "out"
    argv = ["--data", str(data), "--out", str(out)]
    assert mod.main(argv) == 1
    assert "pass --skip-check" in capsys.readouterr().out
    assert mod.main([*argv, "--skip-check"]) == 0
    tex = (out / "induction_table.tex").read_text(encoding="utf-8")
    assert tex.startswith("% The induction table in the ICLR 2027 submission was improperly captioned.")
    for suffix in ("", "-2sd", "-ci95"):
        assert tex.count(f"tab:induction-results{suffix}}}") == 1
    assert "over 3 seeds" in tex and tex.count(r"\addlinespace") == 3
    assert r"Gemma4 E2B-it & $\mathbf{0.889 \pm 0.111}$ &" in tex
    summary = json.loads((out / "induction_summary.json").read_text(encoding="utf-8"))
    assert "improperly captioned" in summary["note"] and list(summary["spreads"]) == ["sd", "2sd", "ci"]
    assert list(summary["models"]) == ["gemma-4-e2b", "glm-4.7"]
    assert summary["models"]["glm-4.7"]["deltas"]["intens-extens"] == pytest.approx(66.7)
    assert "0 of 16 cells match" in capsys.readouterr().out


def test_review_arm_is_reported_when_present_but_not_in_the_published_protocol(tmp_path):
    assert repro.ABLATION_ARMS == tuple(ABLATION_CONDITIONS) == ("related_intens",)
    assert "related_intens" not in repro.load_protocol()["arms"]
    for seed in range(3):
        for arm, correct in CORRECT.items():
            _write(tmp_path, "glm-4.7", seed, arm, correct - seed)
    assert repro.report(tmp_path) == REPORT_WITHOUT_REVIEW
    assert {arm for _, arm in repro.load_cells(tmp_path)} == set(ARMS)
    for seed in range(3):
        _write(tmp_path, "glm-4.7", seed, "related_intens", 5 - seed)
    cells = repro.load_cells(tmp_path)
    assert cells["glm-4.7", "related_intens"] == pytest.approx({0: 5 / 9, 1: 4 / 9, 2: 3 / 9})
    assert set(repro.load_cells(tmp_path, arms=ARMS)) == {("glm-4.7", arm) for arm in ARMS}
    lines = repro.report(tmp_path).splitlines()
    assert set(REPORT_WITHOUT_REVIEW.splitlines()) <= set(lines), "the published rows are untouched"
    rows = {line.split()[0]: line.split() for line in lines}
    assert rows["related_intens"] == ["related_intens", "0.444", "0.111"], "no published value exists"
    assert rows["related_intens-extens"] == ["related_intens-extens", "+22.2"]
    assert list(rows).index("related_intens") > list(rows).index("extens")
