"""Lint the EC2 deploy pins.

The pins are the roster, image digest, tensor-parallel derivation and GPU
requirement. The study rungs are checked against
``tests/fixtures/roster_configs.json`` (facts of each checkpoint's config.json,
vendored 2026-08-11; re-vendor a row when its rung is swapped).
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import inspect
import json
import re
from collections import Counter

import pytest

from smolbench.hosting import instances, lifecycle as ec2
from smolbench.serving import vllm as specs
from smolbench.serving.vllm import (
    DETERMINISM_ARGS,
    DSV4_CHAT_TEMPLATE,
    EC2_DEPLOY_SPECS,
    MINISTRAL_THINK_SYSTEM,
    MODEL_ATTENTION_HEADS,
    derive_tp,
)
from tests._paths import FIXTURES

ROSTER = json.loads((FIXTURES / "roster_configs.json").read_text())
STUDY_KEYS = sorted(
    set(EC2_DEPLOY_SPECS) - {"qwen2.5-1.5b"}
)  # the smoke canary is no study rung
#: vLLM's reasoning-parser names, vendored from vllm/reasoning/__init__.py.
KNOWN_PARSERS = {
    "deepseek_r1",
    "deepseek_v3",
    "deepseek_v4",
    "gemma4",
    "glm45",
    "glm47",
    "mistral",
    "nemotron_v3",
    "openai_gptoss",
    "qwen3",
}


def _flag(key, flag):
    """The value after ``flag`` in a spec's vLLM args.

    None when it is absent.
    """
    args = EC2_DEPLOY_SPECS[key]["vllm_args"]
    return args[args.index(flag) + 1] if flag in args else None


@pytest.mark.parametrize("key", sorted(EC2_DEPLOY_SPECS))
def test_every_spec_is_deterministic_pinned_and_path_safe(key):
    """The key is an S3 key component and a served model name.

    It is also a state-file suffix.
    """
    args = EC2_DEPLOY_SPECS[key]["vllm_args"]
    assert args[-len(DETERMINISM_ARGS) :] == DETERMINISM_ARGS
    assert (
        "--no-enable-prefix-caching" in args
        and "--enable-prefix-caching" not in args
    )
    assert re.fullmatch(r"[0-9a-f]{40}", _flag(key, "--revision"))
    assert _flag(key, "--tokenizer-revision") == _flag(key, "--revision")
    assert _flag(key, "--gpu-memory-utilization") == (
        "0.93" if key == "deepseek-v4-pro" else "0.92"
    )
    assert max(Counter(a for a in args if a.startswith("--")).values()) == 1
    assert re.fullmatch(r"[a-z0-9][a-z0-9.\-]*", key)


def test_the_study_roster_is_the_vendored_one():
    assert (
        sorted(ROSTER) == STUDY_KEYS == sorted(MODEL_ATTENTION_HEADS)
        and len(STUDY_KEYS) == 21
    )


@pytest.mark.parametrize("key", STUDY_KEYS)
def test_a_study_spec_matches_its_checkpoint(key):
    spec, facts, tp = (
        EC2_DEPLOY_SPECS[key],
        ROSTER[key],
        EC2_DEPLOY_SPECS[key]["tp"],
    )
    assert spec["hf_model_id"] == facts["repo"]
    assert MODEL_ATTENTION_HEADS[key] == facts["num_attention_heads"]
    assert spec["max_model_len"] == 131072 <= facts["native_max_len"]
    assert facts["num_attention_heads"] % tp == 0
    # vLLM replicates KV heads when tp > n_kv, so either direction may divide.
    kv = facts["num_key_value_heads"]
    assert kv is None or kv % tp == 0 or tp % kv == 0
    for name in ("linear_num_key_heads", "linear_num_value_heads"):
        assert (facts.get(name) or 0) % tp == 0, name
    assert _flag(key, "--reasoning-parser") in KNOWN_PARSERS | {None}
    multimodal = facts["architecture"].endswith("ForConditionalGeneration")
    assert ("--language-model-only" in spec["vllm_args"]) == multimodal
    assert (
        "--trust-remote-code" not in spec["vllm_args"]
    )  # every roster architecture is in-tree
    # Only V4 lacks a template of its own; overriding V3.1's would discard the
    # vendor's handling.
    v4 = key.startswith("deepseek-v4")
    assert _flag(key, "--chat-template") == (DSV4_CHAT_TEMPLATE if v4 else None)
    assert (_flag(key, "--reasoning-parser") == "deepseek_v4") == v4
    # Ministral's think protocol is a system prompt; the mistral tokenizer mode
    # would bypass it.
    ministral = key.startswith("ministral")
    assert spec.get("system_prompt") == (
        MINISTRAL_THINK_SYSTEM if ministral else None
    )
    assert not ministral or _flag(key, "--tokenizer-mode") is None


def test_ec2_vllm_image_default_is_digest_pinned():
    """Reads the source so an env override cannot mask a drift.

    The drift is one to a mutable tag.
    """
    match = re.search(
        r'os\.getenv\("EC2_VLLM_IMAGE",\s*"([^"]+)"', inspect.getsource(ec2)
    )
    assert match and re.fullmatch(
        r"vllm/vllm-openai@sha256:[0-9a-f]{64}", match.group(1)
    )


@pytest.mark.parametrize(
    "flag",
    [
        "--enable-prefix-caching",
        "--no-enable-prefix-caching",
        "--seed",  # the determinism bundle owns these
        # A capture serve appends its own ceiling; the KV-sharing prefill would
        # skip recorded positions.
        "--max-num-batched-tokens",
        "--kv-sharing-fast-prefill",
        "--no-enforce-eager",
    ],
)
@pytest.mark.parametrize(
    "spell",
    [str, "{}=1".format, lambda flag: "--" + flag[2:].replace("-", "_")],
    ids=["plain", "equals", "underscores"],
)
def test_a_spec_refuses_a_flag_that_breaks_determinism_or_capture(flag, spell):
    with pytest.raises(ValueError, match=f"'{flag}'"):
        specs._spec("org/model", 1, "0" * 40, spell(flag))


def test_a_spec_with_its_own_gpu_share_in_either_spelling_gets_no_second_one():
    for own in (
        ["--gpu-memory-utilization", "0.9"],
        ["--gpu-memory-utilization=0.9"],
    ):
        args = specs._spec("org/model", 1, "0" * 40, *own)["vllm_args"]
        assert args == [
            *own,
            "--revision",
            "0" * 40,
            "--tokenizer-revision",
            "0" * 40,
            *DETERMINISM_ARGS,
        ]


@pytest.mark.parametrize(
    "args, expected",
    [
        ([], {}),
        (
            ["--a", "1", "--b=2", "--c"],
            {"--a": ("1", 0, 2), "--b": ("2", 2, 3), "--c": (None, 3, 4)},
        ),
        (["--a", "--b", "x"], {"--a": (None, 0, 1), "--b": ("x", 1, 3)}),
        (["--a=", "x", "--b=k=v"], {"--a": ("", 0, 1), "--b": ("k=v", 2, 3)}),
        (
            ["--a", "-1", "--b", "-O3"],
            {"--a": ("-1", 0, 2), "--b": (None, 2, 3)},
        ),
        (
            ["--a_b=c_d", "--a-b", "2"],
            {"--a-b": ("2", 1, 3)},
        ),  # one flag to vLLM; the last wins
    ],
)
def test_vllm_flags_are_read_in_every_spelling_vllm_accepts(args, expected):
    parsed = instances.parse_vllm_flags(args)
    assert {
        name: (f.value, f.span.start, f.span.stop) for name, f in parsed.items()
    } == expected


@pytest.mark.parametrize(
    "model,instance_type,spec,expected",
    [
        # tp = gcd(heads, landed GPUs); glm-4.7-flash's 20 heads cap it at 4.
        ("ministral-3-3b", "g6e.12xlarge", None, 4),
        ("glm-4.7-flash", "p5.48xlarge", None, 4),
        ("nemotron-3-nano-4b", "g6e.12xlarge", None, 4),
        ("glm-4.7-flash", "g6e.12xlarge", None, 4),
        ("nemotron-3-nano-4b", "g6e.4xlarge", None, 1),
        ("gemma-4-12b", "g6e.12xlarge", None, 4),
        ("ministral-3-14b", "g6e.12xlarge", None, 4),
        ("gemma-4-12b", "p5.4xlarge", None, 1),
        ("deepseek-v4-pro", "p6-b200.48xlarge", None, 8),
        ("deepseek-v4-flash", "p6-b200.48xlarge", None, 8),
        # Fall back to the spec pin: unknown model, unknown type, no pin.
        ("qwen2.5-1.5b", "g6e.12xlarge", {"tp": 1}, 1),
        ("qwen2.5-1.5b", "mystery.large", {}, 1),
        ("gemma-4-12b", "g9.99xlarge", {"tp": 4}, 4),
        # Every g7 size must be mapped (12xlarge has 2 GPUs) or a lane spanning
        # sizes changes tp.
        ("gemma-4-12b", "g7.12xlarge", None, 2),
        ("ministral-3-14b", "g7.24xlarge", None, 4),
        ("exaone-4.5-33b", "g7e.2xlarge", None, 1),
        ("ministral-3-14b", "g7.48xlarge", None, 8),
        ("gemma-4-12b", "g7.24xlarge", None, 4),
        ("ministral-3-14b", "g7e.12xlarge", None, 2),
    ],
)
def test_derive_tp(model, instance_type, spec, expected):
    spec = EC2_DEPLOY_SPECS[model] if spec is None else spec
    assert derive_tp(model, instance_type, spec) == expected


def test_hardware_pin_blocks_a_gpu_swap_but_allows_a_size_swap(monkeypatch):
    """EC2_REQUIRE_GPU pins the silicon and count, not the size.

    An unmapped type never matches.
    """
    monkeypatch.setattr(ec2, "EC2_REQUIRE_GPU", "L40S:1")
    ec2._assert_required_gpu({"instance_type": "g6e.2xlarge"}, "ministral-3-3b")
    ec2._assert_required_gpu({"instance_type": "g6e.4xlarge"}, "ministral-3-3b")
    for itype in ("g6e.12xlarge", "g7.4xlarge", "zz9.42xlarge"):
        with pytest.raises(RuntimeError):
            ec2._assert_required_gpu({"instance_type": itype}, "ministral-3-3b")
    monkeypatch.setattr(ec2, "EC2_REQUIRE_GPU", "")  # unset pin is a no-op
    ec2._assert_required_gpu(
        {"instance_type": "g6e.12xlarge"}, "ministral-3-3b"
    )
