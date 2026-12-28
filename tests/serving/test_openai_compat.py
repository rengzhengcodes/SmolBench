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
from conftest import chat_completion

from smolbench.common import Numeric, QnA
from smolbench.serving import ec2, provider
from smolbench.serving.client import ChatClient, collect_stream, model_ids
from smolbench.serving.vllm import MINISTRAL_THINK_SYSTEM
from tests.fakes import raiser

MODEL = "qwen2.5-1.5b"
CALL = {"seed": 1, "context_length": 100}
CAP = {"prompt_tokens": 5, "completion_tokens": 32768, "total_tokens": 50}
# Expected ChatResult tails: prompt, completion and total tokens, model, finish
# reason.
BARE = (0, 0, None, MODEL, None)
CUT = (5, 32768, 50, MODEL, "length")
SERVED = {
    "prompt_tokens": 12,
    "completion_tokens": 3,
    "total_tokens": 15,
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
            ("7", None, 12, 3, 15, "served", "stop"),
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
            ("7", None, 0, 0, 999, MODEL, None),
        ),
    ],
)
def test_complete_chat_result_fields(ec2_env, monkeypatch, body, expected):
    ec2_env.queue_response(body)
    plain = ec2.complete("p", MODEL, **CALL)
    assert "stream" not in ec2_env.requests[-1]["body"]
    assert dataclasses.astuple(plain) == expected
    # The transport changes, the data does not.
    monkeypatch.setenv("EC2_STREAM_COMPLETIONS", "1")
    ec2_env.queue_response(body)
    assert ec2.complete("p", MODEL, **CALL) == plain
    sent = ec2_env.requests[-1]["body"]
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}


def test_a_null_content_logs_one_warning_and_no_context_guard(ec2_env, caplog):
    caplog.set_level(logging.INFO)
    for usage in ({"total_tokens": 999}, {"total_tokens": 50}, None):
        caplog.clear()
        ec2_env.queue_response(_body(None, "length", usage=usage))
        ec2.complete("p", MODEL, **CALL)
        messages = [r.getMessage() for r in caplog.records if r.name == "root"]
        assert len(messages) == 1
        assert messages[0].startswith("Body returned none value")


def test_extra_args_never_replace_the_seed(ec2_env):
    ec2.complete("p", MODEL, extra_args={"seed": 999, "temperature": 0}, **CALL)
    sent = ec2_env.requests[-1]["body"]
    assert (sent["seed"], sent["temperature"]) == (1, 0)


def _stream_of(frames):
    return SimpleNamespace(iter_lines=lambda **_: iter(frames))


@pytest.mark.parametrize(
    "frames",
    [
        # A malformed chunk.
        [
            'data: {"choices": [{"delta": {"content": "4"}}]}',
            "data: {truncated",
        ],
        # No [DONE] and no finish_reason.
        ['data: {"choices": [{"delta": {"content": "4"}}]}'],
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
    # The provider's prompt, the caller's, then the user's.
    assert ec2_env.requests[-1]["body"]["messages"] == [
        {"role": "system", "content": MINISTRAL_THINK_SYSTEM},
        {"role": "system", "content": "extra"},
        {"role": "user", "content": "p"},
    ]
    quiz = (
        *(Numeric(prompt=f"q{i}", answer=7) for i in range(3)),
        Numeric(prompt="q", answer=42),
    )
    for text in ("7", "8", "no digits here", "42"):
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


@pytest.fixture(name="closed_url")
def fixture_closed_url():
    """A base URL whose port has no listener."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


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
    "error, cap, calls",
    [
        (requests.exceptions.ConnectionError, 10, 1),
        # The server answered: a slow or a failing one is not unreachable.
        # A RuntimeError would mean the box is gone.
        (requests.exceptions.HTTPError, 10, 0),
        (requests.exceptions.ReadTimeout, 2, 0),
    ],
)
def test_the_unreachable_hook_fires_once_and_on_connection_failures_only(
    stub_server, closed_url, monkeypatch, error, cap, calls
):
    # A request beyond max_retries would be answered.
    stub_server.reply = lambda _body: (
        500 if len(stub_server.requests) <= 3 else 200,
        chat_completion("42"),
    )
    url, diagnosed = stub_server.base_url, []
    if error is requests.exceptions.ConnectionError:
        url = closed_url
    elif error is requests.exceptions.ReadTimeout:
        monkeypatch.setattr(requests, "post", raiser(error("slow")))
    client = _client(
        f"{url}/chat/completions",
        max_connection_failures=cap,
        on_unreachable=diagnosed.append,
    )
    with pytest.raises(error):
        client.complete("p", "m", seed=1, max_retries=3)
    assert len(diagnosed) == calls


def test_an_unreachable_instance_is_diagnosed_from_its_state(
    monkeypatch, tmp_path, closed_url
):
    """The client hands the failure to the lifecycle, which can recover."""
    monkeypatch.setenv("EC2_INFERENCE_BASE_URL", closed_url)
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
    state = tmp_path / "state.json"
    state.write_text('{"instance_id": "i-1"}', encoding="utf-8")
    monkeypatch.setenv("EC2_STATE_FILE", str(state))
    with pytest.raises(
        RuntimeError,
        match=(
            r"(?s)endpoint unreachable.*i-1 may be gone.*still running and "
            r"billed.*public IP probably changed"
        ),
    ):
        ec2.complete("p", MODEL, max_retries=1, **CALL)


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
    """The Nth failure, or a 4xx other than 429, raises the API's error."""
    answers = iter(
        (code, body if code == 200 else {"error": {"message": body}})
        for code, body in script
    )
    stub_server.reply = lambda _body: next(answers)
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


def test_a_call_setting_below_one_is_refused(stub_server):
    """0 is not read as "use the default", nor -1 raised to one worker."""
    client = _client(f"{stub_server.base_url}/chat/completions")
    with pytest.raises(ValueError, match=r"Invalid timeout \(10\.0, 0\)"):
        client.complete("p", "m", seed=1, request_timeout=0)
    quiz = (Numeric(prompt="q", answer=42),)
    for bad in (0, -1):
        with pytest.raises(ValueError, match=f"must be at least 1, got {bad}"):
            client.evaluate(quiz, "m", seed=1, max_parallel=bad)
    assert not stub_server.requests


@pytest.mark.parametrize("bad", ["0", "-1"])
def test_a_fan_out_variable_below_one_is_refused(stub_server, monkeypatch, bad):
    client = _client(f"{stub_server.base_url}/chat/completions")
    var = f"{client.env_prefix}_MAX_PARALLEL_REQUESTS"
    monkeypatch.setenv(var, bad)
    with pytest.raises(
        ValueError, match=f"{var} must be at least 1, got {bad}"
    ):
        client.evaluate((Numeric(prompt="q", answer=42),), "m", seed=1)
    assert not stub_server.requests


def test_a_question_without_a_parser_is_refused_before_any_request(
    stub_server,
):
    """The answerable question before it is not sent, and billed, either."""
    client = _client(f"{stub_server.base_url}/chat/completions")
    quiz = (Numeric(prompt="q", answer=42), QnA(prompt="q", answer="yes"))
    with pytest.raises(TypeError, match="no answer parser for QnA"):
        client.evaluate(quiz, "m", seed=1, max_parallel=1)
    assert not stub_server.requests


ORDER_N = 6  # quiz size and thread fan-out, so the reversal is total


def test_evaluate_restores_quiz_order_under_parallel_fan_out(stub_server):
    prompts, answered = [str(i) for i in range(ORDER_N)], []

    def echo(body):
        """Echo a prompt once every later prompt has been answered."""
        prompt = body["messages"][-1]["content"]
        deadline = time.monotonic() + 10
        while (
            len(answered) < ORDER_N - 1 - int(prompt)
            and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        answered.append(prompt)
        return 200, chat_completion(prompt)

    stub_server.reply = echo
    marks = _client(f"{stub_server.base_url}/chat/completions").evaluate(
        tuple(Numeric(prompt=p, answer=int(p)) for p in prompts),
        "m",
        seed=1,
        max_parallel=ORDER_N,
        show_progress=False,
    )
    assert (
        answered == prompts[::-1]
    ), "premise: the answers were given in reverse"
    assert (
        [m.query for m in marks.marks]
        == [m.response for m in marks.marks]
        == prompts
    )
    assert marks.correct == ORDER_N


def test_model_ids_sends_the_key_and_raises_on_an_http_error(stub_server):
    assert model_ids(stub_server.base_url, "sekret-key") == ["stub-model"]
    request = stub_server.requests[-1]
    assert (request["path"], request["headers"]["Authorization"]) == (
        "/v1/models",
        "Bearer sekret-key",
    )
    error = {"error": {"message": "denied"}}
    stub_server.reply = lambda _body: (500, error)
    with pytest.raises(requests.exceptions.HTTPError):
        model_ids(stub_server.base_url, "k")
