"""The on-box vLLM capture plugin, run against a stub vLLM on CPU.

Skipped without torch.

Two implementations of the attention arithmetic live here on purpose. The stub
layers compute the kernel's OUTPUT, which the plugin's ``rows @ V`` gate checks;
``_reference_rows`` and ``_mla_reference_rows`` compute the ROWS the tests
compare with. Neither may call the other: a mistake the plugin shares with one
of them is caught only because the other disagrees.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import functools
import io
import json
import os
import sys
import time
import types

import numpy as np
import pytest

from smolbench.experiments import attention as client
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import summarize_rows

torch = pytest.importorskip("torch")

PLUGIN = (
    REPO_ROOT
    / "smolbench"
    / "hosting"
    / "payloads"
    / "attention_capture_plugin.py.txt"
)


def _name(i):
    return f"model.layers.{i}.self_attn.attn"


def _bf16(gen, *shape):
    return torch.randn(*shape, generator=gen).to(torch.bfloat16)


def _tensor(array):
    return torch.from_numpy(array.astype(np.float32))


# --------------------------------------------------------- eager reference rows
def _reference_rows(layer, q, k, positions):
    """Eager softmax rows [P, H, T] and the sink column or None.

    The rows are causal, with window, soft cap and sinks.
    """
    t, heads, kv_heads = q.shape[0], layer.num_heads, layer.num_kv_heads
    grouped = q.view(t, kv_heads, heads // kv_heads, layer.head_size)[
        positions
    ].float()
    keys = k.view(t, kv_heads, layer.head_size).float()
    logits = torch.einsum("pkgd,nkd->pkgn", grouped, keys).reshape(
        len(positions), heads, t
    )
    logits = logits * layer.impl.scale
    if layer.impl.logits_soft_cap:
        logits = layer.impl.logits_soft_cap * torch.tanh(
            logits / layer.impl.logits_soft_cap
        )
    p, j = torch.tensor(positions)[:, None], torch.arange(t)
    mask = j > p
    if layer.sliding_window:
        mask = mask | (j < p - (layer.sliding_window - 1))
    logits = logits.masked_fill(mask[:, None, :], float("-inf"))
    if layer.impl.sinks is None:
        return torch.softmax(logits, dim=-1), None
    sink = (
        layer.impl.sinks.float()
        .view(1, heads, 1)
        .expand(len(positions), heads, 1)
    )
    probs = torch.softmax(torch.cat([logits, sink], dim=-1), dim=-1)
    return probs[..., :t], probs[..., t]


def _mla_reference_rows(layer, q, kv_c, k_pe, positions):
    """Causal rows [P, H, T] of scale * (q_nope.k_nope + q_pe.k_pe); no sink."""
    t, p = q.shape[0], layer.qk_nope_head_dim
    kv = (kv_c @ layer.kv_b_proj.weight.T).view(
        t, layer.num_heads, p + layer.v_head_dim
    )
    qp = q[positions].float()
    logits = torch.einsum(
        "phd,nhd->phn", qp[..., :p], kv[..., :p].float()
    ) + torch.einsum("phd,nd->phn", qp[..., p:], k_pe.view(t, -1).float())
    logits = logits * layer.scale
    mask = torch.arange(t)[None, :] > torch.tensor(positions)[:, None]
    return (
        torch.softmax(
            logits.masked_fill(mask[:, None, :], float("-inf")), dim=-1
        ),
        None,
    )


# -------------------------------------------------------------------- stub vLLM
class StubAttention:
    """What the plugin reads off vLLM's Attention.

    The stub has its own copy of the kernel's arithmetic.

    Written another way than ``_reference_rows``: the KV heads are repeated
    instead of the query heads grouped, the mask is a band matrix, and the sink
    joins the normaliser, not the row.
    """

    registry: dict = {}

    def __init__(
        self,
        name,
        heads,
        kv_heads,
        head_size,
        *,
        window=None,
        sinks=None,
        soft_cap=0.0,
        kv_target=None,
    ):
        self.layer_name, self.num_heads, self.num_kv_heads = (
            name,
            heads,
            kv_heads,
        )
        self.head_size = self.head_size_v = head_size
        self.sliding_window, self.has_sink = window, sinks is not None
        self.kv_sharing_target_layer_name = kv_target
        self.impl = types.SimpleNamespace(
            scale=head_size**-0.5, logits_soft_cap=soft_cap, sinks=sinks
        )
        self.last_kv = None
        StubAttention.registry[name] = self

    def kernel(self, q3, k3, v3):
        """The output ``[T, H, D]`` from per-head q and per-KV-head k, v.

        The per-head q is ``[T, H, D]``.
        """
        t, group = q3.shape[0], self.num_heads // self.num_kv_heads
        k, v = (x.float().repeat_interleave(group, dim=1) for x in (k3, v3))
        logits = torch.einsum("thd,nhd->htn", q3.float(), k) * getattr(
            self, "ref_scale", self.impl.scale
        )
        if self.impl.logits_soft_cap:
            logits = self.impl.logits_soft_cap * torch.tanh(
                logits / self.impl.logits_soft_cap
            )
        band = torch.ones(t, t, dtype=torch.bool).tril()
        if self.sliding_window:
            band = band.triu(1 - self.sliding_window)
        logits = logits.masked_fill(~band, float("-inf"))
        norm = torch.logsumexp(logits, dim=-1, keepdim=True)
        if self.impl.sinks is not None:
            norm = torch.logaddexp(norm, self.impl.sinks.float()[:, None, None])
        return torch.einsum("htn,nhd->thd", torch.exp(logits - norm), v)

    def forward(self, query, key, value, output_shape=None, output_dtype=None):
        del output_shape, output_dtype  # Unused: vLLM's signature.
        t = query.shape[0]
        if key is None:
            k3, v3 = StubAttention.registry[
                self.kv_sharing_target_layer_name
            ].last_kv
        else:
            k3, v3 = (
                x.view(t, self.num_kv_heads, self.head_size)
                for x in (key, value)
            )
            self.last_kv = (k3, v3)
        out = self.kernel(query.view(t, self.num_heads, self.head_size), k3, v3)
        return out.reshape(t, -1).to(torch.bfloat16)


class _KVBProj:
    """vLLM's ``ColumnParallelLinear``: ``(x @ W.T, None)``.

    Each head's rows are ``[k_nope P | v V]``.
    """

    def __init__(self, weight):
        self.weight = weight

    def __call__(self, x):
        return x @ self.weight.T, None


class StubMLAAttention:
    """vLLM's ``MLAAttention``, with its trap.

    The trap: the latent cache's ``num_kv_heads`` and ``head_size``.

    The forward follows vLLM's prefill path (``forward_mha``): whole per-head
    keys, the shared rotated ``k_pe`` broadcast to every head.
    ``_mla_reference_rows`` never builds those keys.
    """

    registry: dict = (
        StubAttention.registry
    )  # one no_compile_layers registry for both classes
    metadata: dict = {}  # the forward context's attn_metadata, by layer name

    def __init__(
        self,
        name,
        heads=2,
        qk_nope=4,
        qk_rope=2,
        v_head_dim=3,
        kv_lora_rank=5,
        scale=0.37,
        weight=None,
        seed=0,
    ):
        self.layer_name, self.num_heads = name, heads
        self.qk_nope_head_dim, self.qk_rope_head_dim = qk_nope, qk_rope
        self.qk_head_dim, self.v_head_dim = qk_nope + qk_rope, v_head_dim
        self.kv_lora_rank, self.scale = kv_lora_rank, scale
        self.num_kv_heads, self.head_size = 1, kv_lora_rank + qk_rope
        self.sliding_window, self.kv_cache_dtype = None, "auto"
        self.dcp_q_replicate = self.use_pcp = self.use_sparse = False
        self.impl = types.SimpleNamespace(scale=scale, dcp_world_size=1)
        if weight is None:
            gen = torch.Generator().manual_seed(1000 + seed)
            weight = torch.randn(
                heads * (qk_nope + v_head_dim), kv_lora_rank, generator=gen
            )
            weight = (weight * kv_lora_rank**-0.5).to(torch.bfloat16)
        self.kv_b_proj = _KVBProj(weight)
        self.out_dtype = torch.bfloat16
        StubMLAAttention.registry[name] = self
        prefill = types.SimpleNamespace(
            chunked_context=None, q_data_type=torch.bfloat16
        )
        StubMLAAttention.metadata[name] = types.SimpleNamespace(
            num_decode_tokens=0, prefill=prefill
        )

    def keys_values(self, kv_c_normed, k_pe):
        """Per-head (k, v) as the prefill path builds them.

        k is ``[T, H, P+R]``, v is ``[T, H, V]``.
        """
        t, h = kv_c_normed.shape[0], self.num_heads
        kv = self.kv_b_proj(kv_c_normed)[0].view(
            t, h, self.qk_nope_head_dim + self.v_head_dim
        )
        k_nope, v = kv.split([self.qk_nope_head_dim, self.v_head_dim], dim=-1)
        return (
            torch.cat(
                [k_nope, k_pe.expand(t, h, self.qk_rope_head_dim)], dim=-1
            ),
            v,
        )

    def forward(
        self, q, kv_c_normed, k_pe, output_shape=None, q_dcp_replicated=None
    ):
        del output_shape, q_dcp_replicated  # Unused: vLLM's signature.
        if (
            getattr(self, "forced_output_numel", None) is not None
        ):  # malformed inputs: no real math
            return torch.zeros(self.forced_output_numel, dtype=self.out_dtype)
        t, h = q.shape[0], self.num_heads
        k, v = self.keys_values(kv_c_normed, k_pe)
        if (
            getattr(self, "ref_v_perm", None) is not None
        ):  # a kernel that mixed up value heads
            v = v[:, list(self.ref_v_perm)]
        logits = torch.einsum("thd,nhd->htn", q.float(), k.float()) * getattr(
            self, "ref_scale", self.scale
        )
        future = torch.ones(t, t, dtype=torch.bool).triu(1)
        probs = torch.softmax(logits.masked_fill(future, float("-inf")), dim=-1)
        out = torch.einsum("htn,nhd->thd", probs, v.float())
        return out.reshape(t, h * self.v_head_dim).to(self.out_dtype)


#: The unwrapped forwards: ``register()`` patches the classes in place, so each
#: load resets them.
_STUB_FORWARD = StubAttention.forward
_STUB_MLA_FORWARD = StubMLAAttention.forward


def _attn(i, heads=4, kv_heads=4, d=8, **kw):
    return StubAttention(_name(i), heads, kv_heads, d, **kw)


def _mla(i, **kw):
    return StubMLAAttention(_name(i), seed=i, **kw)


def _run_forward(layers, t, d=8, seed=0):
    """One prefill of random q/k/v through every layer.

    Returns each layer's eager ``rows(positions)``.
    """
    gen = torch.Generator().manual_seed(seed)
    refs, keys = [], {}
    for layer in layers:
        q = _bf16(gen, t, layer.num_heads * d)
        k = v = None
        if not layer.kv_sharing_target_layer_name:
            keys[layer.layer_name] = k = _bf16(gen, t, layer.num_kv_heads * d)
            v = _bf16(gen, t, layer.num_kv_heads * d)
        layer.forward(q, k, v)
        # A sharing layer's keys are its target's INPUT, not what the stub
        # cached.
        refs.append(
            functools.partial(
                _reference_rows,
                layer,
                q,
                keys[layer.kv_sharing_target_layer_name or layer.layer_name],
            )
        )
    return refs


def _run_mla_forward(layers, t, seed=0):
    """Calls each layer as vLLM's MLA wrapper calls it.

    Returns each layer's eager ``rows(positions)``.
    """
    gen = torch.Generator().manual_seed(seed)
    refs = []
    for layer in layers:
        q = _bf16(gen, t, layer.num_heads, layer.qk_head_dim)
        kv_c = _bf16(gen, t, layer.kv_lora_rank)
        k_pe = _bf16(gen, t, 1, layer.qk_rope_head_dim)
        layer.forward(
            q,
            kv_c,
            k_pe,
            output_shape=(t, layer.num_heads * layer.v_head_dim),
            q_dcp_replicated=None,
        )
        refs.append(
            functools.partial(_mla_reference_rows, layer, q, kv_c, k_pe)
        )
    return refs


def _install_stub_vllm(monkeypatch, with_mla):
    context = types.SimpleNamespace(
        no_compile_layers=StubAttention.registry,
        attn_metadata=StubMLAAttention.metadata,
    )
    package = "vllm.model_executor.layers.attention"
    contents = {
        "vllm": {},
        "vllm.model_executor": {},
        "vllm.model_executor.layers": {},
        package: {},
        f"{package}.attention": {"Attention": StubAttention},
        "vllm.forward_context": {"get_forward_context": lambda: context},
        "vllm.distributed": {},
        "vllm.distributed.parallel_state": {
            "get_tensor_model_parallel_rank": lambda: 0
        },
    }
    if with_mla:
        contents[f"{package}.mla_attention"] = {
            "MLAAttention": StubMLAAttention
        }
    else:
        monkeypatch.delitem(
            sys.modules, f"{package}.mla_attention", raising=False
        )
    for name, members in contents.items():
        module = types.ModuleType(name)
        module.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, module)


class Box:
    """One freshly loaded, registered plugin over the stub vLLM.

    With it come its job directory and its PUTs.
    """

    def __init__(self, monkeypatch, root, with_mla=True):
        _install_stub_vllm(monkeypatch, with_mla)
        StubAttention.registry.clear()
        StubMLAAttention.metadata.clear()
        monkeypatch.setattr(StubAttention, "forward", _STUB_FORWARD)
        monkeypatch.setattr(StubMLAAttention, "forward", _STUB_MLA_FORWARD)
        monkeypatch.setitem(
            sys.modules, "requests", types.SimpleNamespace(put=self._put)
        )
        monkeypatch.setenv("SMOLBENCH_ATTN_DIR", str(root))
        monkeypatch.setenv("SMOLBENCH_ATTN_GATE_TOL", "3e-2")
        monkeypatch.delenv("SMOLBENCH_ATTN_FILL", raising=False)
        self.root, self.uploads, self.sent, self.script = root, {}, [], []
        self.job_mtime_ns = time.time_ns()
        # Loaded from a .py copy: the asset's .txt name has no import loader.
        source = root / "smolbench_attn.py"
        source.write_text(PLUGIN.read_text(encoding="utf-8"), encoding="utf-8")
        # load_by_path registers the module; monkeypatch takes the entry out at
        # teardown.
        monkeypatch.setitem(sys.modules, "smolbench_attn", None)
        self.plugin = load_by_path(source, "smolbench_attn")
        no_sleep = types.SimpleNamespace(sleep=lambda _s: None, time=time.time)
        monkeypatch.setattr(self.plugin, "time", no_sleep)
        self.plugin.register()

    def _put(self, url, data=None, headers=None, timeout=None):
        """``requests.put``: record the attempt, then answer a status.

        The answer is the next scripted status (default 200).
        """
        del timeout  # Unused: the plugin passes requests.put's timeout.
        self.sent.append((url, bytes(data), dict(headers or {})))
        status = 200
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            status = step
        if status == 200:
            self.uploads[url] = bytes(data)
        return types.SimpleNamespace(status_code=status)

    def arm(self, job_id, n_tokens, positions, *, seq=1, tp=1, **fields):
        job = {
            "job_id": job_id,
            "seq": seq,
            "n_tokens": n_tokens,
            "positions": positions,
            "put_urls": [f"put://{job_id}/r{r}.npz" for r in range(tp)],
            "meta_put_urls": [f"put://{job_id}/r{r}.json" for r in range(tp)],
            **fields,
        }
        path = self.root / "current.json"
        path.write_text(json.dumps(job))
        # The plugin re-reads the file only when its mtime changed: two jobs
        # armed inside one tick of the file system's clock would otherwise leave
        # the second one unread.
        self.job_mtime_ns += 1_000_000
        os.utime(path, ns=(self.job_mtime_ns, self.job_mtime_ns))

    def arm_reduced(self, job_id, mode, classes, positions=None, **fields):
        """Arm a mass or summary job over well-formed ``classes``.

        The prompt is the tokens of the classes below 3, and the gate is at the
        last token unless ``positions`` says otherwise.
        """
        t = len(classes)
        self.arm(
            job_id,
            t,
            [t - 1] if positions is None else positions,
            mode=mode,
            query_start=sum(c < 3 for c in classes),
            classes=classes,
            **fields,
        )

    def done(self, job_id, rank=0):
        return json.loads(
            (self.root / "done" / f"{job_id}.r{rank}.json").read_text()
        )

    def ok(self, job_id, rank=0):
        done = self.done(job_id, rank)
        assert done["ok"] is True, done
        return done

    def failed(self, job_id, *reasons):
        """The done file of a job that failed cleanly.

        Every reason is in its error, and nothing was uploaded.
        """
        done = self.done(job_id)
        assert done["ok"] is False and not self.uploads, done
        for reason in reasons:
            assert reason in done["error"], done["error"]
        return done

    def npz(self, job_id, rank=0):
        return np.load(io.BytesIO(self.uploads[f"put://{job_id}/r{rank}.npz"]))

    def meta(self, job_id, rank=0):
        return json.loads(self.uploads[f"put://{job_id}/r{rank}.json"])


@pytest.fixture(name="box")
def fixture_box(monkeypatch, tmp_path):
    return Box(monkeypatch, tmp_path)


def _rank_boxes(monkeypatch, tmp_path):
    """One freshly loaded plugin per tensor-parallel rank.

    Each rank has its own, as with one process per rank.
    """
    for rank in range(2):
        rank_dir = tmp_path / f"r{rank}"
        rank_dir.mkdir()
        box = Box(monkeypatch, rank_dir)
        monkeypatch.setattr(box.plugin, "_rank", lambda rank=rank: rank)
        yield rank, box


# -------------------------------------------------- rows mode, arming, the gate
def test_rows_match_eager_reference_across_window_gqa_sink_softcap_kv_sharing(
    box,
) -> None:
    t, d, positions = 40, 16, [33, 39]
    layers = [
        _attn(0, 8, 4, d),  # plain GQA
        _attn(1, 8, 4, d, window=7),  # sliding
        _attn(2, 8, 8, d, sinks=torch.randn(8)),  # gpt-oss sink
        _attn(3, 8, 4, d, soft_cap=5.0),  # softcap
        _attn(4, 8, 4, d, kv_target=_name(1), window=7),  # Gemma-4 KV share
    ]
    box.arm("q7", t, positions)
    refs = _run_forward(layers, t, d)

    assert box.ok("q7")["gate_max_rel"] < 3e-2
    npz, meta = box.npz("q7"), box.meta("q7")
    assert list(npz["layers"]) == [0, 1, 2, 3, 4] and meta["layers"] == [
        0,
        1,
        2,
        3,
        4,
    ]
    assert npz["rows"].shape == (5, 2, 8, t) and npz["rows"].dtype == np.float16
    assert list(npz["has_sink"]) == [False, False, True, False, False]
    assert list(npz["sliding_window"]) == [0, 7, 0, 0, 7]
    assert list(npz["kv_shared_from"]) == [-1, -1, -1, -1, 1]
    assert list(npz["positions"]) == positions
    for li, (layer, ref) in enumerate(zip(layers, refs)):
        ref_rows, ref_sink = ref(positions)
        got, sink = _tensor(npz["rows"][li]), _tensor(npz["sink"][li])
        assert torch.allclose(got, ref_rows, atol=2e-3), layer.layer_name
        total = (
            got.sum(-1) + sink
        )  # the sink column restores the mass it took from the row
        assert torch.allclose(total, torch.ones_like(total), atol=5e-3)
        if ref_sink is not None:
            assert torch.allclose(sink, ref_sink, atol=2e-3)
        for pi, p in enumerate(
            positions
        ):  # causality and the window are exact zeros
            if p + 1 < t:
                assert float(got[pi, :, p + 1 :].abs().max()) == 0.0
            if layer.sliding_window and p - (layer.sliding_window - 1) > 0:
                assert (
                    float(
                        got[pi, :, : p - (layer.sliding_window - 1)].abs().max()
                    )
                    == 0.0
                )
    assert (
        meta["n_tokens"] == t and meta["rank"] == 0 and meta["gate_tol"] == 3e-2
    )
    assert set(meta["gate"]) == {layer.layer_name for layer in layers}


@pytest.mark.parametrize(
    "with_mla", [True, False], ids=["vllm-with-mla", "vllm-without-mla"]
)
def test_plain_attention_meta_says_mha_with_or_without_the_mla_module(
    monkeypatch, tmp_path, with_mla
):
    box = Box(monkeypatch, tmp_path, with_mla)
    assert (StubMLAAttention.forward is _STUB_MLA_FORWARD) is not with_mla
    box.arm("pa", 10, [9])
    _run_forward([_attn(0, 4, 2)], 10)
    box.ok("pa")
    meta = box.meta("pa")
    assert meta["attention"] == "mha"
    assert meta["num_kv_heads_local"] == 2 and meta["head_size"] == 8
    assert not {"qk_head_dim", "v_head_dim", "kv_lora_rank"} & set(meta)
    assert meta["capture_version"] == 2
    assert "prompt_entropy" not in box.npz("pa").files  # mass mode only


def test_only_the_armed_forward_is_captured_and_only_once_per_seq(box) -> None:
    layer = _attn(0)
    _run_forward([layer], 12)  # warm-up: no current.json
    box.arm("q1", 20, [19], seq=5)
    _run_forward([layer], 12)  # wrong length
    assert not (box.root / "done").exists() and not box.uploads
    _run_forward([layer], 20)
    box.ok("q1")
    box.uploads.clear()
    _run_forward([layer], 20)  # same seq again
    assert not box.uploads
    box.arm("q1", 20, [19], seq=6)
    _run_forward([layer], 20)
    assert "put://q1/r0.npz" in box.uploads


def test_bad_positions_fail_without_touching_the_kernel_output(box) -> None:
    box.arm("oob", 10, [10])
    _run_forward([_attn(0)], 10)
    box.failed("oob", "outside sequence")


def test_register_wraps_once_and_a_broken_job_file_never_breaks_serving(
    box,
) -> None:
    plain, latent = StubAttention.forward, StubMLAAttention.forward
    assert latent is not _STUB_MLA_FORWARD
    box.plugin.register()
    assert StubAttention.forward is plain and StubMLAAttention.forward is latent
    (box.root / "current.json").write_text(
        json.dumps({"job_id": "x", "seq": 1, "n_tokens": 10, "positions": None})
    )
    out = _run_forward([_attn(0)], 10)
    assert out and not box.uploads


def test_a_malformed_class_vector_never_arms_the_job(box, capsys) -> None:
    layer = _attn(0)
    above_4 = [0] * 5 + [3, 3, 4, 4, 5]
    short, above = (
        "classes has 9 entries for 10 tokens",
        "classes [5] outside 0..4",
    )
    bad = [
        ("mass", [0] * 9, short),
        ("summary", [0] * 9, short),
        ("summary", above_4, above),
        ("mass", above_4, above),
    ]
    for seq, (mode, classes, reason) in enumerate(bad, 1):
        box.arm(
            f"bad{seq}",
            10,
            [9],
            seq=seq,
            mode=mode,
            query_start=5,
            classes=classes,
        )
        _run_forward([layer], 10)
        assert (
            reason in capsys.readouterr().out
        )  # this very job was read, and refused
    assert not box.uploads and not (box.root / "done").exists()
    box.arm_reduced("c4", "summary", [0] * 5 + [3, 3, 4, 4, 4], seq=5)
    _run_forward([layer], 10)
    box.ok("c4")


def test_the_gate_fails_the_job_when_the_layer_lies_about_its_scale(
    box,
) -> None:
    """A NaN error is not within tolerance either.

    Summary mode runs the same gate.
    """
    layers = [_attn(0, d=16), _attn(1, d=16)]
    layers[1].impl.scale = (
        0.01  # reported to the plugin; the "kernel" output uses ref_scale
    )
    summary = {
        "mode": "summary",
        "query_start": 10,
        "classes": [0] * 10 + [3] * 14,
    }
    jobs = [
        ("bad", 4.0, {}),
        ("nan", float("nan"), {}),
        ("badsum", 4.0, summary),
    ]
    for seq, (job_id, ref_scale, fields) in enumerate(jobs, 1):
        layers[1].ref_scale = ref_scale
        box.arm(job_id, 24, [23], seq=seq, **fields)
        _run_forward(layers, 24, 16)
        done = box.failed(job_id, "gate failed")
        if job_id == "bad":
            assert done["gate_max_rel"] > 3e-2


# ------------------------------------------------------- mass and summary modes
T, QS = 40, 24
CLASSES = (
    [0] * 10 + [1] * 12 + [2] * 2 + [3] * 16
)  # informative, pad run, template, completion
MLA_T, MLA_QS = 30, 18
MLA_CLASSES = [0] * 8 + [1] * 8 + [2] * 2 + [3] * 12


def _scenario(box, monkeypatch, kind, chunk_rows=5):
    """Layers, sizes and forward of one reduced-mode job.

    The job is run in chunks of ``chunk_rows`` queries.
    """
    if kind == "mha":
        sinks = torch.full(
            (8,), 3.0
        )  # a large sink share keeps H far from the prompt entropy
        # Another logit per head, of both signs: a sink of the wrong head or
        # sign changes the rows.
        signed = torch.randn(8, generator=torch.Generator().manual_seed(1))
        assert signed.min() < -0.5 and signed.max() > 0.5
        layers = [
            _attn(0, 8, 4, 16, window=9),
            _attn(1, 8, 8, 16, sinks=sinks),
            _attn(2, 8, 4, 16, soft_cap=4.0, kv_target=_name(0), window=9),
            _attn(3, 8, 4, 16),
            _attn(4, 8, 4, 16, sinks=signed),
            _attn(5, 8, 4, 16, soft_cap=4.0),
        ]
        t, qs, classes, positions = T, QS, CLASSES, [T - 1, 30]
        run = functools.partial(_run_forward, layers, t, 16, seed=3)
    else:
        layers = [_mla(0), _mla(1)]
        t, qs, classes, positions = MLA_T, MLA_QS, MLA_CLASSES, [MLA_T - 1, 20]
        run = functools.partial(_run_mla_forward, layers, t, seed=8)
    monkeypatch.setattr(
        box.plugin, "MASS_CHUNK_ELEMENTS", layers[0].num_heads * t * chunk_rows
    )
    return layers, t, qs, classes, positions, run


def _eager_row_stats(ref, query_start, classes):
    """Eager float64 ``pe``, its split, entropy, mass.

    ``pe`` is ``[P, H]`` (NaN without prompt mass), its split ``[P, H, 3]``.
    """
    rows, sink = ref(list(range(query_start, len(classes))))
    rows = rows.double()
    cls = torch.tensor(classes)
    prompt = rows[..., :query_start]
    total = prompt.sum(-1, keepdim=True)
    # entr(x) is -x ln x, and 0 at 0.
    terms = torch.special.entr(prompt / torch.where(total > 0, total, 1.0))
    pe_c = torch.stack(
        [terms[..., cls[:query_start] == c].sum(-1) for c in range(3)], dim=-1
    )
    pe = torch.where(total[..., 0] > 0, terms.sum(-1), float("nan"))
    full = (
        rows
        if sink is None
        else torch.cat([rows, sink.double()[..., None]], dim=-1)
    )
    ent = torch.special.entr(full).sum(-1)
    # Class 4 counts as 3.
    onehot = torch.nn.functional.one_hot(cls.clamp(max=3), 4).double()
    return pe, pe_c, ent, torch.einsum("phn,nc->phc", rows, onehot)


@pytest.mark.parametrize(
    "kind, chunk_rows", [("mha", 7), ("mha", 8), ("mla", 5), ("mla", 4)]
)
def test_mass_mode_reduces_every_response_row_like_the_eager_reference(
    box, monkeypatch, kind, chunk_rows
):
    """Per-class mass, entropy, sink and prompt entropy.

    8 and 4 divide the 16 and 12 rows exactly.
    """
    layers, t, qs, classes, positions, run = _scenario(
        box, monkeypatch, kind, chunk_rows
    )
    box.arm_reduced("m1", "mass", classes, positions)
    refs = run()

    box.ok("m1")
    npz, meta = box.npz("m1"), box.meta("m1")
    n_layers, heads = len(layers), layers[0].num_heads
    assert "rows" not in npz.files
    assert (
        npz["mass"].shape == (n_layers, t - qs, heads, 4)
        and npz["mass"].dtype == np.float16
    )
    assert (
        npz["entropy"].shape == npz["sink"].shape == (n_layers, t - qs, heads)
    )
    pe = npz["prompt_entropy"]
    assert pe.dtype == np.float16 and pe.shape == npz["entropy"].shape
    assert list(npz["classes"]) == classes and int(npz["query_start"]) == qs
    assert (
        meta["mode"] == "mass"
        and meta["query_start"] == qs
        and meta["n_classes"] == 4
    )
    assert meta["rows_shape"] == [n_layers, t - qs, heads, 4]
    assert meta["capture_version"] == 2 and meta["attention"] == kind
    rows_at = list(range(qs, t))
    for li, (layer, ref) in enumerate(zip(layers, refs)):
        _, ref_sink = ref(rows_at)
        ref_pe, _, ref_ent, ref_mass = (
            x.float() for x in _eager_row_stats(ref, qs, classes)
        )
        got_mass, got_sink = _tensor(npz["mass"][li]), _tensor(npz["sink"][li])
        assert torch.allclose(got_mass, ref_mass, atol=3e-3), layer.layer_name
        assert torch.allclose(
            _tensor(npz["entropy"][li]), ref_ent, atol=2e-2
        ), layer.layer_name
        if ref_sink is None:
            assert float(got_sink.abs().max()) == 0.0
        else:
            assert torch.allclose(got_sink, ref_sink, atol=3e-3)
        total = got_mass.sum(-1) + got_sink
        assert torch.allclose(total, torch.ones_like(total), atol=5e-3)
        got_pe = _tensor(pe[li])
        assert torch.equal(
            torch.isnan(got_pe), torch.isnan(ref_pe)
        ), layer.layer_name
        finite = ~torch.isnan(ref_pe)
        assert torch.allclose(
            got_pe[finite], ref_pe[finite], atol=1e-2, rtol=2e-3
        ), layer.layer_name
        if kind == "mla":
            assert finite.all()
        else:  # the prompt-only entropy is not the whole-row entropy
            whole = _tensor(npz["entropy"][li])
            assert (
                float((whole[finite] - got_pe[finite]).abs().max()) > 0.1
            ), layer.layer_name
        if (
            layer.sliding_window
        ):  # pad mass is exactly zero once the window has slid past the pad run
            far = [
                p - qs for p in rows_at if p - (layer.sliding_window - 1) > 21
            ]
            assert float(got_mass[far, :, 1].abs().max()) == 0.0


def test_prompt_entropy_is_nan_once_the_window_has_slid_past_the_prompt(
    box,
) -> None:
    """Row i = p - query_start sees a prompt key iff i < w - 1.

    Window w admits keys j >= p - (w - 1).
    """
    w = 9
    layers = [_attn(0, d=16, window=w), _attn(1, d=16)]
    box.arm_reduced("pe2", "mass", [0] * QS + [3] * (T - QS))
    _run_forward(layers, T, 16, seed=7)
    npz = box.npz("pe2")
    windowed, glob = (
        npz["prompt_entropy"][i].astype(np.float32) for i in (0, 1)
    )  # [P, H]
    assert np.isfinite(windowed[: w - 1]).all()
    assert np.isnan(windowed[w - 1 :]).all()
    assert (
        windowed[w - 2] == 0.0
    ).all()  # exactly one prompt key left: a point mass
    assert (windowed[: w - 2] > 0.0).all()
    assert np.isfinite(glob).all() and (glob > 0).all()
    prompt_mass = npz["mass"][0, :, :, :3].astype(np.float32).sum(-1)
    assert (prompt_mass[w - 1 :] == 0.0).all()


def test_without_a_prompt_prompt_entropy_is_nan_in_mass_and_zero_in_summary(
    box,
) -> None:
    layer = _attn(0)
    for seq, mode in enumerate(("mass", "summary"), 1):
        box.arm_reduced(mode, mode, [3] * 12, seq=seq)
        _run_forward([layer], 12, seed=2)
    pe = box.npz("mass")["prompt_entropy"]
    assert pe.shape == (1, 12, 4) and np.isnan(pe).all()
    npz = box.npz("summary")
    assert int(npz["rows"]) == 12
    for name in (
        "n_prompt_entropy",
        "n_pad_ratio",
        "sum_prompt_entropy",
        "sum_pad_ratio",
        "sum_m_hp",
        "sum_chain_hi",
        "sum_chain_lo",
    ):
        assert (npz[name] == 0).all(), name
    assert (
        np.isfinite(npz["sum_entropy"]).all() and (npz["sum_entropy"] > 0).all()
    )


#: Per-(layer, head) arrays of a summary npz (float64 sums and int64 counts).
_SUMMARY_SUMS = (
    "sum_entropy",
    "sum_prompt_entropy",
    "sum_mass",
    "sum_sink",
    "sum_pad_ratio",
    "sum_m_hp",
    "sum_chain_hi",
    "sum_chain_lo",
)
_SUMMARY_COUNTS = ("n_prompt_entropy", "n_pad_ratio")


def _assert_summary_matches_mass(mass, summary, classes, query_start):
    """Summary sums equal float64 sums of the mass-mode values.

    The summary sums are of unrounded rows; the mass-mode values are the same
    rows' float16 values.
    """
    p = mass["mass"].shape[1]
    ref = summarize_rows(
        mass["mass"],
        mass["entropy"],
        mass["sink"],
        mass["prompt_entropy"],
        classes,
        query_start,
    )
    assert int(summary["rows"]) == p
    for name in _SUMMARY_COUNTS:
        np.testing.assert_array_equal(summary[name], ref[name], err_msg=name)
    for (
        name
    ) in (
        _SUMMARY_SUMS
    ):  # the chain-rule sums carry float16 errors scaled by several nats
        atol = (
            5e-3
            if name in ("sum_m_hp", "sum_chain_hi", "sum_chain_lo")
            else 1e-4
        )
        np.testing.assert_allclose(
            summary[name], ref[name], rtol=1e-3, atol=atol * p, err_msg=name
        )


@pytest.mark.parametrize("kind", ["mha", "mla"])
def test_summary_mode_equals_the_float64_sums_of_the_mass_mode_rows(
    box, monkeypatch, kind
) -> None:
    _, _, qs, classes, positions, run = _scenario(box, monkeypatch, kind)
    for seq, mode in enumerate(("mass", "summary"), 1):
        box.arm_reduced(mode, mode, classes, positions, seq=seq)
        run()
        box.ok(mode)
    summary = box.npz("summary")
    _assert_summary_matches_mass(box.npz("mass"), summary, classes, qs)
    if (
        kind == "mha"
    ):  # window 9: rows i < 8 see a prompt key, the global layers all 16 rows
        assert summary["n_prompt_entropy"][:, 0].tolist() == [
            8,
            16,
            8,
            16,
            16,
            16,
        ]
        assert (summary["n_pad_ratio"] == 16).all()
        assert (
            float(
                np.abs(
                    summary["sum_entropy"] - summary["sum_prompt_entropy"]
                ).max()
            )
            > 1.0
        )
    else:
        assert (
            box.meta("summary")["attention"] == "mla"
            and (summary["n_prompt_entropy"] == 12).all()
        )


def test_summary_npz_holds_sums_not_rows_and_the_meta_names_the_mode(
    box,
) -> None:
    t, qs, classes = 20, 12, [0] * 12 + [3] * 8
    box.arm_reduced("s", "summary", classes)
    _run_forward([_attn(0, 4, 2), _attn(1, 4, 2, window=5)], t, seed=1)
    assert box.ok("s")["gate_max_rel"] < 3e-2
    npz, meta = box.npz("s"), box.meta("s")
    assert meta["mode"] == "summary" and meta["capture_version"] == 4
    assert meta["rows_shape"] == [2, t - qs, 4, 4] and meta["query_start"] == qs
    assert meta["n_classes"] == 4 and meta["bytes"] == len(
        box.uploads["put://s/r0.npz"]
    )
    assert not {"mass", "entropy", "prompt_entropy", "sink"} & set(npz.files)
    assert int(npz["rows"]) == t - qs and npz["rows"].shape == ()
    assert int(npz["capture_version"]) == 4
    for name in _SUMMARY_SUMS:
        assert npz[name].dtype == np.float64, name
        assert npz[name].shape == (
            (2, 4, 4) if name == "sum_mass" else (2, 4)
        ), name
    for (
        name,
        tail,
    ) in (
        client.SUMMARY_V4_ARRAYS.items()
    ):  # version 4: class split and answer sums
        assert npz[name].shape == (2, 4) + tail, name
        assert npz[name].dtype == (
            np.int64 if name.startswith("n_") else np.float64
        ), name
    assert npz["rows_answer"].shape == () and int(npz["rows_answer"]) == 0
    assert (npz["sum_entropy_answer"] == 0).all() and (
        npz["n_prompt_entropy_answer"] == 0
    ).all()
    for name in _SUMMARY_COUNTS:
        assert np.issubdtype(npz[name].dtype, np.integer) and npz[
            name
        ].shape == (2, 4), name
    for name in (
        "classes",
        "query_start",
        "layers",
        "positions",
        "has_sink",
        "sliding_window",
        "kv_shared_from",
    ):
        assert name in npz.files, name
    assert (
        list(npz["sliding_window"]) == [0, 5]
        and list(npz["classes"]) == classes
    )
    assert set(client.SUMMARY_ARRAYS) <= set(npz.files)


# ---------------------------------------------- version 4: class split, class 4
def _assert_by_class_matches_eager(
    npz, li, ref, query_start, classes, atol=None
):
    pe, pe_c, ent, mass = _eager_row_stats(ref, query_start, classes)
    defined = ~torch.isnan(pe)
    want = torch.where(defined[..., None], pe_c, 0.0).sum(0).numpy()
    got = npz["sum_prompt_entropy_by_class"][li]
    n = defined.sum(0).numpy()
    np.testing.assert_array_equal(npz["n_prompt_entropy"][li], n)
    atol = atol or 1e-5 * max(int(n.max()), 1)
    np.testing.assert_allclose(
        got, want, rtol=1e-4, atol=atol, err_msg=f"layer {li}"
    )
    total = npz["sum_prompt_entropy"][
        li
    ]  # the split sums to the total up to float32 summation order
    assert (
        np.abs(got.sum(-1) - total) <= 1e-6 * np.abs(total) + 1e-7 * n
    ).all(), li
    assert (got >= 0).all() and ((n > 0) | (got.sum(-1) == 0)).all()
    return pe, pe_c, ent, mass


@pytest.mark.parametrize(
    "kind, query_start",
    [("mha", 1), ("mha", 9), ("mha", 24), ("mha", 33), ("mla", MLA_QS)],
)
def test_summary_class_split_equals_a_direct_eager_computation(
    box, monkeypatch, kind, query_start
):
    """Global, GQA, sink, soft cap, window and MLA layers.

    Several query chunks.
    """
    if kind == "mha":
        t, chunk_rows = T, 3
        layers = [
            _attn(0, 8, 4, 16),
            _attn(1, 8, 8, 16, sinks=torch.full((8,), 2.0)),
            _attn(2, 8, 4, 16, soft_cap=4.0),
            _attn(3, 8, 4, 16, window=6),
        ]
        classes = ([0, 1, 1, 2] * 10)[:query_start] + [3] * (t - query_start)
        run = functools.partial(_run_forward, layers, t, 16, seed=query_start)
    else:
        t, chunk_rows, classes = MLA_T, 4, MLA_CLASSES
        layers = [_mla(0), _mla(1)]
        run = functools.partial(_run_mla_forward, layers, t, seed=8)
    heads = layers[0].num_heads
    monkeypatch.setattr(
        box.plugin, "MASS_CHUNK_ELEMENTS", heads * t * chunk_rows
    )
    box.arm_reduced("bc", "summary", classes)
    refs = run()
    box.ok("bc")
    npz = box.npz("bc")
    assert npz["sum_prompt_entropy_by_class"].shape == (len(layers), heads, 3)
    for li, ref in enumerate(refs):
        _assert_by_class_matches_eager(
            npz,
            li,
            ref,
            query_start,
            classes,
            atol=1e-4 if kind == "mla" else None,
        )
    if kind == "mha":  # window 6: only rows i < 5 see a prompt key
        assert (npz["n_prompt_entropy"][3] == min(5, t - query_start)).all()
    else:
        assert box.meta("bc")["attention"] == "mla"


def test_summary_class_split_of_job_with_no_class_1_token_zero_class_1_column(
    box,
) -> None:
    t, qs = 24, 14
    classes = [0] * 12 + [2] * 2 + [3] * 10
    box.arm_reduced("n1", "summary", classes)
    refs = _run_forward([_attn(0, 4, 2), _attn(1, 4, 2, window=4)], t, seed=4)
    npz = box.npz("n1")
    assert (npz["sum_prompt_entropy_by_class"][..., 1] == 0.0).all()
    assert (npz["sum_prompt_entropy_by_class"][..., 0] > 0).all()
    for li, ref in enumerate(refs):
        _assert_by_class_matches_eager(npz, li, ref, qs, classes)


def test_class_4_labels_leave_every_existing_array_identical(
    box, monkeypatch
) -> None:
    """Only ``classes`` and the ``*_answer`` arrays may differ.

    The comparison is with and without class-4 labels.
    """
    t, qs = 30, 16
    monkeypatch.setattr(box.plugin, "MASS_CHUNK_ELEMENTS", 4 * 30 * 4)
    layers = [_attn(0, 4, 2, window=7), _attn(1, sinks=torch.full((4,), 1.0))]
    plain = [0] * 8 + [1] * 6 + [2] * 2 + [3] * 14
    labelled = plain[: qs + 9] + [4] * 5
    jobs = [
        ("m3", "mass", plain),
        ("m4", "mass", labelled),
        ("s3", "summary", plain),
        ("s4", "summary", labelled),
    ]
    for seq, (job_id, mode, classes) in enumerate(jobs, 1):
        box.arm_reduced(job_id, mode, classes, seq=seq)
        _run_forward(layers, t, seed=12)
        box.ok(job_id)
    for a, b, version in (("m3", "m4", 2), ("s3", "s4", 4)):
        x, y = box.npz(a), box.npz(b)
        assert set(x.files) == set(y.files)
        for name in x.files:
            if name != "classes" and not name.endswith("_answer"):
                np.testing.assert_array_equal(
                    x[name], y[name], err_msg=f"{a}/{b} {name}"
                )
        assert list(y["classes"]) == labelled
        assert box.meta(a)["n_classes"] == box.meta(b)["n_classes"] == 4
        assert (
            box.meta(a)["capture_version"]
            == box.meta(b)["capture_version"]
            == version
        )
    m = box.npz("m4")
    assert m["mass"].shape[-1] == 4 and not {
        f for f in m.files if "answer" in f or "by_class" in f
    }
    s = box.npz("s3")
    assert int(s["rows_answer"]) == 0 and all(
        (s[n] == 0).all() for n in s.files if n.endswith("_answer")
    )


def test_answer_sums_equal_the_all_rows_computation_restricted_to_class_4_rows(
    box, monkeypatch
) -> None:
    t, qs, n_answer = 36, 18, 7
    monkeypatch.setattr(
        box.plugin, "MASS_CHUNK_ELEMENTS", 4 * 36 * 5
    )  # the answer straddles chunks
    layers = [
        _attn(0, 4, 2),
        _attn(1, sinks=torch.linspace(-1.5, 3.0, 4)),
        _attn(2, 4, 2, window=12),
    ]
    classes = (
        [0] * 9 + [1] * 7 + [2] * 2 + [3] * (t - qs - n_answer) + [4] * n_answer
    )
    box.arm_reduced("ans", "summary", classes, [t - 1, 25])
    refs = _run_forward(layers, t, seed=21)
    box.ok("ans")
    npz = box.npz("ans")
    assert int(npz["rows_answer"]) == n_answer and int(npz["rows"]) == t - qs
    answer = torch.tensor(classes[qs:]) == 4
    for li, ref in enumerate(refs):
        pe, pe_c, ent, mass = _assert_by_class_matches_eager(
            npz, li, ref, qs, classes
        )
        ad = (~torch.isnan(pe)) & answer[:, None]
        np.testing.assert_array_equal(
            npz["n_prompt_entropy_answer"][li], ad.sum(0).numpy()
        )
        wants = {
            "sum_prompt_entropy": torch.where(ad, pe, torch.zeros_like(pe)).sum(
                0
            ),
            "sum_prompt_entropy_by_class": torch.where(
                ad[..., None], pe_c, torch.zeros_like(pe_c)
            ).sum(0),
            "sum_entropy": ent[answer].sum(0),
            "sum_mass": mass[answer].sum(0),
        }
        for whole, want in wants.items():
            name = f"{whole}_answer"
            np.testing.assert_allclose(
                npz[name][li], want.numpy(), rtol=1e-4, atol=1e-4, err_msg=name
            )
            assert (npz[name][li] <= npz[whole][li]).all(), name
        total = npz["sum_prompt_entropy_answer"][li]
        split = npz["sum_prompt_entropy_by_class_answer"][li].sum(-1)
        assert (
            np.abs(split - total) <= 1e-6 * np.abs(total) + 1e-7 * n_answer
        ).all()
    # Window 12: rows i < 11 see a prompt key, and the answer rows (i >= 11)
    # none of them.
    assert (npz["n_prompt_entropy_answer"][2] == 0).all() and (
        npz["sum_prompt_entropy_answer"][2] == 0
    ).all()
    assert (npz["n_prompt_entropy_answer"][:2] == n_answer).all()


# ---------------------------------------------------------- MLA (DeepSeek-V3.1)
@pytest.mark.parametrize(
    "qk_nope, v_head_dim", [(4, 3), (3, 3)]
)  # (3, 3): a k/v swap keeps the shapes
def test_mla_rows_equal_the_reference_softmax(box, qk_nope, v_head_dim) -> None:
    t, positions = 24, [5, 17, 23]
    layers = [_mla(i, qk_nope=qk_nope, v_head_dim=v_head_dim) for i in range(3)]
    box.arm("mla1", t, positions)
    refs = _run_mla_forward(layers, t, seed=11)

    assert box.ok("mla1")["gate_max_rel"] < 3e-2
    npz, meta = box.npz("mla1"), box.meta("mla1")
    assert list(npz["layers"]) == [0, 1, 2]
    assert npz["rows"].shape == (3, len(positions), 2, t)
    assert list(npz["kv_shared_from"]) == [-1, -1, -1]
    assert (
        list(npz["sliding_window"]) == [0, 0, 0] and not npz["has_sink"].any()
    )
    for li, (layer, ref) in enumerate(zip(layers, refs)):
        got = _tensor(npz["rows"][li])
        assert torch.allclose(
            got, ref(positions)[0], atol=2e-3
        ), layer.layer_name
        for pi, p in enumerate(positions):
            if p + 1 < t:
                assert float(got[pi, :, p + 1 :].abs().max()) == 0.0
    # Per-head shapes, not the latent cache's traps (1 kv head, head size
    # L + R).
    assert meta["num_heads_local"] == 2
    assert meta["num_kv_heads_local"] == meta["num_heads_local"]
    assert meta["head_size"] == qk_nope + 2
    assert meta["attention"] == "mla"
    assert (
        meta["qk_head_dim"] == qk_nope + 2
        and meta["v_head_dim"] == 3
        and meta["kv_lora_rank"] == 5
    )
    assert isinstance(meta["head_order"], str) and meta["head_order"]
    assert meta["capture_version"] == 2


@pytest.mark.parametrize(
    "attr, value, positions",
    [("ref_scale", 4.0, [19]), ("ref_v_perm", (1, 0), [19, 12])],
)
def test_mla_gate_fails_a_kernel_with_another_scale_or_permuted_value_heads(
    box, attr, value, positions
):
    layer = _mla(0)
    setattr(layer, attr, value)
    box.arm("g", 20, positions)
    _run_mla_forward([layer], 20, seed=4)
    assert box.failed("g", "gate failed")["gate_max_rel"] > 3e-2


def test_mla_two_rank_split_concatenates_to_the_full_model(
    monkeypatch, tmp_path
) -> None:
    """Local head j of rank r is global head 2r + j."""
    t, positions = 18, [9, 17]
    gen = torch.Generator().manual_seed(21)
    weight = (torch.randn(4 * (4 + 3), 5, generator=gen) * 5**-0.5).to(
        torch.bfloat16
    )
    q, kv_c, k_pe = _bf16(gen, t, 4, 6), _bf16(gen, t, 5), _bf16(gen, t, 1, 2)
    full = _mla(0, heads=4, weight=weight)
    ref, _ = _mla_reference_rows(full, q, kv_c, k_pe, positions)  # [P, 4, T]

    per_rank = []
    for rank, box in _rank_boxes(monkeypatch, tmp_path):
        layer = _mla(
            0, weight=weight[rank * 14 : (rank + 1) * 14]
        )  # ColumnParallel shard
        box.arm("tp2", t, positions, tp=2)
        layer.forward(
            q[:, 2 * rank : 2 * rank + 2].contiguous(),
            kv_c,
            k_pe,
            output_shape=(t, 2 * 3),
            q_dcp_replicated=None,
        )
        assert box.ok("tp2", rank)["rank"] == rank
        meta = box.meta("tp2", rank)
        assert (
            meta["rank"] == rank
            and meta["tp"] == 2
            and meta["num_heads_local"] == 2
        )
        per_rank.append(box.npz("tp2", rank)["rows"][0])
    assert torch.allclose(
        _tensor(np.concatenate(per_rank, axis=1)), ref, atol=2e-3
    )


def test_summary_class_split_of_two_ranks_concatenates_to_the_full_model(
    monkeypatch, tmp_path
) -> None:
    t, d, qs = 26, 8, 15
    gen = torch.Generator().manual_seed(31)
    q, k, v = (_bf16(gen, t, 4 * d) for _ in range(3))
    classes = [0] * 6 + [1] * 7 + [2] * 2 + [3] * 11
    ref = functools.partial(_reference_rows, _attn(0, d=d), q, k)
    per_rank = []
    for rank, box in _rank_boxes(monkeypatch, tmp_path):
        layer = _attn(0, 2, 2, d)
        box.arm_reduced("tp2s", "summary", classes, tp=2)
        cols = slice(rank * 2 * d, (rank + 1) * 2 * d)
        layer.forward(
            q[:, cols].contiguous(),
            k[:, cols].contiguous(),
            v[:, cols].contiguous(),
        )
        box.ok("tp2s", rank)
        per_rank.append(box.npz("tp2s", rank)["sum_prompt_entropy_by_class"][0])
    _, pe_c, _, _ = _eager_row_stats(ref, qs, classes)
    np.testing.assert_allclose(
        np.concatenate(per_rank, axis=0),
        pe_c.sum(0).numpy(),
        rtol=1e-4,
        atol=1e-4,
    )


def _meta(layer):
    return StubMLAAttention.metadata[layer.layer_name]


#: case -> (mutation of the first MLA layer, substrings of the job's error).
_GUARD_CASES = {
    "decode-tokens": (
        lambda a: setattr(_meta(a), "num_decode_tokens", 3),
        "MLA guard prefill-only",
    ),
    "no-prefill": (
        lambda a: setattr(_meta(a), "prefill", None),
        "MLA guard prefill-only",
    ),
    "no-metadata": (
        lambda a: StubMLAAttention.metadata.pop(a.layer_name),
        "MLA guard prefill-only",
    ),
    "chunked-context": (
        lambda a: setattr(_meta(a).prefill, "chunked_context", object()),
        "MLA guard chunked-context",
    ),
    "fp8-kv-cache": (
        lambda a: setattr(a, "kv_cache_dtype", "fp8"),
        "MLA guard fp8-prefill",
    ),
    "fp8-query": (
        lambda a: setattr(_meta(a).prefill, "q_data_type", torch.float8_e4m3fn),
        "MLA guard fp8-prefill",
    ),
    "dcp-q-replicate": (
        lambda a: setattr(a, "dcp_q_replicate", True),
        "MLA guard dcp",
    ),
    "dcp-world-size": (
        lambda a: setattr(a.impl, "dcp_world_size", 2),
        "MLA guard dcp",
    ),
    "pcp": (lambda a: setattr(a, "use_pcp", True), "MLA guard pcp"),
    "sparse": (lambda a: setattr(a, "use_sparse", True), "MLA guard sparse"),
    "sliding-window": (
        lambda a: setattr(a, "sliding_window", 3),
        "MLA guard sliding-window",
    ),
    "output-dtype": (
        lambda a: setattr(a, "out_dtype", torch.float16),
        "MLA guard output-dtype",
    ),
    "scale-disagrees": (
        lambda a: setattr(a.impl, "scale", 0.5),
        "MLA guard scale",
    ),
} | {
    f"scale-{value!r}": (
        lambda a, value=value: setattr(a.impl, "scale", value),
        "MLA guard scale failed",
        detail,
    )
    for detail, values in (
        (
            "not a finite positive number",
            (float("nan"), float("inf"), 0.0, -0.37),
        ),
        ("is not a number", ("abc", None, [0.37])),
    )
    for value in values
}


@pytest.mark.parametrize("case", sorted(_GUARD_CASES))
def test_every_mla_guard_fails_the_job_loudly(box, case) -> None:
    mutate, *reasons = _GUARD_CASES[case]
    layers = [_mla(0), _mla(1)]
    mutate(layers[0])
    box.arm("g", 16, [15])
    assert _run_mla_forward(
        layers, 16, seed=6
    )  # the forward pass itself completed
    box.failed("g", *reasons)


def test_mla_keys_keep_their_dtype_when_k_pe_has_another(box) -> None:
    gen = torch.Generator().manual_seed(5)
    kv_c, k_pe = _bf16(gen, 6, 5), torch.randn(6, 1, 2, generator=gen)
    k, _ = box.plugin._mla_kv(_mla(0), kv_c, k_pe, 6)
    assert k.dtype == torch.bfloat16
    assert torch.equal(k[..., 4:], k_pe.bfloat16().expand(6, 2, 2))


#: case -> (sizes differing from 16 tokens of a 2-head, qk 4+2, v 3, lora 5
#: layer, detail or None).
_SHAPE_CASES = {
    "q": ({"q": (16, 2, 7)}, "q.shape="),
    "kv_c-too-few-rows": ({"kv_c": (15, 5)}, "kv_c_normed.shape="),
    "kv_c-wrong-width": ({"kv_c": (16, 6)}, "kv_c_normed.shape="),
    "k_pe-too-few-rows": ({"k_pe": (15, 1, 2)}, "k_pe.shape="),
    "k_pe-wrong-numel": ({"k_pe": (16, 1, 3)}, "k_pe.shape="),
    "output": ({"numel": 16 * 2 * 3 + 1}, "output.numel()="),
    "well-formed-control": ({}, None),
}


@pytest.mark.parametrize("case", sorted(_SHAPE_CASES))
def test_every_mla_shape_guard_fails_the_job_loudly(box, case) -> None:
    sizes, detail = _SHAPE_CASES[case]
    layer = _mla(0)
    layer.forced_output_numel = sizes.get("numel", 16 * 2 * 3)
    gen = torch.Generator().manual_seed(3)
    shapes = {"q": (16, 2, 6), "kv_c": (16, 5), "k_pe": (16, 1, 2)}
    q, kv_c, k_pe = (
        _bf16(gen, *sizes.get(name, shape)) for name, shape in shapes.items()
    )
    box.arm("sh", 16, [15])
    layer.forward(q, kv_c, k_pe, output_shape=(16, 6), q_dcp_replicated=None)
    if (
        detail is None
    ):  # every guard passes; only the gate fails, on the stub's zero output
        assert "MLA guard" not in box.failed("sh", "gate failed")["error"]
    else:
        box.failed("sh", "MLA guard shape failed", detail)


def test_a_model_mixing_both_layer_classes_finalizes_once_after_all_of_them(
    box,
) -> None:
    plain0, mla1, plain2 = _attn(0, 2, 2), _mla(1), _attn(2, 2, 1)
    box.arm("mix", 16, [15])
    _run_forward([plain0], 16, seed=1)
    _run_mla_forward([mla1], 16, seed=2)
    assert not box.uploads  # two of three layers seen
    _run_forward([plain2], 16, seed=3)
    box.ok("mix")
    meta = box.meta("mix")
    assert meta["layers"] == [0, 1, 2]
    assert meta["attention"] == "mixed"


# ------------------------------------------------------------------- register()
@pytest.mark.parametrize(
    "threshold, with_mla, after",
    [(512, True, 1), (1, True, 1), (512, False, 512)],
)
def test_register_lowers_the_mla_decode_threshold_only_with_mla_layers(
    monkeypatch, tmp_path, threshold, with_mla, after
) -> None:
    builder = type(
        "FlashAttnMLAMetadataBuilder",
        (),
        {"reorder_batch_threshold": threshold},
    )
    for name in (
        "vllm.v1",
        "vllm.v1.attention",
        "vllm.v1.attention.backends",
        "vllm.v1.attention.backends.mla",
        "vllm.v1.attention.backends.mla.flashattn_mla",
    ):
        module = types.ModuleType(name)
        module.FlashAttnMLAMetadataBuilder = builder
        monkeypatch.setitem(sys.modules, name, module)
    Box(monkeypatch, tmp_path, with_mla)
    assert builder.reorder_batch_threshold == after


@pytest.mark.parametrize("timeout", ["3600", None])
def test_register_logs_the_execute_model_timeout(
    monkeypatch, tmp_path, capsys, timeout
) -> None:
    if timeout is None:
        monkeypatch.delenv("VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS", timeout)
    Box(monkeypatch, tmp_path)
    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if "registered" in line
    ]
    assert (
        lines
        and f"VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS={timeout or "unset"},"
        in lines[-1]
    )


# -------------------------------------------------- no-overwrite PUT, fill mode
def _expected_status(plugin, status):
    """A status is an HTTP code or the name of one of the plugin's constants."""
    return getattr(plugin, status) if isinstance(status, str) else status


@pytest.mark.parametrize(
    "fill, script, status, attempts",
    [
        (None, [200], 200, 1),
        (
            None,
            [412, 200, 200],
            412,
            1,
        ),  # the key existed before this upload: no retry
        (None, [ConnectionError("reset"), 412], "PUT_LANDED_EARLIER", 2),
        (None, [503, 412], "PUT_LANDED_EARLIER", 2),
        (
            None,
            [403, 412],
            412,
            2,
        ),  # a 403 stored nothing: someone else's object
        ("0", [412, 200], 412, 1),
        ("", [412, 200], 412, 1),
        ("true", [412, 200], 412, 1),
        ("1", [412, 200, 200], "PUT_EXISTS", 1),
        ("1", [ConnectionError("reset"), 412], "PUT_LANDED_EARLIER", 2),
        ("1", [403, 412], 412, 2),
    ],
)
def test_put_never_overwrites_and_reads_412_by_history_and_fill_mode(
    box, monkeypatch, fill, script, status, attempts
) -> None:
    if fill is not None:
        monkeypatch.setenv(
            "SMOLBENCH_ATTN_FILL", fill
        )  # read at call time, after register
    box.script = list(script)
    got = box.plugin._put("put://x", b"blob", "application/octet-stream")
    assert got == _expected_status(box.plugin, status)
    assert box.plugin._landed(got) is (status != 412)
    assert len(box.sent) == attempts
    for _, _, headers in box.sent:
        assert headers["If-None-Match"] == "*"
        assert headers["Content-Type"] == "application/octet-stream"


@pytest.mark.parametrize(
    "fill, script, statuses, attempts, npz_existed",
    [
        (
            None,
            [ConnectionError("reset"), 412, 200],
            ["PUT_LANDED_EARLIER", 200],
            3,
            False,
        ),
        (None, [412, 200], [412], 1, False),
        (
            None,
            [403, 403, 403, 200],
            [403],
            3,
            False,
        ),  # no meta without its npz
        (None, [200, 200], [200, 200], 2, False),
        ("1", [412, 200], ["PUT_EXISTS", 200], 2, True),
        ("1", [412, 412], ["PUT_EXISTS", "PUT_EXISTS"], 2, True),
        ("1", [200, 200], [200, 200], 2, False),
        ("1", [200, 412], [200, "PUT_EXISTS"], 2, False),
    ],
)
def test_done_file_and_meta_record_how_each_object_was_stored(
    box, monkeypatch, fill, script, statuses, attempts, npz_existed
) -> None:
    if fill is not None:
        monkeypatch.setenv("SMOLBENCH_ATTN_FILL", fill)
    box.script = list(script)
    box.arm("put", 12, [11])
    _run_forward([_attn(0)], 12)
    done = box.done("put")
    stored = (
        len(statuses) == 2
    )  # the meta PUT is attempted only after the npz is stored
    assert done["ok"] is stored and done["uploaded"] is stored, done
    assert done["http_status"] == [
        _expected_status(box.plugin, s) for s in statuses
    ]
    assert len(box.sent) == attempts
    if not stored:
        assert "upload failed" in done["error"]
    metas = [
        json.loads(body) for url, body, _ in box.sent if url.endswith(".json")
    ]
    assert len(metas) == len(statuses) - 1
    for meta in metas:
        assert ("npz_put" in meta) is npz_existed
        if npz_existed:  # bytes is still the size of the npz this run built
            assert meta["npz_put"] == "existing" and meta["bytes"] == len(
                box.sent[0][1]
            )
