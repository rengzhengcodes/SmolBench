"""Reach models on Amazon Bedrock: the one module that builds Bedrock clients.

Two transports. ``complete``/``evaluate`` and ``mantle_client`` use an
OpenAI-compatible endpoint; ``converse_client`` uses the Converse API of
``bedrock-runtime``.

OpenAI-compatible: configures ``smolbench.serving.client`` with AWS endpoint and
auth resolution. The default is Bedrock's bedrock-mantle Chat Completions
endpoint (broad catalog; see ``list_models``). Anthropic models are not
reachable there (Bedrock serves them over the Messages API), and the
bedrock-runtime OpenAI surface (an override; see ``_base_url``) serves only
gpt-oss.

Environment variables:
    AWS_REGION: Region hosting the models (default ``"us-east-1"``).
    AWS_BEARER_TOKEN_BEDROCK: Long-lived Bedrock API key.
    INFERENCE_PROVIDER: Set to ``"aws"`` to route ``smolbench.serving.provider``
        here.
    AWS_INFERENCE_BASE_URL: Optional alternative OpenAI-compatible base URL.
    AWS_INFERENCE_API_KEY: Optional bearer token that takes precedence over
        ``AWS_BEARER_TOKEN_BEDROCK``.
    AWS_INFERENCE_BODY_MODEL: Optional ``model`` field sent instead of the
        caller's model id.
    AWS_BEDROCK_MAX_PARALLEL_REQUESTS: Optional ``evaluate`` fan-out
        (default 8).
    AWS_BEDROCK_INFO: Optional flag for verbose logging.
    AWS_BEDROCK_INFO_RESPONSE: Optional flag for verbose response logging.
    AWS_BEDROCK_CONTEXT_LENGTH: Optional token guard override.

All environment configuration is read at call time, so refreshing
``AWS_INFERENCE_API_KEY`` takes effect on the next request. The
OpenAI-compatible path is pure HTTP and requires no AWS SDK;
``converse_client`` imports ``boto3``. Request errors reach the caller
unchanged, as ``botocore`` or ``requests`` raised them.
"""

import os
from typing import Any, Optional

from smolbench.serving.client import ChatClient, ChatResult, model_ids

#: Base URL of a bedrock-mantle path, such as ``/v1`` or ``/openai/v1``.
MANTLE_URL: str = "https://bedrock-mantle.{region}.api.aws{path}"


def _region() -> str:
    """Return ``AWS_REGION``, else ``"us-east-1"``.

    ``AWS_REGION`` is the region hosting the models.
    """
    return os.getenv("AWS_REGION", "us-east-1")


def _base_url() -> str:
    """Return the base URL up to (excluding) ``/chat/completions``.

    The URL has no trailing slash. Uses ``AWS_INFERENCE_BASE_URL`` if set (for
    example bedrock-runtime's OpenAI surface
    ``https://bedrock-runtime.<region>.amazonaws.com/openai/v1``, gpt-oss only);
    otherwise bedrock-mantle's ``/v1`` path in ``_region()``.
    """
    return os.getenv(
        "AWS_INFERENCE_BASE_URL", mantle_url(_region(), "/v1")
    ).rstrip("/")


def _api_key() -> str:
    """Return the bearer token, preferring ``AWS_INFERENCE_API_KEY``.

    Falls back to ``AWS_BEARER_TOKEN_BEDROCK``. Resolved at call time.

    Raises:
        KeyError: If neither variable is set.
    """
    return (
        os.getenv("AWS_INFERENCE_API_KEY")
        or os.environ["AWS_BEARER_TOKEN_BEDROCK"]
    )


def _connection(model: str) -> tuple[str, str]:
    """Return ``(chat-completions URL, bearer token)``.

    The model is selected in the body.
    """
    del model  # Unused: ChatClient.connection calls it with the model.
    return f"{_base_url()}/chat/completions", _api_key()


def get_model_context_length(model: str) -> int:
    """Return the context window (tokens) used to guard ``usage.total_tokens``.

    Reads ``AWS_BEDROCK_CONTEXT_LENGTH`` at call time, falling back to a
    conservative 200000. One endpoint-wide value suffices because callers use it
    only as a soft post-hoc guard, and AWS's OpenAI-compatible endpoints do not
    expose per-model context windows.

    Args:
        model: Unused; kept for parity with other providers' signatures.
    """
    del model  # Unused: ChatClient.context_length calls it with the model.
    return int(os.getenv("AWS_BEDROCK_CONTEXT_LENGTH", "200000"))


def list_models(model: str = "") -> list[str]:
    """List model ids from the configured endpoint's ``GET /models`` response.

    Works on bedrock-mantle. The bedrock-runtime OpenAI surface returns 404 for
    ``GET /models``; use ``aws bedrock list-foundation-models`` there instead.

    Args:
        model: Unused; kept for parity with the EC2 provider.
    """
    del model  # Unused: the signature matches the EC2 provider's.
    return model_ids(_base_url(), _api_key())


_CLIENT = ChatClient(
    name="AWS",
    env_prefix="AWS_BEDROCK",
    connection=_connection,
    context_length=get_model_context_length,
    body_model=lambda model: os.getenv("AWS_INFERENCE_BODY_MODEL", model),
)

# The provider-facing API; see ChatClient.complete/evaluate.
complete = _CLIENT.complete
evaluate = _CLIENT.evaluate


# ------------------------------------------- bedrock-mantle, one path at a time
#
# These take the region and path as arguments and read only
# ``AWS_BEARER_TOKEN_BEDROCK``: a missing token is a ``KeyError``, and the
# ``AWS_INFERENCE_*`` overrides above do not apply.


def mantle_url(region: str, path: str) -> str:
    """Return the base URL of one bedrock-mantle path.

    The URL goes up to ``/chat/completions``.
    """
    return MANTLE_URL.format(region=region, path=path)


def list_mantle_models(region: str, path: str = "/v1") -> list[str]:
    """Return model IDs from ``GET /models`` on one bedrock-mantle path.

    Reads ``AWS_BEARER_TOKEN_BEDROCK`` for the bearer token.
    """
    return model_ids(
        mantle_url(region, path),
        os.environ["AWS_BEARER_TOKEN_BEDROCK"],
        timeout_s=60,
    )


def mantle_client(
    base_url: str,
    *,
    name: str,
    env_prefix: str,
    context_length: int,
    retry_backoff_s: int,
    read_timeout_s: int,
) -> ChatClient:
    """Return a chat client bound to one bedrock-mantle base URL.

    See ``mantle_url`` for the base URL. The bearer token is read from
    ``AWS_BEARER_TOKEN_BEDROCK`` on each attempt. The other arguments are the
    ``ChatClient`` fields of the same names.
    """
    url = f"{base_url}/chat/completions"
    return ChatClient(
        name=name,
        env_prefix=env_prefix,
        connection=lambda _: (url, os.environ["AWS_BEARER_TOKEN_BEDROCK"]),
        context_length=lambda _: context_length,
        retry_backoff_s=retry_backoff_s,
        read_timeout_s=read_timeout_s,
    )


# ----------------------------------------------- Converse API (bedrock-runtime)

_STOP_TO_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
}


class BedrockClient:
    """Converse client for one region.

    It has the signature of `ChatClient.complete`.

    Attributes:
        client: `bedrock-runtime` client whose own config controls timeouts and
            retries.
    """

    def __init__(self, client: Any, region: str) -> None:
        self.client = client
        self.region = region

    def complete(
        self,
        prompt: str,
        model: str,
        seed: int,
        *,
        system: str,
        extra_args: dict,
        context_length: Optional[int] = None,
        request_timeout: Optional[int] = None,
        max_retries: Optional[int] = None,
    ) -> ChatResult:
        """Run one streamed Converse call and collect it into a `ChatResult`.

        Converse ignores `seed`. The last three arguments are accepted for
        parity with `ChatClient.complete` and not used: `client` has its own
        timeouts and retries.

        Args:
            extra_args: Dict with `max_tokens`, `temperature`, and
                `extra_fields` (or None).
        """
        del seed, context_length, request_timeout, max_retries
        kw = {
            "modelId": model,
            "system": [{"text": system}],
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            "inferenceConfig": {
                "maxTokens": extra_args["max_tokens"],
                "temperature": extra_args["temperature"],
            },
        }
        if extra_args["extra_fields"]:
            kw["additionalModelRequestFields"] = extra_args["extra_fields"]
        text: list[str] = []
        reasoning: list[str] = []
        stop = None
        usage: dict = {}
        for ev in self.client.converse_stream(**kw)["stream"]:
            if "contentBlockDelta" in ev:
                d = ev["contentBlockDelta"]["delta"]
                if "text" in d:
                    text.append(d["text"])
                elif "reasoningContent" in d:
                    reasoning.append(d["reasoningContent"].get("text", ""))
            elif "messageStop" in ev:
                stop = ev["messageStop"].get("stopReason")
            elif "metadata" in ev:
                usage = ev["metadata"].get("usage", {})
        return ChatResult(
            content="".join(text),
            reasoning="".join(reasoning) or None,
            prompt_tokens=usage.get("inputTokens", 0),
            completion_tokens=usage.get("outputTokens", 0),
            cached_prompt_tokens=usage.get("cacheReadInputTokens", 0),
            total_tokens=usage.get("totalTokens"),
            model=model,
            finish_reason=_STOP_TO_FINISH.get(stop or "", stop or "unknown"),
        )


def converse_client(
    region: str, read_timeout_s: int, max_attempts: int
) -> BedrockClient:
    """Build a `BedrockClient` for `region`; the SDK retries, in adaptive mode.

    Authenticates with `AWS_BEARER_TOKEN_BEDROCK` when it is set, otherwise with
    the standard AWS credential chain (such as an `aws login` session).
    """
    # Late, so that the OpenAI-compatible path, which is pure HTTP, never
    # loads the AWS SDK.
    import boto3  # pylint: disable=import-outside-toplevel

    # pylint: disable-next=import-outside-toplevel
    from botocore.config import Config

    config = Config(
        read_timeout=read_timeout_s,
        connect_timeout=30,
        retries={"max_attempts": max_attempts, "mode": "adaptive"},
    )
    return BedrockClient(
        boto3.client("bedrock-runtime", region_name=region, config=config),
        region,
    )
