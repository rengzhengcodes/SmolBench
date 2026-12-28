"""Provide AWS provisioning primitives for the EC2 provider and the fleet.

Includes the live-instance lookup by experiment tag, IAM role and
instance-profile creation, and a poll retrier; clients, ``Error.Code``
extraction and the bucket policy document come from ``smolbench.storage.s3``.
There is deliberately no shared provision -> poll -> teardown framework: ``ec2``
provisions one instance per experiment and tears down nothing on exit (an on-box
idle watchdog plus a max-lifetime shutdown cover abandonment, since the instance
outlives any one section).

Functions import ``botocore`` lazily so inference paths do not
require AWS credentials or the SDK.
"""

import json
import logging
import time
from typing import Any

import tenacity

from smolbench.storage import s3

#: Variable that gives a fleet's child the id of its launch. The child writes it
#: in the state file of its box; nothing sends it to AWS or to the box.
LAUNCH_ID_ENV = "SMOLBENCH_LAUNCH_ID"


def ec2_client(region: str) -> Any:
    """Return a fresh EC2 client for ``region``."""
    return s3.fresh_client("ec2", region)


def quick_ec2_client(region: str) -> Any:
    """Return an EC2 client that gives up after two attempts of seconds.

    It is for the calls of a fleet supervisor: the lookup of a dead run's box,
    and the sweep of each region. With botocore's defaults one call can take
    minutes, in which no run is supervised and no finished box is shut down. The
    retry keeps one throttled or lost request from making a reclaim a crash. At
    worst a call takes 2 * (4 + 6) s and the wait between the attempts, up to
    1 s.
    """
    config = s3.client_config(
        connect_timeout=4, read_timeout=6, retries={"total_max_attempts": 2}
    )
    return s3.fresh_client("ec2", region, config=config)


def live_instances(
    client: Any, instance_filter: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return the pending and running instances that a filter matches.

    Args:
        client: EC2 client of the region to search.
        instance_filter: One ``DescribeInstances`` filter. A filter that matches
            nothing is no error, unlike an unknown ``InstanceIds`` entry.

    A response or reservation without its list counts as empty, so one malformed
    entry cannot hide the other instances of the region.
    """
    reservations = client.describe_instances(
        Filters=[
            instance_filter,
            {"Name": "instance-state-name", "Values": ["pending", "running"]},
        ]
    ).get("Reservations", [])
    return [
        instance for r in reservations for instance in r.get("Instances", [])
    ]


def live_tagged_instances(client: Any, tag_value: str) -> list[dict[str, Any]]:
    """Return the live instances a client's region holds for a tag.

    Args:
        tag_value: ``smolbench:experiment`` filter value; ``*`` matches any
            suffix.
    """
    return live_instances(
        client, {"Name": "tag:smolbench:experiment", "Values": [tag_value]}
    )


def ensure_instance_profile(
    role_name: str, bucket: str, propagation_sleep_s: int
) -> str:
    """Return the EC2 instance-profile name for the S3 model cache.

    Creates it if absent. Grants the role S3 list on ``bucket``, get/put on its
    objects, and ``AmazonSSMManagedInstanceCore`` (break-glass shell for
    instances launched without an SSH key). ``put_role_policy`` overwrites
    idempotently so the grant re-targets ``bucket`` even for a pre-existing
    role.

    Args:
        role_name: Name used for both the IAM role and the instance profile;
            returned as-is.
        propagation_sleep_s: Seconds to sleep before returning only when the
            role or profile is freshly created, so ``RunInstances`` sees the new
            IAM object.

    Raises:
        botocore.exceptions.ClientError: On any IAM failure except
            ``EntityAlreadyExists``
            (``create_role``/``create_instance_profile``), ``LimitExceeded``
            (``add_role_to_instance_profile``, meaning a role is already
            attached), and ``AccessDenied`` on ``create_role`` (scoped
            credentials; returns ``role_name`` optimistically).
    """
    _, client_error = s3.aws_errors()

    iam = s3.fresh_client("iam")
    name = role_name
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
        if s3.error_code(err) == "AccessDenied":
            # Scoped credentials (the EC2-only operator key) cannot manage IAM
            # at all, and create_role is the first IAM call, so this fails even
            # when the role/profile already exist from a prior
            # admin-credentialed run (the common case: the name is fixed).
            # Proceed optimistically -- if the profile genuinely does not
            # exist, RunInstances fails cleanly when it references it.
            logging.info(
                "ensure_instance_profile: iam:CreateRole denied for scoped "
                "credentials; assuming role/profile %r already exists",
                name,
            )
            return name
        if s3.error_code(err) != "EntityAlreadyExists":
            raise
    # The instance role gets no DeleteObject, which policy_document's default
    # would add.
    cache_policy = s3.policy_document(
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
        if s3.error_code(err) != "EntityAlreadyExists":
            raise
    try:
        iam.add_role_to_instance_profile(
            InstanceProfileName=name, RoleName=name
        )
    except client_error as err:
        if s3.error_code(err) != "LimitExceeded":  # role already attached
            raise
    if created:
        time.sleep(
            propagation_sleep_s
        )  # let IAM propagate before RunInstances references it
    return name


def poller(timeout_s: float, interval_s: float) -> tenacity.Retrying:
    """Return a retrier that calls a check until it returns a value.

    ``poller(...)(check)`` calls ``check`` every ``interval_s`` seconds and
    returns its first result that is not None, even one past the deadline. An
    exception of ``check`` propagates (for example, a reclaimed spot instance);
    ``tenacity.RetryError`` means that ``timeout_s``, measured from here, ran
    out. The deadline is on the wall clock: the monotonic clock of tenacity's
    own stops stands still while this host is suspended and the box is billed.
    """
    deadline = time.time() + timeout_s
    return tenacity.Retrying(
        retry=tenacity.retry_if_result(lambda result: result is None),
        stop=lambda _: time.time() > deadline,
        wait=tenacity.wait_fixed(interval_s),
        sleep=time.sleep,
    )
