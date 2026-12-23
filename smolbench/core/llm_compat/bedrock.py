"""Interface with AWS-hosted models through an OpenAI-compatible endpoint.

Configures ``smolbench.core.llm_compat.client`` with AWS endpoint and auth
resolution. The default is Bedrock's bedrock-mantle Chat Completions endpoint
(broad catalog; see ``list_models``). Anthropic models are not reachable there
(Bedrock serves them over the Messages API), and the bedrock-runtime OpenAI
surface (an override; see ``_base_url``) serves only gpt-oss.

Environment variables:
    AWS_REGION: Region hosting the models (default ``"us-east-1"``).
    AWS_BEARER_TOKEN_BEDROCK: Long-lived Bedrock API key.
    INFERENCE_PROVIDER: Set to ``"aws"`` to route ``smolbench.core.llm_compat.provider``
        here.
    AWS_INFERENCE_BASE_URL: Optional alternative OpenAI-compatible base URL.
    AWS_INFERENCE_API_KEY: Optional bearer token that takes precedence over
        ``AWS_BEARER_TOKEN_BEDROCK``.
    AWS_INFERENCE_BODY_MODEL: Optional ``model`` field sent instead of the
        caller's model id.
    AWS_BEDROCK_MAX_PARALLEL_REQUESTS: Optional ``evaluate`` fan-out (default 8).
    AWS_BEDROCK_INFO: Optional flag for verbose logging.
    AWS_BEDROCK_INFO_RESPONSE: Optional flag for verbose response logging.
    AWS_BEDROCK_CONTEXT_LENGTH: Optional token guard override.

All environment configuration is read at call time, so refreshing
``AWS_INFERENCE_API_KEY`` takes effect on the next request. Inference is pure
HTTP and requires no AWS SDK.
"""

import os
from typing import Tuple

from smolbench.core.llm_compat.client import ChatClient, metadata_get

AWS_BEDROCK_RETRY_BACKOFF_SECONDS: int = 60
# Default bedrock-mantle base URL, a format template so ``region`` resolves at
# CALL time (``_region()``), per the inference path's call-time env policy.
AWS_BEDROCK_DEFAULT_BASE_URL_TEMPLATE: str = "https://bedrock-mantle.{region}.api.aws/v1"
# Fallback context window (tokens) when ``AWS_BEDROCK_CONTEXT_LENGTH`` is
# unset. Bedrock's OpenAI-compatible endpoints don't expose per-model context
# windows, so this is a conservative soft default.
AWS_BEDROCK_DEFAULT_CONTEXT_LENGTH: int = 200000


def _region() -> str:
    """Return ``AWS_REGION`` (the region hosting the models), else ``"us-east-1"``."""
    return os.getenv("AWS_REGION", "us-east-1")


def _base_url() -> str:
    """Return the base URL up to (excluding) ``/chat/completions``, with no trailing slash.

    Uses ``AWS_INFERENCE_BASE_URL`` if set (for example bedrock-runtime's OpenAI
    surface ``https://bedrock-runtime.<region>.amazonaws.com/openai/v1``,
    gpt-oss only); otherwise formats the bedrock-mantle default with
    ``_region()``.
    """
    return os.getenv(
        "AWS_INFERENCE_BASE_URL",
        AWS_BEDROCK_DEFAULT_BASE_URL_TEMPLATE.format(region=_region()),
    ).rstrip("/")


def _api_key() -> str:
    """Return the bearer token, preferring ``AWS_INFERENCE_API_KEY``.

    Falls back to ``AWS_BEARER_TOKEN_BEDROCK``, then ``""``. Resolved at call
    time.
    """
    return os.getenv("AWS_INFERENCE_API_KEY") or os.getenv("AWS_BEARER_TOKEN_BEDROCK", "")


def _connection(model: str) -> Tuple[str, str]:
    """Return ``(chat-completions URL, bearer token)``; the model is selected in the body."""
    return f"{_base_url()}/chat/completions", _api_key()


def get_model_context_length(model: str) -> int:
    """Return the context window (tokens) used to guard ``usage.total_tokens``.

    Reads ``AWS_BEDROCK_CONTEXT_LENGTH`` at call time, falling back to
    ``AWS_BEDROCK_DEFAULT_CONTEXT_LENGTH``. One endpoint-wide value suffices
    because callers use it only as a soft post-hoc guard, and AWS's
    OpenAI-compatible endpoints do not expose per-model context windows.

    Args:
        model: Unused; kept for parity with other providers' signatures.
    """
    return int(os.getenv("AWS_BEDROCK_CONTEXT_LENGTH", str(AWS_BEDROCK_DEFAULT_CONTEXT_LENGTH)))


def list_models(model: str = "") -> list[str]:
    """List model ids from the configured endpoint's ``GET /models`` response.

    Works on bedrock-mantle. The bedrock-runtime OpenAI surface returns 404 for
    ``GET /models``; use ``aws bedrock list-foundation-models`` there instead.

    Args:
        model: Unused; kept for parity with the EC2 provider.
    """
    response = metadata_get(f"{_base_url()}/models", _api_key(), check_status=True)
    return [m["id"] for m in response.get("data", [])]


_CLIENT = ChatClient(
    name="AWS",
    env_prefix="AWS_BEDROCK",
    connection=_connection,
    context_length=get_model_context_length,
    body_model=lambda model: os.getenv("AWS_INFERENCE_BODY_MODEL", model),
    retry_backoff_s=AWS_BEDROCK_RETRY_BACKOFF_SECONDS,
)

# The provider-facing API; see ChatClient.complete/evaluate.
complete = _CLIENT.complete
evaluate = _CLIENT.evaluate
