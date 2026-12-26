"""Describe what to serve on EC2: the model roster and its vLLM flags.

Only data and pure functions. Importing this module reads no environment
variable and needs neither boto3 nor the network; ``lifecycle.py`` provisions
the instance and serves these specs, and ``hosting/instances.py`` holds the GPU
table.
"""

from collections.abc import Mapping
from typing import Any, Optional, Required, TypedDict

from smolbench.hosting import instances


class DeploySpec(TypedDict, total=False):
    """Hold one model's EC2/vLLM deployment parameters.

    ``hf_model_id`` is the only required field; all other fields are optional,
    each with a documented default.
    """

    #: HuggingFace repo id to serve, e.g. ``"Qwen/Qwen2.5-1.5B-Instruct"``,
    #: passed as the control agent's ``hf_model_id`` payload field, i.e. vLLM's
    #: ``--model`` flag (``lifecycle.serve_model`` / ``_serve`` in
    #: ``payloads/agent.py.txt``).
    hf_model_id: Required[str]
    #: Tensor-parallel degree, ``spec.get("tp", 1)``: the ``tp`` payload field
    #: (vLLM's ``--tensor-parallel-size``).
    tp: int
    #: Context window vLLM launches with (``--max-model-len``),
    #: doubling as ``get_model_context_length``'s soft token guard. Read via
    #: ``spec.get("max_model_len", EC2_CONTEXT_LENGTH)``.
    max_model_len: int
    #: Extra CLI flags appended verbatim to the ``docker run``
    #: vLLM command (e.g. ``["--trust-remote-code"]``, ``["--reasoning-parser",
    #: "qwen3"]``); read via ``spec.get("vllm_args", [])``.
    vllm_args: list[str]
    #: A system prompt the provider layer injects ahead of every
    #: user prompt for this model (e.g. Nemotron-Ultra's "detailed thinking on"
    #: CoT toggle); read via ``spec.get("system_prompt")``. Uniquely, it has no
    #: non-None default: absence means "no provider-injected system prompt".
    system_prompt: str
    #: Repo id of this model's TOKENIZER when that differs from
    #: ``hf_model_id`` (a quantized redistribution occasionally ships weights
    #: with no ``tokenizer.json``). No key pins a revision of that repo, and an
    #: unpinned tokenizer is not loaded: ``tokenization.for_model`` and the
    #: attention replay refuse a spec that names another repo here.
    tokenizer_hf_id: str
    #: LoRA adapters to stage from S3 and register with vLLM, as
    #: ``[{"name": ..., "s3": "<prefix>/<base_key>[/<sub>]", "region": ...}]``.
    #: ``lifecycle.serve_model`` consumes this field and passes the staging plan
    #: to the on-box agent. Base-only studies never set it.
    adapters: list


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
    "{%- if thinking is not defined or thinking "
    "-%}<think>{%- else -%}</think>{%- endif -%}"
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
DETERMINISM_ARGS: list[str] = [
    "--no-enable-prefix-caching",
    "--max-num-seqs",
    "1",
    "--enforce-eager",
    "--seed",
    "0",
]


#: Flags no roster row may carry. The determinism bundle is appended to every
#: spec, and prefix caching or graph mode would contradict it. A capture serve
#: appends its own ``--max-num-batched-tokens``, and with
#: ``--kv-sharing-fast-prefill`` KV-shared layers would skip the query positions
#: the capture plugin records.
_RESERVED_FLAGS = frozenset(instances.parse_vllm_flags(DETERMINISM_ARGS)) | {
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
    flags = instances.parse_vllm_flags(args)
    if clash := _RESERVED_FLAGS.intersection(flags):
        raise ValueError(
            f"{hf_model_id}: a deploy spec may not carry {sorted(clash)}"
        )
    vllm_args = [
        *args,
        "--revision",
        revision,
        "--tokenizer-revision",
        revision,
    ]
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
    "--tokenizer-mode", "deepseek_v4",
    "--attention-backend", "FLASHMLA_SPARSE_DSV4",
    "--kv-cache-dtype", "fp8_ds_mla", "--block-size", "256",
    "--disable-custom-all-reduce",
)

#: One row per model: key, ``num_attention_heads`` from the checkpoint's
#: config.json (None: `derive_tp` uses the spec's static ``tp``), deploy spec.
_ROSTER: tuple[tuple[str, Optional[int], DeploySpec], ...] = (
    # Smoke-test entry: exercises the full lifecycle on a cheap single-GPU
    # spot instance (g6.2xlarge / g5.2xlarge) for well under a dollar. 32768
    # is the checkpoint's native window.
    ("qwen2.5-1.5b", None, _spec(
        "Qwen/Qwen2.5-1.5B-Instruct", 1,
        "989aa7980e4cf806f80c7fef2b1adb7bc71aa306",
        max_model_len=32768)),
    # -- Qwen3.5 (Alibaba, CN): 27B dense / 122B-A10B / 397B-A17B
    # (official FP8) --
    ("qwen3.5-27b", 24, _spec(
        "Qwen/Qwen3.5-27B", 4, "fc05daec18b0a78c049392ed2e771dde82bdf654",
        *_QWEN3)),
    ("qwen3.5-122b-a10b", 32, _spec(
        "Qwen/Qwen3.5-122B-A10B", 8, "dc4d348443bc740c68e2d77492492c11606384d5",
        *_QWEN3)),
    ("qwen3.5-397b-a17b", 32, _spec(
        "Qwen/Qwen3.5-397B-A17B-FP8", 8,
        "ea5b4f81096f3901c91dea97f81324302495781d",
        *_QWEN3)),
    # -- Nemotron 3 (NVIDIA, US): Nano-4B / Nano-30B-A3B / Super-120B-A12B,
    # all BF16 --
    ("nemotron-3-nano-4b", 40, _spec(
        "nvidia/NVIDIA-Nemotron-3-Nano-4B-BF16", 1,
        "dfaf35de3e30f1867dd8dbc38a7fc9fb52d3914f")),
    ("nemotron-3-nano-30b-a3b", 32, _spec(
        "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16", 4,
        "2d59de1cbd51c0adf384eb906b766d1aee0e0517")),
    ("nemotron-3-super-120b-a12b", 32, _spec(
        "nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-BF16", 8,
        "d51eab0d1f979ebc26b546e634a04f450d99158e")),
    # -- Gemma 4 (Google, US): E2B / 12B / 31B instruction-tuned --
    ("gemma-4-e2b", 8, _spec(
        "google/gemma-4-E2B-it", 1, "3e22461f65e89153144f8adb70e3b8c2cc9845a7",
        *_GEMMA4)),
    # tp=4: gemma-4-12b is a tier B lane (TIERS in scripts/fleet/lane_env.py),
    # and tier B's hunt list is ALL 4-GPU: on ONE L40S its ~95k-token thinking
    # budgets hit the read timeout on long arms.
    ("gemma-4-12b", 16, _spec(
        "google/gemma-4-12B-it", 4, "707f0a3b8a3c7ad586ed01e27eafbad8a27dd0f7",
        *_GEMMA4)),
    ("gemma-4-31b", 32, _spec(
        "google/gemma-4-31B-it", 4, "842da3794eaa0b77d5f08bae87a17459d91ff475",
        *_GEMMA4)),
    # -- GLM-4.x (Zhipu/Z.ai, CN): 4.7-Flash / 4.5-Air / 4.7
    # (cross-generation, flagged) --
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
        "mistralai/Ministral-3-3B-Reasoning-2512", 1,
        "4a36357c811bf511a7b625d132e12f22408aac91",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    ("ministral-3-8b", 32, _spec(
        "mistralai/Ministral-3-8B-Reasoning-2512", 4,
        "81eaece1948f3875421d9a45bc55487d10e2d894",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    ("ministral-3-14b", 32, _spec(
        "mistralai/Ministral-3-14B-Reasoning-2512", 4,
        "51f9210f3cd20f3452a80d5819d15dc61cc50630",
        *_MISTRAL, system_prompt=MINISTRAL_THINK_SYSTEM)),
    # -- EXAONE (LG AI Research, KR): 4.0-32B / 4.5-33B / K-EXAONE-236B-A23B
    # (cross-gen, flagged) --
    ("exaone-4.0-32b", 40, _spec(
        "LGAI-EXAONE/EXAONE-4.0-32B", 4,
        "a1d54d1c148c30881ed27e035b650da489b51b92")),
    ("exaone-4.5-33b", 40, _spec(
        "LGAI-EXAONE/EXAONE-4.5-33B", 4,
        "570aa4b15a4f45ba1133072b45f50198f6e3b4fd",
        "--language-model-only")),
    ("k-exaone-236b-a23b", 64, _spec(
        "LGAI-EXAONE/K-EXAONE-236B-A23B", 8,
        "61e6d578eb102b578e5704e2916ac841df9eca0a",
        "--gpu-memory-utilization", "0.92")),
    # -- DeepSeek (CN): V4-Flash / V3.1 / V4-Pro
    # (cross-gen, flagged; V4 = inline template) --
    # SM90 hazard: on p5/p5e/p5en this spec MUST carry the Marlin W4A16 MXFP4
    # pin, so do NOT serve this marlin-less arg set there -- it is SM100/B200
    # only (FLASHMLA_SPARSE_DSV4 accepts major in [9,10]; fp8_ds_mla KV).
    # Memory: Flash weights are 160 GB. --disable-custom-all-reduce stays.
    ("deepseek-v4-flash", 64, _spec(
        "deepseek-ai/DeepSeek-V4-Flash", 8,
        "60d8d70770c6776ff598c94bb586a859a38244f1",
        *_DSV4)),
    ("deepseek-v3.1", 128, _spec(
        "deepseek-ai/DeepSeek-V3.1", 8,
        "c0781d039fb7a1ba2abc4add0bdc293e92d2b8db")),
    # Pro targets p6-b200 (SM100) only. Native MXFP4 expert path (no Marlin
    # pin); gmu 0.93 for the 865 GB checkpoint on 1128 GB of VRAM.
    # Do NOT serve this marlin-less spec on p5/p5e/p5en -- SM90 needs the pin.
    ("deepseek-v4-pro", 128, _spec(
        "deepseek-ai/DeepSeek-V4-Pro", 8,
        "b5968e9190ef611bbf34a7229255be88a0e937c1",
        *_DSV4, "--gpu-memory-utilization", "0.93")),
)
# fmt: on
EC2_DEPLOY_SPECS: dict[str, DeploySpec] = {
    key: spec for key, _, spec in _ROSTER
}
MODEL_ATTENTION_HEADS: dict[str, int] = {
    key: heads for key, heads, _ in _ROSTER if heads
}


def derive_tp(model: str, instance_type: str, spec: Mapping[str, Any]) -> int:
    """Return `instances.derive_tp` for a roster `model`.

    Supplies its attention-head count.
    """
    return instances.derive_tp(
        model, instance_type, spec, MODEL_ATTENTION_HEADS.get(model)
    )
