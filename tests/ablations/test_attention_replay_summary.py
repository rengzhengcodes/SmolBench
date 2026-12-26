"""Audit and replay of summary-mode captures, offline."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from smolbench.experiments import attention
from tests.fakes import (
    GEMMA,
    CaptureBox,
    FakeAws,
    attention_replay,
    audit,
    audit_existing,
    build_jobs,
    capture_job,
    edit_npz,
    read_mirrored,
    replay,
    set_meta,
    store_capture,
    store_edited,
    stubs,
    synthetic_capture,
    write_run,
)

ar = attention_replay()
RESPONSE = 11  # response rows of a default synthetic capture
CELL_00 = (
    np.arange(8).reshape(4, 2) == 0
)  # layer 0, head 0 of a rank's [4 layers, 2 heads] array
MARKS = ["ab", "abcd ef"]


def _stored(seed, mode="summary", **kw):
    """A capture, its job and the bucket holding both ranks."""
    cap = synthetic_capture(seed, **kw)
    job, s3 = capture_job(cap, mode=mode), FakeAws()
    store_capture(s3, job, cap)
    return cap, job, s3


def _reason(s3, job, layers=4):
    """The audit's verdict on one capture: None when it passes."""
    return audit(s3, [job], layers=layers)["q0"]


def _corrupt_rank0(s3, job, cap, **changes):
    store_edited(s3, job, cap, edited=[0], **changes)


@pytest.mark.parametrize(
    "array, change, word",
    [
        ("rows", lambda a: a + 1, "rows"),
        ("sum_chain_lo", None, "sum_chain_lo"),
        (
            "sum_entropy",
            lambda a: np.concatenate([a, a[:, :1]], axis=1),
            "sum_entropy",
        ),
        (
            "sum_sink",
            lambda a: np.where(
                np.arange(a.size).reshape(a.shape) == 0, np.nan, a
            ),
            "finite",
        ),
        (
            "n_prompt_entropy",
            lambda a: a + np.eye(4, 2, k=-1, dtype=np.int64),
            "n_prompt_entropy",
        ),
        (
            "n_prompt_entropy",
            lambda a: a - np.eye(4, 2, dtype=np.int64),
            "n_prompt_entropy",
        ),
        (
            "n_pad_ratio",
            lambda a: a - np.eye(4, 2, dtype=np.int64),
            "n_pad_ratio",
        ),
        ("sum_mass", lambda a: a * 0.5, "sum_mass"),
        # Class-0 sums of -0.5, the difference moved to class 3: totals still
        # right, one sum negative.
        (
            "sum_mass",
            lambda a: a + (a[..., :1] + 0.5) * np.array([-1, 0, 0, 1]),
            "sum_mass",
        ),
        ("sum_entropy", lambda a: a + 11 * (math.log(27) + 1.0), "entropy"),
        (
            "sum_prompt_entropy",
            lambda a: a * 0 + (math.log(14) + 1.0) * 11,
            "prompt_entropy",
        ),
        ("sum_m_hp", lambda a: a + 50.0, "sum_m_hp"),
        ("sum_m_hp", lambda a: a - 50.0, "sum_m_hp"),
    ],
)
def test_the_summary_audit_rejects_a_corrupt_capture(
    array, change, word
) -> None:
    cap, job, s3 = _stored(16, boost=1.0)
    _corrupt_rank0(s3, job, cap, **{array: change})
    reason = _reason(s3, job)
    assert reason is not None and reason.startswith("rank 0: "), reason
    assert word in reason, reason


def test_the_summary_audit_rejects_a_prompt_entropy_sum_where_none_is_defined():
    """With window 1 every count and prompt sum must be 0.

    This is so because no row sees a prompt key.
    """
    cap, job, s3 = _stored(17, layers=((0, False), (1, False)))
    assert (cap["summary"]["n_prompt_entropy"][1] == 0).all()
    assert _reason(s3, job, layers=2) is None
    _corrupt_rank0(
        s3,
        job,
        cap,
        sum_prompt_entropy=lambda a: a + np.array([[0.0, 0.0], [0.5, 0.0]]),
    )
    reason = _reason(s3, job, layers=2)
    assert reason is not None and "prompt_entropy" in reason, reason


def test_the_summary_audit_rejects_identical_ranks() -> None:
    cap, job, s3 = _stored(18)
    rank0 = s3.objects[attention.rank_keys(job.key, 0)[0]]
    store_capture(s3, job, cap, corrupt=lambda rank, blob: rank0)
    reason = _reason(s3, job)
    assert reason is not None and "duplicates" in reason, reason


@pytest.mark.parametrize("seed, boost", [(11, 0.0), (12, 2.0), (13, -1.0)])
def test_a_capture_is_certified_only_by_the_audit_of_its_own_mode_and_version(
    seed, boost
) -> None:
    assert (
        attention.CAPTURE_VERSIONS["mass"],
        attention.CAPTURE_VERSIONS["summary"],
        ar.ACCEPTED_VERSIONS["summary"],
        ar.ACCEPTED_VERSIONS["mass"],
    ) == (2, 4, (3, 4), (1, 2))
    for mode, other, version in (
        ("summary", "mass", 4),
        ("mass", "summary", 2),
    ):
        _, job, s3 = _stored(seed, mode, boost=boost)
        assert _reason(s3, job) is None
        assert audit(
            s3, [job], layers=4, mode=mode, capture_version=version
        ) == {"q0": None}
        assert (
            f"meta mode '{mode}' is not '{other}'"
            in audit(s3, [job], layers=4, mode=other)["q0"]
        )
        for wrong in (
            (1, 2) if mode == "summary" else (3, 4)
        ):  # a version the mode never writes
            set_meta(s3, job, 0, capture_version=wrong)
            assert "capture_version" in _reason(s3, job)


def _verdicts(cap, job, name, edits) -> list[bool]:
    """Whether the audit passes with rank 0's ``name`` replaced by each edit."""
    passed = []
    for change in edits:
        s3 = FakeAws()
        _corrupt_rank0(s3, job, cap, **{name: change})
        passed.append(_reason(s3, job) is None)
    return passed


def test_the_summary_tolerances_are_the_mass_audits_per_row_ones_summed() -> (
    None
):
    """Each bound is probed just inside and just outside it."""
    row_sum, chain_abs, rel, ceil = tolerances = (2e-2, 0.05, 2e-3, 1e-2)
    assert tolerances == (
        ar._ROW_SUM_TOL,
        ar._PE_CHAIN_ABS_TOL,
        ar._PE_CHAIN_REL_TOL,
        ar._ENTROPY_CEIL_TOL,
    )
    cap, job, _ = _stored(20)
    s, p = cap["summary"], RESPONSE
    # sum_mass + sum_sink may deviate from P by _ROW_SUM_TOL per row.
    assert _verdicts(
        cap,
        job,
        "sum_mass",
        [
            lambda a, f=f: a + np.array([0, 0, 0, f * row_sum * p])
            for f in (0.5, 1.5)
        ],
    ) == [True, False]
    # The chain rule: n * (abs + rel) + rel * sum_entropy, over the n rows
    # that define it.
    n = int(s["n_prompt_entropy"][0, 0])
    tol = n * (chain_abs + rel) + rel * float(s["sum_entropy"][0, 0])
    for bound, sign in (
        (s["sum_chain_hi"][0, 0], 1),
        (s["sum_chain_lo"][0, 0], -1),
    ):
        assert _verdicts(
            cap,
            job,
            "sum_m_hp",
            [
                lambda a, v=bound + sign * f * tol: np.where(CELL_00, v, a)
                for f in (0.5, 1.5)
            ],
        ) == [True, False]
    # sum_entropy / P <= mean_i ln(query_start + i + 1 + sink) +
    # _ENTROPY_CEIL_TOL; layer 0 has no sink.
    ceiling = np.mean(np.log(cap["query_start"] + np.arange(p) + 1)) + ceil
    assert _verdicts(
        cap,
        job,
        "sum_entropy",
        [
            lambda a, v=(ceiling + excess) * p: np.where(CELL_00, v, a)
            for excess in (-1e-3, 5e-3)
        ],
    ) == [True, False]


def test_plan_estimates_each_modes_storage_and_audit_existing_reads_the_mode(
    tmp_path,
) -> None:
    write_run(tmp_path, "intens", MARKS)
    kw = stubs() | {
        "config_for": lambda _model: {
            "num_hidden_layers": 60,
            "num_attention_heads": 32,
        }
    }
    plans = {
        mode: ar.plan_replay(tmp_path, [GEMMA], mode=mode, **kw)[GEMMA]
        for mode in ("mass", "summary", None)
    }
    planned, _ = build_jobs(tmp_path, mode="summary")
    jobs, tp = [p.job for p in planned], plans["mass"].tp_estimate
    assert plans["summary"].est_capture_bytes == sum(
        60 * 32 * 26 * 8 + tp * j.n_tokens for j in jobs
    )
    assert plans["mass"].est_capture_bytes == sum(
        60 * (j.n_tokens - j.query_start) * 32 * 7 * 2 + tp * j.n_tokens
        for j in jobs
    )
    assert (
        plans[None] == plans["mass"]
        and "summary mode" in plans["summary"].est_basis
    )
    s3 = FakeAws()
    for job in jobs:
        store_capture(s3, job)
    report = audit_existing(tmp_path, s3)
    assert (
        report.verified == [job.job_id for job in jobs]
        and not report.audit_failures
    )
    manifest = json.loads(s3.objects[report.manifests[0]])
    assert manifest["mode"] == "summary" and manifest["post_hoc_audit"] is True


def _assert_same_statistics(a: dict, b: dict, rtol: float) -> None:
    for stat in ("prompt_entropy", "entropy"):
        for name in (
            f"{stat}_mean",
            f"{stat}_global_mean",
            f"{stat}_window_mean",
            f"{stat}_sd",
            f"{stat}_layer",
            f"{stat}_per_job",
            f"{stat}_jobs",
        ):
            np.testing.assert_allclose(
                a[name], b[name], rtol=rtol, err_msg=name
            )
    for name in (
        "ratio_mean",
        "ratio_layer_head",
        "mass_mean",
        "mass_global_mean",
        "pad_tokens_mean",
        "jobs",
    ):
        np.testing.assert_allclose(
            a[name], b[name], rtol=max(rtol, 1e-6), err_msg=name
        )


def test_read_captures_gives_same_statistics_for_mass_summary_and_mixed_arms(
    tmp_path,
) -> None:
    longer = (0,) * 4 + (1,) * 6 + (0,) * 4 + (3,) * 17
    caps = [
        synthetic_capture(300),
        synthetic_capture(301, boost=1.0, classes=longer),
    ]
    # The same float16 rows summed on the box or here: the same numbers.
    out = {
        name: read_mirrored(
            tmp_path / name,
            [(c, kind, 4) for c, kind in zip(caps, name.split("-"))],
            summary="summary_f16",
        )
        for name in ("mass-mass", "summary-summary", "mass-summary")
    }
    for name, summaries in (
        ("summary-summary", 2),
        ("mass-summary", 1),
        ("mass-mass", 0),
    ):
        _assert_same_statistics(out[name], out["mass-mass"], rtol=1e-9)
        assert (
            out[name]["summary_jobs"] == summaries
            and out[name]["prompt_entropy_v1_jobs"] == 0
        )
    # The plugin sums the unrounded rows: the same within float16 precision.
    plugin = read_mirrored(
        tmp_path / "plugin", [(cap, "summary", 4) for cap in caps]
    )
    for stat in ("prompt_entropy", "entropy"):
        assert plugin[f"{stat}_mean"] == pytest.approx(
            out["mass-mass"][f"{stat}_mean"], rel=1e-3
        )


def test_read_captures_weights_every_summary_job_equally(tmp_path) -> None:
    """Mean per response first, then over responses.

    A long response does not outweigh a short one.
    """
    caps = [
        synthetic_capture(
            320 + i,
            boost=boost,
            classes=(0,) * 4 + (1,) * 6 + (0,) * 4 + (3,) * rows,
        )
        for i, (rows, boost) in enumerate(((3, -2.0), (40, 2.0)))
    ]
    out = read_mirrored(tmp_path, [(cap, "summary", 4) for cap in caps])
    sums, counts = (
        [cap["summary"][name].sum() for cap in caps]
        for name in ("sum_prompt_entropy", "n_prompt_entropy")
    )
    per_job = np.divide(sums, counts)
    assert (
        abs(per_job.mean() - sum(sums) / sum(counts)) > 1e-2
    )  # the two readings differ on this data
    assert (
        out["prompt_entropy_mean"] == pytest.approx(per_job.mean(), rel=1e-12)
        and out["prompt_entropy_jobs"] == 2
    )
    assert out["prompt_entropy_sd"] == pytest.approx(
        per_job.std(ddof=1), rel=1e-9
    )
    entropy = [
        cap["summary"]["sum_entropy"].sum() / (rows * 4 * 4)
        for cap, rows in zip(caps, (3, 40))
    ]
    assert out["entropy_mean"] == pytest.approx(np.mean(entropy), rel=1e-12)


@pytest.mark.parametrize("meta_version", [2, 3])
def test_a_summary_run_requires_version_4_metas(tmp_path, meta_version) -> None:
    write_run(tmp_path, "intens", MARKS)
    s3 = FakeAws()
    report = replay(
        tmp_path, CaptureBox(s3, meta_version=meta_version), s3, mode="summary"
    )
    assert report.verified == [] and len(report.audit_failures) == 2
    assert all(
        "capture_version" in why for why in report.audit_failures.values()
    )


@pytest.mark.parametrize("kind", ["summary", "mass"])
def test_audit_caps_gate_tol_and_skips_only_the_size_check_for_an_existing_npz(
    kind,
) -> None:
    cap, job, s3 = _stored(21, mode=kind)
    assert ar.MAX_GATE_TOL == 0.05
    # Ranks at 0.03 and 0.05 both pass the cap, also with a gate figure only the
    # looser one admits.
    set_meta(s3, job, 0, gate_tol=0.03, gate_max_rel=0.02)
    set_meta(s3, job, 1, gate_tol=0.05, gate_max_rel=0.04)
    assert _reason(s3, job) is None
    set_meta(s3, job, 1, gate_tol=0.051, gate_max_rel=0.001)
    reason = _reason(s3, job)
    assert reason and "rank 1" in reason and "gate_tol" in reason
    set_meta(s3, job, 1, gate_tol=0.05, gate_max_rel=0.06)
    assert _reason(s3, job)

    store_capture(s3, job, cap)
    npz_key, meta_key = attention.rank_keys(job.key, 1)
    set_meta(s3, job, 1, bytes=json.loads(s3.objects[meta_key])["bytes"] + 7)
    assert "size" in (_reason(s3, job) or "")
    set_meta(
        s3, job, 1, npz_put="existing"
    )  # the stored npz came from an earlier run
    assert _reason(s3, job) is None
    # The array content, the other meta fields and the npz's existence are still
    # checked.
    good = s3.objects[npz_key]
    s3.objects[npz_key] = edit_npz(
        good,
        **{"sum_mass" if kind == "summary" else "mass": lambda a: a * 0 - 1},
    )
    assert _reason(s3, job)
    s3.objects[npz_key] = good
    set_meta(s3, job, 1, n_tokens=job.n_tokens + 1)
    assert "n_tokens" in (_reason(s3, job) or "")
    set_meta(s3, job, 1, n_tokens=job.n_tokens)
    assert _reason(s3, job) is None
    del s3.objects[npz_key]
    assert _reason(s3, job)
