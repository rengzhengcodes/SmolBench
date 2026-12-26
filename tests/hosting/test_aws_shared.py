"""Test the AWS primitives shared by the Bedrock client and the EC2 provider.

The tests are offline.
"""

import inspect
import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from smolbench.hosting import aws as _aws
from smolbench.serving import bedrock as aws, ec2
from smolbench.storage import s3
from tests.fakes import FakeAws, client_error, raiser

ROLE, BUCKET = "smolbench-role", "smolbench-model-cache-000000000000"
MANAGED = "arn:aws:iam::aws:policy/"


def _create_role(service):
    # A pinned literal: the policy's key order is part of the contract.
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": service},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    return (
        "create_role",
        {"RoleName": ROLE, "AssumeRolePolicyDocument": json.dumps(trust)},
    )


def _fake_iam(monkeypatch, raises):
    fake = FakeAws(replies=raises, default=lambda op, **kw: {})
    monkeypatch.setattr(s3, "fresh_client", lambda service, region=None: fake)
    sleeps = []
    monkeypatch.setattr(_aws.time, "sleep", sleeps.append)
    return fake, sleeps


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
_PROFILE_CALLS = [
    _create_role("ec2.amazonaws.com"),
    (
        "put_role_policy",
        {
            "RoleName": ROLE,
            "PolicyName": "smolbench-s3-model-cache",
            "PolicyDocument": json.dumps(_CACHE_POLICY),
        },
    ),
    (
        "attach_role_policy",
        {
            "RoleName": ROLE,
            "PolicyArn": MANAGED + "AmazonSSMManagedInstanceCore",
        },
    ),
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


_TIMED_OUT = RuntimeError("timed out")


@pytest.mark.parametrize(
    "checks,clock,sleeps,expected",
    [
        (["v"], [0.0], [], "v"),  # an immediate success never sleeps
        (
            [ValueError("boom")],
            [0.0],
            [],
            ValueError,
        ),  # the check's own error propagates
        (
            [None, "done"],
            [0.0, 10.0],
            [1.0],
            "done",
        ),  # exactly on the deadline is not past it
        (
            [None],
            [0.0, 10.1],
            [],
            _TIMED_OUT,
        ),  # past it: the caller's exception, and no more sleep
    ],
)
def test_poll_until(monkeypatch, checks, clock, sleeps, expected):
    script, times, slept = iter(checks), iter(clock), []
    monkeypatch.setattr(
        _aws,
        "time",
        SimpleNamespace(time=lambda: next(times), sleep=slept.append),
    )

    def check():
        value = next(script)
        return raiser(value)() if isinstance(value, Exception) else value

    def poll():
        return _aws.poll_until(
            check, timeout_s=10.0, interval_s=1.0, on_timeout=lambda: _TIMED_OUT
        )

    if isinstance(expected, str):
        assert poll() == expected
    else:
        with pytest.raises((RuntimeError, ValueError)) as excinfo:
            poll()
        assert excinfo.value is expected or excinfo.type is expected
    assert slept == sleeps


def test_ec2_list_models_ignores_the_model_argument(stub_server, monkeypatch):
    monkeypatch.setenv("EC2_INFERENCE_BASE_URL", stub_server.base_url)
    monkeypatch.setenv("EC2_VLLM_API_KEY", "stub-key")
    listed = [
        ec2.list_models(),
        ec2.list_models("ignored"),
        ec2.list_models(model="ignored"),
    ]
    assert listed == [["stub-model"]] * 3
    assert (
        inspect.signature(aws.list_models).parameters["model"].default == ""
    )  # parity with aws


def test_aws_request_shape_and_token_precedence(stub_server, monkeypatch):
    """An AWS request carries the bearer token and the seed.

    A minted key beats the long-lived one.
    """
    monkeypatch.setenv("AWS_INFERENCE_BASE_URL", stub_server.base_url)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stub-key")
    for minted, token in ((None, "stub-key"), ("minted", "minted")):
        if minted is None:
            monkeypatch.delenv("AWS_INFERENCE_API_KEY", raising=False)
        else:
            monkeypatch.setenv("AWS_INFERENCE_API_KEY", minted)
        aws.complete("p", "qwen.qwen3-32b", seed=1)
        request = stub_server.requests[-1]
        assert (
            request["path"],
            request["body"]["seed"],
            request["headers"]["Authorization"],
        ) == ("/v1/chat/completions", 1, f"Bearer {token}")


def test_aws_sends_the_override_id_in_the_body_and_the_callers_id_without_one(
    stub_server, monkeypatch
):
    monkeypatch.setenv("AWS_INFERENCE_BASE_URL", stub_server.base_url + "/")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "stub-key")
    monkeypatch.delenv("AWS_INFERENCE_BODY_MODEL", raising=False)
    aws.complete("p", "qwen.qwen3-32b", seed=1)
    monkeypatch.setenv("AWS_INFERENCE_BODY_MODEL", "served-id")
    aws.complete("p", "qwen.qwen3-32b", seed=1)
    assert [r["body"]["model"] for r in stub_server.requests] == [
        "qwen.qwen3-32b",
        "served-id",
    ]
    assert aws.list_models() == ["stub-model"]
