"""The ``smolbench.hosting.payloads`` on-instance payloads, offline."""

import ast
import gzip
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from smolbench.hosting import lifecycle as ec2
from smolbench.hosting import payloads
from smolbench.hosting.payloads import (
    AGENT_PY,
    WATCHDOG_PY,
    pack_user_data,
    render_user_data,
)

# digest-length image string, for size realism only (the real pin lives in
# test_deploy_specs)
_PINNED_IMAGE = (
    "vllm/vllm-openai@"
    "sha256:26354b5efac552a9a0ac8e46beb16dde7490b14486c9bb7bd6b818f54d0e93f7"
)


def test_payloads_are_stdlib_only_and_parse():
    for payload in (AGENT_PY, WATCHDOG_PY):
        for node in ast.walk(ast.parse(payload)):
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                roots = [(node.module or "").split(".")[0]]
            else:
                continue
            assert (
                set(roots) <= sys.stdlib_module_names
            ), f"non-stdlib import in payload: {roots}"


def test_render_user_data_fills_and_packs_deterministically():
    """Live 16KB user-data cap canary."""
    rendered = render_user_data(
        control_token="x" * 43,
        vllm_api_key="y" * 43,
        hf_token="",
        idle_timeout_min=30,
        startup_grace_min=180,
        max_lifetime_min=1440,
        image=_PINNED_IMAGE,
        s3_cache_uri="s3://smolbench-model-cache-000000000000/vllm-models",
    )
    assert "@@" not in rendered
    assert AGENT_PY.rstrip("\n") in rendered
    assert WATCHDOG_PY.rstrip("\n") in rendered

    packed = pack_user_data(rendered)
    assert packed[:2] == b"\x1f\x8b", "cloud-init keys on the gzip magic"
    assert packed == pack_user_data(
        rendered
    ), "pack_user_data must be byte-stable"
    assert gzip.decompress(packed).decode() == rendered

    headroom = 16384 - len(packed)
    assert (
        headroom > 0
    ), f"compressed user-data over the 16 KB cap: {len(packed)} bytes"
    assert headroom > 6000, (
        f"compressed headroom {headroom} fell below the 6 KB floor"
        " -- re-measure it"
    )


@pytest.mark.parametrize(
    "name,expected", [("STARTUP_GRACE_MIN", "180"), ("IDLE_TIMEOUT_MIN", "30")]
)
def test_watchdog_and_client_defaults_are_twins(name, expected):
    """The watchdog's own fallback must match hosting/lifecycle.py.

    The fallback applies if the user-data plumbing breaks.
    """
    watchdog = [
        node.args[1].value
        for node in ast.walk(ast.parse(WATCHDOG_PY))
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "get"
        and len(node.args) == 2
        and getattr(node.args[0], "value", "") == name
    ]
    client = re.findall(
        rf'os\.getenv\("EC2_{name}",\s*"(\d+)"\)', inspect.getsource(ec2)
    )
    assert watchdog == client == [expected]


def test_payload_assets_are_byte_clean():
    """LF-only, no leading blank line, exactly one trailing newline."""
    for name in ("agent.py.txt", "watchdog.py.txt", "user_data.sh"):
        raw = (Path(payloads.__file__).parent / name).read_bytes()
        assert b"\r" not in raw, f"{name}: CR byte (CRLF checkout?)"
        assert raw.endswith(b"\n"), f"{name}: missing trailing newline"
        assert not raw.endswith(b"\n\n"), f"{name}: extra trailing blank line"
        assert not raw.startswith(b"\n"), f"{name}: leading blank line"


def test_watchdog_runs_once_unprivileged(tmp_path):
    """One check survives without docker or vLLM and stamps the idle clock."""
    watchdog = tmp_path / "watchdog.py"
    watchdog.write_text(WATCHDOG_PY)
    env = {
        "SMOLBENCH_RUN_DIR": str(tmp_path / "run"),
        "SMOLBENCH_WATCHDOG_ONCE": "1",
        "IDLE_TIMEOUT_MIN": "30",
    }
    subprocess.run(
        [sys.executable, watchdog], env=os.environ | env, timeout=60, check=True
    )
    assert (tmp_path / "run" / "last_active").exists()


def test_vllm_api_key_is_passed_as_one_token_not_two():
    """A token_urlsafe key starting with '-' must not parse as a flag.

    Hence the form ``--api-key=VALUE``.
    """
    assert '"--api-key=" + VLLM_API_KEY' in AGENT_PY
    assert '"--api-key", VLLM_API_KEY' not in AGENT_PY
