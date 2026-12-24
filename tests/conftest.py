"""Shared offline OpenAI-stub, tokenizer, and optional S3 fixtures."""

import importlib.util
import json
import math
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from typing import Any, Iterator

import pytest

from smolbench.serving.tokenization import Tokenizer
from tests._paths import NOTEBOOKS
from tests.fakes import FakeAws, attention_replay, raiser


def import_run_study(
    name: str, env: dict[str, str] | None = None
) -> tuple[ModuleType | None, BaseException | None, dict[str, str]]:
    """Import the induction driver under an isolated environment.

    Parameters
    ----------
    name : str
        Temporary module name used for the isolated import.
    env : dict[str, str] or None, optional
        Environment overrides applied while importing the module.

    Returns
    -------
    tuple[ModuleType or None, BaseException or None, dict[str, str]]
        Imported module, captured exception, and resulting environment.
    """
    saved = dict(os.environ)
    module: ModuleType | None = None
    exc: BaseException | None = None
    try:
        os.environ.update(env or {})
        spec = importlib.util.spec_from_file_location(
            name, NOTEBOOKS / "induction" / "run_study.py"
        )
        if spec is None or spec.loader is None:
            raise ImportError("could not create run_study module spec")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException as err:
            module, exc = None, err
        env_after = dict(os.environ)
    finally:
        os.environ.clear()
        os.environ.update(saved)
        sys.modules.pop(name, None)
    return module, exc, env_after


class _StubHandler(BaseHTTPRequestHandler):
    """Replay scripted responses and record requests."""

    def _reply(self, obj: Any, code: int = 200) -> None:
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
            # Raw UTF-8, as real servers send it; the header above names no charset.
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())

        for key in ("reasoning_content", "reasoning"):
            for ch in message.get(key) or "":
                frame(
                    {
                        "model": obj.get("model", "stub-model"),
                        "choices": [{"delta": {key: ch}}],
                    }
                )
        for ch in message.get("content") or "":
            frame(
                {
                    "model": obj.get("model", "stub-model"),
                    "choices": [{"delta": {"content": ch}}],
                }
            )
        finish = (obj.get("choices") or [{}])[0].get("finish_reason", "stop")
        frame({"choices": [{"delta": {}, "finish_reason": finish}]})
        if obj.get("usage") is not None:
            frame({"choices": [], "usage": obj["usage"]})
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self) -> None:
        """Handle a stub chat-completion POST request."""
        length = int(self.headers.get("Content-Length", "0") or "0")
        payload = json.loads(self.rfile.read(length) or b"{}")
        # Keep headers for authentication and routing checks.
        self.server.requests.append(
            {"path": self.path, "body": payload, "headers": dict(self.headers)}
        )
        response = self.server.next_response()
        if payload.get("stream"):
            self._reply_sse(response)
        else:
            self._reply(response)

    def do_GET(self) -> None:
        """Handle a stub metadata GET request."""
        self.server.requests.append(
            {"path": self.path, "body": None, "headers": dict(self.headers)}
        )
        self._reply({"data": [{"id": "stub-model"}]})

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

    def queue_response(self, obj: Any) -> None:
        """Queue a response for the next request."""
        self._responses.append(obj)

    def next_response(self) -> Any:
        """Return the queued response or the default."""
        return self._responses.pop(0) if self._responses else self.default_response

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

_CHUNK_RE = re.compile(r"\s+|\S+")


class StubTokenizer(Tokenizer):
    """Tokenizer whose whitespace runs merge for padding tests."""

    name = "stub"

    def count(self, text: str) -> int:
        """Return the stub token count."""
        total = 0
        for chunk in _CHUNK_RE.findall(text):
            if chunk.isspace():
                if len(set(chunk)) == 1 and len(chunk) > 8:
                    total += 1  # BPE-style run merge
                else:
                    total += math.ceil(len(chunk) / 2)
            else:
                total += math.ceil(len(chunk) / 4)
        return total


class TruncatingTokenizer(Tokenizer):
    """Tokenizer with a hard cap for saturation tests."""

    name = "truncating-512"

    def __init__(self, cap: int = 512):
        """Initialize the capped tokenizer."""
        self.cap = cap
        self._inner = StubTokenizer()

    def count(self, text: str) -> int:
        """Return the capped token count."""
        return min(self._inner.count(text), self.cap)


class MergeEverythingTokenizer(Tokenizer):
    """Tokenizer with fully merged whitespace for rejection tests."""

    name = "merge-everything"

    def count(self, text: str) -> int:
        """Return the stub token count."""
        return sum(
            1 if chunk.isspace() else math.ceil(len(chunk) / 4)
            for chunk in _CHUNK_RE.findall(text)
        )


@pytest.fixture(autouse=True)
def no_real_aws_in_ablation_tests(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test under ``tests/ablations`` that would build a real AWS client.

    The ablation code writes to an append-only bucket, and a test run can happen while the
    operator's credentials are valid. A test that needs S3 replaces ``storage.s3.fresh_client``
    or passes its own client factory; fixtures requested by the test run after this one.
    A client built under the fake key ``AKIDEXAMPLE`` is allowed: it can only sign.
    """
    if "ablations" not in request.node.path.parts:
        return
    import boto3
    import botocore.session

    from smolbench.storage import s3

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"an ablation test tried to build a real AWS client: {args} {kwargs}")

    real_create = botocore.session.Session.create_client

    def create_client(self: Any, *args: Any, **kwargs: Any) -> Any:
        # A test that sets the documentation's fake key signs offline and can reach nothing.
        if os.environ.get("AWS_ACCESS_KEY_ID") == "AKIDEXAMPLE":
            return real_create(self, *args, **kwargs)
        return refuse(self, *args, **kwargs)

    monkeypatch.setattr(s3, "fresh_client", refuse)
    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(botocore.session.Session, "create_client", create_client)


@pytest.fixture
def stub_server() -> Iterator[StubServer]:
    """Start and stop the shared stub server."""
    server = StubServer()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    """Route ``storage.s3.fresh_client`` to an in-memory, append-only bucket."""
    from smolbench.storage import s3

    client = FakeAws(append_only=True)
    monkeypatch.setattr(s3, "fresh_client", client.fresh)
    return client


@pytest.fixture(scope="module")
def run_study() -> ModuleType:
    """The induction driver, imported once per test file without leaking its environment."""
    module, exc, _env = import_run_study("induction_run_study")
    assert exc is None, exc
    assert isinstance(module, ModuleType)
    return module


@pytest.fixture
def no_ec2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every way of reaching EC2 or a real AWS client fail the test.

    ``audit_existing`` needs only the static tables of ``serving/vllm.py`` and
    ``hosting/instances.py``; what must never happen is a call that provisions, serves, talks
    to or terminates a box, or builds a real client.
    """
    from smolbench.hosting import lifecycle as ec2

    refuse = raiser(AssertionError("audit_existing reached EC2 or built a real AWS client"))
    for name in ("provision_spot_instance", "serve_model", "shutdown_instance", "attn_start", "attn_status",
                 "attn_full_status", "agent_status"):
        monkeypatch.setattr(ec2, name, refuse)
    monkeypatch.setattr(attention_replay(), "_default_s3_factory", refuse)
    monkeypatch.setattr("boto3.session.Session", refuse)
