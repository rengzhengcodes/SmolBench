"""Serve models from a self-provisioned EC2 Spot instance.

One box swaps models because multi-GPU SageMaker quotas are often zero. State
and an experiment tag allow reattachment; watchdog, lifetime halt, and Spot
shutdown termination prevent abandoned instances. Most provisioning
``EC2_*`` settings are import-time; ``EC2_EXPERIMENT_TAG`` is read at call
time, as are endpoint, state, reservation, and token settings. Ports 8000
and 9000 admit only the caller's /32 and require a per-experiment token.
"""

import contextlib
import dataclasses
import functools
import gzip
import json
import logging
import math
import numbers
import os
import re
import secrets
import time
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    NoReturn,
    Optional,
    Tuple,
    TypeVar,
)

import requests

from smolbench.core import _aws
from smolbench.core._aws import DeploySpec
from smolbench.core.llm_compat.client import ChatClient, metadata_get
from smolbench.core.ec2.payloads import pack_user_data, render_user_data
from smolbench.core.results_store import parse_s3_uri, repo_root
from smolbench.core.study_config import load_study_config

#: Return type of a call wrapped by `_best_effort`.
_T = TypeVar("_T")


def _csv(text: str) -> Tuple[str, ...]:
    """Split a comma-separated setting, dropping blanks and repeats."""
    return tuple(dict.fromkeys(t.strip() for t in text.split(",") if t.strip()))


AWS_REGION: str = os.getenv("AWS_REGION", "us-east-1")
# Hunt each type across regions before trying the next; unavailable offerings are filtered.
EC2_INSTANCE_TYPES: Tuple[str, ...] = _csv(
    os.getenv("EC2_INSTANCE_TYPES", "p5e.48xlarge,p5.48xlarge")
)
# Share the study region list to prevent roster/config drift.
_DEFAULT_REGIONS: str = ",".join(
    dict.fromkeys((AWS_REGION, *load_study_config().fleet.regions))
)
EC2_REGIONS: Tuple[str, ...] = _csv(os.getenv("EC2_REGIONS", _DEFAULT_REGIONS))
# Cache weights on instance-store NVMe to avoid gp3's 1000 MB/s ceiling. Root
# holds OS and image only; on a type with no instance store the cache falls
# back here and 300 GB is too small (deepseek-v4-pro is ~865 GB).
EC2_ROOT_VOLUME_GB: int = int(os.getenv("EC2_ROOT_VOLUME_GB", "300"))
EC2_ROOT_VOLUME_THROUGHPUT: int = int(os.getenv("EC2_ROOT_VOLUME_THROUGHPUT", "500"))
EC2_ROOT_VOLUME_IOPS: int = int(os.getenv("EC2_ROOT_VOLUME_IOPS", "3000"))
# Digest-pinned on purpose: the :nightly tag is mutable. Bump this digest
# deliberately; never fall back to a moving tag.
# A test regexes this getenv shape; it must stay on one line.
# fmt: off
EC2_VLLM_IMAGE: str = os.getenv("EC2_VLLM_IMAGE", "vllm/vllm-openai@sha256:26354b5efac552a9a0ac8e46beb16dde7490b14486c9bb7bd6b818f54d0e93f7")
# fmt: on
# This AMI has NVIDIA, Docker, and the toolkit, avoiding boot installs.
EC2_AMI_SSM_PARAM: str = os.getenv(
    "EC2_AMI_SSM_PARAM",
    "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-22.04/latest/ami-id",
)
EC2_SECURITY_GROUP_NAME: str = os.getenv(
    "EC2_SECURITY_GROUP_NAME", "smolbench-inference"
)
# Fixed ports require coordinated security-group, payload, and vLLM changes.
EC2_VLLM_PORT: int = 8000
EC2_AGENT_PORT: int = 9000


def experiment_tag() -> str:
    """Return the ``EC2_EXPERIMENT_TAG`` naming this process's instance, read at call time.

    Returns:
        Tag used for reattach, recovery, and termination; defaults to
        ``periodic-induction``.
    """
    return os.getenv("EC2_EXPERIMENT_TAG", "periodic-induction")


# State holds secrets; its override is read at call time.
_DEFAULT_STATE_FILE: Path = repo_root() / ".ec2_state.json"
EC2_IDLE_TIMEOUT_MIN: int = int(os.getenv("EC2_IDLE_TIMEOUT_MIN", "30"))
# Cold checkpoint pulls require this grace; match the watchdog fallback at "180".
EC2_STARTUP_GRACE_MIN: int = int(os.getenv("EC2_STARTUP_GRACE_MIN", "180"))
EC2_MAX_LIFETIME_MIN: int = int(os.getenv("EC2_MAX_LIFETIME_MIN", "1440"))
EC2_PROVISION_TIMEOUT_MIN: int = int(os.getenv("EC2_PROVISION_TIMEOUT_MIN", "15"))
#: "spot" (default) or "on-demand". Set this only on purpose: on-demand pays
#: several times the spot rate and cannot be reclaimed, so a forgotten box
#: bills at full price until the idle watchdog or the lifetime backstop
#: fires. It exists for a lane whose exact instance type has NO spot capacity
#: anywhere and whose hardware must not change -- same silicon, bought
#: differently, is the only move that keeps the lane uncontaminated.
EC2_MARKET: str = os.getenv("EC2_MARKET", "spot")
#: Spot bid ceiling, as a multiple of the median observed AZ price. The 1.25
#: default clears a normal-priced AZ while outlier AZs (2.46x intra-type
#: spread) fail fast with SpotMaxPriceTooLow, so the hunt moves on. Set <= 0
#: to send NO MaxPrice: the ceiling then defaults to the on-demand price, the
#: highest bid EC2 accepts.
#:
#: Within spot, InsufficientInstanceCapacity is about physical hosts, not
#: money -- EC2 does not allocate by bid, so raising the multiplier only helps
#: when an AZ's price exceeds the cap. On-demand's priority protects against
#: interruption, not against an empty pool: when on-demand reports no
#: capacity, TRY SPOT before concluding the hardware is unavailable.
EC2_SPOT_BID_MULTIPLIER: float = float(os.getenv("EC2_SPOT_BID_MULTIPLIER", "1.25"))
EC2_SERVE_TIMEOUT_MIN: int = int(os.getenv("EC2_SERVE_TIMEOUT_MIN", "180"))
# Optional EC2 key pair for SSH debugging. Empty (the default) means no SSH:
# boot problems are then visible only via the serial console or the instance
# screenshot.
EC2_KEY_NAME: str = os.getenv("EC2_KEY_NAME", "")
# evaluate()'s default fan-out is the EC2_MAX_PARALLEL_REQUESTS env var
# (default 8), which the shared ChatClient reads at call time.
# Per-request inference READ timeout, kept generous (and overridable per
# eval) so long CoT generations finish on attempt 1. Retries never re-seed:
# every attempt re-POSTs the byte-identical seeded body (openai_compat
# merges ``seed`` after extra_args, so it can never be dropped or varied),
# so a generation longer than the read budget just times out again on each
# attempt -- a short budget censors the top of the CoT-length distribution
# rather than re-rolling it.
EC2_REQUEST_TIMEOUT_SECONDS: int = int(os.getenv("EC2_REQUEST_TIMEOUT_SECONDS", "600"))
# Connect timeout, kept SHORT and SEPARATE from the long read timeout above,
# because requests treats a scalar ``timeout`` as both connect AND read: a
# dead or unreachable box (spot reclaim, IP drift) would then blackhole each
# connect for the full read budget, turning 10 attempts into hours of
# hanging. Failing connects fast trips the connection-failure cap within
# minutes and raises the actionable "endpoint unreachable" error, while a
# genuinely slow generation still gets the full read budget.
EC2_CONNECT_TIMEOUT_SECONDS: float = float(
    os.getenv("EC2_CONNECT_TIMEOUT_SECONDS", "10")
)
EC2_RETRY_BACKOFF_SECONDS: int = int(os.getenv("EC2_RETRY_BACKOFF_SECONDS", "60"))
# Consecutive connection failures tolerated before concluding the endpoint is
# gone (spot interruption or IP drift) rather than transiently overloaded.
EC2_MAX_CONNECTION_FAILURES: int = int(os.getenv("EC2_MAX_CONNECTION_FAILURES", "10"))
# Soft, post-hoc token guard for models that have no deploy spec.
EC2_CONTEXT_LENGTH: int = int(os.getenv("EC2_CONTEXT_LENGTH", "16384"))
# Optional S3 model cache, e.g. s3://smolbench-model-cache-<acct>/hf. When
# set, provisioning creates the bucket and an instance profile (S3 RW on the
# bucket, plus SSM core); the agent pulls each checkpoint from S3 before
# launching vLLM (same-region S3-to-NVMe runs at multi-GB/s, versus 10-35 min
# from HF) and serve_model uploads fresh weights back in the background, so
# the mirror seeds itself and only the first instance pays the HF cost.
# Cross-region pulls still work, slower and at ~$0.02/GB, so put the bucket
# where spot capacity usually lands (EC2_S3_CACHE_REGION).
EC2_S3_MODEL_CACHE: str = os.getenv("EC2_S3_MODEL_CACHE", "").rstrip("/")
EC2_S3_CACHE_REGION: str = os.getenv("EC2_S3_CACHE_REGION", AWS_REGION)
EC2_INSTANCE_ROLE_NAME: str = os.getenv("EC2_INSTANCE_ROLE_NAME", "smolbench-ec2-role")
# EC2_INFERENCE_BASE_URL / EC2_VLLM_API_KEY bypass the state file and point
# the inference path at any OpenAI-compatible server (the StubServer in
# tests/conftest.py). They are read at call time, in
# _endpoint, not here; so are EC2_INFO and
# EC2_INFO_RESPONSE (verbose logging), by the shared ChatClient.

# Each spec key is ``--served-model-name``; prefix caching is off everywhere
# because it is a nondeterminism source, so these results must never pool with
# stock-config data, and ``max_model_len`` is uniformly 131072, the roster's
# smallest native window, so context cannot vary with vendor YaRN generosity.
# Gemma-4 and EXAONE-4.0-32B ship ``enable_thinking=False`` and Gemma's tags
# escape the client-side ``</think>`` split, so the driver must pass it true;
# Ministral gets its think protocol from an injected ``system_prompt`` and
# must never switch to ``--tokenizer-mode mistral``, which bypasses the Jinja
# template, while GLM-4.7-Flash's 20 attention heads require tp to divide 20.

# DeepSeek V4 lacks a template; this matches its vendored encoder.
DSV4_CHAT_TEMPLATE: str = (
    "<｜begin▁of▁sentence｜>"
    "{%- for m in messages -%}"
    "{%- if m['role'] == 'system' -%}{{ m['content'] }}"
    "{%- elif m['role'] == 'user' -%}{{ '<｜User｜>' + m['content'] }}"
    "{%- endif -%}"
    "{%- endfor -%}"
    "{%- if add_generation_prompt -%}<｜Assistant｜>"
    "{%- if thinking is not defined or thinking -%}<think>{%- else -%}</think>{%- endif -%}"
    "{%- endif -%}"
)

# Ministral's [THINK] protocol lives only in the template's
# default_system_message, which the template drops once any system message is
# supplied; injecting it as the spec system_prompt keeps thinking on either way.
MINISTRAL_THINK_SYSTEM: str = (
    "# HOW YOU SHOULD THINK AND ANSWER\n\n"
    "First draft your thinking process (inner monologue) until you arrive at a "
    "response. Format your response using Markdown, and use LaTeX for any "
    "mathematical equations. Write both your thoughts and the response in the "
    "same language as the input.\n\n"
    "Your thinking process must follow the template below:[THINK]Your thoughts "
    "or/and draft, like working through an exercise on scratch paper. Be as "
    "casual and as long as you want until you are confident to generate the "
    "response to the user.[/THINK]Here, provide a self-contained response."
)

#: vLLM args certified deterministic within one process. Results generated
#: under this bundle are NOT comparable with stock-config data. The four
#: flags were never attributed individually: relax any one of them only
#: after re-certifying with a byte-agreement probe.
#: Prefix caching stays off because it is a source of nondeterminism.
DETERMINISM_ARGS: List[str] = [
    "--no-enable-prefix-caching",
    "--max-num-seqs",
    "1",
    "--enforce-eager",
    "--seed",
    "0",
]


class VllmFlag(NamedTuple):
    """One flag of a vLLM argument list: its value (None for a bare switch) and its place."""

    value: Optional[str]
    span: slice


def parse_vllm_flags(args: Iterable[str]) -> Dict[str, VllmFlag]:
    """Map each ``--flag`` in ``args`` to its value, read as vLLM reads it.

    ``--flag value`` and ``--flag=value`` are the same, underscores in a name are
    dashes, and the last of a repeated flag wins. argparse's abbreviated names are
    not expanded.
    """
    args = list(args)
    flags: Dict[str, VllmFlag] = {}
    for i, arg in enumerate(args):
        if not arg.startswith("--"):
            continue
        name, sep, joined = arg.partition("=")
        value, end = (joined if sep else None), i + 1
        # The next element is the value unless it is a flag; "-1" is a number.
        if not sep and end < len(args) and not re.match(r"-(?!\d)", args[end]):
            value, end = args[end], end + 1
        flags[name.replace("_", "-")] = VllmFlag(value, slice(i, end))
    return flags


#: Flags no roster row may carry. The determinism bundle is appended to every
#: spec, and prefix caching or graph mode would contradict it. A capture serve
#: appends its own ``--max-num-batched-tokens``, and with
#: ``--kv-sharing-fast-prefill`` KV-shared layers would skip the query positions
#: the capture plugin records.
_RESERVED_FLAGS = frozenset(parse_vllm_flags(DETERMINISM_ARGS)) | {
    "--enable-prefix-caching",
    "--no-enforce-eager",
    "--kv-sharing-fast-prefill",
    "--max-num-batched-tokens",
}


def _spec(
    hf_model_id: str,
    tp: int,
    revision: str,
    *args: str,
    max_model_len: int = 131072,
    system_prompt: Optional[str] = None,
) -> DeploySpec:
    """Build one deploy spec; ``args`` are the checkpoint's own vLLM flags.

    The result is stamped into stored results, so argument order is part of the
    contract: ``args``, the pinned revision, the GPU share, and the determinism
    bundle.

    Raises:
        ValueError: ``args`` contains a flag from ``_RESERVED_FLAGS``.
    """
    flags = parse_vllm_flags(args)
    if clash := _RESERVED_FLAGS.intersection(flags):
        raise ValueError(f"{hf_model_id}: a deploy spec may not carry {sorted(clash)}")
    vllm_args = [*args, "--revision", revision, "--tokenizer-revision", revision]
    # Make the KV budget a function of the spec, not of free VRAM at
    # profiling time (which varies with whatever else the box was doing).
    # 0.92 equals vLLM's default AT THE PINNED BUILD
    # (vllm/config/cache.py:69 at 8efa13b70), made explicit here.
    # deepseek-v4-pro keeps 0.93 for its larger footprint.
    if "--gpu-memory-utilization" not in flags:
        vllm_args += ["--gpu-memory-utilization", "0.92"]
    spec: DeploySpec = {
        "hf_model_id": hf_model_id,
        "tp": tp,
        "max_model_len": max_model_len,
        "vllm_args": vllm_args + DETERMINISM_ARGS,
    }
    if system_prompt is not None:
        spec["system_prompt"] = system_prompt
    return spec


# fmt: off
_QWEN3 = ("--reasoning-parser", "qwen3", "--language-model-only")
_GEMMA4 = ("--reasoning-parser", "gemma4", "--language-model-only")
_MISTRAL = ("--reasoning-parser", "mistral", "--language-model-only")
_DSV4 = (
    "--reasoning-parser", "deepseek_v4", "--chat-template", DSV4_CHAT_TEMPLATE,
    "--tokenizer-mode", "deepseek_v4", "--attention-backend", "FLASHMLA_SPARSE_DSV4",
    "--kv-cache-dtype", "fp8_ds_mla", "--block-size", "256", "--disable-custom-all-reduce",
)

#: One row per model: key, ``num_attention_heads`` from the checkpoint's
#: config.json (None: `derive_tp` uses the spec's static ``tp``), deploy spec.
_ROSTER: Tuple[Tuple[str, Optional[int], DeploySpec], ...] = (
    # Smoke-test entry: exercises the full lifecycle on a cheap single-GPU
    # spot instance (g6.2xlarge / g5.2xlarge) for well under a dollar. 32768
    # is the checkpoint's native window.
    ("qwen2.5-1.5b", None, _spec(
        "Qwen/Qwen2.5-1.5B-Instruct", 1, "989aa7980e4cf806f80c7fef2b1adb7bc71aa306",
        max_model_len=32768)),
    # -- Qwen3.5 (Alibaba, CN): 27B dense / 122B-A10B / 397B-A17B (official FP8) --
    ("qwen3.5-27b", 24, _spec(
        "Qwen/Qwen3.5-27B", 4, "fc05daec18b0a78c049392ed2e771dde82bdf654",
        *_QWEN3)),
    ("qwen3.5-122b-a10b", 32, _spec(
        "Qwen/Qwen3.5-122B-A10B", 8, "dc4d348443bc740c68e2d77492492c11606384d5",
        *_QWEN3)),
    ("qwen3.5-397b-a17b", 32, _spec(
        "Qwen/Qwen3.5-397B-A17B-FP8", 8, "ea5b4f81096f3901c91dea97f81324302495781d",
        *_QWEN3)),
    # -- Nemotron 3 (NVIDIA, US): Nano-4B / Nano-30B-A3B / Super-120B-A12B, all BF16 --
    ("nemotron-3-nano-4b", 40, _spec(
        "nvidia/NVIDIA-Nemotron-3-Nano-4B-BF16", 1, "dfaf35de3e30f1867dd8dbc38a7fc9fb52d3914f")),
    ("nemotron-3-nano-30b-a3b", 32, _spec(
        "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16", 4, "2d59de1cbd51c0adf384eb906b766d1aee0e0517")),
    ("nemotron-3-super-120b-a12b", 32, _spec(
        "nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-BF16", 8, "d51eab0d1f979ebc26b546e634a04f450d99158e")),
    # -- Gemma 4 (Google, US): E2B / 12B / 31B instruction-tuned --
    ("gemma-4-e2b", 8, _spec(
        "google/gemma-4-E2B-it", 1, "3e22461f65e89153144f8adb70e3b8c2cc9845a7",
        *_GEMMA4)),
    # tp=4: gemma-4-12b is a tier B lane (TIERS in scripts/fleet/lane_env.py), and
    # tier B's hunt list is ALL 4-GPU: on ONE L40S its ~95k-token thinking budgets
    # hit the read timeout on long arms.
    ("gemma-4-12b", 16, _spec(
        "google/gemma-4-12B-it", 4, "707f0a3b8a3c7ad586ed01e27eafbad8a27dd0f7",
        *_GEMMA4)),
    ("gemma-4-31b", 32, _spec(
        "google/gemma-4-31B-it", 4, "842da3794eaa0b77d5f08bae87a17459d91ff475",
        *_GEMMA4)),
    # -- GLM-4.x (Zhipu/Z.ai, CN): 4.7-Flash / 4.5-Air / 4.7 (cross-generation, flagged) --
    ("glm-4.7-flash", 20, _spec(
        "zai-org/GLM-4.7-Flash", 4, "7dd20894a642a0aa287e9827cb1a1f7f91386b67",
        "--reasoning-parser", "glm47")),
    ("glm-4.5-air", 96, _spec(
        "zai-org/GLM-4.5-Air", 8, "a24ceef6ce4f3536971efe9b778bdaa1bab18daa",
        "--reasoning-parser", "glm45")),
    ("glm-4.7", 96, _spec(
        "zai-org/GLM-4.7", 8, "602d01efcdd332c5238ca4bcede555defbe83eb7",
        "--reasoning-parser", "glm47")),
    # -- Ministral-3 Reasoning 2512 (Mistral, FR): 3B / 8B / 14B --
    ("ministral-3-3b", 32, _spec(
        "mistralai/Ministral-3-3B-Reasoning-2512", 1, "4a36357c811bf511a7b625d132e12f22408aac91",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    ("ministral-3-8b", 32, _spec(
        "mistralai/Ministral-3-8B-Reasoning-2512", 4, "81eaece1948f3875421d9a45bc55487d10e2d894",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    ("ministral-3-14b", 32, _spec(
        "mistralai/Ministral-3-14B-Reasoning-2512", 4, "51f9210f3cd20f3452a80d5819d15dc61cc50630",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    # -- EXAONE (LG AI Research, KR): 4.0-32B / 4.5-33B / K-EXAONE-236B-A23B (cross-gen, flagged) --
    ("exaone-4.0-32b", 40, _spec(
        "LGAI-EXAONE/EXAONE-4.0-32B", 4, "a1d54d1c148c30881ed27e035b650da489b51b92")),
    ("exaone-4.5-33b", 40, _spec(
        "LGAI-EXAONE/EXAONE-4.5-33B", 4, "570aa4b15a4f45ba1133072b45f50198f6e3b4fd",
        "--language-model-only")),
    ("k-exaone-236b-a23b", 64, _spec(
        "LGAI-EXAONE/K-EXAONE-236B-A23B", 8, "61e6d578eb102b578e5704e2916ac841df9eca0a",
        "--gpu-memory-utilization", "0.92")),
    # -- DeepSeek (CN): V4-Flash / V3.1 / V4-Pro (cross-gen, flagged; V4 = inline template) --
    # SM90 hazard: on p5/p5e/p5en this spec MUST carry the Marlin W4A16 MXFP4
    # pin, so do NOT serve this marlin-less arg set there -- it is SM100/B200
    # only (FLASHMLA_SPARSE_DSV4 accepts major in [9,10]; fp8_ds_mla KV).
    # Memory: Flash weights are 160 GB. --disable-custom-all-reduce stays.
    ("deepseek-v4-flash", 64, _spec(
        "deepseek-ai/DeepSeek-V4-Flash", 8, "60d8d70770c6776ff598c94bb586a859a38244f1",
        *_DSV4)),
    ("deepseek-v3.1", 128, _spec(
        "deepseek-ai/DeepSeek-V3.1", 8, "c0781d039fb7a1ba2abc4add0bdc293e92d2b8db")),
    # Pro targets p6-b200 (SM100) only. Native MXFP4 expert path (no Marlin
    # pin); gmu 0.93 for the 865 GB checkpoint on 1128 GB of VRAM.
    # Do NOT serve this marlin-less spec on p5/p5e/p5en -- SM90 needs the pin.
    ("deepseek-v4-pro", 128, _spec(
        "deepseek-ai/DeepSeek-V4-Pro", 8, "b5968e9190ef611bbf34a7229255be88a0e937c1",
        *_DSV4, "--gpu-memory-utilization", "0.93")),
)
# fmt: on
EC2_DEPLOY_SPECS: Dict[str, DeploySpec] = {key: spec for key, _, spec in _ROSTER}
MODEL_ATTENTION_HEADS: Dict[str, int] = {
    key: heads for key, heads, _ in _ROSTER if heads
}

#: GPU name and memory, then GPU count per size, for each instance FAMILY this
#: provider hunts (the type prefix before the size dot; p6 families keep their
#: full hyphenated prefix). Map every size of a family or none: an unknown type
#: makes `derive_tp` fall back to the spec's static ``tp`` instead of guessing.
# fmt: off
_INSTANCE_GPUS: Dict[str, Tuple[str, Dict[str, int]]] = {
    "g6e": ("L40S 48GB", {"xlarge": 1, "2xlarge": 1, "4xlarge": 1, "8xlarge": 1, "16xlarge": 1,
                          "12xlarge": 4, "24xlarge": 4, "48xlarge": 8}),
    # Both g7 families are SM120, PCIe-only. Counts verified via
    # describe-instance-types: the 12xlarge sizes carry TWO GPUs, unlike g6e's four.
    "g7": ("RTX PRO 4500 32GB", {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1,
                                 "12xlarge": 2, "24xlarge": 4, "48xlarge": 8}),
    "g7e": ("RTX PRO 6000 96GB", {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1,
                                  "12xlarge": 2, "24xlarge": 4, "48xlarge": 8}),
    "p4d": ("A100 40GB", {"24xlarge": 8}),
    "p5": ("H100 80GB", {"4xlarge": 1, "48xlarge": 8}),
    "p5e": ("H200 141GB", {"48xlarge": 8}),
    "p5en": ("H200 141GB", {"48xlarge": 8}),
    "p6-b200": ("B200 180GB", {"48xlarge": 8}),
    "p6-b300": ("B300 288GB", {"48xlarge": 8}),
}
# fmt: on


def gpu_info(instance_type: str) -> Optional[Tuple[str, int]]:
    """Return ``(GPU name, GPU count)`` for an instance type, or None when it is not mapped."""
    family, _, size = instance_type.partition(".")
    name, sizes = _INSTANCE_GPUS.get(family, ("", {}))
    return (name, sizes[size]) if size in sizes else None


def derive_tp(model: str, instance_type: str, spec: Dict[str, Any]) -> int:
    """Return the tensor-parallel degree (>= 1) for `model` on the landed box.

    Uses the largest common divisor of the model's attention-head count and the
    landed GPU count, falling back to ``spec["tp"]`` (default 1) when either is
    unknown.

    Args:
        spec: Deploy spec providing fallback tensor parallelism.
    """
    heads = MODEL_ATTENTION_HEADS.get(model)
    gpu = gpu_info(instance_type)
    if heads is None or gpu is None:
        if heads is not None and instance_type:
            # The dangerous fallback: if a lane's hunt spans mapped AND
            # unmapped types, the spec tp used here differs from the derived
            # tp on the mapped box -- a silent mid-lane tp change, so warn
            # loudly and get the gap mapped.
            logging.warning(
                f"derive_tp: instance type {instance_type!r} not in "
                f"_INSTANCE_GPUS; falling back to spec tp="
                f"{spec.get('tp', 1)} for {model!r} -- add the type's GPU "
                "count to keep tp derivation consistent across a lane"
            )
        return spec.get("tp", 1)
    gpus = gpu[1]
    tp = max(1, math.gcd(heads, gpus))
    if tp < gpus:
        # Correct but wasteful: head divisibility strands GPUs (20 heads on an
        # 8-GPU box give tp=4, idling four). Warn loudly so a half-used
        # expensive box stays visible.
        logging.warning(
            f"derive_tp: {model!r} on {instance_type} uses tp={tp} of {gpus} "
            f"GPUs ({heads} attention heads don't divide further) -- "
            f"{gpus - tp} GPUs will sit idle"
        )
    return tp


#: Optional hardware pin, ``"<gpu-name-substring>:<count>"`` (e.g.
#: ``"L40S:1"``). When set, a lane REFUSES to serve on a box whose silicon
#: does not match.
#:
#: WHY: widening ``EC2_INSTANCE_TYPES`` to escape a capacity wall is a silent
#: confound -- a wider list can land a lane on a box with a different GPU
#: count, changing derived tp mid-lane. Pinning the silicon rather than the
#: instance size keeps a same-GPU substitution legal and refuses a
#: tp-changing one.
#:
#: Determinism scope: the pin is necessary but NOT sufficient. Measured:
#: nemotron-3-nano-4b was 8/8 bitwise-identical at a
#: fixed seed on one box, yet 0/8 across g6e.4xlarge vs g6e.2xlarge with
#: the SAME 1x L40S and tp=1 -- host vCPU/RAM change batching and thus
#: reduction order. The pin blocks silicon/tp swaps; it does not certify
#: cross-box reproducibility, so a lane that must be bit-reproducible also
#: needs the same instance SIZE.
EC2_REQUIRE_GPU: str = os.getenv("EC2_REQUIRE_GPU", "")


def _assert_required_gpu(state: Dict[str, Any], model: str) -> None:
    """Check that the landed box's GPU matches ``EC2_REQUIRE_GPU``.

    Runs before swapping so mismatched hardware produces no rows.

    Raises:
        RuntimeError: The instance type is not in ``_INSTANCE_GPUS`` or does
            not match the GPU pin.
    """
    if not EC2_REQUIRE_GPU:
        return
    want_name, _, want_count = EC2_REQUIRE_GPU.partition(":")
    itype = str(state.get("instance_type") or "")
    gpu = gpu_info(itype)
    if gpu is None:
        raise RuntimeError(
            f"EC2_REQUIRE_GPU={EC2_REQUIRE_GPU!r} is set but instance type "
            f"{itype!r} is not in this module's GPU table, so its silicon "
            "cannot be checked. Add it to _INSTANCE_GPUS or drop "
            "the pin -- refusing to serve unverified hardware."
        )
    got_name, got_count = gpu
    if want_name.strip() not in got_name or (
        want_count and got_count != int(want_count)
    ):
        raise RuntimeError(
            f"hardware pin violated for lane {model!r}: EC2_REQUIRE_GPU="
            f"{EC2_REQUIRE_GPU!r} but {itype} carries {got_count}x {got_name}.\n"
            "Serving here would generate rows on different silicon from the "
            "rest of the lane. Wait for the pinned hardware, or clear the pin "
            "deliberately and record the change."
        )


# Short, separate timeout for server_config()'s best-effort LIVE probes (vLLM
# /version, /metrics, the agent /status). Deliberately much shorter than the
# on-instance polling timeouts (_AGENT_POLL_S etc.): provenance fields are
# allowed to be missing, so a slow or dead endpoint must degrade a handful of
# them to None in seconds rather than stall an eval batch.
_SERVER_CONFIG_PROBE_TIMEOUT_S: int = 5


def _best_effort(call: Callable[[], _T]) -> Optional[_T]:
    """Return ``call()``, or None when it raises: provenance must never crash a lane."""
    try:
        return call()
    except Exception:  # noqa: BLE001
        return None


def _vllm_get(ip: str, vllm_api_key: str, path: str) -> requests.Response:
    """GET one vLLM path with the bearer token; raise on a non-2xx answer."""
    response = requests.get(
        f"http://{ip}:{EC2_VLLM_PORT}{path}",
        headers={"Authorization": f"Bearer {vllm_api_key}"},
        timeout=_SERVER_CONFIG_PROBE_TIMEOUT_S,
    )
    if not response.ok:
        raise RuntimeError(f"vLLM GET {path} was refused")
    return response


def _fetch_vllm_version(ip: str, vllm_api_key: str) -> Optional[str]:
    """Return the ``version`` string from vLLM's ``GET /version``, or None."""
    return _best_effort(
        lambda: _vllm_get(ip, vllm_api_key, "/version").json().get("version")
    )


def _fetch_vllm_cache_config(ip: str, vllm_api_key: str) -> Optional[List[str]]:
    """Return the raw Prometheus line(s) mentioning ``cache_config_info``, or None.

    Raw lines survive changing vLLM metric labels.
    """
    lines = _best_effort(
        lambda: [
            line
            for line in _vllm_get(ip, vllm_api_key, "/metrics").text.splitlines()
            if "cache_config_info" in line and not line.startswith("#")
        ]
    )
    return lines or None


def _fetch_agent_fingerprint(
    state: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[List[str]]]:
    """Return ``/status``'s ``"fingerprint"`` and attention-backend log lines.

    Best-effort probes use no retries; backend logs come from a moving
    ``log_tail`` window. Each element is None if unavailable.
    """
    timeout = _SERVER_CONFIG_PROBE_TIMEOUT_S
    status = _best_effort(
        lambda: _agent(state, "GET", "/status", timeout=timeout, connect_retries=0)
    )
    if status is None:
        return None, None
    backend_lines = _best_effort(
        lambda: [
            line.strip()
            for line in (status.get("log_tail") or "").splitlines()
            if "attention backend" in line.lower() or "attn_backend" in line.lower()
        ]
    )
    return status.get("fingerprint"), backend_lines or None


def server_config(model: str) -> Optional[Dict[str, Any]]:
    """Return a serving-stack snapshot for `model`, for result provenance.

    Call inside ``serve_model`` so provenance matches the serving box. Never
    raises because provenance must not crash a lane; returns None if snapshot
    assembly raises an exception. Missing or unreadable state files yield a
    snapshot with None fields rather than None.
    """
    try:
        state = _load_state() or {}
        spec = EC2_DEPLOY_SPECS.get(model, {})
        itype = state.get("instance_type") or ""
        gpu = gpu_info(itype)
        # The ACTUAL launched argv, not the (possibly since-edited) spec --
        # see serve_model's "last_serve" stash. Trusted only when it names
        # THIS model, so a previous swap on the same box is never
        # misattributed.
        served = state.get("last_serve") or {}
        if served.get("model") != model:
            served = {}

        # Live probes are attempted only with enough state to reach the box
        # at all; otherwise short-circuit to None without a doomed call.
        ip = state.get("public_ip")
        vllm_key = state.get("vllm_api_key")
        vllm_version = vllm_cache_config = agent_fp = attention_backend = None
        if ip and vllm_key:
            vllm_version = _fetch_vllm_version(ip, vllm_key)
            vllm_cache_config = _fetch_vllm_cache_config(ip, vllm_key)
        if ip:
            agent_fp, attention_backend = _fetch_agent_fingerprint(state)

        return {
            "instance_type": itype or None,
            "gpu": f"{gpu[1]}x {gpu[0]}" if gpu else None,
            # From last_serve like its siblings, never re-derived live: a
            # reattach onto a different instance type or a spec edit would
            # otherwise stamp a tp the completions never ran under.
            "tp": served.get("tp"),
            "region": state.get("region"),
            "availability_zone": state.get("availability_zone"),
            "instance_id": state.get("instance_id"),
            "vllm_image": EC2_VLLM_IMAGE,
            "hf_model_id": spec.get("hf_model_id"),
            "vllm_args": served.get("vllm_args"),
            "max_model_len": served.get("max_model_len"),
            "served_at": served.get("served_at"),
            "vllm_version": vllm_version,
            "vllm_cache_config": vllm_cache_config,
            "attention_backend_log": attention_backend,
            "agent_fingerprint": agent_fp,
            "vllm_image_digest": ((agent_fp or {}).get("image_repo_digests") or [None])[
                0
            ],
            # Guarded individually, not just by the function-wide except below:
            # both parse an env var, and a malformed override (e.g.
            # EC2_STREAM_COMPLETIONS=maybe) must degrade only THIS
            # field to None, not blank the whole already-computed snapshot.
            "max_parallel_requests": _best_effort(_CLIENT._default_max_parallel),
            "stream": _best_effort(lambda: _CLIENT._flag("STREAM_COMPLETIONS")),
        }
    except Exception:  # noqa: BLE001 -- see Notes: provenance never crashes a lane
        logging.warning(
            "server_config: could not snapshot the serving config", exc_info=True
        )
        return None


# ---------------------------------------------------------------------------
# Internal poll/timeout tuning: an implementation detail, NOT
# env-configurable like the EC2_* knobs above. These bound how chattily this
# module polls AWS and the instance; a notebook run should not tune them.
# ---------------------------------------------------------------------------
# _wait_public_ip: budget and cadence for DescribeInstances reporting a
# public IP after launch.
_WAIT_IP_TIMEOUT_S: int = 300
_WAIT_IP_POLL_S: int = 5
# Consecutive "absent" DescribeInstances polls tolerated before concluding
# the instance is really gone (~30s at _WAIT_IP_POLL_S=5; the
# eventual-consistency window is typically a few seconds).
_ABSENT_STREAK_LIMIT: int = 6
# _wait_agent: /status retry cadence, and how often it additionally confirms
# via DescribeInstances that the instance is still alive. 6 polls * 10s is one
# extra DescribeInstances per minute -- cheap insurance against silently
# polling a dead box for the whole timeout instead of failing fast.
_AGENT_POLL_S: int = 10
_AGENT_PROGRESS_EVERY_N_POLLS: int = 6
# _wait_model_ready: /status re-poll cadence while a model loads (the
# checkpoint download dominates; see the function's docstring).
_MODEL_READY_POLL_S: int = 15
# list_models(): inherits openai_compat.METADATA_TIMEOUT_S through
# metadata_get's default parameter.


# ---------------------------------------------------------------------------
# Local state file (instance identity + secrets); shared by both paths
# ---------------------------------------------------------------------------


def _state_path() -> Path:
    """Return the state-file path; the env override is honored at call time."""
    return Path(os.getenv("EC2_STATE_FILE", str(_DEFAULT_STATE_FILE))).expanduser()


def _load_state() -> Optional[Dict[str, Any]]:
    """Return the saved instance state, or None when absent/corrupt."""
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_state(state: Dict[str, Any]) -> None:
    """Write the state file, owner-only from the moment it is created.

    ``os.open`` prevents a write-before-chmod window for stored secrets.
    """
    path = _state_path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # re-assert before os.fdopen takes the descriptor
    with os.fdopen(fd, "w") as file:
        file.write(json.dumps(state, indent=2) + "\n")


def _clear_state(instance_id: Optional[str] = None) -> None:
    """Remove the local state file, unless another instance has claimed it.

    Args:
        instance_id: Instance being torn down; if given, only removes the file
            when it records this instance.
    """
    try:
        if instance_id is not None:
            current = _load_state()
            if current is not None and current.get("instance_id") != instance_id:
                logging.info(
                    f"_clear_state: keeping state for {current.get('instance_id')}; "
                    f"it is not {instance_id}, the instance being torn down."
                )
                return
        _state_path().unlink()
    except OSError:
        pass


def _require_state() -> Dict[str, Any]:
    state = _load_state()
    if state is None:
        raise RuntimeError(
            f"No EC2 instance state found at {_state_path().resolve()} "
            "(override via EC2_STATE_FILE). Run provision_spot_instance() -- it is "
            "idempotent: it reattaches to a live instance via the state file or the "
            "smolbench:experiment tag (recovering lost state from the instance's "
            "user-data) before it would ever launch a new box."
        )
    return state


def _endpoint() -> Tuple[str, str]:
    """Return the OpenAI-compatible base URL and the vLLM token, from ONE state snapshot.

    Resolved at call time, because the IP exists only after provisioning. The
    ``EC2_INFERENCE_BASE_URL`` and ``EC2_VLLM_API_KEY`` overrides win, and
    empty-string values (blanked keys.env lines) count as unset.
    """
    base = os.getenv("EC2_INFERENCE_BASE_URL")
    key = os.getenv("EC2_VLLM_API_KEY")
    if not base or not key:
        state = _require_state()
        base = base or f"http://{state['public_ip']}:{EC2_VLLM_PORT}/v1"
        key = key or state["vllm_api_key"]
    return base.rstrip("/"), key


# ---------------------------------------------------------------------------
# Inference path (requests only; no boto3)
# ---------------------------------------------------------------------------


def get_model_context_length(model: str) -> int:
    """Return the served context window from the spec's ``max_model_len``.

    Models without a deploy spec (or without ``max_model_len``) use
    ``EC2_CONTEXT_LENGTH``.
    """
    spec = EC2_DEPLOY_SPECS.get(model)
    if spec and "max_model_len" in spec:
        return spec["max_model_len"]
    return EC2_CONTEXT_LENGTH


def list_models(model: str = "") -> List[str]:
    """Return the ``data[].id`` values from vLLM's ``GET /v1/models``.

    Args:
        model: Accepted and ignored.
    """
    base, key = _endpoint()
    response = metadata_get(f"{base}/models", key, check_status=True)
    return [m["id"] for m in response.get("data", [])]


def _raise_endpoint_unreachable(err: Exception) -> NoReturn:
    """Raise an actionable error after repeated connection failures.

    Distinguishes, best-effort via lazy boto3, the two common causes: the spot
    instance was interrupted/terminated, or the caller's public IP changed so
    the security group blocks them. Works without AWS credentials by degrading
    any boto3 error to the generic message.

    Args:
        err: Last connection failure, chained as the exception cause.
    """
    state = _load_state()
    detail = "no state file; EC2_INFERENCE_BASE_URL override in use?"
    if state is not None:
        detail = f"instance {state.get('instance_id', '?')} state could not be checked"
        try:
            ec2 = _ec2_client(state.get("region", AWS_REGION))  # lazy boto3 inside
            reservations = ec2.describe_instances(InstanceIds=[state["instance_id"]])[
                "Reservations"
            ]
            instances = reservations[0]["Instances"] if reservations else []
            # Not _describe_instance: a raw ClientError must reach
            # the `except Exception` below and keep the generic detail.
            inst_state = _state_name(instances[0] if instances else None)
            if inst_state not in ("pending", "running"):
                raise RuntimeError(
                    f"EC2 spot instance {state['instance_id']} is {inst_state} -- likely a "
                    "spot interruption (or the idle watchdog fired). Re-run "
                    "provision_spot_instance() and re-run this section; results of "
                    "completed sections are already serialized."
                ) from err
            detail = f"instance {state['instance_id']} is {inst_state}"
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 -- diagnosis only, never mask
            detail = f"instance-state check failed: {type(exc).__name__}: {exc}"
    raise RuntimeError(
        f"Inference endpoint unreachable after {EC2_MAX_CONNECTION_FAILURES} consecutive "
        f"connection failures ({detail}). If the instance is running, your public IP "
        "probably changed and the security group is blocking you: re-run "
        "provision_spot_instance() to re-authorize your current IP."
    ) from err


def _connection(model: str) -> Tuple[str, str]:
    """Return the chat-completions URL and vLLM token from one state snapshot.

    ``ChatClient.connection`` calls this once per request attempt, so a spot
    instance re-provisioned mid-retry-loop is picked up on the next attempt,
    and the URL and token can never come from two different state versions.
    """
    base, key = _endpoint()
    return f"{base}/chat/completions", key


_CLIENT = ChatClient(
    name="EC2 endpoint",
    env_prefix="EC2",
    connection=_connection,
    context_length=get_model_context_length,
    # Injecting the spec-level prompt here keeps the notebook's user prompts
    # byte-identical across archetypes.
    system_prompt=lambda model: EC2_DEPLOY_SPECS.get(model, {}).get("system_prompt"),
    retry_backoff_s=EC2_RETRY_BACKOFF_SECONDS,
    # (connect, read): a short connect fails fast on a dead box, a long read
    # covers genuine long CoT generations (see the constants' comments).
    connect_timeout_s=EC2_CONNECT_TIMEOUT_SECONDS,
    read_timeout_s=EC2_REQUEST_TIMEOUT_SECONDS,
    # A self-managed spot endpoint can vanish (interruption, watchdog,
    # caller-IP drift), so unlike managed providers this caps connection-level
    # failures instead of retrying forever against a dead box, and diagnoses
    # the cause (spot reclaim vs. caller-IP drift) in the raised error.
    max_connection_failures=EC2_MAX_CONNECTION_FAILURES,
    on_unreachable=_raise_endpoint_unreachable,
)

# The provider-facing API; see ChatClient.complete/evaluate. The
# plain-text <think> splitting that Nemotron-3 and EXAONE need (this study
# serves neither with a server-side reasoning parser) lives in the shared
# client, so every provider handles it identically.
complete = _CLIENT.complete
evaluate = _CLIENT.evaluate


# ---------------------------------------------------------------------------
# On-instance payloads (control agent, idle watchdog, cloud-init bootstrap)
# ---------------------------------------------------------------------------
# The payload programs and cloud-init templates are byte-exact assets in
# smolbench/core/ec2/payloads/; that package renders them (render_user_data),
# gzip-packs them (pack_user_data) for RunInstances' UserData kwarg, and
# documents their contract.


# ---------------------------------------------------------------------------
# EC2 spot provisioning / lifecycle (lazy boto3; opt-in)
# ---------------------------------------------------------------------------
# These functions import boto3/botocore internally (via _aws.fresh_client),
# so the inference path stays boto3-free.
# Each client is a FRESH boto3 Session per operation: boto3.client()'s default
# session caches credentials, so a refreshed ~/.aws/credentials (~12h IdP
# sessions) keeps raising RequestExpired until kernel restart. Rationale in
# _aws.fresh_client's docstring (shared with aws.py).

# ClientError codes that mean "this pool cannot fill the request right now"
# -- worth trying the next subnet or region -- as opposed to quota or genuine
# errors.
_CAPACITY_ERROR_CODES = frozenset(
    {
        "InsufficientInstanceCapacity",
        "SpotMaxPriceTooLow",
        "Unsupported",
        "UnfulfillableCapacity",
        "InsufficientFreeAddressesInSubnet",
    }
)


def _ec2_client(region: str) -> Any:
    """Return ``_aws.fresh_client("ec2", region)``.

    Every EC2 call site in this module goes through this local name, never
    ``_aws.fresh_client`` directly, so ``tests/core/test_ec2_provision.py``'s
    ``monkeypatch.setattr(ec2, "_ec2_client", ...)`` intercepts all of them.
    """
    return _aws.fresh_client("ec2", region)


_error_code = _aws.error_code


def _my_public_ip() -> str:
    return requests.get("https://checkip.amazonaws.com", timeout=10).text.strip()


def _resolve_ami(region: str) -> Tuple[str, str]:
    """Return (ami_id, root_device_name) for the region's latest DL Base GPU AMI."""
    ssm = _aws.fresh_client("ssm", region)
    ami = ssm.get_parameter(Name=EC2_AMI_SSM_PARAM)["Parameter"]["Value"]
    image = _ec2_client(region).describe_images(ImageIds=[ami])["Images"][0]
    return ami, image["RootDeviceName"]


def _offers_instance_type(region: str, instance_type: str) -> bool:
    offers = _ec2_client(region).describe_instance_type_offerings(
        LocationType="region",
        Filters=[{"Name": "instance-type", "Values": [instance_type]}],
    )["InstanceTypeOfferings"]
    return bool(offers)


def _default_vpc_subnets(region: str) -> Tuple[Optional[str], List[Tuple[str, str]]]:
    """Return (default vpc id, [(subnet_id, az), ...]) for the region."""
    ec2 = _ec2_client(region)
    vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])[
        "Vpcs"
    ]
    if not vpcs:
        return None, []
    vpc_id = vpcs[0]["VpcId"]
    subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])[
        "Subnets"
    ]
    return vpc_id, sorted((s["SubnetId"], s["AvailabilityZone"]) for s in subnets)


def _authorize_ingress(region: str, group_id: str, ip: str) -> None:
    """Open EC2_VLLM_PORT and EC2_AGENT_PORT to ip/32; tolerate existing rules."""
    from botocore.exceptions import ClientError

    ec2 = _ec2_client(region)
    for port in (EC2_VLLM_PORT, EC2_AGENT_PORT):
        try:
            ec2.authorize_security_group_ingress(
                GroupId=group_id,
                IpPermissions=[
                    {
                        "IpProtocol": "tcp",
                        "FromPort": port,
                        "ToPort": port,
                        "IpRanges": [
                            {"CidrIp": f"{ip}/32", "Description": "smolbench caller"}
                        ],
                    }
                ],
            )
        except ClientError as err:
            if _error_code(err) != "InvalidPermission.Duplicate":
                raise


def _ensure_security_group(region: str, vpc_id: str, ip: str) -> str:
    """Return the experiment security group's id, and create it if absent."""
    from botocore.exceptions import ClientError

    ec2 = _ec2_client(region)

    def find() -> Optional[str]:
        """Return the group's id, None when it does not exist (or is not visible yet)."""
        groups = ec2.describe_security_groups(
            Filters=[
                {"Name": "group-name", "Values": [EC2_SECURITY_GROUP_NAME]},
                {"Name": "vpc-id", "Values": [vpc_id]},
            ]
        )["SecurityGroups"]
        return groups[0]["GroupId"] if groups else None

    group_id = find()
    if group_id is None:
        try:
            group_id = ec2.create_security_group(
                GroupName=EC2_SECURITY_GROUP_NAME,
                Description="smolbench inference (vLLM + control agent), caller-IP scoped",
                VpcId=vpc_id,
            )["GroupId"]
        except ClientError as err:
            if _error_code(err) != "InvalidGroup.Duplicate":  # racing another run
                raise
            group_id = find()
            if group_id is None:  # the racer's group is not visible yet
                raise
    _authorize_ingress(region, group_id, ip)
    return group_id


def _ensure_bucket(bucket: str, region: str) -> None:
    """Create the S3 cache bucket if it is absent (private, default settings)."""
    from botocore.exceptions import ClientError

    s3 = _aws.fresh_client("s3", region)
    try:
        s3.head_bucket(Bucket=bucket)
        return
    except ClientError as err:
        code = _error_code(err)
        if code not in ("404", "NoSuchBucket"):
            # 403/301 is ambiguous: either the name exists in another account
            # or region (surfaced here rather than failing confusingly at
            # create), or HEAD is simply denied to scoped credentials (the
            # EC2-only operator key has no s3:*; instances reach the cache via
            # their instance profile, not the caller's). An account-id suffix
            # proves the bucket is ours, and sts:GetCallerIdentity needs no
            # policy, so the check works for the most restricted principal.
            if code == "403":
                account = _aws.fresh_client("sts", region).get_caller_identity()[
                    "Account"
                ]
                if bucket.endswith(account):
                    logging.info(
                        f"_ensure_bucket: HEAD s3://{bucket} -> 403 under scoped "
                        f"credentials; bucket name is suffixed with this account "
                        f"({account}), proceeding"
                    )
                    return
            raise RuntimeError(
                f"S3 bucket {bucket!r} exists but is not accessible from this "
                f"account/region (HEAD -> {code}); pick another EC2_S3_MODEL_CACHE."
            ) from err
    kwargs: Dict[str, Any] = {"Bucket": bucket}
    if region != "us-east-1":  # us-east-1 rejects an explicit LocationConstraint
        kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    s3.create_bucket(**kwargs)
    logging.info(f"_ensure_bucket: created s3://{bucket} in {region}")


def _find_tagged_instance() -> Optional[Tuple[str, Dict[str, Any]]]:
    """Find a live instance tagged for this experiment across EC2_REGIONS."""
    for region in EC2_REGIONS:
        reservations = _ec2_client(region).describe_instances(
            Filters=[
                {"Name": "tag:smolbench:experiment", "Values": [experiment_tag()]},
                {"Name": "instance-state-name", "Values": ["pending", "running"]},
            ]
        )["Reservations"]
        for reservation in reservations:
            for instance in reservation["Instances"]:
                return region, instance
    return None


def _decode_user_data(raw: bytes) -> str:
    """Decode already-base64-decoded user-data bytes into the rendered script.

    User-data ships gzip-compressed (``payloads.pack_user_data``), so gunzip
    first and fall back to plain UTF-8, since a live instance can outlive the
    code change that provisioned it. Both exceptions below land in
    ``_recover_state_from_instance``'s best-effort ``except Exception``.

    Raises:
        UnicodeDecodeError: ``raw`` is neither valid gzip nor valid UTF-8 text.
        EOFError: ``raw`` is gzip-magic-prefixed but truncated (the magic matches,
            so the ``BadGzipFile`` plain-text fallback is not taken).
    """
    try:
        return gzip.decompress(raw).decode()
    except gzip.BadGzipFile:
        return raw.decode()


def _recover_state_from_instance(
    region: str, instance: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Rebuild the state dict for a live instance whose state file was lost.

    The per-experiment secrets ride in the instance's user-data (the
    ``/etc/smolbench/env`` heredoc), so ``DescribeInstanceAttribute`` recovers
    them -- the in-account visibility the security model already accepts.
    Returns None when the user-data will not parse (a foreign or older-format
    instance), leaving the caller to refuse reuse.
    """
    import base64

    try:
        attr = _ec2_client(region).describe_instance_attribute(
            InstanceId=instance["InstanceId"], Attribute="userData"
        )
        user_data = _decode_user_data(base64.b64decode(attr["UserData"]["Value"]))
    except Exception as exc:  # noqa: BLE001 -- recovery is best-effort
        logging.warning(f"state recovery: could not read instance user-data: {exc}")
        return None
    # The env heredoc writes one NAME=value per line at column 0. The
    # embedded python scripts only ever reference these names via
    # os.environ, so a plain line scan is unambiguous.
    env: Dict[str, str] = {}
    for line in user_data.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in (
            "CONTROL_TOKEN",
            "VLLM_API_KEY",
            "IDLE_TIMEOUT_MIN",
            "S3_CACHE_URI",
        ):
            env.setdefault(key, value)
    security_groups = instance.get("SecurityGroups") or []
    if (
        not env.get("CONTROL_TOKEN")
        or not env.get("VLLM_API_KEY")
        or not security_groups
    ):
        return None
    launch_time = instance.get("LaunchTime")
    return {
        "instance_id": instance["InstanceId"],
        "region": region,
        "availability_zone": instance.get("Placement", {}).get("AvailabilityZone", "?"),
        "instance_type": instance.get("InstanceType", "?"),
        "public_ip": instance.get("PublicIpAddress"),
        "security_group_id": security_groups[0]["GroupId"],
        "control_token": env["CONTROL_TOKEN"],
        "vllm_api_key": env["VLLM_API_KEY"],
        "idle_timeout_min": int(env.get("IDLE_TIMEOUT_MIN") or EC2_IDLE_TIMEOUT_MIN),
        "s3_cache": env.get("S3_CACHE_URI", EC2_S3_MODEL_CACHE),
        # From DescribeInstances, not the user-data env: without it a
        # recovered in-block instance would be misread as outside the
        # capacity block and terminated on the next provision.
        "capacity_reservation_id": instance.get("CapacityReservationId"),
        "launched_at": (
            launch_time.strftime("%Y-%m-%dT%H:%M:%SZ") if launch_time else "?"
        ),
    }


def _describe_instance(region: str, instance_id: str) -> Optional[Dict[str, Any]]:
    """Return the full DescribeInstances record for one instance, or None.

    None covers both "never existed" and "aged out of the API"
    (``InvalidInstanceID.NotFound``, raised once a terminated instance's record
    expires, typically ~an hour after termination). Callers needing only the
    state Name should use ``_instance_state``.
    """
    from botocore.exceptions import ClientError

    try:
        reservations = _ec2_client(region).describe_instances(
            InstanceIds=[instance_id]
        )["Reservations"]
    except ClientError as err:
        if _error_code(err) == "InvalidInstanceID.NotFound":
            return None
        raise
    return next((i for r in reservations for i in r["Instances"]), None)


def _state_name(instance: Optional[Dict[str, Any]]) -> str:
    """Return an instance record's EC2 ``State.Name``, or "absent" when there is no record."""
    return (instance or {}).get("State", {}).get("Name", "absent")


def _instance_state(region: str, instance_id: str) -> str:
    """Return an instance's EC2 state name; "absent" also covers one aged out of the API."""
    return _state_name(_describe_instance(region, instance_id))


def _try_launch(region: str, kwargs: Dict[str, Any]) -> str:
    """Call ``run_instances``, with a fallback for spot rejecting the shutdown behavior.

    One-time spot instances terminate on OS shutdown regardless, so asking for
    ``InstanceInitiatedShutdownBehavior=terminate`` is belt-and-braces; some API
    paths reject the combination, and this then retries without it.

    Returns:
        Launched EC2 instance ID.
    """
    from botocore.exceptions import ClientError

    ec2 = _ec2_client(region)
    try:
        response = ec2.run_instances(**kwargs)
    except ClientError as err:
        if (
            _error_code(err) in ("InvalidParameterCombination", "UnsupportedOperation")
            and "InstanceInitiatedShutdownBehavior" in kwargs
        ):
            retry_kwargs = {
                k: v
                for k, v in kwargs.items()
                if k != "InstanceInitiatedShutdownBehavior"
            }
            response = ec2.run_instances(**retry_kwargs)
        else:
            raise
    return response["Instances"][0]["InstanceId"]


def _wait_public_ip(
    region: str, instance_id: str, timeout_s: int = _WAIT_IP_TIMEOUT_S
) -> str:
    """Poll DescribeInstances (via ``_aws.poll_until``) for a public IPv4.

    Args:
        timeout_s: Polling timeout in seconds.

    Returns:
        Public IPv4 address.

    Raises:
        RuntimeError: The instance went ``shutting-down``, ``terminated``, or
            stayed ``absent`` for ``_ABSENT_STREAK_LIMIT`` consecutive polls
            before getting an IP.
        TimeoutError: No public IP within ``timeout_s``.
    """

    absent_streak = 0

    def check() -> Optional[str]:
        nonlocal absent_streak
        instance = _describe_instance(region, instance_id)
        inst_state = _state_name(instance)
        if inst_state == "absent":
            # Eventual consistency: a just-launched instance can be invisible
            # for seconds; a reclaimed one stays "terminated" for ~an hour.
            absent_streak += 1
            if absent_streak < _ABSENT_STREAK_LIMIT:
                return None
        else:
            absent_streak = 0
        if inst_state in ("shutting-down", "terminated", "absent"):
            raise RuntimeError(
                f"instance {instance_id} went {inst_state} right after launch "
                "(spot reclaimed?); re-run provision_spot_instance()."
            )
        ip = (instance or {}).get("PublicIpAddress")
        return ip or None

    def on_timeout() -> TimeoutError:
        return TimeoutError(f"instance {instance_id} got no public IP in {timeout_s}s")

    return _aws.poll_until(
        check, timeout_s=timeout_s, interval_s=_WAIT_IP_POLL_S, on_timeout=on_timeout
    )


def _agent(
    state: Dict[str, Any],
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 120,
    connect_retries: int = 40,
) -> Dict[str, Any]:
    """Make one authenticated control-agent call; raise with the body on failure.

    Args:
        state: Needs ``public_ip`` and ``control_token``.
        payload: JSON request body.
        timeout: Request timeout in seconds.
        connect_retries: Extra attempts, 15s apart, on connect-level failures
            only.

    Returns:
        Parsed JSON response body.
    """
    for attempt in range(connect_retries + 1):
        try:
            response = requests.request(
                method,
                f"http://{state['public_ip']}:{EC2_AGENT_PORT}{path}",
                headers={"Authorization": f"Bearer {state['control_token']}"},
                json=payload,
                timeout=timeout,
            )
            break
        except requests.exceptions.ConnectionError:
            if attempt == connect_retries:
                raise
            time.sleep(15)
    if not response.ok:
        raise RuntimeError(
            f"agent {method} {path} -> {response.status_code}: {response.text[:2000]}"
        )
    return response.json()


def _wait_agent(
    state: Dict[str, Any], timeout_min: int = EC2_PROVISION_TIMEOUT_MIN
) -> None:
    """Wait for the control agent to answer after boot or reattach.

    Polls ``GET /status`` every ``_AGENT_POLL_S`` seconds; every
    ``_AGENT_PROGRESS_EVERY_N_POLLS`` polls it also confirms via
    DescribeInstances that the instance is alive, so a spot reclaim during
    boot fails fast instead of burning the whole budget.

    Args:
        state: Needs ``public_ip``, ``control_token``, ``region``, and
            ``instance_id``.
        timeout_min: Agent readiness deadline in minutes.

    Raises:
        RuntimeError: The liveness check found the instance no longer
            ``pending`` or ``running``.
        TimeoutError: The agent never answered within ``timeout_min``.
    """
    from botocore.exceptions import ClientError

    polls = 0

    def check() -> Optional[bool]:
        nonlocal polls
        try:
            _agent(state, "GET", "/status", timeout=5, connect_retries=0)
            logging.info(f"control agent up at {state['public_ip']}:{EC2_AGENT_PORT}")
            return True
        except (requests.exceptions.RequestException, RuntimeError):
            pass
        polls += 1
        if (
            polls % _AGENT_PROGRESS_EVERY_N_POLLS == 0
        ):  # every minute, make sure the box still exists
            try:
                inst_state = _instance_state(state["region"], state["instance_id"])
                if inst_state not in ("pending", "running"):
                    raise RuntimeError(
                        f"instance {state['instance_id']} went {inst_state} while waiting "
                        "for its agent (spot reclaimed?); re-run provision_spot_instance()."
                    )
            except ClientError:
                # A transient describe failure (throttling, a brief AWS-side
                # blip) must not abort the wait: swallow it and re-check on
                # the next progress poll. The RuntimeError just above
                # (instance genuinely gone) is not a ClientError, so it still
                # propagates out of check(), per poll_until's contract.
                pass
        return None

    def on_timeout() -> TimeoutError:
        return TimeoutError(
            f"control agent at {state['public_ip']}:{EC2_AGENT_PORT} not answering after "
            f"{timeout_min} min. Debug via the EC2 serial console / instance "
            "screenshot, or relaunch with EC2_KEY_NAME set for SSH; bootstrap "
            "logs to /var/log/smolbench-bootstrap.log on the instance."
        )

    _aws.poll_until(
        check,
        timeout_s=timeout_min * 60,
        interval_s=_AGENT_POLL_S,
        on_timeout=on_timeout,
    )


def _adopt_existing(my_ip: str) -> Optional[Dict[str, Any]]:
    """Reuse this experiment's live instance, or return None when there is none.

    The state file is tried first; a missing or corrupt one is normal, and one
    that records a dead instance is cleared. Otherwise a live instance tagged
    ``smolbench:experiment=experiment_tag()`` carries its own secrets in its
    user-data (see ``_recover_state_from_instance``), so state is rebuilt from
    the instance rather than stranding a $30-45/h box. Either way: authorize
    ingress for ``my_ip``, refresh and persist ``public_ip``, and block until
    the agent answers.

    Returns:
        The refreshed, already-saved state dict, or None.

    Raises:
        RuntimeError: A live tagged instance has unusable control-agent user
            data.
    """
    state, how = _load_state(), "reattached to"
    if state is not None:
        instance = _describe_instance(state["region"], state["instance_id"])
        inst_state = _state_name(instance)
        if inst_state not in ("pending", "running"):
            logging.info(
                f"provision_spot_instance: stale state ({state['instance_id']} is {inst_state}); relaunching."
            )
            _clear_state()
            state = None
    if state is None:
        found = _find_tagged_instance()
        if found is None:
            return None
        region, instance = found
        state, how = (
            _recover_state_from_instance(region, instance),
            "recovered (from its user-data)",
        )
        if state is None:
            name = next(
                (t["Value"] for t in instance.get("Tags", []) if t["Key"] == "Name"),
                "?",
            )
            raise RuntimeError(
                f"Found live instance {instance['InstanceId']} (Name={name}, "
                f"{instance.get('InstanceType', '?')} @ {region}, launched "
                f"{instance.get('LaunchTime', '?')}) tagged "
                f"smolbench:experiment={experiment_tag()}, but no local state file, and its "
                "user-data could not be parsed for the control token, so it cannot be "
                "reused. If it is someone else's run (or a test) wait for it to "
                "finish/self-terminate; otherwise run shutdown_instance() to terminate it, "
                "then provision again."
            )
    region = state["region"]
    _authorize_ingress(region, state["security_group_id"], my_ip)
    state["public_ip"] = instance.get("PublicIpAddress") or _wait_public_ip(
        region, state["instance_id"]
    )
    _save_state(state)
    _wait_agent(state)
    logging.info(
        f"provision_spot_instance: {how} {state['instance_id']} "
        f"({state['instance_type']} @ {region}, {state['public_ip']})"
    )
    return state


def _spot_price_map(
    region: str, instance_types: List[str]
) -> Dict[Tuple[str, str], float]:
    """Return ``{(instance_type, az): usd_per_hour}`` for ``region``, ``{}`` on failure.

    The newest observation wins (``describe_spot_price_history`` returns rows
    newest-first). Strictly best-effort: any API failure returns ``{}`` and the
    capacity hunt degrades to price-blind, because pricing must never cost a
    lane its box.
    """
    try:
        resp = _ec2_client(region).describe_spot_price_history(
            InstanceTypes=instance_types,
            ProductDescriptions=["Linux/UNIX"],
        )
        prices: Dict[Tuple[str, str], float] = {}
        for row in resp.get("SpotPriceHistory", []):
            prices.setdefault(
                (row["InstanceType"], row["AvailabilityZone"]), float(row["SpotPrice"])
            )
        return prices
    except Exception as exc:  # noqa: BLE001 -- pricing is advisory only
        logging.info(
            f"_spot_price_map: {region} lookup failed ({exc}); hunting price-blind"
        )
        return {}


class _RegionResources(NamedTuple):
    """What a launch needs from one region, looked up once per provision."""

    #: ``(subnet id, availability zone)`` pairs of the default VPC.
    subnets: List[Tuple[str, str]]
    ami: str
    root_device: str
    group_id: str


def _region_resources(
    region: str, my_ip: str, az: Optional[str] = None
) -> Optional[_RegionResources]:
    """Resolve one region's launch resources, creating its security group if absent.

    Args:
        my_ip: Caller's public IP, admitted by the security group.
        az: Keep only this availability zone's subnets; None keeps all.

    Returns:
        The resources; None when the default VPC has no such subnet, and then
        nothing was looked up or created beyond the subnets.
    """
    vpc_id, subnets = _default_vpc_subnets(region)
    if az is not None:
        subnets = [pair for pair in subnets if pair[1] == az]
    if vpc_id is None or not subnets:
        return None
    return _RegionResources(
        subnets, *_resolve_ami(region), _ensure_security_group(region, vpc_id, my_ip)
    )


def _run_instances_kwargs(
    resources: _RegionResources,
    instance_type: str,
    subnet_id: str,
    *,
    volume_gb: int,
    user_data: bytes,
    iam_profile: Optional[str],
    capacity_reservation_id: Optional[str] = None,
    max_price: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the ``run_instances`` kwargs for one launch attempt.

    Pure and side-effect-free (no AWS calls). Describes a one-time Spot
    instance with ``InstanceInitiatedShutdownBehavior=terminate``
    (``_try_launch`` retries without it when an API path rejects the
    combination), a single ENI with a public IP in the experiment's security
    group, and a gp3 root volume tuned from ``EC2_ROOT_VOLUME_*``. Per-attempt
    values are parameters; experiment-wide ones (root-volume throughput/IOPS,
    the experiment tag, the optional SSH key pair, and ``EC2_MARKET``) come
    from module-level settings.

    Args:
        subnet_id: Pins the AZ for this attempt.
        volume_gb: Root volume size in GiB.
        user_data: Gzip-compressed cloud-init script
            (``payloads.pack_user_data``).
        iam_profile: Instance profile for the S3 model cache.
        capacity_reservation_id: Purchased EC2 Capacity Block ID; overrides
            ``EC2_MARKET`` with ``capacity-block``.
        max_price: Spot bid ceiling in USD/hour as the API's string; None omits
            ``MaxPrice``, leaving EC2's on-demand-price ceiling.
    """
    kwargs: Dict[str, Any] = {
        "ImageId": resources.ami,
        "InstanceType": instance_type,
        "MinCount": 1,
        "MaxCount": 1,
        "InstanceMarketOptions": {
            "MarketType": "spot",
            "SpotOptions": {
                "SpotInstanceType": "one-time",
                "InstanceInterruptionBehavior": "terminate",
                # MaxPrice is added below only when the caller derived a cap;
                # without it EC2 keeps its default on-demand-price ceiling.
            },
        },
        "InstanceInitiatedShutdownBehavior": "terminate",
        "NetworkInterfaces": [
            {
                "DeviceIndex": 0,
                "SubnetId": subnet_id,
                "Groups": [resources.group_id],
                "AssociatePublicIpAddress": True,
                "DeleteOnTermination": True,
            }
        ],
        "BlockDeviceMappings": [
            {
                "DeviceName": resources.root_device,
                "Ebs": {
                    "VolumeSize": volume_gb,
                    "VolumeType": "gp3",
                    "Throughput": EC2_ROOT_VOLUME_THROUGHPUT,
                    "Iops": EC2_ROOT_VOLUME_IOPS,
                    "DeleteOnTermination": True,
                },
            }
        ],
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "smolbench:experiment", "Value": experiment_tag()},
                    {"Key": "Name", "Value": f"smolbench-{experiment_tag()}"},
                ],
            }
        ],
        "UserData": user_data,
    }
    if capacity_reservation_id:
        kwargs["InstanceMarketOptions"] = {"MarketType": "capacity-block"}
        kwargs["CapacityReservationSpecification"] = {
            "CapacityReservationTarget": {
                "CapacityReservationId": capacity_reservation_id
            }
        }
    elif EC2_MARKET == "on-demand":
        # On-demand = ABSENCE of InstanceMarketOptions (there is no
        # MarketType="on-demand"); MaxPrice goes with it. Instance type, GPU
        # count and tp stay IDENTICAL to the spot box; shutdown-terminate and
        # the idle watchdog still apply (see EC2_MARKET for why that
        # matters more here).
        kwargs.pop("InstanceMarketOptions", None)
    elif max_price:
        kwargs["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] = max_price
    if EC2_KEY_NAME:
        kwargs["KeyName"] = EC2_KEY_NAME
    if iam_profile:
        kwargs["IamInstanceProfile"] = {"Name": iam_profile}
    return kwargs


def _launch_fresh(
    instance_types: Tuple[str, ...],
    regions: Tuple[str, ...],
    volume_gb: int,
    idle_timeout_min: int,
    max_lifetime_min: int,
    my_ip: str,
) -> Dict[str, Any]:
    """Launch a new instance into a capacity block or by hunting Spot capacity.

    Runs only when ``_adopt_existing`` finds nothing to reuse. Generates fresh
    per-experiment secrets (control token, vLLM API key), optionally provisions
    the S3 model-cache bucket and instance profile, renders the cloud-init
    user-data once, then hunts capacity type-major: every region (and every
    default-VPC subnet/AZ within it) for the first instance type before falling
    back to the next. Per-region resources (AMI, security group, subnets) are
    resolved once and cached. Every argument arrives already defaulted from the
    matching ``EC2_*`` constant.

    Args:
        instance_types: Instance types to try in priority order.
        volume_gb: Root volume size in GiB.
        idle_timeout_min: Watchdog budget in minutes.
        max_lifetime_min: Boot-scheduled-halt budget in minutes.
        my_ip: Caller's public IP, resolved once by the caller.

    Returns:
        The new instance's state dict.

    Raises:
        RuntimeError: No ``(instance_type, region)`` combination yielded
            capacity.
    """
    control_token = secrets.token_urlsafe(32)
    vllm_api_key = secrets.token_urlsafe(32)
    hf_token = os.getenv("HF_TOKEN", "")
    # Baked into user-data, so it CANNOT be injected after provisioning. All
    # default EC2_DEPLOY_SPECS repos are ungated, so empty is fine; a
    # set-but-INVALID token breaks even ungated downloads.
    if not hf_token:
        logging.warning(
            "HF_TOKEN is not set. The default deploy specs are all ungated, so "
            "this is fine -- but gated checkpoints added to EC2_DEPLOY_SPECS "
            "would fail to download, and the token cannot be injected after "
            "provisioning."
        )
    iam_profile: Optional[str] = None
    if EC2_S3_MODEL_CACHE:
        try:
            bucket = parse_s3_uri(EC2_S3_MODEL_CACHE)[0]
        except ValueError as err:
            raise ValueError(f"EC2_S3_MODEL_CACHE: {err}") from None
        _ensure_bucket(bucket, EC2_S3_CACHE_REGION)
        # IAM is eventually consistent: 12 s is empirically enough for a
        # just-created role or profile to become usable by RunInstances.
        iam_profile = _aws.ensure_instance_profile(EC2_INSTANCE_ROLE_NAME, bucket, 12)
        logging.info(
            f"provision_spot_instance: S3 model cache at {EC2_S3_MODEL_CACHE} "
            f"(instance profile {iam_profile})"
        )
    # Gzip-compressed: the raw render exceeds EC2's 16 KB user-data cap
    # (see _run_instances_kwargs' user_data entry for the encoding contract).
    user_data = pack_user_data(
        render_user_data(
            control_token=control_token,
            vllm_api_key=vllm_api_key,
            hf_token=hf_token,
            idle_timeout_min=idle_timeout_min,
            startup_grace_min=EC2_STARTUP_GRACE_MIN,
            max_lifetime_min=max_lifetime_min,
            image=EC2_VLLM_IMAGE,
            s3_cache_uri=EC2_S3_MODEL_CACHE,
            vllm_port=EC2_VLLM_PORT,
        )
    )

    from botocore.exceptions import (
        ClientError,  # lazy: keep the inference path boto3-free
    )

    request = functools.partial(
        _run_instances_kwargs,
        volume_gb=volume_gb,
        user_data=user_data,
        iam_profile=iam_profile,
    )

    def launched(
        instance_id: str,
        region: str,
        az: str,
        instance_type: str,
        resources: _RegionResources,
        **reservation: str,
    ) -> Dict[str, Any]:
        """Record a launched instance, wait for its agent, and return its state."""
        public_ip = _wait_public_ip(region, instance_id)
        state = {
            "instance_id": instance_id,
            "region": region,
            "availability_zone": az,
            "instance_type": instance_type,
            "public_ip": public_ip,
            "security_group_id": resources.group_id,
            "control_token": control_token,
            "vllm_api_key": vllm_api_key,
            "idle_timeout_min": idle_timeout_min,
            "s3_cache": EC2_S3_MODEL_CACHE,
            **reservation,
            "launched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _save_state(state)
        logging.info(
            f"provision_spot_instance: launched {instance_id} "
            f"({instance_type} @ {az}, {public_ip}); waiting for its agent ..."
        )
        _wait_agent(state)
        return state

    # A purchased Capacity Block short-circuits the Spot hunt entirely: it
    # fixes region, AZ and instance type. Read at call time, not at import,
    # so the supervisor can set it per launch.
    cb_id = os.getenv("EC2_CAPACITY_RESERVATION", "")
    if cb_id:
        cb_region = os.getenv("EC2_CAPACITY_RESERVATION_REGION", "")
        if not cb_region:
            raise RuntimeError(
                "EC2_CAPACITY_RESERVATION is set but EC2_CAPACITY_RESERVATION_REGION "
                "is not; the reservation's region cannot be inferred."
            )
        cr = _ec2_client(cb_region).describe_capacity_reservations(
            CapacityReservationIds=[cb_id]
        )["CapacityReservations"][0]
        if cr["State"] != "active":
            # Worded to match the supervisor's drought grep, so a block short
            # of its start time is retried on the slow no-cap cadence.
            raise RuntimeError(
                f"InsufficientInstanceCapacity (capacity block {cb_id} is "
                f"{cr['State']!r}, not active yet; starts {cr.get('StartDate')})"
            )
        cb_type, cb_az = cr["InstanceType"], cr["AvailabilityZone"]
        resources = _region_resources(cb_region, my_ip, cb_az)
        if resources is None:
            raise RuntimeError(
                f"no default-VPC subnet in {cb_az} for capacity block {cb_id}"
            )
        logging.info(
            f"provision_spot_instance: launching {cb_type} into capacity block "
            f"{cb_id} @ {cb_az} (no Spot hunt)"
        )
        subnet_id = resources.subnets[0][0]
        kwargs = request(resources, cb_type, subnet_id, capacity_reservation_id=cb_id)
        instance_id = _try_launch(cb_region, kwargs)
        return launched(
            instance_id,
            cb_region,
            cb_az,
            cb_type,
            resources,
            capacity_reservation_id=cb_id,
        )

    # Price the whole hunt space up front (one best-effort call per region; {}
    # on failure = price-blind). Each type's cap = EC2_SPOT_BID_MULTIPLIER x
    # the median of its observed AZ prices across ALL hunted regions.
    spot_prices: Dict[str, Dict[Tuple[str, str], float]] = {
        r: _spot_price_map(r, list(instance_types)) for r in regions
    }
    type_caps: Dict[str, Optional[str]] = {}
    for _type in instance_types:
        observed = sorted(
            price
            for region_map in spot_prices.values()
            for (obs_type, _az), price in region_map.items()
            if obs_type == _type
        )
        if observed and EC2_SPOT_BID_MULTIPLIER > 0:
            median = observed[len(observed) // 2]
            type_caps[_type] = f"{EC2_SPOT_BID_MULTIPLIER * median:.4f}"
            logging.info(
                f"provision_spot_instance: {_type} bid cap ${type_caps[_type]}/h "
                f"({EC2_SPOT_BID_MULTIPLIER}x median of {len(observed)} AZ prices, "
                f"range ${observed[0]:.2f}-${observed[-1]:.2f})"
            )
        else:
            # No MaxPrice (on-demand ceiling): pricing lookup failed, or
            # EC2_SPOT_BID_MULTIPLIER <= 0 asked for it.
            type_caps[_type] = None
            if EC2_SPOT_BID_MULTIPLIER <= 0:
                logging.info(
                    f"provision_spot_instance: {_type} bidding UNCAPPED "
                    "(EC2_SPOT_BID_MULTIPLIER<=0) -- ceiling is the on-demand "
                    "price, the maximum EC2 allows."
                )

    region_info: Dict[str, Optional[_RegionResources]] = {}  # cached per-region lookups
    attempts: List[str] = []
    for instance_type in instance_types:
        for region in regions:
            if region not in region_info:
                region_info[region] = _region_resources(region, my_ip)
                if region_info[region] is None:
                    attempts.append(f"{region}: no default VPC/subnets")
            resources = region_info[region]
            if resources is None:
                continue
            if not _offers_instance_type(region, instance_type):
                attempts.append(f"{instance_type} @ {region}: not offered")
                continue
            # Cheapest AZ first; unpriced AZs keep their original order after
            # the priced ones (inf sorts last and the sort is stable).
            region_prices = spot_prices.get(region, {})
            subnets_by_price = sorted(
                resources.subnets,
                key=lambda pair, _rp=region_prices, _it=instance_type: _rp.get(
                    (_it, pair[1]), float("inf")
                ),
            )
            for subnet_id, az in subnets_by_price:
                kwargs = request(
                    resources,
                    instance_type,
                    subnet_id,
                    max_price=type_caps[instance_type],
                )
                try:
                    logging.info(
                        f"provision_spot_instance: trying {instance_type} in {az} ..."
                    )
                    instance_id = _try_launch(region, kwargs)
                except ClientError as err:
                    code = _error_code(err)
                    attempts.append(f"{instance_type} @ {az}: {code}")
                    if code == "MaxSpotInstanceCountExceeded":
                        # Per-region spot quota: no AZ in this region can help.
                        logging.info(
                            f"{region}: spot quota exhausted for {instance_type}; skipping region"
                        )
                        break
                    if code in _CAPACITY_ERROR_CODES:
                        continue
                    raise
                return launched(instance_id, region, az, instance_type, resources)

    raise RuntimeError(
        "No spot capacity for any (instance type, region) combination:\n  "
        + "\n  ".join(attempts)
        + "\nWiden EC2_INSTANCE_TYPES/EC2_REGIONS or retry later."
    )


def provision_spot_instance(
    instance_types: Optional[Tuple[str, ...]] = None,
    regions: Optional[Tuple[str, ...]] = None,
    volume_gb: Optional[int] = None,
    idle_timeout_min: Optional[int] = None,
    max_lifetime_min: Optional[int] = None,
) -> Dict[str, Any]:
    """Provision (or reattach to) the experiment's EC2 spot instance.

    Idempotent, so re-running the cell after a kernel restart is safe. Tries,
    in order, ``_adopt_existing`` (state-file box, else a live tagged one;
    re-authorizes the security group for the caller's current IP) and
    ``_launch_fresh`` (type-major capacity hunt). Each argument defaults to the
    matching ``EC2_*`` constant.

    When ``EC2_CAPACITY_RESERVATION`` is set the reservation is authoritative:
    a live instance outside that block is terminated rather than reused, since
    reuse would bill Spot on top of the already-paid block.

    Args:
        volume_gb: Root-volume size in GiB.
        idle_timeout_min: Idle watchdog timeout in minutes.
        max_lifetime_min: Maximum instance lifetime in minutes.

    Returns:
        State for the launched instance, persisted to ``EC2_STATE_FILE``.
    """
    instance_types = tuple(instance_types or EC2_INSTANCE_TYPES)
    regions = tuple(regions or EC2_REGIONS)
    volume_gb = volume_gb or EC2_ROOT_VOLUME_GB
    idle_timeout_min = idle_timeout_min or EC2_IDLE_TIMEOUT_MIN
    max_lifetime_min = max_lifetime_min or EC2_MAX_LIFETIME_MIN

    my_ip = _my_public_ip()
    cb_id = os.getenv("EC2_CAPACITY_RESERVATION", "")
    state = _adopt_existing(my_ip)
    if state is not None:
        if not cb_id or state.get("capacity_reservation_id") == cb_id:
            return state
        logging.info(
            f"provision_spot_instance: {state['instance_id']} is outside "
            f"capacity block {cb_id}; terminating it and launching in the "
            "block instead."
        )
        # wait=False: the block's capacity is independent of the dying box,
        # and a waiter timeout must not kill the whole provision.
        shutdown_instance(wait=False)
    return _launch_fresh(
        instance_types, regions, volume_gb, idle_timeout_min, max_lifetime_min, my_ip
    )


def _wait_model_ready(
    state: Dict[str, Any], model: str, timeout_min: int = EC2_SERVE_TIMEOUT_MIN
) -> None:
    """Poll the agent until vLLM answers /health for ``model``.

    First-time serves are dominated by the checkpoint download (hundreds of
    GB); cached swaps take minutes. On timeout the error reports the last
    polled ``container`` state and ``log_tail``.

    Args:
        timeout_min: Readiness timeout in minutes.
    """
    last_status: Dict[str, Any] = {}
    consec_failures = 0

    def check() -> Optional[bool]:
        nonlocal last_status, consec_failures
        # A single dropped /status must NOT abort the (up to hours-long)
        # wait: the caller's egress NAT rotates source IPs mid-run, and one
        # flap killed an arm whose stale serve script then raced the next
        # arm's container. Only a SOLID stretch of unreachability counts as
        # the box being gone: 20 consecutive misses, i.e. at least 5 min at
        # the 15s poll (longer, since each miss also burns its own timeout).
        try:
            status = _agent(state, "GET", "/status", timeout=30, connect_retries=0)
        except (requests.exceptions.RequestException, RuntimeError) as exc:
            # RuntimeError too: _agent raises it for any non-2xx reply, and a
            # transient 500/503 must count as a miss like a dropped
            # connection, not abort the wait (same pair _wait_agent catches).
            consec_failures += 1
            if consec_failures >= 20:
                raise RuntimeError(
                    f"agent unreachable {consec_failures}x in a row while waiting "
                    f"for {model!r} (box gone or caller blocked): {exc}"
                ) from exc
            return None
        consec_failures = 0
        last_status = status
        if status.get("healthy"):
            return True
        container = status.get("container")
        serve_rc = status.get("serve_rc")
        if container in ("exited", "dead"):
            # Include the launcher's own output: a container that dies
            # pre-entrypoint (bad mount, missing adapter file, OOM-kill)
            # leaves docker logs EMPTY, so the docker-run error lives only in
            # the serve script's output.
            raise RuntimeError(
                f"vLLM container for {model!r} exited during startup; docker logs tail:\n"
                f"{status.get('log_tail', '')}\n"
                f"launcher output tail:\n{status.get('serve_log_tail', '')}"
            )
        # "created" alongside a failed launcher rc is equally terminal:
        # the container exists but nothing will ever start it (an
        # orphaned launcher's docker run racing a swap's rm -f leaves a
        # name-conflicted "created" container and rc=125).
        if container in ("absent", "created") and serve_rc not in (None, 0):
            raise RuntimeError(
                f"docker run for {model!r} failed (rc={serve_rc}, container={container}); "
                f"launcher output:\n{status.get('serve_log_tail', '')}"
            )
        return None

    def on_timeout() -> TimeoutError:
        return TimeoutError(
            f"{model!r} not healthy after {timeout_min} min "
            f"(container={last_status.get('container')}); "
            f"docker logs tail:\n{last_status.get('log_tail', '')}"
        )

    _aws.poll_until(
        check,
        timeout_s=timeout_min * 60,
        interval_s=_MODEL_READY_POLL_S,
        on_timeout=on_timeout,
    )


#: Step bound (seconds) a capture serve sets through
#: ``VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS`` when the caller gives none. One
#: capture prefill of a ~87K-token cell takes about 300 s inside a single
#: forward, so vLLM's own bound would kill the engine.
DEFAULT_CAPTURE_EXECUTE_TIMEOUT_S: int = 3600
#: Lowest step bound a capture serve accepts: vLLM's own default with tensor
#: parallelism. A capture serve never runs with less.
MIN_CAPTURE_EXECUTE_TIMEOUT_S: int = 300


@dataclasses.dataclass(frozen=True)
class CaptureSettings:
    """Optional settings of one capture serve; every default leaves the serve's own value.

    Raises:
        ValueError: A field has an invalid type or value (a ``bool`` is never a
            number here).
    """

    #: ``VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS``, the seconds vLLM allows one model
    #: step: an int >= ``MIN_CAPTURE_EXECUTE_TIMEOUT_S``. None means
    #: ``DEFAULT_CAPTURE_EXECUTE_TIMEOUT_S``.
    execute_model_timeout_s: Optional[int] = None
    #: ``SMOLBENCH_ATTN_GATE_TOL``, in (0, 1). None leaves the plugin's own default.
    gate_tol: Optional[float] = None
    #: ``SMOLBENCH_ATTN_FILL=1``: the plugin completes partially stored captures.
    fill: bool = False
    #: Replaces the spec's ``--gpu-memory-utilization``, in (0, 1).
    gpu_memory_utilization: Optional[float] = None

    def __post_init__(self) -> None:
        timeout = self.execute_model_timeout_s
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, int)
            or timeout < MIN_CAPTURE_EXECUTE_TIMEOUT_S
        ):
            raise ValueError(
                "execute_model_timeout_s must be an int >= "
                f"{MIN_CAPTURE_EXECUTE_TIMEOUT_S}, got {timeout!r}"
            )
        if not isinstance(self.fill, bool):
            raise ValueError(f"fill must be a bool, got {self.fill!r}")
        for name in ("gate_tol", "gpu_memory_utilization"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, numbers.Real)
                or not 0 < value < 1  # also refuses NaN and infinity
            ):
                raise ValueError(
                    f"{name} must be a finite number in (0, 1), got {value!r}"
                )

    def apply(self, payload: Dict[str, Any], context_overridden: bool = False) -> None:
        """Turn a generation ``/serve`` payload into a capture one, in place.

        The study's own args stay identical to the generation serve, so the two
        differ only by the batched-token ceiling, the GPU share, ``env`` and ``files``.
        ``_spec`` already refuses the flags checked here, but a spec added to
        ``EC2_DEPLOY_SPECS`` as a plain dict, or changed after import, never went
        through it, and a wrong flag corrupts the capture without an error.

        Args:
            context_overridden: Whether the payload's ``max_model_len`` replaces
                the spec's; a spec's own batched-token ceiling must then equal it.

        Raises:
            ValueError: The args carry ``--kv-sharing-fast-prefill``,
                ``--enable-prefix-caching`` or ``--no-enforce-eager``, lack
                ``--no-enable-prefix-caching``, or carry a
                ``--max-num-batched-tokens`` that does not fit the context. The
                payload is then unchanged.
        """
        # Lazy import: capture-off callers never touch the plugin asset, and
        # an import-time read would turn a missing asset into an ImportError
        # for every eval.
        from smolbench.core.ec2.payloads import attention_capture_plugin_py

        model, max_len = payload["served_model_name"], payload["max_model_len"]
        # A copy, stored in the payload only once every check has passed.
        vllm_args = list(payload["vllm_args"])
        flags = parse_vllm_flags(vllm_args)
        if "--kv-sharing-fast-prefill" in flags:
            raise ValueError(
                f"{model!r}: --kv-sharing-fast-prefill cannot be combined with attention "
                "capture: KV-shared layers would skip the query positions the plugin "
                "captures."
            )
        # Prefix caching would split Nemotron-H's single prefill into two
        # forwards, which the capture hook would record as two sequences. The
        # enabling flag is refused wherever it stands: a later one would win.
        disabled = flags.get("--no-enable-prefix-caching")
        if (
            disabled is None
            or disabled.value is not None
            or "--enable-prefix-caching" in flags
        ):
            raise ValueError(
                f"{model!r}: attention capture requires --no-enable-prefix-caching, "
                "with no value and no --enable-prefix-caching beside it: "
                "a prefix-cache hit splits one prefill into two forwards, recorded "
                "as two sequences."
            )
        if "--no-enforce-eager" in flags:
            raise ValueError(
                f"{model!r}: --no-enforce-eager cannot be combined with attention "
                "capture: the plugin's hook cannot run inside a compiled graph."
            )
        # Each flag is added only when absent: a repeated one is at best noise to
        # vLLM's argument parser.
        if "--enforce-eager" not in flags:
            vllm_args.append("--enforce-eager")
        if "--max-num-batched-tokens" in flags:
            value = flags["--max-num-batched-tokens"].value
            try:
                present = int(value or "")
            except ValueError:
                raise ValueError(
                    f"{model!r}: --max-num-batched-tokens must be a plain integer, "
                    f"got {value!r}"
                ) from None
            if context_overridden and present != max_len:
                # The spec's flag is not rewritten, so a mismatch is the caller's to resolve.
                raise ValueError(
                    f"{model!r}: --max-num-batched-tokens {present} differs from the "
                    f"overridden max_model_len {max_len}; the ceiling must equal it."
                )
            if present < max_len:
                raise ValueError(
                    f"{model!r}: --max-num-batched-tokens {present} is below "
                    f"max_model_len {max_len}; attention capture needs one "
                    "un-chunked prefill."
                )
        else:
            vllm_args += ["--max-num-batched-tokens", str(max_len)]
        if self.gpu_memory_utilization is not None:
            # Replace the spec's own value, never repeat the flag. The appends
            # above left its span where it was.
            share = ["--gpu-memory-utilization", str(float(self.gpu_memory_utilization))]
            if "--gpu-memory-utilization" in flags:
                vllm_args[flags["--gpu-memory-utilization"].span] = share
            else:
                vllm_args += share
        # Container-side paths. The agent resolves `files` relpaths against
        # its /opt/hf-cache, which is bind-mounted at the container's
        # /root/.cache/huggingface -- one tree, two names -- so what the
        # client writes as "attn_plugin/..." vLLM reads as
        # "/root/.cache/huggingface/attn_plugin/...".
        env = {
            "PYTHONPATH": "/root/.cache/huggingface/attn_plugin",
            "VLLM_PLUGINS": "smolbench_attn",
            "SMOLBENCH_ATTN_DIR": "/root/.cache/huggingface/attn",
            # The plugin stamps this into every meta json, so an uploaded
            # capture names its own checkpoint instead of relying on the
            # reader to trust the S3 key it was filed under.
            "SMOLBENCH_ATTN_MODEL": model,
            # Design: one long prefill (a ~87K-token cell takes about 300 s
            # inside a single forward) outlasts vLLM's default step bound with
            # tensor parallelism, and vLLM then kills the engine. Always set,
            # so no capture serve runs on the default.
            "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS": str(
                self.execute_model_timeout_s or DEFAULT_CAPTURE_EXECUTE_TIMEOUT_S
            ),
        }
        if self.gate_tol is not None:
            # repr(float) round-trips exactly (0.05 -> "0.05").
            env["SMOLBENCH_ATTN_GATE_TOL"] = repr(float(self.gate_tol))
        if self.fill:
            # Design: fill is a serve-wide env var, not a per-job field. The
            # agent copies only a fixed set of job keys into the plugin's
            # current.json, and the agent ships in user-data, which is at its
            # size budget, so a new job key is not possible.
            env["SMOLBENCH_ATTN_FILL"] = "1"
        dist_info = "attn_plugin/smolbench_attn-0.1.dist-info"
        files = {
            # Read HERE, at serve time, not at import.
            "attn_plugin/smolbench_attn/__init__.py": attention_capture_plugin_py(),
            # The hand-written dist-info IS the discovery mechanism:
            # importlib.metadata finds distributions by scanning sys.path, so
            # a *.dist-info beside the package on PYTHONPATH is enough for
            # vLLM to see the vllm.general_plugins entry point in every
            # process it starts -- the tensor-parallel workers included,
            # which matters because each rank captures its own heads.
            f"{dist_info}/METADATA": (
                "Metadata-Version: 2.1\nName: smolbench-attn\nVersion: 0.1\n"
            ),
            f"{dist_info}/entry_points.txt": (
                "[vllm.general_plugins]\nsmolbench_attn = smolbench_attn:register\n"
            ),
        }
        payload.update(vllm_args=vllm_args, env=env, files=files)


@contextlib.contextmanager
def serve_model(
    model: str,
    timeout_min: Optional[int] = None,
    force: bool = False,
    capture: bool = False,
    max_model_len: Optional[int] = None,
    *,
    execute_model_timeout_s: Optional[int] = None,
    gate_tol: Optional[float] = None,
    fill: bool = False,
    gpu_memory_utilization: Optional[float] = None,
) -> Iterator[str]:
    """Point the provisioned instance's vLLM at ``model`` for a ``with`` body.

    Swaps the serving container (removing the previous model's), waits until
    the OpenAI endpoint is healthy on ``model``, then yields it. Exit tears
    nothing down (see the module docstring).

    Args:
        timeout_min: Health-wait budget in minutes; None means
            ``EC2_SERVE_TIMEOUT_MIN``.
        force: Whether to replace a healthy serving process for ``model``.
        capture: Serve the same checkpoint for attention capture rather than for
            generation: the spec's own args plus ``--enforce-eager`` and
            ``--max-num-batched-tokens <max_model_len>`` (each only when absent;
            every spec already carries the first through ``DETERMINISM_ARGS``),
            the capture plugin's environment, and the plugin package in the
            payload's ``files``. Eager mode is needed because the plugin wraps
            ``Attention.forward`` with tensor math and file IO, which cannot
            live inside vLLM's fullgraph compile. The batched-token ceiling must
            cover the full context because one un-chunked prefill is what puts
            a whole sequence's queries and keys into a single
            ``Attention.forward``; chunked prefill would split them and no
            complete softmax row would exist. The payload differs from the
            generation one, so the already-serving fast path (which compares
            the whole payload) swaps the container in both directions between
            the two serves of one checkpoint.
        max_model_len: Context length for this serve only, replacing the spec's
            (the ``EC2_DEPLOY_SPECS`` entry is not modified). None changes
            nothing. Must be an ``int`` (not ``bool``) with
            ``0 < max_model_len <= spec max_model_len``. With ``capture=True``
            the appended ``--max-num-batched-tokens`` equals it. The
            already-serving fast path compares the whole payload, so a
            different context swaps the container.
        execute_model_timeout_s: Capture-only, as are the three below; each is the
            ``CaptureSettings`` field of the same name.
        gate_tol: The plugin's gate tolerance.
        fill: Whether the plugin completes partially stored captures.
        gpu_memory_utilization: Replaces the spec's GPU memory share.

    Yields:
        Served model identifier.

    Raises:
        KeyError: ``model`` has no ``EC2_DEPLOY_SPECS`` entry.
        FileNotFoundError: ``capture=True`` and the plugin asset is missing.
            Raised while the payload is built, before ``/serve`` is posted, so
            the box is never left running vLLM with ``VLLM_PLUGINS`` set and no
            plugin to load.
        ValueError: ``max_model_len`` is not an int in
            ``(0, spec max_model_len]``, a capture setting has an invalid type
            or value, or one is given with ``capture=False``; raised before any
            state or agent access. Or, with ``capture=True``, the spec's args do
            not fit a capture (see ``CaptureSettings.apply``); raised before
            ``/serve`` is posted.
        RuntimeError: The instance became healthy serving something else.
    """
    spec = EC2_DEPLOY_SPECS.get(model)
    if spec is None:
        raise KeyError(
            f"No EC2_DEPLOY_SPECS entry for model {model!r}; "
            "add one with hf_model_id / tp / max_model_len."
        )
    # Validated before any state or agent access, so a bad override costs nothing.
    if max_model_len is not None:
        ceiling = spec.get("max_model_len", EC2_CONTEXT_LENGTH)
        if (
            isinstance(max_model_len, bool)
            or not isinstance(max_model_len, int)
            or not 0 < max_model_len <= ceiling
        ):
            raise ValueError(
                f"{model!r}: max_model_len must be an int with 0 < max_model_len <= "
                f"{ceiling}, got {max_model_len!r}"
            )
    given = {
        "execute_model_timeout_s": execute_model_timeout_s,
        "gate_tol": gate_tol,
        "fill": fill,
        "gpu_memory_utilization": gpu_memory_utilization,
    }
    if not capture:
        for setting in dataclasses.fields(CaptureSettings):
            if given[setting.name] is not setting.default:
                raise ValueError(
                    f"{model!r}: {setting.name} is capture-only; pass capture=True"
                )
    try:
        settings = CaptureSettings(**given)
    except ValueError as err:
        raise ValueError(f"{model!r}: {err}") from None
    state = _require_state()
    # BEFORE the swap: a mismatched box must not generate one row.
    _assert_required_gpu(state, model)
    serve_payload = {
        "served_model_name": model,
        "hf_model_id": spec["hf_model_id"],
        # Derived from the box that actually landed, not pinned per spec:
        # the hunt list can hand one lane boxes with different GPU counts.
        "tp": derive_tp(model, state.get("instance_type", ""), spec),
        "max_model_len": spec.get("max_model_len", EC2_CONTEXT_LENGTH),
        # HF_TOKEN is deliberately NOT in this payload: it was baked into
        # the instance at provision time, so it never crosses plain HTTP.
        "vllm_args": list(spec.get("vllm_args", [])),
    }
    if max_model_len is not None:
        # Per-call override on the payload copy; the global spec stays untouched.
        serve_payload["max_model_len"] = max_model_len
    if spec.get("adapters"):
        # LoRA adapters staged from S3 on the box before launch (see
        # _serve).
        serve_payload["adapters"] = [dict(a) for a in spec["adapters"]]
    if capture:
        settings.apply(serve_payload, context_overridden=max_model_len is not None)
    if not force:
        # Decide BEFORE yielding: the yield must sit outside this try, or an
        # exception raised by the with-body would be swallowed here and the
        # generator would fall through to a second serve/yield.
        #
        # "Already serving" also requires the recorded launch payload to
        # match: the served name alone cannot tell a 32k container from a
        # 128k one, so after a spec edit a re-run must swap, not skip. No
        # record (older state file, or another client served) means swap.
        try:
            # connect_retries=0 like every other probe: a throw-away check
            # must not block ~10 min (40 retries x 15s) on an unreachable box.
            already_serving = (
                bool(
                    _agent(state, "GET", "/status", timeout=15, connect_retries=0).get(
                        "healthy"
                    )
                )
                and list_models() == [model]
                and state.get("serving") == serve_payload
            )
        except (requests.exceptions.RequestException, RuntimeError):
            already_serving = False
        if already_serving:
            logging.info(f"serve_model: {model!r} already serving; skipping the swap.")
            yield model
            return
    logging.info(f"serve_model: requesting {model!r} ({spec['hf_model_id']}) ...")
    _agent(state, "POST", "/serve", serve_payload)
    _wait_model_ready(state, model, timeout_min or EC2_SERVE_TIMEOUT_MIN)
    served = list_models()
    if model not in served:
        raise RuntimeError(
            f"instance is healthy but serves {served}, not {model!r}; "
            "did another process swap the model?"
        )
    # ``serving`` (wire-payload key names) exists only for the fast path's
    # drift check above; ``last_serve`` is the stable-keyed record
    # server_config() reads back, so the argv that ACTUALLY launched stays
    # visible after a spec edit or after the box is gone.
    #
    # Re-read the state file before writing: the wait above can span hours
    # (cold checkpoint pulls), and a concurrent provision may have recorded a
    # replacement box in the meantime. Writing the entry snapshot back would
    # clobber that newer instance's identity -- requests would go to the dead
    # box and shutdown would terminate the wrong id.
    current = _load_state()
    if current is None or current.get("instance_id") != state.get("instance_id"):
        logging.warning(
            "serve_model: state file no longer records this instance "
            f"({state.get('instance_id')}); not writing last_serve."
        )
    else:
        current["serving"] = serve_payload
        current["last_serve"] = {
            "model": model,
            "hf_model_id": spec["hf_model_id"],
            "tp": serve_payload["tp"],
            "max_model_len": serve_payload["max_model_len"],
            "vllm_args": list(serve_payload["vllm_args"]),
            "image": EC2_VLLM_IMAGE,
            "served_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state(current)
        state = current
    logging.info(f"serve_model: {model!r} is up at {_endpoint()[0]}")
    if state.get("s3_cache"):
        # Weights are complete on disk, so refresh the S3 mirror in the
        # background (a fast no-op when S3 already has them) and the next
        # instance pulls from S3 instead of HF. Best-effort by design.
        try:
            _agent(
                state,
                "POST",
                "/sync-up",
                {"subdir": "models--" + spec["hf_model_id"].replace("/", "--")},
            )
            logging.info(
                f"serve_model: background S3 cache upload kicked off for {model!r}"
            )
        except Exception as exc:  # noqa: BLE001
            logging.info(f"serve_model: S3 cache upload skipped: {exc}")
    try:
        yield model
    finally:
        # Intentionally no teardown: the next archetype swaps the
        # container, and the on-instance watchdog handles abandonment.
        logging.info(f"serve_model: leaving {model!r} serving (no teardown).")


def agent_status() -> Dict[str, Any]:
    """Return the control agent's view: container state, health, recent docker logs."""
    return _agent(_require_state(), "GET", "/status")


def attn_start(state: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Hand the box one batch of attention-capture jobs; return the agent's reply.

    The 600 s timeout is long because the body carries a whole batch of
    token-id sequences (tens of MB), so the upload alone can outlast a default
    timeout on a slow uplink.

    Args:
        state: Instance state (needs ``public_ip`` and ``control_token``).
            Taken as an argument rather than resolved from the state file like
            ``agent_status``, because the caller already holds the state of the
            box it provisioned and served for capture; re-reading the file
            could retarget a replacement instance mid-run.
        payload: The ``/attn`` body: ``served_model_name``, ``tp``, and
            ``jobs``, each job carrying its prompt/completion token ids, the
            positions to capture, and its presigned PUT URLs. Sent verbatim.

    Returns:
        The parsed agent response. ``/attn`` answers as soon as the background
        trigger loop starts, so a reply means "accepted", not "finished": poll
        ``attn_status`` for progress.

    Raises:
        RuntimeError: The agent answered non-2xx (``_agent`` includes the
            body).
        requests.exceptions.RequestException: The box stayed unreachable
            through ``_agent``'s connect retries.
    """
    return _agent(state, "POST", "/attn", payload, timeout=600)


def attn_status(state: Dict[str, Any]) -> Dict[str, Any]:
    """Return the ``attn`` block of the box's ``/status``, or ``{}`` when absent.

    Every authenticated agent request touches the box's ``last_active``, so
    polling this also feeds the idle watchdog. Keep the poll cadence well
    inside the idle window during a long capture, or the box halts under its
    own run.

    Args:
        state: Instance state, passed explicitly for the same reason as in
            ``attn_start``.

    Returns:
        The agent's capture progress (``running``, ``total``, ``done``,
        ``current``, ``results``, ``error``), or ``{}`` when the box reports no
        such block (an older agent, or one never given a capture batch). A
        missing block is normal, so callers can poll before, during, and after
        a run alike.

    Raises:
        RuntimeError: The agent answered non-2xx (``_agent`` includes the
            body).
        requests.exceptions.RequestException: The box stayed unreachable
            through ``_agent``'s connect retries.
    """
    # ``or {}`` rather than ``.get("attn", {})``: an agent that reports an
    # explicit null must read the same as one that omits the key.
    return attn_full_status(state).get("attn") or {}


def attn_full_status(state: Dict[str, Any]) -> Dict[str, Any]:
    """Return the agent's complete ``/status`` reply, not only its ``attn`` block.

    Every authenticated agent request touches the box's ``last_active``, so
    this call also feeds the idle watchdog, like ``attn_status``. It does not
    call ``_require_state``.

    Args:
        state: Instance state, passed explicitly for the same reason as in
            ``attn_start``: the caller holds the state of the box it
            provisioned, and re-reading the state file could retarget a
            replacement instance.

    Returns:
        The reply unchanged: ``healthy``, ``container``, ``attn``,
        ``log_tail``, and ``serve_log_tail``. After a capture batch the caller
        reads ``healthy`` and ``container`` to confirm that the engine died,
        and saves ``log_tail`` as the evidence.

    Raises:
        RuntimeError: The agent answered non-2xx (``_agent`` includes the
            body).
        requests.exceptions.RequestException: The box stayed unreachable
            through ``_agent``'s connect retries.
    """
    return _agent(state, "GET", "/status", timeout=60, connect_retries=4)


def shutdown_instance(wait: bool = True) -> None:
    """Gracefully terminate the experiment's instance, and clear local state.

    Resolves the target from the state file, falling back to the
    ``smolbench:experiment`` tag (so a lost state file still terminates the
    box). Asks the agent for an OS-level shutdown first (graceful for docker),
    then authoritatively calls ``TerminateInstances`` -- instance, EBS volume
    (``DeleteOnTermination``), and any served model die with it. The security
    group is deliberately left behind: it is free, and EC2 will not delete it
    while the instance's network interface lingers anyway.

    Args:
        wait: Block on the ``instance_terminated`` waiter.
    """
    state = _load_state()
    region: Optional[str] = None
    instance_id: Optional[str] = None
    if state is not None:
        region, instance_id = state["region"], state["instance_id"]
        if state.get("s3_cache"):
            try:  # warn when a cache upload would be cut short by the halt
                status = _agent(state, "GET", "/status", timeout=10, connect_retries=0)
                if status.get("sync_started") and status.get("sync_rc") is None:
                    logging.warning(
                        "shutdown_instance: an S3 cache upload is still in flight and "
                        "will be cut short; the next instance re-downloads whatever "
                        "is missing (wait and re-run this cell to let it finish)."
                    )
            except Exception:  # noqa: BLE001
                pass
        try:  # best-effort graceful halt; termination below is authoritative
            _agent(state, "POST", "/shutdown", timeout=10, connect_retries=0)
        except Exception as exc:  # noqa: BLE001
            logging.info(f"shutdown_instance: graceful shutdown skipped: {exc}")
    else:
        found = _find_tagged_instance()
        if found is not None:
            region, instance = found
            instance_id = instance["InstanceId"]

    if instance_id is None:
        logging.info("shutdown_instance: nothing to shut down.")
        _clear_state()
        return

    from botocore.exceptions import ClientError

    ec2 = _ec2_client(region)
    try:
        ec2.terminate_instances(InstanceIds=[instance_id])
    except ClientError as err:
        # Terminated instances age out of the EC2 API entirely, so "not
        # found" means the job is already done (the watchdog beat us to it).
        if _error_code(err) != "InvalidInstanceID.NotFound":
            raise
        logging.info(f"shutdown_instance: {instance_id} already gone.")
        _clear_state(instance_id)
        return
    logging.info(f"shutdown_instance: terminating {instance_id} ({region}) ...")
    if wait:
        from botocore.exceptions import WaiterError

        try:
            _ec2_client(region).get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id]
            )
            logging.info(f"shutdown_instance: {instance_id} terminated.")
        except WaiterError:
            # Termination is already issued (see the `wait` parameter doc);
            # crashing here would strand the caller after the action that
            # matters.
            logging.warning(
                f"shutdown_instance: {instance_id} still shutting down after the "
                "waiter's max attempts; termination is already issued, proceeding."
            )
    _clear_state(instance_id)
