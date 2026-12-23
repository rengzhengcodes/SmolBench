"""Provide AWS provisioning primitives for the EC2 provider and S3 tools.

Includes fresh-Session clients, ``Error.Code`` extraction, the live-instance
lookup by experiment tag, IAM role and instance-profile creation, and a poll loop. There is deliberately no shared
provision -> poll -> teardown framework: ``ec2`` provisions one instance per
experiment and tears down nothing on exit (an on-box idle watchdog plus a
max-lifetime shutdown cover abandonment, since the instance outlives any one
section).

Functions import ``boto3`` and ``botocore`` lazily so inference paths do not
require AWS credentials or the SDK.
"""

import logging
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar

#: Generic success-value type for `poll_until` -- whatever `check` returns.
T = TypeVar("T")


def fresh_client(service: str, region: Optional[str] = None):
    """Build a boto3 client from a new ``boto3.session.Session``.

    Avoids ``boto3.client(...)`` because the process-wide default session resolves
    ``~/.aws/credentials`` once and never re-reads it. Long-lived callers (such as
    notebook kernels running multi-hour evals) outlive short-lived IdP sessions and
    would otherwise fail with ``RequestExpired``/``ExpiredToken`` until restarted.
    A fresh session per call (without reusing clients) picks up rotated credentials
    on the next call.

    Args:
        region: If ``None``, defers to boto3's resolution order (used for IAM, a
            global service).
    """
    import boto3  # lazy: keep the inference paths boto3-free

    return boto3.session.Session().client(service, region_name=region)


def list_objects(client: Any, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    """Yield ``(key, size)`` of every object under ``prefix``, following pagination.

    Raises:
        KeyError: If a truncated page names no next page (it would be fetched forever).
    """
    token: dict = {}
    while True:
        page = client.list_objects_v2(Bucket=bucket, Prefix=prefix, **token)
        for obj in page.get("Contents") or []:
            yield obj["Key"], int(obj["Size"])
        if not page.get("IsTruncated"):
            return
        token = {"ContinuationToken": page["NextContinuationToken"]}


def mirror_objects(
    client: Any, bucket: str, prefix: str, dest_of: Callable[[str], Optional[Path]], workers: int = 1
) -> Tuple[int, int]:
    """Copy objects under ``prefix`` to local files; return ``(files written, files kept)``.

    A local file matching the listed size is kept. Other files are written to
    ``<name>.<random>.part`` and renamed, so an interrupted copy never leaves a partial
    file under its final name.

    Args:
        dest_of: Maps an object key to its local path, or ``None`` to skip it.
        workers: Parallel downloads.
    """
    todo, kept = [], 0
    for key, size in list_objects(client, bucket, prefix):
        dest = dest_of(key)
        if dest is None:
            continue
        if dest.is_file() and dest.stat().st_size == size:
            kept += 1
        else:
            todo.append((key, dest))

    def get(job: Tuple[str, Path]) -> None:
        key, dest = job
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.part")
        try:
            with part.open("xb") as out:
                shutil.copyfileobj(client.get_object(Bucket=bucket, Key=key)["Body"], out)
            part.replace(dest)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(get, todo))
    return len(todo), kept


def error_code(err: Exception) -> str:
    """Return ``err.response["Error"]["Code"]``, or ``""`` if absent.

    Accepts any exception: a missing, ``None``, or non-mapping ``.response`` or
    ``Error`` returns ``""`` instead of raising. Callers run this inside ``except``
    blocks to classify AWS errors, where a new exception would mask the original
    failure and abort remaining cleanup in teardown paths.
    """
    response = getattr(err, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return error.get("Code", "") if isinstance(error, dict) else ""


def live_tagged_instances(client: Any, tag_value: str) -> List[Dict[str, Any]]:
    """Return the pending and running instances one EC2 client's region holds for a tag.

    Args:
        client: EC2 client of the region to search.
        tag_value: ``smolbench:experiment`` filter value; ``*`` matches any suffix.

    A response or reservation without its list counts as empty, so one malformed
    entry cannot hide the other instances of the region.
    """
    reservations = client.describe_instances(
        Filters=[
            {"Name": "tag:smolbench:experiment", "Values": [tag_value]},
            {"Name": "instance-state-name", "Values": ["pending", "running"]},
        ]
    ).get("Reservations", [])
    return [instance for r in reservations for instance in r.get("Instances", [])]


def ensure_instance_profile(role_name: str, bucket: str, propagation_sleep_s: int) -> str:
    """Return the EC2 instance-profile name for the S3 model cache, creating it if absent.

    Grants the role S3 list on ``bucket``, get/put on its objects, and
    ``AmazonSSMManagedInstanceCore`` (break-glass shell for instances launched
    without an SSH key). ``put_role_policy`` overwrites idempotently so the grant
    re-targets ``bucket`` even for a pre-existing role.

    Args:
        role_name: Name used for both the IAM role and the instance profile;
            returned as-is.
        propagation_sleep_s: Seconds to sleep before returning only when the role
            or profile is freshly created, so ``RunInstances`` sees the new IAM
            object.

    Raises:
        botocore.exceptions.ClientError: On any IAM failure except
            ``EntityAlreadyExists`` (``create_role``/``create_instance_profile``),
            ``LimitExceeded`` (``add_role_to_instance_profile``, meaning a role is
            already attached), and ``AccessDenied`` on ``create_role`` (scoped
            credentials; returns ``role_name`` optimistically).
    """
    import json as _json

    from botocore.exceptions import ClientError

    iam = fresh_client("iam")
    name = role_name
    # Key order is fixed: tests pin the exact ``AssumeRolePolicyDocument`` string.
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
        iam.create_role(RoleName=name, AssumeRolePolicyDocument=_json.dumps(trust))
        created = True
    except ClientError as err:
        if error_code(err) == "AccessDenied":
            # Scoped credentials (the EC2-only operator key) cannot manage IAM
            # at all, and create_role is the first IAM call, so this fails even
            # when the role/profile already exist from a prior
            # admin-credentialed run (the common case: the name is fixed).
            # Proceed optimistically -- if the profile genuinely does not
            # exist, RunInstances fails cleanly when it references it.
            logging.info(
                f"ensure_instance_profile: iam:CreateRole denied for scoped "
                f"credentials; assuming role/profile {name!r} already exists"
            )
            return name
        if error_code(err) != "EntityAlreadyExists":
            raise
    # put_role_policy overwrites idempotently, so the grant tracks the bucket.
    iam.put_role_policy(
        RoleName=name,
        PolicyName="smolbench-s3-model-cache",
        PolicyDocument=_json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["s3:ListBucket"],
                        "Resource": f"arn:aws:s3:::{bucket}",
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["s3:GetObject", "s3:PutObject"],
                        "Resource": f"arn:aws:s3:::{bucket}/*",
                    },
                ],
            }
        ),
    )
    iam.attach_role_policy(
        RoleName=name,
        PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
    )
    try:
        iam.create_instance_profile(InstanceProfileName=name)
        created = True
    except ClientError as err:
        if error_code(err) != "EntityAlreadyExists":
            raise
    try:
        iam.add_role_to_instance_profile(InstanceProfileName=name, RoleName=name)
    except ClientError as err:
        if error_code(err) != "LimitExceeded":  # role already attached
            raise
    if created:
        time.sleep(propagation_sleep_s)  # let IAM propagate before RunInstances references it
    return name


def poll_until(
    check: Callable[[], Optional[T]],
    *,
    timeout_s: float,
    interval_s: float,
    on_timeout: Callable[[], Exception],
) -> T:
    """Poll ``check`` until it returns a non-``None`` value or times out.

    A non-``None`` result from ``check()`` returns immediately without consulting
    the deadline, so a success at or just past the deadline wins over
    ``on_timeout()``.

    Args:
        check: One poll attempt. Non-``None`` succeeds and is returned, ``None``
            keeps waiting, and exceptions propagate unchanged (for example, a
            reclaimed spot instance). All I/O belongs in this callable.
        timeout_s: Deadline in seconds, measured from entry.
        on_timeout: Returns (does not raise) the exception raised on timeout;
            deferred so it can close over state from the last ``check()`` call
            (for example, ``ec2/lifecycle.py`` embeds the last polled status in
            ``TimeoutError``).
    """
    deadline = time.time() + timeout_s
    while True:
        result = check()
        if result is not None:
            return result
        if time.time() > deadline:
            raise on_timeout()
        time.sleep(interval_s)
