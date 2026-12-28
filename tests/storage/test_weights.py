"""The model-weights cache's bucket: found, missing or refused, offline."""

import logging
from contextlib import nullcontext

import pytest

from smolbench.storage import s3 as weights
from tests._paths import REPO_ROOT
from tests.fakes import client_error

_BUCKET = "smolbench-model-cache-414266451290"
_OWNER, _OTHER = "414266451290", "999999999999"


@pytest.mark.parametrize(
    "head,account,found",
    [
        (None, _OWNER, True),
        (client_error("403", "HeadBucket"), _OWNER, True),
        (client_error("403", "HeadBucket"), _OTHER, None),
        (client_error("301", "HeadBucket"), _OWNER, None),
        (client_error("404", "HeadBucket"), _OWNER, False),
        (client_error("NoSuchBucket", "HeadBucket"), _OWNER, False),
    ],
    ids=["ours", "scoped-key", "foreign", "moved", "missing", "no-such"],
)
def test_the_cache_bucket_exists_is_missing_or_is_refused(
    fake_s3, caplog, head, account, found
):
    """Only the account id in its name excuses a bucket that says 403."""
    fake_s3.replies.update(
        head_bucket=head, get_caller_identity={"Account": account}
    )
    refused = pytest.raises(RuntimeError, match="is not accessible")
    with refused if found is None else nullcontext() as error:
        with caplog.at_level(logging.INFO):
            assert weights.cache_bucket_exists(_BUCKET, "us-west-2") is found
    assert fake_s3.sent("head_bucket") == [{"Bucket": _BUCKET}]
    denied_but_ours = found is True and head is not None
    assert ("proceeding" in caplog.text) == denied_but_ours
    if found is None:
        assert "EC2_S3_MODEL_CACHE" in str(error.value)
        assert weights.WEIGHTS_CACHE_SETUP in str(error.value)


def test_the_set_up_script_that_the_errors_name_exists():
    assert (REPO_ROOT / weights.WEIGHTS_CACHE_SETUP).is_file()
