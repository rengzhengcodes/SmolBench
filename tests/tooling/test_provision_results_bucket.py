"""Offline tests for ``provision_results_bucket.py``."""

import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from scripts.results import provision_results_bucket as p
from smolbench.storage import s3
from tests._paths import SCRIPTS
from tests.fakes import client_error


@pytest.fixture(name="fake_aws")
def fixture_fake_aws(fake_s3, monkeypatch):
    """One client for every service.

    It records all calls, so absence assertions can fail.
    """
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3", raising=False)
    fake_s3.replies["create_policy"] = {"Policy": {"Arn": "arn:new-policy"}}
    fake_s3.default = lambda _op, **_kw: {}
    return fake_s3


RESULTS_BUCKET, REBUTTALS_BUCKET = (
    "smolbench-results-414266451290",
    "smolbench-rebuttals-414266451290",
)


@pytest.mark.parametrize(
    "argv,bucket,policy",
    [
        ([], RESULTS_BUCKET, "SmolbenchResultsBucketRW"),
        (
            [
                str(
                    SCRIPTS
                    / "results"
                    / "configs"
                    / "provision_results_bucket.yaml"
                ),
                "rebuttals",
            ],
            REBUTTALS_BUCKET,
            "SmolbenchRebuttalsBucketRW",
        ),
    ],
    ids=["default", "another bucket"],
)
def test_main_sends_exactly_these_calls(argv, bucket, policy, fake_aws):
    """A private, versioned bucket, and a grant on it and its objects.

    The grant covers nothing wider.
    """
    document = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": f"arn:aws:s3:::{bucket}",
            },
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                "Resource": f"arn:aws:s3:::{bucket}/*",
            },
        ],
    }
    assert p.main(argv) == 0
    assert fake_aws.calls == [
        ("fresh_client", {"service": "s3", "region": "us-west-2"}),
        ("fresh_client", {"service": "iam", "region": None}),  # IAM is global
        (
            "create_bucket",
            {
                "Bucket": bucket,
                "CreateBucketConfiguration": {
                    "LocationConstraint": "us-west-2"
                },
            },
        ),
        (
            "put_public_access_block",
            {
                "Bucket": bucket,
                "PublicAccessBlockConfiguration": {
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            },
        ),
        (
            "put_bucket_versioning",
            {
                "Bucket": bucket,
                "VersioningConfiguration": {"Status": "Enabled"},
            },
        ),
        (
            "create_policy",
            {"PolicyName": policy, "PolicyDocument": json.dumps(document)},
        ),
        (
            "attach_group_policy",
            {
                "GroupName": "smolbench-ec2-operators",
                "PolicyArn": "arn:new-policy",
            },
        ),
    ]


def test_ensure_bucket_tolerates_only_an_existing_bucket(fake_aws):
    fake_aws.replies["create_bucket"] = client_error(
        "BucketAlreadyOwnedByYou", "CreateBucket"
    )
    s3.ensure_bucket(fake_aws, "any-bucket", "us-west-2")
    # BucketAlreadyExists: another account owns the name.
    for code in ("BucketAlreadyExists", "InvalidBucketName"):
        fake_aws.replies["create_bucket"] = client_error(code, "CreateBucket")
        with pytest.raises(ClientError, match=code):
            s3.ensure_bucket(fake_aws, "any-bucket", "us-west-2")


def test_main_provisions_the_bucket_smolbench_results_s3_names(
    fake_aws, monkeypatch
):
    monkeypatch.setenv(
        "SMOLBENCH_RESULTS_S3", "s3://redirected-bucket/analysis/2026-08-16"
    )
    assert p.main([]) == 0
    assert fake_aws.sent("create_bucket")[0]["Bucket"] == "redirected-bucket"
    document = json.loads(fake_aws.sent("create_policy")[0]["PolicyDocument"])
    assert document == s3.policy_document("redirected-bucket")


def test_a_new_bucket_without_its_own_policy_name_is_refused(
    fake_aws, tmp_path
):
    # Reuse-by-name would attach the results grant and leave the new
    # bucket with none.
    config = tmp_path / "c.yaml"
    config.write_text(f"runs: {{a: {{bucket: {REBUTTALS_BUCKET}}}}}")
    with pytest.raises(SystemExit, match="needs its own policy_name"):
        p.main([str(config), "a"])
    assert fake_aws.calls == []


def test_ensure_policy_reuses_an_existing_policy_without_new_versions(fake_aws):
    existing = "arn:aws:iam::414266451290:policy/SmolbenchResultsBucketRW"
    fake_aws.replies |= {
        "create_policy": client_error("EntityAlreadyExists", "CreatePolicy"),
        "list_policies": {
            "Policies": [
                {"PolicyName": "SmolbenchResultsBucketRW", "Arn": existing}
            ]
        },
    }
    fake_aws.get_paginator = lambda op: SimpleNamespace(
        paginate=lambda **kwargs: [getattr(fake_aws, op)(**kwargs)]
    )
    assert (
        s3.ensure_policy(fake_aws, "any-bucket", "SmolbenchResultsBucketRW")
        == existing
    )
    assert not fake_aws.sent(
        "create_policy_version"
    )  # IAM caps a policy at 5 versions


def test_main_returns_nonzero_and_explains_on_access_denied(fake_aws, capsys):
    fake_aws.replies["create_bucket"] = client_error(
        "AccessDenied", "CreateBucket"
    )
    assert p.main([]) != 0
    out = capsys.readouterr().out
    assert "ACCESS DENIED" in out.upper()
    assert "admin" in out.lower()
