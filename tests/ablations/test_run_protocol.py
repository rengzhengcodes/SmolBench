"""Offline tests for ``notebooks/ablations/run_protocol.py``.

They run against the shared OpenAI stub.
"""

import inspect
import os
import sys
from datetime import datetime, timezone

import pytest
from conftest import StubTokenizer

from test_bedrock_trio import (
    HIGH,
    NEMO,
    _final,
    _lines,
    _proof_response,
    bt,
)

from smolbench.io.result_files import yaml_loads
from smolbench.experiments.run_config import load_run, parse_seeds
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import _argv, raiser

SMOKE_HORN = {"study": "horn", "smoke": True, "s3": False, "model": NEMO.key}


@pytest.fixture(name="rp")
def fixture_rp(monkeypatch):
    """``run_protocol`` sharing this suite's ``bedrock_trio``.

    So monkeypatches of ``bt`` apply.
    """
    monkeypatch.setitem(sys.modules, "bedrock_trio", bt)
    return load_by_path(
        "notebooks/ablations/run_protocol.py", "run_protocol_under_test"
    )


@pytest.fixture(name="cli")
def fixture_cli(rp, mantle, tmp_path, monkeypatch):
    """The driver on the stub, with results under ``tmp_path``.

    Authentication and the probe are faked.
    """
    del mantle  # Unused: requested to point every mantle URL at the stub.
    calls = {"mint": 0, "probe": 0, "bucket": []}

    def mint_token(
        region,
    ):  # like the real one, it keeps a token already in the environment
        del region  # Unused: the driver passes it to the real mint_token.
        calls["mint"] += 1
        monkeypatch.setenv(
            "AWS_BEARER_TOKEN_BEDROCK",
            os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or "tok",
        )

    def pick_reasoning_args(model, region):
        del model, region  # Unused: the driver passes them to the real one.
        calls["probe"] += 1
        return HIGH, [{}]

    monkeypatch.setattr(bt, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(bt, "RUNGS_DIR", tmp_path / "rungs")
    monkeypatch.setattr(
        bt, "horn_m", lambda _key: 2
    )  # the rung the other tests render
    monkeypatch.setattr(bt, "mint_token", mint_token)
    monkeypatch.setattr(bt, "pick_reasoning_args", pick_reasoning_args)
    monkeypatch.setattr(bt, "check_bucket", calls["bucket"].append)
    monkeypatch.setenv(
        "AWS_BEARER_TOKEN_BEDROCK", "stale"
    )  # another session's token, which the driver drops
    return rp, calls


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
        return load_run(
            *_argv(tmp_path, study=study, model="m", **keys), rp.ProtocolRun
        )

    ind, horn = load("induction"), load("horn")
    assert (
        ind.seeds == list(range(30)) and ind.concurrency == 12 and not ind.smoke
    )
    assert (
        horn.seeds == list(range(100, 200))
        and horn.reps == 3
        and horn.arms == list(bt.HORN_ARMS)
    )
    assert (
        horn.concurrency,
        horn.max_consecutive_failures,
        horn.push_every,
        horn.deadline,
    ) == (24, 8, 200, None)
    assert (
        horn.rep_indices,
        horn.rows_label,
        horn.ramp_start,
        horn.ramp_minutes,
    ) == (None, None, None, 30)
    smoke = load("horn", smoke=True)
    assert load("induction", smoke=True).seeds == [0, 1] and (
        smoke.seeds,
        smoke.reps,
    ) == ([100, 101], 1)
    assert load("horn", smoke=True, seeds="100", reps=2).reps == 2
    assert (
        load("horn", seeds="100-102").seeds
        == load("horn", seeds=[100, 101, 102, 100]).seeds
        == [100, 101, 102]
    )
    for given, indices in (
        ([0, 2], [0, 2]),
        ([1], [1]),
        ([2, 0], [2, 0]),
        ([1, 1], [1]),
    ):
        assert load("horn", rep_indices=given).rep_indices == indices
    nulls = dict.fromkeys(
        ("rep_indices", "rows_label", "ramp_start", "deadline")
    )
    assert (
        load("horn", **nulls) == horn
        and load("horn", smoke=True, **nulls) == smoke
    ), "null is their default"
    for key in ("seeds", "reps", "arms", "concurrency", "ramp_minutes"):
        for is_smoke in (False, True):
            with pytest.raises(
                ValueError, match=rf"horn\.{key}: Input should be a valid"
            ):
                load("horn", smoke=is_smoke, **{key: None})


def test_the_committed_file_is_the_protocol_for_every_model_and_a_smoke_run(rp):
    path = REPO_ROOT / "notebooks" / "ablations" / "configs" / "protocol.yaml"
    runs = {
        name: load_run(path, name, rp.ProtocolRun)
        for name in yaml_loads(path.read_text())["runs"]
    }
    assert runs.pop("smoke").smoke
    schemas = {"induction": rp.InductionRun, "horn": rp.HornRun}
    assert runs == {
        f"{model}-{study}": schema(study=study, model=model)
        for model in bt.TRIO
        for study, schema in schemas.items()
    }


def test_horn_smoke_uses_its_own_token_and_writes_under_the_smoke_folder(
    cli, mantle, tmp_path, capsys
):
    rp, calls = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    assert (
        rp.main(
            _argv(tmp_path, **SMOKE_HORN, arms=["lem"], seeds="100", reps=2)
        )
        == 0
    )
    assert (
        len(
            _lines(
                tmp_path
                / "results"
                / bt.SMOKE_PREFIX
                / "horn"
                / f"{NEMO.key}.jsonl"
            )
        )
        == 2
    )
    assert not (
        tmp_path / "results" / "horn"
    ).exists(), "a smoke run stays out of the protocol folder"
    assert calls == {
        "mint": 1,
        "probe": 1,
        "bucket": [],
    }, "s3: false skips the bucket check"
    posts = _posts(mantle)
    assert len(posts) == 2 and {
        r["headers"]["Authorization"] for r in posts
    } == {"Bearer tok"}, "not the stale token"
    assert (
        posts[0]["body"]["reasoning_effort"] == "high"
        and posts[0]["body"]["model"] == NEMO.bedrock_id
    )
    printed = capsys.readouterr().out
    assert (
        "2 rows written by this call" in printed
        and "lem" in printed
        and "verdict:success" in printed
    )
    assert (
        f"{NEMO.key} horn: seeds 100 x 2 reps, arms lem" in printed
        and "deadline none" in printed
    )


def test_the_run_gets_every_option_and_the_bucket_check_the_prefix_of_the_run(
    cli, tmp_path, monkeypatch, capsys
):
    rp, calls = cli
    seen, signature = {}, inspect.signature(bt.run_horn)

    def fake_run_horn(model, region, reasoning, rung, seeds, reps, **kw):
        signature.bind(model, region, reasoning, rung, seeds, reps, **kw)
        seen.update(
            model=model.key,
            region=region,
            reasoning=reasoning,
            seeds=seeds,
            reps=reps,
            **kw,
        )
        return []

    monkeypatch.setattr(bt, "run_horn", fake_run_horn)
    monkeypatch.setattr(
        bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path
    )
    keys = {
        "study": "horn",
        "model": NEMO.key,
        "arms": ["lem", "pad"],
        "seeds": "100-101",
        "reps": 3,
        "concurrency": 8,
        "deadline": "2099-01-01T00:00:00Z",
        "max_consecutive_failures": 3,
        "push_every": 7,
        "region": "us-west-2",
    }
    want = {
        "model": NEMO.key,
        "region": "us-west-2",
        "reasoning": HIGH,
        "seeds": [100, 101],
        "reps": 3,
        "arms": ["lem", "pad"],
        "concurrency": 8,
        "max_consecutive_failures": 3,
        "push_every": 7,
        "deadline": datetime(2099, 1, 1, tzinfo=timezone.utc),
        "rep_indices": None,
        "ramp_start": None,
        "ramp_minutes": 30,
    }
    smoke_uri, results = (
        f"{bt.RESULTS_S3}/{bt.SMOKE_PREFIX}",
        tmp_path / "results",
    )
    assert rp.main(_argv(tmp_path, **keys, smoke=True)) == 0
    smoke_out = results / bt.SMOKE_PREFIX / "horn" / f"{NEMO.key}.jsonl"
    assert seen == want | {"s3_uri": smoke_uri, "out": smoke_out}
    assert (
        calls["bucket"] == [smoke_uri]
        and "ramp none" in capsys.readouterr().out
    )
    # Without smoke: the protocol prefix and folder. A label, a filter and a
    # ramp reach the run too.
    assert (
        rp.main(
            _argv(
                tmp_path,
                **keys,
                rep_indices=[0, 2],
                rows_label="east-1",
                ramp_start=2,
                ramp_minutes=0.5,
            )
        )
        == 0
    )
    assert seen == want | {
        "s3_uri": bt.RESULTS_S3,
        "out": results / "horn" / f"{NEMO.key}--east-1.jsonl",
        "rep_indices": [0, 2],
        "ramp_start": 2,
        "ramp_minutes": 0.5,
    }
    assert calls["bucket"][1:] == [bt.RESULTS_S3]
    printed = capsys.readouterr().out
    assert (
        ", rep indices 0,2, rows label east-1, "
        "ramp 2 doubling every 0.5 min to 8" in printed
    )
    assert "ramp none" not in printed


def test_a_model_that_does_not_reason_ends_the_run_before_any_study(
    cli, tmp_path, monkeypatch, caplog
):
    rp, _ = cli
    monkeypatch.setattr(
        bt,
        "pick_reasoning_args",
        raiser(RuntimeError("no reasoning candidate worked: []")),
    )
    monkeypatch.setattr(
        bt,
        "run_horn",
        raiser(AssertionError("the study must not run unreasoned")),
    )
    assert rp.main(_argv(tmp_path, **SMOKE_HORN)) == 1
    assert (
        "no reasoning candidate worked" in caplog.text
        and "must not run" not in caplog.text
    )


def test_the_deadline_is_an_aware_instant_and_a_naive_one_is_refused(
    rp, tmp_path
):
    def deadline(value):
        return load_run(
            *_argv(tmp_path, study="horn", model="m", deadline=value),
            rp.ProtocolRun,
        ).deadline

    instant = datetime(2026, 11, 16, 10, 30, tzinfo=timezone.utc)
    assert (
        deadline("2026-11-16T10:30:00Z")
        == deadline("2026-11-16T11:30:00+01:00")
        == instant
    )
    assert (
        deadline(yaml_loads("2026-11-16T11:30:00+01:00")) == instant
    ), "unquoted in the file"
    for naive in ("2026-11-16T10:30:00", yaml_loads("2026-11-16T10:30:00")):
        with pytest.raises(
            ValueError, match="horn.deadline: Input should have timezone info"
        ):
            deadline(naive)
    with pytest.raises(
        ValueError,
        match="horn.deadline: .*Invalid isoformat string: 'tomorrow'",
    ):
        deadline("tomorrow")


def test_a_past_deadline_exits_zero_without_authenticating_or_sending(
    cli, mantle, tmp_path, capsys
):
    rp, calls = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    code = rp.main(
        _argv(
            tmp_path,
            **SMOKE_HORN,
            arms=["lem"],
            seeds="100",
            deadline="2020-01-01T00:00:00Z",
        )
    )
    assert code == 0 and mantle.requests == []
    assert calls["mint"] == calls["probe"] == 0
    assert "deadline has passed" in capsys.readouterr().out
    assert not (tmp_path / "results").exists()


def test_horn_run_stopped_exits_with_2_and_other_errors_with_1(
    cli, mantle, tmp_path, monkeypatch, caplog, capsys
):
    rp, calls = cli
    monkeypatch.setattr(
        bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path
    )
    stopped = bt.HornRunStopped(
        "8 consecutive cells failed; last error: HTTPError: 401"
    )
    monkeypatch.setattr(bt, "run_horn", raiser(stopped))
    assert rp.main(_argv(tmp_path, **SMOKE_HORN)) == 2
    assert "8 consecutive cells failed" in caplog.text
    monkeypatch.setattr(
        bt, "run_horn", raiser(RuntimeError("another sweep holds the lock"))
    )
    assert rp.main(_argv(tmp_path, **SMOKE_HORN)) == 1
    minted = calls["mint"]
    assert rp.main(_argv(tmp_path, **SMOKE_HORN | {"model": "gpt-nope"})) == 1
    err = capsys.readouterr().err
    assert "unknown model 'gpt-nope'" in err and all(
        key in err for key in bt.TRIO
    )
    assert (
        calls["mint"] == minted and mantle.requests == []
    ), "an unknown model costs nothing"


def test_induction_checks_the_prompts_unless_told_to_skip(
    cli, mantle, tmp_path, monkeypatch, capsys
):
    rp, _ = cli
    monkeypatch.setattr(
        bt.load_run_study(), "for_model", lambda _model: StubTokenizer()
    )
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
    keys = SMOKE_HORN | {"study": "induction", "seeds": [0]}
    assert (
        rp.main(_argv(tmp_path, **keys, skip_prompt_check=True)) == 0
        and not checked
    )
    assert len(_posts(mantle)) == 36, "four arms x 9 questions"
    seed_dir = (
        tmp_path
        / "results"
        / bt.SMOKE_PREFIX
        / "induction"
        / "induction"
        / NEMO.key
        / "seed=0"
    )
    assert sorted(
        p.name.split("--")[0] for p in seed_dir.glob("*.yaml")
    ) == sorted(bt.INDUCTION_ARMS)
    printed = capsys.readouterr().out
    assert "'unreasoned': 0" in printed and "extens" in printed
    assert rp.main(_argv(tmp_path, **keys)) == 0 and checked == [
        {"released": (NEMO.key, 0)}
    ]


BAD_VALUES = {
    "rep_indices": [["a"], [-1], [], "0,2", [1.5], [True], [3]],
    "rows_label": ["", "a/b", "a b", "a\n"],
    "ramp_start": [0, "x", 9],
    "ramp_minutes": [0, -2, float("nan"), float("inf")],
    "max_consecutive_failures": [-1],
    "concurrency": [0, 1.5, "8"],
    "push_every": [0],
    "reps": [0],
    "deadline": ["2026-11-16T10:30:00", 1794825000],
    "arms": [["nope"], []],
    "seeds": [[], [-1], "3-", 7],
    "study": ["nope", None],
    "skip_prompt_check": [True, False],
    "s3": [None, "no"],
}


@pytest.mark.parametrize(
    "bad",
    [{key: value} for key, values in BAD_VALUES.items() for value in values]
    + [{"push_every": 200, "study": "induction"}],
)
def test_bad_values_are_errors_before_any_billed_call(
    cli, mantle, tmp_path, bad
):
    rp, calls = cli
    horn_only = {} if "study" in bad else {"reps": 3}
    with pytest.raises(
        SystemExit,
        match=rf"config\.yaml:\n  runs\.one\b.*\b{next(iter(bad))}\b",
    ) as err:
        rp.main(
            _argv(tmp_path, **SMOKE_HORN | {"concurrency": 8} | horn_only | bad)
        )
    # A message as the code exits with 1, not 2, which here means "stopped after
    # failures: run again".
    assert (
        isinstance(err.value.code, str)
        and calls["mint"] == 0
        and calls["probe"] == 0
        and not _posts(mantle)
    )


def test_labelled_run_writes_own_file_summary_says_how_to_refresh_main_one(
    cli, mantle, fake_s3, tmp_path, capsys
):
    del fake_s3  # Unused: requested to replace the S3 client by a fake.
    rp, _ = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    keys = {
        "study": "horn",
        "smoke": True,
        "model": NEMO.key,
        "arms": ["lem"],
        "seeds": "100",
        "reps": 3,
        "rep_indices": [1],
        "rows_label": "east-2",
        "ramp_start": 2,
        "ramp_minutes": 0.5,
    }
    assert rp.main(_argv(tmp_path, **keys)) == 0
    smoke_dir = tmp_path / "results" / bt.SMOKE_PREFIX
    folder = smoke_dir / "horn"
    written = sorted(f.name for f in folder.iterdir())
    assert written == [
        f"{NEMO.key}--east-2.jsonl"
    ], "the main file is not written"
    assert len(_posts(mantle)) == 1
    printed = capsys.readouterr().out
    assert (
        "1 rows written by this call" in printed
        and "is a working copy" in printed
    )
    assert ", ramp 2 doubling every 0.5 min to " in printed
    assert (
        f"{NEMO.key}.jsonl" in printed
        and "pull_horn_rows" in printed
        and bt.RESULTS_S3 in printed
    )
    assert "lem: " in printed, "the counts come from the labelled file"
    # The printed command does what it says: it fills the main file with every
    # row of the bucket.
    assert (
        bt.pull_horn_rows(
            NEMO.key,
            f"{bt.RESULTS_S3}/{bt.SMOKE_PREFIX}",
            results_dir=smoke_dir,
        )
        == 1
    )
    assert len((folder / f"{NEMO.key}.jsonl").read_text().splitlines()) == 1
    # Without a bucket nothing links the working copy to the main file, and the
    # summary says that.
    assert (
        rp.main(
            _argv(tmp_path, **keys | {"s3": False, "rows_label": "local-only"})
        )
        == 0
    )
    assert "nothing links it to" in capsys.readouterr().out
