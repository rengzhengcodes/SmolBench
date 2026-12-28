"""What experiment code calls to reach an S3 bucket.

These are clients, listing, mirroring, append-only writes and presigned uploads,
and what ``scripts/setup/`` needs to create a bucket and the grants on it.

``fresh_client`` and ``iam_client`` fix the service. Every other name is the
function of ``smolbench.storage.s3``.
"""

from typing import Any, Optional

from smolbench.storage import s3

aws_errors = s3.aws_errors
bulk_client = s3.bulk_client
cache_bucket_exists = s3.cache_bucket_exists
error_code = s3.error_code
is_access_failure = s3.is_access_failure
key_exists = s3.key_exists
list_keys = s3.list_keys
list_objects = s3.list_objects
mirror_objects = s3.mirror_objects
presign_put = s3.presign_put
put_new = s3.put_new
signing_client = s3.signing_client


def fresh_client(region: Optional[str] = None) -> Any:
    """Return an uncached S3 client, so that rotated credentials apply.

    A ``region`` of ``None`` is boto3's region.
    """
    return s3.fresh_client("s3", region)


def iam_client() -> Any:
    """Return an uncached client of IAM, a global service."""
    return s3.fresh_client("iam")
