"""What experiment code calls to reach an S3 bucket.

These are clients, listing, mirroring, append-only writes, presigned uploads and
bucket setup.

``fresh_client`` fixes the service. Every other name is the function of
``smolbench.storage.s3``.
"""

from typing import Any, Optional

from smolbench.storage import s3

aws_errors = s3.aws_errors
bulk_client = s3.bulk_client
is_access_failure = s3.is_access_failure
key_exists = s3.key_exists
list_keys = s3.list_keys
list_objects = s3.list_objects
listing_error = s3.listing_error
mirror_objects = s3.mirror_objects
presign_put = s3.presign_put
provision_bucket = s3.provision_bucket
put_new = s3.put_new
signing_client = s3.signing_client


def fresh_client(region: Optional[str] = None) -> Any:
    """Return an uncached S3 client, so that rotated credentials apply.

    A ``region`` of ``None`` is boto3's region.
    """
    return s3.fresh_client("s3", region)
