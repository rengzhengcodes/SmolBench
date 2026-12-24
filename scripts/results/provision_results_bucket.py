"""Provision the S3-backed replicate results bucket with ADMIN credentials.

Creates the configured bucket, blocks public access, enables versioning so deletes are
recoverable, and attaches the operator policy. Every step is idempotent and nothing runs
at import time. Denied calls exit 1 because operator keys are EC2-only. The bucket
starts empty; write to it through ``S3ResultsStore``.

A run file with ``bucket`` and ``policy_name`` provisions another private bucket of the same
shape. The policy is reused by name, so a new bucket needs its own policy name.

Examples:
    .venv/bin/python scripts/results/provision_results_bucket.py

    .venv/bin/python scripts/results/provision_results_bucket.py \\
        scripts/results/configs/provision_results_bucket.yaml rebuttals
"""

from __future__ import annotations

import json
import sys
from typing import Any

from pydantic import Field, model_validator

from smolbench.core.results_store import resolve_results_location
from smolbench.core.run_config import RunModel, run_from_argv

REGION = "us-west-2"
POLICY_NAME = "SmolbenchResultsBucketRW"
GROUP_NAME = "smolbench-ec2-operators"

#: Access-denied `ClientError` codes.
_ACCESS_DENIED_CODES = frozenset(
    {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}
)


def policy_document(bucket: str) -> dict:
    """Build the IAM policy document granting read/write access on ``bucket``.

    ``ListBucket`` requires the bucket ARN, while object actions require ``/*``. Key
    order is pinned because reviewers diff the rendered ``json.dumps`` against this
    shape.

    Returns:
        Read/write IAM policy document.
    """
    return {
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


def ensure_bucket(s3: Any, bucket: str, region: str = REGION) -> None:
    """Create ``bucket`` in ``region``, ignoring already-provisioned errors.

    Supplies ``LocationConstraint`` because ``create_bucket`` otherwise targets
    ``us-east-1``.
    """
    from botocore.exceptions import ClientError

    from smolbench.core._aws import error_code

    try:
        s3.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": region},
        )
    except ClientError as err:
        if error_code(err) not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise


def ensure_policy(iam: Any, bucket: str, name: str = POLICY_NAME) -> str:
    """Create or reuse the managed policy granting read/write access on ``bucket``.

    Reuses an existing policy rather than updating it to preserve IAM's five-version
    policy budget.

    Returns:
        Created or existing policy ARN.

    Raises:
        RuntimeError: If IAM reports ``EntityAlreadyExists`` but the policy is absent
            from ``list_policies(Scope='Local')``.
    """
    from botocore.exceptions import ClientError

    from smolbench.core._aws import error_code

    try:
        response = iam.create_policy(
            PolicyName=name,
            PolicyDocument=json.dumps(policy_document(bucket)),
        )
        return response["Policy"]["Arn"]
    except ClientError as err:
        if error_code(err) != "EntityAlreadyExists":
            raise

    for page in iam.get_paginator("list_policies").paginate(Scope="Local"):
        for policy in page.get("Policies", []):
            if policy["PolicyName"] == name:
                return policy["Arn"]

    raise RuntimeError(
        f"IAM reported EntityAlreadyExists for policy {name!r}, but it is not "
        f"present in list_policies(Scope='Local')"
    )


class BucketRun(RunModel):
    """The bucket and policy to provision; the defaults are the replicate results bucket."""

    #: Resolved at call time so provisioning matches the store destination.
    bucket: str = Field(default_factory=lambda: resolve_results_location()[0])
    #: Managed read/write policy to create or reuse; required with another ``bucket``.
    policy_name: str = POLICY_NAME

    @model_validator(mode="after")
    def _another_bucket_has_its_own_policy(self) -> BucketRun:
        # ensure_policy reuses by name, so the new bucket would get no grant.
        if self.policy_name == POLICY_NAME and self.bucket != (results_bucket := resolve_results_location()[0]):
            raise ValueError(
                f"bucket {self.bucket} needs its own policy_name: {POLICY_NAME} "
                f"grants access to {results_bucket} and would be reused unchanged"
            )
        return self


def main(argv: list[str] | None = None) -> int:
    """Provision the bucket and return 1 when an AWS call is denied, else 0."""
    run = run_from_argv(BucketRun, argv)
    bucket, policy_name = run.bucket, run.policy_name

    # Delay AWS import so offline tests can patch fresh_client.
    from botocore.exceptions import ClientError

    from smolbench.core._aws import error_code, fresh_client

    print(f"Provisioning {bucket!r} in {REGION} (policy {policy_name!r})...")
    s3 = fresh_client("s3", REGION)
    iam = fresh_client("iam")

    # (progress label, AWS operation for denial output, call on the previous step's result).
    # The two ``ensure_*`` calls tolerate "already exists"; the rest are idempotent as they are.
    steps = (
        (
            "ensure bucket",
            "s3:CreateBucket",
            lambda _: ensure_bucket(s3, bucket, REGION),
        ),
        (
            "block public access",
            "s3:PutPublicAccessBlock",
            lambda _: s3.put_public_access_block(
                Bucket=bucket,
                PublicAccessBlockConfiguration={
                    "BlockPublicAcls": True,
                    "IgnorePublicAcls": True,
                    "BlockPublicPolicy": True,
                    "RestrictPublicBuckets": True,
                },
            ),
        ),
        (
            "enable versioning",  # makes overwrites and deletes recoverable
            "s3:PutBucketVersioning",
            lambda _: s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
            ),
        ),
        (
            "ensure IAM policy",
            "iam:CreatePolicy",
            lambda _: ensure_policy(iam, bucket, policy_name),
        ),
        (
            "attach policy to group",
            "iam:AttachGroupPolicy",
            lambda policy_arn: iam.attach_group_policy(
                GroupName=GROUP_NAME, PolicyArn=policy_arn
            ),
        ),
    )
    result: Any = None
    for label, operation, call in steps:
        print(f"-> {label}")
        try:
            result = call(result)
        except ClientError as err:
            if error_code(err) not in _ACCESS_DENIED_CODES:
                raise
            print(
                f"ACCESS DENIED on {operation}.\n"
                "The credentials in use are expired, or deliberately scoped-out: "
                f"the {GROUP_NAME!r} operator key used for day-to-day eval runs is "
                "EC2-only and cannot manage S3 or IAM. This script requires ADMIN "
                "credentials -- authenticate with an admin-scoped profile and re-run."
            )
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
