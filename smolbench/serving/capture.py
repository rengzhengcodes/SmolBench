"""Read an instance's replies about a running attention capture.

The instance answers `/attn` and `/status` (`hosting/payloads/ATTENTION_CAPTURE_CONTRACT.md`).
`poll_attn` waits for one capture batch to finish, `capture_job_failure` and
`capture_rank_records` read what each tensor-parallel rank reported about a job, and
`trailing_engine_errors` finds the jobs that a dead vLLM engine left unanswered.

Nothing here knows how a job is built or where its arrays are stored; that is
`smolbench.experiments.attention`.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "ENGINE_GONE_MARKERS",
    "capture_job_failure",
    "capture_rank_records",
    "poll_attn",
    "trailing_engine_errors",
]

#: Substrings of the agent's per-job ``{"error": str(exc)}`` that mean the vLLM
#: server did not answer as a live engine. When the engine dies (a model step
#: outlasted vLLM's step timeout) the in-flight request gets ``HTTP Error 500``
#: and every later request of the batch gets a reset, a broken pipe or a refused
#: connection. A rank-collection timeout (``<job>: 3/8 ranks done``) matches
#: none of these on purpose: the engine was alive, only a rank was slow.
ENGINE_GONE_MARKERS: Tuple[str, ...] = (
    "HTTP Error 500",
    "Errno 104",
    "Connection reset",
    "Errno 111",
    "Connection refused",
    "Errno 32",
    "Broken pipe",
)


def capture_rank_records(entry: Any) -> Dict[str, Mapping[str, Any]]:
    """Return per-rank done-file bodies from one `status["attn"]["results"]` entry.

    Drops the agent's top-level `"error"` key and non-mapping values; returns `{}` if `entry`
    is not a mapping.
    """
    if not isinstance(entry, Mapping):
        return {}
    return {k: v for k, v in entry.items() if k != "error" and isinstance(v, Mapping)}


def capture_job_failure(entry: Any, tp: int) -> Optional[str]:
    """Return why a reported job failed, or `None` when every rank succeeded.

    Analysis concatenates ranks along the head axis, so any missing or failing rank invalidates
    the job.

    Args:
        entry: Job entry from `status["attn"]["results"]`, or `None` if unreported.
        tp: Tensor-parallel degree (ranks that must report).

    Returns:
        Human-readable failure reason, or `None` if all ranks succeeded.
    """
    if entry is None:
        return "the box never reported the job"
    if isinstance(entry, Mapping) and "error" in entry:
        # The agent's shape for a job whose prefill (or done-file wait) raised.
        return f"the agent reported an error: {entry['error']!r}"
    ranks = capture_rank_records(entry)
    missing = [str(r) for r in range(tp) if str(r) not in ranks]
    if missing:
        return f"ranks {missing} of {tp} did not report"
    failed = sorted(r for r, rec in ranks.items() if not rec.get("ok"))
    if failed:
        reasons = "; ".join(f"r{r}: {ranks[r].get('error')!r}" for r in failed)
        return f"ranks {failed} reported ok=false ({reasons})"
    return None


def poll_attn(
    ec2: Any,
    state: Dict[str, Any],
    *,
    poll_s: int,
    timeout_s: int,
    label: str,
) -> Dict[str, Any]:
    """Poll `/status["attn"]` until `running` is false and return the final status block.

    The agent sets `running` synchronously before replying to `attn_start`, so no startup
    grace period is needed.

    Args:
        ec2: Provider object with `attn_status(state)`.
        state: Provisioned-instance state.
        poll_s: Seconds between polls. Each poll updates the box's `last_active`, so keep this
            well under the idle watchdog window.
        timeout_s: Batch ceiling in seconds, measured on `time.monotonic()`.
        label: Batch description included in the timeout message.

    Returns:
        Final `attn` status block with `running` false.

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
                f"attention capture batch ({label}) did not finish within {timeout_s}s"
            )
        time.sleep(poll_s)


def _engine_gone_error(entry: Any) -> Optional[str]:
    """Return the top-level `"error"` if it matches `ENGINE_GONE_MARKERS`, else `None`.

    Ignores per-rank errors inside rank records.
    """
    if not isinstance(entry, Mapping):
        return None
    error = entry.get("error")
    if isinstance(error, str) and any(marker in error for marker in ENGINE_GONE_MARKERS):
        return error
    return None


def trailing_engine_errors(
    sent: Mapping[str, Any], results: Mapping[str, Any]
) -> List[Tuple[str, str]]:
    """Return `(job_id, error)` for the longest suffix of `sent` with engine-gone errors.

    Walks `sent` in send order rather than `results`, which omits unreported jobs.

    Args:
        sent: Batch jobs in send order (the order of the `/attn` lines).
        results: Agent results mapping.

    Returns:
        Matching trailing run in send order, or `[]` if the last sent job lacks an
        engine-gone error (including when unreported).
    """
    run: List[Tuple[str, str]] = []
    for job_id in reversed(list(sent)):
        error = _engine_gone_error(results.get(job_id))
        if error is None:
            break
        run.append((job_id, error))
    run.reverse()
    return run
