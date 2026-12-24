"""Chat with the vLLM server of the EC2 instance that ``hosting/lifecycle.py`` runs.

Importing this module imports the lifecycle, and both freeze their ``EC2_*`` settings then, so
``serving/provider.py`` imports it at the first call that needs it. The endpoint and its token
are resolved per request. Inference is pure HTTP and needs no AWS SDK.
"""

import functools
import os
from typing import Callable, List, Tuple

from smolbench.hosting import lifecycle
from smolbench.serving.client import ChatClient, metadata_get
from smolbench.serving.vllm import EC2_DEPLOY_SPECS

# evaluate()'s default fan-out is the EC2_MAX_PARALLEL_REQUESTS env var
# (default 8), which the shared ChatClient reads at call time.
# Per-request inference READ timeout, kept generous (and overridable per
# eval) so long CoT generations finish on attempt 1. Retries never re-seed:
# every attempt re-POSTs the byte-identical seeded body (serving.client
# merges ``seed`` after extra_args, so it can never be dropped or varied),
# so a generation longer than the read budget just times out again on each
# attempt -- a short budget censors the top of the CoT-length distribution
# rather than re-rolling it.
EC2_REQUEST_TIMEOUT_SECONDS: int = int(os.getenv("EC2_REQUEST_TIMEOUT_SECONDS", "600"))
# Connect timeout, kept SHORT and SEPARATE from the long read timeout above,
# because requests treats a scalar ``timeout`` as both connect AND read: a
# dead or unreachable box (spot reclaim, IP drift) would then blackhole each
# connect for the full read budget, turning 10 attempts into hours of
# hanging. Failing connects fast trips the connection-failure cap within
# minutes and raises the actionable "endpoint unreachable" error, while a
# genuinely slow generation still gets the full read budget.
EC2_CONNECT_TIMEOUT_SECONDS: float = float(
    os.getenv("EC2_CONNECT_TIMEOUT_SECONDS", "10")
)
EC2_RETRY_BACKOFF_SECONDS: int = int(os.getenv("EC2_RETRY_BACKOFF_SECONDS", "60"))


def get_model_context_length(model: str) -> int:
    """Return the served context window from the spec's ``max_model_len``.

    Models without a deploy spec (or without ``max_model_len``) use
    ``EC2_CONTEXT_LENGTH``.
    """
    spec = EC2_DEPLOY_SPECS.get(model)
    if spec and "max_model_len" in spec:
        return spec["max_model_len"]
    return lifecycle.EC2_CONTEXT_LENGTH


def list_models(model: str = "") -> List[str]:
    """Return the ``data[].id`` values from vLLM's ``GET /v1/models``.

    Args:
        model: Accepted and ignored.
    """
    base, key = lifecycle.endpoint()
    response = metadata_get(f"{base}/models", key, check_status=True)
    return [m["id"] for m in response.get("data", [])]


def _connection(model: str) -> Tuple[str, str]:
    """Return the chat-completions URL and vLLM token from one state snapshot.

    ``ChatClient.connection`` calls this once per request attempt, so a spot
    instance re-provisioned mid-retry-loop is picked up on the next attempt,
    and the URL and token can never come from two different state versions.
    """
    base, key = lifecycle.endpoint()
    return f"{base}/chat/completions", key


_CLIENT = ChatClient(
    name="EC2 endpoint",
    env_prefix="EC2",
    connection=_connection,
    context_length=get_model_context_length,
    # Injecting the spec-level prompt here keeps the notebook's user prompts
    # byte-identical across archetypes.
    system_prompt=lambda model: EC2_DEPLOY_SPECS.get(model, {}).get("system_prompt"),
    retry_backoff_s=EC2_RETRY_BACKOFF_SECONDS,
    # (connect, read): a short connect fails fast on a dead box, a long read
    # covers genuine long CoT generations (see the constants' comments).
    connect_timeout_s=EC2_CONNECT_TIMEOUT_SECONDS,
    read_timeout_s=EC2_REQUEST_TIMEOUT_SECONDS,
    # A self-managed spot endpoint can vanish (interruption, watchdog,
    # caller-IP drift), so unlike managed providers this caps connection-level
    # failures instead of retrying forever against a dead box, and diagnoses
    # the cause (spot reclaim vs. caller-IP drift) in the raised error.
    max_connection_failures=lifecycle.EC2_MAX_CONNECTION_FAILURES,
    on_unreachable=lifecycle.raise_endpoint_unreachable,
)

# The provider-facing API; see ChatClient.complete/evaluate. The
# plain-text <think> splitting that Nemotron-3 and EXAONE need (this study
# serves neither with a server-side reasoning parser) lives in the shared
# client, so every provider handles it identically.
complete = _CLIENT.complete
evaluate = _CLIENT.evaluate

# What ``lifecycle.server_config`` records of this client; both read the environment per call.
default_max_parallel: Callable[[], int] = _CLIENT._default_max_parallel
streams: Callable[[], bool] = functools.partial(_CLIENT._flag, "STREAM_COMPLETIONS")
