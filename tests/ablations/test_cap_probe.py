"""Offline tests for ``notebooks/ablations/cap_probe.py``.

They use the mantle stub and a fake Converse client.
"""

import json
import os
import re
import sys

import pytest

from test_bedrock_trio import (
    DSV31,
    HIGH,
    _lines,
    _proof_response,
    bt,
)

from tests._paths import load_by_path
from tests.fakes import FakeAws, _argv


@pytest.fixture(name="probe")
def fixture_probe(mantle, tmp_path, monkeypatch):
    """The script on the suite's ``bedrock_trio``.

    It writes under ``tmp_path``.
    """
    del mantle  # Unused: requested to point every mantle URL at the stub.
    monkeypatch.setitem(sys.modules, "bedrock_trio", bt)
    monkeypatch.setattr(bt, "horn_m", lambda _key: 2)
    monkeypatch.setattr(
        bt,
        "mint_token",
        lambda region: monkeypatch.setenv(
            "AWS_BEARER_TOKEN_BEDROCK",
            os.environ.get("AWS_BEARER_TOKEN_BEDROCK") or f"for {region}",
        ),
    )
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stale")
    module = load_by_path(
        "notebooks/ablations/cap_probe.py", "cap_probe_under_test"
    )
    monkeypatch.setattr(module, "PROBE_DIR", tmp_path / "cap_probe")
    monkeypatch.setattr(module, "PROBE_RUNGS", tmp_path / "rungs")
    return module


@pytest.fixture(name="argv")
def fixture_argv(tmp_path):
    """The command line of a run file whose one entry is a probe."""

    def write(transport, region, arm="tjunk", **extra):
        return _argv(
            tmp_path,
            transport=transport,
            region=region,
            model=DSV31.key,
            arm=arm,
            max_tokens=9000,
            seeds="100",
            **extra,
        )

    return write


def test_mantle_probe_reports_completion_over_card_cap_pushes_it_and_resumes(
    probe, argv, mantle, fake_s3, tmp_path, capsys
):
    assert (
        probe.main(argv("mantle", "us-east-1", render_only=True)) == 0
        and mantle.requests == []
    )
    # The digest check reads the four paper arms, so they are rendered beside
    # the probe's.
    arms = {
        p.name
        for p in (tmp_path / "rungs" / "m2" / "s0100").iterdir()
        if p.is_dir()
    }
    assert (
        arms == {"tjunk", *bt.HORN_PAPER_ARMS}
        and not (tmp_path / "cap_probe").exists()
    )

    _proof_response(mantle, tmp_path, reasoning="plan")
    mantle.default_response["usage"] = {
        "prompt_tokens": 5,
        "completion_tokens": 8193,
        "total_tokens": 8198,
    }
    assert probe.main(argv("mantle", "us-east-1", push=True)) == 0
    (request,) = mantle.requests
    body = request["body"]
    assert body["model"] == bt.TRIO[DSV31.key].bedrock_id
    assert body["max_tokens"] == 9000 and body["reasoning_effort"] == "high"
    assert (
        request["headers"]["Authorization"] == "Bearer for us-east-1"
    ), "a token of the probe's own region"
    label = f"mantle--us-east-1--{DSV31.key}--tjunk--cap9000"
    out = tmp_path / "cap_probe" / f"{label}.jsonl"
    (key,) = fake_s3.objects
    assert re.fullmatch(
        rf"bedrock-trio/probes/cap-probe--{re.escape(label)}--"
        r"\d{8}T\d{6}\.\d{6}Z\.jsonl",
        key,
    )
    assert fake_s3.objects[key] == out.read_bytes()
    assert (
        "completion_tokens=8193 over_card_cap(8192)=True"
        in capsys.readouterr().out
    )
    assert probe.main(argv("mantle", "us-east-1")) == 0
    assert (
        len(mantle.requests) == 1 == len(_lines(out))
    ), "a rerun skips the cell already there"


@pytest.fixture(name="converse")
def fixture_converse(monkeypatch):
    """A fake Converse client; ``converse.text`` is the reply it streams."""
    usage = {"inputTokens": 5, "outputTokens": 100, "totalTokens": 105}

    def stream(**_kw):
        delta = {"text": runtime.text}
        return {
            "stream": [
                {"contentBlockDelta": {"delta": delta}},
                {"messageStop": {"stopReason": "end_turn"}},
                {"metadata": {"usage": usage}},
            ]
        }

    runtime = FakeAws(replies={"converse_stream": stream})
    monkeypatch.setattr(
        "boto3.client",
        lambda service, region_name, config: runtime.fresh(
            service, region_name
        ),
    )
    monkeypatch.setattr("dotenv.load_dotenv", lambda *_a: False)
    return runtime


def test_the_converse_probe_sends_the_published_id_cap_and_reasoning_field(
    probe, argv, converse, tmp_path, capsys
):
    converse.text = "no proof"
    assert probe.main(argv("converse", "us-east-2", arm="pad")) == 0
    assert converse.sent("fresh_client") == [
        {"service": "bedrock-runtime", "region": "us-east-2"}
    ]
    (call,) = converse.sent("converse_stream")
    assert (
        call["modelId"] == "deepseek.v3-v1:0"
        and call["inferenceConfig"]["maxTokens"] == 9000
    )
    assert call["additionalModelRequestFields"] == HIGH
    (line,) = _lines(
        tmp_path
        / "cap_probe"
        / f"converse--us-east-2--{DSV31.key}--pad--cap9000.jsonl"
    )
    assert json.loads(line)["completion_tokens"] == 100
    assert (
        "completion_tokens=100 over_card_cap(8192)=False"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_the_converse_probe_reads_a_reply_with_a_unicode_line_separator(
    probe, argv, converse, tmp_path, capsys, sep
):
    converse.text = f"no{sep}proof"
    for _ in range(2):  # the second run finds the cell done
        assert probe.main(argv("converse", "us-east-2", arm="pad")) == 0
        assert (
            "completion_tokens=100 over_card_cap(8192)=False"
            in capsys.readouterr().out
        )
    assert len(converse.sent("converse_stream")) == 1
    out = (
        tmp_path
        / "cap_probe"
        / f"converse--us-east-2--{DSV31.key}--pad--cap9000.jsonl"
    )
    assert sep in out.read_text(
        encoding="utf-8"
    ), "the sweep writes the reply as it came"
