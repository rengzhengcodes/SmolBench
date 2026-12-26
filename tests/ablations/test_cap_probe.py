"""Offline tests for ``notebooks/ablations/cap_probe.py``: the mantle stub and a fake Converse client."""

# pylint: disable=redefined-outer-name,unused-argument  # fixtures are imported and requested by name
import json
import os
import re
import sys

import pytest

# pylint: disable-next=unused-import
from test_bedrock_trio import (
    DSV31,
    HIGH,
    _lines,
    _proof_response,
    bt,
    mantle,
)  # noqa: F401
from tests._paths import load_by_path
from tests.fakes import FakeAws


@pytest.fixture(name="probe")
def fixture_probe(mantle, tmp_path, monkeypatch):
    """The script on the suite's ``bedrock_trio``, writing under ``tmp_path``."""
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
    """The command line of a run file whose one entry is a probe; JSON is YAML."""

    def write(transport, region, arm="tjunk", **extra):
        keys = {
            "transport": transport,
            "region": region,
            "model": DSV31.key,
            "arm": arm,
            "max_tokens": 9000,
            "seeds": "100",
        }
        (tmp_path / "config.yaml").write_text(
            json.dumps({"runs": {"one": keys | extra}})
        )
        return [str(tmp_path / "config.yaml"), "one"]

    return write


def test_the_mantle_probe_reports_a_completion_over_the_card_cap_pushes_it_and_resumes(
    probe, argv, mantle, fake_s3, tmp_path, capsys
):
    assert (
        probe.main(argv("mantle", "us-east-1", render_only=True)) == 0
        and mantle.requests == []
    )
    # The digest check reads the four paper arms, so they are rendered beside the probe's.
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
        rf"bedrock-trio/probes/cap-probe--{re.escape(label)}--\d{{8}}T\d{{6}}\.\d{{6}}Z\.jsonl",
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


def test_the_converse_probe_sends_the_published_id_cap_and_reasoning_field(
    probe, argv, tmp_path, monkeypatch, capsys
):
    events = [
        {"contentBlockDelta": {"delta": {"text": "no proof"}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {
            "metadata": {
                "usage": {
                    "inputTokens": 5,
                    "outputTokens": 100,
                    "totalTokens": 105,
                }
            }
        },
    ]
    runtime = FakeAws(
        replies={"converse_stream": lambda **_kw: {"stream": events}}
    )
    monkeypatch.setattr(
        "boto3.client",
        lambda service, region_name, config: runtime.fresh(
            service, region_name
        ),
    )
    monkeypatch.setattr("dotenv.load_dotenv", lambda *_a: False)
    assert probe.main(argv("converse", "us-east-2", arm="pad")) == 0
    assert runtime.sent("fresh_client") == [
        {"service": "bedrock-runtime", "region": "us-east-2"}
    ]
    (call,) = runtime.sent("converse_stream")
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
    probe, argv, tmp_path, monkeypatch, capsys, sep
):
    events = [
        {"contentBlockDelta": {"delta": {"text": f"no{sep}proof"}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {
            "metadata": {
                "usage": {
                    "inputTokens": 5,
                    "outputTokens": 100,
                    "totalTokens": 105,
                }
            }
        },
    ]
    runtime = FakeAws(
        replies={"converse_stream": lambda **_kw: {"stream": events}}
    )
    monkeypatch.setattr(
        "boto3.client",
        lambda service, region_name, config: runtime.fresh(
            service, region_name
        ),
    )
    monkeypatch.setattr("dotenv.load_dotenv", lambda *_a: False)
    for _ in range(2):  # the second run finds the cell done
        assert probe.main(argv("converse", "us-east-2", arm="pad")) == 0
        assert (
            "completion_tokens=100 over_card_cap(8192)=False"
            in capsys.readouterr().out
        )
    assert len(runtime.sent("converse_stream")) == 1
    out = (
        tmp_path
        / "cap_probe"
        / f"converse--us-east-2--{DSV31.key}--pad--cap9000.jsonl"
    )
    assert sep in out.read_text(
        encoding="utf-8"
    ), "the sweep writes the reply as it came"
