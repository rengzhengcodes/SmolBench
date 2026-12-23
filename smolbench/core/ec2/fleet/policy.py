"""Classify a dead child's exit and bound its relaunches, for every supervised run.

No import here reads the environment or touches AWS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Excludes routine provisioning logs so crashes do not receive reclaim retries.
RECLAIM_PATTERNS: tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"InsufficientInstanceCapacity",
        r"spot quota exhausted",
        r"MaxSpotInstanceCountExceeded",
        r"SpotMaxPriceTooLow",
        r"spot capacity",
        r"capacity-not-available",
        r"spot interruption",
        r"endpoint unreachable",
    )
)


def classify_exit(log_tail: str, instance_present: bool) -> str:
    """Classify a lane's non-zero exit as a spot reclaim or a real crash.

    Treats an absent instance or a reclaim marker as reclaim; otherwise crash, avoiding abandoned
    interruptions or money-burning crash retries.

    Args:
        log_tail: Recent child-process log output.
        instance_present: Whether the lane's EC2 instance remains present.

    Returns:
        "reclaim" or "crash".
    """
    if not instance_present:
        return "reclaim"
    if any(pattern.search(log_tail) for pattern in RECLAIM_PATTERNS):
        return "reclaim"
    return "crash"


MAX_CRASH_RELAUNCHES = 2
# Bound reclaim retries: failed instance sweeps otherwise hide crashes; 12
# relaunches span about 4.0h of backoff against 9--14h tier budgets.
MAX_RECLAIM_RELAUNCHES = 12
RECLAIM_BACKOFF_BASE_SECONDS = 60
RECLAIM_BACKOFF_CAP_SECONDS = 1800

#: Verdict -> (counter attribute, cap, cap name, verb in the halt reason).
_RULES = {
    "reclaim": (
        "reclaim_relaunches",
        MAX_RECLAIM_RELAUNCHES,
        "MAX_RECLAIM_RELAUNCHES",
        "reclaimed",
    ),
    "crash": (
        "crash_relaunches",
        MAX_CRASH_RELAUNCHES,
        "MAX_CRASH_RELAUNCHES",
        "crashed",
    ),
}


@dataclass(frozen=True)
class Decision:
    """Supervisor action for one non-zero exit.

    Attributes:
        delay_seconds: Seconds to wait before relaunch (0.0 relaunches at once), or None to halt.
        reason: Explanation without a supervisor prefix.
    """

    delay_seconds: Optional[float]
    reason: str


def count_and_decide(
    counters: Any, log_tail: str, instance_present: bool, rc: int | None
) -> Decision:
    """Classify a dead child's exit, bump the matching counter, and decide.

    Increments before deciding so caps use the post-increment count. Reclaims back off 60, 120,
    240, 480, 960, then 1800 seconds; crashes relaunch at once because waiting cannot fix them.

    Args:
        counters: Object with `crash_relaunches` and `reclaim_relaunches` attributes.
        log_tail: Recent child-process log output.
        instance_present: Whether the lane's EC2 instance remains present.
        rc: Child-process exit status, used only in the reason.

    Returns:
        Relaunch or halt decision.
    """
    verdict = classify_exit(log_tail, instance_present)
    counter, cap, cap_name, verb = _RULES[verdict]
    attempt = getattr(counters, counter) + 1
    setattr(counters, counter, attempt)
    if attempt > cap:
        return Decision(
            None, f"{verb} {attempt} time(s) (last rc={rc}); exceeded {cap_name}={cap}"
        )
    delay, wait = 0.0, ""
    if verdict == "reclaim":
        delay = float(
            min(
                RECLAIM_BACKOFF_CAP_SECONDS,
                RECLAIM_BACKOFF_BASE_SECONDS * 2 ** (attempt - 1),
            )
        )
        wait = f" in {delay:.0f}s"
    return Decision(
        delay,
        f"exited rc={rc}, classified {verdict.upper()} -- relaunch {attempt}/{cap}{wait}.",
    )
