"""The AWS primitives shared by the Bedrock and EC2 providers, offline."""

from contextlib import nullcontext
from unittest.mock import Mock, call

import boto3
import pytest
import tenacity

from smolbench.hosting import aws as _aws
from smolbench.serving import bedrock as aws
from tests.fakes import set_fake_key


def test_only_the_supervisors_client_has_short_time_limits(
    monkeypatch,
):
    set_fake_key(monkeypatch)
    assert _limits(_aws.quick_ec2_client("us-east-2")) == (4, 6, 2)
    default = boto3.session.Session().client("ec2", region_name="us-east-2")
    assert _limits(_aws.ec2_client("us-east-2")) == _limits(default)


def _limits(client):
    config = client.meta.config
    attempts = (config.retries or {}).get("total_max_attempts")
    return config.connect_timeout, config.read_timeout, attempts


@pytest.mark.parametrize(
    "checks,clock,sleeps,expected",
    [
        # An immediate success never sleeps.
        (["v"], [0.0], [], "v"),
        # The check's own error propagates.
        ([ValueError("boom")], [0.0], [], ValueError),
        # Exactly on the deadline is not past it.
        ([None, "done"], [0.0, 10.0], [1.0], "done"),
        # Past it: tenacity's exception, and no more sleep.
        ([None], [0.0, 10.1], [], tenacity.RetryError),
    ],
)
def test_poller(monkeypatch, checks, clock, sleeps, expected):
    fake = Mock(spec=["time", "sleep"])
    fake.time.side_effect = clock
    monkeypatch.setattr(_aws, "time", fake)
    raises = not isinstance(expected, str)
    with pytest.raises(expected) if raises else nullcontext():
        poll = _aws.poller(timeout_s=10.0, interval_s=1.0)
        assert poll(Mock(side_effect=checks)) == expected
    assert fake.sleep.call_args_list == [call(s) for s in sleeps]


@pytest.mark.parametrize(
    "slash,env,token,model",
    [
        # A minted key beats the long-lived one.
        ("", {"API_KEY": "minted"}, "minted", "qwen.qwen3-32b"),
        ("/", {"BODY_MODEL": "served-id"}, "stub-key", "served-id"),
    ],
    ids=["minted-key", "trailing-slash-body-model"],
)
def test_an_aws_request_carries_the_seed_and_obeys_its_overrides(
    stub_server, monkeypatch, slash, env, token, model
):
    """An override set between two requests takes effect on the second."""
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stub-key")
    monkeypatch.setenv("AWS_INFERENCE_BASE_URL", stub_server.base_url + slash)
    for name in ("API_KEY", "BODY_MODEL"):
        monkeypatch.delenv(f"AWS_INFERENCE_{name}", raising=False)
    plain = {}, "stub-key", "qwen.qwen3-32b"
    for given, bearer, sent_model in (plain, (env, token, model)):
        for name, value in given.items():
            monkeypatch.setenv(f"AWS_INFERENCE_{name}", value)
        aws.complete("p", "qwen.qwen3-32b", seed=1)
        request = stub_server.requests[-1]
        assert request["path"] == "/v1/chat/completions"
        assert request["headers"]["Authorization"] == f"Bearer {bearer}"
        body = request["body"]
        assert (body["seed"], body["model"]) == (1, sent_model)
    assert len(stub_server.requests) == 2
    assert aws.list_models() == ["stub-model"]
