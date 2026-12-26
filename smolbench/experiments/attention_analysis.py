"""Offline reader for mass- and summary-mode attention captures.

Reads finished uploads from the results bucket and computes per-layer entropy
means and pad-mass ratios. Never drives a box and never writes. ``boto3`` is not
imported here; the caller passes the read function.

``hosting/payloads/ATTENTION_CAPTURE_CONTRACT.md`` defines the key classes and
the stored arrays. ``load_capture`` reads either kind. ``entropy_by_layer`` and
``pad_ratio_sums`` accept both kinds and match mass mode for the same sequence;
per-row ``whitespace_ratio`` requires a mass capture.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from smolbench.experiments.attention import (
    ANSWER_CLASS,
    SUMMARY_ARRAYS,
    SUMMARY_BY_CLASS_ARRAY,
    SUMMARY_V4_ARRAYS,
    rank_keys,
)

#: Index into the class axis of ``mass`` of the whitespace PAD class -- the
#: appended ``pad_unit * n`` run of the noise arm. Fixed by the capture
#: contract's class encoding (0 info, 1 pad, 2 other whitespace, 3 completion).
PAD_CLASS: int = 1

#: The values every rank of one job must agree on; the joined job takes them
#: from rank 0. Every other array holds the rank's own heads and is
#: concatenated.
_SHARED_FIELDS: tuple[str, ...] = (
    "kind",
    "rows",
    "classes",
    "query_start",
    "layers",
    "rows_answer",
    "sliding_window",
)
#: The 0-d arrays, read as ints; an error about one quotes both ranks' values.
_SCALAR_FIELDS: tuple[str, ...] = ("rows", "query_start", "rows_answer")


def _read_rank(npz: Any, kind: str, rank: int, job_id: str) -> dict[str, Any]:
    """Extract joined-job arrays from one rank's npz.

    Converts scalar fields to int.

    Raises:
        ValueError: When a summary rank holds only part of the version-4 arrays.
    """
    if kind == "summary":
        version_4 = (*SUMMARY_V4_ARRAYS, "rows_answer")
        present = [name for name in version_4 if name in npz]
        if 0 < len(present) < len(version_4):
            raise ValueError(
                f"rank {rank} of job {job_id!r} holds only part of the "
                "version-4 summary arrays"
            )
        names = [*SUMMARY_ARRAYS, *present]
    else:
        # Version-1 captures (and old fixtures) lack ``prompt_entropy`` and
        # ``sliding_window``.
        names = ["mass", "entropy", "sink"] + (
            ["prompt_entropy"] if "prompt_entropy" in npz else []
        )
    names += ["classes", "query_start", "layers"]
    names += ["sliding_window"] if "sliding_window" in npz else []
    arrays = {"kind": kind, **{name: npz[name] for name in names}}
    for name in _SCALAR_FIELDS:
        if name in arrays:
            arrays[name] = int(arrays[name])
    return arrays


def load_capture(
    read: Callable[[str], bytes], prefix: str, job_id: str, tp: int
) -> dict[str, Any]:
    """Download one job's rank captures and join them head-wise in rank order.

    Reads ``<prefix><job_id>.r<rank>.npz`` once per ``rank = 0 .. tp - 1``
    (nothing written). Rank ``r`` holds heads
    ``r * H_local .. (r + 1) * H_local - 1``, so any order other than rank order
    would silently relabel heads.

    Args:
        read: Returns the bytes of the object at a key.
        prefix: Key prefix including its trailing ``"/"``.
        job_id: Job identifier and key stem (e.g. ``"q0"``).
        tp: Tensor-parallel degree (number of rank uploads). Must be at least 1.

    Returns:
        ``kind`` (``"mass"`` or ``"summary"``) and stored arrays by name, in the
        contract's shapes with the heads of all ranks. Dtypes are as stored
        (float16 in mass mode); cast to float32 before summing or averaging.

        Both kinds hold ``classes``, ``query_start`` (int), ``layers`` and
        ``sliding_window`` (``None`` if absent). A mass capture adds ``mass``,
        ``entropy``, ``sink`` and ``prompt_entropy`` (``None`` for version 1). A
        summary capture adds ``SUMMARY_ARRAYS`` (``rows`` as int) and, from
        version 4, ``SUMMARY_V4_ARRAYS`` and ``rows_answer`` (int).

    Raises:
        ValueError: When ``tp < 1``, ranks have different kinds, a summary
            rank holds only part of the version-4 arrays, or ranks disagree on
            array names or shared fields (the message names the field and
            rank).
        Exception: Whatever `read` raises is propagated unchanged, so
            a missing rank cannot yield a short head axis silently.

    Examples:
        >>> job = load_capture(
        ...     read, "exp/m/seed=0/attn/i--ts/", "q0", 8
        ... )  # doctest: +SKIP
        >>> job["mass"].shape  # 36 layers, 1200 queries, 8 x 8 heads
        ... # doctest: +SKIP
        (36, 1200, 64, 4)
    """
    # Guard first: ``range(0)`` would read nothing and leave no rank 0.
    if tp < 1:
        raise ValueError(f"tp must be >= 1, got {tp}")
    ranks: list[dict[str, Any]] = []
    for rank in range(tp):
        key = rank_keys(f"{prefix}{job_id}.npz", rank)[0]
        # No try/except: a missing rank propagates the error of ``read``.
        # ``np.load`` is lazy, so _read_rank pulls every wanted array out of
        # this one body.
        npz = np.load(io.BytesIO(read(key)))
        # A rank is a summary rank iff it holds ``sum_entropy``; mass ranks
        # never do.
        kind = "summary" if "sum_entropy" in npz else "mass"
        # Kind first: a mass rank beside a summary rank shares none of its
        # arrays.
        if ranks and kind != ranks[0]["kind"]:
            raise ValueError(
                f"rank {rank} of job {job_id!r} is a {kind} capture but rank 0 "
                f"is a {ranks[0]["kind"]} capture: the ranks come from "
                "different captures, refusing to concatenate their heads"
            )
        arrays = _read_rank(npz, kind, rank, job_id)
        ranks.append(arrays)
        first = ranks[0]
        # A different array set is another capture version; then the values.
        differing = sorted(arrays.keys() ^ first.keys()) or [
            name
            for name in _SHARED_FIELDS
            if name in first and not np.array_equal(arrays[name], first[name])
        ]
        if differing:
            details = ", ".join(
                (
                    f"{name} ({arrays.get(name, "absent")} "
                    f"!= {first.get(name, "absent")})"
                    if name in _SCALAR_FIELDS
                    else name
                )
                for name in differing
            )
            raise ValueError(
                f"rank {rank} of job {job_id!r} disagrees about {details}: "
                "the ranks captured different jobs, refusing to concatenate "
                "their heads"
            )

    # Rank order is list order, so a plain concatenate reproduces the model's
    # own head numbering. Dtypes are preserved (no ``astype``) by design.
    is_mass = ranks[0]["kind"] == "mass"
    head_axis = (
        2 if is_mass else 1
    )  # ``[L, P, H, ...]`` rows or ``[L, H, ...]`` sums
    joined = {
        name: (
            value
            if name in _SHARED_FIELDS
            else np.concatenate([r[name] for r in ranks], axis=head_axis)
        )
        for name, value in ranks[0].items()
    }
    if is_mass:
        joined.setdefault("prompt_entropy", None)
    joined.setdefault("sliding_window", None)
    return joined


def safe_divide(
    total: np.ndarray,
    count: np.ndarray,
    dtype: np.typing.DTypeLike = np.float64,
) -> np.ndarray:
    """Divide total by count as ``dtype``, with NaN where count is 0 or NaN.

    Raises:
        ValueError: When a count is negative.
    """
    # where= keeps count 0 out of the divide: NaN, no RuntimeWarning.
    out = np.full(total.shape, np.nan, dtype=dtype)
    np.divide(total, count, out=out, where=count > 0)
    if np.any(count < 0):
        raise ValueError(f"negative count {np.nanmin(count)}")
    return out


def nan_sums(
    values: np.ndarray, axis: int | tuple[int, ...]
) -> tuple[np.ndarray, np.ndarray]:
    """Return the sum and the number of the non-NaN values along ``axis``.

    The sum is float64 and the number is int64. The sum of a float32 array and
    that of its float64 copy can differ in the last bit, so adding or dropping a
    cast in a caller can change results.
    """
    defined = ~np.isnan(values)
    total = np.where(defined, values, 0.0).sum(axis=axis, dtype=np.float64)
    return total, defined.sum(axis=axis, dtype=np.int64)


def entropy_by_layer(job: Mapping[str, Any]) -> dict[str, np.ndarray]:
    """Reduce row entropies of a joined job to one NaN-aware mean per layer.

    Averages over response positions and heads. The defined-value counts let
    callers pool layers exactly (``sum(mean * count) / sum(count)``).

    Args:
        job: Joined job from ``load_capture``, not mutated. A mass job may lack
            ``prompt_entropy`` or hold ``None``.

    Returns:
        The means ``prompt_entropy`` and ``entropy`` (``[L]`` float64, NaN where
        the count is 0), each with its ``<name>_count`` (``[L]`` int64).

        Version-4 summary jobs add ``prompt_entropy_by_class`` (``[L, 3]``
        float64). Jobs that label answer rows add ``prompt_entropy_answer`` and
        ``prompt_entropy_answer_count``, with the shapes and dtypes of
        ``prompt_entropy`` and its count, plus
        ``prompt_entropy_by_class_answer`` (``[L, 3]`` float64) for version-4
        summary.

    Raises:
        ValueError: When ``entropy`` is not 3-d, ``prompt_entropy`` differs in
            shape from ``entropy``, or (in summary mode) ``sum_entropy`` is not
            2-d.

    Examples:
        >>> e = np.asarray(
        ...     [[[1.0, 3.0]], [[2.0, 2.0]]], np.float16
        ... )  # [L=2, P=1, H=2]
        >>> out = entropy_by_layer({"entropy": e, "prompt_entropy": None})
        >>> out["entropy"].tolist(), out["prompt_entropy_count"].tolist()
        ([2.0, 2.0], [0, 0])
    """
    sums = (
        _summary_entropy_sums(job)
        if job.get("kind") == "summary"
        else _mass_entropy_sums(job)
    )
    out: dict[str, np.ndarray] = {}
    for name, (total, count) in sums.items():
        if "_by_class" in name:
            # [L, 3], one column per key class. The count is that of the
            # statistic it splits, so the three class means add up to that
            # statistic's mean.
            out[name] = safe_divide(total, count[:, None])
        else:
            out[name], out[f"{name}_count"] = safe_divide(total, count), count
    return out


def _mass_entropy_sums(
    job: Mapping[str, Any],
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Return the per-layer (sum, count) of a mass job's entropies by name."""
    entropy = np.asarray(job["entropy"])
    if entropy.ndim != 3:
        raise ValueError(
            f"entropy must be 3-d [L, P, H], got ndim {entropy.ndim}"
        )
    n_layers, n_rows, _ = entropy.shape
    sums = {
        "prompt_entropy": (
            np.zeros(n_layers),
            np.zeros(n_layers, dtype=np.int64),
        ),
        "entropy": nan_sums(entropy.astype(np.float64), (1, 2)),
    }
    if job.get("prompt_entropy") is None:
        return sums
    prompt_entropy = np.asarray(job["prompt_entropy"])
    if prompt_entropy.shape != entropy.shape:
        raise ValueError(
            f"prompt_entropy shape {prompt_entropy.shape} differs from "
            f"entropy shape {entropy.shape}"
        )
    sums["prompt_entropy"] = nan_sums(prompt_entropy.astype(np.float64), (1, 2))
    # Answer rows (class 4): only for a job that labels them, so other jobs keep
    # their key set.
    classes, query_start = job.get("classes"), job.get("query_start")
    if classes is not None and query_start is not None:
        row_classes = np.asarray(classes)[
            int(query_start) : int(query_start) + n_rows
        ]
        answer_rows = row_classes == ANSWER_CLASS
        if answer_rows.any():
            answers = prompt_entropy[:, answer_rows, :].astype(np.float64)
            sums["prompt_entropy_answer"] = nan_sums(answers, (1, 2))
    return sums


def _summary_entropy_sums(
    job: Mapping[str, Any],
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Return a summary job's per-layer entropy (sum, count) by name."""
    shape = np.shape(job["sum_entropy"])
    if len(shape) != 2:
        raise ValueError(
            f"sum_entropy must be 2-d [L, H], got ndim {len(shape)}"
        )

    def over_heads(name: str) -> np.ndarray:
        """Return the float64 sum of a stored array over its heads."""
        return np.asarray(job[name], dtype=np.float64).sum(axis=1)

    def count_of(name: str) -> np.ndarray:
        """Return a stored count's sum over its heads, cast after the sum."""
        return np.asarray(job[name]).sum(axis=1).astype(np.int64)

    count = count_of("n_prompt_entropy")
    sums = {
        "prompt_entropy": (over_heads("sum_prompt_entropy"), count),
        # Whole-row entropy is defined for every (row, head), so its count is
        # exactly rows * H per layer.
        "entropy": (
            over_heads("sum_entropy"),
            np.full(shape[0], int(job["rows"]) * shape[1], dtype=np.int64),
        ),
    }
    if job.get(SUMMARY_BY_CLASS_ARRAY) is not None:
        sums["prompt_entropy_by_class"] = (
            over_heads(SUMMARY_BY_CLASS_ARRAY),
            count,
        )
    if job.get("rows_answer"):
        # Version 4 with an answer row: the same sums over the answer rows only.
        count = count_of("n_prompt_entropy_answer")
        sums["prompt_entropy_answer"] = (
            over_heads("sum_prompt_entropy_answer"),
            count,
        )
        by_class = over_heads("sum_prompt_entropy_by_class_answer")
        sums["prompt_entropy_by_class_answer"] = by_class, count
    return sums


def pad_ratio_sums(job: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    """Sum the pad ratio over response rows, per (layer, head).

    The sum covers the rows where the pad ratio is defined. The pad ratio is
    undefined (NaN) when the causal prefix holds no pad token. Returning sums
    and counts instead of means lets callers pool heads, layers, or jobs
    exactly.

    Args:
        job: Joined job from ``load_capture``, not mutated. Mass jobs run
            ``whitespace_ratio`` on ``mass`` cast to float32; summary jobs
            (``kind == "summary"``) read ``sum_pad_ratio`` and ``n_pad_ratio``.

    Returns:
        Tuple ``(sums, counts)`` with shapes ``[L, H]`` float64 and ``[L, H]``
        int64.

    Raises:
        ValueError: As ``whitespace_ratio``, for malformed mass-job arrays.
    """
    if job.get("kind") == "summary":
        return (
            np.asarray(job["sum_pad_ratio"], dtype=np.float64),
            np.asarray(job["n_pad_ratio"]).astype(np.int64),
        )
    ratio = whitespace_ratio(
        np.asarray(job["mass"]).astype(np.float32),
        job["classes"],
        int(job["query_start"]),
    )
    return nan_sums(ratio, axis=1)


def whitespace_ratio(
    mass: np.ndarray, classes: np.ndarray, query_start: int
) -> np.ndarray:
    """Divide observed whitespace-PAD mass by the uniform-dispersion baseline.

    For query ``p = query_start + i``, the baseline is ``n_pad(p) / (p + 1)``,
    the pad share of the causal context (inclusive of the query position). One
    cumulative sum over ``classes`` serves all queries: ``O(T + L * P * H)``.

    Args:
        mass: ``[L, P, H, C]`` per-class attention mass, not mutated. Cast to
            float32 first if averaging downstream.
        classes: ``[T]`` per-token class labels (array-like accepted). Must
            cover ``query_start + P`` positions.
        query_start: Absolute index of the first query in ``mass`` (first
            completion index).

    Returns:
        ``[L, P, H]`` array (float32, or float64 if ``mass`` is float64).
        ``1.0`` matches uniform dispersion, ``< 1.0`` indicates pad avoidance,
        and ``> 1.0`` over-attention to padding. Entries with zero baseline are
        ``nan`` rather than ``inf`` so they do not poison downstream means.

    Raises:
        ValueError: When ``mass`` is not 4-d or ``classes`` is too short.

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
    needed = query_start + mass.shape[1]
    # Checked BEFORE the cumsum is sliced: a short ``classes`` would otherwise
    # surface as an opaque broadcast error instead of naming the two lengths.
    if classes.shape[0] < needed:
        raise ValueError(
            f"classes covers {classes.shape[0]} positions but the array "
            f"carries queries up to {needed - 1}, needing {needed}"
        )

    # ``cumsum[p]`` counts the pad tokens in ``classes[: p + 1]``: one cumsum
    # for all queries.
    n_pad = np.cumsum(classes == PAD_CLASS)[query_start:needed]
    baseline = n_pad / (np.arange(query_start, needed, dtype=np.float64) + 1.0)
    baseline = baseline.reshape(1, mass.shape[1], 1)

    # float16 in -> float32 out: the ratio is what gets averaged, and nan (the
    # undefined-baseline marker) must be representable in the result dtype.
    out_dtype = np.result_type(mass.dtype, np.float32)
    with np.errstate(
        divide="ignore", invalid="ignore"
    ):  # no warning for a signalling nan in ``mass``
        return safe_divide(mass[..., PAD_CLASS], baseline, out_dtype)
