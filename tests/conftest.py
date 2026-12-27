"""Shared offline OpenAI-stub, tokenizer, and optional S3 fixtures."""

import json
import math
import os
import re
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from smolbench.hosting import lifecycle as ec2
from smolbench.serving import bedrock
from smolbench.serving import provider
from smolbench.serving.tokenization import Tokenizer
from smolbench.storage import s3
from tests._paths import load_by_path
from tests.fakes import FakeAws, attention_replay, graded_marks, raiser


def import_run_study(
    name: str, env: dict[str, str] | None = None
) -> tuple[ModuleType | None, BaseException | None, dict[str, str]]:
    """Import the induction driver under an isolated environment.

    Args:
        name: Temporary module name used for the isolated import.
        env: Environment overrides applied while importing the module.

    Returns:
        The imported module, the captured exception and the resulting
        environment. The module or the exception is None.
    """
    module, exc = None, None
    with patch.dict(os.environ, env or {}):
        try:
            module = load_by_path("notebooks/induction/run_study.py", name)
        # The driver runs whole here and can raise anything, SystemExit
        # included; the caller gets the exception back and asserts on it.
        except BaseException as err:  # pylint: disable=broad-exception-caught
            exc = err
        sys.modules.pop(name, None)
        return module, exc, dict(os.environ)


class _StubHandler(BaseHTTPRequestHandler):
    """Record each request and send what ``server.reply`` answers."""

    def _reply(self, obj: Any, code: int) -> None:
        """Write a JSON response body."""
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_sse(self, obj: Any) -> None:
        """Emit character-level SSE frames."""
        message = (obj.get("choices") or [{}])[0].get("message") or {}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def frame(chunk: Any) -> None:
            """Write one server-sent event frame."""
            # Raw UTF-8, as real servers send it; the header above names no
            # charset.
            self.wfile.write(
                f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
            )

        model = obj.get("model", "stub-model")
        for key in ("reasoning_content", "reasoning", "content"):
            for ch in message.get(key) or "":
                frame({"model": model, "choices": [{"delta": {key: ch}}]})
        finish = (obj.get("choices") or [{}])[0].get("finish_reason", "stop")
        frame({"choices": [{"delta": {}, "finish_reason": finish}]})
        if obj.get("usage") is not None:
            frame({"choices": [], "usage": obj["usage"]})
        self.wfile.write(b"data: [DONE]\n\n")

    # http.server looks the handlers up by these names.
    def do_POST(self) -> None:  # pylint: disable=invalid-name
        """Answer a chat completion (POST) or a metadata request (GET)."""
        body = None
        if self.command == "POST":
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
        # Keep headers for authentication and routing checks.
        self.server.requests.append(
            {"path": self.path, "body": body, "headers": dict(self.headers)}
        )
        code, obj = self.server.reply(body)
        if code == 200 and body and body.get("stream"):
            self._reply_sse(obj)
        else:
            self._reply(obj, code)

    do_GET = do_POST  # pylint: disable=invalid-name

    def log_message(self, *args: Any) -> None:
        """Suppress request logging in test servers."""
        return None


class StubServer(ThreadingHTTPServer):
    """OpenAI-compatible response stub."""

    def __init__(self):
        """Initialize the scripted response server."""
        super().__init__(("127.0.0.1", 0), _StubHandler)
        self.requests: list = []
        self._responses: list = []
        self.default_response = chat_completion("42")

    def reply(self, body: Any) -> tuple[int, Any]:
        """Status and answer to a body (None for a GET); tests replace this."""
        if body is None:
            return 200, {"data": [{"id": "stub-model"}]}
        return 200, self.next_response()

    def queue_response(self, obj: Any) -> None:
        """Queue a response for the next request."""
        self._responses.append(obj)

    def next_response(self) -> Any:
        """Return the queued response or the default."""
        return (
            self._responses.pop(0) if self._responses else self.default_response
        )

    @property
    def base_url(self) -> str:
        """Return the server's OpenAI-compatible base URL."""
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


def chat_completion(
    content: Any,
    reasoning_content: Any = None,
    reasoning: Any = None,
    usage: Any = ...,
) -> dict[str, Any]:
    """Build a chat-completions response."""
    message = {"content": content}
    if reasoning_content is not None:
        message["reasoning_content"] = reasoning_content
    if reasoning is not None:
        message["reasoning"] = reasoning
    body = {"choices": [{"message": message}]}
    # Ellipsis means default usage; None omits it.
    if usage is ...:
        usage = {"total_tokens": 10}
    if usage is not None:
        body["usage"] = usage
    return body


# Deterministic tokenizer stubs.


class StubTokenizer(Tokenizer):
    """Tokenizer whose whitespace runs merge for padding tests.

    A variant with other token costs overrides ``word_chars`` or ``space_cost``.
    """

    name = "stub"
    word_chars = 4  # characters per word token
    calls = 0  # how often this instance was asked to count

    def count(self, text: str) -> int:
        """Return the stub token count and add one to ``calls``."""
        self.calls += 1
        words, runs = re.findall(r"\S+", text), re.findall(r"\s+", text)
        tokens = sum(math.ceil(len(word) / self.word_chars) for word in words)
        return tokens + sum(map(self.space_cost, runs))

    def space_cost(self, run: str) -> int:
        """Return the token count of one whitespace run."""
        if len(set(run)) == 1 and len(run) > 8:
            return 1  # BPE-style run merge
        return math.ceil(len(run) / 2)


class TruncatingTokenizer(StubTokenizer):
    """Tokenizer with a hard cap for saturation tests."""

    name = "truncating-512"

    def __init__(self, cap: int = 512):
        """Initialize the capped tokenizer."""
        super().__init__()
        self.cap = cap

    def count(self, text: str) -> int:
        """Return the capped token count."""
        return min(super().count(text), self.cap)


class MergeEverythingTokenizer(StubTokenizer):
    """Tokenizer with fully merged whitespace for rejection tests."""

    name = "merge-everything"

    def space_cost(self, run: str) -> int:
        """Return one token for a run of any length."""
        return 1


@pytest.fixture(autouse=True)
def no_results_bucket_in_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep every test on the local store unless it names a bucket itself.

    The operator's shell or a ``keys.env`` can name the append-only results
    bucket.
    """
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3", raising=False)


@pytest.fixture(autouse=True)
def no_real_aws_in_ablation_tests(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail a test under ``tests/ablations`` that would build a real AWS client.

    The ablation code writes to an append-only bucket, and a test run can
    happen while the operator's credentials are valid. A test that needs S3
    replaces ``storage.s3.fresh_client`` or passes its own client factory;
    fixtures requested by the test run after this one. A client built under the
    fake key ``AKIDEXAMPLE`` is allowed: it can only sign.
    """
    if "ablations" not in request.node.path.parts:
        return
    # Late: only the ablation tests load boto3 and botocore.session here, after
    # the early return above.
    import boto3  # pylint: disable=import-outside-toplevel
    import botocore.session  # pylint: disable=import-outside-toplevel

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "an ablation test tried to build a real AWS client: "
            f"{args} {kwargs}"
        )

    real_create = botocore.session.Session.create_client

    def create_client(self: Any, *args: Any, **kwargs: Any) -> Any:
        # A test that sets the documentation's fake key signs offline and can
        # reach nothing.
        if os.environ.get("AWS_ACCESS_KEY_ID") == "AKIDEXAMPLE":
            return real_create(self, *args, **kwargs)
        return refuse(self, *args, **kwargs)

    monkeypatch.setattr(s3, "fresh_client", refuse)
    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(
        botocore.session.Session, "create_client", create_client
    )


@pytest.fixture(name="stub_server")
def fixture_stub_server() -> Iterator[StubServer]:
    """Start and stop the shared stub server."""
    server = StubServer()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    yield server
    server.shutdown()
    thread.join(timeout=5)


#: What a routed call sets in the environment and must take back out.
ROUTED_ENV = (
    "INFERENCE_PROVIDER",
    "AWS_INFERENCE_BASE_URL",
    "AWS_INFERENCE_BODY_MODEL",
    "AWS_BEDROCK_STREAM_COMPLETIONS",
    "HORN_STREAM_COMPLETIONS",
)


@pytest.fixture(name="mantle")
def fixture_mantle(stub_server, monkeypatch):
    """Point every mantle URL at the stub, keeping the per-model path."""
    monkeypatch.setattr(
        bedrock,
        "MANTLE_URL",
        stub_server.base_url.removesuffix("/v1") + "{path}",
    )
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "tok")
    for name in ROUTED_ENV:
        monkeypatch.delenv(name, raising=False)
    return stub_server


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    """Route ``storage.s3.fresh_client`` to an in-memory, append-only bucket."""
    client = FakeAws(append_only=True)
    monkeypatch.setattr(s3, "fresh_client", client.fresh)
    return client


@pytest.fixture
def evaluated(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int, dict]]:
    """Every faked ``evaluate`` call as ``(seed, quiz size, set kwargs)``."""
    calls = []

    def evaluate(quiz, model, seed, **kwargs):
        calls.append(
            (
                seed,
                len(quiz),
                {k: v for k, v in kwargs.items() if v is not None},
            )
        )
        return graded_marks(quiz, model)

    monkeypatch.setattr(provider, "evaluate", evaluate)
    return calls


@pytest.fixture(scope="module")
def run_study() -> ModuleType:
    """The induction driver, imported once per test file.

    It is imported without leaking its environment.
    """
    module, exc, _ = import_run_study("induction_run_study")
    assert exc is None, exc
    assert isinstance(module, ModuleType)
    return module


@pytest.fixture
def no_ec2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every way of reaching EC2 or a real AWS client fail the test.

    ``audit_existing`` needs only the static tables of ``serving/vllm.py`` and
    ``hosting/instances.py``; what must never happen is a call that
    provisions, serves, talks to or terminates a box, or builds a real client.
    """
    refuse = raiser(
        AssertionError("audit_existing reached EC2 or built a real AWS client")
    )
    for name in (
        "provision_spot_instance",
        "serve_model",
        "shutdown_instance",
        "attn_start",
        "attn_status",
        "attn_full_status",
        "agent_status",
    ):
        monkeypatch.setattr(ec2, name, refuse)
    monkeypatch.setattr(attention_replay(), "_default_s3_factory", refuse)
    monkeypatch.setattr("boto3.session.Session", refuse)
