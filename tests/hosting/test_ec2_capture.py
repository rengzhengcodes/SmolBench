"""Capture serves and the ``/attn`` helpers, offline."""

import copy
import json
from unittest.mock import Mock

import pytest

from smolbench.hosting import lifecycle as ec2
from smolbench.hosting.aws import LAUNCH_ID_ENV
from smolbench.hosting.payloads import ATTENTION_CAPTURE_PLUGIN_PY
from smolbench.serving import ec2 as client, provider
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests.fakes import raiser

MODEL = "ministral-3-14b"
_STATE = {
    "instance_type": "g7.24xlarge",
    "region": "us-east-2",
    "instance_id": "i-abc123",
    "public_ip": "203.0.113.10",
    "vllm_api_key": "vk-stub",
    "control_token": "ct-stub",
}
_ATTN = {"running": True, "total": 4, "done": 1}
_TIMEOUT = "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS"
_ENV = {
    "PYTHONPATH": "/root/.cache/huggingface/attn_plugin",
    "VLLM_PLUGINS": "smolbench_attn",
    "SMOLBENCH_ATTN_DIR": "/root/.cache/huggingface/attn",
    "SMOLBENCH_ATTN_MODEL": MODEL,
    # Always set: one prefill of a long cell can outlast vLLM's own 300 s bound
    # on a model step.
    _TIMEOUT: "3600",
}
_GOOD_SETTINGS = {
    "execute_model_timeout_s": 7200,
    "gate_tol": 0.05,
    "fill": True,
    "gpu_memory_utilization": 0.95,
}
_BAD_SETTINGS = {
    "execute_model_timeout_s": (299, 0, True, 600.5, "3600"),
    "gpu_memory_utilization": (0, 1, 1.2, -0.1, True, float("nan")),
    "gate_tol": (0, -0.01, 1.0, float("nan"), float("inf"), True),
    "fill": (1, "yes"),
    "fil": (True,),
}


@pytest.fixture(name="state_file")
def fixture_state_file(monkeypatch, tmp_path):
    """Save the box in a real state file, as no fleet launch would."""
    path = tmp_path / "state.json"
    monkeypatch.setenv("EC2_STATE_FILE", str(path))
    monkeypatch.delenv(LAUNCH_ID_ENV, raising=False)
    # Not the format of `_save_state`, so that any save changes the file.
    path.write_text(json.dumps(_STATE), encoding="utf-8")
    return path


@pytest.fixture(name="calls")
def fixture_calls(monkeypatch, state_file):
    """Stub the agent; return its (method, path, payload) calls."""
    assert state_file.exists()
    made = []

    def fake_agent(unused_state, method, path, payload=None, **_kw):
        made.append((method, path, payload))
        if path == "/status":
            return {"healthy": True, "attn": _ATTN}
        return {"ok": True, "jobs": 2}

    stubs = {
        "EC2_REQUIRE_GPU": "",
        "_agent": fake_agent,
        "_wait_model_ready": lambda *a, **k: None,
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(ec2, name, stub)
    monkeypatch.setattr(client, "list_models", lambda: [MODEL])
    return made


def _serve(**kw):
    with provider.serve_model(MODEL, **kw):
        pass


def _served(calls):
    return [payload for _, path, payload in calls if path == "/serve"]


def test_a_capture_serve_ships_the_plugin_and_changes_nothing_else(calls):
    """The ceiling, the plugin's env and its package are the only additions."""
    spec_before = copy.deepcopy(EC2_DEPLOY_SPECS[MODEL])
    _serve()
    _serve(capture={})
    plain, capture = _served(calls)
    assert plain == {
        "served_model_name": MODEL,
        "hf_model_id": spec_before["hf_model_id"],
        "tp": 4,
        "max_model_len": 131072,
        "vllm_args": spec_before["vllm_args"],
    }
    package = "attn_plugin/smolbench_attn"
    dist = f"{package}-0.1.dist-info"
    assert capture == plain | {
        "vllm_args": [
            *spec_before["vllm_args"],
            "--max-num-batched-tokens",
            "131072",
        ],
        "env": _ENV,
        "files": {
            f"{package}/__init__.py": ATTENTION_CAPTURE_PLUGIN_PY,
            f"{dist}/METADATA": (
                "Metadata-Version: 2.1\nName: smolbench-attn\nVersion: 0.1\n"
            ),
            f"{dist}/entry_points.txt": (
                "[vllm.general_plugins]\n"
                "smolbench_attn = smolbench_attn:register\n"
            ),
        },
    }
    assert capture["vllm_args"].count("--enforce-eager") == 1
    assert EC2_DEPLOY_SPECS[MODEL] == spec_before


def test_a_capture_serve_is_not_satisfied_by_a_generation_serve(calls):
    # generation, the same again (skipped), capture (swaps), generation (swaps
    # back)
    for capture, serves in ((None, 1), (None, 0), ({}, 1), (None, 1)):
        calls.clear()
        _serve(capture=capture)
        assert len(_served(calls)) == serves


def test_a_skipped_serve_marks_the_box_once_for_each_fleet_launch(
    calls, state_file, monkeypatch
):
    """Else the fleet takes the loss of that box for a crash of the child."""
    _serve()
    calls.clear()
    before = json.loads(state_file.read_text())
    # A run outside the fleet has no launch id; its serve writes nothing.
    launches = ("", False), ("a", True), ("a", False), ("b", True), ("", False)
    for launch_id, marks in launches:
        monkeypatch.setenv(LAUNCH_ID_ENV, launch_id)
        text = json.dumps(json.loads(state_file.read_text()))
        state_file.write_text(text)
        _serve()
        assert (state_file.read_text() != text) == marks
    assert not _served(calls)
    assert json.loads(state_file.read_text()) == before | {"launch_id": "b"}


@pytest.mark.usefixtures("calls")
def test_a_swap_without_a_launch_id_writes_nothing_before_the_model_is_up(
    state_file, monkeypatch
):
    before, seen = state_file.read_text(), []
    monkeypatch.setattr(
        ec2,
        "_wait_model_ready",
        lambda *_a: seen.append(state_file.read_text()),
    )
    _serve()
    assert seen == [before]
    after = json.loads(state_file.read_text())
    assert after.keys() - _STATE.keys() == {"serving", "last_serve"}


@pytest.mark.parametrize(
    "name, stub",
    [
        ("EC2_REQUIRE_GPU", "B200"),
        ("derive_tp", raiser(RuntimeError("no tp"))),
    ],
)
def test_a_serve_refused_before_the_box_is_touched_does_not_mark_it(
    calls, state_file, monkeypatch, name, stub
):
    """Else a dead box would make this lasting fault look like a reclaim."""
    before = state_file.read_text()
    monkeypatch.setenv(LAUNCH_ID_ENV, "current")
    monkeypatch.setattr(ec2, name, stub)
    with pytest.raises(RuntimeError):
        _serve()
    assert not calls
    assert state_file.read_text() == before


def test_the_box_is_marked_before_it_is_touched(state_file, monkeypatch):
    """A box reclaimed during the serve is a loss of this launch."""
    monkeypatch.setenv(LAUNCH_ID_ENV, "current")
    monkeypatch.setattr(ec2, "EC2_REQUIRE_GPU", "")
    monkeypatch.setattr(ec2, "_agent", raiser(RuntimeError("unreachable")))
    with pytest.raises(RuntimeError, match="unreachable"):
        _serve()
    marked = _STATE | {"launch_id": "current"}
    assert json.loads(state_file.read_text()) == marked


@pytest.mark.usefixtures("calls")
def test_a_serve_does_not_mark_a_box_that_replaced_its_own(
    state_file, monkeypatch
):
    other = json.dumps(_STATE | {"instance_id": "i-other"})
    monkeypatch.setenv(LAUNCH_ID_ENV, "current")
    monkeypatch.setattr(
        ec2, "_assert_required_gpu", lambda *_a: state_file.write_text(other)
    )
    _serve()
    assert state_file.read_text() == other


def test_attn_helpers_post_and_poll_the_agent(calls, monkeypatch):
    batch = {"served_model_name": MODEL, "tp": 4, "jobs": [{"job_id": "q0"}]}
    assert ec2.attn_start(dict(_STATE), batch) == {"ok": True, "jobs": 2}
    assert ec2.attn_status(dict(_STATE)) == _ATTN
    assert calls == [("POST", "/attn", batch), ("GET", "/status", None)]

    # A box that has never run a capture reports no block.
    monkeypatch.setattr(ec2, "_agent", lambda *a, **k: {"healthy": True})
    assert ec2.attn_status(dict(_STATE)) == {}


@pytest.mark.parametrize(
    "name, bad",
    [(n, bad) for n, values in _BAD_SETTINGS.items() for bad in values],
)
def test_a_bad_capture_serve_is_refused_before_serving(calls, name, bad):
    with pytest.raises(ValueError, match=f"(?s)^'{MODEL}': .*\\n{name}\\n"):
        _serve(capture={name: bad})
    assert calls == []


def test_a_capture_serve_batches_a_whole_prefill_of_the_overridden_context(
    calls,
):
    """vLLM would split the prefill the plugin records under a lower ceiling.

    The override holds for its own serve only.
    """
    for kwargs, context in (
        ({"max_model_len": 49152}, 49152),
        ({}, 131072),
        ({"max_model_len": None}, 131072),
    ):
        calls.clear()
        _serve(capture={}, force=True, **kwargs)
        (payload,) = _served(calls)
        assert payload["max_model_len"] == context
        ceiling = ["--max-num-batched-tokens", str(context)]
        assert payload["vllm_args"][-2:] == ceiling
        assert EC2_DEPLOY_SPECS[MODEL]["max_model_len"] == 131072


def test_a_capture_serve_carries_the_optional_settings_when_given(calls):
    spec_before = copy.deepcopy(EC2_DEPLOY_SPECS[MODEL])
    _serve(capture=_GOOD_SETTINGS)
    (payload,) = _served(calls)
    added = {"SMOLBENCH_ATTN_GATE_TOL": "0.05", "SMOLBENCH_ATTN_FILL": "1"}
    assert payload["env"] == _ENV | {_TIMEOUT: "7200"} | added
    # Replaced in the payload copy, never appended a second time; the global
    # spec is untouched.
    args = payload["vllm_args"]
    assert args.count("--gpu-memory-utilization") == 1
    assert args[args.index("--gpu-memory-utilization") + 1] == "0.95"
    assert EC2_DEPLOY_SPECS[MODEL] == spec_before


def test_attn_full_status_returns_the_whole_reply_of_the_box_it_is_given(
    monkeypatch,
):
    reply = {
        "healthy": False,
        "container": "exited",
        "log_tail": "EngineDeadError ...",
        "serve_log_tail": "",
        "attn": {"running": False},
    }
    agent = Mock(return_value=dict(reply))
    monkeypatch.setattr(ec2, "_agent", agent)
    # Re-reading the state file could retarget a replacement box.
    reread = raiser(AssertionError("state file re-read"))
    monkeypatch.setattr(ec2, "_require_state", reread)
    assert ec2.attn_full_status(_STATE) == reply
    (asked,) = agent.call_args_list
    assert asked.args == (_STATE, "GET", "/status")
