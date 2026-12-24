"""Offline reader for mass- and summary-mode attention captures.

Reads finished uploads from the results bucket, concatenates per-rank head slices in rank order,
and computes per-layer entropy means and pad-mass ratios. Never drives a box and never writes.
``boto3`` is not imported here; the caller's results store owns the client.

The capture plugin (``hosting/payloads/attention_capture_plugin.py.txt``, contract in
``hosting/payloads/ATTENTION_CAPTURE_CONTRACT.md``) avoids storing the ``T x T`` attention matrix (~1.8 GB
per layer-head at 40k tokens). In ``mode: "mass"``, each token carries a uint8 class label (``0``
informative prompt, ``1`` appended whitespace pad, ``2`` other prompt whitespace or chat-template
special, ``3`` completion) and the plugin stores, per layer and response query, attention mass per
key class, row entropy, sink mass, and (from version 2) ``prompt_entropy`` (entropy of attention
restricted to prompt keys and renormalized to 1; NaN when a row has no attendable prompt key).

In ``mode: "summary"``, the plugin stores sums over the ``P`` response rows instead of per-row
arrays, each ``[L, H_local]`` (``sum_mass`` is ``[L, H_local, 4]``), plus ``rows`` (``P``) and
defined-row counts ``n_prompt_entropy`` and ``n_pad_ratio``. ``load_capture`` reads either kind
and joins ranks along the head axis. ``entropy_by_layer`` and ``pad_ratio_sums`` accept both kinds
and match mass mode for the same sequence; per-row ``whitespace_ratio`` requires a mass capture.

Under tensor parallelism, rank ``r`` holds heads ``r * H_local .. (r + 1) * H_local - 1``.
Concatenating ranks in rank order reproduces the model's head numbering; any other order silently
relabels heads.

``whitespace_ratio`` divides observed class-1 mass by the uniform-dispersion baseline
``|pad| / d`` (the pad share of the causal context): ``1.0`` matches dispersion, ``< 1.0``
indicates pad avoidance, and ``> 1.0`` indicates over-attention to padding.

Example:
    job = load_capture(store, prefix, "q0", tp=8)
    ratio = whitespace_ratio(
        job["mass"].astype(np.float32), job["classes"], job["query_start"]
    )  # [L, P, H]; nanmean over P is one number per layer-head
"""

from __future__ import annotations

import io
from typing import Any, Dict, List, Mapping, Tuple

import numpy as np

from smolbench.experiments.attention import (
    ANSWER_CLASS,
    SUMMARY_ARRAYS,
    SUMMARY_BY_CLASS_ARRAY,
    SUMMARY_V4_ARRAYS,
    rank_keys,
)

__all__ = [
    "PAD_CLASS",
    "entropy_by_layer",
    "load_capture",
    "pad_ratio_sums",
    "whitespace_ratio",
]

#: Index into the class axis of ``mass`` of the whitespace PAD class -- the
#: appended ``pad_unit * n`` run of the noise arm. Fixed by the capture
#: contract's class encoding (0 info, 1 pad, 2 other whitespace, 3 completion).
PAD_CLASS: int = 1

#: Head axis of every per-rank array that is concatenated: 2 in the ``[L, P, H_local, ...]``
#: arrays of mass mode, 1 in the ``[L, H_local, ...]`` sums of summary mode. Any other array
#: of a rank is the job's own and is taken from rank 0.
_HEAD_AXES: Dict[str, int] = {
    "mass": 2,
    "entropy": 2,
    "sink": 2,
    "prompt_entropy": 2,
    **{name: 1 for name in (*SUMMARY_ARRAYS, *SUMMARY_V4_ARRAYS) if name != "rows"},
}
#: The values every rank of one job must agree on.
_SHARED_FIELDS: Tuple[str, ...] = (
    "rows", "classes", "query_start", "layers", "rows_answer", "sliding_window",
)
#: The 0-d arrays, read as ints; an error about one quotes both ranks' values.
_SCALAR_FIELDS: Tuple[str, ...] = ("rows", "query_start", "rows_answer")


def _read_rank(npz: Any, kind: str, rank: int, job_id: str) -> Dict[str, Any]:
    """Extract joined-job arrays from one rank's npz, converting scalar fields to int.

    Raises:
        ValueError: When a summary rank holds only part of the version-4 arrays.
    """
    if kind == "summary":
        version_4 = (*SUMMARY_V4_ARRAYS, "rows_answer")
        present = [name for name in version_4 if name in npz]
        if present and len(present) < len(version_4):
            raise ValueError(
                f"rank {rank} of job {job_id!r} holds only part of the version-4 summary arrays"
            )
        names = [*SUMMARY_ARRAYS, *present]
    else:
        # Version-1 captures (and old fixtures) lack ``prompt_entropy`` and ``sliding_window``.
        names = ["mass", "entropy", "sink"] + (["prompt_entropy"] if "prompt_entropy" in npz else [])
    names += ["classes", "query_start", "layers"]
    names += ["sliding_window"] if "sliding_window" in npz else []
    arrays = {name: npz[name] for name in names}
    for name in _SCALAR_FIELDS:
        if name in arrays:
            arrays[name] = int(arrays[name])
    return arrays


def load_capture(store: Any, prefix: str, job_id: str, tp: int) -> Dict[str, Any]:
    """Download one job's rank captures and join them head-wise in rank order.

    Reads ``<prefix><job_id>.r<rank>.npz`` for ``rank = 0 .. tp - 1`` (exactly ``tp`` GETs,
    nothing written) and concatenates per-rank head slices along the head axis. A rank is a
    summary rank iff its npz holds ``sum_entropy``; otherwise it is a mass rank. All ranks must
    agree on capture kind, array names, ``classes``, ``query_start``, ``layers``,
    ``sliding_window``, and (for summary) ``rows`` and ``rows_answer`` so separate sequences are
    never mixed. Array dtypes are returned as stored (float16 in mass mode); cast to float32
    before summing or averaging.

    Args:
        store: Object exposing ``bucket`` and ``_client()``, whose ``get_object(Bucket=, Key=)``
            returns ``{"Body": <readable>}``. Typed loosely because the store owns the boto3
            client.
        prefix: Key prefix including its trailing ``"/"`` (e.g.
            ``"<exp>/<model>/seed=0/attn/<info>--<run_ts>/"``).
        job_id: Job identifier and key stem (e.g. ``"q0"``).
        tp: Tensor-parallel degree (number of rank uploads). Must be at least 1.

    Returns:
        Dictionary with ``kind`` (``"mass"`` or ``"summary"``), ``classes`` (``[T]`` uint8, rank
        0's), ``query_start`` (int, rank 0's; queries span ``query_start .. query_start + P - 1``),
        ``layers`` (``[L]`` int32, rank 0's, matching axis 0), and ``sliding_window`` (``[L]``
        int32, rank 0's, 0 for global attention, or ``None`` if absent).

        For a mass capture, also includes ``mass`` (``[L, P, H_total, 4]`` float16), ``entropy``
        (``[L, P, H_total]`` float16, nats), ``sink`` (``[L, P, H_total]`` float16, zeros if no
        sinks), and ``prompt_entropy`` (``[L, P, H_total]`` float16, nats, restricted to prompt
        keys and renormalized to 1 with NaN where no prompt key is attendable; ``None`` for
        version 1).

        For a summary capture, also includes ``rows`` (int, ``P``), ``sum_mass``
        (``[L, H_total, 4]``), and ``sum_entropy``, ``sum_prompt_entropy``, ``n_prompt_entropy``,
        ``sum_sink``, ``sum_pad_ratio``, ``n_pad_ratio``, ``sum_m_hp``, ``sum_chain_hi``,
        ``sum_chain_lo`` (each ``[L, H_total]``, dtype as stored). Version 4 adds
        ``sum_prompt_entropy_by_class`` (``[L, H_total, 3]``, prompt-class contributions summing
        to ``sum_prompt_entropy``), ``sum_prompt_entropy_answer``, ``n_prompt_entropy_answer``,
        ``sum_entropy_answer``, ``sum_prompt_entropy_by_class_answer``, ``sum_mass_answer`` (same
        shapes over class-4 answer rows), and ``rows_answer`` (int, 0 when none).

    Raises:
        ValueError: When ``tp < 1``, ranks have different kinds, a summary rank holds only part
            of the version-4 arrays, or ranks disagree on array names or shared fields (the
            message names the field and rank).
        Exception: Any store error for a missing or unreadable object is propagated unchanged so
            a missing rank cannot yield a short head axis silently.

    Examples:
        >>> job = load_capture(store, "exp/m/seed=0/attn/i--ts/", "q0", 8)  # doctest: +SKIP
        >>> job["mass"].shape  # 36 layers, 1200 queries, 8 x 8 heads  # doctest: +SKIP
        (36, 1200, 64, 4)
    """
    # Guard first: ``range(0)`` would read nothing and leave no rank 0.
    if tp < 1:
        raise ValueError(f"tp must be >= 1, got {tp}")
    # One client for all ranks: the store's ``_client()`` is deliberately
    # UNCACHED (it builds a fresh boto3 client so rotated credentials apply),
    # and the ``tp`` reads here are one logical read of one job.
    client = store._client()
    ranks: List[Dict[str, Any]] = []
    kind = ""
    for rank in range(tp):
        key = rank_keys(f"{prefix}{job_id}.npz", rank)[0]
        # No try/except: a missing rank propagates the store's own error.
        body = client.get_object(Bucket=store.bucket, Key=key)["Body"].read()
        # ``np.load`` is lazy, so _read_rank pulls every wanted array out of this one body.
        npz = np.load(io.BytesIO(body))
        # A rank is a summary rank iff it holds ``sum_entropy``; mass ranks never do.
        rank_kind = "summary" if "sum_entropy" in npz else "mass"
        # Kind first: a mass rank beside a summary rank shares none of its arrays.
        if ranks and rank_kind != kind:
            raise ValueError(
                f"rank {rank} of job {job_id!r} is a {rank_kind} capture but rank 0 "
                f"is a {kind} capture: the ranks come from different captures, "
                "refusing to concatenate their heads"
            )
        kind = rank_kind
        arrays = _read_rank(npz, kind, rank, job_id)
        first = ranks[0] if ranks else arrays
        # A different array set is another capture version; then the values.
        differing = sorted(arrays.keys() ^ first.keys()) or [
            name for name in _SHARED_FIELDS
            if name in first and not np.array_equal(arrays[name], first[name])
        ]
        if differing:
            details = ", ".join(
                f"{name} ({arrays.get(name, 'absent')} != {first.get(name, 'absent')})"
                if name in _SCALAR_FIELDS else name
                for name in differing
            )
            raise ValueError(
                f"rank {rank} of job {job_id!r} disagrees about {details}: "
                "the ranks captured different jobs, refusing to concatenate their heads"
            )
        ranks.append(arrays)

    # Rank order is list order, so a plain concatenate reproduces the model's
    # own head numbering. Dtypes are preserved (no ``astype``) by design.
    joined: Dict[str, Any] = {"kind": kind}
    for name, value in ranks[0].items():
        joined[name] = (
            np.concatenate([r[name] for r in ranks], axis=_HEAD_AXES[name])
            if name in _HEAD_AXES else value
        )
    if kind == "mass":
        joined.setdefault("prompt_entropy", None)
    joined.setdefault("sliding_window", None)
    return joined


def safe_divide(total: np.ndarray, count: np.ndarray) -> np.ndarray:
    """Divide total by count into a float64 array, leaving NaN where count <= 0."""
    # where= keeps count 0 out of the divide: NaN, no RuntimeWarning.
    out = np.full(total.shape, np.nan, dtype=np.float64)
    np.divide(total, count, out=out, where=count > 0)
    return out


def entropy_by_layer(job: Mapping[str, Any]) -> Dict[str, np.ndarray]:
    """Reduce row entropies of a joined job to one NaN-aware mean per layer.

    Averages ``entropy`` and ``prompt_entropy`` over response positions and heads per layer and
    returns defined-value counts so callers can pool layers exactly
    (``sum(mean * count) / sum(count)``). Values are cast to float64 before summing and divided
    with ``np.divide(..., where=count > 0)`` into a NaN-filled array to avoid RuntimeWarnings on
    all-NaN layers.

    Args:
        job: Joined job from ``load_capture``, not mutated. Mass mode reads ``entropy``
            (``[L, P, H]``) and optional ``prompt_entropy`` (``[L, P, H]`` or ``None``; missing
            counts as ``None``). Summary mode (``kind == "summary"``) reads ``rows``,
            ``sum_entropy``, ``sum_prompt_entropy``, and ``n_prompt_entropy``, matching mass mode
            for the same sequence.

    Returns:
        Dictionary with ``prompt_entropy`` (``[L]`` float64, NaN where count is 0 or absent),
        ``prompt_entropy_count`` (``[L]`` int64, zeros if absent), ``entropy`` (``[L]`` float64),
        and ``entropy_count`` (``[L]`` int64).

        Version-4 summary jobs with ``sum_prompt_entropy_by_class`` add
        ``prompt_entropy_by_class`` (``[L, 3]`` float64, divided by ``prompt_entropy_count``;
        sums to ``prompt_entropy`` up to float32 summation order). Jobs that label answer rows
        (class 4 in ``classes`` for mass, or non-zero ``rows_answer`` in version-4 summary) add
        ``prompt_entropy_answer`` (``[L]`` float64) and ``prompt_entropy_answer_count``
        (``[L]`` int64), plus ``prompt_entropy_by_class_answer`` (``[L, 3]`` float64) for
        version-4 summary.

    Raises:
        ValueError: When ``entropy`` is not 3-d, ``prompt_entropy`` differs in shape from
            ``entropy``, or (in summary mode) ``sum_entropy`` is not 2-d.

    Examples:
        >>> e = np.asarray([[[1.0, 3.0]], [[2.0, 2.0]]], np.float16)  # [L=2, P=1, H=2]
        >>> out = entropy_by_layer({"entropy": e, "prompt_entropy": None})
        >>> out["entropy"].tolist(), out["prompt_entropy_count"].tolist()
        ([2.0, 2.0], [0, 0])
    """
    if job.get("kind") == "summary":
        return _summary_entropy_by_layer(job)
    entropy = np.asarray(job["entropy"])
    if entropy.ndim != 3:
        raise ValueError(f"entropy must be 3-d [L, P, H], got ndim {entropy.ndim}")
    prompt_entropy = job.get("prompt_entropy")
    if prompt_entropy is not None:
        prompt_entropy = np.asarray(prompt_entropy)
        if prompt_entropy.shape != entropy.shape:
            raise ValueError(
                f"prompt_entropy shape {prompt_entropy.shape} differs from "
                f"entropy shape {entropy.shape}"
            )

    def _mean_and_count(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Compute per-layer NaN-skipping mean and defined-value count of ``[L, P, H]``."""
        values = values.astype(np.float64)
        defined = ~np.isnan(values)
        count = defined.sum(axis=(1, 2)).astype(np.int64)
        total = np.where(defined, values, 0.0).sum(axis=(1, 2))
        return safe_divide(total, count), count

    n_layers = entropy.shape[0]
    if prompt_entropy is None:
        pe_mean = np.full(n_layers, np.nan, dtype=np.float64)
        pe_count = np.zeros(n_layers, dtype=np.int64)
    else:
        pe_mean, pe_count = _mean_and_count(prompt_entropy)
    e_mean, e_count = _mean_and_count(entropy)
    out = {
        "prompt_entropy": pe_mean,
        "prompt_entropy_count": pe_count,
        "entropy": e_mean,
        "entropy_count": e_count,
    }
    # Answer rows (class 4): only for a job that labels them, so other jobs keep their key set.
    classes = job.get("classes")
    query_start = job.get("query_start")
    if prompt_entropy is not None and classes is not None and query_start is not None:
        row_classes = np.asarray(classes)[int(query_start):int(query_start) + entropy.shape[1]]
        answer_rows = row_classes == ANSWER_CLASS
        if answer_rows.any():
            out["prompt_entropy_answer"], out["prompt_entropy_answer_count"] = _mean_and_count(
                prompt_entropy[:, answer_rows, :]
            )
    return out


def _summary_entropy_by_layer(job: Mapping[str, Any]) -> Dict[str, np.ndarray]:
    """Compute entropy_by_layer for a summary job by dividing stored sums by stored counts."""
    sum_entropy = np.asarray(job["sum_entropy"], dtype=np.float64)
    if sum_entropy.ndim != 2:
        raise ValueError(f"sum_entropy must be 2-d [L, H], got ndim {sum_entropy.ndim}")
    n_layers, n_heads = sum_entropy.shape
    # Whole-row entropy is defined for every (row, head), so its count is
    # exactly rows * H per layer.
    e_count = np.full(n_layers, int(job["rows"]) * n_heads, dtype=np.int64)
    e_mean = safe_divide(sum_entropy.sum(axis=1), e_count)
    pe_count = np.asarray(job["n_prompt_entropy"]).sum(axis=1).astype(np.int64)
    pe_total = np.asarray(job["sum_prompt_entropy"], dtype=np.float64).sum(axis=1)
    pe_mean = safe_divide(pe_total, pe_count)
    out = {
        "prompt_entropy": pe_mean,
        "prompt_entropy_count": pe_count,
        "entropy": e_mean,
        "entropy_count": e_count,
    }
    by_class = job.get(SUMMARY_BY_CLASS_ARRAY)
    if by_class is not None:
        # Same denominator as the prompt-entropy mean, so the three class means add up to it.
        totals = np.asarray(by_class, dtype=np.float64).sum(axis=1)  # [L, 3]
        out["prompt_entropy_by_class"] = safe_divide(totals, pe_count[:, None])
    if job.get("rows_answer"):
        # Version 4 with at least one answer row: the same means over the answer rows only.
        a_count = np.asarray(job["n_prompt_entropy_answer"]).sum(axis=1).astype(np.int64)
        a_total = np.asarray(job["sum_prompt_entropy_answer"], dtype=np.float64).sum(axis=1)
        out["prompt_entropy_answer"] = safe_divide(a_total, a_count)
        out["prompt_entropy_answer_count"] = a_count
        a_totals = np.asarray(job["sum_prompt_entropy_by_class_answer"], dtype=np.float64).sum(axis=1)
        out["prompt_entropy_by_class_answer"] = safe_divide(a_totals, a_count[:, None])
    return out


def pad_ratio_sums(job: Mapping[str, Any]) -> Tuple[np.ndarray, np.ndarray]:
    """Sum the pad ratio over response rows where it is defined, per (layer, head).

    The pad ratio is undefined (NaN) when the causal prefix holds no pad token. Returning sums and
    counts instead of means lets callers pool heads, layers, or jobs exactly.

    Args:
        job: Joined job from ``load_capture``, not mutated. Mass jobs run ``whitespace_ratio`` on
            ``mass`` cast to float32; summary jobs (``kind == "summary"``) read ``sum_pad_ratio``
            and ``n_pad_ratio``.

    Returns:
        Tuple ``(sums, counts)`` with shapes ``[L, H]`` float64 and ``[L, H]`` int64.

    Raises:
        ValueError: As ``whitespace_ratio``, for malformed mass-job arrays.
    """
    if job.get("kind") == "summary":
        return (
            np.asarray(job["sum_pad_ratio"], dtype=np.float64),
            np.asarray(job["n_pad_ratio"]).astype(np.int64),
        )
    ratio = whitespace_ratio(
        np.asarray(job["mass"]).astype(np.float32), job["classes"], int(job["query_start"])
    )
    defined = ~np.isnan(ratio)
    # float64 accumulation: the float32 ratios are summed over thousands of rows.
    sums = np.where(~defined, 0.0, ratio).sum(axis=1, dtype=np.float64)
    return sums, defined.sum(axis=1).astype(np.int64)


def whitespace_ratio(mass: np.ndarray, classes: np.ndarray, query_start: int) -> np.ndarray:
    """Divide observed whitespace-PAD mass by the uniform-dispersion baseline.

    Pure function using one cumulative sum over ``classes`` (``O(T + L * P * H)``). For query
    ``p = query_start + i``, the baseline is ``n_pad(p) / (p + 1)``, where ``n_pad(p)`` counts
    class-1 entries in ``classes[: p + 1]`` (inclusive of the query position, the causal context
    length ``d``).

    Args:
        mass: ``[L, P, H, C]`` per-class attention mass, not mutated. Cast to float32 first if
            averaging downstream.
        classes: ``[T]`` per-token class labels (array-like accepted). Must cover
            ``query_start + P`` positions.
        query_start: Absolute index of the first query in ``mass`` (first completion index).

    Returns:
        ``[L, P, H]`` array (float32, or float64 if ``mass`` is float64). ``1.0`` matches uniform
        dispersion and ``< 1.0`` indicates pad avoidance. Entries with zero baseline are ``nan``
        rather than ``inf`` so they do not poison downstream means.

    Raises:
        ValueError: When ``mass`` is not 4-d or ``classes`` is shorter than
            ``query_start + mass.shape[1]``.

    Examples:
        >>> classes = np.asarray([0, 1, 1, 0, 3, 3], np.uint8)
        >>> mass = np.zeros((1, 2, 1, 4), np.float32)
        >>> mass[0, 0, 0, 1] = 0.4      # classes[:5] holds 2 pads: baseline 2/5
        >>> float(whitespace_ratio(mass, classes, 4)[0, 0, 0])
        1.0
    """
    if mass.ndim != 4:
        raise ValueError(f"mass must be 4-d [L, P, H, C], got ndim {mass.ndim}")

    classes = np.asarray(classes)
    n_queries = mass.shape[1]
    needed = query_start + n_queries
    # Checked BEFORE the cumsum is sliced: a short ``classes`` would otherwise
    # slice down to fewer than P baselines and surface as an opaque broadcast
    # error instead of naming the two lengths that actually disagree.
    if classes.shape[0] < needed:
        raise ValueError(
            f"classes covers {classes.shape[0]} positions but the array carries queries "
            f"up to {needed - 1}, needing {needed}"
        )

    # ``cum[j]`` = pad tokens in ``classes[: j + 1]``, so the baseline's
    # numerator for query p is simply ``cum[p]`` -- one cumsum for all queries.
    cum = np.cumsum(classes == PAD_CLASS)
    n_pad = cum[query_start:needed].astype(np.float64)
    context_len = np.arange(query_start, needed, dtype=np.float64) + 1.0
    baseline = n_pad / context_len

    # Broadcast the per-query baseline over layers and heads.
    baseline = baseline.reshape(1, n_queries, 1)
    observed = mass[..., PAD_CLASS]

    # float16 in -> float32 out: the ratio is what gets averaged, and nan (the
    # undefined-baseline marker) must be representable in the result dtype.
    out_dtype = np.result_type(mass.dtype, np.float32)
    result = np.full(observed.shape, np.nan, dtype=out_dtype)
    # ``where=`` is the mechanism that keeps a zero baseline out of the divide
    # (those entries keep the pre-filled nan, so no inf is ever produced);
    # ``errstate`` is belt-and-braces so no numpy warning can print per call.
    with np.errstate(divide="ignore", invalid="ignore"):
        np.divide(observed, baseline, out=result, where=baseline > 0)
    return result
