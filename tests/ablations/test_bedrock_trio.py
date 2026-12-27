"""Offline tests for ``notebooks/ablations/bedrock_trio.py``.

The tests run against the shared OpenAI stub.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import collections
import json
import os
import re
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


@pytest.fixture(name="rs")
def fixture_rs(mantle, monkeypatch):
    """The induction driver under the stub tokenizer.

    Every question gets a reasoned answer.
    """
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
    assert (
        request["path"] == path
        and request["headers"]["Authorization"] == "Bearer tok"
    )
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
    for content, reasoned in (
        ("<think>17*20+17*3</think>391", True),
        ("391", False),
    ):
        mantle.queue_response(_final(content))
        assert bt.probe(model, "us-east-1", {})["reasoned"] is reasoned
    assert bt.reasoned("x") and not bt.reasoned("  ")


def test_pick_reasoning_args_falls_through_then_refuses(mantle):
    mantle.queue_response(_final("391"))
    mantle.queue_response(_final("391", reasoning="thought"))
    args, tried = bt.pick_reasoning_args(GEMMA, "us-east-1")
    assert args == GEMMA.reasoning_candidates[1] and len(tried) == 2
    assert mantle.requests[-1]["body"]["chat_template_kwargs"] == {
        "enable_thinking": True
    }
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
    mantle, monkeypatch, status, error, sent
):
    def refuse(self):
        mantle.requests.append(
            json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        )
        self._reply({"error": {"message": "the reason"}}, status)

    monkeypatch.setattr(mantle.RequestHandlerClass, "do_POST", refuse)
    with pytest.raises(error, match=f"{status} .*the reason"):
        bt.pick_reasoning_args(GEMMA, "us-east-1")
    assert len(mantle.requests) == sent


def test_resolve_ids_warns_about_an_id_missing_from_the_listing(caplog):
    listing = [
        "google.gemma-4-31b",
        "nvidia.nemotron-super-3-120b",
        "deepseek.v3.1",
    ]
    assert bt.resolve_ids(listing) == bt.TRIO and not caplog.records
    # An id missing from the listing is left for the probe to check.
    assert (
        bt.resolve_ids(listing[1:])["gemma-4-31b"].bedrock_id
        == "google.gemma-4-31b"
    )
    assert (
        "google.gemma-4-31b" in caplog.text
        and "deepseek.v3.1" not in caplog.text
    )


def test_arm_names():
    assert bt.INDUCTION_PAPER_ARMS == ("intens", "noise_intens", "extens")
    assert bt.INDUCTION_ARMS == bt.INDUCTION_PAPER_ARMS + tuple(
        ABLATION_CONDITIONS
    )
    assert bt.INDUCTION_ARMS[-1] == "related_intens"


def _cells(arms):
    return {("deepseek-v3.1", arm) for arm in arms}


def _arms(paths):
    return sorted(path.name.split("--")[0] for path in paths)


def _induce(harness):
    bt.run_induction(harness, DSV31, "us-east-1", HIGH, max_parallel=4)


def test_induction_writes_released_layout_and_resumes(mantle, rs, tmp_path):
    harness = bt.induction_harness([DSV31], seeds=[0], results_dir=tmp_path)
    _induce(harness)
    assert len(mantle.requests) == 36, "four arms x 9 questions"
    assert {r["body"]["model"] for r in mantle.requests} == {"deepseek.v3-v1:0"}
    assert all("temperature" not in r["body"] for r in mantle.requests)

    assert set(induction_repro.load_cells(tmp_path / "induction")) == _cells(
        bt.INDUCTION_ARMS
    )
    seed_dir = tmp_path / "induction" / "induction" / "deepseek-v3.1" / "seed=0"
    assert _arms(seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    data = yaml_loads(next(seed_dir.glob("extens--*.yaml")).read_text())
    # The ICLR budget: the context limit less the longest prompt and the
    # template reserve.
    budget = bt.induction_budget("deepseek-v3.1")
    assert (
        rs.MIN_VIABLE_BUDGET <= budget < rs.CONTEXT_LIMIT - rs.TEMPLATE_RESERVE
    )
    assert data["server_config"]["extra_args"] == {
        "max_completion_tokens": budget,
        **HIGH,
    }
    report = bt.induction_reasoning_report(tmp_path)
    assert set(report) == _cells(bt.INDUCTION_ARMS)
    assert all(
        v["unreasoned"] == 0 and v["marks"] == 9 and v["empty_response"] == 0
        for v in report.values()
    )

    _induce(harness)
    assert (
        len(mantle.requests) == 36
    ), "a finished replicate must not be re-billed"


def test_local_tree_with_paper_arms_gets_only_review_arm_empty_answers_counted(
    mantle, rs, tmp_path, monkeypatch
):
    del rs  # Unused: the fixture installs the stub tokenizer in the driver.
    # What Bedrock sometimes returns: the bare answer as reasoning and no
    # content.
    mantle.default_response = _final("", reasoning="280")
    with monkeypatch.context() as m:
        m.setattr(bt, "INDUCTION_ARMS", bt.INDUCTION_PAPER_ARMS)
        _induce(bt.induction_harness([DSV31], seeds=[0], results_dir=tmp_path))
    assert len(mantle.requests) == 27
    _induce(bt.induction_harness([DSV31], seeds=[0], results_dir=tmp_path))
    assert (
        len(mantle.requests) == 36
    ), "only the ablation arm's 9 questions are sent"
    seed_dir = tmp_path / "induction" / "induction" / "deepseek-v3.1" / "seed=0"
    assert _arms(seed_dir.glob("*.yaml")) == sorted(bt.INDUCTION_ARMS)
    report = bt.induction_reasoning_report(tmp_path).values()
    assert all(
        v["empty_response"] == 9 == v["null_score"] and v["unreasoned"] == 0
        for v in report
    )


def test_induction_s3_adds_only_review_arm_resumes_and_pulls_readable_tree(
    mantle, rs, fake_s3, tmp_path, monkeypatch
):
    del rs  # Unused: the fixture installs the stub tokenizer in the driver.
    local, mirror, fresh = (
        tmp_path / "a",
        tmp_path / "mirror",
        tmp_path / "fresh",
    )
    # The bucket as the earlier runner left it: the three paper arms of seed 0.
    with monkeypatch.context() as m:
        m.setattr(bt, "INDUCTION_ARMS", bt.INDUCTION_PAPER_ARMS)
        _induce(
            bt.induction_harness(
                [DSV31], seeds=[0], results_dir=local, s3_uri=URI
            )
        )
    before = dict(fake_s3.objects)
    assert len(mantle.requests) == 27 and len(before) == 3
    # A tree without the ablation arm: the mirror and both reports work.
    assert bt.pull_induction(URI, mirror) == 3
    assert set(induction_repro.load_cells(mirror / "induction")) == _cells(
        bt.INDUCTION_PAPER_ARMS
    )
    assert set(bt.induction_reasoning_report(mirror)) == _cells(
        bt.INDUCTION_PAPER_ARMS
    )
    text = induction_repro.report(mirror / "induction")
    assert "noise_intens-extens" in text and "related_intens" not in text

    harness = bt.induction_harness(
        [DSV31], seeds=[0], results_dir=local, s3_uri=URI
    )
    assert (
        isinstance(harness.store, S3ResultsStore)
        and harness.store.describe() == URI + "/induction"
    )
    _induce(harness)
    assert (
        len(mantle.requests) == 36
    ), "only the ablation arm's 9 questions are sent"
    sent = [r["body"]["messages"][-1]["content"] for r in mantle.requests[27:]]
    assert all(re.search(r"write [a-z]+\.\n\s*\nQuestion:", p) for p in sent)
    key = (
        rf"{PREFIX}/induction/deepseek-v3\.1/seed=0/"
        r"(\w+)--\d{8}T\d{6}\.\d{6}Z\.yaml"
    )
    new = sorted(set(fake_s3.objects) - set(before))
    assert (
        len(new) == 1 and re.fullmatch(key, new[0])[1] == "related_intens"
    ), new
    assert all(
        fake_s3.objects[k] == v for k, v in before.items()
    ), "paper-arm objects untouched"
    matches = [re.fullmatch(key, k) for k in fake_s3.objects]
    assert sorted(m[1] for m in matches if m) == sorted(bt.INDUCTION_ARMS)
    assert (
        len(fake_s3.objects) == 4 and not local.exists()
    ), "S3 is the only copy written"
    assert {
        (c["service"], c["region"]) for c in fake_s3.sent("fresh_client")
    } == {("s3", "us-west-2")}
    _induce(harness)
    assert (
        len(mantle.requests) == 36
    ), "a finished replicate must not be re-billed"
    assert len(fake_s3.objects) == 4

    # A tree with the ablation arm.
    assert bt.pull_induction(URI, mirror) == 1
    assert set(induction_repro.load_cells(mirror / "induction")) == _cells(
        bt.INDUCTION_ARMS
    )
    row = bt.induction_reasoning_report(mirror)[
        ("deepseek-v3.1", "related_intens")
    ]
    assert row["marks"] == 9 and row["unreasoned"] == 0
    first_words = [
        line.split()[:1]
        for line in induction_repro.report(mirror / "induction").splitlines()
    ]
    assert ["related_intens"] in first_words and [
        "related_intens-extens"
    ] in first_words

    # Objects the reader cannot handle are not mirrored; a supersession marker
    # is.
    fake_s3.objects[f"{PREFIX}/induction/README.txt"] = b"x"
    fake_s3.objects[
        f"{PREFIX}/induction/deepseek-v3.1/seed=abc/extens--1.yaml"
    ] = b"x"
    assert bt.pull_induction(URI, fresh) == 4
    assert bt.pull_induction(URI, fresh) == 0, "same-size files are kept"
    assert set(induction_repro.load_cells(fresh / "induction")) == _cells(
        bt.INDUCTION_ARMS
    )
    assert (
        fresh / "induction" / "induction" / "deepseek-v3.1" / "seed=0"
    ).is_dir()
    assert not list(fresh.rglob("*.part")) and not list(
        fresh.rglob("README.txt")
    )
    # The attention replay reads the same mirror, from the same root as the
    # report.
    runs = attention_replay().find_runs(fresh / "induction", "deepseek-v3.1")
    assert _arms(run.path for run in runs) == sorted(bt.INDUCTION_ARMS)
    address = ReplicateAddress(
        tag="ds_v31", info="noise_intens", seed=0, model="deepseek-v3.1"
    )
    harness.store.supersede(
        address, harness.store.list_runs(address)[0], "test"
    )
    assert bt.pull_induction(URI, fresh) == 1
    cells = induction_repro.load_cells(fresh / "induction")
    assert set(cells) == _cells(("intens", "extens", "related_intens"))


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
    assert (
        fake_s3.objects[first] == b'{"n": 1}\n{"n": 2}\n'
    ), "each missing line once"
    assert (
        bt.push_horn_rows(key, URI, out=out) is None
        and len(fake_s3.objects) == 1
    )
    # Same instant, new line: the next free stamp, one second later; the first
    # part stays.
    with out.open("a") as fh:
        fh.write('{"n": 3}\n')
    second = bt.push_horn_rows(key, URI, out=out)
    assert second == f"{NEMO_HORN}rows--20260810T193001.000000Z.jsonl"
    assert (
        fake_s3.objects[second] == b'{"n": 3}\n'
        and fake_s3.objects[first] == b'{"n": 1}\n{"n": 2}\n'
    )

    # Pull appends only what the file lacks, parts in key order, behind a torn
    # last line.
    other = tmp_path / "other.jsonl"
    other.write_text('{"n": 2}\n{"n"')
    assert bt.pull_horn_rows(key, URI, out=other) == 2
    assert other.read_text() == '{"n": 2}\n{"n"\n{"n": 1}\n{"n": 3}\n'
    assert bt.pull_horn_rows(key, URI, out=other) == 0
    assert bt.pull_horn_rows(key, URI, results_dir=tmp_path / "fresh") == 3
    assert (
        tmp_path / "fresh" / "horn" / f"{key}.jsonl"
    ).read_text() == '{"n": 1}\n{"n": 2}\n{"n": 3}\n'
    assert (
        bt.pull_horn_rows("deepseek-v3.1", URI, out=tmp_path / "none.jsonl")
        == 0
    )
    assert not (tmp_path / "none.jsonl").exists()
    assert (
        bt.horn_rows_path(key, tmp_path) == tmp_path / "horn" / f"{key}.jsonl"
    )
    assert (
        bt.horn_rows_path(key, tmp_path, "east-2.v1_x")
        == tmp_path / "horn" / f"{key}--east-2.v1_x.jsonl"
    )
    for bad in ("", "a/b", "a b", "é", "../x"):
        with pytest.raises(ValueError, match="label"):
            bt.horn_rows_path(key, tmp_path, bad)


def test_a_torn_last_line_is_neither_pushed_nor_counted(fake_s3, tmp_path):
    out = tmp_path / "rows.jsonl"
    whole = (
        '{"spec_key": "k", "arm": "lem", "verdict": "success", '
        '"reasoning": "r"}\n'
    )
    out.write_text(whole + '{"spec_k')
    assert (
        fake_s3.objects[bt.push_horn_rows(NEMO.key, URI, out=out)].decode()
        == whole
    )
    with out.open("a") as fh:
        fh.write(
            'ey": "k", "arm": "pad", "verdict": "wrong", "reasoning": ""}\n'
        )
    second = fake_s3.objects[bt.push_horn_rows(NEMO.key, URI, out=out)]
    assert (
        json.loads(second)["arm"] == "pad"
    ), "the completed line goes up whole"
    out.write_text(out.read_text() + '{"torn')
    assert sum(c["rows"] for c in bt.horn_breakdown([out]).values()) == 2


def test_the_s3_helpers_refuse_a_lost_race_and_a_listing_without_a_next_page(
    tmp_path,
):
    del tmp_path  # Unused: a pytest fixture; the fakes here keep all in memory.
    # The key appears between the existence check and the put. S3 says so by
    # code, by status or both.
    for error in (
        client_error("PreconditionFailed", "PutObject", 400),
        client_error("Conflict", "PutObject", 412),
    ):
        s3 = FakeAws()
        s3.put_object = raiser(error)
        with pytest.raises(FileExistsError, match="append-only"):
            objects.put_new(s3, "b", "k", b"x")
    s3 = FakeAws({f"p/{i}": b"x" * i for i in range(5)})
    s3.page_size = 2
    assert list(objects.list_objects(s3, "b", "p/")) == [
        (f"p/{i}", i) for i in range(5)
    ]
    assert len(s3.sent("list_objects_v2")) == 3
    # Parts are read in stamp order whatever order an endpoint lists them in:
    # the first row wins.
    s3.list_objects_v2 = lambda **_kw: {
        "Contents": [{"Key": f"p/rows--{i}.jsonl", "Size": 1} for i in (2, 1)]
    }
    assert bt._horn_parts(s3, "b", "p/") == [
        "p/rows--1.jsonl",
        "p/rows--2.jsonl",
    ]
    pages = iter([{"Contents": [], "IsTruncated": True}] * 3)
    s3.list_objects_v2 = lambda **_kw: next(
        pages
    )  # the first page again and again is an error here
    with pytest.raises(KeyError, match="NextContinuationToken"):
        list(objects.list_objects(s3, "b", "p/"))


def _run_in(region, rung, out, *, reps=1, **kw):
    return bt.run_horn(NEMO, region, HIGH, rung, [100], reps, out=out, **kw)


def _horn_run(rung, out, **kw):
    return _run_in("us-east-1", rung, out, **kw)


def _parts(fake_s3):
    return sorted(k for k in fake_s3.objects if k.startswith(NEMO_HORN))


def _bucket_lines(fake_s3):
    return sorted(
        line
        for k in _parts(fake_s3)
        for line in fake_s3.objects[k].decode().splitlines()
    )


def _lines(path):
    return (
        path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    )


def _reject(mantle, monkeypatch, rejects=lambda n: True):
    """Answer a request with an HTTP 400 when ``rejects`` says so.

    Request number ``n`` (from 0) is rejected when ``rejects(n)``. A 400 is
    permanent to the client: the cell is an ``exception`` row at once, with no
    backoff.
    """
    handler = mantle.RequestHandlerClass
    answer = handler.do_POST

    def post(self):
        if not rejects(len(mantle.requests)):
            return answer(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mantle.requests.append(
            {"path": self.path, "body": body, "headers": dict(self.headers)}
        )
        return self._reply({"error": {"message": "ExpiredTokenException"}}, 400)

    monkeypatch.setattr(handler, "do_POST", post)


def _slow_cells(monkeypatch, seconds, before=lambda: None):
    """Make every Horn cell call ``before`` and wait.

    Return the real ``run_cell``.
    """
    sweep = bt.sweep
    run_cell = sweep.run_cell

    def cell(*args):
        before()
        time.sleep(seconds)
        return run_cell(*args)

    monkeypatch.setattr(sweep, "run_cell", cell)
    return run_cell


def _proof_response(mantle, tmp_path, **kw):
    rung = bt.render_horn_rung(2, [100], rungs_dir=tmp_path / "rungs")
    theory = Theory.from_json((rung / "s0100" / "theory.json").read_text())
    mantle.default_response = _final("\n".join(designed_proof(theory)), **kw)
    return rung


def test_render_horn_rung_leaves_all_eight_arms_and_keeps_paper_arms_identical(
    mantle, tmp_path, monkeypatch
):
    paper_arms = bt.HORN_PAPER_ARMS
    assert (
        bt.HORN_ARMS == tuple(ALL_ARMS)
        and bt.HORN_ARMS[:4] == paper_arms
        and len(bt.HORN_ARMS) == 8
    )
    rungs = tmp_path / "rungs"
    # A rung rendered with the paper arms only (an earlier version of this
    # module) gains the rest.
    rung = bt.render_horn_rung(2, [100], rungs_dir=rungs, arms=paper_arms)
    assert not (rung / "s0100" / "fwd").exists()
    paper = {
        a: (rung / "s0100" / a / "prompt.md").read_bytes() for a in paper_arms
    }
    assert bt.render_horn_rung(2, [100], rungs_dir=rungs) == rung
    assert {
        a for a in ALL_ARMS if (rung / "s0100" / a / "prompt.md").is_file()
    } == set(ALL_ARMS)
    assert paper == {
        a: (rung / "s0100" / a / "prompt.md").read_bytes() for a in paper_arms
    }
    # An empty list exactly: ``None`` would also be falsy.
    problems = horn_repro.verify_rung(rung, 2, [100])
    assert isinstance(problems, list) and not problems
    with pytest.raises(ValueError, match="bad arm"):
        bt.render_horn_rung(2, [100], rungs_dir=rungs, arms=("nope",))
    # A fresh rung asked for one ablation arm also gets the paper arms the
    # digest check reads.
    fresh = bt.render_horn_rung(
        2, [100], rungs_dir=tmp_path / "fresh", arms=("tjunk",)
    )
    assert {p.name for p in (fresh / "s0100").iterdir() if p.is_dir()} == {
        "tjunk",
        *paper_arms,
    }

    assert _proof_response(mantle, tmp_path, reasoning="plan") == rung
    monkeypatch.setenv("HORN_STREAM_COMPLETIONS", "before")
    rows = _horn_run(rung, tmp_path / "rows.jsonl")
    assert sorted(r["arm"] for r in rows) == sorted(ALL_ARMS) and {
        r["verdict"] for r in rows
    } == {"success"}
    assert (
        os.environ["HORN_STREAM_COMPLETIONS"] == "before"
    ), "the run restores the caller's setting"
    only = _horn_run(rung, tmp_path / "paper.jsonl", arms=paper_arms)
    assert sorted(r["arm"] for r in only) == sorted(paper_arms)


def test_horn_cells_send_the_iclr_sampling_and_their_rows_load_and_resume(
    mantle, tmp_path
):
    # U+2028, U+2029 and U+0085 end a line for ``str.splitlines``; the row
    # readers split on ``\n`` only.
    reasoning = "a ∧ b → c\u2028two\u2029three\x85done"
    rung, out = (
        _proof_response(mantle, tmp_path, reasoning=reasoning),
        tmp_path / "rows.jsonl",
    )
    rows = _horn_run(rung, out)
    assert [json.loads(line) for line in _lines(out)] == rows and len(rows) == 8
    assert all(
        r["reasoning"] == reasoning
        and r["provider"] == "bedrock-mantle:us-east-1"
        for r in rows
    )
    body = mantle.requests[-1]["body"]
    assert (
        body["temperature"],
        body["seed"],
        body["stream"],
        body["reasoning_effort"],
    ) == (0.7, 0, True, "high")
    assert mantle.requests[-1]["path"] == "/v1/chat/completions"
    # The ICLR budget: the protocol's cap, cut so that prompt and output fit its
    # context.
    iclr = json.loads(
        (REPO_ROOT / "smolbench/deduction/horn/iclr.json").read_text()
    )
    limits = (
        iclr["sampling"]["max_tokens"],
        iclr["sampling"]["context_length"],
    )
    assert (
        limits
        == (bt.HORN_MAX_TOKENS, bt.HORN_CONTEXT_LENGTH)
        == (131072, 131072)
    )
    sent = {r["max_tokens_sent"] for r in rows}
    assert body["max_tokens"] in sent and all(
        100_000 < s < bt.HORN_MAX_TOKENS for s in sent
    )
    assert (
        {r["scoring"] for r in rows} == {iclr["scoring"]} == {bt.HORN_SCORING}
    )
    capped = _horn_run(
        rung, tmp_path / "capped.jsonl", arms=("lem",), max_tokens=4096
    )
    assert [r["max_tokens_sent"] for r in capped] == [4096]

    before = len(mantle.requests)
    assert (
        _horn_run(rung, out) == [] and len(mantle.requests) == before
    ), "every row counts as done"
    cells, dropped = stats.load_rows([out])
    assert (
        not dropped
        and set(cells) == {(NEMO.key, "m2")}
        and len(cells[(NEMO.key, "m2")]) == 8
    )
    assert bt.horn_breakdown([out])[(NEMO.key, "lem")]["unreasoned"] == 0


def test_horn_s3_uploads_parts_and_a_fresh_machine_resumes_with_no_requests(
    mantle, fake_s3, tmp_path
):
    rung, first = (
        _proof_response(mantle, tmp_path, reasoning="plan"),
        tmp_path / "a" / "rows.jsonl",
    )
    assert (
        len(_horn_run(rung, first, s3_uri=URI, push_every=3))
        == 8
        == len(mantle.requests)
    )
    # 8 new rows with a push every 3: parts of 3 and 3, then the remaining 2 at
    # the end.
    parts = _parts(fake_s3)
    assert len(parts) == 3
    assert all(
        re.fullmatch(
            r"rows--\d{8}T\d{6}\.\d{6}Z\.jsonl", p.removeprefix(NEMO_HORN)
        )
        for p in parts
    )
    assert (
        _bucket_lines(fake_s3) == sorted(_lines(first))
        and len(set(_lines(first))) == 8
    )
    assert {
        (c["service"], c["region"]) for c in fake_s3.sent("fresh_client")
    } == {("s3", "us-west-2")}

    stored, second = dict(fake_s3.objects), tmp_path / "b" / "rows.jsonl"
    assert _horn_run(rung, second, s3_uri=URI) == []
    assert (
        len(mantle.requests) == 8
    ), "rows collected elsewhere must not be re-billed"
    assert (
        sorted(_lines(second)) == sorted(_lines(first))
        and fake_s3.objects == stored
    )


def test_push_file_refuses_an_existing_key_and_check_bucket_reports_failures(
    fake_s3, tmp_path
):
    probe = tmp_path / "probes.json"
    probe.write_text("{}\n")
    key = bt.push_file(probe, URI, "probes/probes--1.json")
    assert (
        key == f"{PREFIX}/probes/probes--1.json"
        and fake_s3.objects[key] == b"{}\n"
    )
    probe.write_text("changed")
    with pytest.raises(FileExistsError, match="append-only"):
        bt.push_file(probe, URI, "probes/probes--1.json")
    assert fake_s3.objects[key] == b"{}\n"

    bt.check_bucket(URI)
    listed = fake_s3.sent("list_objects_v2")[-1]
    assert (listed["Prefix"], listed["MaxKeys"]) == (f"{PREFIX}/", 1)
    fake_s3.list_objects_v2 = raiser(
        client_error("AccessDenied", "ListObjectsV2")
    )
    with pytest.raises(RuntimeError, match="cannot list s3://.*AccessDenied"):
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
    """Seed 0 prompts of this branch, and the released ones.

    The released ones' ``extens`` had the listing only.
    """
    quizzes = bt.induction_quizzes(0, "deepseek-v3.1")
    mine = {
        a: [SimpleNamespace(prompt=q.prompt) for q in quizzes[a]]
        for a in bt.INDUCTION_ARMS
    }
    listing_only = replace(
        rs.CONDITIONS["extens"], context=lambda c: c.extensional
    )
    monkeypatch.setattr(
        rs,
        "CONDITIONS",
        MappingProxyType(dict(rs.CONDITIONS) | {"extens": listing_only}),
    )
    old = rs.make_quizzes(0, "deepseek-v3.1")
    return mine, {
        a: [q.prompt for q in old[a]] for a in bt.INDUCTION_PAPER_ARMS
    }


def test_check_induction_prompts_names_the_arm_and_index_of_a_mismatch(prompts):
    mine, released = prompts
    # The added rule lines of related_intens[i] follow its 9 real rules.
    added = [_RULE.findall(q.prompt)[9:] for q in mine["related_intens"]]
    (k0, lab0), (k1, lab1) = added[3][:2]
    first, second = (
        f"Every {k0} positions write {lab0}.\n",
        f"Every {k1} positions write {lab1}.\n",
    )
    real_label = _RULE.findall(mine["intens"][0].prompt)[0][1]
    last_rule = re.findall(
        r"Every \d+ positions write \w+\.\n", mine["intens"][5].prompt
    )[-1]
    # The stream reference is the first question with the most added lines; 3 is
    # not it.
    counts = [len(lines) for lines in added]
    assert counts.index(max(counts)) != 3
    cases = [
        ("intens", 3, lambda p: p + " ", ""),
        # A rules block that is not the intens prompt's, cut short (still a
        # prefix of it), or absent.
        ("extens", 2, _swap("write ", "write Z"), "rules block"),
        ("extens", 5, _swap(last_rule, ""), "rules block"),
        ("extens", 0, lambda _p: released["extens"][0], "rules block"),
        ("extens", 1, _swap("Position 2:", "Position 2 :"), ""),
        ("noise_intens", 4, lambda p: p + "\n\nextra words", ""),
        ("related_intens", 3, _swap("How many", "How  many"), "question"),
        (
            "related_intens",
            3,
            _swap(first, f"Every 97 positions write {lab0}.\n"),
            "period",
        ),
        (
            "related_intens",
            3,
            _swap(first, f"Every {k0} positions write {real_label}.\n"),
            "label",
        ),
        (
            "related_intens",
            3,
            _swap(first, f"Every {k0} positions write {real_label}q.\n"),
            "label",
        ),
        ("related_intens", 3, _swap(first + second, first + first), "repeat"),
        ("related_intens", 3, _swap(first + second, second + first), "prefix"),
        (
            "related_intens",
            3,
            _swap("\nQuestion:", "\x0b\x0b\x0b\nQuestion:"),
            "token count",
        ),
        # The whitespace-only control (noise_intens) has the right count but no
        # related text.
        (
            "related_intens",
            3,
            lambda _p: mine["noise_intens"][3].prompt,
            "leftover",
        ),
        ("related_intens", 0, _swap("write ", "write z"), "rules"),
    ]
    tok = StubTokenizer()
    for arm, i, edit, problem in cases:
        with pytest.raises(AssertionError, match=rf"{arm}\[{i}\].*{problem}"):
            bt.check_induction_prompts(
                _edited(mine, arm, i, edit), released, tok
            )
    # The unedited prompts pass, although the two definitions of extens differ.
    assert (
        mine["extens"][0].prompt != released["extens"][0]
        and mine["intens"][0].prompt == released["intens"][0]
    )
    report = bt.check_induction_prompts(mine, released, tok)
    assert report == bt.check_related_prompts(
        mine["intens"], mine["extens"], mine["related_intens"], tok
    )
    assert (
        [r["added_lines"] for r in report] == counts
        and min(counts) > 100
        and len(report) == 9
    )
    assert all(r["pad_tokens"] >= 0 for r in report)
    with pytest.raises(
        AssertionError, match="extens: the released file has no prompts"
    ):
        bt.check_induction_prompts(mine, {"intens": released["intens"]}, tok)
    without_related = {a: v for a, v in mine.items() if a != "related_intens"}
    with pytest.raises(AssertionError, match=r"related_intens: no prompts"):
        bt.check_induction_prompts(without_related, released, tok)


def test_horn_interrupt_keeps_every_started_cell_and_bills_no_queued_one(
    mantle, fake_s3, tmp_path, monkeypatch
):
    rung, out = (
        _proof_response(mantle, tmp_path, reasoning="plan"),
        tmp_path / "rows.jsonl",
    )
    dump_row = bt._dump_row
    interrupting_dump = Mock(
        wraps=dump_row,
        side_effect=chain([DEFAULT, KeyboardInterrupt], repeat(DEFAULT)),
    )
    _slow_cells(
        monkeypatch, 0.2
    )  # keeps most of the queue unstarted when the interrupt lands
    monkeypatch.setattr(bt, "_dump_row", interrupting_dump)
    with pytest.raises(KeyboardInterrupt):
        _horn_run(rung, out, s3_uri=URI, concurrency=2)
    started, local = len(mantle.requests), _lines(out)
    assert 2 <= started < 8, "the queue behind the interrupt is cancelled"
    assert (
        len(local) == started == len(set(local))
    ), "a cell that was sent leaves its row"
    assert _bucket_lines(fake_s3) == sorted(local)
    monkeypatch.setattr(bt, "_dump_row", dump_row)
    assert len(_horn_run(rung, out, s3_uri=URI)) == 8 - started
    assert (
        len(mantle.requests) == 8
    ), "the rerun sends only the cells the interrupt dropped"


def test_horn_deadline_in_the_past_starts_no_cell_and_writes_no_row(
    mantle, fake_s3, tmp_path, capsys
):
    rung, out = (
        _proof_response(mantle, tmp_path, reasoning="plan"),
        tmp_path / "rows.jsonl",
    )
    assert _horn_run(rung, out, s3_uri=URI, deadline=NOW) == []
    assert mantle.requests == [] and _lines(out) == [] and not fake_s3.objects
    assert "8 of 8 cells left unstarted" in capsys.readouterr().out


def test_horn_deadline_passing_mid_run_keeps_started_cells_rerun_sends_rest(
    mantle, fake_s3, tmp_path, monkeypatch, capsys
):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    out = tmp_path / "rows.jsonl"
    run_cell = _slow_cells(
        monkeypatch, 1.0
    )  # the deadline passes while the first cells run
    deadline = bt.utcnow() + timedelta(seconds=0.5)
    rows = _horn_run(rung, out, s3_uri=URI, concurrency=2, deadline=deadline)
    started = len(mantle.requests)
    assert (
        0 < started < 8 and len(rows) == started
    ), "a cell started before the deadline keeps its row"
    local = out.read_text().splitlines()
    assert len(local) == started and _bucket_lines(fake_s3) == sorted(local)
    assert f"{8 - started} of 8 cells left unstarted" in capsys.readouterr().out

    monkeypatch.setattr(bt.sweep, "run_cell", run_cell)
    assert len(_horn_run(rung, out, s3_uri=URI)) == 8 - started
    assert (
        len(mantle.requests) == 8
    ), "the rerun sends exactly the cells the deadline left"


def test_horn_stops_after_consecutive_failures_pushes_and_a_later_run_completes(
    mantle, fake_s3, tmp_path, monkeypatch
):
    rung, out, rejecting = (
        _proof_response(mantle, tmp_path, reasoning="plan"),
        tmp_path / "rows.jsonl",
        [True],
    )
    _reject(mantle, monkeypatch, lambda _n: rejecting[0])
    with pytest.raises(
        bt.HornRunStopped, match=r"2 consecutive.*last error: HTTPError: 400"
    ):
        _horn_run(
            rung, out, s3_uri=URI, concurrency=1, max_consecutive_failures=2
        )
    sent = len(mantle.requests)
    assert 2 <= sent < 8, "the cells behind the failures are not started"
    assert len(_lines(out)) == sent and _bucket_lines(fake_s3) == sorted(
        _lines(out)
    ), "the final push happened"
    assert {json.loads(line)["verdict"] for line in _lines(out)} == {
        "exception"
    }
    # Exception rows are not done: the rerun repeats those cells and sends the
    # never-started ones.
    rejecting[0] = False
    assert [r["verdict"] for r in _horn_run(rung, out, s3_uri=URI)] == [
        "success"
    ] * 8
    assert len(mantle.requests) == sent + 8


def test_horn_failure_count_resets_on_a_success_and_zero_disables_the_limit(
    mantle, tmp_path, monkeypatch
):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    # With one worker the rows come back in request order: two failures, a
    # success, and so on.
    _reject(mantle, monkeypatch, lambda n: n % 3 != 2)
    rows = _horn_run(
        rung, tmp_path / "a.jsonl", concurrency=1, max_consecutive_failures=3
    )
    assert [r["verdict"] == "exception" for r in rows] == [
        True,
        True,
        False,
        True,
        True,
        False,
        True,
        True,
    ]
    _reject(mantle, monkeypatch)
    rows = _horn_run(
        rung, tmp_path / "b.jsonl", concurrency=1, max_consecutive_failures=0
    )
    assert [r["verdict"] for r in rows] == ["exception"] * 8


def test_horn_stop_is_reported_when_final_push_fails_repeated_arm_runs_once(
    mantle, fake_s3, tmp_path, monkeypatch
):
    del fake_s3  # Unused: the fixture routes the S3 client to a fake bucket.
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    assert (
        len(_horn_run(rung, tmp_path / "twice.jsonl", arms=("lem", "lem")))
        == 1
        == len(mantle.requests)
    )
    _reject(mantle, monkeypatch)
    monkeypatch.setattr(
        bt, "push_horn_rows", raiser(client_error("ExpiredToken", "PutObject"))
    )
    out = tmp_path / "rows.jsonl"
    with pytest.raises(bt.HornRunStopped, match="2 consecutive"):
        _horn_run(
            rung, out, s3_uri=URI, concurrency=1, max_consecutive_failures=2
        )
    assert len(out.read_text().splitlines()) >= 2, "the rows stay on disk"


def test_horn_periodic_push_failure_is_survived_and_the_final_one_is_raised(
    mantle, fake_s3, tmp_path, monkeypatch
):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    expired = client_error("ExpiredToken", "PutObject")
    flaky_put = Mock(
        wraps=fake_s3.put_object,
        side_effect=chain([expired] * 2, repeat(DEFAULT)),
    )
    monkeypatch.setattr(fake_s3, "put_object", flaky_put)
    out = tmp_path / "a.jsonl"
    assert len(_horn_run(rung, out, s3_uri=URI, push_every=3)) == 8
    in_bucket = _bucket_lines(fake_s3)
    assert (
        in_bucket == sorted(out.read_text().splitlines())
        and len(in_bucket) == 8
    )

    # A failing final push raises, with every row already on disk for the next
    # run to push.
    fake_s3.objects.clear()
    flaky_put.side_effect = expired
    other = tmp_path / "b.jsonl"
    other.write_text(out.read_text())
    with pytest.raises(ClientError):
        _horn_run(rung, other, s3_uri=URI, reps=2, push_every=99)
    assert len(other.read_text().splitlines()) == 16 and not fake_s3.objects
    flaky_put.side_effect = None
    assert (
        bt.push_horn_rows(NEMO.key, URI, out=other)
        and len(mantle.requests) == 16
    )


def test_horn_survives_a_failed_duplicate_count(
    mantle, fake_s3, tmp_path, monkeypatch, capsys
):
    """The rows are on disk and pushed by then; the count is only a warning."""
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    monkeypatch.setattr(
        bt,
        "count_horn_duplicates",
        raiser(client_error("ExpiredToken", "GetObject")),
    )
    assert (
        len(_horn_run(rung, tmp_path / "a.jsonl", arms=("lem",), s3_uri=URI))
        == 1
        == len(_bucket_lines(fake_s3))
    )
    assert "could not count duplicate rows" in capsys.readouterr().out


@pytest.mark.parametrize(
    "kw, word",
    [
        *(
            ({"rep_indices": bad}, "rep_indices")
            for bad in ([3], [0, -1], [1, 7])
        ),
        ({"deadline": datetime(2026, 11, 16, 10, 30)}, "timezone-aware"),
        ({"max_consecutive_failures": -1}, "max_consecutive_failures"),
        *(
            ({"concurrency": 8, "ramp_start": bad}, "ramp_start")
            for bad in (9, 0, -1)
        ),
        *(
            ({"ramp_start": 2, "ramp_minutes": bad}, "ramp_minutes")
            for bad in (0, -1.0, float("inf"))
        ),
    ],
)
def test_horn_refuses_bad_arguments_before_sending(mantle, tmp_path, kw, word):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    with pytest.raises(ValueError, match=word):
        _horn_run(rung, tmp_path / "a.jsonl", reps=3, **kw)
    assert mantle.requests == [] and not (tmp_path / "a.jsonl").exists()


def test_horn_rep_indices_run_only_those_replicates_later_call_sends_rest(
    mantle, tmp_path, capsys
):
    rung, out = (
        _proof_response(mantle, tmp_path, reasoning="plan"),
        tmp_path / "rows.jsonl",
    )
    rows = _horn_run(rung, out, reps=3, rep_indices=[1])
    assert len(rows) == 8 == len(mantle.requests) and {
        r["rep"] for r in rows
    } == {1}
    # The decoding seed is the replicate index, also when a filter picks the
    # replicate.
    assert {r["body"]["seed"] for r in mantle.requests} == {1}
    assert (
        "0 of 8 cells of this call are already done" in capsys.readouterr().out
    )
    assert len(_horn_run(rung, out, reps=3)) == 16
    assert {r["body"]["seed"] for r in mantle.requests[8:]} == {0, 2}
    assert _horn_run(rung, out, reps=3, rep_indices=[0, 1, 2]) == []
    assert (
        _horn_run(rung, tmp_path / "none.jsonl", reps=3, rep_indices=[]) == []
    ), "an empty filter runs nothing"
    assert len(mantle.requests) == 24
    printed = capsys.readouterr().out
    assert (
        "8 of 24 cells of this call are already done" in printed
        and "24 of 24 cells of this call" in printed
    )


# ------------------------------------------------- two processes of one model


def _from_region(rung, tmp_path, label, region, rep_indices, **kw):
    """One process's run: its own region, replicates and rows file."""
    out = bt.horn_rows_path(NEMO.key, tmp_path, label)
    return out, _run_in(
        region, rung, out, reps=3, s3_uri=URI, rep_indices=rep_indices, **kw
    )


def _times_stored(fake_s3):
    """How many bucket rows each cell has, sorted."""
    rows = map(json.loads, _bucket_lines(fake_s3))
    return sorted(
        collections.Counter(
            (r["arm"], r["seed"], r["rep"]) for r in rows
        ).values()
    )


def test_two_processes_of_one_model_fill_store_once_every_file_after_pull(
    mantle, fake_s3, tmp_path, monkeypatch, capsys
):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    monkeypatch.setattr(
        bt, "utcnow", lambda: NOW
    )  # both pushes pick the same stamp
    out1, rows1 = _from_region(rung, tmp_path, "east-1", "us-east-1", [0, 2])
    out2, rows2 = _from_region(rung, tmp_path, "east-2", "us-east-2", [1])
    assert (len(rows1), len(rows2)) == (16, 8) and len(mantle.requests) == 24
    assert _times_stored(fake_s3) == [1] * 24
    assert (
        len(_parts(fake_s3)) == 2
    ), "the same-instant pushes took distinct, free stamps"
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
    assert [
        bt.pull_horn_rows(NEMO.key, URI, out=out) for out in (out1, out2)
    ] == [8, 0]
    assert (
        sorted(_lines(out1)) == _bucket_lines(fake_s3) == sorted(_lines(out2))
    )
    # The reports read the main file, which no labelled run writes: a pull fills
    # it with every row.
    main = bt.horn_rows_path(NEMO.key, tmp_path)
    assert (
        not main.exists()
        and bt.pull_horn_rows(NEMO.key, URI, results_dir=tmp_path) == 24
    )
    cells, dropped = stats.load_rows([main])
    per_seed = cells[(NEMO.key, "m2")].values()
    assert (
        not dropped
        and len(per_seed) == 8
        and {len(reps) for c in per_seed for reps in c.values()} == {3}
    )
    assert (
        _from_region(rung, tmp_path, "east-1", "us-east-1", [0, 2])[1] == []
        and len(mantle.requests) == 24
    )


def test_second_process_started_while_first_pushes_sees_rows_pushed_so_far(
    mantle, fake_s3, tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "HORN_STREAM_COMPLETIONS", "1"
    )  # two overlapping runs share the process environment
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    _slow_cells(monkeypatch, 0.1)
    result = {}

    def first():
        result["rows"] = _from_region(
            rung,
            tmp_path,
            "east-1",
            "us-east-1",
            [0, 2],
            concurrency=2,
            push_every=2,
        )[1]

    thread = threading.Thread(target=first)
    thread.start()
    give_up = time.monotonic() + 30
    while not _parts(fake_s3) and time.monotonic() < give_up:
        time.sleep(0.02)
    pushed = set(_bucket_lines(fake_s3))
    assert pushed, "the first process must have pushed before the second starts"
    out2, rows2 = _from_region(
        rung, tmp_path, "east-2", "us-east-2", [1], concurrency=2
    )
    thread.join(30)
    assert (
        len(result["rows"]) == 16
        and len(rows2) == 8
        and pushed <= set(_lines(out2))
    )
    assert _times_stored(fake_s3) == [1] * 24 and len(mantle.requests) == 24


def test_overlapping_processes_report_the_duplicate_rows(
    mantle, fake_s3, tmp_path, monkeypatch, capsys
):
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    # Process A keeps replicate 1 local; its rows reach the bucket while process
    # B runs 1 and 2.
    out_a = tmp_path / "a.jsonl"
    rows_a, pushed = _horn_run(rung, out_a, reps=3, rep_indices=[1]), []
    _slow_cells(
        monkeypatch,
        0,
        lambda: pushed
        or pushed.append(bt.push_horn_rows(NEMO.key, URI, out=out_a)),
    )
    capsys.readouterr()
    _, rows_b = _from_region(
        rung, tmp_path, "b", "us-east-2", [1, 2], concurrency=1
    )
    printed = capsys.readouterr().out
    assert "0 of 16 cells of this call are already done" in printed
    assert "8 of 16 rows written by this call duplicate" in printed
    assert _times_stored(fake_s3) == [1] * 8 + [2] * 8
    assert [
        bt.count_horn_duplicates(NEMO.key, URI, rows)
        for rows in (rows_a, rows_b)
    ] == [8, 8]
    # A process that starts now finds replicate 1 done and says so.
    assert (
        _horn_run(
            rung, tmp_path / "c.jsonl", reps=3, rep_indices=[1], s3_uri=URI
        )
        == []
    )
    assert (
        "8 of 8 cells of this call are already done" in capsys.readouterr().out
    )


def test_an_exception_row_does_not_make_a_retry_a_duplicate(fake_s3, tmp_path):
    del fake_s3  # Unused: the fixture routes the S3 client to a fake bucket.
    cell = {
        "model": "m",
        "rung": "r",
        "arm": "lem",
        "seed": 100,
        "rep": 0,
        "provider": "p",
    }
    failed, retried = cell | {"verdict": "exception"}, cell | {
        "verdict": "success",
        "t": 1,
    }
    out = tmp_path / "rows.jsonl"
    out.write_text(bt._dump_row(failed) + "\n" + bt._dump_row(retried) + "\n")
    assert bt.push_horn_rows(NEMO.key, URI, out=out)
    assert (
        bt.count_horn_duplicates(NEMO.key, URI, [failed, retried]) == 1
    ), "only the failed row is covered"
    assert bt.count_horn_duplicates(NEMO.key, URI, [retried]) == 0


# ------------------------------------------------- the load ramp


def _ramp_run(mantle, tmp_path, monkeypatch, sleep, **kw):
    """Run the cells of one theory, each holding for ``sleep`` seconds.

    Returns the rows and, as each cell began, (cells in flight, seconds since
    the ramp started).
    """
    rung = _proof_response(mantle, tmp_path, reasoning="plan")
    sweep, run_cell, clock = bt.sweep, bt.sweep.run_cell, bt._ramp_clock
    started, lock, inflight, seen = [], threading.Lock(), [0], []

    def watched_clock():
        started.append(clock())
        return started[-1]

    def slow_cell(*args):
        with lock:
            inflight[0] += 1
            seen.append(
                (inflight[0], clock() - started[0] if started else 0.0)
            )  # no ramp, no start time
        try:
            time.sleep(sleep)
            return run_cell(*args)
        finally:
            with lock:
                inflight[0] -= 1

    monkeypatch.setattr(sweep, "run_cell", slow_cell)
    monkeypatch.setattr(bt, "_ramp_clock", watched_clock)
    return _horn_run(rung, tmp_path / "rows.jsonl", **kw), seen


def test_horn_ramp_never_exceeds_the_current_limit_and_reaches_the_concurrency(
    mantle, tmp_path, monkeypatch
):
    interval = 0.01 * 60  # ramp_minutes=0.01
    rows, seen = _ramp_run(
        mantle,
        tmp_path,
        monkeypatch,
        0.25,
        reps=4,
        concurrency=8,
        ramp_start=2,
        ramp_minutes=0.01,
    )
    assert len(rows) == 32 == len(mantle.requests)
    for flying, elapsed in seen:
        assert flying <= min(8, 2 * 2 ** int(elapsed // interval)), (
            flying,
            elapsed,
        )
    assert (
        max(flying for flying, _ in seen) == 8
    ), "the limit reaches the concurrency"
    assert (
        max(flying for flying, elapsed in seen if elapsed < interval) == 2
    ), "and starts at ramp_start"


@pytest.mark.parametrize(
    "kw, most",
    [
        ({"concurrency": 8}, 8),
        ({"concurrency": 4, "ramp_start": 4, "ramp_minutes": 30}, 4),
    ],
)
def test_horn_without_a_ramp_or_with_one_at_the_concurrency_starts_every_worker(
    mantle, tmp_path, monkeypatch, kw, most
):
    rows, seen = _ramp_run(mantle, tmp_path, monkeypatch, 0.25, **kw)
    assert len(rows) == 8 and max(flying for flying, _ in seen) == most


def test_cells_waiting_for_the_ramp_give_up_at_the_deadline_or_the_stop(
    mantle, tmp_path, monkeypatch, capsys
):
    begun, slow = time.monotonic(), {
        "concurrency": 4,
        "ramp_start": 1,
        "ramp_minutes": 30,
    }
    rows, seen = _ramp_run(
        mantle,
        tmp_path,
        monkeypatch,
        1.0,
        deadline=bt.utcnow() + timedelta(seconds=0.4),
        **slow,
    )
    assert (
        len(rows) == 1 == len(mantle.requests) == len(seen)
    ), "only the cell that held the single slot ran"
    assert (
        "7 of 8 cells left unstarted (deadline passed)"
        in capsys.readouterr().out
    )
    _reject(mantle, monkeypatch)
    with pytest.raises(bt.HornRunStopped, match="2 consecutive"):
        _horn_run(
            tmp_path / "rungs" / "m2",
            tmp_path / "stop.jsonl",
            max_consecutive_failures=2,
            **slow,
        )
    assert (
        2 <= len(mantle.requests) - 1 <= 3
    ), "one slot: a third cell may start before the stop flag is set"
    assert (
        time.monotonic() - begun < 20
    ), "no waiting cell waited out the 30-minute ramp"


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
    assert {arm for _, arm in real} == {
        "lem",
        "pad",
        "disc",
        "both",
        "rep",
        "tjunk",
    }
    assert all(v["cells"] == 300 for v in real.values())
    assert round(real[(deep, "lem")]["pass"], 1) == 64.0
    assert round(real[(nemo, "rep")]["pass"], 1) == 61.3
    assert real[(deep, "lem")]["tokens_median"] > 8192
    assert all(v["tokens_max"] <= bt.HORN_MAX_TOKENS for v in real.values())
