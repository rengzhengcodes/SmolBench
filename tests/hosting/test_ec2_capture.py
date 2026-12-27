"""Capture serves, the ``/attn`` helpers and the lazy plugin asset, offline."""

import ast
import copy
from pathlib import Path

import pytest

from smolbench.hosting import payloads
from smolbench.hosting import lifecycle as ec2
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
_ENV = {
    "PYTHONPATH": "/root/.cache/huggingface/attn_plugin",
    "VLLM_PLUGINS": "smolbench_attn",
    "SMOLBENCH_ATTN_DIR": "/root/.cache/huggingface/attn",
    "SMOLBENCH_ATTN_MODEL": MODEL,
    # Always set: one prefill of a long cell can outlast vLLM's own 300 s bound
    # on a model step.
    "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS": "3600",
}
_GOOD_SETTINGS = {
    "execute_model_timeout_s": 7200,
    "gate_tol": 0.05,
    "fill": True,
    "gpu_memory_utilization": 0.95,
}
_BAD_SETTINGS = {
    "max_model_len": (0, -1, 10**7),
    "execute_model_timeout_s": (299, 0, True, 600.5, "3600"),
    "gpu_memory_utilization": (0, 1, 1.2, -0.1, True, float("nan")),
    "gate_tol": (0, -0.01, 1.0, float("nan"), float("inf"), True),
    "fill": (1, "yes"),
}


@pytest.fixture(name="calls")
def fixture_calls(monkeypatch):
    """Stub the agent round-trip and return the list of calls.

    Each call is (method, path, payload).
    """
    state, made = dict(_STATE), []

    def fake_agent(unused_state, method, path, payload=None, **_kw):
        made.append((method, path, payload))
        return (
            {"healthy": True, "attn": _ATTN}
            if path == "/status"
            else {"ok": True, "jobs": 2}
        )

    stubs = {
        "EC2_REQUIRE_GPU": "",
        "_require_state": lambda: state,
        "_load_state": lambda: dict(state),
        "_save_state": state.update,
        "_agent": fake_agent,
        "_wait_model_ready": lambda *a, **k: None,
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(ec2, name, stub)
    monkeypatch.setattr(client, "list_models", lambda: [MODEL])
    # serve_model imports the reader when it serves, so the payloads module is
    # the place to patch.
    monkeypatch.setattr(
        payloads, "attention_capture_plugin_py", lambda: "PLUGIN SOURCE\n"
    )
    return made


def _serve(**kw):
    with provider.serve_model(MODEL, **kw):
        pass


def _served(calls):
    return [payload for _, path, payload in calls if path == "/serve"]


@pytest.fixture(name="spec_args")
def fixture_spec_args(monkeypatch):
    """The vLLM args of a private copy of the model's spec, free to change."""
    spec = copy.deepcopy(EC2_DEPLOY_SPECS[MODEL])
    monkeypatch.setitem(EC2_DEPLOY_SPECS, MODEL, spec)
    return spec["vllm_args"]


def test_a_capture_serve_ships_the_plugin_and_changes_nothing_else(calls):
    """Default settings ship the study's own args plus three additions.

    The additions are the ceiling, the plugin's env and its package.
    """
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
    dist = "attn_plugin/smolbench_attn-0.1.dist-info"
    assert capture == plain | {
        "vllm_args": [
            *spec_before["vllm_args"],
            "--max-num-batched-tokens",
            "131072",
        ],
        "env": _ENV,
        "files": {
            "attn_plugin/smolbench_attn/__init__.py": "PLUGIN SOURCE\n",
            f"{dist}/METADATA": (
                "Metadata-Version: 2.1\n"
                "Name: smolbench-attn\n"
                "Version: 0.1\n"
            ),
            f"{dist}/entry_points.txt": (
                "[vllm.general_plugins]\n"
                "smolbench_attn = smolbench_attn:register\n"
            ),
        },
    }
    assert capture["vllm_args"].count("--enforce-eager") == 1
    assert EC2_DEPLOY_SPECS[MODEL] == spec_before


def test_the_plugin_asset_is_read_lazily_not_at_import():
    """``payloads`` must import when the plugin asset is absent.

    That is because every eval imports ``payloads``.
    """
    assert "SMOLBENCH_ATTN_DIR" in payloads.attention_capture_plugin_py()

    def reads(tree):
        return [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and node.args
            and getattr(node.func, "id", "") == "_asset"
            and getattr(node.args[0], "value", "")
            == "attention_capture_plugin.py.txt"
        ]

    tree = ast.parse(Path(payloads.__file__).read_text(encoding="utf-8"))
    assert reads(tree)
    assert not [
        node
        for node in tree.body
        if not isinstance(node, ast.FunctionDef) and reads(node)
    ]


def test_a_capture_serve_is_not_satisfied_by_a_generation_serve(calls):
    # generation, the same again (skipped), capture (swaps), generation (swaps
    # back)
    for capture, serves in ((None, 1), (None, 0), ({}, 1), (None, 1)):
        calls.clear()
        _serve(capture=capture)
        assert len(_served(calls)) == serves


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
    given = {"capture": {name: bad}}
    error = f"1 validation error for CaptureSettings\n{name}\n"
    if name == "max_model_len":
        given, error = {"capture": {}, name: bad}, f"{name} must be"
    with pytest.raises(ValueError, match=f"^'{MODEL}': {error}"):
        _serve(**given)
    assert calls == []


@pytest.mark.parametrize(
    "name, value", [*_GOOD_SETTINGS.items(), ("gate_tol", 5), ("fill", "yes")]
)
def test_a_capture_only_setting_is_refused_on_a_generation_serve(
    calls, name, value
):
    """Only the ``capture`` value holds one, and a generation serve has none."""
    with pytest.raises(
        TypeError, match=f"unexpected keyword argument '{name}'"
    ):
        _serve(**{name: value})
    assert calls == []
    _serve(capture=None)
    assert len(_served(calls)) == 1


@pytest.mark.parametrize("switch", [True, False])
def test_a_bare_capture_switch_is_refused_before_serving(calls, switch):
    """``False`` must not start a capture serve, nor ``True`` a generation."""
    with pytest.raises(TypeError, match="must be a mapping, not bool"):
        _serve(capture=switch)
    assert calls == []


_KV_SHARING = "--kv-sharing-fast-prefill cannot be combined"
_CACHING = "requires --no-enable-prefix-caching"
_OVERRIDE = "131072 differs from the overridden max_model_len 49152"


def _unfit(error, *added, removed=(), **serve_kwargs):
    """The row (args removed, args added, serve kwargs, error) of one case."""
    return removed, added, serve_kwargs, error


#: Changes a hand-written spec can carry past ``_spec``.
_UNFIT_SPECS = {
    "kv-sharing": _unfit(_KV_SHARING, "--kv-sharing-fast-prefill"),
    "prefix-caching": _unfit(_CACHING, removed=("--no-enable-prefix-caching",)),
    "chunked": _unfit(
        "8192 is below max_model_len 131072; "
        "attention capture needs one un-chunked prefill",
        "--max-num-batched-tokens",
        "8192",
    ),
    "override": _unfit(
        _OVERRIDE, "--max-num-batched-tokens", "131072", max_model_len=49152
    ),
    "kv-sharing=": _unfit(_KV_SHARING, "--kv-sharing-fast-prefill=true"),
    "kv_sharing": _unfit(_KV_SHARING, "--kv_sharing_fast_prefill"),
    "chunked=": _unfit(
        "8192 is below max_model_len 131072", "--max-num-batched-tokens=8192"
    ),
    "chunked-last-wins": _unfit(
        "8192 is below max_model_len 131072",
        "--max-num-batched-tokens",
        "131072",
        "--max-num-batched-tokens=8192",
    ),
    "override=": _unfit(
        _OVERRIDE, "--max-num-batched-tokens=131072", max_model_len=49152
    ),
    "ceiling-without-value": _unfit(
        "must be a plain integer, got None", "--max-num-batched-tokens"
    ),
    "ceiling-suffix": _unfit(
        "must be a plain integer, got '128k'", "--max-num-batched-tokens=128k"
    ),
    "re-enabled": _unfit(_CACHING, "--enable-prefix-caching"),
    "re-enabled=": _unfit(_CACHING, "--enable-prefix-caching=true"),
    "re_enabled": _unfit(_CACHING, "--enable_prefix_caching"),
    "not-disabled": _unfit(
        _CACHING,
        "--no-enable-prefix-caching=false",
        removed=("--no-enable-prefix-caching",),
    ),
    "graph-mode": _unfit(
        "--no-enforce-eager cannot be combined", "--no-enforce-eager"
    ),
}


@pytest.mark.parametrize("case", _UNFIT_SPECS)
@pytest.mark.parametrize(
    "settings", [{}, _GOOD_SETTINGS], ids=["defaults", "settings"]
)
def test_a_capture_serve_refuses_a_spec_that_would_corrupt_the_capture(
    calls, spec_args, case, settings
):
    removed, added, kwargs, error = _UNFIT_SPECS[case]
    spec_args[:] = [a for a in spec_args if a not in removed] + [*added]
    with pytest.raises(ValueError, match=error):
        _serve(capture=settings, **kwargs)
    assert calls == []


@pytest.mark.parametrize("case", _UNFIT_SPECS)
def test_a_refused_apply_leaves_the_payload_unchanged(case):
    """There are edits to leak when the apply is refused.

    That is because the case is without ``--enforce-eager`` and with a new GPU
    share.
    """
    removed, added, kwargs, _ = _UNFIT_SPECS[case]
    args = [
        a
        for a in EC2_DEPLOY_SPECS[MODEL]["vllm_args"]
        if a not in (*removed, "--enforce-eager")
    ]
    payload = {
        "served_model_name": MODEL,
        "max_model_len": 131072,
        "vllm_args": [*args, *added],
    } | kwargs
    before = copy.deepcopy(payload)
    with pytest.raises(ValueError):
        ec2.CaptureSettings(gpu_memory_utilization=0.9).apply(
            payload, context_overridden=bool(kwargs)
        )
    assert payload == before


def test_a_missing_plugin_asset_leaves_the_payload_unchanged(monkeypatch):
    monkeypatch.setattr(
        payloads,
        "attention_capture_plugin_py",
        raiser(FileNotFoundError("plugin")),
    )
    payload = {
        "served_model_name": MODEL,
        "max_model_len": 131072,
        "vllm_args": list(EC2_DEPLOY_SPECS[MODEL]["vllm_args"]),
    }
    before = copy.deepcopy(payload)
    with pytest.raises(FileNotFoundError):
        ec2.CaptureSettings().apply(payload)
    assert payload == before


def test_a_capture_serve_reads_the_equals_spelling_and_repeats_no_flag(
    calls, spec_args
):
    at = spec_args.index("--gpu-memory-utilization")
    spec_args[at : at + 2] = ["--gpu-memory-utilization=0.92"]
    spec_args.append("--max-num-batched-tokens=131072")
    _serve(capture={})
    _serve(capture={"gpu_memory_utilization": 0.9})
    kept, replaced = (payload["vllm_args"] for payload in _served(calls))
    assert kept == spec_args
    assert replaced == [
        *spec_args[:at],
        "--gpu-memory-utilization",
        "0.9",
        *spec_args[at + 1 :],
    ]


def test_a_capture_serve_adds_only_the_flags_a_spec_lacks(calls, spec_args):
    at = spec_args.index("--gpu-memory-utilization")
    del spec_args[at : at + 2]
    spec_args.remove("--enforce-eager")
    _serve(capture={"gpu_memory_utilization": 0.9})
    spec_args += [
        "--enforce-eager",
        "--max-num-batched-tokens",
        "131072",
    ]  # nothing left to add
    _serve(capture={})
    base = spec_args[:-3]
    first, second = (payload["vllm_args"] for payload in _served(calls))
    assert first == [
        *base,
        "--enforce-eager",
        "--max-num-batched-tokens",
        "131072",
        "--gpu-memory-utilization",
        "0.9",
    ]
    assert second == spec_args


def test_a_capture_serve_batches_a_whole_prefill_of_the_overridden_context(
    calls,
):
    """The ceiling follows the context.

    Otherwise vLLM would split the prefill the plugin records. The override
    holds for its own serve only.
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
        assert payload["vllm_args"][-2:] == [
            "--max-num-batched-tokens",
            str(context),
        ]
        assert EC2_DEPLOY_SPECS[MODEL]["max_model_len"] == 131072


def test_a_capture_serve_carries_the_optional_settings_when_given(calls):
    spec_before = copy.deepcopy(EC2_DEPLOY_SPECS[MODEL])
    _serve(capture=_GOOD_SETTINGS)
    (payload,) = _served(calls)
    assert payload["env"] == _ENV | {
        "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS": "7200",
        "SMOLBENCH_ATTN_GATE_TOL": "0.05",
        "SMOLBENCH_ATTN_FILL": "1",
    }
    # Replaced in the payload copy, never appended a second time; the global
    # spec is untouched.
    args = payload["vllm_args"]
    assert args.count("--gpu-memory-utilization") == 1
    assert args[args.index("--gpu-memory-utilization") + 1] == "0.95"
    assert EC2_DEPLOY_SPECS[MODEL] == spec_before


def test_the_lowest_execute_timeout_accepted_is_300(calls):
    _serve(capture={"execute_model_timeout_s": 300})
    assert _served(calls)[0]["env"] == _ENV | {
        "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS": "300"
    }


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
    asked = []
    monkeypatch.setattr(
        ec2, "_agent", lambda *args, **_kw: asked.append(args) or dict(reply)
    )
    # Re-reading the state file could retarget a replacement box.
    monkeypatch.setattr(
        ec2, "_require_state", raiser(AssertionError("state file re-read"))
    )
    assert ec2.attn_full_status(_STATE) == reply
    assert asked == [(_STATE, "GET", "/status")]
