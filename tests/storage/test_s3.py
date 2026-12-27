"""The shared bucket template, offline.

Clients, error codes and the access-failure rule.
"""

from urllib.parse import parse_qs, urlsplit

import pytest
from botocore import UNSIGNED
from botocore.exceptions import EndpointConnectionError

from smolbench.io import objects
from smolbench.storage import s3
from tests.fakes import FakeAws, client_error, raiser, set_fake_key


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    """Credentials that let boto3 build a client without a lookup.

    They reach nothing.
    """
    set_fake_key(monkeypatch)


@pytest.mark.parametrize(
    "anonymous,signature", [(True, UNSIGNED), (False, "s3v4")]
)
def test_a_bulk_client_is_unsigned_only_for_a_public_bucket(
    anonymous, signature
):
    client = objects.bulk_client("us-west-2", 32, anonymous)
    assert client.meta.region_name == "us-west-2"
    assert (
        client.meta.config.signature_version,
        client.meta.config.max_pool_connections,
    ) == (signature, 32)


def test_the_clients_are_built_for_their_region():
    east, west = map(objects.fresh_client, ("eu-central-1", "us-west-2"))
    assert east.meta.region_name == "eu-central-1"
    assert west is not objects.fresh_client("us-west-2")
    signing = objects.signing_client("us-west-2")
    assert signing.meta.config.signature_version == "s3v4"


def test_presign_put_signs_if_none_match_and_refuses_a_client_that_drops_it():
    """Signed, S3 refuses a PUT onto an existing key.

    A default client's SigV2 URL drops the condition.
    """
    target = (
        "smolbench-rebuttals-414266451290",
        "bedrock-trio/attention/q0.r0.npz",
        "application/octet-stream",
        60,
    )
    url = objects.presign_put(objects.signing_client("us-west-2"), *target)
    query = parse_qs(urlsplit(url).query)
    signed = query["X-Amz-SignedHeaders"][0].split(";")
    assert {"if-none-match", "content-type"} <= set(signed)
    assert query["X-Amz-Expires"] == ["60"]
    with pytest.raises(ValueError, match="(?i)if-none-match"):
        objects.presign_put(objects.fresh_client("us-west-2"), *target)


def test_error_code_degrades_instead_of_raising():
    """It runs inside except blocks, where a raise would mask the AWS error."""
    assert (
        s3.error_code(client_error("EntityAlreadyExists"))
        == "EntityAlreadyExists"
    )
    assert s3.error_code(ValueError("no .response at all")) == ""
    for response in (
        None,
        "<html>429 Too Many Requests</html>",
        {"Error": None},
        {},
    ):
        err = RuntimeError("boom")
        err.response = response
        assert s3.error_code(err) == "", response


@pytest.mark.parametrize(
    "err",
    [client_error("ExpiredToken"), EndpointConnectionError(endpoint_url="x")],
)
def test_aws_errors_catch_refusals_and_transport_failures_only(err):
    with pytest.raises(objects.aws_errors()):
        raise err
    assert not issubclass(KeyError, objects.aws_errors())


def test_an_access_failure_is_not_a_missing_key():
    for exc in (
        client_error("ExpiredToken"),
        client_error("SlowDown"),
        EndpointConnectionError(endpoint_url="x"),
    ):
        assert objects.is_access_failure(exc), exc
    for exc in (
        client_error("NoSuchKey"),
        client_error("404"),
        ValueError("bad npz"),
    ):
        assert not objects.is_access_failure(exc), exc


def test_listing_error_returns_aws_errors_and_raises_the_rest(monkeypatch):
    client = FakeAws({"p/k": b"x"})
    monkeypatch.setattr(s3, "fresh_client", client.fresh)
    assert objects.listing_error("b", "p/", "us-west-2") is None
    assert client.sent("list_objects_v2") == [
        {"Bucket": "b", "Prefix": "p/", "MaxKeys": 1}
    ]
    denied = client_error("AccessDenied")
    monkeypatch.setattr(
        client, "list_objects_v2", raiser(denied), raising=False
    )
    assert objects.listing_error("b", "p/", "us-west-2") is denied
    # A client that cannot be built is the same answer; a bug is not.
    monkeypatch.setattr(s3, "fresh_client", raiser(denied))
    assert objects.listing_error("b", "p/", "us-west-2") is denied
    monkeypatch.setattr(s3, "fresh_client", raiser(TypeError("bug")))
    with pytest.raises(TypeError):
        objects.listing_error("b", "p/", "us-west-2")
