"""Hold the on-instance payloads: control agent, idle watchdog, cloud-init.

The ``.py.txt`` and ``.sh`` assets ride to EC2 inside cloud-init user-data and
run under Ubuntu 22.04's system python3 (3.10) and bash; keep them stdlib-only
and 3.10-compatible. ``tests/hosting/test_ec2_payloads.py`` is their only
pre-launch validation.

Payloads are byte-exact: every byte ships verbatim, comments included. Do not
reformat them, and keep them LF-only (pinned by ``.gitattributes``). The
non-``.py`` extension keeps formatters and import machinery away from a
production byte contract (the agent reads required env vars at module top, so
importing it raises). EC2's 16 KB user-data cap (before base64) binds on the
gzip-compressed bootstrap from ``pack_user_data``; the raw render exceeds it.

Assets are read once at import into plain ``str`` constants so tests can
``ast.parse()`` them directly and missing files surface at import, not
mid-provision. The exception is ``attention_capture_plugin_py``, which re-reads
its file on every call.
"""

import gzip
from pathlib import Path

# __file__-anchored per repo convention: resolves identically under an editable
# venv and a built wheel (assets ship via [tool.setuptools.package-data]).
_HERE = Path(__file__).resolve().parent


def _asset(name: str) -> str:
    # Universal-newline read_text (never newline=""): a CRLF-corrupted checkout
    # still yields the LF bytes the heredocs and the 16 KB cap were sized for.
    return (_HERE / name).read_text(encoding="utf-8")


# Control agent: the notebook's only way to drive the instance (no SSH, no SSM
# role). Bearer-authenticated HTTP on :9000; every authenticated request also
# feeds the idle watchdog by touching last_active. /serve launches docker
# asynchronously because a cold `docker run` may first pull the multi-GB vLLM
# image; /status reports progress instead of a long-blocking POST.
AGENT_PY: str = _asset("agent.py.txt")

# Idle watchdog: checks once a minute. A plain loop under Restart=always, NOT
# the obvious OnUnitActiveSec=60 + Type=oneshot timer -- a oneshot unit never
# enters the "active" state the timer measures from, so it fires exactly once.
# Activity is any of:
#   (a) any authenticated control-agent request (the agent touches last_active),
#   (b) movement in vLLM's request-token counters, or requests in flight
#       (clients hit vLLM directly during evals, invisible to the agent), or
#   (c) a container up but not yet answering /metrics (weights still
#       downloading/loading), only within the startup grace window.
# vLLM's --api-key guards only /v1/*; /metrics and /health are keyless on
# localhost, and the security group closes the port to everyone else.
WATCHDOG_PY: str = _asset("watchdog.py.txt")

# Cloud-init bootstrap for the SERVING box. @@PLACEHOLDER@@ markers are filled
# by render_user_data via str.replace -- NOT str.format/f-strings, since the
# embedded bash and python are full of braces and dollar signs. The max-lifetime
# backstop is scheduled FIRST so the box self-halts even if a later bootstrap
# step fails. Heredocs are single-quoted (<<'EOF') so the embedded scripts land
# byte-exact; the static systemd units stay in this template, each heredoc next
# to its delimiter, which keeps render_user_data's truncation guard simple.
USER_DATA_TEMPLATE: str = _asset("user_data.sh")


def render_user_data(
    control_token: str,
    vllm_api_key: str,
    hf_token: str,
    idle_timeout_min: int,
    startup_grace_min: int,
    max_lifetime_min: int,
    image: str,
    s3_cache_uri: str = "",
    vllm_port: int = 8000,
) -> str:
    """Fill every ``@@PLACEHOLDER@@`` in ``USER_DATA_TEMPLATE``.

    Also verifies completeness.

    Args:
        control_token: Per-experiment bearer token the control agent
            (``lifecycle.EC2_AGENT_PORT``) requires.
        vllm_api_key: Per-experiment bearer token vLLM requires.
        hf_token: Token for gated checkpoints; ``""`` is fine (default specs
            are ungated).
        idle_timeout_min: Minutes of inactivity before the watchdog self-halts.
        startup_grace_min: Minutes a loading-but-unhealthy model counts as
            activity.
        max_lifetime_min: Absolute ``shutdown -h`` backstop, in minutes after
            boot.
        image: ``docker pull``-able vLLM image reference.
        s3_cache_uri: ``s3://bucket/prefix`` model-cache mirror; ``""``
            disables it.
        vllm_port: Passed as ``SMOLBENCH_VLLM_PORT``. Default mirrors
            ``lifecycle.EC2_VLLM_PORT`` (not importable here: ``lifecycle``
            imports this package), so ``hosting/lifecycle.py`` passes it.

    Returns:
        Rendered script; pass through ``pack_user_data`` before
        ``RunInstances``' ``UserData``.

    Raises:
        AssertionError: A heredoc delimiter appears inside an embedded payload
            script (truncating the heredoc early), or an ``@@...@@`` marker
            survives.
    """
    for payload, delimiter in (
        (AGENT_PY, "AGENT_EOF"),
        (WATCHDOG_PY, "WATCHDOG_EOF"),
    ):
        # A heredoc terminates at its delimiter, so a script must not contain
        # one.
        assert (
            delimiter not in payload
        ), f"{delimiter} must not appear in the embedded script"
    rendered = USER_DATA_TEMPLATE
    for marker, value in (
        ("@@MAX_LIFETIME_MIN@@", str(max_lifetime_min)),
        ("@@CONTROL_TOKEN@@", control_token),
        ("@@VLLM_API_KEY@@", vllm_api_key),
        ("@@HF_TOKEN@@", hf_token),
        ("@@VLLM_IMAGE@@", image),
        ("@@S3_CACHE_URI@@", s3_cache_uri),
        ("@@IDLE_TIMEOUT_MIN@@", str(idle_timeout_min)),
        ("@@STARTUP_GRACE_MIN@@", str(startup_grace_min)),
        ("@@VLLM_PORT@@", str(vllm_port)),
        ("@@AGENT_PY@@", AGENT_PY.rstrip("\n")),
        ("@@WATCHDOG_PY@@", WATCHDOG_PY.rstrip("\n")),
    ):
        rendered = rendered.replace(marker, value)
    assert "@@" not in rendered, "unsubstituted placeholder left in user-data"
    return rendered


def pack_user_data(rendered: str) -> bytes:
    """Gzip-compress a rendered cloud-init script for the EC2 size cap.

    The 16 KB limit (before base64) applies to these compressed bytes.
    Compression is transparent: cloud-init detects the gzip magic and gunzips
    before running, and boto3 base64-encodes ``bytes`` ``UserData``.

    Returns:
        UTF-8 then gzip bytes ready for ``run_instances(UserData=...)``.
        ``mtime=0`` makes the output byte-reproducible, as pinned by
        ``tests/hosting/test_ec2_payloads.py``.

    Raises:
        AssertionError: The compressed result is >= 16 KB.
    """
    packed = gzip.compress(rendered.encode(), mtime=0)
    assert (
        len(packed) < 16384
    ), f"compressed user-data too large: {len(packed)} bytes"
    return packed


def attention_capture_plugin_py() -> str:
    """Read the vLLM attention-capture plugin source fresh per call.

    Ships inside the control agent's ``/serve`` payload (``files``), written to
    ``/opt/hf-cache/attn_plugin/smolbench_attn/`` (the container's
    ``/root/.cache/huggingface/...``). Never rides in cloud-init user-data, so
    it has no 16 KB cap or size ceiling and may import ``torch``.

    Deliberately not hoisted into a module-level constant: it is revised
    independently while ``smolbench.hosting.lifecycle`` (and every eval)
    imports this package. Reading per call confines a missing or partial file
    to a capture serve instead of breaking unrelated imports.

    Returns:
        Plugin source verbatim, LF-only (pinned by ``.gitattributes``); ships
        as ``attn_plugin/smolbench_attn/__init__.py``.

    Raises:
        FileNotFoundError: The asset is missing. Surfaces while building the
            ``/serve`` payload so no container launches with ``VLLM_PLUGINS``
            set and no plugin to load.
    """
    # The filename stays an inline literal on a per-call read: a test walks
    # this module's AST for `_asset("attention_capture_plugin.py.txt")` and
    # fails if any such call sits at module level.
    return _asset("attention_capture_plugin.py.txt")
