"""Reading an instance's replies about an attention capture batch."""

from types import SimpleNamespace

import pytest

from smolbench.serving import capture


def _box(*replies: dict) -> SimpleNamespace:
    """An instance whose ``/status`` gives ``replies`` in turn.

    It raises when asked once too often.
    """
    left = iter(replies)
    return SimpleNamespace(attn_status=lambda _state: next(left))


def test_poll_attn_waits_until_the_batch_stops_running() -> None:
    done = {"running": False, "results": {"q0": {}}}
    box = _box({"running": True}, {"running": True}, done)
    assert (
        capture.poll_attn(
            box, {}, poll_s=0, timeout_s=60, label="jobs 0..0 of 1"
        )
        is done
    )


def test_poll_attn_gives_up_at_the_batch_ceiling() -> None:
    with pytest.raises(
        TimeoutError, match=r"\(jobs 0\.\.0 of 1\) did not finish within 0s"
    ):
        capture.poll_attn(
            _box({"running": True}),
            {},
            poll_s=0,
            timeout_s=0,
            label="jobs 0..0 of 1",
        )


@pytest.mark.parametrize(
    "entry, reason",
    [
        ({"0": {"ok": True}, "1": {"ok": True}}, None),
        (None, "the box never reported the job"),
        ({"error": "boom"}, "the agent reported an error: 'boom'"),
        ({"0": {"ok": True}}, "ranks ['1'] of 2 did not report"),
        (
            {"0": {"ok": True}, "1": "not a record"},
            "ranks ['1'] of 2 did not report",
        ),
        (
            {"0": {"ok": True}, "1": {"ok": False, "error": "gate"}},
            "ranks ['1'] reported ok=false (r1: 'gate')",
        ),
    ],
)
def test_a_job_succeeds_only_when_every_rank_reports_ok(entry, reason) -> None:
    assert capture.capture_job_failure(entry, 2) == reason
