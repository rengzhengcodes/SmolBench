"""The store-agnostic capture client, offline.

It runs against the fakes of ``tests/fakes.py``.
"""

from __future__ import annotations

import functools
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore.config import Config
import numpy as np
import pytest

from smolbench.experiments import attention
from smolbench.hosting import payloads
from smolbench.io import objects
from tests.fakes import (
    CaptureBox,
    FakeAws,
    edit_npz,
    npz_bytes,
    raiser,
    set_fake_key,
    set_meta,
    store_capture,
    store_edited,
)


def job(
    job_id: str, n_prompt: int, n_completion: int, mode: str = "mass"
) -> attention.Job:
    return attention.mass_job(
        job_id,
        tuple(range(n_prompt)),
        tuple(range(n_completion)),
        [0] * n_prompt + [3] * n_completion,
        f"p/run/{job_id}.npz",
        mode=mode,
    )


def run(
    box: CaptureBox,
    s3: FakeAws | None,
    jobs,
    *,
    tp: int = 2,
    factory=None,
    **kw: Any,
):
    kw = {"url_ttl_s": 99, "batch_timeout_s": 10, "poll_s": 0, **kw}
    return attention.run_capture_batches(
        box,
        {"public_ip": "x"},
        "served",
        jobs,
        tp,
        factory or (lambda: s3),
        "bucket",
        **kw,
    )


def test_mass_job_gates_inside_the_completion_and_refuses_malformed_jobs() -> (
    None
):
    j = job("s0.intens.ts.q0", 10, 9)
    assert j.mode == "mass" and j.query_start == 10 and j.n_tokens == 19
    assert j.positions == (13, 16, 18)  # one third, two thirds, last
    assert attention.mass_gate_positions(5, 1) == (5,)
    assert j.mass_keys()["classes"] == [0] * 10 + [3] * 9
    good = dict(
        job_id="q0",
        prompt_token_ids=(1, 2),
        completion_token_ids=(3,),
        classes=[0, 0, 3],
        key="p/q0.npz",
    )
    for bad, match in [
        ({"completion_token_ids": ()}, "empty|completion"),
        ({"classes": [0, 0]}, "classes"),
        ({"classes": [0, 3, 3]}, "class"),
        ({"classes": [0, 0, 0]}, "class"),
        ({"classes": [0, 7, 3]}, "class"),
        ({"key": "p/q0.json"}, "npz"),
        ({"job_id": "a:b"}, "job_id|id"),
        ({"mode": "rows"}, "mode"),
        ({"completion_token_ids": (3, 4), "classes": [0, 0, 4, 3]}, "follows"),
    ]:
        with pytest.raises(ValueError, match=match):
            attention.mass_job(**{**good, **bad})


def test_mass_job_accepts_an_answer_suffix_and_refuses_misplaced_class_4() -> (
    None
):
    build = functools.partial(attention.mass_job, "q0", key="p/q0.npz")
    assert build(
        (1, 2), (3, 4, 5), [0, 2, 3, 4, 4], mode="summary"
    ).classes == (0, 2, 3, 4, 4)
    assert build((1,), (3, 4), [0, 4, 4]).classes == (0, 4, 4)
    for classes, needle in (
        ([4, 3, 3], "prompt token"),
        ([0, 4, 3], "follows"),
        ([0, 3, 5], "outside"),
        ([0, 3, 2], "other than 3 or 4"),
    ):
        with pytest.raises(ValueError, match=needle):
            build((1,), (3, 4), classes)


def test_summary_is_a_capture_mode_and_a_job_carries_its_mode() -> None:
    assert attention.CAPTURE_MODES == ("rows", "mass", "summary")
    j = job("s100.rep0", 10, 9, "summary")
    assert (
        j.mode == "summary"
        and j.query_start == 10
        and j.positions == (13, 16, 18)
    )
    assert j.mass_keys() == {
        "mode": "summary",
        "query_start": 10,
        "classes": [0] * 10 + [3] * 9,
    }
    # Mass is the builder's default; a rows job has no additions to the wire
    # line.
    assert (
        attention.mass_job("q0", (1,), (2,), [0, 3], "p/q0.npz").mode == "mass"
    )
    # Asserts the exact value.
    assert (
        attention.Job(  # pylint: disable=use-implicit-booleaness-not-comparison
            "q0", (1,), (2,), (1,), "p/q0.npz"
        ).mass_keys()
        == {}
    )
    for kw, match in (
        ({"mode": "sum"}, "mode"),
        ({"mode": "summary", "classes": [3, 3]}, "class"),
    ):
        with pytest.raises(ValueError, match=match):
            attention.mass_job(
                "q0", (1,), (2,), **{"classes": [0, 3], "key": "p/q0.npz", **kw}
            )


def test_versions_and_array_names_match_the_plugin() -> None:
    source = payloads.attention_capture_plugin_py()
    assert (
        "\nCAPTURE_VERSION = 2\n" in source
        and "\nSUMMARY_CAPTURE_VERSION = 4\n" in source
    )
    assert "\nANSWER_CLASS = 4\n" in source and attention.ANSWER_CLASS == 4
    assert attention.CAPTURE_VERSIONS == {"rows": 2, "mass": 2, "summary": 4}
    assert set(attention.SUMMARY_ARRAYS) == {
        "rows",
        "sum_entropy",
        "sum_prompt_entropy",
        "n_prompt_entropy",
        "sum_mass",
        "sum_sink",
        "sum_pad_ratio",
        "n_pad_ratio",
        "sum_m_hp",
        "sum_chain_hi",
        "sum_chain_lo",
    }
    for name in (
        *attention.SUMMARY_ARRAYS,
        *attention.SUMMARY_V4_ARRAYS,
        "rows_answer",
    ):
        assert f'"{name}"' in source, name


# ------------------------------------------------------------------ key classes

#: Token pieces: a 4-char whitespace unit, a newline, an empty special, text,
#: and one text token that CONTAINS a space (whitespace-only must not be
#: confused with contains-whitespace).
PIECES = {1: "The", 2: " answer", 3: "\n", 4: " \t  ", 5: "", 6: ".", 7: "ab."}
#: The text "The.ab..\nThe": The 0-3, "." 3-4, "ab." 4-7, "." 7-8, "\n" 8-9, The
#: 9-12.
SPANS = (1, 6, 7, 6, 3, 1)
#: "The", a 40-char whitespace run (3-43), ".".
RUN = (1, *(4,) * 10, 6)


def classes_of(prompt, completion=(), **kw) -> list[int]:
    return attention.token_classes(
        prompt, completion, lambda ids: [PIECES[i] for i in ids], **kw
    )


@pytest.mark.parametrize(
    "prompt, completion, kw, want",
    [
        # The rule: class 1 is the long whitespace run; short runs and specials
        # are 2, text 0.
        (
            (5, 1, 2, 3, 6) + (4,) * 10,
            (1, 2),
            {},
            [2, 0, 0, 2, 0] + [1] * 10 + [3, 3],
        ),
        (
            (1, 6) + (4,) * 8,
            (),
            {},
            [0, 0] + [1] * 8,
        ),  # 32 chars, the floor itself
        (
            (1, 6) + (4,) * 7 + (3,) * 3,
            (2,),
            {},
            [0, 0] + [2] * 10 + [3],
        ),  # 31 chars, one below it
        ((1, 6) + (4,) * 5, (2,), {}, [0, 0] + [2] * 5 + [3]),
        (
            (4,) * 8 + (6,) + (4,) * 8,
            (1,),
            {},
            [1] * 8 + [0] + [2] * 8 + [3],
        ),  # equal runs: the first
        # A span replaces the rule: every non-empty token inside it is pad,
        # whatever it holds.
        (SPANS, (1,), {"pad_span": (4, 8)}, [0, 0, 1, 1, 2, 0, 3]),
        (SPANS, (), {"pad_span": (0, 12)}, [1] * 6),
        ((1, 5, 6), (), {"pad_span": (0, 4)}, [1, 2, 1]),
        (SPANS, (), {"pad_span": (4, 4)}, [0, 0, 0, 0, 2, 0]),
        # A token that straddles an edge is not pad.
        (SPANS, (), {"pad_span": (5, 8)}, [0, 0, 0, 1, 2, 0]),
        (SPANS, (), {"pad_span": (4, 6)}, [0, 0, 0, 0, 2, 0]),
        ((1, 4), (), {"pad_span": (2, 5)}, [0, 2]),
        # A long whitespace run outside the span is not pad.
        (RUN, (), {}, [0] + [1] * 10 + [0]),
        (RUN, (), {"pad_span": None}, [0] + [1] * 10 + [0]),
        (RUN, (), {"pad_span": (0, 3)}, [1] + [2] * 10 + [0]),
        (RUN, (), {"pad_span": (3, 43)}, [0] + [1] * 10 + [0]),
        # Answer tokens are class 4 from answer_start on, and only when it is
        # given.
        ((5, 1), (7, 7, 7), {"answer_start": None}, [2, 0, 3, 3, 3]),
        ((5, 1), (7, 7, 7), {"answer_start": 1}, [2, 0, 3, 4, 4]),
        ((5, 1), (7, 7, 7), {"answer_start": 0}, [2, 0, 4, 4, 4]),
        ((5, 1), (7, 7, 7), {"answer_start": 3}, [2, 0, 3, 3, 3]),
    ],
)
def test_token_classes(prompt, completion, kw, want) -> None:
    assert classes_of(prompt, completion, **kw) == want


@pytest.mark.parametrize(
    "kw, match",
    [
        *(
            ({"pad_span": span}, "pad_span")
            for span in ((-1, 2), (3, 2), (0, 13), (13, 13))
        ),
        *(({"answer_start": start}, "answer_start") for start in (-1, 4)),
    ],
)
def test_token_classes_refuses_spans_and_offsets_outside_the_sequence(
    kw, match
) -> None:
    with pytest.raises(ValueError, match=match):
        classes_of(SPANS, (1, 1, 1), **kw)


def test_token_classes_needs_one_piece_per_token() -> None:
    with pytest.raises(ValueError, match="one piece per token"):
        attention.token_classes((1, 2), (), lambda _ids: ["x"])


# --------------------------------------------------- no-overwrite presigned PUT


def offline_boto3_s3(monkeypatch, **kw: Any) -> Any:
    """A real boto3 S3 client that can only sign.

    It has fake static credentials and no user config.
    """
    set_fake_key(monkeypatch)
    return boto3.session.Session().client("s3", region_name="us-west-2", **kw)


def test_presign_put_signs_if_none_match_and_refuses_a_client_that_drops_it(
    monkeypatch,
) -> None:
    """Signed, S3 refuses a PUT onto an existing key.

    A default client's SigV2 URL drops the condition.
    """
    target = (
        "smolbench-rebuttals-414266451290",
        "bedrock-trio/attention/q0.r0.npz",
        "application/octet-stream",
        60,
    )
    sigv4 = offline_boto3_s3(
        monkeypatch, config=Config(signature_version="s3v4")
    )
    query = parse_qs(urlsplit(objects.presign_put(sigv4, *target)).query)
    assert {"if-none-match", "content-type"} <= set(
        query["X-Amz-SignedHeaders"][0].split(";")
    )
    assert query["X-Amz-Expires"] == ["60"]
    with pytest.raises(ValueError, match="(?i)if-none-match"):
        objects.presign_put(offline_boto3_s3(monkeypatch), *target)


# ----------------------------------------------------------------- batch runner


def test_run_capture_batches_sends_longest_first_and_verifies_every_rank() -> (
    None
):
    s3, built = FakeAws(), []
    jobs = [job("short", 3, 2), job("long", 30, 10), job("mid", 10, 5)]
    box = CaptureBox(s3)
    result = run(
        box, s3, jobs, batch_size=2, factory=lambda: built.append(1) or s3
    )
    assert [[line["job_id"] for line in b["jobs"]] for b in box.batches] == [
        ["long", "mid"],
        ["short"],
    ]
    assert (sorted(result.verified), result.failed) == (
        ["long", "mid", "short"],
        {},
    )
    assert result.gates["long"] == {"0": 0.001, "1": 0.001}
    assert all(
        b["served_model_name"] == "served" and b["tp"] == 2 for b in box.batches
    )
    line = box.sent["long"]
    assert line["prompt_token_ids"] == list(range(30)) and line[
        "completion_token_ids"
    ] == list(range(10))
    assert (
        line["mode"] == "mass"
        and line["query_start"] == 30
        and line["positions"] == [33, 36, 39]
    )
    assert line["classes"] == [0] * 30 + [3] * 10
    for field, suffix in (("put_urls", "npz"), ("meta_put_urls", "json")):
        assert [url.split("?")[0] for url in line[field]] == [
            f"https://signed/p/run/long.r{rank}.{suffix}" for rank in range(2)
        ]
    # Credentials rotate: a fresh client signs each batch and another one
    # verifies it.
    assert len(built) == 4


def test_an_existing_capture_is_skipped_and_never_overwritten() -> None:
    """No presigned PUT is ever minted for a key that already exists.

    Append-only.
    """
    s3 = FakeAws()
    done, partial, fresh = (
        job("done", 5, 3),
        job("partial", 6, 3),
        job("fresh", 4, 2),
    )
    store_capture(s3, done)
    s3.objects["p/run/partial.r0.json"] = b"{}"
    before = dict(s3.objects)
    box = CaptureBox(s3)
    result = run(box, s3, [done, partial, fresh])
    assert set(result.skipped_existing) == {"done", "partial"}
    assert result.skipped_existing["partial"] == ["p/run/partial.r0.json"]
    assert list(box.sent) == ["fresh"]
    assert sorted(p["Key"] for p in s3.sent("presign")) == [
        f"p/run/fresh.r{rank}.{suffix}"
        for rank in range(2)
        for suffix in ("json", "npz")
    ]
    assert {k: s3.objects[k] for k in before} == before
    # A second invocation finds everything present and starts no batch at all.
    again_box = CaptureBox(s3)
    again = run(again_box, s3, [done, partial, fresh])
    assert not again_box.batches and set(again.skipped_existing) == {
        "done",
        "partial",
        "fresh",
    }


def test_run_capture_batches_sends_summary_jobs_and_verifies_their_arrays() -> (
    None
):
    s3 = FakeAws()
    box = CaptureBox(s3)
    result = run(
        box,
        s3,
        [job("x", 4, 3, "summary"), job("y", 6, 2, "summary")],
        mode="summary",
    )
    assert (sorted(result.verified), result.failed) == (["x", "y"], {})
    line = box.batches[0]["jobs"][0]
    assert (
        line["mode"] == "summary"
        and line["query_start"] == 6
        and len(line["classes"]) == 8
    )


def test_job_keys_present_reads_every_page_and_only_the_jobs_own_keys() -> None:
    own = ["p/q3.r0.json", "p/q3.r0.npz", "p/q3.r1.npz"]
    s3 = FakeAws(dict.fromkeys([*own, "p/q30.r0.npz", "p/q2.r0.npz"], b"x"))
    s3.page_size = 1
    j = attention.mass_job("q3", (1,), (2,), [0, 3], "p/q3.npz")
    assert attention.job_keys_present(s3, "b", j) == own
    assert len(s3.sent("list_objects_v2")) == 3


def test_a_failed_rank_a_missing_job_or_a_bad_shape_fails_the_job() -> None:
    s3 = FakeAws()
    box = CaptureBox(
        s3,
        gate_failures=["a"],
        lost={"b": (0, 1)},
        bad_shape=["c"],
        agent_errors={"e": "e: 7/8 ranks done"},
    )  # a collection timeout, not an engine death
    jobs = [
        job("a", 4, 2),
        job("b", 5, 2),
        job("c", 6, 2),
        job("d", 3, 2),
        job("e", 2, 2),
    ]
    result = run(box, s3, jobs, batch_size=1)
    assert result.verified == ["d"]
    assert set(result.failed) == {"a", "b", "c", "e"}
    assert (
        "agent reported an error" in result.failed["e"]
        and not result.engine_died
    )
    assert (
        "ok=false" in result.failed["a"]
        and "never reported" in result.failed["b"]
    )
    assert (
        result.gates["a"]["0"] == 0.4
    )  # the failing rank's gate is still on record


def test_bad_arguments_raise_before_the_box_or_the_bucket_is_touched() -> None:
    never = raiser(AssertionError("S3 client built"))
    box = CaptureBox(FakeAws())
    one = [job("x", 3, 2)]
    for jobs, kw, match in [
        ([job("x", 3, 2), job("x", 4, 2)], {}, "x"),
        (one, {"tp": 0}, "tp"),
        (one, {"batch_size": 0}, "batch"),
        (one, {"url_ttl_s": 10}, "must exceed"),
        (one, {"mode": "summary", "tp": 1}, "mode"),
    ]:
        with pytest.raises(ValueError, match=match):
            run(box, None, jobs, factory=never, **kw)
    assert not box.batches


def verify(s3: FakeAws, j: attention.Job, mode: str | None = None) -> bool:
    """Whether ``j`` alone verifies; the answer must name it either way."""
    ok, bad = attention.verify_capture_uploads(
        s3, "b", [j], 2, mode=mode or j.mode
    )
    assert ok + bad == [j.job_id]
    return bool(ok)


def _one_more_head(a: np.ndarray) -> np.ndarray:
    return np.concatenate([a, a[:, :1]], axis=1)


def test_verify_capture_uploads_needs_every_rank_and_the_right_row_count() -> (
    None
):
    s3, jobs = FakeAws(), [job("q0", 5, 3), job("q1", 6, 2)]
    check = functools.partial(
        attention.verify_capture_uploads,
        s3,
        "b",
        jobs,
        2,
        sample=2,
        mode="mass",
    )
    for j in jobs:
        store_capture(s3, j)
    assert check() == (["q0", "q1"], [])
    del s3.objects["p/run/q1.r1.npz"]  # rank 0 alone is perfect
    assert check() == (["q0"], ["q1"])
    store_edited(s3, jobs[0], mass=lambda a: a[:, :-1])
    assert check() == ([], ["q0", "q1"])


def test_verify_capture_uploads_checks_a_rows_capture() -> None:
    s3 = FakeAws()
    j = attention.Job("q0", (1, 2, 3), (4, 5), (3, 4), "p/run/q0.npz")
    for rows, positions, good in (
        ((2, 2, 4, 5), (3, 4), True),
        ((2, 2, 4, 6), (3, 4), False),
        ((2, 4, 5), (3, 4), False),
        ((2, 2, 4, 5), (2, 4), False),
    ):
        blob = npz_bytes(
            {
                "rows": np.zeros(rows, np.float16),
                "positions": np.asarray(positions),
            }
        )
        for rank in range(2):
            npz, meta = attention.rank_keys(j.key, rank)
            s3.objects[npz], s3.objects[meta] = (
                blob,
                json.dumps({"n_tokens": 5, "bytes": len(blob)}).encode(),
            )
        assert verify(s3, j) is good, (rows, positions)


def test_verify_capture_uploads_checks_summary_arrays_and_never_crosses_modes():
    s3 = FakeAws()
    jobs = [job("a", 5, 3, "summary"), job("b", 6, 2, "summary")]
    for j in jobs:
        store_capture(s3, j)
    assert attention.verify_capture_uploads(
        s3, "b", jobs, 2, sample=2, mode="summary"
    ) == (["a", "b"], [])
    m = job("m", 5, 3)
    store_capture(s3, m)
    j = jobs[0]
    assert (
        verify(s3, j)
        and not verify(s3, j, "mass")
        and not verify(s3, m, "summary")
    )
    assert not verify(s3, m, "rows")
    # A version-3 upload has no class split; version 4 also requires the split
    # and the answer sums.
    for version, edits in (
        (
            3,
            (
                {"rows": lambda a: a + 1},
                {"sum_mass": _one_more_head},
                {"classes": lambda a: a[:-1]},
            ),
        ),
        (
            4,
            (
                {attention.SUMMARY_BY_CLASS_ARRAY: None},
                {"sum_mass_answer": None},
                {"rows_answer": None},
                {attention.SUMMARY_BY_CLASS_ARRAY: _one_more_head},
                {"rows_answer": np.asarray(4, np.int64)},
            ),
        ),
    ):
        for edit in edits:
            store_edited(s3, j, version=version, **edit)
            assert not verify(s3, j), edit
    store_capture(s3, j, version=3)
    assert verify(s3, j)


def test_a_summary_upload_without_a_capture_version_fails_that_job_only(
    caplog,
) -> None:
    s3, jobs = FakeAws(), [job("a", 5, 3, "summary"), job("b", 6, 2, "summary")]
    store_edited(s3, jobs[0], version=3, capture_version=None)
    store_capture(s3, jobs[1])
    assert attention.verify_capture_uploads(
        s3, "b", jobs, 2, sample=2, mode="summary"
    ) == (["b"], ["a"])
    assert "KeyError" in caplog.text and "capture_version" in caplog.text


# ----------------------------------------------------------------- engine death

#: The agent's wording for each way a dead vLLM answers, copied from a real
#: run's log.
ENGINE_500 = "HTTP Error 500: Internal Server Error"
ENGINE_RESET = "[Errno 104] Connection reset by peer"
ENGINE_PIPE = "<urlopen error [Errno 32] Broken pipe>"
ENGINE_REFUSED = "<urlopen error [Errno 111] Connection refused>"
UP = {"healthy": True, "container": "running", "log_tail": ""}
DOWN = {
    "healthy": False,
    "container": "exited",
    "log_tail": "EngineDeadError: step timed out",
}


def death_run(errors: dict[str, str], status: Any = None, *, hook=None):
    """Runs five jobs in batches [j1, j2, j3], [j4, j5].

    Returns the box, the result and what the hook got.

    ``status`` is the box's full status, ``DOWN`` when it is not given.
    """
    if status is None:
        status = DOWN
    s3, seen = FakeAws(), []
    box = CaptureBox(s3, agent_errors=errors, full_status=status)
    result = run(
        box,
        s3,
        [job(f"j{i}", 40 - 5 * i, 3) for i in range(1, 6)],
        batch_size=3,
        on_engine_death=lambda got: seen.append(got) or (hook and hook()),
    )
    # Every job id lands in exactly one group.
    groups = [
        *result.verified,
        *result.failed,
        *result.skipped_existing,
        *result.not_sent,
    ]
    assert sorted(groups) == ["j1", "j2", "j3", "j4", "j5"]
    return box, result, seen


def test_engine_death_stops_further_batches_and_marks_the_rest_not_sent() -> (
    None
):
    box, result, seen = death_run({"j2": ENGINE_500, "j3": ENGINE_REFUSED})
    assert list(box.sent) == ["j1", "j2", "j3"] and result.verified == ["j1"]
    # The job in flight at the death and the one the agent still tried were
    # sent: they failed.
    assert result.failed == {
        "j2": f"engine died during this job: {ENGINE_500!r}",
        "j3": f"engine already dead: {ENGINE_REFUSED!r}",
    }
    assert result.engine_died == f"j2: {ENGINE_500}"
    # The later batch was never handed over, so no URL was minted for it.
    assert result.not_sent == ["j4", "j5"]
    assert {p["Key"].split(".")[0] for p in box.s3.sent("presign")} == {
        "p/run/j1",
        "p/run/j2",
        "p/run/j3",
    }
    assert box.full_status_calls == 1 and seen == [DOWN]


@pytest.mark.parametrize(
    "errors, status, dead, asked",
    [
        *(
            ({"j3": error}, DOWN, True, 1)
            for error in (ENGINE_500, ENGINE_RESET, ENGINE_PIPE, ENGINE_REFUSED)
        ),
        # Either unhealthy signal is enough, and so is a status that cannot be
        # read.
        ({"j3": ENGINE_REFUSED}, DOWN | {"container": "running"}, True, 1),
        ({"j3": ENGINE_REFUSED}, DOWN | {"healthy": True}, True, 1),
        ({"j3": ENGINE_REFUSED}, RuntimeError("agent unreachable"), True, 1),
        # An engine error alone is not a death: the box answers that vLLM is up.
        ({"j3": ENGINE_RESET}, UP, False, 1),
        # A later job of the batch survived, a slow rank, no error: the status
        # is not even asked.
        ({"j1": ENGINE_500}, DOWN, False, 0),
        ({"j3": "j3: 7/8 ranks done"}, DOWN, False, 0),
        ({}, DOWN, False, 0),
    ],
)
def test_an_engine_death_needs_a_trailing_engine_error_and_an_unhealthy_status(
    errors, status, dead, asked
) -> None:
    box, result, seen = death_run(errors, status)
    assert (
        box.full_status_calls == asked
        and len(seen) == dead
        and len(box.batches) == (1 if dead else 2)
    )
    assert (result.engine_died is not None) is dead and result.not_sent == (
        ["j4", "j5"] if dead else []
    )
    assert set(result.failed) == set(errors)
    assert dead or not any(
        "engine died" in reason for reason in result.failed.values()
    )


def test_a_death_hook_that_raises_does_not_lose_the_result() -> None:
    _, result, seen = death_run(
        {"j3": ENGINE_REFUSED}, hook=raiser(OSError("disk full"))
    )
    assert (
        len(seen) == 1
        and result.not_sent == ["j4", "j5"]
        and result.verified == ["j1", "j2"]
    )


# ------------------------------------------------------------------ fill mode


def test_only_fill_mode_sends_a_partial_stem_and_it_skips_a_complete_one() -> (
    None
):
    s3 = FakeAws()
    part, done, fresh = job("part", 6, 3), job("done", 5, 3), job("fresh", 4, 2)
    store_capture(
        s3, part, ranks=[0]
    )  # rank 0 stored by an earlier run, rank 1 lost
    box = CaptureBox(s3, fill=True)
    result = run(box, s3, [part])
    assert not box.batches and set(result.skipped_existing) == {"part"}
    store_capture(s3, done)
    before = dict(s3.objects)
    result = run(box, s3, [part, done, fresh], fill=True)
    assert sorted(box.sent) == ["fresh", "part"]
    assert set(result.skipped_existing) == {"done"}
    # URLs for EVERY rank, existing ones included: the box answers those
    # with "exists".
    assert (
        len(box.sent["part"]["put_urls"])
        == len(box.sent["part"]["meta_put_urls"])
        == 2
    )
    assert (sorted(result.verified), result.failed) == (["fresh", "part"], {})
    assert {
        k: s3.objects[k] for k in before
    } == before  # nothing that existed was replaced
    assert attention.rank_keys(part.key, 1)[0] in s3.objects


@pytest.mark.parametrize(
    "stored, damage, needle",
    [
        ({"mode": "summary", "capture_version": 3}, None, "mode"),
        ({"capture_version": 1}, None, "capture_version"),
        # A meta without a version is version 1.
        (
            {},
            lambda s3, j: s3.objects.update(
                {attention.rank_keys(j.key, 0)[1]: b"{}"}
            ),
            "capture_version",
        ),
        ({}, lambda s3, j: set_meta(s3, j, 0, tp=4), "tp"),
        (
            {},
            lambda s3, j: s3.objects.pop(attention.rank_keys(j.key, 0)[1]),
            "meta",
        ),
        ({"ranks": [0, 2]}, None, "unexpected"),  # a key outside ranks 0..tp-1
    ],
)
def test_fill_refuses_a_stem_it_cannot_safely_complete(
    stored, damage, needle
) -> None:
    s3 = FakeAws()
    part, fresh = job("part", 6, 3), job("fresh", 4, 2)
    store_capture(s3, part, **{"ranks": [0], **stored})
    if damage:
        damage(s3, part)
    box = CaptureBox(s3)
    result = run(box, s3, [part, fresh], fill=True)
    assert list(box.sent) == ["fresh"]
    assert "part" in result.failed and needle in result.failed["part"]
    assert "fill" in result.failed["part"]
    assert not any(
        url["Key"].startswith("p/run/part.") for url in s3.sent("presign")
    )


def test_fill_completes_a_missing_meta_and_reads_a_meta_without_mode_as_mass():
    """The new meta says the npz existed.

    Rank 1's npz landed earlier and its meta did not.
    """
    s3 = FakeAws()
    part = job("part", 6, 3)
    store_capture(s3, part)
    (_, meta0), (_, meta1) = (
        attention.rank_keys(part.key, rank) for rank in range(2)
    )
    del s3.objects[meta1]
    s3.objects[meta0] = json.dumps(
        {k: v for k, v in json.loads(s3.objects[meta0]).items() if k != "mode"}
    ).encode()
    assert run(CaptureBox(s3, fill=True), s3, [part], fill=True).verified == [
        "part"
    ]
    assert json.loads(s3.objects[meta1])["npz_put"] == "existing"


@pytest.mark.parametrize("stored_version", [3, 4])
def test_fill_never_completes_a_version_3_summary_with_version_4_objects(
    stored_version,
) -> None:
    s3, j = FakeAws(), job("s7", 6, 3, "summary")
    store_capture(s3, j, ranks=[0], version=stored_version)
    reason = attention.fill_refusal(
        s3, "b", j, 2, "summary", list(attention.rank_keys(j.key, 0))
    )
    if stored_version == 4:
        assert reason is None
    else:
        assert "capture_version" in reason and "this run writes 4" in reason


def test_verification_skips_only_the_size_check_for_an_existing_npz() -> None:
    s3 = FakeAws()
    j = job("q0", 5, 3)
    store_capture(s3, j)
    npz0, meta0 = attention.rank_keys(j.key, 0)
    set_meta(s3, j, 0, bytes=json.loads(s3.objects[meta0])["bytes"] + 17)
    assert not verify(s3, j)  # a size mismatch fails the job ...
    set_meta(s3, j, 0, npz_put="existing")
    assert verify(s3, j)  # ... unless the stored npz is an earlier run's
    # Every other check still applies to that rank.
    set_meta(s3, j, 0, n_tokens=j.n_tokens + 1)
    assert not verify(s3, j)
    set_meta(s3, j, 0, n_tokens=j.n_tokens)
    good = s3.objects[npz0]
    s3.objects[npz0] = edit_npz(good, mass=lambda a: a[:, :-1])
    assert not verify(s3, j)
    del s3.objects[npz0]
    assert not verify(s3, j)
    s3.objects[npz0] = good
    assert verify(s3, j)
    set_meta(
        s3, j, 0, npz_put="new"
    )  # a different marker value is not the exemption
    assert not verify(s3, j)
