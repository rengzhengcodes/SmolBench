"""Audit, replay and reading of summary-mode captures, offline.

The version-4 arrays (the class split and the answer sums), their audit and the
class 1 and 4 labels they need are covered here too.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import io
import json
import math
from pathlib import Path

import numpy as np
import pytest

from smolbench.experiments import attention, attention_analysis
from tests.fakes import (
    DS_SPECIALS,
    DSV31,
    GEMMA,
    PAD,
    CaptureBox,
    CharTokenizer,
    FakeAws,
    attention_replay,
    audit,
    audit_existing,
    build_jobs,
    capture_job,
    capture_npz,
    chat_template,
    edit_npz,
    load_stored,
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
BY_CLASS = "sum_prompt_entropy_by_class"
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


def _cap(seed: int, n_answer: int = 4, **kw) -> dict:
    """A capture whose last ``n_answer`` response tokens are the answer.

    The capture has 11 response tokens.
    """
    classes = (
        (0,) * 4
        + (1,) * 6
        + (0,) * 3
        + (2,)
        + (3,) * (11 - n_answer)
        + (4,) * n_answer
    )
    return synthetic_capture(seed, classes=classes, **kw)


@pytest.mark.parametrize(
    "version, n_answer", [(3, 0), (3, 4), (4, 0), (4, 4), (4, 11)]
)
def test_the_audit_passes_both_summary_versions_each_under_its_own_rules(
    version, n_answer
) -> None:
    cap, s3 = _cap(40 + n_answer, n_answer, boost=1.0), FakeAws()
    job = capture_job(cap)
    store_capture(s3, job, cap, version=version)
    for required, passes in (
        (None, True),
        (version, True),
        (7 - version, False),
    ):
        reason = audit(
            s3, [job], layers=4, mode="summary", capture_version=required
        )["q0"]
        assert (reason is None) is passes and (
            passes or "capture_version" in reason
        ), reason
    # A split that breaks the identity fails version 4; a version-3 meta skips
    # every version-4 rule.
    store_edited(
        s3, job, cap, version=version, **{BY_CLASS: np.ones((4, 2, 3))}
    )
    assert (audit(s3, [job], layers=4)["q0"] is None) is (version == 3)


def test_the_identity_tolerance_admits_float32_order_and_tf32_rounding() -> (
    None
):
    """A relative 5e-4 deviation (TF32's 2**-11) passes; 2e-3 fails."""
    cap, s3 = _cap(61), FakeAws()
    job = capture_job(cap)
    for factor, passes in ((1 + 4.9e-4, True), (1 + 2e-3, False)):
        store_edited(
            s3, job, cap, **{BY_CLASS: lambda a, factor=factor: a * factor}
        )
        assert (audit(s3, [job], layers=4)["q0"] is None) is passes, factor


#: name -> (array of rank 0, its edit (None drops it), word the failure must
#: contain)
_V4_CORRUPTIONS = {
    "missing-by-class": (BY_CLASS, None, BY_CLASS),
    "missing-answer": ("sum_entropy_answer", None, "sum_entropy_answer"),
    "missing-rows-answer": ("rows_answer", None, "rows_answer"),
    "by-class-shape": (BY_CLASS, lambda a: a[..., :2], BY_CLASS),
    "by-class-nan": (BY_CLASS, lambda a: a * np.nan, "finite"),
    "identity": (BY_CLASS, lambda a: a * 1.01, "sums to"),
    "identity-one-class": (
        BY_CLASS,
        lambda a: a + np.eye(3)[0] * 0.05,
        "sums to",
    ),
    # Class 0 becomes -0.25 and class 1 takes the difference, so the sum still
    # holds.
    "negative": (
        BY_CLASS,
        lambda a: a + (a[..., :1] + 0.25) * [-1.0, 1.0, 0.0],
        "negative",
    ),
    "rows-answer": ("rows_answer", lambda a: a + 1, "rows_answer"),
    "n-answer": (
        "n_prompt_entropy_answer",
        lambda a: a - 1,
        "n_prompt_entropy_answer",
    ),
    "answer-exceeds": ("sum_entropy_answer", lambda a: a + 1000.0, "exceeds"),
    "answer-mass-exceeds": ("sum_mass_answer", lambda a: a + 100.0, "exceeds"),
    "answer-identity": (
        f"{BY_CLASS}_answer",
        lambda a: a * 0.9,
        f"{BY_CLASS}_answer",
    ),
}


@pytest.mark.parametrize("name", sorted(_V4_CORRUPTIONS))
def test_the_audit_refuses_a_version_4_capture_that_breaks_a_rule(name) -> None:
    field, edit, word = _V4_CORRUPTIONS[name]
    cap, s3 = _cap(60, boost=1.0), FakeAws()
    job = capture_job(cap)
    store_edited(s3, job, cap, edited=[0], **{field: edit})
    reason = audit(s3, [job], layers=4)["q0"]
    assert (
        reason is not None and reason.startswith("rank 0: ") and word in reason
    ), reason


def test_load_capture_carries_version_4_arrays_refuses_ranks_that_disagree():
    cap = _cap(70)
    s3 = FakeAws(
        {
            f"p/q0.r{rank}.npz": capture_npz(cap, rank, 2, "summary")
            for rank in range(2)
        }
    )
    out = load_stored(s3)
    assert out["rows_answer"] == 4 and out[BY_CLASS].shape == (4, 4, 3)
    np.testing.assert_array_equal(out[BY_CLASS], cap["summary"][BY_CLASS])
    by_layer = attention_analysis.entropy_by_layer(out)
    for suffix in ("", "_answer"):
        class_total = by_layer[f"prompt_entropy_by_class{suffix}"].sum(-1)
        np.testing.assert_allclose(
            class_total, by_layer[f"prompt_entropy{suffix}"], rtol=1e-12
        )
    # A version-3 rank beside a version-4 rank is another capture.
    s3.objects["p/q0.r1.npz"] = capture_npz(cap, 1, 2, "summary", version=3)
    with pytest.raises(ValueError, match="rank 1"):
        load_stored(s3)
    v3 = load_stored(
        FakeAws({"p/q0.r0.npz": capture_npz(cap, 0, 1, "summary", version=3)}),
        tp=1,
    )
    assert BY_CLASS not in v3 and "rows_answer" not in v3
    assert "prompt_entropy_by_class" not in attention_analysis.entropy_by_layer(
        v3
    )


def test_a_mixed_arm_reads_the_split_from_its_version_4_jobs_only(
    tmp_path: Path,
) -> None:
    out = read_mirrored(
        tmp_path,
        [
            (_cap(100), "summary", 3),
            (_cap(101, boost=1.0), "summary", 4),
            (_cap(102), "mass", 4),
        ],
    )
    assert out["jobs"] == 3 and out["prompt_entropy_by_class_jobs"] == 1
    per_job = np.asarray(out["prompt_entropy_by_class_per_job"])
    assert np.isnan(per_job[[0, 2]]).all() and not np.isnan(per_job[1]).any()
    np.testing.assert_array_equal(
        out["prompt_entropy_by_class_mean"], per_job[1]
    )
    assert (
        out["prompt_entropy_jobs"] == 3
    )  # the existing statistic still reads all three


def test_a_version_3_arm_has_none_of_the_new_keys_and_the_same_values(
    tmp_path: Path,
) -> None:
    caps = [_cap(80, 0), _cap(81, 0, boost=1.0)]
    v3, v4 = (
        read_mirrored(tmp_path / f"v{v}", [(cap, "summary", v) for cap in caps])
        for v in (3, 4)
    )
    split = "prompt_entropy_by_class"
    assert set(v4) - set(v3) == {
        f"{split}_jobs",
        f"{split}_per_job",
        f"{split}_mean",
        f"{split}_global_per_job",
        f"{split}_global_mean",
    }
    assert not any("by_class" in key or "answer" in key for key in v3)
    for key in set(v3) - {"job_labels"}:  # the folders differ by name only
        np.testing.assert_array_equal(v3[key], v4[key], err_msg=key)


def test_the_class_split_per_job_adds_up_to_the_jobs_prompt_entropy(
    tmp_path: Path,
) -> None:
    caps = [_cap(90), _cap(91, boost=1.0), _cap(92, boost=-1.0)]
    out = read_mirrored(tmp_path, [(cap, "summary", 4) for cap in caps])
    assert out["prompt_entropy_by_class_jobs"] == 3
    for name, layers in (
        ("", slice(None)),
        ("_global", [0, 2]),
    ):  # the layers with window 0
        # Per job: class sums over the layers and heads, over the rows that
        # define the entropy.
        split = np.array(
            [
                s[BY_CLASS][layers].sum(axis=(0, 1))
                / s["n_prompt_entropy"][layers].sum()
                for s in (cap["summary"] for cap in caps)
            ]
        )
        np.testing.assert_allclose(
            out[f"prompt_entropy_by_class{name}_per_job"], split, rtol=1e-12
        )
        np.testing.assert_allclose(
            split.sum(-1), out[f"prompt_entropy{name}_per_job"], rtol=1e-12
        )
        np.testing.assert_allclose(
            out[f"prompt_entropy_by_class{name}_mean"],
            split.mean(axis=0),
            rtol=1e-12,
        )
        assert (split > 0).all()


def test_answer_rows_read_the_same_from_summary_and_mass_jobs(
    tmp_path: Path,
) -> None:
    caps = [_cap(110, 4), _cap(111, 7, boost=1.0)]
    s, m, mixed = (
        read_mirrored(
            tmp_path / "-".join(kinds),
            [(c, kind, 4) for c, kind in zip(caps, kinds)],
            summary="summary_f16",
        )
        for kinds in (
            ("summary", "summary"),
            ("mass", "mass"),
            ("mass", "summary"),
        )
    )
    # The definition: the mean over the answer rows (the last ones) where a
    # prompt key is seen.
    for name, layers in (("", slice(None)), ("_global", [0, 2])):
        rows = [
            c["prompt_entropy"][layers].astype(np.float64)[:, -n:]
            for c, n in zip(caps, (4, 7))
        ]
        for out in (s, m, mixed):
            np.testing.assert_allclose(
                out[f"prompt_entropy_answer{name}_per_job"],
                [np.nanmean(r) for r in rows],
                rtol=1e-9,
            )
            assert out["prompt_entropy_answer_jobs"] == 2
    assert s["prompt_entropy_answer_per_job"][0] != pytest.approx(
        s["prompt_entropy_per_job"][0], rel=1e-3
    )
    assert s["prompt_entropy_answer_mean"] == pytest.approx(
        np.mean(s["prompt_entropy_answer_per_job"]), rel=1e-12
    )
    # The class split of the answer rows exists for summary jobs only, and adds
    # up on unrounded sums.
    split = "prompt_entropy_by_class_answer"
    assert (
        np.isnan(m[f"{split}_per_job"]).all()
        and np.isnan(mixed[f"{split}_per_job"][0]).all()
    )
    np.testing.assert_array_equal(
        mixed[f"{split}_mean"], s[f"{split}_per_job"][1]
    )
    plugin = read_mirrored(
        tmp_path / "plugin", [(cap, "summary", 4) for cap in caps]
    )
    np.testing.assert_allclose(
        np.sum(plugin[f"{split}_per_job"], axis=-1),
        plugin["prompt_entropy_answer_per_job"],
        rtol=1e-12,
    )
    unlabelled = read_mirrored(
        tmp_path / "none",
        [(_cap(120, 0), "summary", 4), (_cap(121, 0), "mass", 4)],
    )
    assert not any("answer" in key for key in unlabelled)


RULES = (
    "Context:\nrules:\nEvery 1 positions write ab.\nEvery 2 "
    "positions write cd.\n"
)
LISTING = "Position 1: ab.\nPosition 2: ab|cd.\n"
QUESTION = "\nQuestion:\nHow many of the positions 1 through 2 include 'ab'?"


def test_the_listing_span_is_what_extens_adds_after_the_rules() -> None:
    intens, extens = RULES + QUESTION, RULES + LISTING + QUESTION
    start, end = ar._extens_listing_span(intens, extens)
    assert extens[start:end] == LISTING
    for bad, word in (
        (extens.replace("Every 2", "Every 3"), "does not start"),
        (extens.replace("'ab'", "'cd'"), "question differs"),
        (intens, "empty"),
        (RULES + LISTING, "no "),
    ):
        with pytest.raises(ValueError, match=word):
            ar._extens_listing_span(intens, bad)
    with pytest.raises(
        ValueError, match="the related_intens query does not start"
    ):
        ar._related_pad_span(intens, "x" + extens)


def test_the_extens_listing_is_class_1_only_with_the_flag(
    tmp_path: Path,
) -> None:
    questions = (QUESTION, QUESTION.replace("'ab'", "'cd'"))
    write_run(tmp_path, "intens", [RULES + q for q in questions], model=DSV31)
    extens = write_run(
        tmp_path,
        "extens",
        [RULES + LISTING + q for q in questions] + ["other" + LISTING],
        model=DSV31,
    )
    write_run(tmp_path, "noise_intens", [RULES + PAD + QUESTION], model=DSV31)
    tok = CharTokenizer(DS_SPECIALS)
    off, off_errors = build_jobs(tmp_path, model=DSV31, tok=tok)
    on, errors = build_jobs(
        tmp_path, model=DSV31, tok=tok, label_added_lines=True
    )
    # A mark whose listing cannot be located is an error under the flag; without
    # it nothing is looked up.
    assert off_errors == [] and len(off) == 6 and len(on) == 5
    assert (
        len(errors) == 1
        and f"{extens.name}#q2" in errors[0]
        and "intens" in errors[0]
    )
    plain = {p.job.job_id: p.job for p in off}
    for item in on:
        before = plain[item.job.job_id]
        if item.run.arm != "extens":
            assert item.job == before
            continue
        labelled = [
            i
            for i, c in zip(item.job.prompt_token_ids, item.job.classes)
            if c == 1
        ]
        assert (
            "".join(tok.decode_tokens(labelled)) == LISTING
            and 1 not in before.classes
        )
        assert all(
            new in (1, old)
            for old, new in zip(before.classes, item.job.classes)
        )
        assert any("pad span by construction" in note for note in item.notes)
    for path in extens.parent.glob("intens--*"):
        path.unlink()
    on, errors = build_jobs(tmp_path, model=DSV31, label_added_lines=True)
    assert (
        not [p for p in on if p.run.arm == "extens"]
        and "no intens run for seed 0" in errors[0]
    )


def test_the_response_after_the_reasoning_is_class_4(tmp_path: Path) -> None:
    kw = dict(template=chat_template(DSV31), fmt=ar.REASONING_FORMATS[DSV31])

    def rebuild(reasoning, specials=DS_SPECIALS, **label):
        r = ar.rebuild_sequence(
            "Q?",
            reasoning,
            "42",
            tokenizer=CharTokenizer(specials),
            **label,
            **kw,
        )
        return r, list(r.classes[len(r.prompt_ids) :])

    plain, plain_classes = rebuild("think")
    r, classes = rebuild("think", label_answer=True)
    assert (
        r.prompt_ids == plain.prompt_ids
        and r.completion_ids == plain.completion_ids
    )
    assert (
        plain_classes == [3] * 9
        and r.classes[: len(r.prompt_ids)] == plain.classes[: len(r.prompt_ids)]
    )
    # "think" (5) and </think> stay 3; "4", "2" and the end-of-turn token are 4.
    assert classes == [3] * 6 + [4] * 3 and any(
        "3 class 4, 0 straddle" in n for n in r.notes
    )
    assert (
        rebuild(None, label_answer=True)[1] == [4] * 4
    )  # no reasoning: all of it, </think> included
    # A token that straddles the boundary stays 3.
    r, classes = rebuild(
        "think", (*DS_SPECIALS, "</think>4"), label_answer=True
    )
    assert classes == [3] * 6 + [4] * 2 and any(
        "1 straddle" in n for n in r.notes
    )
    with pytest.raises(ValueError, match="no completion token is class 4"):
        ar._check_answer_labelled(plain, True)
    ar._check_answer_labelled(plain, False)

    write_run(tmp_path, "intens", ["ab", "abcd"], model=DSV31)
    plans = [
        ar.plan_replay(tmp_path, [DSV31], label_answer_tokens=on, **stubs())[
            DSV31
        ]
        for on in (False, True)
    ]
    assert (
        "class4_tokens" not in plans[0].per_arm["intens"]
        and "label_answer_tokens" not in plans[0].summary()
    )
    # "1" plus the end-of-turn token per mark.
    stats = plans[1].per_arm["intens"]
    assert (stats["class4_tokens"], stats["class4_tokens_mean"]) == (
        4,
        2.0,
    ) and plans[1].label_answer_tokens
    assert "class-4 tokens 4 total, 2.0 per job" in plans[1].summary()


def test_an_extens_rebuild_without_a_class_1_token_is_a_plan_error(
    tmp_path: Path,
) -> None:
    query = RULES + LISTING + QUESTION
    write_run(tmp_path, "intens", [RULES + QUESTION], model=DSV31)
    write_run(tmp_path, "extens", [query], model=DSV31)
    # A tokenizer that keeps the whole query as one token: it straddles the
    # listing's edges.
    tok = CharTokenizer(DS_SPECIALS + (query,))
    jobs, errors = build_jobs(
        tmp_path, "p", model=DSV31, tok=tok, label_added_lines=True
    )
    assert [p.run.arm for p in jobs] == ["intens"]
    assert len(errors) == 1 and "no token is class 1" in errors[0]


def test_a_labelled_run_records_both_flags_in_every_manifest_and_verifies(
    tmp_path: Path,
) -> None:
    write_run(tmp_path, "intens", ["ab", "abcd ef"])
    s3, plain_s3 = FakeAws(), FakeAws()
    flags = dict(label_added_lines=True, label_answer_tokens=True)
    report = replay(tmp_path, CaptureBox(s3), s3, mode="summary", **flags)
    assert len(report.verified) == 2 and report.audit_failures == {}
    assert report.plan.label_answer_tokens and report.plan.label_added_lines
    for key in report.manifests:
        manifest = json.loads(s3.objects[key])
        assert (
            manifest["label_answer_tokens"] is True
            and manifest["label_added_lines"] is True
        )
    for key, blob in s3.objects.items():
        if key.endswith(".npz"):
            npz = np.load(io.BytesIO(blob))
            assert (
                int(npz["capture_version"]) == 4
                and int(npz["rows_answer"]) == 2
            )  # "1" + end of turn
    plain = replay(tmp_path, CaptureBox(plain_s3), plain_s3, mode="summary")
    assert all(
        "label_answer_tokens" not in json.loads(plain_s3.objects[k])
        for k in plain.manifests
    )
