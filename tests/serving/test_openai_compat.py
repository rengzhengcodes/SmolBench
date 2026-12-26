"""Offline round trips through the shared chat client and the EC2 provider."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import dataclasses
import json
import logging
import socket
import time
from types import SimpleNamespace

import pytest
import requests
from conftest import _StubHandler, chat_completion

from smolbench.common import Numeric, ToF
from smolbench.serving import client as openai_compat
from smolbench.serving import ec2, provider
from smolbench.serving.client import ChatClient, collect_stream, metadata_get
from smolbench.serving.vllm import MINISTRAL_THINK_SYSTEM
from tests.fakes import raiser

MODEL = "qwen2.5-1.5b"
CALL = {"seed": 1, "context_length": 100}
CAP = {"prompt_tokens": 5, "completion_tokens": 32768, "total_tokens": 50}
# Expected ChatResult tails: prompt, completion, cached and total tokens, model,
# finish reason.
BARE = (0, 0, 0, None, MODEL, None)
CUT = (5, 32768, 0, 50, MODEL, "length")
SERVED = {
    "prompt_tokens": 12,
    "completion_tokens": 3,
    "total_tokens": 15,
    "prompt_tokens_details": {"cached_tokens": 5},
}


@pytest.fixture(name="ec2_env")
def fixture_ec2_env(stub_server, monkeypatch):
    monkeypatch.setenv("EC2_INFERENCE_BASE_URL", stub_server.base_url)
    monkeypatch.setenv("EC2_VLLM_API_KEY", "stub-key")
    return stub_server


def _body(content, finish_reason=None, model=None, **kwargs):
    body = chat_completion(content, **kwargs) | {"model": model}
    body["choices"][0]["finish_reason"] = finish_reason
    return body


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            _body("7", "stop", "served", usage=SERVED),
            ("7", None, 12, 3, 5, 15, "served", "stop"),
        ),
        (_body("7", usage=None), ("7", None, *BARE)),
        (
            _body("7", usage=None, reasoning_content="thought"),
            ("7", "thought", *BARE),
        ),
        (_body("True", usage=None, reasoning="hmm"), ("True", "hmm", *BARE)),
        (
            _body("<think>step by step</think>\n7", "length", usage=CAP),
            ("7", "step by step", *CUT),
        ),
        (
            _body(None, "length", reasoning_content="cap hit", usage=CAP),
            ("", "cap hit", *CUT),
        ),
        (
            _body(None, "length", reasoning="legacy key", usage=CAP),
            ("", "legacy key", *CUT),
        ),
        # Over-window usage only warns: the generation is already billed.
        (
            _body("7", usage={"total_tokens": 999}),
            ("7", None, 0, 0, 0, 999, MODEL, None),
        ),
    ],
)
def test_complete_chat_result_fields(ec2_env, monkeypatch, body, expected):
    ec2_env.queue_response(body)
    plain = ec2.complete("p", MODEL, **CALL)
    assert "stream" not in ec2_env.requests[-1]["body"]
    assert dataclasses.astuple(plain) == expected
    monkeypatch.setenv(
        "EC2_STREAM_COMPLETIONS", "1"
    )  # transport changes, data does not
    ec2_env.queue_response(body)
    assert ec2.complete("p", MODEL, **CALL) == plain
    sent = ec2_env.requests[-1]["body"]
    assert sent["stream"] is True and sent["stream_options"] == {
        "include_usage": True
    }


def test_a_null_content_logs_one_warning_and_no_context_guard(
    ec2_env, monkeypatch, caplog
):
    monkeypatch.setenv("EC2_INFO", "1")
    caplog.set_level(logging.INFO)
    for usage in ({"total_tokens": 999}, {"total_tokens": 50}, None):
        caplog.clear()
        ec2_env.queue_response(_body(None, "length", usage=usage))
        ec2.complete("p", MODEL, **CALL)
        messages = [r.getMessage() for r in caplog.records if r.name == "root"]
        assert len(messages) == 1 and messages[0].startswith(
            "Body returned none value"
        )


def test_extra_args_never_replace_the_seed(ec2_env):
    ec2.complete("p", MODEL, extra_args={"seed": 999, "temperature": 0}, **CALL)
    sent = ec2_env.requests[-1]["body"]
    assert (sent["seed"], sent["temperature"]) == (1, 0)


def _stream_of(frames):
    return SimpleNamespace(iter_lines=lambda **_: iter(frames))


@pytest.mark.parametrize(
    "frames",
    [
        [
            'data: {"choices": [{"delta": {"content": "4"}}]}',
            "data: {truncated",
        ],  # malformed chunk
        [
            'data: {"choices": [{"delta": {"content": "4"}}]}'
        ],  # no [DONE] and no finish_reason
        [b"data: \xff\xfe", b"data: [DONE]"],  # not UTF-8
    ],
)
def test_collect_stream_rejects_broken_streams(frames):
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        collect_stream(_stream_of(frames))


def test_collect_stream_stops_at_done_and_accepts_a_finish_reason_without_it():
    """The usage-only chunk has no choices; frames after [DONE] are dead."""
    finished = (
        'data: {"model": "m", "choices": [{"delta": {"content": "42"}, '
        '"finish_reason": "stop"}]}'
    )
    choice = {"message": {"content": "42"}, "finish_reason": "stop"}
    body = collect_stream(
        _stream_of(
            [
                finished,
                'data: {"choices": [], "usage": {"total_tokens": 9}}',
                "data: [DONE]",
                'data: {"choices": [{"delta": {"content": "IGNORED"}}]}',
            ]
        )
    )
    assert body == {
        "choices": [choice],
        "usage": {"total_tokens": 9},
        "model": "m",
    }
    assert collect_stream(_stream_of([finished]))["choices"] == [choice]


def test_collect_stream_decodes_utf8_bytes_and_keeps_unicode_line_separators():
    text = "a ∧ b → c\u2028next\x85end"
    frame = "data: " + json.dumps(
        {"choices": [{"delta": {"content": text}}]}, ensure_ascii=False
    )
    body = collect_stream(_stream_of([frame.encode("utf-8"), b"data: [DONE]"]))
    assert body["choices"][0]["message"]["content"] == text


def test_provider_dispatch_grades_and_orders(ec2_env, monkeypatch):
    """Correct, wrong and unparseable answers grade 1, 0 and None."""
    monkeypatch.setenv("INFERENCE_PROVIDER", "ec2")
    ec2_env.default_response = chat_completion("7")
    result = provider.complete("p", MODEL, **CALL)
    assert (result.content, result.total_tokens) == ("7", 10)
    provider.complete("p", "ministral-3-14b", system="extra", **CALL)
    assert ec2_env.requests[-1]["body"][
        "messages"
    ] == [  # provider prompt, caller's, then the user
        {"role": "system", "content": MINISTRAL_THINK_SYSTEM},
        {"role": "system", "content": "extra"},
        {"role": "user", "content": "p"},
    ]
    quiz = (
        *(Numeric(prompt=f"q{i}", answer=7) for i in range(3)),
        ToF(prompt="q", answer=True),
    )
    for text in ("7", "8", "no digits here", "True"):
        ec2_env.queue_response(chat_completion(text))
    marks = provider.evaluate(
        quiz,
        MODEL,
        seed=1,
        max_parallel=1,
        request_timeout=30,
        show_progress=False,
    )
    assert [m.score for m in marks.marks] == [1, 0, None, 1]
    assert (marks.correct, marks.incorrect, marks.invalid) == (2, 1, 1)


class _FailTwiceHandler(_StubHandler):
    """Answer the first two requests with HTTP 500.

    The shared stub cannot do that.
    """

    def _reply(self, obj, code=200):
        super()._reply(obj, 500 if len(self.server.requests) <= 2 else code)


def test_on_unreachable_scope(stub_server):
    """The hook fires at max_retries exhaustion on connection failures only.

    It never fires on HTTP 5xx.
    """
    stub_server.RequestHandlerClass = _FailTwiceHandler
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_url = (
            f"http://127.0.0.1:{sock.getsockname()[1]}/v1/chat/completions"
        )
    diagnosed: list = []
    stub_url = f"{stub_server.base_url}/chat/completions"
    for url, error in (
        (closed_url, requests.exceptions.ConnectionError),
        (stub_url, requests.exceptions.HTTPError),
    ):
        client = ChatClient(
            name="flaky-test",
            env_prefix="FLAKY_TEST",
            retry_backoff_s=0,
            context_length=lambda m: 100,
            connection=lambda m, url=url: (url, "stub-key"),
            max_connection_failures=10,
            on_unreachable=diagnosed.append,
        )
        with pytest.raises(error):
            client.complete("p", "m", seed=1, max_retries=2)
        assert len(diagnosed) == 1  # an HTTP 5xx never reaches the hook


def test_an_unreachable_instance_is_diagnosed_from_its_state(
    monkeypatch, tmp_path
):
    """The client hands the failure to the lifecycle.

    The lifecycle knows the instance and how to recover.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setenv(
            "EC2_INFERENCE_BASE_URL",
            f"http://127.0.0.1:{sock.getsockname()[1]}/v1",
        )
    monkeypatch.setenv("EC2_VLLM_API_KEY", "k")
    monkeypatch.setenv("EC2_STATE_FILE", str(tmp_path / "none.json"))
    with pytest.raises(
        RuntimeError,
        match=(
            r"(?s)endpoint unreachable.*no state file.*"
            r"re-run provision_spot_instance"
        ),
    ):
        ec2.complete("p", MODEL, max_retries=1, **CALL)
    assert (
        ec2._CLIENT.max_connection_failures
        == ec2.lifecycle.EC2_MAX_CONNECTION_FAILURES
    )


class _ScriptedHandler(_StubHandler):
    """Answer each request from the server's queue.

    The answer is the queue's next ``(status, body)`` pair.
    """

    def _reply(self, obj, code=200):
        code, obj = (
            self.server.next_response() if self.command == "GET" else obj
        )
        super()._reply(obj, code)


def _client(url, **kwargs):
    return ChatClient(
        name="flaky-test",
        env_prefix="FLAKY_TEST",
        retry_backoff_s=0,
        context_length=lambda m: 100,
        connection=lambda m: (url, "stub-key"),
        **kwargs,
    )


@pytest.mark.parametrize(
    "script,status",
    [
        ([(500, "boom 1"), (500, "boom 2")], 500),
        ([(500, "boom"), (200, chat_completion("7"))], None),
        ([(429, "slow down"), (200, chat_completion("7"))], None),
        ([(400, "context_length_exceeded")], 400),  # not retryable
    ],
)
def test_retry_cap_and_error_surface(stub_server, script, status):
    """The Nth failure raises with the API's error body.

    A 4xx other than 429 raises at once.
    """
    stub_server.RequestHandlerClass = _ScriptedHandler
    for code, body in script:
        stub_server.queue_response(
            (code, body if code == 200 else {"error": {"message": body}})
        )
    client = _client(f"{stub_server.base_url}/chat/completions")
    if status is None:
        assert client.complete("p", "m", max_retries=2, **CALL).content == "7"
    else:
        with pytest.raises(requests.exceptions.HTTPError) as excinfo:
            client.complete("p", "m", max_retries=2, **CALL)
        assert script[-1][1] in str(excinfo.value)
        assert excinfo.value.response.status_code == status
    assert len(stub_server.requests) == len(script)


@pytest.mark.parametrize(
    "url,error",
    [
        ("/chat/completions", requests.exceptions.MissingSchema),
        (
            "localhost:8000/v1/chat/completions",
            requests.exceptions.InvalidSchema,
        ),
        ("http:///v1/chat/completions", requests.exceptions.InvalidURL),
    ],
)
def test_a_malformed_url_raises_at_the_first_attempt(url, error):
    attempts: list = []
    client = dataclasses.replace(
        _client(url),
        connection=lambda m: attempts.append(m) or (url, "stub-key"),
    )
    with pytest.raises(error, match=url):
        client.complete("p", "m", max_retries=3, **CALL)
    assert attempts == ["m"]


def test_a_zero_request_timeout_is_refused(stub_server):
    """An explicit 0 is not read as "use the default"."""
    client = _client(f"{stub_server.base_url}/chat/completions")
    with pytest.raises(ValueError, match=r"Invalid timeout \(10\.0, 0\)"):
        client.complete("p", "m", request_timeout=0, **CALL)
    assert not stub_server.requests


def test_a_read_timeout_is_not_an_unreachable_endpoint(monkeypatch):
    """A slow server never trips the connection cap.

    The server answered and then generated slowly.
    """
    monkeypatch.setattr(
        openai_compat.requests,
        "post",
        raiser(requests.exceptions.ReadTimeout("slow")),
    )
    diagnosed: list = []
    client = _client(
        "http://127.0.0.1:1",
        max_connection_failures=2,
        on_unreachable=diagnosed.append,
    )
    with pytest.raises(
        requests.exceptions.ReadTimeout
    ):  # a RuntimeError would mean the box is gone
        client.complete("p", "m", seed=1, max_retries=3)
    assert not diagnosed


ORDER_N = 6  # quiz size and thread fan-out, so the reversal is total


class _EchoHandler(_StubHandler):
    """Echo each prompt as its own answer.

    The echo is sent once every later prompt has been answered.
    """

    # http.server looks the method up by this name.
    def do_POST(self):  # pylint: disable=invalid-name
        payload = json.loads(
            self.rfile.read(int(self.headers["Content-Length"]))
        )
        prompt = payload["messages"][-1]["content"]
        deadline = time.monotonic() + 10
        while (
            len(self.server.requests) < ORDER_N - 1 - int(prompt)
            and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        self._reply(chat_completion(prompt))
        self.server.requests.append(prompt)  # recorded on completion


def test_evaluate_restores_quiz_order_under_parallel_fan_out(stub_server):
    stub_server.RequestHandlerClass = _EchoHandler
    prompts = [str(i) for i in range(ORDER_N)]
    marks = _client(f"{stub_server.base_url}/chat/completions").evaluate(
        tuple(Numeric(prompt=p, answer=int(p)) for p in prompts),
        "m",
        seed=1,
        max_parallel=ORDER_N,
        show_progress=False,
    )
    assert (
        stub_server.requests[:-1] == prompts[:0:-1]
    ), "premise: the wire order was reversed"
    assert (
        [m.query for m in marks.marks]
        == [m.response for m in marks.marks]
        == prompts
    )
    assert marks.correct == ORDER_N


@pytest.mark.parametrize("max_parallel", [0, -1])
def test_evaluate_refuses_a_fan_out_below_one(stub_server, max_parallel):
    client = _client(f"{stub_server.base_url}/chat/completions")
    with pytest.raises(
        ValueError, match=f"max_parallel must be at least 1, got {max_parallel}"
    ):
        client.evaluate(
            (Numeric(prompt="q", answer=42),),
            "m",
            seed=1,
            max_parallel=max_parallel,
            show_progress=False,
        )
    assert not stub_server.requests


def test_metadata_get_auth_and_check_status(stub_server):
    """Bearer auth; check_status=True raises on an HTTP error.

    check_status=False passes the error's body on.
    """
    url = f"{stub_server.base_url}/models"
    assert metadata_get(url, "sekret-key", check_status=False) == {
        "data": [{"id": "stub-model"}]
    }
    request = stub_server.requests[-1]
    assert (request["path"], request["headers"]["Authorization"]) == (
        "/v1/models",
        "Bearer sekret-key",
    )
    stub_server.RequestHandlerClass = _ScriptedHandler
    error = {"error": {"message": "denied"}}
    for _ in range(2):
        stub_server.queue_response((500, error))
    assert metadata_get(url, "k", check_status=False) == error
    with pytest.raises(requests.exceptions.HTTPError):
        metadata_get(url, "k", check_status=True)
