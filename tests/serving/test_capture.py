"""Reading an instance's replies about an attention capture batch."""

from types import SimpleNamespace

import pytest

from smolbench.serving import capture


def _box(*replies: dict) -> SimpleNamespace:
    """An instance whose ``/status`` gives ``replies`` in turn, then raises."""
    left = iter(replies)
    return SimpleNamespace(attn_status=lambda _state: next(left))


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
