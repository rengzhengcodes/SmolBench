"""List the live EC2 fleet, and terminate listed instances.

Deleting local state cannot stop billing because `lifecycle.py` recovers boxes
from their `smolbench:experiment` tags; only termination reclaims them.

Needs no AWS SDK on import because `boto3` is loaded only when a client is
created.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Optional

from smolbench.hosting import aws as _aws
from smolbench.common.study_config import load_study_config

#: Configured regions and tag prefix, shared so listing matches launched
#: instances.
FLEET = load_study_config().fleet


def fleet_rows(
    regions: Sequence[str] = FLEET.regions,
    client_factory: Optional[Callable[[str], Any]] = None,
) -> tuple[list[dict], list[str]]:
    """List every running or pending EC2 instance tagged for this fleet.

    Applies and re-checks the tag prefix so another experiment cannot leak in.
    A region whose lookup failed is logged and named in the result: its
    instances are unknown, not gone.

    Args:
        client_factory: Client factory, or None for the lazy default.

    Returns:
        Row dicts with keys `region`, `experiment_tag`, `lane`, `instance_id`,
        `instance_type`, `availability_zone`, `state`, and `age_hours` as
        `format_fleet_table` requires, and the regions that gave no answer.
    """
    rows: list[dict] = []
    unanswered: list[str] = []
    now = datetime.now(timezone.utc)
    tag_prefix = FLEET.tag_prefix
    factory = client_factory or _aws.ec2_client

    for region in regions:
        try:
            instances = _aws.live_tagged_instances(
                factory(region), f"{tag_prefix}*"
            )
        # Logged, and the loop goes on: one bad region must not hide the others.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "fleet_rows: %s describe_instances failed, skipping: %s",
                region,
                exc,
            )
            unanswered.append(region)
            continue

        for instance in instances:
            tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
            experiment_tag = tags.get("smolbench:experiment", "")
            if not experiment_tag.startswith(tag_prefix):
                continue  # Guard against a mismatched server-side filter.
            launch_time = instance.get("LaunchTime")
            age_hours = (
                (now - launch_time).total_seconds() / 3600
                if launch_time is not None
                else 0.0
            )
            rows.append(
                {
                    "region": region,
                    "experiment_tag": experiment_tag,
                    "lane": experiment_tag[len(tag_prefix) :],
                    "instance_id": instance.get("InstanceId", "?"),
                    "instance_type": instance.get("InstanceType", "?"),
                    "availability_zone": instance.get("Placement", {}).get(
                        "AvailabilityZone", "?"
                    ),
                    "state": instance.get("State", {}).get("Name", "?"),
                    "age_hours": age_hours,
                }
            )
    return rows, unanswered


def format_fleet_table(rows: Sequence[dict], unanswered: Sequence[str]) -> str:
    """Render the result of `fleet_rows` as a fixed-width text table.

    Empty rows render an explicit message so operators can distinguish them from
    a broken query, and each region without an answer is named.

    Returns:
        Fixed-width table text.
    """
    warning = (
        f"fleet_status: NO ANSWER from {", ".join(unanswered)}: instances "
        "there are not listed and may still run and bill.\n"
        if unanswered
        else ""
    )
    if not rows:
        where = "the other regions" if unanswered else "any region"
        return (
            f"fleet_status: no {FLEET.tag_prefix}* instances found in "
            f"{where}.\n{warning}"
        )

    columns = (
        "lane",
        "instance_id",
        "instance_type",
        "availability_zone",
        "state",
        "age",
        "region",
    )
    # ``fleet_rows`` guarantees every required key.
    table = [[c.upper() for c in columns]]
    table += [
        [f"{r["age_hours"]:.1f}h" if c == "age" else str(r[c]) for c in columns]
        for r in rows
    ]
    widths = [max(map(len, cells)) for cells in zip(*table)]
    table.insert(1, ["-" * width for width in widths])
    lines = ("  ".join(c.ljust(w) for c, w in zip(r, widths)) for r in table)
    return "\n".join([*lines, warning])


def terminate_fleet(
    rows: list[dict], *, client_factory: Optional[Any] = None
) -> list[dict]:
    """Terminate eligible instances and return the terminated rows.

    Skips rows whose `experiment_tag` is outside the fleet prefix: callers do
    not control the AWS tags, so each is re-checked here.

    Args:
        client_factory: Client factory, or None for the lazy boto3 client.

    Returns:
        Terminated row dicts.
    """
    factory = client_factory or _aws.ec2_client
    terminated: list[dict] = []
    for row in rows:
        tag = row.get("experiment_tag", "")
        if not tag.startswith(FLEET.tag_prefix):
            continue  # Never terminate a row outside the fleet prefix.
        client = factory(row["region"])
        client.terminate_instances(InstanceIds=[row["instance_id"]])
        terminated.append(row)
    return terminated
