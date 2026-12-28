"""Create the buckets, policies and role that the other code expects to exist.

The set-up scripts of this folder import this module as a sibling. Nothing in
``smolbench`` creates any of these; a launch only checks for what
``provision_weights_cache`` made. Every step is idempotent, and all of them need
administrator credentials.
"""

import json
import time
from collections.abc import Callable, Sequence
from typing import Any, Optional

from smolbench.io import objects

#: Access-denied `ClientError` codes.
_ACCESS_DENIED_CODES = frozenset(
    {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}
)

#: Empirically, RunInstances sees a new role or profile after 12 s.
_IAM_PROPAGATION_S = 12


def denied_message(operation: str) -> str:
    """Return what a set-up script prints when AWS denied ``operation``."""
    return (
        f"ACCESS DENIED on {operation}.\n"
        "The credentials in use are expired, or deliberately scoped-out: the "
        "operator key used for day-to-day eval runs is EC2-only and cannot "
        "manage S3 or IAM. This script requires ADMIN credentials -- "
        "authenticate with an admin-scoped profile and re-run."
    )


def policy_document(
    bucket: str,
    *,
    object_actions: Sequence[str] = (
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
    ),
) -> dict:
    """Build the IAM policy document for ``bucket``.

    It grants list and object access. ``ListBucket`` requires the bucket ARN,
    while object actions require ``/*``. Key order is pinned because reviewers
    diff the rendered ``json.dumps`` against this shape.

    Args:
        object_actions: Actions allowed on every object, in the order they are
            rendered. The default lets the grantee delete objects.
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
                "Action": list(object_actions),
                "Resource": f"arn:aws:s3:::{bucket}/*",
            },
        ],
    }


def ensure_bucket(client: Any, bucket: str, region: str) -> None:
    """Create ``bucket`` in ``region`` unless this account already owns it.

    Supplies ``LocationConstraint`` because ``create_bucket`` otherwise targets
    ``us-east-1``, which in turn rejects an explicit one.

    Raises:
        ClientError: The bucket cannot be created, also when another account
            owns the name (``BucketAlreadyExists``).
    """
    _, client_error = objects.aws_errors()

    where: dict[str, Any] = {}
    if region != "us-east-1":
        where["CreateBucketConfiguration"] = {"LocationConstraint": region}
    try:
        client.create_bucket(Bucket=bucket, **where)
    except client_error as err:
        if objects.error_code(err) != "BucketAlreadyOwnedByYou":
            raise


def ensure_policy(iam: Any, bucket: str, name: str) -> str:
    """Create or reuse the managed policy for read/write access on ``bucket``.

    Reuses an existing policy rather than updating it to preserve IAM's
    five-version policy budget.

    Returns:
        Created or existing policy ARN.

    Raises:
        RuntimeError: If IAM reports ``EntityAlreadyExists`` but the policy is
            absent from ``list_policies(Scope='Local')``.
    """
    _, client_error = objects.aws_errors()

    try:
        response = iam.create_policy(
            PolicyName=name,
            PolicyDocument=json.dumps(policy_document(bucket)),
        )
        return response["Policy"]["Arn"]
    except client_error as err:
        if objects.error_code(err) != "EntityAlreadyExists":
            raise

    for page in iam.get_paginator("list_policies").paginate(Scope="Local"):
        for policy in page.get("Policies", []):
            if policy["PolicyName"] == name:
                return policy["Arn"]

    raise RuntimeError(
        f"IAM reported EntityAlreadyExists for policy {name!r}, but it is not "
        f"present in list_policies(Scope='Local')"
    )


def provision_bucket(
    bucket: str,
    region: str,
    policy_name: str,
    group_name: str,
    report: Callable[[str], None],
) -> Optional[str]:
    """Create a private, versioned bucket and grant an IAM group access to it.

    The access is read/write. Every step is idempotent. ``report`` receives one
    line before each step.

    Returns:
        The AWS operation that was denied, which ends the setup, or ``None``.
    """
    _, client_error = objects.aws_errors()

    client = objects.fresh_client(region)
    iam = objects.iam_client()

    # (progress label, AWS operation for denial output, call on the previous
    # step's result).
    # The two ``ensure_*`` calls accept what the account already has; the rest
    # are idempotent as they are.
    steps = (
        (
            "ensure bucket",
            "s3:CreateBucket",
            lambda _: ensure_bucket(client, bucket, region),
        ),
        (
            "block public access",
            "s3:PutPublicAccessBlock",
            lambda _: client.put_public_access_block(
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
            lambda _: client.put_bucket_versioning(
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
                GroupName=group_name, PolicyArn=policy_arn
            ),
        ),
    )
    result: Any = None
    for label, operation, call in steps:
        report(f"-> {label}")
        try:
            result = call(result)
        except client_error as err:
            if objects.error_code(err) not in _ACCESS_DENIED_CODES:
                raise
            return operation
    return None


def ensure_instance_profile(name: str, bucket: str) -> None:
    """Create or update the role and instance profile of the weights cache.

    Grants the role S3 list on ``bucket``, get/put on its objects, and
    ``AmazonSSMManagedInstanceCore`` (break-glass shell for instances launched
    without an SSH key). ``put_role_policy`` overwrites idempotently so the
    grant re-targets ``bucket`` even for a pre-existing role.

    Waits when the role or profile is new, so that a launch right after the
    script sees it. Nothing else needs the wait.

    Args:
        name: Name of both the IAM role and the instance profile.

    Raises:
        botocore.exceptions.ClientError: On any IAM failure except
            ``EntityAlreadyExists``
            (``create_role``/``create_instance_profile``) and ``LimitExceeded``
            (``add_role_to_instance_profile``, meaning a role is already
            attached).
    """
    _, client_error = objects.aws_errors()

    iam = objects.iam_client()
    # Key order is fixed: tests pin the exact ``AssumeRolePolicyDocument``
    # string.
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ec2.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    created = False
    try:
        iam.create_role(
            RoleName=name, AssumeRolePolicyDocument=json.dumps(trust)
        )
        created = True
    except client_error as err:
        if objects.error_code(err) != "EntityAlreadyExists":
            raise
    # The instance role gets no DeleteObject, which policy_document's default
    # would add.
    cache_policy = policy_document(
        bucket, object_actions=["s3:GetObject", "s3:PutObject"]
    )
    # put_role_policy overwrites idempotently, so the grant tracks the bucket.
    iam.put_role_policy(
        RoleName=name,
        PolicyName="smolbench-s3-model-cache",
        PolicyDocument=json.dumps(cache_policy),
    )
    iam.attach_role_policy(
        RoleName=name,
        PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    )
    try:
        iam.create_instance_profile(InstanceProfileName=name)
        created = True
    except client_error as err:
        if objects.error_code(err) != "EntityAlreadyExists":
            raise
    try:
        iam.add_role_to_instance_profile(
            InstanceProfileName=name, RoleName=name
        )
    except client_error as err:
        # The role is already attached.
        if objects.error_code(err) != "LimitExceeded":
            raise
    if created:
        time.sleep(_IAM_PROPAGATION_S)


def provision_weights_cache(
    bucket: str, region: str, role_name: str, report: Callable[[str], None]
) -> Optional[str]:
    """Create the weights cache's bucket if absent, and its instances' role.

    ``report`` receives one line before each step.

    Returns:
        The AWS operation that was denied, which ends the setup, or ``None``.

    Raises:
        RuntimeError: The bucket exists but this account cannot use it.
    """
    _, client_error = objects.aws_errors()

    try:
        report("-> ensure cache bucket")
        if not objects.cache_bucket_exists(bucket, region):
            ensure_bucket(objects.fresh_client(region), bucket, region)
        report("-> ensure instance role and profile")
        ensure_instance_profile(role_name, bucket)
    except client_error as err:
        if objects.error_code(err) not in _ACCESS_DENIED_CODES:
            raise
        return err.operation_name
    return None
