"""Share an OpenAI-compatible Chat Completions client across providers.

Reasoning uses either server channel or a ``<think>`` block so scoring sees
only answers. Missing usage and metadata are tolerated; missing message
content is a broken successful response, not a retryable one.
"""

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

import requests
from joblib import Parallel, delayed

from smolbench.common import Mark, Marks, Quiz
from smolbench.common.quiz import COMPLIANT

#: Metadata calls are small; completions need separate long read timeouts.
METADATA_TIMEOUT_S: int = 120


def metadata_get(
    url: str,
    api_key: str,
    *,
    check_status: bool,
    timeout_s: int = METADATA_TIMEOUT_S,
) -> Any:
    """Return a bearer-authenticated metadata GET's parsed JSON response body.

    Args:
        url: Metadata endpoint URL.
        api_key: Bearer token for the request.
        check_status: When True, raise before parsing (``model_ids``).
        timeout_s: Connect and read timeout, in seconds.

    Raises:
        requests.exceptions.HTTPError: On 4xx/5xx when ``check_status`` is True.
        requests.exceptions.RequestException: On connection-level failure.
        requests.exceptions.JSONDecodeError: On non-JSON body, even on a 2xx.
    """
    response = requests.get(
        url=url,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=timeout_s,
    )
    if check_status:
        response.raise_for_status()
    return response.json()


def model_ids(
    base_url: str, api_key: str, *, timeout_s: int = METADATA_TIMEOUT_S
) -> list[str]:
    """Return the ``data[].id`` values of ``GET {base_url}/models``.

    Raises:
        requests.exceptions.RequestException: As ``metadata_get`` does.
        RuntimeError: When the reply has no ``data`` key, such as an error
            object sent with status 200. An empty list means no models.
    """
    url = f"{base_url}/models"
    listing = metadata_get(url, api_key, check_status=True, timeout_s=timeout_s)
    models = listing.get("data")
    # A null ``data`` stays a TypeError: ``serve_model`` swaps the model on a
    # RuntimeError.
    if "data" not in listing:
        raise RuntimeError(
            f"GET {url} returned no 'data' list: {str(listing)[:200]}"
        )
    return [m["id"] for m in models]


def collect_stream(response: requests.Response) -> dict[str, Any]:
    """Reassemble SSE into the non-streamed response shape.

    Streaming keeps long generations from being dropped during a quiet socket.

    Args:
        response: An open ``requests.post(..., stream=True)`` response.

    Returns:
        Parsed stream containing choices, token usage, and reported model.

    Raises:
        requests.exceptions.ChunkedEncodingError: On a non-UTF-8 SSE line,
            malformed SSE chunk, or stream ending without ``[DONE]`` or
            ``finish_reason``.
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    finish_reason: Optional[str] = None
    usage: dict[str, Any] = {}
    reported_model: Optional[str] = None

    # Lines are read as bytes and decoded here, for two reasons. SSE is UTF-8 by
    # definition, but ``requests`` reads a ``text/event-stream`` response that
    # names no charset as ISO-8859-1, which corrupts every non-ASCII character.
    # And a decoded stream is split with ``str.splitlines``, which also breaks
    # at U+2028, U+2029 and U+0085 inside a JSON string.
    for raw in response.iter_lines():
        if not raw:
            continue
        try:
            line = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        except UnicodeDecodeError as err:
            raise requests.exceptions.ChunkedEncodingError(
                f"SSE line is not UTF-8: {raw[:200]!r}"
            ) from err
        if not line.startswith("data:"):
            continue  # SSE comment/keepalive line
        payload = line[len("data:") :].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError as err:
            # Preserve retry handling shared with truncated non-streamed bodies.
            raise requests.exceptions.ChunkedEncodingError(
                f"malformed SSE chunk: {payload[:200]!r}"
            ) from err
        reported_model = chunk.get("model") or reported_model
        # Usage-only final chunks have no choices.
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content_parts.append(delta["content"])
            reasoning_delta = delta.get("reasoning_content") or delta.get(
                "reasoning"
            )
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
            finish_reason = choice.get("finish_reason") or finish_reason
    else:
        # No [DONE]: a clean intermediary close must not grade a partial answer.
        if finish_reason is None:
            raise requests.exceptions.ChunkedEncodingError(
                "SSE stream ended without [DONE] or a finish_reason; body is "
                "incomplete"
            )

    # None matches vLLM's reasoning-only non-streamed response.
    message: dict[str, Any] = {"content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    return {
        "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": usage,
        "model": reported_model,
    }


def grade(
    quiz: Quiz,
    responses: list[tuple[str, Optional[str]]],
    model: str,
    log_invalid: bool = False,
) -> Marks:
    """Return graded ``Marks`` of ``(content, reasoning)`` pairs in quiz order.

    Compliance is preserved independently of score so malformed correct answers
    remain visible.

    Args:
        quiz: Questions whose responses are graded.
        responses: Content and reasoning pairs in quiz order.
        model: Model label stored on the returned ``Marks``.
        log_invalid: Log unparseable responses at INFO.

    Raises:
        ValueError: If ``quiz`` and ``responses`` differ in length.
    """
    # Late, so that a teardown, which imports this module, never needs the
    # parser.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.common.parsing import parse_for

    mark_list: list[Mark] = []
    for q, (raw, reasoning) in zip(quiz, responses, strict=True):
        score: Optional[int] = None
        try:
            parsed = parse_for(q, raw)
        # Any parser error is recorded as "parser-error" on its own mark, so
        # that one response never loses the other answers of an expensive run.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "grade: parser raised on a response, marking invalid: %s: %s",
                type(exc).__name__,
                exc,
            )
            compliance = "parser-error"
        else:
            value, compliance = parsed.value, parsed.violation
            if value is not None:
                # Avoid treating a future falsy violation label as compliant.
                compliance = COMPLIANT if compliance is None else compliance
                score = int(q.score(value))
            elif log_invalid:
                logging.info(
                    "unparseable response (%s): %r", compliance, raw[:120]
                )
        mark_list.append(
            Mark(
                query=q.prompt,
                answer=q.answer,
                response=raw,
                reasoning=reasoning,
                score=score,
                compliance=compliance,
            )
        )
    return Marks(model=model, marks=tuple(mark_list))


def _render_progress(done: int, total: int, model: str) -> None:
    """Render the completion progress bar."""
    filled: int = 30 if total == 0 else int(30 * done / total)
    filled_bar: str = "#" * filled + "-" * (30 - filled)
    pct: float = 100.0 if total == 0 else 100.0 * done / total
    end: str = "\n" if done >= total else ""
    print(
        f"\r{model}: [{filled_bar}] {done}/{total} prompted ({pct:3.0f}%)",
        end=end,
        flush=True,
    )


@dataclass(frozen=True)
class ChatResult:
    """Hold a complete chat response; missing usage metadata is normal."""

    #: Message content; empty for null content.
    content: str
    #: Server reasoning or client-split ``<think>`` text.
    reasoning: Optional[str]
    #: Prompt tokens; 0 when absent.
    prompt_tokens: int
    #: Completion tokens; 0 when absent.
    completion_tokens: int
    #: Cached prompt tokens; 0 when absent.
    cached_prompt_tokens: int
    #: Total tokens; None skips the context guard.
    total_tokens: Optional[int]
    #: Reported model or requested model.
    model: str
    #: Finish reason, if reported.
    finish_reason: Optional[str]


@dataclass(frozen=True)
class ChatClient:
    """Represent an OpenAI-compatible endpoint family.

    Resolve provider callables per request so refreshed endpoints take effect.
    """

    #: Log-line prefix.
    name: str
    #: Prefix for call-time configuration.
    env_prefix: str
    #: Model URL and token, resolved per attempt for moving endpoints.
    connection: Callable[[str], tuple[str, str]]
    #: Model context window.
    context_length: Callable[[str], int]
    #: Request-body model id; by default the caller-facing id.
    body_model: Callable[[str], str] = lambda model: model
    #: Provider system prompt, keeping user prompts byte-identical; none by
    #: default.
    system_prompt: Callable[[str], Optional[str]] = lambda model: None
    #: Retry delay.
    retry_backoff_s: int = 60
    #: Short connect timeout so dead endpoints retry promptly.
    connect_timeout_s: float = 10.0
    #: Default read timeout; long generations may override it.
    read_timeout_s: int = 120
    #: Consecutive ConnectionError cap for vanish-prone endpoints; ReadTimeout
    #: and HTTP errors never count.
    max_connection_failures: Optional[int] = None
    #: Diagnosis hook for an unreachable endpoint.
    on_unreachable: Optional[Callable[[Exception], None]] = None

    def env_flag(self, suffix: str) -> bool:
        """Read a call-time boolean environment flag ``{env_prefix}_{suffix}``.

        Defaults to ``False`` when unset.

        Raises:
            ValueError: If the variable value is not a recognized boolean token.
        """
        var = f"{self.env_prefix}_{suffix}"
        raw = os.getenv(var, "0").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("", "0", "false", "no", "off"):
            return False
        raise ValueError(
            f"{var}={raw!r} is not a boolean flag "
            "(use 1/0/true/false/yes/no/on/off)"
        )

    def default_max_parallel(self) -> int:
        return int(os.getenv(f"{self.env_prefix}_MAX_PARALLEL_REQUESTS", "8"))

    def complete(
        self,
        prompt: str,
        model: str,
        seed: int,
        *,
        system: Optional[str] = None,
        context_length: int = 0,
        extra_args: Optional[dict[str, Any]] = None,
        request_timeout: Optional[int] = None,
        max_retries: Optional[int] = None,
    ) -> ChatResult:
        """Return the full chat-completion result of querying a model.

        Extra arguments cannot override the seed or streaming keys. Reads
        ``{env_prefix}_STREAM_COMPLETIONS``, ``{env_prefix}_INFO``, and
        ``{env_prefix}_INFO_RESPONSE``.

        Args:
            prompt: User prompt to send.
            model: Model to query.
            seed: Decoding seed, sent with every request.
            system: Extra system message, placed after the provider system
                prompt.
            context_length: Token budget used to warn when ``total_tokens``
                exceeds the limit or is omitted.
            extra_args: Extra request fields merged before protected seed and
                stream keys.
            request_timeout: Per-request read timeout in seconds, overriding
                ``read_timeout_s``.
            max_retries: Cap on retryable failures (HTTP 429/5xx or other
                ``RequestException`` failures, including timeouts and connection
                errors).

        Raises:
            requests.exceptions.RequestException: On a malformed URL, on a
                non-retryable HTTP error (4xx other than 429), or when
                ``max_retries`` is exhausted.
            RuntimeError: When ``max_connection_failures`` consecutive
                ``ConnectionError`` failures occur.
        """
        sys_prompt = self.system_prompt(model)
        messages: list[dict[str, str]] = []
        if sys_prompt:
            messages.append({"role": "system", "content": sys_prompt})
        if system:
            # Provider instructions must precede caller instructions.
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        # Per-lane streaming preserves existing non-streamed rows.
        stream: bool = self.env_flag("STREAM_COMPLETIONS")

        attempt: int = 0
        connection_failures: int = 0
        while True:
            attempt += 1
            # Re-resolve moving endpoints each attempt.
            url, token = self.connection(model)
            try:
                # Always release streamed sockets.
                with requests.post(
                    url=url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    json=(
                        {"model": self.body_model(model), "messages": messages}
                        | (extra_args or {})
                        # Preserve seed and streamed usage over caller
                        # additions.
                        | {"seed": seed}
                        | (
                            {
                                "stream": True,
                                "stream_options": {"include_usage": True},
                            }
                            if stream
                            else {}
                        )
                    ),
                    timeout=(
                        self.connect_timeout_s,
                        (
                            self.read_timeout_s
                            if request_timeout is None
                            else request_timeout
                        ),
                    ),
                    stream=stream,
                ) as response:
                    # A response proves the endpoint is reachable.
                    connection_failures = 0

                    if not response.ok:
                        # Retain actionable error bodies and retry status.
                        raise requests.exceptions.HTTPError(
                            f"{response.status_code} {response.reason} for url "
                            f"{response.url}: {response.text[:1000]}",
                            response=response,
                        )
                    body = (
                        collect_stream(response) if stream else response.json()
                    )
                if self.env_flag("INFO") and self.env_flag("INFO_RESPONSE"):
                    logging.info(body)

                choice = body["choices"][0]
                msg = choice["message"]
                # Usage is absent from some containers.
                usage = body.get("usage") or {}
                total_tokens: Optional[int] = usage.get("total_tokens")

                # A null content still keeps the reasoning of a cap-hit
                # response.
                content = msg["content"] or ""
                reasoning = msg.get("reasoning_content") or msg.get("reasoning")
                if reasoning is None and "</think>" in content:
                    # Score only the answer when no reasoning channel exists.
                    reasoning, _, content = content.partition("</think>")
                    reasoning = reasoning.removeprefix("<think>").strip()
                    content = content.lstrip()
                # Paid responses still return for grading after a guard warning.
                if msg["content"] is None:
                    logging.warning("Body returned none value: \n%s", body)
                elif total_tokens is None:
                    if context_length:
                        logging.warning(
                            "%s: response omitted usage.total_tokens; "
                            "context-length guard (%s) unenforceable -- a "
                            "window-truncated response would grade as a wrong "
                            "answer",
                            self.name,
                            context_length,
                        )
                elif context_length and total_tokens > context_length:
                    logging.warning(
                        "Response:\n%s\n was %s > %s",
                        body,
                        total_tokens,
                        context_length,
                    )
                elif self.env_flag("INFO"):
                    logging.info(
                        "Response:\n%s\n was %s <= %s",
                        body,
                        total_tokens,
                        context_length,
                    )
                return ChatResult(
                    content=content,
                    reasoning=reasoning,
                    prompt_tokens=int(usage.get("prompt_tokens") or 0),
                    completion_tokens=int(usage.get("completion_tokens") or 0),
                    cached_prompt_tokens=int(
                        (usage.get("prompt_tokens_details") or {}).get(
                            "cached_tokens"
                        )
                        or 0
                    ),
                    total_tokens=total_tokens,
                    model=body.get("model") or model,
                    finish_reason=choice.get("finish_reason"),
                )

            except (
                requests.exceptions.MissingSchema,
                requests.exceptions.InvalidSchema,
                requests.exceptions.InvalidURL,
            ):
                raise  # No retry repairs a malformed URL.
            except requests.exceptions.RequestException as err:
                # Retry 429, 5xx and non-HTTP failures; other HTTP errors are
                # permanent.
                if (
                    isinstance(err, requests.exceptions.HTTPError)
                    and err.response is not None
                ):
                    status = err.response.status_code
                    if status != 429 and not 500 <= status < 600:
                        raise
                # ReadTimeouts may be slow generation, not endpoint loss.
                cap = self.max_connection_failures
                lost = cap is not None and isinstance(
                    err, requests.exceptions.ConnectionError
                )
                connection_failures += lost
                unreachable = lost and connection_failures >= cap
                if unreachable or (
                    max_retries is not None and attempt >= max_retries
                ):
                    # Diagnose first: the hook may raise a more exact error.
                    if lost and self.on_unreachable is not None:
                        self.on_unreachable(err)
                    if unreachable:
                        raise RuntimeError(
                            f"{self.name} endpoint unreachable after "
                            f"{self.max_connection_failures} consecutive "
                            "connection failures."
                        ) from err
                    raise
                logging.info(
                    "%s request failed on attempt %s: %s. Retrying in %s "
                    "seconds.",
                    self.name,
                    attempt,
                    err,
                    self.retry_backoff_s,
                )
                time.sleep(self.retry_backoff_s)

    def evaluate(
        self,
        quiz: Quiz,
        model: str,
        seed: int,
        extra_args: Optional[dict[str, Any]] = None,
        max_parallel: Optional[int] = None,
        request_timeout: Optional[int] = None,
        show_progress: bool = True,
    ) -> Marks:
        """Evaluate and grade a model on one quiz.

        Args:
            quiz: Questions to evaluate.
            model: Model to query and grade.
            seed: Shared decoding seed.
            extra_args: Forwarded to every ``complete`` call.
            max_parallel: Thread fan-out; defaults to
                ``{env_prefix}_MAX_PARALLEL_REQUESTS`` (8).
            request_timeout: Per-request read timeout in seconds forwarded to
                ``complete``.
            show_progress: Print a live ``N/total prompted`` progress bar.

        Returns:
            Marks for every quiz question in quiz order.

        Raises:
            ValueError: If ``max_parallel`` is given and is below 1.
        """
        ctx_len: int = self.context_length(model)
        total: int = len(quiz)
        if max_parallel is None:
            max_parallel = self.default_max_parallel()
        elif max_parallel < 1:
            raise ValueError(
                f"max_parallel must be at least 1, got {max_parallel}"
            )
        max_workers: int = max(1, min(total, max_parallel))

        def ask(index: int, prompt: str) -> tuple[int, ChatResult]:
            return index, self.complete(
                prompt,
                model,
                seed,
                context_length=ctx_len,
                extra_args=extra_args,
                request_timeout=request_timeout,
            )

        # The index restores quiz order after unordered completion.
        responses: list[Any] = [None] * total
        if show_progress:
            _render_progress(0, total, model)
        stream = Parallel(
            n_jobs=max_workers,
            prefer="threads",
            return_as="generator_unordered",
        )(delayed(ask)(i, q.prompt) for i, q in enumerate(quiz))
        for completed, (index, result) in enumerate(stream, 1):
            responses[index] = (result.content, result.reasoning)
            if show_progress:
                _render_progress(completed, total, model)

        return grade(quiz, responses, model, log_invalid=self.env_flag("INFO"))
