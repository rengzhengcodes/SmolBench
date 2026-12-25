"""The Bedrock adapter: Converse requests and answers, and calls bound to one bedrock-mantle path."""
import pytest

from smolbench.serving import bedrock
from tests.fakes import FakeAws


def test_bedrock_converse_separates_reasoning_and_maps_stop_reasons():
    effort = {"reasoning_effort": "high"}
    args = {"max_tokens": 2048, "temperature": 0.7, "extra_fields": effort}
    deltas = [{"reasoningContent": {"text": "thinking "}}, {"reasoningContent": {"text": "more"}},
              {"text": "derive a(c) from b(c)\n"}, {"text": "derive g(c) from a(c)"}]
    events = [{"contentBlockDelta": {"delta": delta}} for delta in deltas]
    events.append({"messageStop": {"stopReason": "max_tokens"}})
    events.append({"metadata": {"usage": {"inputTokens": 5, "outputTokens": 100, "totalTokens": 105}}})
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "us-east-2").complete("prompt", "m", 0, system="sys", extra_args=args)
    assert result.reasoning == "thinking more"
    assert result.content == "derive a(c) from b(c)\nderive g(c) from a(c)"
    assert result.finish_reason == "length"
    assert result.completion_tokens == 100 and result.prompt_tokens == 5
    request = fake.sent("converse_stream")[0]
    assert request["additionalModelRequestFields"] == effort
    assert request["inferenceConfig"] == {"maxTokens": 2048, "temperature": 0.7}
    assert request["system"] == [{"text": "sys"}]
    assert request["messages"][0]["content"] == [{"text": "prompt"}]
    events = [{"contentBlockDelta": {"delta": {"text": "x"}}}, {"messageStop": {"stopReason": "end_turn"}}]
    fake = FakeAws(replies={"converse_stream": {"stream": events}})
    result = bedrock.BedrockClient(fake, "r").complete(
        "p", "m", 0, system="s", extra_args=args | {"extra_fields": None})
    assert result.finish_reason == "stop" and result.reasoning is None
    assert "additionalModelRequestFields" not in fake.sent("converse_stream")[0]


def test_a_bound_mantle_client_ignores_the_provider_overrides(stub_server, monkeypatch):
    """The Horn runs name their endpoint: a leftover override must not redirect or re-key them."""
    monkeypatch.setattr(bedrock, "MANTLE_URL", stub_server.base_url.removesuffix("/v1") + "/{region}{path}")
    for name in ("AWS_INFERENCE_BASE_URL", "AWS_INFERENCE_API_KEY", "AWS_INFERENCE_BODY_MODEL"):
        monkeypatch.setenv(name, "http://127.0.0.1:1/other")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "tok")
    client = bedrock.mantle_client(bedrock.mantle_url("us-east-2", "/openai/v1"), name="n", env_prefix="BOUND_TEST",
                                   context_length=10, retry_backoff_s=0, read_timeout_s=5)
    client.complete("p", "served-id", 1)
    (request,) = stub_server.requests
    assert request["path"] == "/us-east-2/openai/v1/chat/completions" and request["body"]["model"] == "served-id"
    assert request["headers"]["Authorization"] == "Bearer tok"
    # A missing token is an error, not an empty bearer, and no other key stands in for it.
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK")
    for call in (lambda: client.complete("p", "m", 1), lambda: bedrock.list_mantle_models("us-east-2")):
        with pytest.raises(KeyError, match="AWS_BEARER_TOKEN_BEDROCK"):
            call()
    assert len(stub_server.requests) == 1


def test_mantle_models_are_listed_on_the_named_path(monkeypatch):
    calls = []

    class Response:
        raise_for_status = staticmethod(lambda: calls.append("checked"))
        json = staticmethod(lambda: {"data": [{"id": "a"}, {"id": "b"}]})

    monkeypatch.setattr("smolbench.serving.client.requests.get", lambda url, **kw: calls.append((url, kw)) or Response)
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "tok")
    assert bedrock.list_mantle_models("us-east-2", "/openai/v1") == ["a", "b"]
    assert calls == [("https://bedrock-mantle.us-east-2.api.aws/openai/v1/models",
                      {"headers": {"Authorization": "Bearer tok"}, "timeout": 60}), "checked"]
