"""Pin roster KV@131k figures from ``arch_configs_raw.json``."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import json
from pathlib import Path

import pytest

from tests._paths import SCRIPTS, load_by_path

kvb = load_by_path(SCRIPTS / "arch" / "kv_budget.py", "kv_budget")
RAW = json.loads((SCRIPTS / "arch" / "arch_configs_raw.json").read_text())
CTX = 131072

# (naive, corrected) GB at tp=1, hand-derived from the configs, never from the
# tool's own output.
AUDIT_TABLE = {
    "gemma-4-31b": (128.85, 11.58),
    "gemma-4-12b": (51.54, 2.48),
    "gemma-4-e2b": (4.70, 0.81),
    "glm-4.7-flash": (50.27, 7.10),
    "qwen3.5-27b": (34.36, 8.59),
    "deepseek-v3.1": (229.24, 9.21),
    "exaone-4.0-32b": (34.36, 9.40),
    "exaone-4.5-33b": (34.36, 9.40),
    "nemotron-3-nano-4b": (22.55, 2.15),
    "nemotron-3-nano-30b-a3b": (6.98, 0.81),
    "nemotron-3-super-120b-a12b": (11.81, 1.07),
    "deepseek-v4-pro": (16.37, 9.21),
    "deepseek-v4-flash": (11.54, 6.49),
}


def _kv_gb(model: str, tp: int = 1, naive: bool = False) -> float:
    return (
        kvb.kv_bytes(kvb._text_config(RAW[model]), CTX, tp=tp, naive=naive)
        / 1e9
    )


@pytest.mark.parametrize("model,expected", AUDIT_TABLE.items())
def test_kv_matches_the_audit(
    model: str, expected: tuple[float, float]
) -> None:
    naive_gb, actual_gb = expected
    assert _kv_gb(model) == pytest.approx(actual_gb, abs=0.02)
    assert _kv_gb(model, naive=True) == pytest.approx(naive_gb, rel=0.005)


@pytest.mark.parametrize(
    "model,attention",
    [
        ("nemotron-3-nano-4b", 4),
        ("nemotron-3-nano-30b-a3b", 6),
        ("nemotron-3-super-120b-a12b", 8),
    ],
)
def test_hybrid_pattern_bills_only_attention_layers(
    model: str, attention: int
) -> None:
    """Mamba-2 and MLP/MoE layers of the NemotronH stack hold no KV."""
    cfg = kvb._text_config(RAW[model])
    assert cfg["hybrid_override_pattern"].count("*") == attention
    assert kvb._kv_layers(cfg) == ["full"] * attention
    share = attention / cfg["num_hidden_layers"]
    assert _kv_gb(model) == pytest.approx(
        _kv_gb(model, naive=True) * share, rel=1e-6
    )


@pytest.mark.parametrize(
    "window", [{}, {"sliding_window": None}, {"sliding_window": 0}]
)
def test_kv_bytes_refuses_a_sliding_layer_without_a_window(
    window: dict,
) -> None:
    cfg = {
        k: v
        for k, v in kvb._text_config(RAW["gemma-4-12b"]).items()
        if k != "sliding_window"
    }
    with pytest.raises(ValueError, match="no sliding_window"):
        kvb.kv_bytes({**cfg, **window}, CTX)


def test_gemma_global_layers_use_their_own_head_geometry() -> None:
    cfg, e2b = (
        kvb._text_config(RAW[m]) for m in ("gemma-4-12b", "gemma-4-e2b")
    )
    assert kvb._layer_kv_shape(cfg, "sliding") == (8, 256)
    assert kvb._layer_kv_shape(cfg, "full") == (1, 512)
    # E2B's null global head count falls back to num_key_value_heads
    assert e2b["num_global_key_value_heads"] is None
    assert kvb._layer_kv_shape(e2b, "full") == (1, 512)
    # and its last 20 of 35 layers share an earlier layer's KV
    owning = kvb._kv_layers(e2b)
    assert (owning.count("sliding"), owning.count("full"), len(owning)) == (
        12,
        3,
        35 - 20,
    )


def test_replication_is_per_layer() -> None:
    """tp=4 replicates Gemma-4-12B's 1-head global layers.

    It does not replicate the model's 8-head sliding ones.
    """
    sliding = 40 * 2 * 8 * 256 * 2 * 1024 / 1e9  # 8 KV heads >= tp
    global_ = 8 * 2 * 1 * 512 * 2 * CTX / 1e9  # 1 KV head -> x4
    assert _kv_gb("gemma-4-12b", tp=4) == pytest.approx(
        sliding + 4 * global_, rel=1e-6
    )
    assert kvb._replication(kvb._text_config(RAW["gemma-4-12b"]), 4) == 4


@pytest.mark.parametrize(
    "model", ["exaone-4.0-32b", "exaone-4.5-33b", "k-exaone-236b-a23b"]
)
def test_sliding_window_pattern_alone_gives_the_layer_types_mix(
    model: str,
) -> None:
    cfg = kvb._text_config(RAW[model])
    assert cfg["sliding_window_pattern"] == "LLLG"
    by_pattern = kvb._layer_mix(
        {k: v for k, v in cfg.items() if k != "layer_types"}
    )
    assert by_pattern[:4] == ["sliding"] * 3 + ["full"]
    assert by_pattern == kvb._layer_mix(cfg)


def test_layer_mix_refuses_an_unknown_layer_type() -> None:
    with pytest.raises(KeyError, match="mamba"):
        kvb._layer_mix(
            {"num_hidden_layers": 2, "layer_types": ["full_attention", "mamba"]}
        )


def test_only_the_v4_rungs_are_shared_latents() -> None:
    notes = {
        m: (kvb._latent(kvb._text_config(raw)) or [None])[0]
        for m, raw in RAW.items()
    }
    assert {
        m for m, note in notes.items() if note == "shared latent (K=V)"
    } == {"deepseek-v4-pro", "deepseek-v4-flash"}
    assert {m for m, note in notes.items() if note == "MLA"} == {
        "deepseek-v3.1",
        "glm-4.7-flash",
    }


@pytest.mark.parametrize("model", ["deepseek-v3.1", "deepseek-v4-pro"])
def test_latent_refuses_a_config_without_the_rope_width(model: str) -> None:
    cfg = {
        k: v
        for k, v in kvb._text_config(RAW[model]).items()
        if k != "qk_rope_head_dim"
    }
    with pytest.raises(KeyError, match="qk_rope_head_dim"):
        kvb._latent(cfg)


def test_main_refuses_a_model_without_a_deploy_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = tmp_path / "arch_configs_raw.json"
    configs.write_text(json.dumps({"no-such-model": RAW["glm-4.7"]}))
    monkeypatch.setattr(kvb, "_CONFIGS", configs)
    with pytest.raises(KeyError, match="no-such-model"):
        kvb.main([])


def test_tp_and_attention_kind() -> None:
    """The one-row-per-token mechanisms do not replicate across tp.

    These mechanisms are shared latent and MLA.
    """
    pro, v31 = (
        kvb._text_config(RAW[m]) for m in ("deepseek-v4-pro", "deepseek-v3.1")
    )
    assert (
        pro["model_type"] == "deepseek_v4" and pro["num_key_value_heads"] == 1
    )
    assert pro["qk_rope_head_dim"] == 64 and "kv_lora_rank" not in pro
    assert (
        kvb._latent(pro) == ("shared latent (K=V)", 576)
        and kvb._replication(pro, 8) == 1.0
    )
    assert _kv_gb("deepseek-v4-pro") == pytest.approx(
        61 * (512 + 64) * 2 * CTX / 1e9, rel=1e-9
    )
    assert v31["kv_lora_rank"] == 512 and kvb._latent(v31)[0] == "MLA"
    for model in ("deepseek-v4-pro", "deepseek-v3.1"):
        assert _kv_gb(model, tp=8) == _kv_gb(model, tp=1)
    # sliding_window without layer_types is CSA/HCA, not a window: every layer
    # bills full context.
    assert pro.get("sliding_window") == 128 and not pro.get("layer_types")
    assert set(kvb._layer_mix(pro)) == {"full"}
    assert len(kvb._kv_layers(pro)) == pro["num_hidden_layers"] == 61
