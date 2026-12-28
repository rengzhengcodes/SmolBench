"""Offline tests of ``cap_probe.py`` on the stub and a fake Converse client."""

import json
import re

import pytest

from test_bedrock_trio import (
    DSV31,
    HIGH,
    _lines,
    _load_driver,
    _proof_response,
    bt,
)

from tests.fakes import FakeAws, _argv, raiser


@pytest.fixture(name="probe")
def fixture_probe(mantle, tmp_path, monkeypatch):
    """The script on the suite's ``bedrock_trio``, writing to ``tmp_path``."""
    del mantle  # Unused: requested to point every mantle URL at the stub.
    module, _ = _load_driver(monkeypatch, "cap_probe")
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
            **{"s3_uri": f"{bt.RESULTS_S3}/probes"} | extra,
        )

    return write


def _stored(fake_s3, label):
    """The one object of the bucket, which must be a rows part of ``label``."""
    (key,) = fake_s3.objects
    folder = f"bedrock-trio/probes/cap-probe--{label}/deduction/horn"
    prefix = re.escape(f"{folder}/{DSV31.key}/rows--")
    assert re.fullmatch(prefix + r"\d{8}T\d{6}\.\d{6}Z\.jsonl", key)
    return fake_s3.objects[key]


def test_mantle_probe_reports_completion_over_card_cap_stores_it_and_resumes(
    probe, argv, mantle, fake_s3, tmp_path, capsys
):
    assert probe.main(argv("mantle", "us-east-1", render_only=True)) == 0
    assert mantle.requests == []
    # The digest check reads the four paper arms, so they are rendered beside
    # the probe's.
    rendered = (tmp_path / "rungs/m2/s0100").iterdir()
    arms = {path.name for path in rendered if path.is_dir()}
    assert arms == {"tjunk", *bt.HORN_PAPER_ARMS}
    assert not (tmp_path / "cap_probe").exists() and not fake_s3.objects

    _proof_response(mantle, tmp_path, reasoning="plan")
    mantle.default_response["usage"] = {
        "prompt_tokens": 5,
        "completion_tokens": 8193,
        "total_tokens": 8198,
    }
    assert probe.main(argv("mantle", "us-east-1")) == 0
    (request,) = mantle.requests
    body = request["body"]
    assert body["model"] == bt.TRIO[DSV31.key].bedrock_id
    assert body["max_tokens"] == 9000 and body["reasoning_effort"] == "high"
    # A token of the probe's own region.
    assert request["headers"]["Authorization"] == "Bearer for us-east-1"
    label = f"mantle--us-east-1--{DSV31.key}--tjunk--cap9000"
    out = tmp_path / "cap_probe" / f"{label}.jsonl"
    assert _stored(fake_s3, label) == out.read_bytes()
    printed = capsys.readouterr().out
    assert "completion_tokens=8193 over_card_cap(8192)=True" in printed
    assert probe.main(argv("mantle", "us-east-1")) == 0
    # A rerun skips the cell already there.
    assert len(mantle.requests) == 1 == len(_lines(out))
    # So does one on a machine without the file.
    out.unlink()
    assert probe.main(argv("mantle", "us-east-1")) == 0
    assert len(mantle.requests) == 1 == len(_lines(out))


@pytest.mark.parametrize("transport", ["mantle", "converse"])
def test_a_probe_without_its_bucket_sends_nothing(
    probe, argv, mantle, converse, monkeypatch, transport
):
    monkeypatch.setattr(bt, "check_bucket", raiser(RuntimeError("no bucket")))
    with pytest.raises(RuntimeError, match="no bucket"):
        probe.main(argv(transport, "us-east-1"))
    assert not mantle.requests and not converse.calls
    # Nor does a run file that names none, or still has the old switch.
    for keys, problem in (
        ({"s3_uri": None}, "s3_uri"),
        ({"push": True}, "push"),
    ):
        with pytest.raises(SystemExit, match=rf"runs\.one\.{problem}: "):
            probe.main(argv(transport, "us-east-1", **keys))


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


# ``str.splitlines`` would cut the last three replies in two.
@pytest.mark.parametrize(
    "text", ["no proof", "no\u2028proof", "no\u2029proof", "no\x85proof"]
)
def test_the_converse_probe_sends_the_published_id_cap_and_reasoning_field(
    probe, argv, converse, fake_s3, tmp_path, capsys, text
):
    converse.text = text
    client = {"service": "bedrock-runtime", "region": "us-east-2"}
    for runs in (1, 2):  # the second run finds the cell done
        assert probe.main(argv("converse", "us-east-2", arm="pad")) == 0
        printed = capsys.readouterr().out
        assert "completion_tokens=100 over_card_cap(8192)=False" in printed
        assert converse.sent("fresh_client") == [client] * runs
    (call,) = converse.sent("converse_stream")
    assert call["modelId"] == "deepseek.v3-v1:0"
    assert call["inferenceConfig"]["maxTokens"] == 9000
    assert call["additionalModelRequestFields"] == HIGH
    label = f"converse--us-east-2--{DSV31.key}--pad--cap9000"
    written = (tmp_path / f"cap_probe/{label}.jsonl").read_text("utf-8")
    row = json.loads(written)  # the only one
    assert (row["arm"], row["completion_tokens"]) == ("pad", 100)
    assert text in written  # the sweep writes the reply as it came
    assert _stored(fake_s3, label).decode() == written
