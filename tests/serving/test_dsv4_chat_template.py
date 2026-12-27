"""Pin byte equality for the DeepSeek-V4 inline chat template.

Ground truth is DeepSeek's own MIT-licensed ``encoding/encoding_dsv4.py``, read
from the hub at the revision ``smolbench/serving/vllm.py`` pins and checked
against ``ENCODING_SHA256`` before it runs. Both V4 repositories hold these
bytes at their pinned revisions; when a new pin changes them, read the new file
before recording its hash. No installable substitute exists: DeepSeek publishes
no package, PyPI's ``deepseek-tokenizer`` is BPE-only, and vLLM's copy would
drag the torch/CUDA stack into an offline test.
"""

from __future__ import annotations

import functools
import hashlib
import runpy
from pathlib import Path

import jinja2
import pytest
from huggingface_hub import hf_hub_download

from smolbench.serving.tokenization import pinned_revision
from smolbench.serving.vllm import DSV4_CHAT_TEMPLATE, EC2_DEPLOY_SPECS

ENCODING_SHA256 = (
    "bdbd57c132a1b3725042323d02b98b9d1df28e5f388f134399555d041f5055e0"
)

SYSTEM = (
    "You are a careful logician.\n"
    "Respond with only the proof, one step per line."
)
USER_PROMPT = (
    "You are a precise integer counter.\n\n"
    "Task: answer the question below with a single integer and nothing "
    "else.\n\n"
    "Context:\nEvery 2 positions write 'foo'.\n\n"
    "Question:\nHow many of the positions 1 through 2520 include 'foo'?"
)


@functools.cache
def _encoding() -> dict:
    """The names the shipped encoding defines; fails when it is missing."""
    spec = EC2_DEPLOY_SPECS["deepseek-v4-pro"]
    source = spec["hf_model_id"], "encoding/encoding_dsv4.py"
    revision = pinned_revision(spec)
    try:
        path = hf_hub_download(*source, revision=revision)
    except Exception as err:
        # The hub client's errors share no narrower base: without a network it
        # raises OSError (offline mode), RuntimeError or httpx.HTTPError.
        raise AssertionError(
            f"{source} @{revision} is neither in the Hugging Face cache nor "
            f"downloadable: {err!r}"
        ) from err
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    assert digest == ENCODING_SHA256, f"{path} is not the recorded encoding"
    # Not an import, which would leave bytecode in the cache and could run it.
    return runpy.run_path(path)


def _render(messages, **kwargs):
    return jinja2.Template(DSV4_CHAT_TEMPLATE).render(
        messages=messages, add_generation_prompt=True, **kwargs
    )


@pytest.mark.parametrize(
    "kwargs,mode",
    # The unset row is load-bearing: vLLM's deepseek_v4 parser defaults
    # thinking=True.
    [
        ({"thinking": True}, "thinking"),
        ({}, "thinking"),
        ({"thinking": False}, "chat"),
    ],
    ids=["thinking", "unset-defaults-thinking", "chat"],
)
@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "user", "content": USER_PROMPT}],
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": USER_PROMPT},
        ],
    ],
    ids=["user-only", "system+user"],
)
def test_matches_shipped_encoding(messages, kwargs, mode):
    assert _render(messages, **kwargs) == _encoding()["encode_messages"](
        messages, thinking_mode=mode
    )
