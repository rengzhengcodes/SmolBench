"""Offline tests of ``bedrock_trio.py`` against the shared OpenAI stub."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import collections
import json
import os
import re
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import chain, repeat
from types import MappingProxyType, SimpleNamespace
from unittest.mock import DEFAULT, Mock

import pytest
import requests
from botocore.exceptions import ClientError

from smolbench.deduction.horn import repro as horn_repro
from smolbench.deduction.horn import stats
from smolbench.deduction.horn.checker import designed_proof
from smolbench.deduction.horn.render import ALL_ARMS
from smolbench.deduction.horn.theory import Theory
from smolbench.io import objects
from smolbench.io.result_files import yaml_loads
from smolbench.io.results_store import ReplicateAddress, S3ResultsStore
from smolbench.induction import repro as induction_repro
from smolbench.induction.periodic import ABLATION_CONDITIONS
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import FakeAws, attention_replay, client_error, raiser
from conftest import ROUTED_ENV, StubTokenizer, chat_completion

bt = load_by_path(
    "notebooks/ablations/bedrock_trio.py", "bedrock_trio_under_test"
)
GEMMA, NEMO = bt.TRIO["gemma-4-31b"], bt.TRIO["nemotron-3-super-120b-a12b"]
DSV31 = replace(bt.TRIO["deepseek-v3.1"], bedrock_id="deepseek.v3-v1:0")
HIGH = {"reasoning_effort": "high"}
URI, PREFIX = bt.RESULTS_S3, "bedrock-trio"
NEMO_HORN = f"{PREFIX}/deduction/horn/{NEMO.key}/"
NOW = datetime(2026, 8, 10, 19, 30, tzinfo=timezone.utc)


def _final(content, reasoning=None, finish_reason="stop"):
    body = chat_completion(content, reasoning_content=reasoning)
    body["choices"][0]["finish_reason"] = finish_reason
    return body


def _load_driver(monkeypatch, name):
    """Load a script on this suite's ``bt``; return it and its minted regions.

    Like the real ``mint_token``, the fake keeps a token already set, here one
    of another session, which the script must drop.
    """
    regions = []

    def mint_token(region):
        regions.append(region)
        token = os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or f"for {region}"
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", token)

    monkeypatch.setitem(sys.modules, "bedrock_trio", bt)
    monkeypatch.setattr(bt, "horn_m", lambda _key: 2)  # the rung of the tests
    monkeypatch.setattr(bt, "mint_token", mint_token)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stale")
    path = f"notebooks/ablations/{name}.py"
    return load_by_path(path, f"{name}_under_test"), regions


@pytest.fixture(name="rs")
def fixture_rs(mantle, monkeypatch):
    """The induction driver under the stub tokenizer; answers are reasoned."""
    module = bt.load_run_study()
    monkeypatch.setattr(module, "for_model", lambda _model: StubTokenizer())
    mantle.default_response = _final("280", reasoning="2520 / 9")
    return module


@pytest.mark.parametrize(
    "model, path",
    [(GEMMA, "/openai/v1/chat/completions"), (NEMO, "/v1/chat/completions")],
)
def test_a_probe_is_routed_per_model_and_leaves_no_environment_behind(
    mantle, model, path
):
    mantle.queue_response(_final("391", reasoning="17*23 = 391"))
    result = bt.probe(model, "us-east-1", HIGH, seed=5)
    assert result["ok"] and result["reasoned"], result
    request = mantle.requests[-1]
    assert request["path"] == path
    assert request["headers"]["Authorization"] == "Bearer tok"
    sent = {
        "model": model.bedrock_id,
        "seed": 5,
        "max_completion_tokens": bt.PROBE_MAX_TOKENS,
        "stream": True,
    } | HIGH
    assert {name: request["body"].get(name) for name in sent} == sent
    assert not any(name in os.environ for name in ROUTED_ENV)
    # Reasoning can also come inline, before </think>; a bare answer is not
    # reasoned.
    replies = {"<think>17*20+17*3</think>391": True, "391": False}
    for content, reasoned in replies.items():
        mantle.queue_response(_final(content))
        assert bt.probe(model, "us-east-1", {})["reasoned"] is reasoned
    assert bt.reasoned("x") and not bt.reasoned("  ")


def test_pick_reasoning_args_falls_through_then_refuses(mantle):
    mantle.queue_response(_final("391"))
    mantle.queue_response(_final("391", reasoning="thought"))
    args, tried = bt.pick_reasoning_args(GEMMA, "us-east-1")
    assert args == GEMMA.reasoning_candidates[1] and len(tried) == 2
    body = mantle.requests[-1]["body"]
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    mantle.queue_response(_final("391"))
    with pytest.raises(RuntimeError, match="no reasoning candidate"):
        bt.pick_reasoning_args(NEMO, "us-east-1")


@pytest.mark.parametrize(
    "status, error, sent",
    [
        (401, requests.exceptions.HTTPError, 1),
        (400, RuntimeError, 2),
        (422, RuntimeError, 2),
    ],
)
def test_a_failed_probe_is_raised_and_a_refused_one_tries_the_next_fields(
    mantle, status, error, sent
):
    mantle.reply = lambda _body: (status, {"error": {"message": "the reason"}})
    with pytest.raises(error, match=f"{status} .*the reason"):
        bt.pick_reasoning_args(GEMMA, "us-east-1")
    assert len(mantle.requests) == sent


def test_resolve_ids_warns_about_an_id_missing_from_the_listing(caplog):
    gemma = "google.gemma-4-31b"
    others = ["nvidia.nemotron-super-3-120b", "deepseek.v3.1"]
    assert bt.resolve_ids([gemma, *others]) == bt.TRIO and not caplog.records
    # An id missing from the listing is left for the probe to check.
    assert bt.resolve_ids(others)["gemma-4-31b"].bedrock_id == gemma
    assert gemma in caplog.text
    assert "deepseek.v3.1" not in caplog.text


def test_arm_names():
    assert bt.INDUCTION_PAPER_ARMS == ("intens", "noise_intens", "extens")
    assert bt.INDUCTION_ARMS == bt.INDUCTION_PAPER_ARMS + ("related_intens",)
    assert tuple(ABLATION_CONDITIONS) == ("related_intens",)


def _cells(arms):
    return {("deepseek-v3.1", arm) for arm in arms}


def _arms(paths):
    return sorted(path.name.split("--")[0] for path in paths)


def _loaded(root):
    """The (model, arm) pairs that the study's reader finds."""
    return set(induction_repro.load_cells(root / "induction"))


def _clients(fake_s3):
    return {(c["service"], c["region"]) for c in fake_s3.sent("fresh_client")}


def _harness(root, **kw):
    return bt.induction_harness([DSV31], seeds=[0], results_dir=root, **kw)


def _induce(harness):
    bt.run_induction(harness, DSV31, "us-east-1", HIGH, max_parallel=4)


@pytest.mark.parametrize(
    "arms, sent, empty",
    [
        (bt.INDUCTION_ARMS, 36, 0),  # one run of all four arms
        # A tree with the three paper arms, and what Bedrock sometimes returns:
        # the bare answer as reasoning and no content.
        (bt.INDUCTION_PAPER_ARMS, 27, 9),
    ],
)
def test_induction_writes_released_layout_sends_only_missing_arms_and_resumes(
    mantle, rs, tmp_path, monkeypatch, arms, sent, empty
):
    if empty:
        mantle.default_response = _final("", reasoning="280")
    with monkeypatch.context() as m:
        m.setattr(bt, "INDUCTION_ARMS", arms)
        _induce(_harness(tmp_path))
    assert len(mantle.requests) == sent, "9 questions per arm"
    harness = _harness(tmp_path)
    for _ in range(2):  # the second run bills nothing
        _induce(harness)
        assert len(mantle.requests) == 36
    assert {r["body"]["model"] for r in mantle.requests} == {"deepseek.v3-v1:0"}
    assert all("temperature" not in r["body"] for r in mantle.requests)

    assert _loaded(tmp_path) == _cells(bt.INDUCTION_ARMS)
    seed_dir = tmp_path / "induction/induction/deepseek-v3.1/seed=0"
    assert _arms(seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    data = yaml_loads(next(seed_dir.glob("extens--*.yaml")).read_text())
    # The ICLR budget: the context limit less the longest prompt and the
    # template reserve.
    budget = bt.induction_budget("deepseek-v3.1")
    most = rs.CONTEXT_LIMIT - rs.TEMPLATE_RESERVE
    assert rs.MIN_VIABLE_BUDGET <= budget < most
    extra_args = {"max_completion_tokens": budget} | HIGH
    assert data["server_config"]["extra_args"] == extra_args
    report = bt.induction_reasoning_report(tmp_path)
    assert set(report) == _cells(bt.INDUCTION_ARMS)
    for row in report.values():
        assert row["marks"] == 9 and row["unreasoned"] == 0
        assert row["empty_response"] == row["null_score"] == empty


def test_induction_s3_adds_only_review_arm_resumes_and_pulls_readable_tree(
    mantle, rs, fake_s3, tmp_path, monkeypatch
):
    del rs  # Unused: the fixture installs the stub tokenizer in the driver.
    local, mirror, fresh = (tmp_path / name for name in ("a", "b", "c"))
    # The bucket as the earlier runner left it: the three paper arms of seed 0.
    with monkeypatch.context() as m:
        m.setattr(bt, "INDUCTION_ARMS", bt.INDUCTION_PAPER_ARMS)
        _induce(_harness(local, s3_uri=URI))
    before = dict(fake_s3.objects)
    assert len(mantle.requests) == 27 and len(before) == 3
    # A tree without the ablation arm: the mirror and both reports work.
    assert bt.pull_induction(URI, mirror) == 3
    paper = _cells(bt.INDUCTION_PAPER_ARMS)
    assert _loaded(mirror) == paper
    assert set(bt.induction_reasoning_report(mirror)) == paper
    text = induction_repro.report(mirror / "induction")
    assert "noise_intens-extens" in text and "related_intens" not in text

    harness = _harness(local, s3_uri=URI)
    assert isinstance(harness.store, S3ResultsStore)
    assert harness.store.describe() == URI + "/induction"
    _induce(harness)
    # Only the ablation arm's 9 questions are sent.
    assert len(mantle.requests) == 36
    sent = [r["body"]["messages"][-1]["content"] for r in mantle.requests[27:]]
    assert all(re.search(r"write [a-z]+\.\n\s*\nQuestion:", p) for p in sent)
    key = (
        rf"{PREFIX}/induction/deepseek-v3\.1/seed=0/"
        r"(\w+)--\d{8}T\d{6}\.\d{6}Z\.yaml"
    )
    (new,) = set(fake_s3.objects) - set(before)
    assert re.fullmatch(key, new)[1] == "related_intens"
    # Paper-arm objects untouched.
    assert all(fake_s3.objects[k] == v for k, v in before.items())
    matches = [re.fullmatch(key, k) for k in fake_s3.objects]
    assert sorted(m[1] for m in matches if m) == sorted(bt.INDUCTION_ARMS)
    # S3 is the only copy written.
    assert len(fake_s3.objects) == 4 and not local.exists()
    assert _clients(fake_s3) == {("s3", "us-west-2")}
    _induce(harness)
    # A finished replicate must not be re-billed.
    assert len(mantle.requests) == 36
    assert len(fake_s3.objects) == 4

    # A tree with the ablation arm.
    assert bt.pull_induction(URI, mirror) == 1
    assert _loaded(mirror) == _cells(bt.INDUCTION_ARMS)
    counts = bt.induction_reasoning_report(mirror)
    assert set(counts) == _cells(bt.INDUCTION_ARMS)
    for row in counts.values():  # every arm was answered here
        assert row["marks"] == 9 and row["unreasoned"] == 0
        assert row["empty_response"] == row["null_score"] == 0
    text = induction_repro.report(mirror / "induction")
    first_words = {
        word for line in text.splitlines() for word in line.split()[:1]
    }
    assert {"related_intens", "related_intens-extens"} <= first_words

    # Objects the reader cannot handle are not mirrored; a supersession marker
    # is.
    fake_s3.objects[f"{PREFIX}/induction/README.txt"] = b"x"
    bad_seed = f"{PREFIX}/induction/deepseek-v3.1/seed=abc/extens--1.yaml"
    fake_s3.objects[bad_seed] = b"x"
    assert bt.pull_induction(URI, fresh) == 4
    assert bt.pull_induction(URI, fresh) == 0, "same-size files are kept"
    assert _loaded(fresh) == _cells(bt.INDUCTION_ARMS)
    assert (fresh / "induction/induction/deepseek-v3.1/seed=0").is_dir()
    assert not [*fresh.rglob("*.part"), *fresh.rglob("README.txt")]
    # The attention replay reads the same mirror, from the same root as the
    # report.
    runs = attention_replay().find_runs(fresh / "induction", "deepseek-v3.1")
    assert _arms(run.path for run in runs) == sorted(bt.INDUCTION_ARMS)
    address = ReplicateAddress(
        tag="ds_v31", info="noise_intens", seed=0, model="deepseek-v3.1"
    )
    (run,) = harness.store.list_runs(address)
    harness.store.supersede(address, run, "test")
    assert bt.pull_induction(URI, fresh) == 1
    assert _loaded(fresh) == _cells(("intens", "extens", "related_intens"))


def test_push_and_pull_horn_rows_are_append_only_and_exact(
    fake_s3, tmp_path, monkeypatch
):
    monkeypatch.setattr(bt, "utcnow", lambda: NOW)
    out, key = tmp_path / "rows.jsonl", NEMO.key
    with pytest.raises(FileNotFoundError, match="rows.jsonl"):
        bt.push_horn_rows(key, URI, out=out)
    out.write_text('{"n": 1}\n{"n": 2}\n{"n": 2}\n')
    first = bt.push_horn_rows(key, URI, out=out)
    assert first == f"{NEMO_HORN}rows--20260810T193000.000000Z.jsonl"
    # Each missing line once.
    assert fake_s3.objects[first] == b'{"n": 1}\n{"n": 2}\n'
    assert bt.push_horn_rows(key, URI, out=out) is None
    assert len(fake_s3.objects) == 1
    # Same instant, new line: the next free stamp, one second later; the first
    # part stays.
    with out.open("a") as fh:
        fh.write('{"n": 3}\n')
    second = bt.push_horn_rows(key, URI, out=out)
    assert second == f"{NEMO_HORN}rows--20260810T193001.000000Z.jsonl"
    assert fake_s3.objects[second] == b'{"n": 3}\n'
    assert fake_s3.objects[first] == b'{"n": 1}\n{"n": 2}\n'

    # Pull appends only what the file lacks, parts in key order, behind a torn
    # last line.
    other = tmp_path / "other.jsonl"
    other.write_text('{"n": 2}\n{"n"')
    assert bt.pull_horn_rows(key, URI, out=other) == 2
    assert other.read_text() == '{"n": 2}\n{"n"\n{"n": 1}\n{"n": 3}\n'
    assert bt.pull_horn_rows(key, URI, out=other) == 0
    assert bt.pull_horn_rows(key, URI, results_dir=tmp_path / "fresh") == 3
    pulled = (tmp_path / f"fresh/horn/{key}.jsonl").read_text()
    assert pulled == '{"n": 1}\n{"n": 2}\n{"n": 3}\n'
    none, folder = tmp_path / "none.jsonl", tmp_path / "horn"
    assert bt.pull_horn_rows("deepseek-v3.1", URI, out=none) == 0
    assert not none.exists()
    assert bt.horn_rows_path(key, tmp_path) == folder / f"{key}.jsonl"
    labelled = bt.horn_rows_path(key, tmp_path, "east-2.v1_x")
    assert labelled == folder / f"{key}--east-2.v1_x.jsonl"
    for bad in ("", "a/b", "a b", "é", "../x"):
        with pytest.raises(ValueError, match="label"):
            bt.horn_rows_path(key, tmp_path, bad)


def test_a_torn_last_line_is_neither_pushed_nor_counted(fake_s3, out):
    done = {"arm": "lem", "verdict": "success", "reasoning": "r"}
    wrong = {"arm": "pad", "verdict": "wrong", "reasoning": ""}
    first, second = (
        json.dumps({"spec_key": "k"} | row) + "\n" for row in (done, wrong)
    )

    def pushed():
        return fake_s3.objects[bt.push_horn_rows(NEMO.key, URI, out=out)]

    out.write_text(first + second[:8])
    assert pushed().decode() == first
    out.write_text(first + second)
    assert pushed().decode() == second, "the completed line goes up whole"
    out.write_text(out.read_text() + '{"torn')
    assert sum(c["rows"] for c in bt.horn_breakdown([out]).values()) == 2


def test_the_s3_helpers_refuse_a_lost_race_and_a_listing_without_a_next_page():
    # The key exists at the put. S3 says so by code, by status or both.
    for code, status in (("PreconditionFailed", 400), ("Conflict", 412)):
        s3 = FakeAws()
        s3.put_object = raiser(client_error(code, "PutObject", status))
        with pytest.raises(FileExistsError, match="append-only"):
            objects.put_new(s3, "b", "k", b"x")
    s3 = FakeAws({f"p/{i}": b"x" * i for i in range(5)})
    s3.page_size = 2
    listed = list(objects.list_objects(s3, "b", "p/"))
    assert listed == [(f"p/{i}", i) for i in range(5)]
    assert len(s3.sent("list_objects_v2")) == 3
    # Parts are read in stamp order whatever order an endpoint lists them in:
    # the first row wins.
    s3.objects = {f"p/rows--{i}.jsonl": b"%d" % i for i in (1, 2)}
    s3.list_objects_v2 = lambda **_kw: {
        "Contents": [{"Key": f"p/rows--{i}.jsonl", "Size": 1} for i in (2, 1)]
    }
    assert list(bt._remote_horn_lines(s3, "b", "p/")) == ["1", "2"]
    # The first page again and again is an error here.
    pages = iter([{"Contents": [], "IsTruncated": True}] * 3)
    s3.list_objects_v2 = lambda **_kw: next(pages)
    with pytest.raises(KeyError, match="NextContinuationToken"):
        list(objects.list_objects(s3, "b", "p/"))


def _horn_run(rung, out, region="us-east-1", reps=1, **kw):
    return bt.run_horn(NEMO, region, HIGH, rung, [100], reps, out=out, **kw)


def _parts(fake_s3):
    return sorted(k for k in fake_s3.objects if k.startswith(NEMO_HORN))


def _bucket_lines(fake_s3):
    parts = [fake_s3.objects[key].decode() for key in _parts(fake_s3)]
    return sorted(line for part in parts for line in part.splitlines())


def _lines(path):
    return path.read_text("utf-8").splitlines() if path.exists() else []


def _reject(mantle, monkeypatch, rejects=lambda n: True):
    """Answer a request with an HTTP 400 when ``rejects`` says so.

    Request number ``n`` (from 0) is rejected when ``rejects(n)``. A 400 is
    permanent to the client: the cell is an ``exception`` row at once, with no
    backoff.
    """
    answer = mantle.reply

    def reply(body):
        if rejects(len(mantle.requests) - 1):
            return 400, {"error": {"message": "ExpiredTokenException"}}
        return answer(body)

    monkeypatch.setattr(mantle, "reply", reply)


def _nothing():
    pass


def _slow_cells(monkeypatch, seconds, before=_nothing, after=_nothing):
    """Make every Horn cell call ``before``, wait, run and call ``after``."""
    run_cell = bt.sweep.run_cell

    def cell(*args):
        before()
        try:
            time.sleep(seconds)
            return run_cell(*args)
        finally:
            after()

    monkeypatch.setattr(bt.sweep, "run_cell", cell)


def _proof_response(mantle, tmp_path, **kw):
    rung = bt.render_horn_rung(2, [100], rungs_dir=tmp_path / "rungs")
    theory = Theory.from_json((rung / "s0100" / "theory.json").read_text())
    mantle.default_response = _final("\n".join(designed_proof(theory)), **kw)
    return rung


@pytest.fixture(name="rung")
def fixture_rung(mantle, tmp_path):
    """A rung of one theory; the stub answers every cell with its proof."""
    return _proof_response(mantle, tmp_path, reasoning="plan")


@pytest.fixture(name="out")
def fixture_out(tmp_path):
    return tmp_path / "rows.jsonl"


@pytest.fixture(name="horn")
def fixture_horn(rung, tmp_path):
    """Run the cells of ``rung`` into ``<name>.jsonl``, by default ``out``."""
    return lambda name="rows", **kw: _horn_run(
        rung, tmp_path / f"{name}.jsonl", **kw
    )


def test_render_horn_rung_leaves_all_eight_arms_and_keeps_paper_arms_identical(
    mantle, tmp_path, monkeypatch
):
    paper_arms = bt.HORN_PAPER_ARMS
    assert bt.HORN_ARMS == tuple(ALL_ARMS)
    assert bt.HORN_ARMS[:4] == paper_arms
    assert len(bt.HORN_ARMS) == 8
    rungs = tmp_path / "rungs"
    # A rung rendered with the paper arms only (an earlier version of this
    # module) gains the rest.
    rung = bt.render_horn_rung(2, [100], rungs_dir=rungs, arms=paper_arms)
    assert not (rung / "s0100" / "fwd").exists()

    def prompts(arms):
        folder = rung / "s0100"
        return {arm: (folder / arm / "prompt.md").read_bytes() for arm in arms}

    paper = prompts(paper_arms)
    assert bt.render_horn_rung(2, [100], rungs_dir=rungs) == rung
    assert prompts(ALL_ARMS).items() >= paper.items()
    # An empty list exactly: ``None`` would also be falsy.
    problems = horn_repro.verify_rung(rung, 2, [100])
    assert isinstance(problems, list) and not problems
    with pytest.raises(ValueError, match="bad arm"):
        bt.render_horn_rung(2, [100], rungs_dir=rungs, arms=("nope",))
    # A fresh rung asked for one ablation arm also gets the paper arms the
    # digest check reads.
    rungs = tmp_path / "fresh"
    fresh = bt.render_horn_rung(2, [100], rungs_dir=rungs, arms=("tjunk",))
    rendered = {p.name for p in (fresh / "s0100").iterdir() if p.is_dir()}
    assert rendered == {"tjunk", *paper_arms}

    assert _proof_response(mantle, tmp_path, reasoning="plan") == rung
    monkeypatch.setenv("HORN_STREAM_COMPLETIONS", "before")
    rows = _horn_run(rung, tmp_path / "rows.jsonl")
    assert sorted(r["arm"] for r in rows) == sorted(ALL_ARMS)
    assert {r["verdict"] for r in rows} == {"success"}
    # The run restores the caller's setting.
    assert os.environ["HORN_STREAM_COMPLETIONS"] == "before"
    only = _horn_run(rung, tmp_path / "paper.jsonl", arms=paper_arms)
    assert sorted(r["arm"] for r in only) == sorted(paper_arms)


def test_horn_cells_send_the_iclr_sampling_and_their_rows_load_and_resume(
    mantle, tmp_path, horn, out
):
    # U+2028, U+2029 and U+0085 end a line for ``str.splitlines``; the row
    # readers split on ``\n`` only.
    reasoning = "a ∧ b → c\u2028two\u2029three\x85done"
    _proof_response(mantle, tmp_path, reasoning=reasoning)
    rows = horn()
    assert [json.loads(line) for line in _lines(out)] == rows and len(rows) == 8
    assert {r["reasoning"] for r in rows} == {reasoning}
    assert {r["provider"] for r in rows} == {"bedrock-mantle:us-east-1"}
    body = mantle.requests[-1]["body"]
    sampling = {"temperature": 0.7, "seed": 0, "stream": True} | HIGH
    assert body.items() >= sampling.items()
    assert mantle.requests[-1]["path"] == "/v1/chat/completions"
    # The ICLR budget: the protocol's cap, cut so that prompt and output fit its
    # context.
    path = REPO_ROOT / "smolbench/deduction/horn/iclr.json"
    iclr = json.loads(path.read_text())
    limits = {"max_tokens": 131072, "context_length": 131072}
    assert iclr["sampling"].items() >= limits.items()
    assert bt.HORN_MAX_TOKENS == bt.HORN_CONTEXT_LENGTH == 131072
    sent = {r["max_tokens_sent"] for r in rows}
    assert body["max_tokens"] in sent
    assert all(100_000 < s < bt.HORN_MAX_TOKENS for s in sent)
    assert iclr["scoring"] == bt.HORN_SCORING
    assert {r["scoring"] for r in rows} == {bt.HORN_SCORING}
    (capped,) = horn("capped", arms=("lem",), max_tokens=4096)
    assert capped["max_tokens_sent"] == 4096

    # Every row counts as done.
    before = len(mantle.requests)
    assert horn() == [] and len(mantle.requests) == before
    cells, dropped = stats.load_rows([out])
    assert not dropped
    assert set(cells) == {(NEMO.key, "m2")}
    assert len(cells[(NEMO.key, "m2")]) == 8
    assert bt.horn_breakdown([out])[(NEMO.key, "lem")]["unreasoned"] == 0


def test_horn_s3_uploads_parts_and_a_fresh_machine_resumes_with_no_requests(
    mantle, fake_s3, tmp_path, horn, out
):
    rows = horn(s3_uri=URI, push_every=3)
    assert len(rows) == 8 == len(mantle.requests)
    # 8 new rows with a push every 3: parts of 3 and 3, then the remaining 2 at
    # the end.
    parts = _parts(fake_s3)
    assert len(parts) == 3
    stamped = re.escape(NEMO_HORN) + r"rows--\d{8}T\d{6}\.\d{6}Z\.jsonl"
    assert all(re.fullmatch(stamped, part) for part in parts)
    assert _bucket_lines(fake_s3) == sorted(_lines(out))
    assert len(set(_lines(out))) == 8
    assert _clients(fake_s3) == {("s3", "us-west-2")}

    # Rows collected elsewhere must not be re-billed.
    stored = dict(fake_s3.objects)
    assert horn("elsewhere/rows", s3_uri=URI) == []
    assert len(mantle.requests) == 8
    copied = _lines(tmp_path / "elsewhere" / "rows.jsonl")
    assert sorted(copied) == sorted(_lines(out))
    assert fake_s3.objects == stored


def test_horn_requests_ignore_the_provider_overrides(mantle, monkeypatch, horn):
    """A leftover override must not redirect or re-key the Horn runs."""
    for name in (
        "AWS_INFERENCE_BASE_URL",
        "AWS_INFERENCE_API_KEY",
        "AWS_INFERENCE_BODY_MODEL",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:1/other")
    (row,) = horn("kept", arms=("lem",))
    assert row["verdict"] == "success"
    (request,) = mantle.requests
    assert request["body"]["model"] == NEMO.bedrock_id
    assert request["headers"]["Authorization"] == "Bearer tok"
    # A missing token is an error, not an empty bearer, and no other key stands
    # in for it.
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
    (row,) = horn("refused", arms=("lem",))
    assert row["verdict"] == "exception"
    assert "AWS_BEARER_TOKEN_BEDROCK" in json.dumps(row)
    assert len(mantle.requests) == 1


def test_push_file_refuses_an_existing_key_and_check_bucket_reports_failures(
    fake_s3, tmp_path, monkeypatch
):
    probe = tmp_path / "probes.json"
    probe.write_text("{}\n")
    key = bt.push_file(probe, URI, "probes/probes--1.json")
    assert key == f"{PREFIX}/probes/probes--1.json"
    assert fake_s3.objects[key] == b"{}\n"
    probe.write_text("changed")
    with pytest.raises(FileExistsError, match="append-only"):
        bt.push_file(probe, URI, "probes/probes--1.json")
    assert fake_s3.objects[key] == b"{}\n"

    bt.check_bucket(URI)
    listed = fake_s3.sent("list_objects_v2")[-1]
    assert (listed["Prefix"], listed["MaxKeys"]) == (f"{PREFIX}/", 1)
    denied = client_error("AccessDenied", "ListObjectsV2")
    fake_s3.list_objects_v2 = raiser(denied)
    with pytest.raises(RuntimeError, match="cannot list s3://.*AccessDenied"):
        bt.check_bucket(URI)
    # A client that cannot be built is the same answer; a bug is not.
    monkeypatch.setattr(objects, "fresh_client", raiser(denied))
    with pytest.raises(RuntimeError, match="cannot list s3://.*AccessDenied"):
        bt.check_bucket(URI)
    monkeypatch.setattr(objects, "fresh_client", raiser(TypeError("bug")))
    with pytest.raises(TypeError, match="bug"):
        bt.check_bucket(URI)


_RULE = re.compile(r"Every (\d+) positions write ([a-z]+)\.\n")


def _edited(mine, arm, i, fn):
    out = {a: list(qs) for a, qs in mine.items()}
    out[arm][i] = SimpleNamespace(prompt=fn(out[arm][i].prompt))
    return out


def _swap(old, new):
    return lambda prompt: prompt.replace(old, new, 1)


@pytest.fixture(name="prompts")
def fixture_prompts(rs, monkeypatch):
    """Seed 0 prompts: ours, and released (``extens`` was the listing only)."""
    quizzes = bt.induction_quizzes(0, "deepseek-v3.1")
    mine = {
        a: [SimpleNamespace(prompt=q.prompt) for q in quizzes[a]]
        for a in bt.INDUCTION_ARMS
    }
    conditions = dict(rs.CONDITIONS)
    conditions["extens"] = replace(
        conditions["extens"], context=lambda c: c.extensional
    )
    monkeypatch.setattr(rs, "CONDITIONS", MappingProxyType(conditions))
    old = rs.make_quizzes(0, "deepseek-v3.1")
    return mine, {
        a: [q.prompt for q in old[a]] for a in bt.INDUCTION_PAPER_ARMS
    }


def test_check_induction_prompts_names_the_arm_and_index_of_a_mismatch(prompts):
    mine, released = prompts
    # The added rule lines of related_intens[i] follow its 9 real rules.
    added = [_RULE.findall(q.prompt)[9:] for q in mine["related_intens"]]
    (k0, lab0), (k1, lab1) = added[3][:2]
    first = f"Every {k0} positions write {lab0}.\n"
    second = f"Every {k1} positions write {lab1}.\n"
    real_label = _RULE.findall(mine["intens"][0].prompt)[0][1]
    real_rule = f"Every {k0} positions write {real_label}"
    last_rule = list(_RULE.finditer(mine["intens"][5].prompt))[-1][0]
    # The stream reference is the first question with the most added lines; 3 is
    # not it.
    counts = [len(lines) for lines in added]
    assert counts.index(max(counts)) != 3
    related = [
        (_swap("How many", "How  many"), "question"),
        (_swap(first, f"Every 97 positions write {lab0}.\n"), "period"),
        (_swap(first, f"{real_rule}.\n"), "label '"),
        (_swap(first, f"{real_rule}q.\n"), "label '"),
        (_swap(first + second, first + first), "repeat"),
        (_swap(first + second, second + first), "prefix"),
        (_swap("\nQuestion:", "\x0b\x0b\x0b\nQuestion:"), "token count"),
        # The whitespace-only control (noise_intens) has the right count but no
        # related text.
        (lambda _p: mine["noise_intens"][3].prompt, "leftover"),
    ]
    cases = [
        ("intens", 3, lambda p: p + " ", ""),
        # A rules block that is not the intens prompt's, cut short (still a
        # prefix of it), or absent.
        ("extens", 2, _swap("write ", "write Z"), "rules block"),
        ("extens", 5, _swap(last_rule, ""), "rules block"),
        ("extens", 0, lambda _p: released["extens"][0], "rules block"),
        ("extens", 1, _swap("Position 2:", "Position 2 :"), ""),
        ("noise_intens", 4, lambda p: p + "\n\nextra words", ""),
        ("related_intens", 0, _swap("write ", "write z"), "does not start"),
        *(("related_intens", 3, *case) for case in related),
    ]
    tok = StubTokenizer()
    for arm, i, edit, problem in cases:
        edited = _edited(mine, arm, i, edit)
        problem = rf"^{arm}\[{i}\].*{problem}"
        with pytest.raises(AssertionError, match=problem):
            bt.check_induction_prompts(edited, released, tok)
    # The unedited prompts pass, although the two definitions of extens differ.
    assert mine["extens"][0].prompt != released["extens"][0]
    assert mine["intens"][0].prompt == released["intens"][0]
    report = bt.check_induction_prompts(mine, released, tok)
    assert report == bt.check_related_prompts(
        mine["intens"], mine["extens"], mine["related_intens"], tok
    )
    assert [r["added_lines"] for r in report] == counts
    assert min(counts) > 100
    assert len(report) == 9
    assert all(r["pad_tokens"] >= 0 for r in report)
    with pytest.raises(
        AssertionError, match="extens: the released file has no prompts"
    ):
        bt.check_induction_prompts(mine, {"intens": released["intens"]}, tok)
    without_related = {a: v for a, v in mine.items() if a != "related_intens"}
    with pytest.raises(AssertionError, match=r"related_intens: no prompts"):
        bt.check_induction_prompts(without_related, released, tok)


def _assert_started_cells_are_kept_and_a_rerun_sends_the_rest(
    mantle, fake_s3, horn, out
):
    """Return how many cells the first run started."""
    started, local = len(mantle.requests), _lines(out)
    assert 0 < started < 8, "the queue behind the end of the run is not sent"
    assert len(local) == started == len(set(local)), "a sent cell has its row"
    assert _bucket_lines(fake_s3) == sorted(local)
    assert len(horn(s3_uri=URI)) == 8 - started
    assert len(mantle.requests) == 8
    return started


def test_horn_interrupt_keeps_every_started_cell_and_bills_no_queued_one(
    mantle, fake_s3, monkeypatch, horn, out
):
    interrupting_dump = Mock(
        wraps=bt._dump_row,
        side_effect=chain([DEFAULT, KeyboardInterrupt], repeat(DEFAULT)),
    )
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        # Keeps most of the queue unstarted when the interrupt lands.
        _slow_cells(m, 0.2)
        m.setattr(bt, "_dump_row", interrupting_dump)
        horn(s3_uri=URI, concurrency=2)
    assert 2 <= _assert_started_cells_are_kept_and_a_rerun_sends_the_rest(
        mantle, fake_s3, horn, out
    )


def test_horn_deadline_in_the_past_starts_no_cell_and_writes_no_row(
    mantle, fake_s3, capsys, horn, out
):
    assert horn(s3_uri=URI, deadline=NOW) == []
    assert mantle.requests == [] and _lines(out) == [] and not fake_s3.objects
    assert "8 of 8 cells left unstarted" in capsys.readouterr().out


def test_horn_deadline_passing_mid_run_keeps_started_cells_rerun_sends_rest(
    mantle, fake_s3, monkeypatch, capsys, horn, out
):
    with monkeypatch.context() as m:
        _slow_cells(m, 1.0)  # the deadline passes while the first cells run
        soon = bt.utcnow() + timedelta(seconds=0.5)
        rows = horn(s3_uri=URI, concurrency=2, deadline=soon)
    # Read before the rerun prints.
    left = f"{8 - len(rows)} of 8 cells left unstarted"
    assert left in capsys.readouterr().out
    assert len(rows) == (
        _assert_started_cells_are_kept_and_a_rerun_sends_the_rest(
            mantle, fake_s3, horn, out
        )
    )


def test_horn_stops_after_consecutive_failures_pushes_and_a_later_run_completes(
    mantle, fake_s3, monkeypatch, horn, out
):
    rejecting = [True]
    _reject(mantle, monkeypatch, lambda _n: rejecting[0])
    why = r"2 consecutive.*last error: HTTPError: 400"
    with pytest.raises(bt.HornRunStopped, match=why):
        horn(s3_uri=URI, concurrency=1, max_consecutive_failures=2)
    sent, local = len(mantle.requests), _lines(out)
    assert 2 <= sent < 8, "the cells behind the failures are not started"
    assert len(local) == sent
    assert _bucket_lines(fake_s3) == sorted(local), "the final push happened"
    assert {json.loads(line)["verdict"] for line in local} == {"exception"}
    # Exception rows are not done: the rerun repeats those cells and sends the
    # never-started ones.
    rejecting[0] = False
    assert [r["verdict"] for r in horn(s3_uri=URI)] == ["success"] * 8
    assert len(mantle.requests) == sent + 8


def test_horn_failure_count_resets_on_a_success_and_zero_disables_the_limit(
    mantle, monkeypatch, horn
):
    # With one worker the rows come back in request order: two failures, a
    # success, and so on.
    _reject(mantle, monkeypatch, lambda n: n % 3 != 2)
    rows = horn("a", concurrency=1, max_consecutive_failures=3)
    failed = [r["verdict"] == "exception" for r in rows]
    assert failed == [True, True, False] * 2 + [True, True]
    _reject(mantle, monkeypatch)
    rows = horn("b", concurrency=1, max_consecutive_failures=0)
    assert [r["verdict"] for r in rows] == ["exception"] * 8


def test_horn_stop_is_reported_when_final_push_fails_repeated_arm_runs_once(
    mantle, fake_s3, monkeypatch, horn, out
):
    del fake_s3  # Unused: the fixture routes the S3 client to a fake bucket.
    assert len(horn("twice", arms=("lem", "lem"))) == 1 == len(mantle.requests)
    _reject(mantle, monkeypatch)
    monkeypatch.setattr(
        bt, "push_horn_rows", raiser(client_error("ExpiredToken", "PutObject"))
    )
    with pytest.raises(bt.HornRunStopped, match="2 consecutive"):
        horn(s3_uri=URI, concurrency=1, max_consecutive_failures=2)
    assert len(_lines(out)) >= 2, "the rows stay on disk"


def test_horn_periodic_push_failure_is_survived_and_the_final_one_is_raised(
    mantle, fake_s3, tmp_path, monkeypatch, horn, out
):
    expired = client_error("ExpiredToken", "PutObject")
    flaky_put = Mock(
        wraps=fake_s3.put_object,
        side_effect=chain([expired] * 2, repeat(DEFAULT)),
    )
    monkeypatch.setattr(fake_s3, "put_object", flaky_put)
    assert len(horn(s3_uri=URI, push_every=3)) == 8
    in_bucket = _bucket_lines(fake_s3)
    assert in_bucket == sorted(_lines(out))
    assert len(in_bucket) == 8

    # A failing final push raises, with every row already on disk for the next
    # run to push.
    fake_s3.objects.clear()
    flaky_put.side_effect = expired
    other = tmp_path / "b.jsonl"
    other.write_text(out.read_text())
    with pytest.raises(ClientError):
        horn("b", s3_uri=URI, reps=2, push_every=99)
    assert len(_lines(other)) == 16 and not fake_s3.objects
    flaky_put.side_effect = None
    assert bt.push_horn_rows(NEMO.key, URI, out=other)
    assert len(mantle.requests) == 16


def test_horn_survives_a_failed_duplicate_count(
    fake_s3, monkeypatch, capsys, horn
):
    """The rows are on disk and pushed by then; the count is only a warning."""
    expired = client_error("ExpiredToken", "GetObject")
    monkeypatch.setattr(bt, "count_horn_duplicates", raiser(expired))
    assert len(horn(arms=("lem",), s3_uri=URI)) == 1
    assert len(_bucket_lines(fake_s3)) == 1
    assert "could not count duplicate rows" in capsys.readouterr().out


BAD_ARGUMENTS = {
    "rep_indices": [{"rep_indices": bad} for bad in ([3], [0, -1], [1, 7])],
    "max_consecutive_failures": [{"max_consecutive_failures": -1}],
    "push_every": [{"push_every": bad} for bad in (0, -1)],
    "ramp_start": [{"concurrency": 8, "ramp_start": bad} for bad in (9, 0, -1)],
    "ramp_minutes": [
        {"ramp_start": 2, "ramp_minutes": bad}
        for bad in (0, -1.0, float("inf"), float("nan"))
    ],
}


@pytest.mark.parametrize(
    "word, kw",
    [(word, kw) for word, kws in BAD_ARGUMENTS.items() for kw in kws],
)
def test_horn_refuses_bad_arguments_before_sending(mantle, word, kw, horn, out):
    """The notebook and ``cap_probe`` call it without a ``HornRun``."""
    with pytest.raises(ValueError, match=word):
        horn(reps=3, **kw)
    assert mantle.requests == [] and not out.exists()


def test_horn_rep_indices_run_only_those_replicates_later_call_sends_rest(
    mantle, capsys, horn
):
    rows = horn(reps=3, rep_indices=[1])
    assert len(rows) == 8 == len(mantle.requests)
    assert {r["rep"] for r in rows} == {1}
    # The decoding seed is the replicate index, also when a filter picks the
    # replicate.
    assert {r["body"]["seed"] for r in mantle.requests} == {1}
    printed = capsys.readouterr().out
    assert "0 of 8 cells of this call are already done" in printed
    assert len(horn(reps=3)) == 16
    assert {r["body"]["seed"] for r in mantle.requests[8:]} == {0, 2}
    assert horn(reps=3, rep_indices=[0, 1, 2]) == []
    # An empty filter runs nothing.
    assert horn("none", reps=3, rep_indices=[]) == []
    assert len(mantle.requests) == 24
    printed = capsys.readouterr().out
    assert "8 of 24 cells of this call are already done" in printed
    assert "24 of 24 cells of this call" in printed


# ------------------------------------------------- two processes of one model


@pytest.fixture(name="process")
def fixture_process(rung, tmp_path):
    """Run one process: its own region, replicates and rows file."""

    def process(region, rep_indices, **kw):
        out = bt.horn_rows_path(NEMO.key, tmp_path, region)
        kw |= {"region": region, "rep_indices": rep_indices}
        return out, _horn_run(rung, out, reps=3, s3_uri=URI, **kw)

    return process


def _times_stored(fake_s3):
    """How many bucket rows each cell has, sorted."""
    rows = map(json.loads, _bucket_lines(fake_s3))
    cells = collections.Counter((r["arm"], r["seed"], r["rep"]) for r in rows)
    return sorted(cells.values())


def test_two_processes_of_one_model_fill_store_once_every_file_after_pull(
    mantle, fake_s3, tmp_path, monkeypatch, capsys, process
):
    # Both pushes pick the same stamp.
    monkeypatch.setattr(bt, "utcnow", lambda: NOW)
    out1, rows1 = process("us-east-1", [0, 2])
    out2, rows2 = process("us-east-2", [1])
    assert (len(rows1), len(rows2)) == (16, 8) and len(mantle.requests) == 24
    assert _times_stored(fake_s3) == [1] * 24
    # The same-instant pushes took distinct, free stamps.
    assert len(_parts(fake_s3)) == 2
    regions = {
        (r["rep"] == 1, r["provider"])
        for r in map(json.loads, _bucket_lines(fake_s3))
    }
    assert regions == {
        (True, "bedrock-mantle:us-east-2"),
        (False, "bedrock-mantle:us-east-1"),
    }
    printed = capsys.readouterr().out
    for n in (16, 8):
        assert f"0 of {n} cells of this call are already done" in printed
        assert f"0 of {n} rows written by this call duplicate" in printed

    # The second process pulled the first one's rows; the first file lacks the
    # second's until a pull.
    assert (len(_lines(out1)), len(_lines(out2))) == (16, 24)
    assert bt.pull_horn_rows(NEMO.key, URI, out=out1) == 8
    assert bt.pull_horn_rows(NEMO.key, URI, out=out2) == 0
    for out in (out1, out2):
        assert sorted(_lines(out)) == _bucket_lines(fake_s3)
    # The reports read the main file, which no labelled run writes: a pull fills
    # it with every row.
    main = bt.horn_rows_path(NEMO.key, tmp_path)
    assert not main.exists()
    assert bt.pull_horn_rows(NEMO.key, URI, results_dir=tmp_path) == 24
    cells, dropped = stats.load_rows([main])
    per_seed = cells[(NEMO.key, "m2")].values()
    assert not dropped
    assert len(per_seed) == 8
    assert {len(reps) for c in per_seed for reps in c.values()} == {3}
    assert process("us-east-1", [0, 2])[1] == []
    assert len(mantle.requests) == 24


def test_second_process_started_while_first_pushes_sees_rows_pushed_so_far(
    mantle, fake_s3, monkeypatch, process
):
    # Two overlapping runs share the process environment.
    monkeypatch.setenv("HORN_STREAM_COMPLETIONS", "1")
    _slow_cells(monkeypatch, 0.1)
    rows1 = []

    def first():
        rows1.extend(
            process("us-east-1", [0, 2], concurrency=2, push_every=2)[1]
        )

    thread = threading.Thread(target=first)
    thread.start()
    give_up = time.monotonic() + 30
    while not _parts(fake_s3) and time.monotonic() < give_up:
        time.sleep(0.02)
    pushed = set(_bucket_lines(fake_s3))
    assert pushed, "the first process must have pushed before the second starts"
    out2, rows2 = process("us-east-2", [1], concurrency=2)
    thread.join(30)
    assert (len(rows1), len(rows2)) == (16, 8)
    assert pushed <= set(_lines(out2))
    assert _times_stored(fake_s3) == [1] * 24 and len(mantle.requests) == 24


def test_overlapping_processes_report_the_duplicate_rows(
    fake_s3, monkeypatch, capsys, horn, out, process
):
    # Process A keeps replicate 1 local; its rows reach the bucket while process
    # B runs 1 and 2.
    rows_a, pushed = horn(reps=3, rep_indices=[1]), []

    def push_once():
        if not pushed:
            pushed.append(bt.push_horn_rows(NEMO.key, URI, out=out))

    _slow_cells(monkeypatch, 0, push_once)
    capsys.readouterr()
    _, rows_b = process("us-east-2", [1, 2], concurrency=1)
    printed = capsys.readouterr().out
    assert "0 of 16 cells of this call are already done" in printed
    assert "8 of 16 rows written by this call duplicate" in printed
    assert _times_stored(fake_s3) == [1] * 8 + [2] * 8
    for rows in (rows_a, rows_b):
        assert bt.count_horn_duplicates(NEMO.key, URI, rows) == 8
    # A process that starts now finds replicate 1 done and says so.
    assert horn("late", reps=3, rep_indices=[1], s3_uri=URI) == []
    printed = capsys.readouterr().out
    assert "8 of 8 cells of this call are already done" in printed


def test_an_exception_row_does_not_make_a_retry_a_duplicate(fake_s3, out):
    del fake_s3  # Unused: the fixture routes the S3 client to a fake bucket.
    cell = {"model": "m", "rung": "r", "arm": "lem", "seed": 100, "rep": 0}
    cell["provider"] = "p"
    failed = cell | {"verdict": "exception"}
    retried = cell | {"verdict": "success", "t": 1}
    out.write_text(bt._dump_row(failed) + "\n" + bt._dump_row(retried) + "\n")
    assert bt.push_horn_rows(NEMO.key, URI, out=out)
    # Only the failed row is covered.
    assert bt.count_horn_duplicates(NEMO.key, URI, [failed, retried]) == 1
    assert bt.count_horn_duplicates(NEMO.key, URI, [retried]) == 0


# ------------------------------------------------- the load ramp


@pytest.fixture(name="ramp_run")
def fixture_ramp_run(horn, monkeypatch):
    """Run the cells of one theory, each holding for ``seconds``.

    Returns the rows and, as each cell began, (cells in flight, seconds since
    the ramp started).
    """
    clock, started, seen = bt._ramp_clock, [], []
    lock, inflight = threading.Lock(), [0]

    def watched_clock():
        started.append(clock())
        return started[-1]

    def begin():
        with lock:
            inflight[0] += 1
            # Without a ramp there is no start time.
            elapsed = clock() - started[0] if started else 0.0
            seen.append((inflight[0], elapsed))

    def end():
        with lock:
            inflight[0] -= 1

    def ramp_run(seconds, **kw):
        _slow_cells(monkeypatch, seconds, begin, end)
        monkeypatch.setattr(bt, "_ramp_clock", watched_clock)
        return horn(**kw), seen

    return ramp_run


def test_horn_ramp_never_exceeds_the_current_limit_and_reaches_the_concurrency(
    mantle, ramp_run
):
    ramp = {"ramp_start": 2, "ramp_minutes": 0.01}
    interval = 0.01 * 60
    rows, seen = ramp_run(0.25, reps=4, concurrency=8, **ramp)
    assert len(rows) == 32 == len(mantle.requests)
    for flying, elapsed in seen:
        assert flying <= min(8, 2 * 2 ** int(elapsed // interval)), elapsed
    # The limit starts at ramp_start and reaches the concurrency.
    assert max(flying for flying, elapsed in seen if elapsed < interval) == 2
    assert max(flying for flying, _ in seen) == 8


@pytest.mark.parametrize(
    "kw, most",
    [
        ({"concurrency": 8}, 8),
        ({"concurrency": 4, "ramp_start": 4, "ramp_minutes": 30}, 4),
    ],
)
def test_horn_without_a_ramp_or_with_one_at_the_concurrency_starts_every_worker(
    ramp_run, kw, most
):
    rows, seen = ramp_run(0.25, **kw)
    assert len(rows) == 8 and max(flying for flying, _ in seen) == most


def test_cells_waiting_for_the_ramp_give_up_at_the_deadline_or_the_stop(
    mantle, monkeypatch, capsys, horn, ramp_run
):
    begun, soon = time.monotonic(), bt.utcnow() + timedelta(seconds=0.4)
    slow = {"concurrency": 4, "ramp_start": 1, "ramp_minutes": 30}
    rows, seen = ramp_run(1.0, deadline=soon, **slow)
    # Only the cell that held the single slot ran.
    assert len(rows) == 1 == len(mantle.requests) == len(seen)
    printed = capsys.readouterr().out
    assert "7 of 8 cells left unstarted (deadline passed)" in printed
    _reject(mantle, monkeypatch)
    slow["max_consecutive_failures"] = 2
    with pytest.raises(bt.HornRunStopped, match="2 consecutive"):
        horn("stop", **slow)
    # One slot: a third cell may start before the stop flag is set.
    assert 2 <= len(mantle.requests) - 1 <= 3
    # No waiting cell waited out the 30-minute ramp.
    assert time.monotonic() - begun < 20


def test_horn_reference_gives_published_rates_and_output_lengths(tmp_path):
    deep, nemo = DSV31.key, NEMO.key
    cells = tmp_path / "cells.csv"
    lem = [
        (100, 0, "success", 8192),
        (100, 1, "success", 8193),
        (101, 0, "invalid_step", 90000),
        (101, 1, "invalid_step", 10),
    ]
    cells.write_text(
        "model,model_id,m,arm,seed,rep,verdict,route,steps,finish_reason,"
        "completion_tokens,batch\n"
        + "".join(
            f"{deep},x,64,lem,{seed},{rep},{verdict},short,1,stop,"
            f"{tokens},2026-09\n"
            for seed, rep, verdict, tokens in lem
        )
        + "glm-4.7,x,48,lem,100,0,success,short,1,stop,10,2026-09\n",
        encoding="utf-8",
    )
    assert bt.horn_reference([deep, GEMMA.key], cells) == {
        (deep, "lem"): {
            "cells": 4,
            "m": 64,
            "pass": 50.0,
            "tokens_median": 8193,
            "tokens_max": 90000,
        }
    }

    # The committed cells: the paper table's rates, with outputs above the model
    # cards' caps.
    real = bt.horn_reference(list(bt.TRIO))
    assert {k for k, _ in real} == {deep, nemo}
    arms = {"lem", "pad", "disc", "both", "rep", "tjunk"}
    assert {arm for _, arm in real} == arms
    assert all(v["cells"] == 300 for v in real.values())
    assert round(real[(deep, "lem")]["pass"], 1) == 64.0
    assert round(real[(nemo, "rep")]["pass"], 1) == 61.3
    assert real[(deep, "lem")]["tokens_median"] > 8192
    assert all(v["tokens_max"] <= bt.HORN_MAX_TOKENS for v in real.values())
