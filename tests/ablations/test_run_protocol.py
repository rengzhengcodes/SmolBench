"""Offline tests of ``run_protocol.py`` against the shared OpenAI stub."""

import json
import re
import shutil
from datetime import datetime, timezone
from unittest.mock import call, create_autospec

import pytest
from conftest import StubTokenizer

from test_bedrock_trio import (
    HIGH,
    NEMO,
    _arms,
    _final,
    _lines,
    _load_driver,
    _proof_response,
    bt,
)

from smolbench.io.result_files import yaml_loads
from smolbench.experiments.run_config import load_run, parse_seeds
from tests._paths import REPO_ROOT
from tests.fakes import _argv, raiser

HORN = {"study": "horn", "model": NEMO.key}
SMOKE_HORN = HORN | {"smoke": True}
SMOKE_URI = f"{bt.RESULTS_S3}/{bt.SMOKE_PREFIX}"


@pytest.fixture(name="driver")
def fixture_driver(mantle, monkeypatch):
    """``run_protocol``, and the regions it asked a token for."""
    del mantle  # Unused: requested to point every mantle URL at the stub.
    return _load_driver(monkeypatch, "run_protocol")


@pytest.fixture(name="rp")
def fixture_rp(driver):
    return driver[0]


@pytest.fixture(name="calls")
def fixture_calls(driver, fake_s3, tmp_path, monkeypatch):
    """Results under ``tmp_path``; the calls of the faked probe and bucket."""
    del fake_s3  # Unused: the fixture routes the S3 client to a fake bucket.
    calls = {"mint": driver[1], "probe": 0, "bucket": []}

    def pick_reasoning_args(model, region):
        del model, region  # Unused: the driver passes them to the real one.
        calls["probe"] += 1
        return HIGH, [{}]

    monkeypatch.setattr(bt, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(bt, "RUNGS_DIR", tmp_path / "rungs")
    monkeypatch.setattr(bt, "pick_reasoning_args", pick_reasoning_args)
    monkeypatch.setattr(bt, "check_bucket", calls["bucket"].append)
    return calls


@pytest.fixture(name="run")
def fixture_run(rp, calls, tmp_path):
    """Run a run file whose one entry holds ``keys`` and check the exit code."""
    del calls  # Unused: requested for its fakes.

    def run(code=0, **keys):
        assert rp.main(_argv(tmp_path, **keys)) == code

    return run


@pytest.fixture(name="induction")
def fixture_induction(run, monkeypatch):
    """Run one induction seed under the stub tokenizer, by default unchecked."""
    run_study = bt.load_run_study()
    monkeypatch.setattr(run_study, "for_model", lambda _model: StubTokenizer())
    keys = SMOKE_HORN | {"study": "induction", "seeds": [0]}
    return lambda code=0, **kw: run(
        code, **keys | {"skip_prompt_check": True} | kw
    )


def _posts(mantle):
    return [
        r for r in mantle.requests if r["path"].endswith("/chat/completions")
    ]


@pytest.mark.parametrize(
    "text, seeds",
    [
        ("100-103", [100, 101, 102, 103]),
        ("100,105", [100, 105]),
        ("7", [7]),
        ("0-1, 5,1", [0, 1, 5]),
        ("3-3", [3]),
        ("0,2,5-7", [0, 2, 5, 6, 7]),
        ("7,2,2,4-5", [7, 2, 4, 5]),
        (" 1-2", [1, 2]),
    ],
)
def test_parse_seeds(text, seeds):
    assert parse_seeds(text) == seeds


@pytest.mark.parametrize(
    "text", ["", "a", "5-3", "-3", "3-", "1,,2", "1-2-3", "1.5"]
)
def test_parse_seeds_rejects_malformed_lists(text):
    with pytest.raises(ValueError, match="seed list"):
        parse_seeds(text)


def test_defaults_are_the_protocol_and_smoke_switches_them(rp, tmp_path):
    def load(study, **keys):
        argv = _argv(tmp_path, study=study, model="m", **keys)
        return load_run(*argv, rp.ProtocolRun)

    ind, horn = load("induction"), load("horn")
    assert ind.seeds == list(range(30))
    assert ind.concurrency == 12 and not ind.smoke
    want = {
        "deadline": None,
        "seeds": list(range(100, 200)),
        "reps": 3,
        "arms": list(bt.HORN_ARMS),
        "concurrency": 24,
        "max_consecutive_failures": 8,
        "push_every": 200,
    }
    assert horn.model_dump(include=set(want)) == want
    smoke = load("horn", smoke=True)
    assert load("induction", smoke=True).seeds == [0, 1]
    assert (smoke.seeds, smoke.reps) == ([100, 101], 1)
    assert load("horn", smoke=True, seeds="100", reps=2).reps == 2
    for seeds in ("100-102", [100, 101, 102, 100]):
        assert load("horn", seeds=seeds).seeds == [100, 101, 102]
    assert load("horn", deadline=None) == horn
    for key in ("seeds", "reps", "arms", "concurrency"):
        problem = rf"horn\.{key}: Input should be a valid"
        for is_smoke in (False, True):
            with pytest.raises(ValueError, match=problem):
                load("horn", smoke=is_smoke, **{key: None})


def test_the_committed_file_is_the_protocol_for_every_model_and_a_smoke_run(rp):
    path = REPO_ROOT / "notebooks" / "ablations" / "configs" / "protocol.yaml"
    runs = {
        name: load_run(path, name, rp.ProtocolRun)
        for name in yaml_loads(path.read_text())["runs"]
    }
    assert runs.pop("smoke").smoke
    assert runs.pop("report") == rp.ReportRun(study="report")
    schemas = {"induction": rp.InductionRun, "horn": rp.HornRun}
    assert runs == {
        f"{model}-{study}": schema(study=study, model=model)
        for model in bt.TRIO
        for study, schema in schemas.items()
    }


def _by_name(fake_s3):
    """Map the first part of an object's file name to (key, body)."""
    return {
        key.rsplit("/", 1)[1].split("--")[0]: (key, body)
        for key, body in fake_s3.objects.items()
    }


def test_horn_smoke_uses_its_own_token_and_writes_under_the_smoke_folder(
    run, calls, mantle, fake_s3, tmp_path, capsys, caplog
):
    _proof_response(mantle, tmp_path, reasoning="plan")
    run(**SMOKE_HORN, arms=["lem"], seeds="100", reps=2)
    rows = tmp_path / f"results/{bt.SMOKE_PREFIX}/horn/{NEMO.key}.jsonl"
    assert len(_lines(rows)) == 2
    # A smoke run stays out of the protocol folder and prefix.
    assert not (tmp_path / "results" / "horn").exists()
    prefix = f"bedrock-trio/{bt.SMOKE_PREFIX}"
    stored = _by_name(fake_s3)
    assert set(stored) == {"rows", "probes"} and len(fake_s3.objects) == 2
    key, body = stored["rows"]
    assert key.startswith(f"{prefix}/deduction/horn/")
    assert body == rows.read_bytes()
    # The record of the reasoning probe, also kept beside the results.
    key, body = stored["probes"]
    assert re.fullmatch(rf"{prefix}/probes/probes--[\dT.]+Z\.json", key)
    assert json.loads(body) == {
        "region": "us-east-1",
        "ids": {NEMO.key: NEMO.bedrock_id},
        "reasoning_args": {NEMO.key: HIGH},
        "probes": {NEMO.key: [{}]},
    }
    local = tmp_path / "results" / key.removeprefix("bedrock-trio/")
    assert local.read_bytes() == body
    # The stub's listing does not name the model.
    assert f"{NEMO.bedrock_id!r} not in GET /models" in caplog.text
    assert calls == {"mint": ["us-east-1"], "probe": 1, "bucket": [SMOKE_URI]}
    posts = _posts(mantle)
    # Not the stale token.
    tokens = [post["headers"]["Authorization"] for post in posts]
    assert tokens == ["Bearer for us-east-1"] * 2
    assert posts[0]["body"]["reasoning_effort"] == "high"
    assert posts[0]["body"]["model"] == NEMO.bedrock_id
    printed = capsys.readouterr().out
    assert "2 rows written by this call" in printed
    assert "lem" in printed
    assert "verdict:success" in printed
    assert f"{NEMO.key} horn: seeds 100 x 2 reps, arms lem" in printed
    assert "deadline none" in printed


@pytest.mark.parametrize("taken", ["bucket", "folder"])
def test_a_probe_record_whose_stamp_is_taken_gets_the_next_second(
    run, calls, mantle, fake_s3, tmp_path, monkeypatch, taken
):
    """A collision after the billed probe neither ends the run nor replaces."""
    now = datetime(2026, 11, 16, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(bt, "utcnow", lambda: now)
    names = [f"probes--20261116T1000{s:02}.000000Z.json" for s in (0, 1)]
    folder = f"{bt.SMOKE_PREFIX}/probes"
    key = f"bedrock-trio/{folder}/{names[0]}"
    local = tmp_path / "results" / folder
    if taken == "bucket":
        fake_s3.objects[key] = b"other"
    else:
        local.mkdir(parents=True)
        (local / names[0]).write_bytes(b"other")
    _proof_response(mantle, tmp_path, reasoning="plan")
    run(**SMOKE_HORN, arms=["lem"], seeds="100")
    assert calls["probe"] == 1
    if taken == "bucket":
        assert fake_s3.objects[key] == b"other"
        assert not (local / names[0]).exists()
    else:
        assert key not in fake_s3.objects
        assert (local / names[0]).read_bytes() == b"other"
    body = fake_s3.objects[f"bedrock-trio/{folder}/{names[1]}"]
    assert (local / names[1]).read_bytes() == body
    assert json.loads(body)["ids"] == {NEMO.key: NEMO.bedrock_id}


def _no_rows(*_args, out, **_kw):
    """Stand in for ``run_horn``: leave an empty rows file."""
    out.parent.mkdir(parents=True, exist_ok=True)
    out.touch()
    return []


def test_the_run_gets_every_option_and_the_bucket_check_the_prefix_of_the_run(
    run, calls, tmp_path, monkeypatch, capsys
):
    run_horn = create_autospec(bt.run_horn, side_effect=_no_rows)
    monkeypatch.setattr(bt, "run_horn", run_horn)
    monkeypatch.setattr(
        bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path
    )
    passed = {
        "arms": ["lem", "pad"],
        "concurrency": 8,
        "max_consecutive_failures": 3,
        "push_every": 7,
    }
    keys = HORN | passed
    keys |= {"seeds": "100-101", "reps": 3, "region": "us-west-2"}
    keys["deadline"] = "2099-01-01T00:00:00Z"
    args = (NEMO, "us-west-2", HIGH, tmp_path, [100, 101], 3)
    want = passed | {"deadline": datetime(2099, 1, 1, tzinfo=timezone.utc)}
    results = tmp_path / "results"
    run(**keys, smoke=True)
    out = results / f"{bt.SMOKE_PREFIX}/horn/{NEMO.key}.jsonl"
    assert run_horn.call_args == call(*args, **want, s3_uri=SMOKE_URI, out=out)
    assert calls["bucket"] == [SMOKE_URI]
    # Without smoke: the protocol prefix and folder.
    run(**keys)
    out = results / f"horn/{NEMO.key}.jsonl"
    want |= {"s3_uri": bt.RESULTS_S3, "out": out}
    assert run_horn.call_args == call(*args, **want)
    assert calls["bucket"][1:] == [bt.RESULTS_S3]
    assert "seeds 100-101 x 3 reps" in capsys.readouterr().out


@pytest.mark.parametrize(
    "name, error, code",
    [
        ("pick_reasoning_args", RuntimeError("no reasoning candidate"), 1),
        ("run_horn", bt.HornRunStopped("8 consecutive cells failed"), 2),
        ("run_horn", RuntimeError("another sweep holds the lock"), 1),
    ],
)
def test_an_error_is_logged_and_exits_with_1_or_a_stopped_horn_run_with_2(
    run, tmp_path, monkeypatch, caplog, name, error, code
):
    monkeypatch.setattr(
        bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path
    )
    # A model that does not reason ends the run before any study.
    monkeypatch.setattr(bt, "run_horn", raiser(AssertionError("must not run")))

    def fail(*args, **kw):
        if name == "run_horn":
            _no_rows(*args, **kw)
        raise error

    monkeypatch.setattr(bt, name, fail)
    run(code, **SMOKE_HORN)
    assert str(error) in caplog.text and "must not run" not in caplog.text


def test_an_unknown_model_exits_with_1_and_costs_nothing(
    run, calls, mantle, capsys
):
    run(1, **SMOKE_HORN | {"model": "gpt-nope"})
    err = capsys.readouterr().err
    assert "unknown model 'gpt-nope'" in err
    assert all(key in err for key in bt.TRIO), err
    assert not calls["mint"] and mantle.requests == []


def test_the_deadline_is_an_aware_instant_and_a_naive_one_is_refused(
    rp, tmp_path
):
    def deadline(value):
        argv = _argv(tmp_path, study="horn", model="m", deadline=value)
        return load_run(*argv, rp.ProtocolRun).deadline

    # The last one is unquoted in the file.
    offset = "2026-11-16T11:30:00+01:00"
    instant = datetime(2026, 11, 16, 10, 30, tzinfo=timezone.utc)
    for value in ("2026-11-16T10:30:00Z", offset, yaml_loads(offset)):
        assert deadline(value) == instant
    naive = "2026-11-16T10:30:00"
    for value, problem in (
        (naive, "Input should have timezone info"),
        (yaml_loads(naive), "Input should have timezone info"),
        ("tomorrow", ".*Invalid isoformat string: 'tomorrow'"),
    ):
        with pytest.raises(ValueError, match=f"horn.deadline: {problem}"):
            deadline(value)


def test_a_past_deadline_exits_zero_without_authenticating_or_sending(
    run, calls, mantle, tmp_path, capsys
):
    _proof_response(mantle, tmp_path, reasoning="plan")
    past = {"seeds": "100", "deadline": "2020-01-01T00:00:00Z"}
    run(**SMOKE_HORN, **past, arms=["lem"])
    assert mantle.requests == []
    assert not calls["mint"] and calls["probe"] == 0
    assert "deadline has passed" in capsys.readouterr().out
    assert not (tmp_path / "results").exists()


def test_induction_checks_the_prompts_unless_told_to_skip(
    induction, mantle, tmp_path, monkeypatch, capsys
):
    mantle.default_response = _final("280", reasoning="2520 / 9")
    checked = []

    def check_prompts(mine, released, tokenizer):
        del mine, tokenizer  # Unused: the driver passes them to the real one.
        checked.append(released)
        return [{"added_lines": 1, "pad_tokens": 0}]

    monkeypatch.setattr(
        bt, "released_queries", lambda key, seed: {"released": (key, seed)}
    )
    monkeypatch.setattr(bt, "check_induction_prompts", check_prompts)
    induction()
    assert not checked
    assert len(_posts(mantle)) == 36, "four arms x 9 questions"
    smoke_dir = tmp_path / "results" / bt.SMOKE_PREFIX
    seed_dir = smoke_dir / f"induction/induction/{NEMO.key}/seed=0"
    assert _arms(seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    printed = capsys.readouterr().out
    assert "'unreasoned': 0" in printed and "extens" in printed
    induction(skip_prompt_check=False)
    assert checked == [{"released": (NEMO.key, 0)}]


def test_an_unreasoned_answer_ends_a_run_of_either_study_in_an_error(
    run, induction, mantle, tmp_path, monkeypatch, caplog
):
    mantle.default_response = _final("280")
    induction(1)
    problem = "answers without reasoning: {'%s %s': "
    assert problem % (NEMO.key, "extens") in caplog.text
    _proof_response(mantle, tmp_path)
    keys = SMOKE_HORN | {"seeds": "100", "reps": 1}
    run(1, **keys, arms=["lem"])
    assert problem % (NEMO.key, "lem") in caplog.text
    # Also when repeated failures stopped the run: exit code 2 would invite a
    # rerun.
    monkeypatch.setattr(mantle, "reply", lambda _body: (400, {"error": {}}))
    caplog.clear()
    run(1, **keys, arms=["lem", "pad"], max_consecutive_failures=1)
    assert "1 consecutive" in caplog.text
    assert problem % (NEMO.key, "lem") in caplog.text


def test_a_failed_listing_is_a_warning_and_the_run_goes_on(
    run, mantle, tmp_path, monkeypatch, caplog
):
    _proof_response(mantle, tmp_path, reasoning="plan")
    answer = mantle.reply
    monkeypatch.setattr(
        mantle, "reply", lambda b: (500, {}) if b is None else answer(b)
    )
    run(**SMOKE_HORN, arms=["lem"], seeds="100")
    assert "GET /v1/models failed: 500" in caplog.text
    assert len(_posts(mantle)) == 1


def test_a_report_mirrors_the_bucket_and_sends_no_request(
    run, induction, calls, mantle, fake_s3, tmp_path, capsys, caplog
):
    mantle.default_response = _final("280", reasoning="2520 / 9")
    induction()
    _proof_response(mantle, tmp_path, reasoning="plan")
    run(**SMOKE_HORN, arms=["lem"], seeds="100")
    smoke = tmp_path / "results" / bt.SMOKE_PREFIX
    rows = smoke / f"horn/{NEMO.key}.jsonl"
    stored, body = dict(fake_s3.objects), rows.read_bytes()
    sent, minted = len(mantle.requests), list(calls["mint"])
    # As on a fresh checkout.
    shutil.rmtree(tmp_path / "results")
    capsys.readouterr()
    run(study="report", smoke=True)
    assert rows.read_bytes() == body
    seed_dir = smoke / f"induction/induction/{NEMO.key}/seed=0"
    assert _arms(seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    printed = capsys.readouterr().out
    assert f"  {NEMO.key} related_intens: {{'replicates': 1" in printed
    assert f"  {NEMO.key} lem: {{'rows': 1" in printed
    # The published cells, from the committed file.
    assert "deepseek-v3.1 m64 lem: pass 64.0% of 300" in printed
    assert f"{NEMO.key} m20 rep: pass 61.3% of 300" in printed
    # Neither a file that a run is writing nor an unreasoned answer passes.
    with bt.sweep.lock_rows(rows):
        run(1, study="report", smoke=True)
    assert "is locked" in caplog.text
    row = json.loads(body) | {"reasoning": ""}
    rows.write_text(json.dumps(row) + "\n")
    run(1, study="report", smoke=True)
    assert "answers without reasoning" in caplog.text
    assert (len(mantle.requests), calls["mint"]) == (sent, minted)
    assert fake_s3.objects == stored
    # The protocol prefix holds nothing here.
    run(study="report")
    assert calls["bucket"][-1] == bt.RESULTS_S3


BAD_VALUES = {
    "max_consecutive_failures": [-1],
    "concurrency": [0, 1.5, "8"],
    "push_every": [0],
    "reps": [0],
    "deadline": ["2026-11-16T10:30:00", 1794825000],
    "arms": [["nope"], []],
    "seeds": [[], [-1], "3-", 7],
    "study": ["nope", None],
    "skip_prompt_check": [True, False],
    # No longer keys.
    "s3": [True, False],
    "rep_indices": [[0]],
    "rows_label": ["east-1"],
    "ramp_start": [2],
    "ramp_minutes": [30],
}


@pytest.mark.parametrize(
    "bad",
    [{key: value} for key, values in BAD_VALUES.items() for value in values]
    + [{"push_every": 200, "study": "induction"}],
)
def test_bad_values_are_errors_before_any_billed_call(run, calls, mantle, bad):
    horn_only = {} if "study" in bad else {"reps": 3}
    problem = rf"config\.yaml:\n  runs\.one\b.*\b{next(iter(bad))}\b"
    with pytest.raises(SystemExit, match=problem) as err:
        run(**SMOKE_HORN | {"concurrency": 8} | horn_only | bad)
    # A message as the code exits with 1, not 2, which here means "stopped after
    # failures: run again".
    assert isinstance(err.value.code, str)
    assert not calls["mint"]
    assert calls["probe"] == 0
    assert not _posts(mantle)
