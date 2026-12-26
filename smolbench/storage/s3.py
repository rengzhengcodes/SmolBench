"""The S3 bucket template every other layer uses.

Clients, listing, mirroring, append-only writes, presigned uploads and bucket
setup.

Call these through the module (``s3.fresh_client(...)``), so that a test which
replaces a name here reaches the caller. ``smolbench.io.objects`` looks up only
``fresh_client`` on each call; it binds the other names at import, so a test
replaces those on ``smolbench.io.objects``. ``boto3`` and ``botocore`` are
imported inside the functions so that inference paths need neither credentials
nor the SDK.
"""

import json
import logging
import shutil
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit


def fresh_client(service: str, region: Optional[str] = None):
    """Build a boto3 client from a new ``boto3.session.Session``.

    Avoids ``boto3.client(...)`` because the process-wide default session
    resolves ``~/.aws/credentials`` once and never re-reads it. Long-lived
    callers (such as notebook kernels running multi-hour evals) outlive
    short-lived IdP sessions and would otherwise fail with
    ``RequestExpired``/``ExpiredToken`` until restarted. A fresh session per
    call (without reusing clients) picks up rotated credentials on the next
    call.

    Args:
        region: If ``None``, defers to boto3's resolution order (used for IAM, a
            global service).
    """
    # Lazy: inference paths load this module without boto3 or botocore.
    import boto3  # pylint: disable=import-outside-toplevel

    return boto3.session.Session().client(service, region_name=region)


def signing_client(region: str) -> Any:
    """Return a fresh S3 client in ``region`` that uses Signature V4.

    V2 presigned URLs silently drop ``IfNoneMatch``. Builds a new ``Session`` on
    every call so rotated credentials are picked up.
    """
    # Lazy: inference paths load this module without boto3 or botocore.
    import boto3.session  # pylint: disable=import-outside-toplevel

    # pylint: disable-next=import-outside-toplevel
    from botocore.config import Config

    return boto3.session.Session().client(
        "s3", region_name=region, config=Config(signature_version="s3v4")
    )


def bulk_client(region: Optional[str], workers: int, anonymous: bool) -> Any:
    """Return an S3 client sized for parallel requests.

    Its connection pool serves ``workers`` parallel requests.

    Args:
        region: Bucket region, or ``None`` to use boto3's resolution chain.
        anonymous: Send unsigned requests, which a public bucket accepts without
            credentials.
    """
    # Lazy: inference paths load this module without boto3 or botocore.
    import boto3  # pylint: disable=import-outside-toplevel
    from botocore import UNSIGNED  # pylint: disable=import-outside-toplevel

    # pylint: disable-next=import-outside-toplevel
    from botocore.config import Config

    config = Config(
        signature_version=UNSIGNED if anonymous else None,
        max_pool_connections=workers,
    )
    return boto3.client("s3", region_name=region, config=config)


def aws_errors() -> tuple[type[Exception], ...]:
    """Return the exception types of a failed AWS call.

    The types are for an ``except`` clause. ``BotoCoreError`` covers transport
    and credential errors, ``ClientError`` an error answer.
    """
    # Lazy: inference paths load this module without boto3 or botocore.
    # pylint: disable-next=import-outside-toplevel
    from botocore.exceptions import BotoCoreError, ClientError

    return BotoCoreError, ClientError


def error_code(err: Exception) -> str:
    """Return ``err.response["Error"]["Code"]``, or ``""`` if absent.

    Accepts any exception: a missing, ``None``, or non-mapping ``.response`` or
    ``Error`` returns ``""`` instead of raising. Callers run this inside
    ``except`` blocks to classify AWS errors, where a new exception would mask
    the original failure and abort remaining cleanup in teardown paths.
    """
    response = getattr(err, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return error.get("Code", "") if isinstance(error, dict) else ""


def list_objects(
    client: Any, bucket: str, prefix: str
) -> Iterator[tuple[str, int]]:
    """Yield ``(key, size)`` of every object under ``prefix``.

    Follows pagination.

    Raises:
        KeyError: If a truncated page names no next page (it would be fetched
            forever).
    """
    token: dict = {}
    while True:
        page = client.list_objects_v2(Bucket=bucket, Prefix=prefix, **token)
        for obj in page.get("Contents") or []:
            yield obj["Key"], int(obj["Size"])
        if not page.get("IsTruncated"):
            return
        token = {"ContinuationToken": page["NextContinuationToken"]}


def list_keys(client: Any, bucket: str, prefix: str) -> list[str]:
    """Return every key under `prefix` in listing order.

    Follows pagination. Read-only.
    """
    return [key for key, _ in list_objects(client, bucket, prefix)]


def mirror_objects(
    client: Any,
    bucket: str,
    prefix: str,
    dest_of: Callable[[str], Optional[Path]],
    workers: int = 1,
) -> tuple[int, int]:
    """Copy objects under ``prefix`` to local files.

    Returns ``(files written, files kept)``.

    A local file matching the listed size is kept. Other files are written to
    ``<name>.<random>.part`` and renamed, so an interrupted copy never leaves a
    partial file under its final name.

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

    def get(job: tuple[str, Path]) -> None:
        key, dest = job
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.part")
        try:
            with part.open("xb") as out:
                shutil.copyfileobj(
                    client.get_object(Bucket=bucket, Key=key)["Body"], out
                )
            part.replace(dest)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(get, todo))
    return len(todo), kept


def key_exists(client: Any, bucket: str, key: str) -> bool:
    """Return whether ``key`` exists.

    Uses one listing so errors are not read as absence.
    """
    # Design: an exact key sorts before every longer key that shares it as a
    # prefix, so ``MaxKeys=1`` is enough to see it.
    resp = client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    return any(obj["Key"] == key for obj in resp.get("Contents", []))


def put_new(
    client: Any, bucket: str, key: str, body: bytes, **put_args: Any
) -> None:
    """Write ``body`` to ``key``, refusing to replace an existing object.

    The put sends ``IfNoneMatch="*"``, so S3 rejects a key that appears after
    the existence check.

    Args:
        put_args: Additional ``put_object`` arguments, such as ``ContentType``.

    Raises:
        FileExistsError: If the key already exists.
    """
    _, client_error = aws_errors()

    exists = FileExistsError(
        f"refusing to overwrite s3://{bucket}/{key}: the bucket is append-only"
    )
    if key_exists(client, bucket, key):
        raise exists
    try:
        client.put_object(
            Bucket=bucket, Key=key, Body=body, IfNoneMatch="*", **put_args
        )
    except client_error as err:
        if (
            err.response.get("Error", {}).get("Code") == "PreconditionFailed"
            or err.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            == 412
        ):
            raise exists from err
        raise


def presign_put(
    client: Any, bucket: str, key: str, content_type: str, ttl_s: int
) -> str:
    """Return a presigned PUT URL that refuses to overwrite.

    The URL is for `key` in `bucket`. Signs `Content-Type` and
    `If-None-Match: *`, so S3 rejects uploads with a different type or header
    and returns 412 when the key already exists.

    Args:
        client: S3 client built with SigV4, such as `signing_client`. SigV2
            silently drops `IfNoneMatch`, allowing overwrites. The URL dies with
            the signing credentials.
        bucket: Destination bucket name.
        key: Destination object key.
        content_type: Required `Content-Type` header for the upload.
        ttl_s: URL lifetime in seconds.

    Returns:
        Presigned URL whose `X-Amz-SignedHeaders` includes `if-none-match`.

    Raises:
        ValueError: If the minted URL does not sign `if-none-match`.
    """
    url = client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": bucket,
            "Key": key,
            "ContentType": content_type,
            "IfNoneMatch": "*",
        },
        ExpiresIn=ttl_s,
    )
    # Check the URL itself, not the client's config: a client of any type is
    # accepted, and only the minted URL shows whether the header got signed.
    signed = parse_qs(urlsplit(url).query).get("X-Amz-SignedHeaders", [""])[0]
    if "if-none-match" not in signed.split(";"):
        raise ValueError(
            "presigned PUT URL does not sign If-None-Match, so it could "
            "replace an existing object; build the S3 client with "
            'botocore.config.Config(signature_version="s3v4")'
        )
    return url


def listing_error(bucket: str, prefix: str, region: str) -> Optional[Exception]:
    """Return the AWS error of one listing under ``prefix``, or ``None``.

    Covers a client that cannot be built, no credentials, no access, a wrong
    region and no network. The listing uses ``MaxKeys=1``.
    """
    try:
        fresh_client("s3", region).list_objects_v2(
            Bucket=bucket, Prefix=prefix, MaxKeys=1
        )
    except aws_errors() as err:
        return err
    return None


#: S3 error codes that mean "this session cannot read the store", not "the
#: object is bad".
_ACCESS_ERROR_CODES = frozenset({
    "ExpiredToken", "ExpiredTokenException", "RequestExpired", "InvalidToken",
    "TokenRefreshRequired", "AccessDenied", "InvalidAccessKeyId",
    "SignatureDoesNotMatch", "UnrecognizedClientException", "SlowDown",
    "ServiceUnavailable", "InternalError", "RequestTimeout",
})  # fmt: skip


def is_access_failure(exc: BaseException) -> bool:
    """Return whether `exc` is a failure to reach or read S3.

    This is as opposed to a bad capture.

    True for botocore transport and credential errors and for S3 answers that
    name an expired or refused session or a throttled or unavailable service. A
    missing key (``NoSuchKey``, 404) is False: a capture that lacks an object is
    a bad capture.
    """
    transport_error, client_error = aws_errors()
    if isinstance(exc, client_error):
        return exc.response.get("Error", {}).get("Code") in _ACCESS_ERROR_CODES
    return isinstance(exc, transport_error)


#: Access-denied `ClientError` codes.
_ACCESS_DENIED_CODES = frozenset(
    {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}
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
    ``us-east-1``.

    Raises:
        ClientError: The bucket cannot be created, also when another account
            owns the name (``BucketAlreadyExists``).
    """
    _, client_error = aws_errors()

    try:
        client.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": region},
        )
    except client_error as err:
        if error_code(err) != "BucketAlreadyOwnedByYou":
            raise


def ensure_cache_bucket(uri: str, region: str) -> str:
    """Return the model-weights cache's bucket, created in ``region`` if absent.

    The instances sync the cache themselves; this side only makes sure that its
    bucket exists. The instance profile that lets them in is IAM and stays in
    ``hosting/aws.py``.

    Args:
        uri: ``s3://bucket/prefix``, the value of ``EC2_S3_MODEL_CACHE``.

    Raises:
        ValueError: ``uri`` is not an S3 URI.
        RuntimeError: The bucket exists but this account cannot use it.
    """
    # Lazy: importing this module must not load ``smolbench.common``, which
    # ``hosting.aws``, ``io.objects`` and ``storage.results`` do without.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.common.paths import parse_s3_uri

    try:
        bucket = parse_s3_uri(uri)[0]
    except ValueError as err:
        raise ValueError(f"EC2_S3_MODEL_CACHE: {err}") from None

    _, client_error = aws_errors()

    client = fresh_client("s3", region)
    try:
        client.head_bucket(Bucket=bucket)
        return bucket
    except client_error as err:
        code = error_code(err)
        # 403/301 is ambiguous: either the name exists in another account
        # or region (surfaced here rather than failing confusingly at
        # create), or HEAD is simply denied to scoped credentials (the
        # EC2-only operator key has no s3:*; instances reach the cache via
        # their instance profile, not the caller's). An account-id suffix
        # proves the bucket is ours, and sts:GetCallerIdentity needs no
        # policy, so the check works for the most restricted principal.
        if code == "403":
            caller = fresh_client("sts", region).get_caller_identity()
            if bucket.endswith(caller["Account"]):
                logging.info(
                    "_ensure_bucket: HEAD s3://%s -> 403 under scoped "
                    "credentials; bucket name is suffixed with this account "
                    "(%s), proceeding",
                    bucket,
                    caller["Account"],
                )
                return bucket
        if code not in ("404", "NoSuchBucket"):
            raise RuntimeError(
                f"S3 bucket {bucket!r} exists but is not accessible from this "
                f"account/region (HEAD -> {code}); pick another "
                "EC2_S3_MODEL_CACHE."
            ) from err
    kwargs: dict[str, Any] = {"Bucket": bucket}
    if (
        region != "us-east-1"
    ):  # us-east-1 rejects an explicit LocationConstraint
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    client.create_bucket(**kwargs)
    logging.info("_ensure_bucket: created s3://%s in %s", bucket, region)
    return bucket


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
    _, client_error = aws_errors()

    try:
        response = iam.create_policy(
            PolicyName=name,
            PolicyDocument=json.dumps(policy_document(bucket)),
        )
        return response["Policy"]["Arn"]
    except client_error as err:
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
    _, client_error = aws_errors()

    client = fresh_client("s3", region)
    iam = fresh_client("iam")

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
            if error_code(err) not in _ACCESS_DENIED_CODES:
                raise
            return operation
    return None
