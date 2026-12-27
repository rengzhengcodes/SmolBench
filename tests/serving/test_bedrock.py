"""The Bedrock adapter: Converse requests and answers, and bound calls.

The calls are bound to one bedrock-mantle path.
"""

import functools
from unittest import mock

import pytest

from smolbench.serving import bedrock, ec2
from tests.fakes import FakeAws


def test_bedrock_converse_separates_reasoning_and_maps_stop_reasons():
    effort = {"reasoning_effort": "high"}
    args = {"max_tokens": 2048, "temperature": 0.7, "extra_fields": effort}
    deltas = [
        {"reasoningContent": {"text": "thinking "}},
        {"reasoningContent": {"text": "more"}},
        {"text": "derive a(c) from b(c)\n"},
        {"text": "derive g(c) from a(c)"},
    ]
    events = [{"contentBlockDelta": {"delta": delta}} for delta in deltas]
    events.append({"messageStop": {"stopReason": "max_tokens"}})
    events.append(
        {
            "metadata": {
                "usage": {
                    "inputTokens": 5,
                    "outputTokens": 100,
                    "totalTokens": 105,
                }
            }
        }
    )
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "us-east-2").complete(
        "prompt", "m", 0, system="sys", extra_args=args
    )
    assert result.reasoning == "thinking more"
    assert result.content == "derive a(c) from b(c)\nderive g(c) from a(c)"
    assert result.finish_reason == "length"
    assert result.completion_tokens == 100 and result.prompt_tokens == 5
    request = fake.sent("converse_stream")[0]
    assert request["additionalModelRequestFields"] == effort
    assert request["inferenceConfig"] == {"maxTokens": 2048, "temperature": 0.7}
    assert request["system"] == [{"text": "sys"}]
    assert request["messages"][0]["content"] == [{"text": "prompt"}]
    events = [
        {"contentBlockDelta": {"delta": {"text": "x"}}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "r").complete(
        "p", "m", 0, system="s", extra_args=args | {"extra_fields": None}
    )
    assert result.finish_reason == "stop" and result.reasoning is None
    assert "additionalModelRequestFields" not in fake.sent("converse_stream")[0]


def test_bedrock_converse_refuses_an_argument_it_does_not_know():
    """The three unused arguments are named; any other is an error."""
    fake = FakeAws(replies={"converse_stream": {"stream": []}})
    args = {"max_tokens": 1, "temperature": 0.7, "extra_fields": None}
    call = functools.partial(
        bedrock.BedrockClient(fake, "r").complete,
        "p",
        "m",
        0,
        system="s",
        extra_args=args,
    )
    call(context_length=1, request_timeout=1, max_retries=1)
    with pytest.raises(TypeError, match="top_p"):
        call(top_p=0.5)
    assert len(fake.sent("converse_stream")) == 1


def test_the_provider_client_names_the_missing_key(stub_server, monkeypatch):
    monkeypatch.setenv("AWS_INFERENCE_BASE_URL", stub_server.base_url)
    for name in ("AWS_INFERENCE_API_KEY", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    for call in (lambda: bedrock.complete("p", "m", 1), bedrock.list_models):
        with pytest.raises(KeyError, match="AWS_BEARER_TOKEN_BEDROCK"):
            call()
    assert not stub_server.requests


def test_a_bound_mantle_client_ignores_the_provider_overrides(
    stub_server, monkeypatch
):
    """A leftover override must not redirect or re-key the Horn runs.

    The Horn runs name their endpoint.
    """
    monkeypatch.setattr(
        bedrock,
        "MANTLE_URL",
        stub_server.base_url.removesuffix("/v1") + "/{region}{path}",
    )
    for name in (
        "AWS_INFERENCE_BASE_URL",
        "AWS_INFERENCE_API_KEY",
        "AWS_INFERENCE_BODY_MODEL",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:1/other")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "tok")
    client = bedrock.mantle_client(
        bedrock.mantle_url("us-east-2", "/openai/v1"),
        name="n",
        env_prefix="BOUND_TEST",
        context_length=10,
        retry_backoff_s=0,
        read_timeout_s=5,
    )
    client.complete("p", "served-id", 1)
    (request,) = stub_server.requests
    assert (
        request["path"] == "/us-east-2/openai/v1/chat/completions"
        and request["body"]["model"] == "served-id"
    )
    assert request["headers"]["Authorization"] == "Bearer tok"
    # A missing token is an error, not an empty bearer, and no other key stands
    # in for it.
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
    for call in (
        lambda: client.complete("p", "m", 1),
        lambda: bedrock.list_mantle_models("us-east-2"),
    ):
        with pytest.raises(KeyError, match="AWS_BEARER_TOKEN_BEDROCK"):
            call()
    assert len(stub_server.requests) == 1


def test_mantle_models_are_listed_on_the_named_path(monkeypatch):
    get = mock.Mock()
    get.return_value = mock.Mock(spec=["raise_for_status", "json"])
    get.return_value.json.return_value = {"data": [{"id": "a"}, {"id": "b"}]}
    monkeypatch.setattr("smolbench.serving.client.requests.get", get)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "tok")
    assert bedrock.list_mantle_models("us-east-2", "/openai/v1") == ["a", "b"]
    assert get.mock_calls == [
        mock.call(
            url="https://bedrock-mantle.us-east-2.api.aws/openai/v1/models",
            headers={"Authorization": "Bearer tok"},
            timeout=60,
        ),
        mock.call().raise_for_status(),
        mock.call().json(),
    ]


@pytest.mark.parametrize(
    "list_models",
    [
        bedrock.list_models,
        functools.partial(bedrock.list_mantle_models, "us-east-2"),
        ec2.list_models,
    ],
)
def test_a_listing_without_data_is_an_error_and_an_empty_one_is_not(
    monkeypatch, list_models
):
    replies = [{"data": []}, {"error": {"message": "denied"}}]
    monkeypatch.setattr(
        "smolbench.serving.client.metadata_get",
        lambda url, key, **kw: replies.pop(0),
    )
    for name in ("AWS_BEARER_TOKEN_BEDROCK", "EC2_VLLM_API_KEY"):
        monkeypatch.setenv(name, "tok")
    monkeypatch.setenv("EC2_INFERENCE_BASE_URL", "http://box/v1")
    assert list_models() == []
    with pytest.raises(
        RuntimeError, match="/models returned no 'data' list: .*denied"
    ):
        list_models()
