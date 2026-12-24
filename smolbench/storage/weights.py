"""The model-weights cache: the S3 bucket that instances pull checkpoints from and mirror them to.

The instances sync it themselves; this side only makes sure that its bucket exists. The instance
profile that lets them in is IAM and stays in ``hosting/aws.py``.
"""

import logging
from typing import Any, Dict

from smolbench.common.paths import parse_s3_uri
from smolbench.storage import s3


def ensure_cache_bucket(uri: str, region: str) -> str:
    """Return the bucket of the weights cache at ``uri``, created in ``region`` if absent.

    Args:
        uri: ``s3://bucket/prefix``, the value of ``EC2_S3_MODEL_CACHE``.

    Raises:
        ValueError: ``uri`` is not an S3 URI.
        RuntimeError: The bucket exists but this account cannot use it.
    """
    try:
        bucket = parse_s3_uri(uri)[0]
    except ValueError as err:
        raise ValueError(f"EC2_S3_MODEL_CACHE: {err}") from None
    _ensure_bucket(bucket, region)
    return bucket


def _ensure_bucket(bucket: str, region: str) -> None:
    """Create the S3 cache bucket if it is absent (private, default settings)."""
    from botocore.exceptions import ClientError

    client = s3.fresh_client("s3", region)
    try:
        client.head_bucket(Bucket=bucket)
        return
    except ClientError as err:
        code = s3.error_code(err)
        if code not in ("404", "NoSuchBucket"):
            # 403/301 is ambiguous: either the name exists in another account
            # or region (surfaced here rather than failing confusingly at
            # create), or HEAD is simply denied to scoped credentials (the
            # EC2-only operator key has no s3:*; instances reach the cache via
            # their instance profile, not the caller's). An account-id suffix
            # proves the bucket is ours, and sts:GetCallerIdentity needs no
            # policy, so the check works for the most restricted principal.
            if code == "403":
                account = s3.fresh_client("sts", region).get_caller_identity()[
                    "Account"
                ]
                if bucket.endswith(account):
                    logging.info(
                        f"_ensure_bucket: HEAD s3://{bucket} -> 403 under scoped "
                        f"credentials; bucket name is suffixed with this account "
                        f"({account}), proceeding"
                    )
                    return
            raise RuntimeError(
                f"S3 bucket {bucket!r} exists but is not accessible from this "
                f"account/region (HEAD -> {code}); pick another EC2_S3_MODEL_CACHE."
            ) from err
    kwargs: Dict[str, Any] = {"Bucket": bucket}
    if region != "us-east-1":  # us-east-1 rejects an explicit LocationConstraint
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    client.create_bucket(**kwargs)
    logging.info(f"_ensure_bucket: created s3://{bucket} in {region}")
