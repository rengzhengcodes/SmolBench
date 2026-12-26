"""Read an instance's replies about a running attention capture.

The instance answers `/attn` and `/status`
(`hosting/payloads/ATTENTION_CAPTURE_CONTRACT.md`). `poll_attn` waits for one
capture batch to finish, `capture_job_failure` and `capture_rank_records` read
what each tensor-parallel rank reported about a job, and
`trailing_engine_errors` finds the jobs that a dead vLLM engine left unanswered.

Nothing here knows how a job is built or where its arrays are stored; that is
`smolbench.experiments.attention`.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, Optional

#: Substrings of the agent's per-job ``{"error": str(exc)}`` that mean the vLLM
#: server did not answer as a live engine. When the engine dies (a model step
#: outlasted vLLM's step timeout) the in-flight request gets ``HTTP Error 500``
#: and every later request of the batch gets a reset, a broken pipe or a refused
#: connection. A rank-collection timeout (``<job>: 3/8 ranks done``) matches
#: none of these on purpose: the engine was alive, only a rank was slow.
ENGINE_GONE_MARKERS: tuple[str, ...] = (
    "HTTP Error 500",
    "Errno 104",
    "Connection reset",
    "Errno 111",
    "Connection refused",
    "Errno 32",
    "Broken pipe",
)


def capture_rank_records(entry: Any) -> dict[str, Mapping[str, Any]]:
    """Return per-rank done-file bodies from one results entry.

    `entry` is one `status["attn"]["results"]` entry. Drops the agent's
    top-level `"error"` key and non-mapping values; returns `{}` if `entry` is
    not a mapping.
    """
    if not isinstance(entry, Mapping):
        return {}
    return {
        k: v
        for k, v in entry.items()
        if k != "error" and isinstance(v, Mapping)
    }


def capture_job_failure(entry: Any, tp: int) -> Optional[str]:
    """Return why a reported job failed, or `None` when every rank succeeded.

    Analysis concatenates ranks along the head axis, so any missing or failing
    rank invalidates the job.

    Args:
        entry: Job entry from `status["attn"]["results"]`, or `None` if
            unreported.
        tp: Tensor-parallel degree (ranks that must report).
    """
    if entry is None:
        return "the box never reported the job"
    if isinstance(entry, Mapping) and "error" in entry:
        # The agent's shape for a job whose prefill (or done-file wait) raised.
        return f"the agent reported an error: {entry["error"]!r}"
    ranks = capture_rank_records(entry)
    missing = [str(r) for r in range(tp) if str(r) not in ranks]
    if missing:
        return f"ranks {missing} of {tp} did not report"
    failed = sorted(r for r, rec in ranks.items() if not rec.get("ok"))
    if failed:
        reasons = "; ".join(f"r{r}: {ranks[r].get("error")!r}" for r in failed)
        return f"ranks {failed} reported ok=false ({reasons})"
    return None


def poll_attn(
    ec2: Any,
    state: dict[str, Any],
    *,
    poll_s: int,
    timeout_s: int,
    label: str,
) -> dict[str, Any]:
    """Return the `/status["attn"]` block once its `running` is false.

    The agent sets `running` synchronously before replying to `attn_start`, so
    no startup grace period is needed.

    Args:
        ec2: Provider object with `attn_status(state)`.
        state: Provisioned-instance state.
        poll_s: Seconds between polls. Each poll updates the box's
            `last_active`, so keep this well under the idle watchdog window.
        timeout_s: Batch ceiling in seconds, measured on `time.monotonic()`.
        label: Batch description included in the timeout message.

    Raises:
        TimeoutError: If `timeout_s` elapses while the batch is still running.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        status = ec2.attn_status(state)
        if not status.get("running"):
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"attention capture batch ({label}) did not finish "
                f"within {timeout_s}s"
            )
        time.sleep(poll_s)


def trailing_engine_errors(
    sent: Mapping[str, Any], results: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """Return `(job_id, error)` for the trailing engine-gone errors.

    Covers the longest suffix of `sent` with engine-gone errors. Walks `sent`
    in send order rather than `results`, which omits unreported jobs. Reads
    only an entry's top-level `"error"` and ignores the errors inside rank
    records.

    Args:
        sent: Batch jobs in send order (the order of the `/attn` lines).
        results: Agent results mapping.

    Returns:
        Matching trailing run in send order, or `[]` if the last sent job lacks
        an engine-gone error (including when unreported).
    """
    run: list[tuple[str, str]] = []
    for job_id in reversed(list(sent)):
        entry = results.get(job_id)
        error = entry.get("error") if isinstance(entry, Mapping) else None
        if not isinstance(error, str) or not any(
            m in error for m in ENGINE_GONE_MARKERS
        ):
            break
        run.append((job_id, error))
    run.reverse()
    return run
