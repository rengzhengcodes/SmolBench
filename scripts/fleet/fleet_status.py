"""List the scaling study's live EC2 fleet without changing it.

Needs no AWS SDK on import because `boto3` is loaded only when a client is created.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence

from smolbench.evals.study_config import load_study_config

#: Configured regions and tag prefix, shared so listing matches launched instances.
FLEET = load_study_config().fleet


def _default_client_factory(region: str) -> Any:
    """Build an EC2 client lazily for `region`."""
    import boto3

    return boto3.client("ec2", region_name=region)


def fleet_rows(
    regions: Sequence[str] = FLEET.regions,
    tag_prefix: str = FLEET.tag_prefix,
    client_factory: Optional[Callable[[str], Any]] = None,
) -> list[dict]:
    """List every running or pending EC2 instance tagged for this study.

    Applies and re-checks the tag prefix so another experiment cannot leak in. Failed regions are
    logged and skipped.

    Args:
        client_factory: Client factory, or None for the lazy default.

    Returns:
        Row dicts with keys `region`, `experiment_tag`, `lane`, `instance_id`, `instance_type`,
        `availability_zone`, `state`, `launch_time`, and `age_hours` as `format_fleet_table`
        requires.
    """
    rows: list[dict] = []
    now = datetime.now(timezone.utc)
    factory = client_factory or _default_client_factory

    for region in regions:
        try:
            client = factory(region)
            response = client.describe_instances(
                Filters=[
                    {"Name": "tag:smolbench:experiment", "Values": [f"{tag_prefix}*"]},
                    {"Name": "instance-state-name", "Values": ["running", "pending"]},
                ]
            )
        except Exception as exc:  # noqa: BLE001 -- one bad region must not hide others
            logging.warning(
                f"fleet_rows: {region} describe_instances failed, skipping: {exc}"
            )
            continue

        for reservation in response.get("Reservations", []):
            for instance in reservation.get("Instances", []):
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
                        "launch_time": launch_time,
                        "age_hours": age_hours,
                    }
                )
    return rows


def format_fleet_table(rows: Sequence[dict]) -> str:
    """Render `rows` from `fleet_rows` as a fixed-width text table.

    Empty rows render an explicit message so operators can distinguish them from a broken query.

    Returns:
        Fixed-width table text.
    """
    if not rows:
        return f"fleet_status: no {FLEET.tag_prefix}* instances found in any region.\n"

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
    formatted_rows = [
        {c: f"{row['age_hours']:.1f}h" if c == "age" else str(row[c]) for c in columns}
        for row in rows
    ]

    widths = {
        c: max([len(c), *(len(row[c]) for row in formatted_rows)]) for c in columns
    }
    return (
        "\n".join(
            [
                "  ".join(c.upper().ljust(widths[c]) for c in columns),
                "  ".join("-" * widths[c] for c in columns),
                *(
                    "  ".join(formatted[c].ljust(widths[c]) for c in columns)
                    for formatted in formatted_rows
                ),
            ]
        )
        + "\n"
    )


def main(argv: Optional[list[str]] = None) -> int:
    """Print the live fleet table; accepts no flags and always returns 0."""
    parser = argparse.ArgumentParser(
        description="Read-only listing of the scaling study's live EC2 fleet."
    )
    parser.parse_args(argv)
    print(format_fleet_table(fleet_rows()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
