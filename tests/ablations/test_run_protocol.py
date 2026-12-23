"""Offline tests for ``notebooks/ablations/run_protocol.py`` against the shared OpenAI stub."""
# pylint: disable=redefined-outer-name,unused-argument  # fixtures are imported and requested by name
import argparse
import inspect
import os
import sys
from datetime import datetime, timezone

import pytest
from conftest import StubTokenizer
# pylint: disable-next=unused-import
from test_bedrock_trio import HIGH, NEMO, _final, _lines, _proof_response, bt, mantle  # noqa: F401
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import raiser

SMOKE_HORN = ["horn", "--smoke", "--no-s3", "--model", NEMO.key]


@pytest.fixture
def rp(monkeypatch):
    """``run_protocol`` sharing this suite's ``bedrock_trio``, so monkeypatches of ``bt`` apply."""
    monkeypatch.setitem(sys.modules, "bedrock_trio", bt)
    return load_by_path(REPO_ROOT / "notebooks" / "ablations" / "run_protocol.py", "run_protocol_under_test")


@pytest.fixture
def cli(rp, mantle, tmp_path, monkeypatch):
    """The CLI on the stub, with authentication and the probe faked and results under ``tmp_path``."""
    calls = {"mint": 0, "probe": 0, "bucket": []}

    def mint_token(_region):  # like the real one, it keeps a token already in the environment
        calls["mint"] += 1
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or "tok")

    def pick_reasoning_args(_model, _region):
        calls["probe"] += 1
        return HIGH, [{}]

    monkeypatch.setattr(bt, "RESULTS_DIR", tmp_path / "results")
    monkeypatch.setattr(bt, "RUNGS_DIR", tmp_path / "rungs")
    monkeypatch.setattr(bt, "horn_m", lambda _key: 2)  # the rung the other tests render
    monkeypatch.setattr(bt, "mint_token", mint_token)
    monkeypatch.setattr(bt, "pick_reasoning_args", pick_reasoning_args)
    monkeypatch.setattr(bt, "check_bucket", calls["bucket"].append)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stale")  # another session's token, which the CLI drops
    return rp, calls


def _posts(mantle):
    return [r for r in mantle.requests if r["path"].endswith("/chat/completions")]


@pytest.mark.parametrize("text, seeds", [("100-103", [100, 101, 102, 103]), ("100,105", [100, 105]),
                                         ("7", [7]), ("0-1, 5,1", [0, 1, 5]), ("3-3", [3]),
                                         ("0,2,5-7", [0, 2, 5, 6, 7]), ("7,2,2,4-5", [7, 2, 4, 5]), (" 1-2", [1, 2])])
def test_parse_seeds(text, seeds):
    assert bt.parse_seeds(text) == seeds


@pytest.mark.parametrize("text", ["", "a", "5-3", "-3", "3-", "1,,2", "1-2-3", "1.5"])
def test_parse_seeds_rejects_malformed_lists(text):
    with pytest.raises(argparse.ArgumentTypeError, match="seed"):
        bt.parse_seeds(text)


def test_defaults_are_the_protocol_and_smoke_switches_them(rp):
    def parse(*argv):
        return rp.resolve_defaults(rp.build_parser().parse_args([*argv, "--model", "m"]))

    ind, horn = parse("induction"), parse("horn")
    assert ind.seeds == list(range(30)) and ind.concurrency == 12 and not ind.smoke
    assert horn.seeds == list(range(100, 200)) and horn.reps == 3 and horn.arms == list(bt.HORN_ARMS)
    assert (horn.concurrency, horn.max_consecutive_failures, horn.push_every, horn.deadline) == (24, 8, 200, None)
    assert (horn.rep_indices, horn.rows_label, horn.ramp_start, horn.ramp_minutes) == (None, None, None, 30)
    smoke = parse("horn", "--smoke")
    assert parse("induction", "--smoke").seeds == [0, 1] and (smoke.seeds, smoke.reps) == ([100, 101], 1)
    assert parse("horn", "--smoke", "--seeds", "100", "--reps", "2").reps == 2
    for text, indices in (("0,2", [0, 2]), ("1", [1]), (" 2, 0 ", [2, 0]), ("1,1", [1])):
        assert parse("horn", "--rep-indices", text).rep_indices == indices


def test_horn_smoke_uses_its_own_token_and_writes_under_the_smoke_folder(cli, mantle, tmp_path, capsys):
    rp, calls = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    assert rp.main(SMOKE_HORN + ["--arms", "lem", "--seeds", "100", "--reps", "2"]) == 0
    assert len(_lines(tmp_path / "results" / bt.SMOKE_PREFIX / "horn" / f"{NEMO.key}.jsonl")) == 2
    assert not (tmp_path / "results" / "horn").exists(), "a smoke run stays out of the protocol folder"
    assert calls == {"mint": 1, "probe": 1, "bucket": []}, "--no-s3 skips the bucket check"
    posts = _posts(mantle)
    assert len(posts) == 2 and {r["headers"]["Authorization"] for r in posts} == {"Bearer tok"}, "not the stale token"
    assert posts[0]["body"]["reasoning_effort"] == "high" and posts[0]["body"]["model"] == NEMO.bedrock_id
    printed = capsys.readouterr().out
    assert "2 rows written by this call" in printed and "lem" in printed and "verdict:success" in printed
    assert f"{NEMO.key} horn: seeds 100 x 2 reps, arms lem" in printed and "deadline none" in printed


def test_the_run_gets_every_option_and_the_bucket_check_the_prefix_of_the_run(
    cli, tmp_path, monkeypatch, capsys
):
    rp, calls = cli
    seen, signature = {}, inspect.signature(bt.run_horn)

    def fake_run_horn(model, region, reasoning, _rung, seeds, reps, **kw):
        signature.bind(model, region, reasoning, _rung, seeds, reps, **kw)
        seen.update(model=model.key, region=region, reasoning=reasoning, seeds=seeds, reps=reps, **kw)
        return []

    monkeypatch.setattr(bt, "run_horn", fake_run_horn)
    monkeypatch.setattr(bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path)
    argv = ["horn", "--model", NEMO.key, "--arms", "lem", "pad", "--seeds", "100-101", "--reps", "3",
            "--concurrency", "8", "--deadline", "2099-01-01T00:00:00Z", "--max-consecutive-failures", "3",
            "--push-every", "7", "--region", "us-west-2"]
    want = {"model": NEMO.key, "region": "us-west-2", "reasoning": HIGH, "seeds": [100, 101], "reps": 3,
            "arms": ["lem", "pad"], "concurrency": 8, "max_consecutive_failures": 3, "push_every": 7,
            "deadline": datetime(2099, 1, 1, tzinfo=timezone.utc), "rep_indices": None, "ramp_start": None,
            "ramp_minutes": 30}
    smoke_uri, results = f"{bt.RESULTS_S3}/{bt.SMOKE_PREFIX}", tmp_path / "results"
    assert rp.main(argv + ["--smoke"]) == 0
    smoke_out = results / bt.SMOKE_PREFIX / "horn" / f"{NEMO.key}.jsonl"
    assert seen == want | {"s3_uri": smoke_uri, "out": smoke_out}
    assert calls["bucket"] == [smoke_uri] and "ramp none" in capsys.readouterr().out
    # Without --smoke: the protocol prefix and folder. A label, a filter and a ramp reach the run too.
    assert rp.main(argv + ["--rep-indices", "0,2", "--rows-label", "east-1", "--ramp-start", "2",
                           "--ramp-minutes", "0.5"]) == 0
    assert seen == want | {"s3_uri": bt.RESULTS_S3, "out": results / "horn" / f"{NEMO.key}--east-1.jsonl",
                           "rep_indices": [0, 2], "ramp_start": 2, "ramp_minutes": 0.5}
    assert calls["bucket"][1:] == [bt.RESULTS_S3]
    printed = capsys.readouterr().out
    assert ", rep indices 0,2, rows label east-1, ramp 2 doubling every 0.5 min to 8" in printed
    assert "ramp none" not in printed


def test_a_model_that_does_not_reason_ends_the_run_before_any_study(cli, monkeypatch, caplog):
    rp, _ = cli
    monkeypatch.setattr(bt, "pick_reasoning_args", raiser(RuntimeError("no reasoning candidate worked: []")))
    monkeypatch.setattr(bt, "run_horn", raiser(AssertionError("the study must not run unreasoned")))
    assert rp.main(SMOKE_HORN) == 1
    assert "no reasoning candidate worked" in caplog.text and "must not run" not in caplog.text


def test_parse_deadline_gives_an_aware_instant_and_rejects_a_naive_one(rp):
    instant = datetime(2026, 11, 16, 10, 30, tzinfo=timezone.utc)
    assert rp.parse_deadline("2026-11-16T10:30:00Z") == instant
    assert rp.parse_deadline("2026-11-16T11:30:00+01:00") == instant
    with pytest.raises(argparse.ArgumentTypeError, match="no UTC offset"):
        rp.parse_deadline("2026-11-16T10:30:00")
    with pytest.raises(argparse.ArgumentTypeError, match="ISO 8601"):
        rp.parse_deadline("tomorrow")


def test_a_past_deadline_exits_zero_without_authenticating_or_sending(cli, mantle, tmp_path, capsys):
    rp, calls = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    code = rp.main(SMOKE_HORN + ["--arms", "lem", "--seeds", "100", "--deadline", "2020-01-01T00:00:00Z"])
    assert code == 0 and mantle.requests == []
    assert calls["mint"] == calls["probe"] == 0
    assert "deadline has passed" in capsys.readouterr().out
    assert not (tmp_path / "results").exists()


def test_horn_run_stopped_exits_with_2_and_other_errors_with_1(cli, mantle, tmp_path, monkeypatch, caplog, capsys):
    rp, calls = cli
    monkeypatch.setattr(bt, "render_horn_rung", lambda m, seeds, rungs_dir, arms: tmp_path)
    stopped = bt.HornRunStopped("8 consecutive cells failed; last error: HTTPError: 401")
    monkeypatch.setattr(bt, "run_horn", raiser(stopped))
    assert rp.main(SMOKE_HORN) == 2
    assert "8 consecutive cells failed" in caplog.text
    monkeypatch.setattr(bt, "run_horn", raiser(RuntimeError("another sweep holds the lock")))
    assert rp.main(SMOKE_HORN) == 1
    minted = calls["mint"]
    assert rp.main(SMOKE_HORN[:-1] + ["gpt-nope"]) == 1
    err = capsys.readouterr().err
    assert "unknown model 'gpt-nope'" in err and all(key in err for key in bt.TRIO)
    assert calls["mint"] == minted and mantle.requests == [], "an unknown model costs nothing"


def test_induction_checks_the_prompts_unless_told_to_skip(cli, mantle, tmp_path, monkeypatch, capsys):
    rp, _ = cli
    monkeypatch.setattr(bt.load_run_study(), "for_model", lambda _model: StubTokenizer())
    mantle.default_response = _final("280", reasoning="2520 / 9")
    checked = []

    def check_prompts(_mine, released, _tok):
        checked.append(released)
        return [{"added_lines": 1, "pad_tokens": 0}]

    monkeypatch.setattr(bt, "released_queries", lambda key, seed: {"released": (key, seed)})
    monkeypatch.setattr(bt, "check_induction_prompts", check_prompts)
    args = ["induction", "--smoke", "--no-s3", "--model", NEMO.key, "--seeds", "0"]
    assert rp.main(args + ["--skip-prompt-check"]) == 0 and checked == []
    assert len(_posts(mantle)) == 36, "four arms x 9 questions"
    seed_dir = tmp_path / "results" / bt.SMOKE_PREFIX / "induction" / "induction" / NEMO.key / "seed=0"
    assert sorted(p.name.split("--")[0] for p in seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    printed = capsys.readouterr().out
    assert "'unreasoned': 0" in printed and "extens" in printed
    assert rp.main(args) == 0 and checked == [{"released": (NEMO.key, 0)}]


BAD_VALUES = {"--rep-indices": ["a", "-1", "", "0,,2", "1.5", "3"], "--rows-label": ["", "a/b", "a b"],
              "--ramp-start": ["0", "x"], "--ramp-minutes": ["0", "-2", "nan", "inf"],
              "--max-consecutive-failures": ["-1"], "--concurrency": ["0"], "--push-every": ["0"], "--reps": ["0"],
              "--deadline": ["2026-11-16T10:30:00"], "--arms": ["nope"]}


@pytest.mark.parametrize("bad", [[flag, value] for flag, values in BAD_VALUES.items() for value in values]
                         + [["--ramp-start", "9", "--concurrency", "8"]])
def test_bad_options_are_usage_errors_before_any_billed_call(cli, mantle, bad):
    rp, calls = cli
    with pytest.raises(SystemExit) as err:
        rp.main(SMOKE_HORN + ["--reps", "3"] + bad)
    # 1, not argparse's 2, which here means "stopped after failures: run again".
    assert err.value.code == 1 and calls["mint"] == 0 and calls["probe"] == 0 and not _posts(mantle)


def test_a_labelled_run_writes_its_own_file_and_the_summary_says_how_to_refresh_the_main_one(
    cli, mantle, fake_s3, tmp_path, capsys
):
    rp, _ = cli
    _proof_response(mantle, tmp_path, reasoning="plan")
    argv = ["horn", "--smoke", "--model", NEMO.key, "--arms", "lem", "--seeds", "100", "--reps", "3",
            "--rep-indices", "1", "--rows-label", "east-2", "--ramp-start", "2", "--ramp-minutes", "0.5"]
    assert rp.main(argv) == 0
    smoke_dir = tmp_path / "results" / bt.SMOKE_PREFIX
    folder = smoke_dir / "horn"
    written = sorted(f.name for f in folder.iterdir())
    assert written == [f"{NEMO.key}--east-2.jsonl"], "the main file is not written"
    assert len(_posts(mantle)) == 1
    printed = capsys.readouterr().out
    assert "1 rows written by this call" in printed and "is a working copy" in printed
    assert ", ramp 2 doubling every 0.5 min to " in printed
    assert f"{NEMO.key}.jsonl" in printed and "pull_horn_rows" in printed and bt.RESULTS_S3 in printed
    assert "lem: " in printed, "the counts come from the labelled file"
    # The printed command does what it says: it fills the main file with every row of the bucket.
    assert bt.pull_horn_rows(NEMO.key, f"{bt.RESULTS_S3}/{bt.SMOKE_PREFIX}", results_dir=smoke_dir) == 1
    assert len((folder / f"{NEMO.key}.jsonl").read_text().splitlines()) == 1
    # Without a bucket nothing links the working copy to the main file, and the summary says that.
    assert rp.main(argv + ["--no-s3", "--rows-label", "local-only"]) == 0
    assert "nothing links it to" in capsys.readouterr().out
