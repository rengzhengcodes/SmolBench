"""Provide AWS provisioning primitives for the EC2 provider and the fleet.

Includes the live-instance lookup by experiment tag, the launch check of the
weights cache, and a poll retrier; clients and ``Error.Code`` extraction come
from ``smolbench.storage.s3``. Nothing here creates an IAM role or a bucket:
``scripts/setup/`` does, once.
There is deliberately no shared provision -> poll -> teardown framework: ``ec2``
provisions one instance per experiment and tears down nothing on exit (an on-box
idle watchdog plus a max-lifetime shutdown cover abandonment, since the instance
outlives any one section).

Functions import ``botocore`` lazily so inference paths do not
require AWS credentials or the SDK.
"""

import logging
import time
from typing import Any, NamedTuple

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


class WeightsCache(NamedTuple):
    """The S3 model-weights cache that a launch gives its instance.

    Attributes:
        role_name: Name of both the IAM role and the instance profile that let
            the instance read and write the bucket.
    """

    bucket: str
    region: str
    role_name: str


def check_weights_cache(cache: WeightsCache) -> None:
    """Refuse a launch whose weights cache was never set up.

    Only reads. It does not compare the role's grant with the bucket.

    Raises:
        RuntimeError: The bucket is missing or not accessible, or the instance
            profile is missing or has no role.
        botocore.exceptions.ClientError: IAM failed other than by denying the
            look at the profile.
    """
    _, client_error = s3.aws_errors()

    run_setup = (
        f"Run {s3.WEIGHTS_CACHE_SETUP} once with administrator credentials "
        "and this EC2_S3_MODEL_CACHE, then launch again."
    )
    if not s3.cache_bucket_exists(cache.bucket, cache.region):
        raise RuntimeError(
            f"S3 bucket {cache.bucket!r} of EC2_S3_MODEL_CACHE does not exist. "
            f"{run_setup}"
        )
    try:
        profile = s3.fresh_client("iam").get_instance_profile(
            InstanceProfileName=cache.role_name
        )["InstanceProfile"]
    except client_error as err:
        code = s3.error_code(err)
        if code == "AccessDenied":
            # Scoped credentials (the EC2-only operator key) may not look at IAM
            # at all. If the profile does not exist, RunInstances fails cleanly
            # when it references it.
            logging.info(
                "check_weights_cache: iam:GetInstanceProfile denied for scoped "
                "credentials; assuming role/profile %r exists",
                cache.role_name,
            )
            return
        if code != "NoSuchEntity":
            raise
        raise RuntimeError(
            f"instance profile {cache.role_name!r} (EC2_INSTANCE_ROLE_NAME) "
            f"does not exist. {run_setup}"
        ) from err
    if not profile["Roles"]:
        raise RuntimeError(
            f"instance profile {cache.role_name!r} (EC2_INSTANCE_ROLE_NAME) "
            f"has no role. {run_setup}"
        )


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
