"""The provider, offline: backend dispatch, and its EC2 instance functions."""

import importlib
import inspect
import subprocess
import sys

import pytest

from smolbench.hosting import lifecycle
from smolbench.serving import ec2, provider, vllm
from tests._paths import REPO_ROOT

MODEL = "glm-4.7-flash"
SPEC, HEADS = vllm.EC2_DEPLOY_SPECS[MODEL], vllm.MODEL_ATTENTION_HEADS[MODEL]
STATE, JOBS = {"instance_id": "i-1"}, {"jobs": []}
LAUNCH = {"instance_types": ("p5.48xlarge",)}
CAPTURE = {
    "execute_model_timeout_s": 300,
    "gate_tol": 0.01,
    "fill": True,
    "gpu_memory_utilization": 0.5,
}
SERVE = {"capture": CAPTURE, "max_model_len": 2, "force": True}


@pytest.mark.parametrize(
    "env_value,expected",
    [
        ("ec2", "ec2"),
        (None, "ec2"),
        ("aws", "bedrock"),
        ("bedrock", "bedrock"),
        ("nonsense", ValueError),
    ],
)
def test_provider_module_resolution(monkeypatch, env_value, expected):
    monkeypatch.delenv("INFERENCE_PROVIDER", raising=False)
    if env_value is not None:
        monkeypatch.setenv("INFERENCE_PROVIDER", env_value)
    if expected is ValueError:
        with pytest.raises(ValueError, match=env_value):
            provider.provider_module()
    else:
        module = importlib.import_module(f"smolbench.serving.{expected}")
        assert provider.provider_module() is module


def test_importing_the_provider_freezes_no_ec2_setting():
    """The settings freeze at the first call instead.

    The lifecycle's and the chat client's freeze together.
    """
    code = (
        "import os, sys; from smolbench.serving import provider\n"
        "assert not {'boto3', 'smolbench.hosting.lifecycle',"
        " 'smolbench.serving.ec2'} & set(sys.modules)\n"
        "os.environ.update(EC2_REGIONS='eu-west-1',"
        " EC2_S3_MODEL_CACHE='s3://b/hf/', EC2_INSTANCE_TYPES='a,b',"
        " EC2_REQUEST_TIMEOUT_SECONDS='7', EC2_CONTEXT_LENGTH='9')\n"
        "assert provider.regions() == ('eu-west-1',)\n"
        "os.environ.update(EC2_REGIONS='late', EC2_REQUEST_TIMEOUT_SECONDS='8',"
        " EC2_CONTEXT_LENGTH='10')\n"
        "from smolbench.serving import ec2\n"
        "assert (provider.regions(), provider.instance_types()) =="
        " (('eu-west-1',), ('a', 'b'))\n"
        "assert provider.model_cache_uri() == 's3://b/hf'\n"
        "assert (ec2._CLIENT.read_timeout_s, "
        "provider.get_model_context_length('unknown')) == (7, 9)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "name, kwargs, received",
    [
        ("provision_spot_instance", LAUNCH, LAUNCH),
        ("provision_spot_instance", {}, dict.fromkeys(LAUNCH)),
        (
            "serve_model",
            {"model": MODEL, **SERVE},
            {
                "model": MODEL,
                "spec": SPEC,
                "heads": HEADS,
                "list_models": ec2.list_models,
                **SERVE,
            },
        ),
        (
            "server_config",
            {"model": MODEL},
            {
                "model": MODEL,
                "spec": SPEC,
                "max_parallel": ec2.default_max_parallel,
                "stream": ec2.streams,
            },
        ),
        (
            "server_config",
            {"model": "unknown"},
            {
                "model": "unknown",
                "spec": {},
                "max_parallel": ec2.default_max_parallel,
                "stream": ec2.streams,
            },
        ),
        ("shutdown_instance", {"wait": False}, {"wait": False}),
        ("shutdown_instance", {}, {"wait": True}),
        ("agent_status", {}, {}),
        (
            "attn_start",
            {"state": STATE, "payload": JOBS},
            {"state": STATE, "payload": JOBS},
        ),
        ("attn_status", {"state": STATE}, {"state": STATE}),
        ("attn_full_status", {"state": STATE}, {"state": STATE}),
        ("experiment_tag", {}, {}),
        ("state_path", {}, {}),
    ],
)
def test_an_instance_call_reaches_the_lifecycle_as_given(
    monkeypatch, name, kwargs, received
):
    """The replaced lifecycle function gets every argument.

    It takes only what the real one takes.
    """
    signature, calls, reply = (
        inspect.signature(getattr(lifecycle, name)),
        [],
        object(),
    )
    monkeypatch.setattr(
        lifecycle,
        name,
        lambda *a, **k: calls.append(signature.bind(*a, **k).arguments)
        or reply,
    )
    assert getattr(provider, name)(**kwargs) is (
        None if name == "shutdown_instance" else reply
    )
    assert calls == [received]


def test_serve_model_keeps_the_lifecycles_defaults():
    extra = ("spec", "heads", "list_models")
    theirs = [
        p
        for p in inspect.signature(lifecycle.serve_model).parameters.values()
        if p.name not in extra
    ]
    ours = list(inspect.signature(provider.serve_model).parameters.values())
    assert [(p.name, p.kind, p.default) for p in ours] == [
        (p.name, p.kind, p.default) for p in theirs
    ]
    assert [p.name for p in ours if p.kind is not p.KEYWORD_ONLY] == ["model"]


def test_an_unknown_model_is_refused_before_any_state_is_read(monkeypatch):
    monkeypatch.setattr(
        lifecycle, "_load_state", lambda: pytest.fail("the state was read")
    )
    with pytest.raises(
        KeyError, match="No EC2_DEPLOY_SPECS entry for model 'unknown'"
    ):
        with provider.serve_model("unknown"):
            pass


def test_capture_settings_are_checked_by_the_lifecycle(monkeypatch):
    built, real = [], lifecycle.CaptureSettings
    monkeypatch.setattr(
        lifecycle,
        "CaptureSettings",
        lambda *a, **k: built.append(real(*a, **k)),
    )
    assert provider.check_capture_settings(**CAPTURE) is None
    assert built == [real(**CAPTURE)]
    with pytest.raises(ValueError, match=r"CaptureSettings\ngate_tol\n"):
        provider.check_capture_settings(gate_tol=2)
    assert (
        provider.default_capture_execute_timeout_s()
        == lifecycle.DEFAULT_CAPTURE_EXECUTE_TIMEOUT_S
        == 3600
    )


def test_derive_tp_supplies_the_models_head_count():
    assert HEADS == 20
    assert (
        provider.derive_tp(MODEL, "p5.48xlarge", {"tp": 1}) == 4
    )  # gcd(20 heads, 8 GPUs)
    assert provider.derive_tp("unknown", "p5.48xlarge", {"tp": 3}) == 3
