"""What experiment code calls to reach an S3 bucket: clients, listing, mirroring, append-only
writes, presigned uploads and bucket setup.

Each function hands over to the function of the same purpose in ``smolbench.storage.s3``,
where the details are.
"""

from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional

from smolbench.storage import s3


def fresh_client(region: Optional[str] = None) -> Any:
    """Return an uncached S3 client, so that rotated credentials apply; ``None`` is boto3's region."""
    return s3.fresh_client("s3", region)


def signing_client(region: str) -> Any:
    """Return a fresh Signature V4 client, whose presigned URLs keep ``IfNoneMatch``."""
    return s3.signing_client(region)


def bulk_client(region: Optional[str], workers: int, anonymous: bool) -> Any:
    """Return a client for ``workers`` parallel requests, unsigned when ``anonymous``."""
    return s3.bulk_client(region, workers, anonymous)


def list_objects(client: Any, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    """Yield ``(key, size)`` of every object under ``prefix``, following pagination."""
    return s3.list_objects(client, bucket, prefix)


def list_keys(client: Any, bucket: str, prefix: str) -> List[str]:
    """Return every key under `prefix` in listing order, following pagination. Read-only."""
    return s3.list_keys(client, bucket, prefix)


def mirror_objects(
    client: Any, bucket: str, prefix: str, dest_of: Callable[[str], Optional[Path]], workers: int = 1
) -> tuple[int, int]:
    """Copy objects under ``prefix`` to the paths ``dest_of`` names; return ``(written, kept)``."""
    return s3.mirror_objects(client, bucket, prefix, dest_of, workers)


def key_exists(client: Any, bucket: str, key: str) -> bool:
    """Return whether ``key`` exists; an AWS error is raised, not read as absence."""
    return s3.key_exists(client, bucket, key)


def put_new(client: Any, bucket: str, key: str, body: bytes, **put_args: Any) -> None:
    """Write ``body`` to ``key``; an existing object is a ``FileExistsError``."""
    s3.put_new(client, bucket, key, body, **put_args)


def presign_put(client: Any, bucket: str, key: str, content_type: str, ttl_s: int) -> str:
    """Return a presigned PUT URL for `key` in `bucket` that refuses to overwrite.

    `client` must be built with SigV4. See `smolbench.storage.s3.presign_put`.

    Raises:
        ValueError: If the minted URL does not sign `if-none-match`.
    """
    return s3.presign_put(client, bucket, key, content_type, ttl_s)


def listing_error(bucket: str, prefix: str, region: str) -> Optional[Exception]:
    """Return the AWS error of one small listing under ``prefix``, or ``None`` if it works."""
    return s3.listing_error(bucket, prefix, region)


def aws_errors() -> tuple[type[Exception], ...]:
    """Return the exception types of a failed AWS call, for an ``except`` clause."""
    return s3.aws_errors()


def is_access_failure(exc: BaseException) -> bool:
    """Return whether ``exc`` is a failure to reach or read S3, as opposed to a missing key."""
    return s3.is_access_failure(exc)


def provision_bucket(
    bucket: str, region: str, policy_name: str, group_name: str, report: Callable[[str], None]
) -> Optional[str]:
    """Set up a private bucket and its IAM grant; return the AWS operation that was denied, if any."""
    return s3.provision_bucket(bucket, region, policy_name, group_name, report)
