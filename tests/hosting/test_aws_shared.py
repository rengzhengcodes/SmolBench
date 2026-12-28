"""The AWS primitives shared by the Bedrock and EC2 providers, offline."""

import json
from contextlib import nullcontext
from unittest.mock import Mock, call

import boto3
import pytest
import tenacity
from botocore.exceptions import ClientError

from smolbench.hosting import aws as _aws
from smolbench.serving import bedrock as aws
from smolbench.storage import s3
from tests.fakes import FakeAws, client_error, set_fake_key

ROLE, BUCKET = "smolbench-role", "smolbench-model-cache-000000000000"
SSM_CORE = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"


def _fake_iam(monkeypatch, raises):
    fake = FakeAws(replies=raises, default=lambda op, **kw: {})
    monkeypatch.setattr(s3, "fresh_client", lambda service, region=None: fake)
    sleeps = []
    monkeypatch.setattr(_aws.time, "sleep", sleeps.append)
    return fake, sleeps


def test_only_the_lookup_of_a_dead_runs_box_has_short_time_limits(
    monkeypatch,
):
    set_fake_key(monkeypatch)
    assert _limits(_aws.quick_ec2_client("us-east-2")) == (5, 10, 1)
    default = boto3.session.Session().client("ec2", region_name="us-east-2")
    assert _limits(_aws.ec2_client("us-east-2")) == _limits(default)


def _limits(client):
    config = client.meta.config
    attempts = (config.retries or {}).get("total_max_attempts")
    return config.connect_timeout, config.read_timeout, attempts


_LIST = {
    "Effect": "Allow",
    "Action": ["s3:ListBucket"],
    "Resource": f"arn:aws:s3:::{BUCKET}",
}
_CACHE_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        _LIST,
        {
            **_LIST,
            "Action": ["s3:GetObject", "s3:PutObject"],
            "Resource": f"arn:aws:s3:::{BUCKET}/*",
        },
    ],
}
# A pinned literal: the policy's key order is part of the contract.
_TRUST = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "ec2.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}
_PROFILE_CALLS = [
    (
        "create_role",
        {"RoleName": ROLE, "AssumeRolePolicyDocument": json.dumps(_TRUST)},
    ),
    (
        "put_role_policy",
        {
            "RoleName": ROLE,
            "PolicyName": "smolbench-s3-model-cache",
            "PolicyDocument": json.dumps(_CACHE_POLICY),
        },
    ),
    ("attach_role_policy", {"RoleName": ROLE, "PolicyArn": SSM_CORE}),
    ("create_instance_profile", {"InstanceProfileName": ROLE}),
    (
        "add_role_to_instance_profile",
        {"InstanceProfileName": ROLE, "RoleName": ROLE},
    ),
]
_EXISTS = client_error("EntityAlreadyExists")


@pytest.mark.parametrize(
    "raises,want_sleeps,want_calls",
    [
        ({}, [12], _PROFILE_CALLS),
        (
            {
                "create_role": _EXISTS,
                "create_instance_profile": _EXISTS,
                "add_role_to_instance_profile": client_error("LimitExceeded"),
            },
            [],
            _PROFILE_CALLS,
        ),
        ({"create_role": _EXISTS}, [12], _PROFILE_CALLS),
        ({"create_role": client_error("AccessDenied")}, [], _PROFILE_CALLS[:1]),
    ],
    ids=["fresh", "all-exist", "profile-new-only", "access-denied"],
)
def test_ensure_instance_profile(monkeypatch, raises, want_sleeps, want_calls):
    fake, sleeps = _fake_iam(monkeypatch, raises)
    assert _aws.ensure_instance_profile(ROLE, BUCKET, 12) == ROLE
    assert fake.calls == want_calls
    assert sleeps == want_sleeps


def test_ensure_instance_profile_propagates_an_untolerated_error(monkeypatch):
    _fake_iam(monkeypatch, {"create_role": client_error("Throttling")})
    with pytest.raises(ClientError):
        _aws.ensure_instance_profile(ROLE, BUCKET, 12)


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
