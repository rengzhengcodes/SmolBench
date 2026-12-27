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
import itertools
import json
import math
import os
import sys
import time
import types
import weakref

import numpy as np
import pytest

from smolbench.experiments import attention as client
from smolbench.hosting.payloads import ATTENTION_CAPTURE_PLUGIN_PY
from tests._paths import load_by_path
from tests.fakes import summarize_rows

torch = pytest.importorskip("torch")


def _name(i):
    return f"model.layers.{i}.self_attn.attn"


def _bf16(gen, *shape):
    return torch.randn(*shape, generator=gen).to(torch.bfloat16)


# --------------------------------------------------------- eager reference rows
def _reference_rows(layer, q, k, positions):
    """Eager softmax rows [P, H, T] and the sink column or None.

    The rows are causal, with window, soft cap and sinks.
    """
    t, heads, kv_heads = q.shape[0], layer.num_heads, layer.num_kv_heads
    grouped = q.view(t, kv_heads, heads // kv_heads, -1)[positions].float()
    keys = k.view(t, kv_heads, layer.head_size).float()
    logits = torch.einsum("pkgd,nkd->pkgn", grouped, keys)
    logits = logits.reshape(-1, heads, t) * layer.impl.scale
    if cap := layer.impl.logits_soft_cap:
        logits = cap * torch.tanh(logits / cap)
    p, j = torch.tensor(positions)[:, None], torch.arange(t)
    mask = j > p
    if layer.sliding_window:
        mask = mask | (j < p - (layer.sliding_window - 1))
    logits = logits.masked_fill(mask[:, None, :], float("-inf"))
    if layer.impl.sinks is None:
        return torch.softmax(logits, dim=-1), None
    sink = layer.impl.sinks.float().view(1, heads, 1).expand(len(p), heads, 1)
    probs = torch.softmax(torch.cat([logits, sink], dim=-1), dim=-1)
    return probs[..., :t], probs[..., t]


def _mla_reference_rows(layer, q, kv_c, k_pe, positions):
    """Causal rows [P, H, T] of scale * (q_nope.k_nope + q_pe.k_pe); no sink."""
    t, p = q.shape[0], layer.qk_nope_head_dim
    kv = (kv_c @ layer.kv_b_proj.weight.T).view(t, layer.num_heads, -1).float()
    qp, kr = q[positions].float(), k_pe.view(t, -1).float()
    nope = torch.einsum("phd,nhd->phn", qp[..., :p], kv[..., :p])
    logits = (nope + torch.einsum("phd,nd->phn", qp[..., p:], kr)) * layer.scale
    mask = torch.arange(t)[None, :] > torch.tensor(positions)[:, None]
    logits = logits.masked_fill(mask[:, None, :], float("-inf"))
    return torch.softmax(logits, dim=-1), None


# -------------------------------------------------------------------- stub vLLM
class StubAttention:
    """What the plugin reads off vLLM's Attention, with a kernel of its own.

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
        self.layer_name = name
        self.num_heads, self.num_kv_heads = heads, kv_heads
        self.head_size = self.head_size_v = head_size
        self.sliding_window, self.has_sink = window, sinks is not None
        self.kv_sharing_target_layer_name = kv_target
        self.impl = types.SimpleNamespace(
            scale=head_size**-0.5, logits_soft_cap=soft_cap, sinks=sinks
        )
        #: The kernel's own scale; a layer whose ``impl`` differs lies.
        self.ref_scale, self.last_kv = self.impl.scale, None
        StubAttention.registry[name] = self

    def kernel(self, q3, k3, v3):
        """The output ``[T, H, D]`` from q ``[T, H, D]``, per-KV-head k, v."""
        t, group = q3.shape[0], self.num_heads // self.num_kv_heads
        k, v = (x.float().repeat_interleave(group, dim=1) for x in (k3, v3))
        logits = torch.einsum("thd,nhd->htn", q3.float(), k) * self.ref_scale
        if cap := self.impl.logits_soft_cap:
            logits = cap * torch.tanh(logits / cap)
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
            target = StubAttention.registry[self.kv_sharing_target_layer_name]
            kv = target.last_kv
        else:
            shape = t, self.num_kv_heads, self.head_size
            kv = self.last_kv = key.view(shape), value.view(shape)
        out = self.kernel(query.view(t, self.num_heads, self.head_size), *kv)
        return out.reshape(t, -1).to(torch.bfloat16)


class _KVBProj:
    """vLLM's ``ColumnParallelLinear``; a head's rows are ``[k_nope | v]``."""

    def __init__(self, weight):
        self.weight = weight

    def __call__(self, x):
        return x @ self.weight.T, None


class StubMLAAttention:
    """vLLM's ``MLAAttention``: rotary size 2, latent rank 5, scale 0.37.

    Its trap: ``num_kv_heads`` and ``head_size`` are the latent cache's. The
    forward follows vLLM's prefill path (``forward_mha``): whole per-head
    keys, the shared rotated ``k_pe`` broadcast to every head.
    ``_mla_reference_rows`` never builds those keys.
    """

    metadata: dict = {}  # the forward context's attn_metadata, by layer name

    def __init__(
        self, name, heads=2, qk_nope=4, v_head_dim=3, weight=None, seed=0
    ):
        self.layer_name, self.num_heads = name, heads
        self.qk_nope_head_dim, self.qk_rope_head_dim = qk_nope, 2
        self.qk_head_dim, self.v_head_dim = qk_nope + 2, v_head_dim
        self.kv_lora_rank, self.scale = 5, 0.37
        self.num_kv_heads, self.head_size = 1, 5 + 2
        self.sliding_window, self.kv_cache_dtype = None, "auto"
        self.dcp_q_replicate = self.use_pcp = self.use_sparse = False
        self.impl = types.SimpleNamespace(scale=self.scale, dcp_world_size=1)
        if weight is None:
            gen = torch.Generator().manual_seed(1000 + seed)
            weight = torch.randn(
                heads * (qk_nope + v_head_dim), 5, generator=gen
            )
            weight = (weight * 5**-0.5).to(torch.bfloat16)
        self.kv_b_proj = _KVBProj(weight)
        self.out_dtype = torch.bfloat16
        #: The kernel's own scale and order of the value heads.
        self.ref_scale, self.ref_v_perm = self.scale, slice(None)
        #: Set for malformed inputs: a zero output of this size, no real math.
        self.forced_output_numel = None
        # One no_compile_layers registry for both classes.
        StubAttention.registry[name] = self
        prefill = types.SimpleNamespace(
            chunked_context=None, q_data_type=torch.bfloat16
        )
        self.meta = StubMLAAttention.metadata[name] = types.SimpleNamespace(
            num_decode_tokens=0, prefill=prefill
        )

    def keys_values(self, kv_c_normed, k_pe):
        """Per-head k ``[T, H, P+R]`` and v ``[T, H, V]``, as in the prefill."""
        t, h = kv_c_normed.shape[0], self.num_heads
        kv = self.kv_b_proj(kv_c_normed)[0].view(t, h, -1)
        k_nope, v = kv.split([self.qk_nope_head_dim, self.v_head_dim], dim=-1)
        return torch.cat([k_nope, k_pe.expand(t, h, -1)], dim=-1), v

    def forward(
        self, q, kv_c_normed, k_pe, output_shape=None, q_dcp_replicated=None
    ):
        del output_shape, q_dcp_replicated  # Unused: vLLM's signature.
        if self.forced_output_numel is not None:
            return torch.zeros(self.forced_output_numel, dtype=self.out_dtype)
        t = q.shape[0]
        k, v = self.keys_values(kv_c_normed, k_pe)
        logits = torch.einsum("thd,nhd->htn", q.float(), k.float())
        future = torch.ones(t, t, dtype=torch.bool).triu(1)
        logits = (logits * self.ref_scale).masked_fill(future, float("-inf"))
        probs, v = torch.softmax(logits, dim=-1), v[:, self.ref_v_perm].float()
        out = torch.einsum("htn,nhd->thd", probs, v)
        return out.reshape(t, -1).to(self.out_dtype)


#: The unwrapped forwards: ``register()`` patches the classes in place, so each
#: load resets them.
_STUB_FORWARD = StubAttention.forward
_STUB_MLA_FORWARD = StubMLAAttention.forward


def _attn(i, heads=4, kv_heads=4, d=8, **kw):
    return StubAttention(_name(i), heads, kv_heads, d, **kw)


def _mla(i, **kw):
    return StubMLAAttention(_name(i), seed=i, **kw)


def _call_mla(layer, q, kv_c, k_pe):
    """Call a layer as vLLM's MLA wrapper calls it."""
    shape = (q.shape[0], layer.num_heads * layer.v_head_dim)
    layer.forward(q, kv_c, k_pe, output_shape=shape, q_dcp_replicated=None)


def _run(layers, t, seed=0):
    """One prefill of random inputs through every layer.

    Returns each layer's eager ``rows(positions)``.
    """
    gen = torch.Generator().manual_seed(seed)
    refs, keys = [], {}
    for layer in layers:
        heads, kv_heads, d = (
            layer.num_heads,
            layer.num_kv_heads,
            layer.head_size,
        )
        if isinstance(layer, StubMLAAttention):
            q = _bf16(gen, t, heads, layer.qk_head_dim)
            latent = _bf16(gen, t, 5), _bf16(gen, t, 1, 2)
            _call_mla(layer, q, *latent)
            refs.append(
                functools.partial(_mla_reference_rows, layer, q, *latent)
            )
            continue
        q, k, v = _bf16(gen, t, heads * d), None, None
        source = layer.kv_sharing_target_layer_name
        if not source:
            source = layer.layer_name
            keys[source] = k = _bf16(gen, t, kv_heads * d)
            v = _bf16(gen, t, kv_heads * d)
        layer.forward(q, k, v)
        # A sharing layer's keys are its target's INPUT, not what the stub
        # cached.
        refs.append(functools.partial(_reference_rows, layer, q, keys[source]))
    return refs


def _install(monkeypatch, modules):
    """Put fake modules, name -> members, into ``sys.modules``."""
    for name, members in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, module)


def _install_stub_vllm(monkeypatch, with_mla):
    context = types.SimpleNamespace(
        no_compile_layers=StubAttention.registry,
        attn_metadata=StubMLAAttention.metadata,
    )
    layers = "vllm.model_executor.layers"
    packages = ("vllm", "vllm.model_executor", layers, "vllm.distributed")
    modules = dict.fromkeys([*packages, f"{layers}.attention"], {}) | {
        f"{layers}.attention.attention": {"Attention": StubAttention},
        "vllm.forward_context": {"get_forward_context": lambda: context},
        "vllm.distributed.parallel_state": {
            "get_tensor_model_parallel_rank": lambda: 0
        },
    }
    if with_mla:
        members = {"MLAAttention": StubMLAAttention}
        modules[f"{layers}.attention.mla_attention"] = members
    else:  # absent also where the real one was imported
        monkeypatch.delitem(
            sys.modules, f"{layers}.attention.mla_attention", raising=False
        )
    _install(monkeypatch, modules)


class Box:
    """A freshly loaded, registered plugin over the stub vLLM, and its PUTs."""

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
        source.write_text(ATTENTION_CAPTURE_PLUGIN_PY, encoding="utf-8")
        # load_by_path registers the module; monkeypatch takes the entry out at
        # teardown.
        monkeypatch.setitem(sys.modules, "smolbench_attn", None)
        self.plugin = load_by_path(source, "smolbench_attn")
        no_sleep = types.SimpleNamespace(sleep=lambda _s: None, time=time.time)
        monkeypatch.setattr(self.plugin, "time", no_sleep)
        #: The softmax rows and sinks the gate checks, one pair per captured
        #: layer; they are never uploaded.
        self.gate_rows, rows_for = [], self.plugin._rows_for

        def recorded(*args):
            self.gate_rows.append(rows_for(*args))
            return self.gate_rows[-1]

        monkeypatch.setattr(self.plugin, "_rows_for", recorded)
        self.plugin.register()

    def _put(self, url, data=None, headers=None, timeout=None):
        """``requests.put``: answer the next scripted status (default 200)."""
        del timeout  # Unused: the plugin passes requests.put's timeout.
        self.sent.append((url, bytes(data), dict(headers or {})))
        if self.script and isinstance(self.script[0], BaseException):
            raise self.script.pop(0)
        status = self.script.pop(0) if self.script else 200
        if status == 200:
            self.uploads[url] = bytes(data)
        return types.SimpleNamespace(status_code=status)

    def arm(self, job_id, n_tokens, positions, *, seq=1, tp=1, **fields):
        """Arm a job, in mass mode over its last token unless told otherwise.

        A field given as None is left out.
        """
        job = {
            "job_id": job_id,
            "seq": seq,
            "n_tokens": n_tokens,
            "positions": positions,
            "put_urls": [f"put://{job_id}/r{r}.npz" for r in range(tp)],
            "meta_put_urls": [f"put://{job_id}/r{r}.json" for r in range(tp)],
            "mode": "mass",
            "query_start": n_tokens - 1,
            "classes": [0] * (n_tokens - 1) + [3],
        } | fields
        job = {name: value for name, value in job.items() if value is not None}
        path = self.root / "current.json"
        path.write_text(json.dumps(job))
        # The plugin re-reads the file only when its mtime changed: two jobs
        # armed inside one tick of the file system's clock would otherwise leave
        # the second one unread.
        self.job_mtime_ns += 1_000_000
        os.utime(path, ns=(self.job_mtime_ns, self.job_mtime_ns))

    def arm_reduced(self, job_id, mode, classes, positions=None, **fields):
        """Arm a job of one token per class of the well-formed ``classes``.

        The prompt is the tokens of the classes below 3, and the gate is at the
        last token unless ``positions`` says otherwise.
        """
        t, start = len(classes), sum(c < 3 for c in classes)
        fields |= {"mode": mode, "query_start": start, "classes": classes}
        self.arm(
            job_id, t, [t - 1] if positions is None else positions, **fields
        )

    def done(self, job_id, rank=0):
        path = self.root / "done" / f"{job_id}.r{rank}.json"
        return json.loads(path.read_text())

    def ok(self, job_id, rank=0):
        done = self.done(job_id, rank)
        assert done["ok"] is True, done
        return done

    def failed(self, job_id, *reasons):
        """A failed job's done file: every reason is in it, nothing uploaded."""
        done = self.done(job_id)
        assert done["ok"] is False and not self.uploads, done
        for reason in reasons:
            assert reason in done["error"], done["error"]
        return done

    def npz(self, job_id, rank=0):
        return np.load(io.BytesIO(self.uploads[f"put://{job_id}/r{rank}.npz"]))

    def meta(self, job_id, at_rank=0, /, **want):
        """The uploaded meta, which must hold every ``want`` field."""
        meta = json.loads(self.uploads[f"put://{job_id}/r{at_rank}.json"])
        assert meta == meta | want
        return meta


@pytest.fixture(name="box")
def fixture_box(monkeypatch, tmp_path):
    return Box(monkeypatch, tmp_path)


def _rank_boxes(monkeypatch, tmp_path):
    """A freshly loaded plugin per rank, as with one process per rank."""
    for rank in range(2):
        rank_dir = tmp_path / f"r{rank}"
        rank_dir.mkdir()
        box = Box(monkeypatch, rank_dir)
        monkeypatch.setattr(box.plugin, "_rank", lambda rank=rank: rank)
        yield rank, box


# -------------------------------------------------- gate rows, arming, the gate
def _assert_rows_match(box, layers, refs, positions):
    """Rows equal the eager ones, and are exactly 0 where a key is masked."""
    assert len(box.gate_rows) == len(layers)
    keys = torch.arange(t := box.gate_rows[0][0].shape[-1])
    for layer, ref, (got, sink) in zip(layers, refs, box.gate_rows):
        ref_rows, ref_sink = ref(positions)
        assert got.shape == (len(positions), layer.num_heads, t)
        sink = torch.zeros(got.shape[:2]) if sink is None else sink
        assert torch.allclose(got, ref_rows, atol=2e-3), layer.layer_name
        # The sink column restores the mass it took from the row.
        total = got.sum(-1) + sink
        assert torch.allclose(total, torch.ones_like(total), atol=5e-3)
        if ref_sink is not None:
            assert torch.allclose(sink, ref_sink, atol=2e-3)
        for pi, p in enumerate(positions):
            masked = (keys > p) | (keys <= p - (layer.sliding_window or t))
            assert not got[pi][:, masked].any(), layer.layer_name


def test_rows_match_eager_reference_across_window_gqa_sink_softcap_kv_sharing(
    box,
) -> None:
    t, d, positions = 40, 16, [33, 39]
    layers = [
        _attn(0, 8, 4, d),
        _attn(1, 8, 4, d, window=7),
        # The gpt-oss sink.
        _attn(2, 8, 8, d, sinks=torch.randn(8)),
        _attn(3, 8, 4, d, soft_cap=5.0),
        # The Gemma-4 KV share.
        _attn(4, 8, 4, d, kv_target=_name(1), window=7),
    ]
    box.arm("q7", t, positions)
    refs = _run(layers, t)
    assert box.ok("q7")["gate_max_rel"] < 3e-2
    npz = box.npz("q7")
    _assert_rows_match(box, layers, refs, positions)
    assert list(npz["positions"]) == positions
    assert list(npz["layers"]) == [0, 1, 2, 3, 4]
    assert list(npz["has_sink"]) == [False, False, True, False, False]
    assert list(npz["sliding_window"]) == [0, 7, 0, 0, 7]
    assert list(npz["kv_shared_from"]) == [-1, -1, -1, -1, 1]
    want = {"layers": [0, 1, 2, 3, 4], "n_tokens": t, "rank": 0}
    meta = box.meta("q7", gate_tol=3e-2, **want)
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
    _run([_attn(0, 4, 2)], 10)
    box.ok("pa")
    want = {"attention": "mha", "num_kv_heads_local": 2, "head_size": 8}
    meta = box.meta("pa", capture_version=2, **want)
    assert not {"qk_head_dim", "v_head_dim", "kv_lora_rank"} & set(meta)


def test_only_the_armed_forward_is_captured_and_only_once_per_seq(box) -> None:
    layer = _attn(0)
    _run([layer], 12)  # warm-up: no current.json
    box.arm("q1", 20, [19], seq=5)
    _run([layer], 12)  # wrong length
    assert not (box.root / "done").exists() and not box.uploads
    _run([layer], 20)
    box.ok("q1")
    box.uploads.clear()
    _run([layer], 20)  # same seq again
    assert not box.uploads
    box.arm("q1", 20, [19], seq=6)
    _run([layer], 20)
    assert "put://q1/r0.npz" in box.uploads


def test_bad_positions_fail_without_touching_the_kernel_output(box) -> None:
    """The client checks them; here they end in torch's own error."""
    box.arm("oob", 10, [10])
    _run([_attn(0)], 10)
    box.failed("oob", "IndexError")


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
    out = _run([_attn(0)], 10)
    assert out and not box.uploads


@pytest.mark.parametrize("mode", [None, "rows"])
def test_a_job_without_a_known_mode_is_never_armed(box, capsys, mode) -> None:
    box.arm("x", 10, [9], mode=mode)
    _run([_attn(0)], 10)
    error = "unknown mode 'rows'" if mode else "KeyError('mode')"
    assert error in capsys.readouterr().out
    assert not box.uploads and not (box.root / "done").exists()


def test_a_class_vector_of_another_length_fails_the_job(box) -> None:
    layer = _attn(0)
    for seq, mode in enumerate(("mass", "summary"), 1):
        fields = {"mode": mode, "query_start": 5, "classes": [0] * 9}
        box.arm(f"bad{seq}", 10, [9], seq=seq, **fields)
        _run([layer], 10)
        box.failed(f"bad{seq}", "IndexError")
    box.arm_reduced("c4", "summary", [0] * 5 + [3, 3, 4, 4, 4], seq=3)
    _run([layer], 10)
    box.ok("c4")


def test_the_gate_fails_the_job_when_the_layer_lies_about_its_scale(
    box,
) -> None:
    """A NaN error fails it too, and a failed job stops no later one."""
    layers = [_attn(0, d=16), _attn(1, d=16)]
    # The plugin reads this scale; the "kernel" output uses ref_scale.
    layers[1].impl.scale = 0.01
    cases = itertools.product(("mass", "summary"), (4.0, math.nan))
    for seq, (mode, ref_scale) in enumerate(cases, 1):
        layers[1].ref_scale = ref_scale
        box.arm_reduced(f"bad{seq}", mode, [0] * 10 + [3] * 14, seq=seq)
        _run(layers, 24)
        error = box.failed(f"bad{seq}", "gate failed")["gate_max_rel"]
        assert error > 3e-2 or math.isnan(ref_scale)


# ------------------------------------------------------- mass and summary modes
_MLA_CLASSES = [0] * 8 + [1] * 8 + [2] * 2 + [3] * 12


def _scenario(kind):
    """The layers, classes and gate positions of one reduced-mode job.

    The classes are informative, a pad run, template and completion.
    """
    if kind == "mla":
        return [_mla(0), _mla(1)], _MLA_CLASSES, [29, 20]
    # A large sink share keeps H far from the prompt entropy.
    sinks = torch.full((8,), 3.0)
    # Another logit per head, of both signs: a sink of the wrong head or sign
    # changes the rows.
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
    return layers, [0] * 10 + [1] * 12 + [2] * 2 + [3] * 16, [39, 30]


def _run_chunked(box, layers, classes, chunk_rows, seed):
    """One forward of the armed job, in chunks of ``chunk_rows`` queries."""
    t = len(classes)
    box.plugin.MASS_CHUNK_ELEMENTS = layers[0].num_heads * t * chunk_rows
    return _run(layers, t, seed)


def _eager_rows(refs, classes):
    """Eager float64 statistics of every response row, ``[L, P, H, ...]``.

    They are the mass per class, entropy, sink mass, prompt entropy (NaN without
    prompt mass) and its split into the three prompt classes. Class 4 counts as
    3.
    """
    cls = torch.tensor(classes).clamp(max=3)
    query_start = int((cls < 3).sum())
    onehot = torch.nn.functional.one_hot(cls, 4).double()
    stats = []
    for ref in refs:
        rows, sink = ref(list(range(query_start, len(classes))))
        rows, prompt = rows.double(), rows[..., :query_start].double()
        sink = torch.zeros(rows.shape[:2]) if sink is None else sink
        sink, total = sink.double(), prompt.sum(-1, keepdim=True)
        # entr(x) is -x ln x, and 0 at 0.
        terms = torch.special.entr(prompt / torch.where(total > 0, total, 1.0))
        pe = torch.where(total[..., 0] > 0, terms.sum(-1), float("nan"))
        entropy = torch.special.entr(rows).sum(-1) + torch.special.entr(sink)
        split = terms @ onehot[:query_start, :3]
        stats.append((rows @ onehot, entropy, sink, pe, split))
    return [torch.stack(values).numpy() for values in zip(*stats)]


@pytest.mark.parametrize(
    "kind, chunk_rows", [("mha", 7), ("mha", 8), ("mla", 5), ("mla", 4)]
)
def test_mass_mode_reduces_every_response_row_like_the_eager_reference(
    box, kind, chunk_rows
):
    """Per-class mass, entropy, sink and prompt entropy.

    8 and 4 divide the 16 and 12 rows exactly.
    """
    layers, classes, positions = _scenario(kind)
    qs, heads = sum(c < 3 for c in classes), layers[0].num_heads
    box.arm_reduced("m1", "mass", classes, positions)
    seed = {"mha": 3, "mla": 8}[kind]
    refs = _run_chunked(box, layers, classes, chunk_rows, seed)
    box.ok("m1")
    npz = box.npz("m1")
    shape = [len(layers), len(classes) - qs, heads, 4]
    want = {"mode": "mass", "query_start": qs, "n_classes": 4}
    box.meta("m1", rows_shape=shape, capture_version=2, attention=kind, **want)
    assert "rows" not in npz.files
    assert list(npz["classes"]) == classes and int(npz["query_start"]) == qs
    names = ("mass", "entropy", "sink", "prompt_entropy")
    tolerances = ((3e-3, 1e-5), (2e-2, 1e-5), (3e-3, 1e-5), (1e-2, 2e-3))
    *eager, _ = _eager_rows(refs, classes)
    for name, ref, (atol, rtol) in zip(names, eager, tolerances):
        assert npz[name].dtype == np.float16, name
        assert npz[name].shape == tuple(shape if name == "mass" else shape[:3])
        np.testing.assert_allclose(
            npz[name].astype(float), ref, rtol, atol, err_msg=name
        )
    mass, entropy, sink, pe = (npz[name].astype(float) for name in names)
    assert not sink[eager[2] == 0].any()
    np.testing.assert_allclose(mass.sum(-1) + sink, 1, atol=5e-3)
    for li, layer in enumerate(layers):
        if kind == "mha":  # the prompt-only entropy is not the whole-row one
            assert np.nanmax(np.abs(entropy[li] - pe[li])) > 0.1
        if not (w := layer.sliding_window):
            assert (pe[li] > 0).all()
            continue
        # Window w admits keys j >= p - (w - 1): row i = p - query_start sees a
        # prompt key iff i < w - 1, and row w - 2 exactly one, a point mass.
        assert (pe[li, : w - 2] > 0).all() and (pe[li, w - 2] == 0).all()
        assert np.isnan(pe[li, w - 1 :]).all()
        assert not mass[li, w - 1 :, :, :3].any()
        # The window has slid past the pad run, which ends at key 21.
        assert not mass[li, 21 + w - qs :, :, 1].any()


def test_prompt_entropy_is_nan_once_the_window_has_slid_past_the_prompt(
    box,
) -> None:
    """The same edges for a prompt of one class, beside a global layer."""
    w = 9
    box.arm_reduced("pe2", "mass", [0] * 24 + [3] * 16)
    _run([_attn(0, d=16, window=w), _attn(1, d=16)], 40, seed=7)
    npz = box.npz("pe2")
    windowed, whole = npz["prompt_entropy"]
    assert (windowed[: w - 2] > 0).all() and (windowed[w - 2] == 0).all()
    assert np.isnan(windowed[w - 1 :]).all()
    assert np.isfinite(npz["prompt_entropy"][:, : w - 1]).all()
    assert np.isfinite(whole).all() and (whole > 0).all()
    assert not npz["mass"][0, w - 1 :, :, :3].any()


class _Float16Bytes(torch.utils._python_dispatch.TorchDispatchMode):
    """The live and the highest number of bytes of float16 tensors."""

    live = peak = 0

    def __torch_dispatch__(self, func, types_, args=(), kwargs=None):
        del types_  # Unused: torch's signature.
        out = func(*args, **(kwargs or {}))
        if isinstance(out, torch.Tensor) and out.dtype == torch.float16:
            if not any(out is arg for arg in args) and out._base is None:
                self._add(out.nbytes)
                weakref.finalize(out, self._add, -out.nbytes)
        return out

    def _add(self, nbytes):
        self.live += nbytes
        self.peak = max(self.peak, self.live)


def _reduce(box, name, t, start, chunk_rows=1, dtype=torch.long):
    """Call the plugin's ``name`` on random inputs of a 4-head layer."""
    gen, layer = torch.Generator().manual_seed(4), _attn(0)
    q, k = (torch.randn(t, 4, 8, generator=gen) for _ in "qk")
    box.plugin.MASS_CHUNK_ELEMENTS = 4 * t * chunk_rows
    classes = torch.tensor([0] * start + [3] * (t - start), dtype=dtype)
    return getattr(box.plugin, name)(layer, q, k, start, classes)


def test_mass_mode_holds_its_output_once(box) -> None:
    """The chunks go into the arrays of the job, not into a second set."""
    with _Float16Bytes() as memory:
        out = _reduce(box, "_mass_for", 40, 8)
    size = sum(x.nbytes for x in out if x is not None)
    assert memory.live == size
    assert size < memory.peak <= size * 1.1  # one of the 32 rows more


def test_the_reductions_take_no_rows_and_other_integer_classes(box) -> None:
    mass, entropy, sink, prompt = _reduce(box, "_mass_for", 6, 6)
    assert (mass.shape, sink) == ((0, 4, 4), None)
    assert entropy.shape == prompt.shape == (0, 4)
    sums = _reduce(box, "_summary_for", 6, 6)
    assert set(sums) == set(box.plugin.SUMMARY_FIELDS)
    assert not any(array.any() for array in sums.values())
    want, got = (
        _reduce(box, "_mass_for", 9, 4, dtype=dtype)[0]
        for dtype in (torch.long, torch.int32)
    )
    assert torch.equal(got, want)


_SUMMARY_COUNTS = ("n_prompt_entropy", "n_pad_ratio")
_CHAIN_SUMS = ("sum_m_hp", "sum_chain_hi", "sum_chain_lo")


def test_without_a_prompt_prompt_entropy_is_nan_in_mass_and_zero_in_summary(
    box,
) -> None:
    for seq, mode in enumerate(("mass", "summary"), 1):
        box.arm_reduced(mode, mode, [3] * 12, seq=seq)
        _run([_attn(0)], 12, seed=2)
    pe = box.npz("mass")["prompt_entropy"]
    assert pe.shape == (1, 12, 4) and np.isnan(pe).all()
    npz = box.npz("summary")
    assert int(npz["rows"]) == 12
    for name in (*_SUMMARY_COUNTS, *_CHAIN_SUMS):
        assert not npz[name].any(), name
    assert not npz["sum_prompt_entropy"].any()
    assert not npz["sum_pad_ratio"].any()
    assert np.isfinite(npz["sum_entropy"]).all()
    assert (npz["sum_entropy"] > 0).all()


def _assert_sums(npz, rows, classes, rtol, atol, chain_atol):
    """A summary's counts and sums are those of the float64 per-row ``rows``."""
    *values, by_class = rows
    query_start = sum(c < 3 for c in classes)
    want = summarize_rows(*values, classes, query_start, by_class)
    for name, ref in want.items():
        tolerance = rtol, chain_atol if name in _CHAIN_SUMS else atol
        if name.startswith(("n_", "rows")):
            tolerance = 0, 0
        np.testing.assert_allclose(npz[name], ref, *tolerance, err_msg=name)


@pytest.mark.parametrize("kind", ["mha", "mla"])
def test_summary_mode_equals_the_float64_sums_of_the_mass_mode_rows(
    box, kind
) -> None:
    layers, classes, positions = _scenario(kind)
    for seq, mode in enumerate(("mass", "summary"), 1):
        box.arm_reduced(mode, mode, classes, positions, seq=seq)
        _run_chunked(box, layers, classes, 5, {"mha": 3, "mla": 8}[kind])
        box.ok(mode)
    mass, summary = box.npz("mass"), box.npz("summary")
    rows = [mass[n] for n in ("mass", "entropy", "sink", "prompt_entropy")]
    # The mass rows are the same rows rounded to float16; the chain-rule sums
    # carry those errors scaled by several nats.
    p = rows[0].shape[1]
    _assert_sums(summary, [*rows, None], classes, 1e-3, 1e-4 * p, 5e-3 * p)
    box.meta("summary", attention=kind)
    if kind == "mla":
        assert (summary["n_prompt_entropy"] == 12).all()
        return
    # Window 9: rows i < 8 see a prompt key, the global layers all 16 rows.
    assert summary["n_prompt_entropy"][:, 0].tolist() == [8, 16, 8, 16, 16, 16]
    assert (summary["n_pad_ratio"] == 16).all()
    gap = summary["sum_entropy"] - summary["sum_prompt_entropy"]
    assert np.abs(gap).max() > 1.0


def test_summary_npz_holds_sums_not_rows_and_the_meta_names_the_mode(
    box,
) -> None:
    t, qs, classes = 20, 12, [0] * 12 + [3] * 8
    box.arm_reduced("s", "summary", classes)
    _run([_attn(0, 4, 2), _attn(1, 4, 2, window=5)], t, seed=1)
    assert box.ok("s")["gate_max_rel"] < 3e-2
    npz = box.npz("s")
    want = {"mode": "summary", "query_start": qs, "n_classes": 4}
    want["bytes"] = len(box.uploads["put://s/r0.npz"])
    box.meta("s", capture_version=4, rows_shape=[2, t - qs, 4, 4], **want)
    assert int(npz["capture_version"]) == 4
    assert not {"mass", "entropy", "prompt_entropy", "sink"} & set(npz.files)
    assert npz["rows"].shape == npz["rows_answer"].shape == ()
    assert (int(npz["rows"]), int(npz["rows_answer"])) == (t - qs, 0)
    # float64 sums and int64 counts per (layer, head), some with a class axis.
    sums = ("sum_entropy", "sum_prompt_entropy", "sum_sink", "sum_pad_ratio")
    tails = dict.fromkeys([*sums, *_CHAIN_SUMS, *_SUMMARY_COUNTS], ())
    tails |= {"sum_mass": (4,)} | client.SUMMARY_V4_ARRAYS
    for name, tail in tails.items():
        assert npz[name].shape == (2, 4) + tail, name
        dtype = np.int64 if name.startswith("n_") else np.float64
        assert npz[name].dtype == dtype, name
    assert not npz["sum_entropy_answer"].any()
    assert not npz["n_prompt_entropy_answer"].any()
    described = {"layers", "positions", "has_sink", "kv_shared_from"}
    assert described | set(client.SUMMARY_ARRAYS) <= set(npz.files)
    assert int(npz["query_start"]) == qs and list(npz["classes"]) == classes
    assert list(npz["sliding_window"]) == [0, 5]


# ---------------------------------------------- version 4: class split, class 4
def _four_kinds():
    return [
        _attn(0, 8, 4, 16),
        _attn(1, 8, 8, 16, sinks=torch.full((8,), 2.0)),
        _attn(2, 8, 4, 16, soft_cap=4.0),
        _attn(3, 8, 4, 16, window=6),
    ]


def _answer_kinds():
    sinks = torch.linspace(-1.5, 3.0, 4)
    return [_attn(0, 4, 2), _attn(1, sinks=sinks), _attn(2, 4, 2, window=12)]


#: case -> (layers, classes, rows per chunk, seed, how many rows of the last
#: layer see a prompt key).
_SPLIT_CASES = {
    f"mha-{qs}": (
        _four_kinds,
        ([0, 1, 1, 2] * 10)[:qs] + [3] * (40 - qs),
        3,
        qs,
        min(5, 40 - qs),
    )
    for qs in (1, 9, 24, 33)
} | {
    "mla": (lambda: [_mla(0), _mla(1)], _MLA_CLASSES, 4, 8, 12),
    "no-class-1": (
        lambda: [_attn(0, 4, 2), _attn(1, 4, 2, window=4)],
        [0] * 12 + [2] * 2 + [3] * 10,
        10,
        4,
        3,
    ),
    # The answer straddles chunks, and the window hides the prompt from it.
    "answer": (
        _answer_kinds,
        [0] * 9 + [1] * 7 + [2] * 2 + [3] * 11 + [4] * 7,
        5,
        21,
        11,
    ),
}


@pytest.mark.parametrize("case", _SPLIT_CASES)
def test_summary_sums_equal_a_direct_eager_computation(box, case):
    """All-rows and answer-row sums, with the class split.

    Over global, GQA, sink, soft cap, window and MLA layers.
    """
    build, classes, chunk_rows, seed, seen = _SPLIT_CASES[case]
    layers, answer, t = build(), classes.count(4), len(classes)
    box.arm_reduced("s", "summary", classes, [t - 1, t - 11])
    refs = _run_chunked(box, layers, classes, chunk_rows, seed)
    box.ok("s")
    box.meta("s", attention="mla" if case == "mla" else "mha")
    npz = box.npz("s")
    atol = 1e-4 if case == "mla" else 1e-5
    _assert_sums(npz, _eager_rows(refs, classes), classes, 1e-4, atol, atol)
    assert int(npz["rows_answer"]) == answer
    for tail in ("", "_answer"):
        total = npz[f"sum_prompt_entropy{tail}"]
        n = npz[f"n_prompt_entropy{tail}"]
        split = npz[f"sum_prompt_entropy_by_class{tail}"]
        # The split sums to the total up to float32 summation order.
        gap = np.abs(split.sum(-1) - total)
        assert (gap <= 1e-6 * np.abs(total) + 1e-7 * n).all()
        assert (split >= 0).all() and not split[n == 0].any()
    assert (npz["n_prompt_entropy"][-1] == seen).all()
    n = npz["n_prompt_entropy_answer"]
    assert (n[:-1] == answer).all() and (n[-1] == 0).all()
    for name in client.SUMMARY_ANSWER_ARRAYS:
        assert (npz[name] <= npz[name.removesuffix("_answer")]).all(), name
    if case == "no-class-1":
        split = npz["sum_prompt_entropy_by_class"]
        assert not split[..., 1].any() and (split[..., 0] > 0).all()


@pytest.mark.parametrize("mode, version", [("mass", 2), ("summary", 4)])
def test_class_4_labels_leave_every_existing_array_identical(
    box, mode, version
) -> None:
    """Only ``classes`` and the ``*_answer`` arrays may differ."""
    layers = [_attn(0, 4, 2, window=7), _attn(1, sinks=torch.full((4,), 1.0))]
    plain = [0] * 8 + [1] * 6 + [2] * 2 + [3] * 14
    labelled = plain[:25] + [4] * 5
    for seq, (job_id, classes) in enumerate((("3", plain), ("4", labelled)), 1):
        box.arm_reduced(job_id, mode, classes, seq=seq)
        _run_chunked(box, layers, classes, 4, 12)
        box.ok(job_id)
        box.meta(job_id, n_classes=4, capture_version=version)
    x, y = box.npz("3"), box.npz("4")
    assert set(x.files) == set(y.files) and list(y["classes"]) == labelled
    answers = {n for n in x.files if "answer" in n}
    for name in set(x.files) - answers - {"classes"}:
        np.testing.assert_array_equal(x[name], y[name], err_msg=name)
    if mode == "mass":
        assert y["mass"].shape[-1] == 4
        assert not answers | {n for n in y.files if "by_class" in n}
    else:
        assert answers == {"rows_answer", *client.SUMMARY_ANSWER_ARRAYS}
        assert not any(x[name].any() for name in answers)


# ---------------------------------------------------------- MLA (DeepSeek-V3.1)
# (3, 3): a k/v swap keeps the shapes.
@pytest.mark.parametrize("qk_nope, v_head_dim", [(4, 3), (3, 3)])
def test_mla_rows_equal_the_reference_softmax(box, qk_nope, v_head_dim) -> None:
    t, positions = 24, [5, 17, 23]
    layers = [_mla(i, qk_nope=qk_nope, v_head_dim=v_head_dim) for i in range(3)]
    box.arm("mla1", t, positions)
    refs = _run(layers, t, seed=11)
    assert box.ok("mla1")["gate_max_rel"] < 3e-2
    npz = box.npz("mla1")
    _assert_rows_match(box, layers, refs, positions)
    assert list(npz["positions"]) == positions
    assert list(npz["layers"]) == [0, 1, 2]
    assert list(npz["kv_shared_from"]) == [-1, -1, -1]
    assert list(npz["sliding_window"]) == [0, 0, 0]
    assert not npz["has_sink"].any()
    # Per-head shapes, not the latent cache's traps (1 kv head, head size
    # L + R).
    want = {"num_heads_local": 2, "num_kv_heads_local": 2}
    want |= {"head_size": qk_nope + 2, "qk_head_dim": qk_nope + 2}
    want |= {"v_head_dim": 3, "kv_lora_rank": 5}
    meta = box.meta("mla1", attention="mla", capture_version=2, **want)
    assert isinstance(meta["head_order"], str) and meta["head_order"]


@pytest.mark.parametrize(
    "attr, value, positions",
    [("ref_scale", 4.0, [19]), ("ref_v_perm", [1, 0], [19, 12])],
)
def test_mla_gate_fails_a_kernel_with_another_scale_or_permuted_value_heads(
    box, attr, value, positions
):
    layer = _mla(0)
    setattr(layer, attr, value)
    box.arm("g", 20, positions)
    _run([layer], 20, seed=4)
    assert box.failed("g", "gate failed")["gate_max_rel"] > 3e-2


@pytest.mark.parametrize("kind", ["mla", "mha"])
def test_two_ranks_concatenate_to_the_full_model(monkeypatch, tmp_path, kind):
    """Local head j of rank r is global head 2r + j."""
    gen = torch.Generator().manual_seed(21)
    classes = [0] * 6 + [1] * 7 + [2] * 2 + [3] * 11
    positions, per_rank = [9, 17, 25], []
    if kind == "mla":
        # The ColumnParallel weight, one shard per rank.
        weight = (torch.randn(4 * 7, 5, generator=gen) * 5**-0.5).bfloat16()
        full = _mla(0, heads=4, weight=weight)
        q, *latent = (_bf16(gen, 26, *s) for s in ((4, 6), (5,), (1, 2)))
        ref = functools.partial(_mla_reference_rows, full, q, *latent)
    else:
        q, k, _ = qkv = [_bf16(gen, 26, 4 * 8) for _ in range(3)]
        ref = functools.partial(_reference_rows, _attn(0), q, k)
    for rank, box in _rank_boxes(monkeypatch, tmp_path):
        for seq, mode in enumerate(("mass", "summary"), 1):
            box.arm_reduced(mode, mode, classes, positions, seq=seq, tp=2)
            if kind == "mla":
                layer = _mla(0, weight=weight.chunk(2)[rank])
                _call_mla(layer, q.chunk(2, dim=1)[rank].contiguous(), *latent)
            else:
                halves = [x.chunk(2, dim=1)[rank].contiguous() for x in qkv]
                _attn(0, 2, 2).forward(*halves)
            assert box.ok(mode, rank)["rank"] == rank
            box.meta(mode, rank, rank=rank, tp=2, num_heads_local=2)
        rows, _ = box.gate_rows[0]
        split = box.npz("summary", rank)["sum_prompt_entropy_by_class"][0]
        per_rank.append((rows, split))
    rows, split = zip(*per_rank)
    got = torch.cat(rows, dim=1)
    assert torch.allclose(got, ref(positions)[0], atol=2e-3)
    *_, want = _eager_rows([ref], classes)
    np.testing.assert_allclose(
        np.concatenate(split), want[0].sum(0), rtol=1e-4, atol=1e-4
    )


#: case -> (attribute of the first MLA layer, bad value, failed guard). ``meta``
#: is the layer's forward metadata.
_GUARD_CASES = {
    "decode-tokens": ("meta.num_decode_tokens", 3, "prefill-only"),
    "no-prefill": ("meta.prefill", None, "prefill-only"),
    "no-metadata": (None, None, "prefill-only"),
    "chunked-context": (
        "meta.prefill.chunked_context",
        object(),
        "chunked-context",
    ),
    "fp8-kv-cache": ("kv_cache_dtype", "fp8", "fp8-prefill"),
    "fp8-query": (
        "meta.prefill.q_data_type",
        torch.float8_e4m3fn,
        "fp8-prefill",
    ),
    "dcp-q-replicate": ("dcp_q_replicate", True, "dcp"),
    "dcp-world-size": ("impl.dcp_world_size", 2, "dcp"),
    "pcp": ("use_pcp", True, "pcp"),
    "sparse": ("use_sparse", True, "sparse"),
    "sliding-window": ("sliding_window", 3, "sliding-window"),
    "output-dtype": ("out_dtype", torch.float16, "output-dtype"),
    # The gate would pass 0.38 for 0.37.
    "scale-disagrees": ("impl.scale", 0.38, "scale"),
}


@pytest.mark.parametrize("case", _GUARD_CASES)
def test_every_mla_guard_fails_the_job_loudly(box, case) -> None:
    path, value, guard = _GUARD_CASES[case]
    layers = [_mla(0), _mla(1)]
    if path is None:
        del StubMLAAttention.metadata[layers[0].layer_name]
    else:
        *parents, name = path.split(".")
        setattr(functools.reduce(getattr, parents, layers[0]), name, value)
    box.arm("g", 16, [15])
    # The forward pass itself completed.
    assert _run(layers, 16, seed=6)
    box.failed("g", f"MLA guard {guard}")


@pytest.mark.parametrize(
    "scale, error",
    [
        (0.5, "MLA guard scale"),
        ("abc", "ValueError"),
        (None, "TypeError"),
        ([0.37], "TypeError"),
    ],
)
def test_a_wrong_mla_scale_fails_the_job(box, scale, error) -> None:
    layers = [_mla(0), _mla(1)]
    layers[0].impl.scale = scale
    box.arm("g", 16, [15])
    _run(layers, 16, seed=6)
    box.failed("g", error)


@pytest.mark.parametrize("scale", [0.0, -0.37, math.nan, math.inf])
@pytest.mark.parametrize("agree", [True, False], ids=["same", "unset"])
def test_a_scale_that_no_attention_can_have_fails_the_job(
    box, scale, agree
) -> None:
    """The gate passes 0 and -0.37 here, because the kernel used them too."""
    layer = _mla(0)
    layer.impl.scale = layer.ref_scale = scale
    layer.scale = scale if agree else None
    box.arm("g", 16, [15])
    _run([layer], 16, seed=6)
    box.failed("g", "MLA guard scale", "not a finite positive number")


def test_mla_keys_keep_their_dtype_when_k_pe_has_another(box) -> None:
    gen = torch.Generator().manual_seed(5)
    kv_c, k_pe = _bf16(gen, 6, 5), torch.randn(6, 1, 2, generator=gen)
    k, _ = box.plugin._mla_kv(_mla(0), kv_c, k_pe, 6)
    assert k.dtype == torch.bfloat16
    assert torch.equal(k[..., 4:], k_pe.bfloat16().expand(6, 2, 2))


#: case -> sizes differing from 16 tokens of a 2-head, qk 4+2, v 3, lora 5
#: layer.
_SHAPE_CASES = {
    "q": {"q": (16, 2, 7)},
    "kv_c-too-few-rows": {"kv_c": (15, 5)},
    "kv_c-wrong-width": {"kv_c": (16, 6)},
    "k_pe-too-few-rows": {"k_pe": (15, 1, 2)},
    "k_pe-wrong-numel": {"k_pe": (16, 1, 3)},
    "output": {"numel": 16 * 2 * 3 + 1},
    "well-formed-control": {},
}


@pytest.mark.parametrize("case", _SHAPE_CASES)
def test_a_wrong_mla_shape_fails_the_job_with_torchs_error(box, case) -> None:
    sizes = _SHAPE_CASES[case]
    shapes = {"q": (16, 2, 6), "kv_c": (16, 5), "k_pe": (16, 1, 2)}
    shapes |= {"numel": 16 * 2 * 3} | sizes
    layer = _mla(0)
    layer.forced_output_numel = shapes.pop("numel")
    gen = torch.Generator().manual_seed(3)
    box.arm("sh", 16, [15])
    _call_mla(layer, *(_bf16(gen, *shape) for shape in shapes.values()))
    if sizes:
        box.failed("sh", "RuntimeError")
    else:
        # Every guard passes; only the gate fails, on the stub's zero output.
        assert "MLA guard" not in box.failed("sh", "gate failed")["error"]


def test_a_model_mixing_both_layer_classes_finalizes_once_after_all_of_them(
    box,
) -> None:
    plain0, mla1, plain2 = _attn(0, 2, 2), _mla(1), _attn(2, 2, 1)
    box.arm("mix", 16, [15])
    _run([plain0], 16, seed=1)
    _run([mla1], 16, seed=2)
    assert not box.uploads  # two of three layers seen
    _run([plain2], 16, seed=3)
    box.ok("mix")
    box.meta("mix", layers=[0, 1, 2], attention="mixed")


# ------------------------------------------------------------------- register()
@pytest.mark.parametrize(
    "threshold, with_mla, after",
    [(512, True, 1), (1, True, 1), (512, False, 512)],
)
def test_register_lowers_the_mla_decode_threshold_only_with_mla_layers(
    monkeypatch, tmp_path, threshold, with_mla, after
) -> None:
    builder = type("Builder", (), {"reorder_batch_threshold": threshold})
    backends = "vllm.v1.attention.backends"
    packages = ("vllm.v1", "vllm.v1.attention", backends, f"{backends}.mla")
    modules = dict.fromkeys(packages, {})
    members = {"FlashAttnMLAMetadataBuilder": builder}
    modules[f"{backends}.mla.flashattn_mla"] = members
    _install(monkeypatch, modules)
    Box(monkeypatch, tmp_path, with_mla)
    assert builder.reorder_batch_threshold == after


@pytest.mark.parametrize("timeout", ["3600", None])
def test_register_logs_the_execute_model_timeout(
    monkeypatch, tmp_path, capsys, timeout
) -> None:
    name = "VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS"
    monkeypatch.delenv(name, raising=False)
    if timeout:
        monkeypatch.setenv(name, timeout)
    Box(monkeypatch, tmp_path)
    log = capsys.readouterr().out.splitlines()
    *_, line = (line for line in log if "registered" in line)
    assert f"{name}={timeout or "unset"}," in line


# -------------------------------------------------- no-overwrite PUT, fill mode
_RESET = ConnectionError("reset")
#: The names of two status constants of the plugin.
_LANDED, _EXISTS = "PUT_LANDED_EARLIER", "PUT_EXISTS"


def _status(box, status):
    """An HTTP code, or the value of the plugin's constant of that name."""
    return getattr(box.plugin, status) if isinstance(status, str) else status


def _script_puts(box, monkeypatch, fill, script):
    """Script the answers to the PUTs, and set the fill variable if given."""
    if fill is not None:
        # Read at call time, after register.
        monkeypatch.setenv("SMOLBENCH_ATTN_FILL", fill)
    box.script = list(script)


@pytest.mark.parametrize(
    "fill, script, status, attempts",
    [
        (None, [200], 200, 1),
        # The key existed before this upload: no retry.
        (None, [412, 200, 200], 412, 1),
        (None, [_RESET, 412], _LANDED, 2),
        (None, [503, 412], _LANDED, 2),
        # A 403 stored nothing: someone else's object.
        (None, [403, 412], 412, 2),
        ("0", [412, 200], 412, 1),
        ("", [412, 200], 412, 1),
        ("true", [412, 200], 412, 1),
        ("1", [412, 200, 200], _EXISTS, 1),
        ("1", [_RESET, 412], _LANDED, 2),
        ("1", [403, 412], 412, 2),
    ],
)
def test_put_never_overwrites_and_reads_412_by_history_and_fill_mode(
    box, monkeypatch, fill, script, status, attempts
) -> None:
    _script_puts(box, monkeypatch, fill, script)
    got = box.plugin._put("put://x", b"blob", "application/octet-stream")
    assert got == _status(box, status)
    assert box.plugin._landed(got) is (status != 412)
    assert len(box.sent) == attempts
    for _, _, headers in box.sent:
        assert headers["If-None-Match"] == "*"
        assert headers["Content-Type"] == "application/octet-stream"


@pytest.mark.parametrize(
    "fill, script, statuses, attempts",
    [
        (None, [_RESET, 412, 200], [_LANDED, 200], 3),
        (None, [412, 200], [412], 1),
        # No meta without its npz.
        (None, [403, 403, 403, 200], [403], 3),
        (None, [200, 200], [200, 200], 2),
        ("1", [412, 200], [_EXISTS, 200], 2),
        ("1", [412, 412], [_EXISTS, _EXISTS], 2),
        ("1", [200, 200], [200, 200], 2),
        ("1", [200, 412], [200, _EXISTS], 2),
    ],
)
def test_done_file_and_meta_record_how_each_object_was_stored(
    box, monkeypatch, fill, script, statuses, attempts
) -> None:
    _script_puts(box, monkeypatch, fill, script)
    box.arm("put", 12, [11])
    _run([_attn(0)], 12)
    done = box.done("put")
    # The meta PUT is attempted only after the npz is stored.
    stored = len(statuses) == 2
    assert done["ok"] is stored and done["uploaded"] is stored, done
    assert done["http_status"] == [_status(box, s) for s in statuses]
    assert len(box.sent) == attempts
    assert stored or "upload failed" in done["error"]
    metas = [json.loads(body) for url, body, _ in box.sent if "json" in url]
    assert len(metas) == len(statuses) - 1
    for meta in metas:
        # Bytes is the size of the npz this run built, stored or not.
        assert meta["bytes"] == len(box.sent[0][1])
        assert ("npz_put" in meta) is (statuses[0] == _EXISTS)
        assert meta.get("npz_put", "existing") == "existing"
