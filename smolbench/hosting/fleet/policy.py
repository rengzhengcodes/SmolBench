"""Classify a dead child's exit and bound its relaunches.

This is for every supervised run.

No import here reads the environment or touches AWS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Words of a launch that ended without a box. Excludes routine provisioning logs
# (a hunt logs "spot quota exhausted" and may launch in the next region), so
# crashes do not receive reclaim retries.
# Excludes the driver's "agent unreachable ... in a row" and "endpoint
# unreachable" deaths too: AWS is not asked there, so the box may still run and
# could stay billed through twelve relaunches. The supervisor asks AWS itself: a
# box that is gone is a reclaim without any marker.
RECLAIM_RE = re.compile(
    r"InsufficientInstanceCapacity"
    r"|MaxSpotInstanceCountExceeded"
    r"|SpotMaxPriceTooLow"
    r"|spot capacity"
    r"|capacity-not-available"
    r"|\(spot reclaimed\?\)"
    r"|VcpuLimitExceeded",
    re.IGNORECASE,
)


def classify_exit(log_tail: str, instance_present: Optional[bool]) -> str:
    """Return "reclaim" (no usable box) or "crash" for a lane's non-zero exit.

    A box that may run is billed, so its exit is a crash whatever the log says,
    and a box that is gone is a reclaim. The log decides only for a launch that
    saved no box: there a reclaim marker means that AWS gave none.

    Args:
        log_tail: Recent child-process log output.
        instance_present: Whether the box that the launch saved may still run;
            None if it saved none.
    """
    if instance_present is None:
        return "reclaim" if RECLAIM_RE.search(log_tail) else "crash"
    return "crash" if instance_present else "reclaim"


MAX_CRASH_RELAUNCHES = 2
# Bound reclaim retries: a run that keeps losing its box must end; 12 relaunches
# span about 4.0h of backoff against 9--14h tier budgets.
MAX_RECLAIM_RELAUNCHES = 12
RECLAIM_BACKOFF_BASE_SECONDS = 60
RECLAIM_BACKOFF_CAP_SECONDS = 1800

#: Verdict -> (counter attribute, cap MAX_<COUNTER>, first delay in seconds).
_RULES = {
    "reclaim": (
        "reclaim_relaunches",
        MAX_RECLAIM_RELAUNCHES,
        RECLAIM_BACKOFF_BASE_SECONDS,
    ),
    "crash": ("crash_relaunches", MAX_CRASH_RELAUNCHES, 0),
}


@dataclass(frozen=True)
class Decision:
    """Supervisor action for one non-zero exit.

    Attributes:
        delay_seconds: Seconds to wait before relaunch (0.0 relaunches at
            once), or None to halt.
        reason: Explanation without a supervisor prefix.
    """

    delay_seconds: Optional[float]
    reason: str


def count_and_decide(
    counters: Any,
    log_tail: str,
    instance_present: Optional[bool],
    rc: int | None,
) -> Decision:
    """Classify a dead child's exit, bump the matching counter, and decide.

    Increments before deciding so caps use the post-increment count. Reclaims
    back off 60, 120, 240, 480, 960, then 1800 seconds; crashes relaunch at
    once because waiting cannot fix them.

    Args:
        counters: Object with `crash_relaunches` and `reclaim_relaunches`
            attributes.
        log_tail: Recent child-process log output.
        instance_present: As for `classify_exit`.
        rc: Child-process exit status, used only in the reason.

    Returns:
        Relaunch or halt decision.
    """
    verdict = classify_exit(log_tail, instance_present)
    counter, cap, first_delay = _RULES[verdict]
    attempt = getattr(counters, counter) + 1
    setattr(counters, counter, attempt)
    if attempt > cap:
        return Decision(
            None,
            f"{verdict}ed {attempt} time(s) (last rc={rc}); "
            f"exceeded MAX_{counter.upper()}={cap}",
        )
    delay, wait = 0.0, ""
    if first_delay:
        delay = float(
            min(RECLAIM_BACKOFF_CAP_SECONDS, first_delay * 2 ** (attempt - 1))
        )
        wait = f" in {delay:.0f}s"
    return Decision(
        delay,
        f"exited rc={rc}, classified {verdict.upper()} -- "
        f"relaunch {attempt}/{cap}{wait}.",
    )
