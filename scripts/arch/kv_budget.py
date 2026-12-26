"""KV-cache sizing for the family-ladder roster.

Accounts for layer mix, sharing, latent KV, and tp replication. ``main`` prints
per-model KV GB at ``ctx`` tokens: naive (every layer full KV heads), actual
(after layer mix, shared and latent KV), and at the deployment spec's tp.

    kv_budget.py [<config.yaml> [<run-name>]]
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional

from smolbench.experiments.run_config import RunModel, run_from_argv

_CONFIGS = Path(__file__).resolve().parent / "arch_configs_raw.json"
BYTES_BF16 = 2


class BudgetRun(RunModel):
    """The one key of a run file."""

    #: Sequence length in tokens.
    ctx: int = 131072


# NemotronH's per-layer alphabet: 'M' Mamba-2 has constant state, '-'/'E'
# (MLP/MoE) carry no attention block -- neither holds KV.
_HYBRID_KINDS = {"*": "full", "M": "linear", "-": "none", "E": "none"}

# HF ``layer_types`` entries.
_LAYER_TYPES = {
    "full_attention": "full",
    "sliding_attention": "sliding",
    "linear_attention": "linear",
}


def _text_config(raw: dict[str, Any]) -> dict[str, Any]:
    """Return the attention-relevant config block.

    Multimodal wrappers nest it.
    """
    config = raw["config"]
    inner = config.get("text_config")
    # The outer block still supplies fields the wrapper hoists.
    return {**config, **inner} if isinstance(inner, dict) else config


def _layer_mix(cfg: dict[str, Any]) -> list[str]:
    """Return each layer's mixer kind.

    A kind is ``'full'``, ``'sliding'``, ``'linear'``, or ``'none'``.

    Raises:
        ValueError: If ``hybrid_override_pattern`` has the wrong length or
            contains unknown symbols.
        KeyError: If ``layer_types`` contains an unknown entry.
    """
    n_layers = cfg["num_hidden_layers"]
    pattern = cfg.get("hybrid_override_pattern")
    if isinstance(pattern, str) and pattern:
        # Exact key: Nemotron-3-Super also ships ``mtp_hybrid_override_pattern``
        # ('*E'), which describes the unloaded MTP head, not the served stack.
        unknown = set(pattern) - set(_HYBRID_KINDS)
        if len(pattern) != n_layers or unknown:
            raise ValueError(
                f"hybrid_override_pattern is {len(pattern)} chars for "
                f"{n_layers} layers, unknown symbols {sorted(unknown)}"
            )
        return [_HYBRID_KINDS[ch] for ch in pattern]
    layer_types = cfg.get("layer_types")
    if isinstance(layer_types, list) and layer_types:
        return [_LAYER_TYPES[t] for t in layer_types]
    pattern = cfg.get(
        "sliding_window_pattern"
    )  # EXAONE: "LLLG", repeated over the layers
    if isinstance(pattern, str) and pattern:
        return [
            "sliding" if pattern[i % len(pattern)] == "L" else "full"
            for i in range(n_layers)
        ]
    # A bare ``sliding_window`` without a mix field is deliberately ignored:
    # DeepSeek-V4 carries ``sliding_window=128`` as CSA/HCA scaffolding while
    # keeping full-length KV; applying it would undersize the box and OOM it.
    return ["full"] * n_layers


def _kv_layers(cfg: dict[str, Any]) -> list[str]:
    """Return ``_layer_mix`` restricted to layers that allocate a KV cache.

    The last ``num_kv_shared_layers`` layers read an earlier layer's cache and
    allocate none of their own; Gemma-4-E2B shares layers 15-34 of 35.
    """
    kinds = _layer_mix(cfg)
    owning = max(0, len(kinds) - (cfg.get("num_kv_shared_layers") or 0))
    # These two kinds allocate no ctx-proportional cache.
    return [k for k in kinds[:owning] if k not in ("linear", "none")]


def _layer_kv_shape(
    cfg: dict[str, Any], kind: Optional[str] = None
) -> tuple[int, int]:
    """Return ``(kv_heads, head_dim)`` for one layer of mixer ``kind``.

    Global layers use their own head geometry; null global heads fall back to
    ``num_key_value_heads`` or ``num_attention_heads``.

    Args:
        kind: Layer mixer kind; ``None`` uses the model-level geometry.
    """
    n_heads = cfg["num_attention_heads"]
    n_kv = cfg.get("num_key_value_heads") or n_heads
    head_dim = cfg.get("head_dim") or cfg["hidden_size"] // n_heads
    if kind == "full" and cfg.get("global_head_dim"):
        head_dim = cfg["global_head_dim"]
        n_kv = cfg.get("num_global_key_value_heads") or n_kv
    return n_kv, head_dim


def _latent(cfg: dict[str, Any]) -> Optional[tuple[str, int]]:
    """Return ``(note, width)`` for a one-row-per-token KV cache, else ``None``.

    Both forms cache one ``width``-wide row per token per layer with no per-head
    replication. MLA is flagged by ``kv_lora_rank``. DeepSeek-V4's shared latent
    (K=V, ``head_dim + qk_rope_head_dim`` wide) is matched by label or structure
    so renamed releases retain the arithmetic.

    Raises:
        KeyError: If a config with a latent cache lacks ``qk_rope_head_dim``.
    """
    if cfg.get("kv_lora_rank") is not None:
        return "MLA", cfg["kv_lora_rank"] + cfg["qk_rope_head_dim"]
    if cfg.get("model_type") == "deepseek_v4" or (
        cfg.get("num_key_value_heads") == 1
        and cfg.get("qk_rope_head_dim") is not None
    ):
        return (
            "shared latent (K=V)",
            _layer_kv_shape(cfg)[1] + cfg["qk_rope_head_dim"],
        )
    return None


def kv_bytes(
    cfg: dict[str, Any], ctx: int, tp: int = 1, naive: bool = False
) -> int:
    """Return total KV-cache bytes for one sequence of ``ctx`` tokens.

    Sums over all layers and tensor-parallel shards.

    Args:
        ctx: Sequence length in tokens.
        tp: Tensor-parallel degree. Applied per layer because Gemma-4 blocks
            have different KV-head counts; can only raise the ``tp=1`` total.
        naive: If ``True``, use full-context GQA at model-level geometry.

    Raises:
        ValueError: If a layer is sliding and ``sliding_window`` is not set.
    """
    n_layers = cfg["num_hidden_layers"]
    latent = None if naive else _latent(cfg)
    if latent:
        # One row per token per layer, shared by K and V: no ``2 *``, and no tp
        # replication since a shard isn't "a per-head copy" here.
        return latent[1] * BYTES_BF16 * ctx * n_layers

    window = cfg.get("sliding_window")
    total = 0.0
    # (mixer kind, layers it stands for): naive bills every layer as one
    # model-level block.
    blocks = [(None, n_layers)] if naive else [(k, 1) for k in _kv_layers(cfg)]
    for kind, count in blocks:
        kv_heads, dim = _layer_kv_shape(cfg, kind)
        if kind == "sliding" and not window:
            raise ValueError("config has sliding layers but no sliding_window")
        eff_ctx = min(ctx, window) if kind == "sliding" else ctx
        per_token = 2 * kv_heads * dim * BYTES_BF16
        total += per_token * eff_ctx * count * max(1, tp / kv_heads)
    return int(total)


def _replication(cfg: dict[str, Any], tp: int) -> float:
    """Return the largest per-layer KV-head replication factor at ``tp``.

    Returns ``1.0`` if there is no replication, including MLA and shared-latent
    caches.
    """
    if _latent(cfg):
        return 1.0
    return max(
        (
            max(1, tp / _layer_kv_shape(cfg, kind)[0])
            for kind in _kv_layers(cfg)
        ),
        default=1.0,
    )


def main(argv: Optional[Sequence[str]] = None) -> None:
    """Print the roster's naive and corrected KV-cache budgets."""
    ctx = run_from_argv(BudgetRun, argv).ctx

    # Late: importing this file for its KV arithmetic loads no serving or
    # hosting module.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.serving.vllm import EC2_DEPLOY_SPECS

    raw = json.loads(_CONFIGS.read_text())
    gib = 1e9  # decimal GB
    print(
        f"{"model":<28}{"naive GB":>10}{"actual GB":>11}{"@spec tp":>10}"
        "   notes"
    )
    for model in sorted(raw):
        cfg = _text_config(raw[model])
        tp = EC2_DEPLOY_SPECS[model].get("tp", 1)
        naive = kv_bytes(cfg, ctx, tp=1, naive=True) / gib
        actual = kv_bytes(cfg, ctx, tp=1) / gib
        at_tp = kv_bytes(cfg, ctx, tp=tp) / gib
        latent = _latent(cfg)
        notes = [latent[0]] if latent else []
        mix = _layer_mix(cfg)
        # Layers out of ``len(mix)`` with each property, in print order.
        counts = {
            f"sliding@{cfg.get("sliding_window")}": mix.count("sliding"),
            "linear": mix.count("linear"),
            "MLP-only": mix.count("none"),
            "KV-shared": cfg.get("num_kv_shared_layers") or 0,
        }
        notes += [f"{n}/{len(mix)} {label}" for label, n in counts.items() if n]
        replication = _replication(cfg, tp)
        if replication > 1:
            notes.append(f"KV heads replicate x{replication:g} at tp={tp}")
        print(
            f"{model:<28}{naive:>10.1f}{actual:>11.1f}{at_tp:>10.1f}"
            f"   {", ".join(notes)}"
        )


if __name__ == "__main__":
    main()
