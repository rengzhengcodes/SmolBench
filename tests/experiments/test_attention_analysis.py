"""Tests of the offline reader of capture uploads.

They cover rank concatenation, per-layer entropy and the pad-mass ratio.
"""

import numpy as np
import pytest
from botocore.exceptions import ClientError

from smolbench.experiments import attention, attention_analysis
from tests.fakes import (
    FakeAws,
    capture_job,
    capture_npz,
    edit_npz,
    load_stored,
    store_capture,
    synthetic_capture,
)

CLASSES = [0, 1, 1, 0, 3, 3]


def test_whitespace_ratio_divides_the_pad_mass_by_the_uniform_baseline() -> (
    None
):
    """A ratio of 1.0 means "exactly uniform over the causal prefix".

    Below 1.0 means pad avoidance.
    """
    mass = np.zeros((1, 2, 1, 4), np.float32)
    mass[0, 0, 0, 1] = 0.4  # == 2/5: classes[:5] has 2 pad tokens
    mass[0, 1, 0, 1] = 0.5  # == 1.5 x 2/6
    ratio = attention_analysis.whitespace_ratio(mass, np.asarray(CLASSES), 4)
    assert ratio.shape == (1, 2, 1)
    assert ratio[0, 0, 0] == pytest.approx(1.0)
    assert ratio[0, 1, 0] == pytest.approx(1.5)

    # Class 1 is the only pad class: mass in classes 0/2/3 never counts.
    other = np.zeros((1, 2, 1, 4), np.float32)
    other[..., [0, 2, 3]] = 1.0
    assert attention_analysis.whitespace_ratio(
        other, np.asarray(CLASSES), 4
    ).tolist() == [[[0.0], [0.0]]]

    # No pad tokens in the prefix -> nan, never an inf that would poison a mean.
    nan_ratio = attention_analysis.whitespace_ratio(
        mass, np.asarray([0, 0, 0, 0, 3, 3]), 4
    )
    assert np.isnan(nan_ratio).all()

    # classes must cover every query the array carries.
    with pytest.raises(ValueError):
        attention_analysis.whitespace_ratio(mass, np.asarray(CLASSES[:5]), 4)


RANKS = ("p/q0.r0.npz", "p/q0.r1.npz")


def _stored(cap, kind, **kw) -> FakeAws:
    """A bucket holding both ranks of ``cap``."""
    return FakeAws(
        {
            key: capture_npz(cap, rank, 2, kind, **kw)
            for rank, key in enumerate(RANKS)
        }
    )


@pytest.mark.parametrize(
    "field, detail",
    [
        ("classes", "about classes:"),
        ("query_start", r"about query_start \(15 != 14\)"),
        ("layers", "about layers:"),
        ("sliding_window", "about sliding_window:"),
        ("rows", r"about rows \(12 != 11\)"),
        ("rows_answer", r"about rows_answer \(1 != 0\)"),
        (
            "kind",
            (
                "rank 1 of job 'q0' is a mass capture but rank 0 is a summary "
                "capture"
            ),
        ),
        (
            "version",
            r"rows_answer \(absent != 0\).*sum_prompt_entropy_by_class",
        ),
    ],
)
def test_load_capture_refuses_summary_ranks_that_disagree(
    field, detail
) -> None:
    """The message names the field, and both values when it is a number."""
    cap = synthetic_capture(4)
    s3 = _stored(cap, "summary")
    if field in ("kind", "version"):
        s3.objects[RANKS[1]] = capture_npz(
            cap, 1, 2, "mass" if field == "kind" else "summary", version=3
        )
    else:
        change = (
            (lambda a: np.roll(a, 1))
            if field == "classes"
            else (lambda a: a + 1)
        )
        s3.objects[RANKS[1]] = edit_npz(s3.objects[RANKS[1]], **{field: change})
    with pytest.raises(ValueError, match=detail):
        load_stored(s3)


def test_load_capture_joins_mass_ranks_and_refuses_disagreeing_ones() -> None:
    cap, s3 = synthetic_capture(3), FakeAws()
    store_capture(s3, capture_job(cap, mode="mass"), cap)
    out = load_stored(s3)
    assert out["kind"] == "mass" and out["query_start"] == 14
    for name in (
        "mass",
        "entropy",
        "sink",
        "prompt_entropy",
    ):  # rank order along the head axis
        np.testing.assert_array_equal(out[name], cap[name], err_msg=name)
        assert out[name].dtype == np.float16
    assert list(out["classes"]) == list(cap["classes"]) and list(
        out["layers"]
    ) == [0, 1, 2, 3]
    assert list(out["sliding_window"]) == [0, 5, 0, 9]
    assert [kw["Key"] for kw in s3.sent("get_object")] == list(
        RANKS
    )  # one read per rank, in order
    s3.objects[RANKS[1]] = edit_npz(s3.objects[RANKS[1]], prompt_entropy=None)
    with pytest.raises(ValueError, match="prompt_entropy"):
        load_stored(s3)
    # A missing rank is an error, not a silently smaller head axis.
    del s3.objects[RANKS[1]]
    with pytest.raises(ClientError, match="NoSuchKey"):
        load_stored(s3)


def test_load_capture_reads_a_version_1_mass_capture() -> None:
    cap = synthetic_capture(3)
    s3 = _stored(cap, "mass")
    for key in RANKS:
        s3.objects[key] = edit_npz(
            s3.objects[key], prompt_entropy=None, sliding_window=None
        )
    out = load_stored(s3)
    assert out["prompt_entropy"] is None and out["sliding_window"] is None
    np.testing.assert_array_equal(out["mass"], cap["mass"])


@pytest.mark.parametrize("version", [3, 4])
def test_load_capture_joins_summary_ranks_in_rank_order(version) -> None:
    cap = synthetic_capture(2)
    out = load_stored(_stored(cap, "summary", version=version))
    names = {
        *attention.SUMMARY_ARRAYS,
        *(
            ("rows_answer", *attention.SUMMARY_V4_ARRAYS)
            if version == 4
            else ()
        ),
    }
    assert set(out) == names | {
        "kind",
        "classes",
        "query_start",
        "layers",
        "sliding_window",
    }
    assert (
        out["kind"] == "summary"
        and out["rows"] == 11
        and out["query_start"] == 14
    )
    for name in names:
        np.testing.assert_array_equal(
            out[name], cap["summary"][name], err_msg=name
        )
    assert out["sum_mass"].shape == (4, 4, 4) and out["sum_entropy"].shape == (
        4,
        4,
    )
    np.testing.assert_array_equal(out["classes"], cap["classes"])
    assert list(out["sliding_window"]) == [0, 5, 0, 9] and list(
        out["layers"]
    ) == [0, 1, 2, 3]


def test_the_synthetic_summary_matches_its_definition_on_known_rows() -> None:
    """Guards the shared helper.

    It is the ground truth of the plugin's tests and of these.
    """
    cap = synthetic_capture(1)
    s = cap["summary"]
    np.testing.assert_allclose(
        s["sum_entropy"], cap["entropy"].astype(np.float64).sum(1), rtol=1e-3
    )
    # A window w sees a prompt key on rows i < w - 1; the global layers on all
    # 11.
    assert s["n_prompt_entropy"].tolist() == [
        [11] * 4,
        [4] * 4,
        [11] * 4,
        [8] * 4,
    ]
    # Mass plus sink is 1 per row, and the class split adds up to the prompt
    # entropy.
    np.testing.assert_allclose(s["sum_mass"].sum(-1) + s["sum_sink"], 11.0)
    np.testing.assert_allclose(
        s["sum_prompt_entropy_by_class"].sum(-1), s["sum_prompt_entropy"]
    )
    # The chain rule's two-sided bound holds row by row, so on the sums.
    assert (s["sum_chain_lo"] <= s["sum_m_hp"] + 1e-9).all() and (
        s["sum_m_hp"] <= s["sum_chain_hi"] + 1e-9
    ).all()


def test_safe_divide_refuses_a_negative_count() -> None:
    with pytest.raises(ValueError, match="negative count -2"):
        attention_analysis.safe_divide(np.ones(3), np.asarray([1, 0, -2]))


def test_entropy_by_layer_averages_over_positions_and_heads_skipping_nan() -> (
    None
):
    nan = np.nan
    # [L=3, P=2, H=2]: all defined, half NaN (a window past the prompt), nothing
    # defined.
    pe = np.asarray(
        [
            [[1.0, 2.0], [3.0, 4.0]],
            [[0.5, nan], [nan, 1.5]],
            [[nan, nan], [nan, nan]],
        ],
        np.float16,
    )
    ent = np.asarray(
        [[[2.0, 2.0], [2.0, 6.0]], [[1.0] * 2] * 2, [[0.0, 4.0], [2.0, 2.0]]],
        np.float16,
    )
    out = attention_analysis.entropy_by_layer(
        {"prompt_entropy": pe, "entropy": ent}
    )
    np.testing.assert_allclose(out["prompt_entropy"], [2.5, 1.0, nan])
    assert out["prompt_entropy_count"].tolist() == [4, 2, 0]
    np.testing.assert_allclose(out["entropy"], [3.0, 1.0, 2.0])
    assert out["entropy_count"].tolist() == [4, 4, 4]
    assert out["prompt_entropy"].dtype == out["entropy"].dtype == np.float64
    # A version-1 job has no prompt entropy.
    old = attention_analysis.entropy_by_layer(
        {"prompt_entropy": None, "entropy": ent}
    )
    assert np.isnan(old["prompt_entropy"]).all() and old[
        "prompt_entropy_count"
    ].tolist() == [0, 0, 0]
    np.testing.assert_allclose(old["entropy"], [3.0, 1.0, 2.0])


@pytest.mark.parametrize("n_answer", [0, 4])
def test_entropy_by_layer_gives_the_same_means_and_counts_for_both_kinds(
    n_answer,
) -> None:
    """The kinds agree exactly.

    This is because the summary of the float16 rows holds a mass capture's
    numbers.
    """
    classes = (
        (0,) * 4
        + (1,) * 6
        + (0,) * 3
        + (2,)
        + (3,) * (11 - n_answer)
        + (4,) * n_answer
    )
    cap = synthetic_capture(6, boost=1.0, classes=classes)
    a = attention_analysis.entropy_by_layer(load_stored(_stored(cap, "mass")))
    b = attention_analysis.entropy_by_layer(
        load_stored(_stored(cap, "summary", summary="summary_f16"))
    )
    names = {"entropy", "prompt_entropy"} | (
        {"prompt_entropy_answer"} if n_answer else set()
    )
    assert set(a) == names | {f"{name}_count" for name in names}
    by_class = {"prompt_entropy_by_class"} | (
        {"prompt_entropy_by_class_answer"} if n_answer else set()
    )
    assert set(b) == set(a) | by_class  # a mass capture stores no class split
    for name in names:
        np.testing.assert_allclose(a[name], b[name], rtol=1e-12, err_msg=name)
        assert a[f"{name}_count"].dtype == b[f"{name}_count"].dtype == np.int64
        assert a[f"{name}_count"].tolist() == b[f"{name}_count"].tolist(), name
    assert a["prompt_entropy_count"].tolist() == [44, 16, 44, 32]
    for name in by_class:
        whole = b[name.replace("_by_class", "")]
        np.testing.assert_allclose(
            b[name].sum(-1), whole, rtol=5e-3, equal_nan=True, err_msg=name
        )


def test_entropy_by_layer_of_a_summary_with_no_defined_prompt_entropy_is_nan():
    """query_start == 0 gives a count of 0 and NaN, never 0/0 noise.

    There is no prompt key anywhere.
    """
    s = synthetic_capture(8, layers=((0, False),))["summary"]
    undefined = {
        name: np.zeros_like(s[name])
        for name in ("n_prompt_entropy", "sum_prompt_entropy")
    }
    out = attention_analysis.entropy_by_layer(
        {"kind": "summary", **s, **undefined}
    )
    assert (
        out["prompt_entropy_count"].tolist() == [0]
        and np.isnan(out["prompt_entropy"]).all()
    )
    assert out["entropy_count"].tolist() == [11 * 4]


@pytest.mark.parametrize("n_pad", [6, 0])
def test_pad_ratio_sums_agree_for_both_kinds(n_pad) -> None:
    cap = synthetic_capture(
        9,
        classes=(0,) * 4 + (1,) * n_pad + (0,) * (9 - n_pad) + (2,) + (3,) * 11,
    )
    sums, counts = attention_analysis.pad_ratio_sums(
        load_stored(_stored(cap, "mass"))
    )
    s_sums, s_counts = attention_analysis.pad_ratio_sums(
        load_stored(_stored(cap, "summary", summary="summary_f16"))
    )
    assert (
        sums.shape == counts.shape == (4, 4)
        and sums.dtype == s_sums.dtype == np.float64
    )
    np.testing.assert_array_equal(counts, s_counts)
    np.testing.assert_allclose(sums, s_sums, rtol=1e-6, atol=1e-9)
    assert (counts == (11 if n_pad else 0)).all() and (
        sums[0] > 0
    ).all() == bool(n_pad)
    # The mass branch: the float32 ratio, summed in float64.
    ratio = attention_analysis.whitespace_ratio(
        cap["mass"].astype(np.float32), cap["classes"], 14
    )
    np.testing.assert_array_equal(
        sums, np.nansum(ratio, axis=1, dtype=np.float64)
    )
