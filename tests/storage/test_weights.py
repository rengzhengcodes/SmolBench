"""The model-weights cache's bucket: found, created or refused, offline."""

from contextlib import nullcontext

import pytest

from smolbench.storage import s3 as weights
from tests.fakes import client_error

_CACHE_BUCKET = "smolbench-model-cache-414266451290"
_NEW_BUCKET = {
    "Bucket": "some-new-bucket",
    "CreateBucketConfiguration": {"LocationConstraint": "us-west-2"},
}


@pytest.mark.parametrize(
    "code,account,bucket,raises,created",
    [
        ("403", "414266451290", _CACHE_BUCKET, False, []),
        ("403", "999999999999", _CACHE_BUCKET, True, []),
        ("404", "414266451290", "some-new-bucket", False, [_NEW_BUCKET]),
    ],
)
def test_ensure_cache_bucket(fake_s3, code, account, bucket, raises, created):
    fake_s3.replies.update(
        head_bucket=client_error(code, "HeadBucket"),
        create_bucket=None,
        get_caller_identity={"Account": account},
    )
    with pytest.raises(RuntimeError) if raises else nullcontext():
        assert (
            weights.ensure_cache_bucket(f"s3://{bucket}/hf", "us-west-2")
            == bucket
        )
    assert fake_s3.sent("create_bucket") == created


def test_a_cache_uri_that_is_not_s3_names_its_variable(fake_s3):
    with pytest.raises(ValueError, match="^EC2_S3_MODEL_CACHE: "):
        weights.ensure_cache_bucket("smolbench-model-cache/hf", "us-west-2")
    assert fake_s3.calls == []
