"""Offline tests for ``provision_weights_cache.py``."""

import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from smolbench.hosting import lifecycle
from tests._paths import SCRIPTS, load_by_path
from tests.fakes import client_error

p = load_by_path(
    SCRIPTS / "setup" / "provision_weights_cache.py",
    "provision_weights_cache",
    on_path=True,
)

ACCOUNT = "414266451290"
ROLE, BUCKET = "smolbench-role", f"smolbench-model-cache-{ACCOUNT}"
SSM_CORE = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"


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
_ALL_EXIST = {
    "create_role": _EXISTS,
    "create_instance_profile": _EXISTS,
    "add_role_to_instance_profile": client_error("LimitExceeded"),
}


@pytest.fixture(name="fake_aws")
def fixture_fake_aws(fake_s3, monkeypatch):
    """One client for every service, and the settings of a launch.

    Its ``sleeps`` are the waits for IAM.
    """
    monkeypatch.setattr(lifecycle, "EC2_S3_MODEL_CACHE", f"s3://{BUCKET}/hf")
    monkeypatch.setattr(lifecycle, "EC2_S3_CACHE_REGION", "us-west-2")
    monkeypatch.setattr(lifecycle, "EC2_INSTANCE_ROLE_NAME", ROLE)
    fake_s3.replies["get_caller_identity"] = {"Account": ACCOUNT}
    fake_s3.default = lambda _op, **_kw: {}
    fake_s3.sleeps = []
    monkeypatch.setattr(
        p.aws_setup, "time", SimpleNamespace(sleep=fake_s3.sleeps.append)
    )
    return fake_s3


def _changes(fake_aws):
    """Every call but the clients' and the two looks at what exists."""
    looks = ("fresh_client", "head_bucket", "get_caller_identity")
    return [entry for entry in fake_aws.calls if entry[0] not in looks]


@pytest.mark.parametrize(
    "head,region,where",
    [
        (None, "us-west-2", None),
        # A denied look at a bucket that carries the account id.
        (client_error("403", "HeadBucket"), "us-west-2", None),
        (
            client_error("404", "HeadBucket"),
            "us-west-2",
            {"CreateBucketConfiguration": {"LocationConstraint": "us-west-2"}},
        ),
        # us-east-1 rejects an explicit LocationConstraint.
        (client_error("404", "HeadBucket"), "us-east-1", {}),
    ],
    ids=["exists", "scoped-look", "missing", "missing-us-east-1"],
)
def test_main_sets_up_the_bucket_and_role_that_a_launch_would_check(
    fake_aws, monkeypatch, head, region, where
):
    """The bucket is created only if absent; the role always gets its grant."""
    monkeypatch.setattr(lifecycle, "EC2_S3_CACHE_REGION", region)
    fake_aws.replies["head_bucket"] = head
    assert p.main([]) == 0
    assert fake_aws.sent("head_bucket") == [{"Bucket": BUCKET}]
    assert fake_aws.sent("fresh_client")[0] == {
        "service": "s3",
        "region": region,
    }
    created = (
        []
        if where is None
        else [("create_bucket", {"Bucket": BUCKET, **where})]
    )
    assert _changes(fake_aws) == created + _PROFILE_CALLS


def test_a_bucket_of_another_account_stops_the_set_up(fake_aws):
    fake_aws.replies.update(
        head_bucket=client_error("403", "HeadBucket"),
        get_caller_identity={"Account": "999999999999"},
    )
    with pytest.raises(RuntimeError, match="is not accessible"):
        p.main([])
    assert _changes(fake_aws) == []


@pytest.mark.parametrize(
    "raises,want_sleeps",
    [
        ({}, [12]),
        (_ALL_EXIST, []),
        ({"create_role": _EXISTS}, [12]),
    ],
    ids=["fresh", "all-exist", "profile-new-only"],
)
def test_ensure_instance_profile(fake_aws, raises, want_sleeps):
    """An existing role is granted the bucket again, and only new ones wait."""
    fake_aws.replies.update(raises)
    p.aws_setup.ensure_instance_profile(ROLE, BUCKET)
    assert _changes(fake_aws) == _PROFILE_CALLS
    assert fake_aws.sleeps == want_sleeps


def test_ensure_instance_profile_propagates_an_untolerated_error(fake_aws):
    fake_aws.replies["create_role"] = client_error("Throttling")
    with pytest.raises(ClientError, match="Throttling"):
        p.main([])


@pytest.mark.parametrize(
    "operation,name",
    [("create_bucket", "CreateBucket"), ("create_role", "CreateRole")],
)
def test_a_denied_call_ends_the_set_up_with_an_explanation(
    fake_aws, capsys, operation, name
):
    """Set-up never assumes, as a launch does, that the role exists."""
    fake_aws.replies.update(
        {
            "head_bucket": client_error("404", "HeadBucket"),
            operation: client_error("AccessDenied", name),
        }
    )
    assert p.main([]) == 1
    assert _changes(fake_aws)[-1][0] == operation
    out = capsys.readouterr().out
    assert f"ACCESS DENIED on {name}" in out and "ADMIN" in out


@pytest.mark.parametrize(
    "uri,error",
    [
        ("", SystemExit),
        ("smolbench-model-cache/hf", ValueError),
    ],
    ids=["unset", "not-s3"],
)
def test_a_bad_cache_setting_is_named_before_any_call(
    fake_aws, monkeypatch, uri, error
):
    monkeypatch.setattr(lifecycle, "EC2_S3_MODEL_CACHE", uri)
    with pytest.raises(error, match="EC2_S3_MODEL_CACHE"):
        p.main([])
    assert fake_aws.calls == []


def test_a_run_file_cannot_name_another_bucket(fake_aws, tmp_path):
    """The settings of a launch are the only source of the bucket."""
    config = tmp_path / "c.yaml"
    config.write_text("runs: {a: {bucket: elsewhere}}")
    with pytest.raises(SystemExit, match=r"runs\.a\.bucket"):
        p.main([str(config), "a"])
    assert fake_aws.calls == []
