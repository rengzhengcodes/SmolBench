"""The Horn sweep, Bedrock and calibration scripts, against offline fakes."""

import json
import os
import shutil
from types import SimpleNamespace

import pytest
from conftest import chat_completion

from smolbench.deduction.horn.checker import designed_proof
from smolbench.core.run_config import load_run
from smolbench.deduction.horn.cli import RenderRun, cmd_render
from smolbench.deduction.horn.render import load_arm
from tests._paths import SCRIPTS, load_by_path
from tests.fakes import FakeAws, horn_row, write_rows, write_rung


def _load(name: str):
    return load_by_path(SCRIPTS / "deduction" / "horn" / f"{name}.py", f"horn_{name}")


def _render(out, **keys):
    cmd_render(RenderRun(command="render", m=3, out=str(out), **keys))


def _argv(folder, **keys):
    """The command line of a run file whose one entry holds ``keys``; JSON is YAML."""
    (folder / "config.yaml").write_text(json.dumps({"runs": {"one": keys}}, default=str))
    return [str(folder / "config.yaml"), "one"]


@pytest.fixture(scope="module")
def sweep():
    return _load("sweep")


@pytest.fixture(scope="module")
def rung(tmp_path_factory):
    """Seeds 0 and 1, arms ``lem`` and ``both``."""
    out = tmp_path_factory.mktemp("rungs") / "rung_a"
    _render(out, seeds="0,1", arms=["lem", "both"])
    return out


def _args(url, rung, out, **extra):
    keys = {"endpoint": url, "model": "stub-model", "spec_key": "gemma-4-e2b", "rung_dir": rung,
            "arms": ["lem", "both"], "out": out, "max_retries": 1}
    return _argv(out.parent, **keys | extra)


def _rows(out):
    return [json.loads(line) for line in out.read_text().splitlines()]


def _proof(cell_dir):
    return "\n".join(designed_proof(load_arm(cell_dir)[0]))


def test_sweep_request_reasoning_split_and_cap_hit(sweep, rung, stub_server, tmp_path):
    out, proof = tmp_path / "rows.jsonl", _proof(rung / "s0000" / "lem")
    first = proof.splitlines()[0]
    usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    capped = chat_completion(None, reasoning_content="still thinking", usage=usage)
    capped["choices"][0]["finish_reason"] = "length"  # the cap hit inside the reasoning: null content
    stub_server.queue_response(capped)
    final = f"Draft:\n{first}\n\nFinal proof:\n```\n{proof}\n```\nThat completes it.\n"
    stub_server.queue_response(chat_completion(final, reasoning_content=f"try {first}", usage=usage))
    stub_server.default_response = chat_completion(f"<think>try {first}</think>\n{final}", usage=usage)
    args = _args(stub_server.base_url, rung, out, seeds="0", replicates=2, concurrency=1)
    assert sweep.main([*args, "--dry-run"]) == 0 and not out.exists() and stub_server.requests == []
    assert sweep.main(args) == 0
    body = stub_server.requests[0]["body"]
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["max_tokens"] == 32768 and body["temperature"] == 0.7 and body["stream"] is True
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    rows = _rows(out)
    assert [(r["finish_reason"], r["verdict"]) for r in rows] == [("length", "length")] + [("stop", "success")] * 3
    assert rows[0]["content"] == "" and all(r["reasoning_chars"] > 0 for r in rows)
    assert all(r["sampling"]["max_tokens"] == r["max_tokens_sent"] == 32768 for r in rows)
    assert sweep.main(args) == 0  # a cap hit is a scored cell: nothing is left to send
    assert len(stub_server.requests) == 4 and _rows(out) == rows


def test_concurrent_cells_second_rung_and_torn_tail(sweep, rung, monkeypatch, tmp_path):
    """Each response is scored against its own theory; a rung of the same seeds is a new set of cells."""
    proofs = {(d / "prompt.md").read_text(): _proof(d) for d in rung.glob("s*/*/")}
    sent = []

    def complete(prompt, model, seed, **_kw):
        sent.append((prompt, seed))
        return sweep.ChatResult(proofs[prompt], None, 1, 1, 0, 2, model, "stop")

    monkeypatch.setattr(sweep, "ChatClient", lambda **_kw: SimpleNamespace(complete=complete))
    rung_b, out = tmp_path / "rung_b", tmp_path / "rows.jsonl"
    shutil.copytree(rung, rung_b)
    for n, directory in enumerate((rung, rung_b), 1):
        assert sweep.main(_args("http://x", directory, out, replicates=2, concurrency=4)) == 0
        rows = _rows(out)
        assert len(rows) == len(sent) == 8 * n and {r["verdict"] for r in rows} == {"success"}
        assert len({(r["rung"], r["arm"], r["seed"], r["rep"]) for r in rows}) == 8 * n
    assert {r["rung"] for r in rows} == {"rung_a", "rung_b"}
    with out.open("a") as fh:
        fh.write('{"model": "stub-model", "rung": "x", "arm": "lem", "seed": 0, "re')
    assert sweep.main(_args("http://x", rung, out, replicates=2)) == 0
    assert _rows(out) == rows and len(sent) == 16


@pytest.mark.parametrize("finish_reason", ["abort", "", None])
def test_a_response_that_did_not_finish_is_an_exception_row(sweep, finish_reason):
    """The sweep retries it, although ``verdict_fields`` scores a stored row without a reason."""
    result = sweep.ChatResult("derive a(c) from b(c)", None, 1, 1, 0, 2, "m", finish_reason)
    assert sweep.score(None, None, result, "iclr") == {
        "answer": "", "verdict": "exception", "steps": 0, "route": "", "reason": f"finish_reason={finish_reason!r}",
        "ignored_lines": 0, "scoring": "iclr"}


@pytest.mark.parametrize("max_tokens,prompt_tokens,cap", [
    (131072, 0, 131072 - 1024), (131072, 1100, 131072 - 1650 - 1024), (131072, 4000, 131072 - 6000 - 1024),
    (32768, 15000, 32768), (32768, 130000, 1024)])
def test_output_cap_fits_the_context(sweep, max_tokens, prompt_tokens, cap):
    st = sweep.Settings("m", "k", {"max_tokens": max_tokens, "temperature": 0.7}, 131072, 1, 1, None)
    assert sweep.output_cap(st, prompt_tokens) == cap


def test_cells_are_replicate_major(sweep, tmp_path):
    """A run cut short leaves paired observations: every seed and arm at replicate 0 comes first."""
    cells = sweep.cells_in(write_rung(tmp_path) / "m20", ["lem", "pad"], None, 3)
    assert [c.key for c in cells] == [
        ("m20", arm, seed, rep) for rep in range(3) for seed in (100, 101) for arm in ("lem", "pad")]


def test_thinking_args(sweep):
    assert sweep.thinking_args("deepseek-v4-flash", "auto") == {"chat_template_kwargs": {"thinking": True}}
    assert sweep.thinking_args("gemma-4-e2b", "auto") == {"chat_template_kwargs": {"enable_thinking": True}}
    assert sweep.thinking_args("ministral-3-8b", "auto") == {}
    assert sweep.thinking_args("anything", "off") == {}
    with pytest.raises(SystemExit):
        sweep.thinking_args("not-a-roster-model", "auto")  # fails closed
    assert sweep.provider_system_prompt("gemma-4-e2b") is None


def test_abort_is_exception_retried_and_nonzero_exit(sweep, stub_server, tmp_path):
    rung, out = tmp_path / "rung", tmp_path / "rows.jsonl"
    _render(rung, seeds="0", arms=["lem", "both"])
    meta = json.loads((rung / "s0000" / "lem" / "meta.json").read_text())
    proof = "\n".join(meta["designed_proof"])
    usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    answer = f"<think>hm</think>\nFinal proof:\n```\n{proof}\n```\n"
    stub_server.default_response = chat_completion(answer, usage=usage)
    aborted = chat_completion("", usage=usage)
    aborted["choices"][0]["finish_reason"] = "abort"
    stub_server.queue_response(aborted)
    args = _args(stub_server.base_url, rung, out, spec_key="ministral-3-8b", concurrency=1, replicates=1)
    assert sweep.main(args) == 1
    rows = _rows(out)
    exc = [r for r in rows if r["verdict"] == "exception"]
    assert exc and all("abort" in r["reason"] for r in exc)
    # Ministral's spec carries its own system prompt, sent ahead of the rung's
    sent = stub_server.requests[0]["body"]["messages"]
    assert [m["role"] for m in sent] == ["system", "system", "user"] and "[THINK]" in sent[0]["content"]
    assert "chat_template_kwargs" not in stub_server.requests[0]["body"]
    assert all(r["provider_system_prompt"] for r in rows)
    # aborted cells are not done: a rerun sends only them again and, once they stop, exits 0
    n_before = len(stub_server.requests)
    assert sweep.main(args) == 0
    assert len(stub_server.requests) == n_before + len(exc)


def test_bedrock_converse_separates_reasoning_and_maps_stop_reasons():
    bedrock = _load("bedrock_sweep")
    effort = {"reasoning_effort": "high"}
    args = {"max_tokens": 2048, "temperature": 0.7, "extra_fields": effort}
    deltas = [{"reasoningContent": {"text": "thinking "}}, {"reasoningContent": {"text": "more"}},
              {"text": "derive a(c) from b(c)\n"}, {"text": "derive g(c) from a(c)"}]
    events = [{"contentBlockDelta": {"delta": delta}} for delta in deltas]
    events.append({"messageStop": {"stopReason": "max_tokens"}})
    events.append({"metadata": {"usage": {"inputTokens": 5, "outputTokens": 100, "totalTokens": 105}}})
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "us-east-2").complete("prompt", "m", 0, system="sys", extra_args=args)
    assert result.reasoning == "thinking more"
    assert result.content == "derive a(c) from b(c)\nderive g(c) from a(c)"
    assert result.finish_reason == "length"
    assert result.completion_tokens == 100 and result.prompt_tokens == 5
    request = fake.sent("converse_stream")[0]
    assert request["additionalModelRequestFields"] == effort
    assert request["inferenceConfig"] == {"maxTokens": 2048, "temperature": 0.7}
    assert request["system"] == [{"text": "sys"}]
    assert request["messages"][0]["content"] == [{"text": "prompt"}]
    events = [{"contentBlockDelta": {"delta": {"text": "x"}}}, {"messageStop": {"stopReason": "end_turn"}}]
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "r").complete(
        "p", "m", 0, system="s", extra_args=args | {"extra_fields": None})
    assert result.finish_reason == "stop" and result.reasoning is None
    assert "additionalModelRequestFields" not in fake.sent("converse_stream")[0]


def test_bedrock_sweep_rows_keep_their_fields(tmp_path, monkeypatch):
    bedrock = _load("bedrock_sweep")
    rung, out = tmp_path / "rung", tmp_path / "rows.jsonl"
    _render(rung, seeds="0,1", arms=["lem"])
    (rung / "s0001" / "lem" / "meta.json").write_text("{torn")
    proof = "\n".join(json.loads((rung / "s0000" / "lem" / "meta.json").read_text())["designed_proof"])
    events = [{"contentBlockDelta": {"delta": {"text": proof}}}, {"messageStop": {"stopReason": "end_turn"}}]
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    monkeypatch.setattr(bedrock, "connect", lambda region, _st: bedrock.BedrockClient(fake, region))
    keys = {"model": "id", "spec_key": "k", "rung_dir": rung, "arms": ["lem"], "out": out, "replicates": 1,
            "context_length": 4000, "extra_fields": {"a": 1}, "concurrency": 1}
    assert bedrock.main(_argv(tmp_path, **keys)) == 1  # seed 1 does not load
    ok, bad = _rows(out)
    head = ["model", "spec_key", "rung", "arm", "seed", "rep", "provider", "sampling", "ts"]
    assert list(ok) == head + [
        "n_prompt_tokens_rendered", "prompt_tokens", "completion_tokens", "finish_reason", "reasoning_chars",
        "elapsed_s", "content", "reasoning", "answer", "verdict", "steps", "route", "reason", "ignored_lines",
        "scoring"]
    assert list(bad) == head + ["verdict", "reason", "elapsed_s"] and bad["verdict"] == "exception"
    assert ok["verdict"] == "success" and ok["provider"] == "bedrock:us-east-2"
    assert ok["sampling"] == {"max_tokens": 32768, "temperature": 0.7, "extra_fields": {"a": 1}, "context_length": 4000}
    sent = fake.sent("converse_stream")
    cap = 4000 - int(1.5 * ok["n_prompt_tokens_rendered"]) - 1024  # cut to fit the context
    assert [request["inferenceConfig"]["maxTokens"] for request in sent] == [cap]
    assert load_run(*_argv(tmp_path, **keys | {"extra_fields": None}), bedrock.BedrockRun).extra_fields is None


def test_calibrate_passes_on_the_sweep_keys_and_records_the_levels(tmp_path, monkeypatch):
    calibrate = _load("calibrate_m")
    commands = []

    def fake_run(cmd, check):
        commands.append(cmd)
        rows = [horn_row(seed, "lem", model="M", verdict="success" if seed < 7 else "invalid_step") for seed in range(10)]
        write_rows(tmp_path / "K_m12.jsonl", [*rows, horn_row(0, "lem", model="other")])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(calibrate.subprocess, "run", fake_run)
    keys = {"calib_root": "rungs", "out_dir": tmp_path, "model": "M", "spec_key": "K", "timeout": 9}
    assert calibrate.main(_argv(tmp_path, **keys)) == 0
    ((_, script, *argv),) = commands
    run = load_run(*argv, _load("bedrock_sweep").BedrockRun)
    assert script.endswith("bedrock_sweep.py") and (run.rung_dir, run.spec_key) == ("rungs/calib_m12", "K")
    assert (run.timeout, run.max_tokens, run.replicates, run.arms) == (9, 131072, 1, ["lem"])
    assert (run.concurrency, run.max_retries, run.seeds) == (10, 6, list(range(200, 210)))
    result = json.loads((tmp_path / "K_calibration.json").read_text())
    assert result["chosen_m"] == 12 and result["levels"] == {"12": {"pass": 0.7, "n": 10, "length": 0}}
    openai = {"backend": "openai", "endpoint": "http://h/v1", "thinking": "off", "stream": False}
    script, run = calibrate.sweep_run(load_run(*_argv(tmp_path, **keys | openai), calibrate.CalibrationRun), 6)
    assert script == "sweep.py" and (run.endpoint, run.thinking, run.stream) == ("http://h/v1", "off", False)
    # a key the sweep would refuse stops the search before any level runs, though the level has rows
    for bad, message in [({"order": "sideways"}, "rejected its keys: order: "), ({"thinking": "on"}, "thinking: Extra"),
                         ({"backend": "openai"}, "endpoint: Field required"), ({"no_such_option": 1}, "no_such_option: "),
                         ({"start": 5}, "start 5 is not on the ladder")]:
        with pytest.raises(SystemExit, match=message):
            calibrate.main(_argv(tmp_path, **keys | bad))
    assert len(commands) == 1


def test_calibrate_next_level_walk():
    next_level = _load("calibrate_m").next_level
    ladder = [3, 6, 12, 24, 48]
    assert next_level(ladder, {12: 0.95}, 12, 0.6, 0.8) == 24
    assert next_level(ladder, {12: 0.95, 24: 0.4}, 24, 0.6, 0.8) is None  # bracketed by 12
    assert next_level(ladder, {12: 0.7}, 12, 0.6, 0.8) is None  # inside the band
    assert next_level(ladder, {12: 0.3}, 12, 0.6, 0.8) == 6
    assert next_level(ladder, {3: 0.2}, 3, 0.6, 0.8) is None  # end of ladder
    assert next_level(ladder, {48: 0.9}, 48, 0.6, 0.8) is None
    # fan_out runs neighbours first: one on the same side of the band is passed over, not a bracket
    assert next_level(ladder, {6: 0.95, 12: 0.9, 24: 0.9}, 12, 0.6, 0.8) == 48
    assert next_level(ladder, {12: 0.4, 6: 0.5, 24: 0.2}, 12, 0.6, 0.8) == 3
    assert next_level(ladder, {12: 0.9, 24: 0.7}, 12, 0.6, 0.8) is None  # 24 is in the band


def test_reverse_order_and_skip_from(sweep, tmp_path):
    cells = sweep.cells_in(write_rung(tmp_path) / "m20", ["lem", "pad"], None, 2)
    cells.reverse()
    assert cells[0].key == ("m20", "pad", 101, 1)
    assert cells[-1].key == ("m20", "lem", 100, 0)
    other = tmp_path / "other.jsonl"
    first = horn_row(101, "pad", 1, model="mm")
    write_rows(other, [first])
    skip = sweep.SkipSet([str(other)], min_interval_s=0)
    assert ("mm", "m20", "pad", 101, 1) in skip
    assert ("mm", "m20", "lem", 100, 0) not in skip
    # the file is re-read once its mtime changes
    write_rows(other, [first, horn_row(100, "lem", model="mm")])
    os.utime(other, (0, 0))
    assert ("mm", "m20", "lem", 100, 0) in skip
    assert ("mm", "calib_m20", "lem", 100, 0) in skip  # the skip key ignores the rung name
    assert len(skip) == 2
