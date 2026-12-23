"""List or explicitly terminate the scaling study's EC2 fleet.

Run as `python -m smolbench.core.ec2.fleet.teardown`. Deleting local state cannot stop billing
because `lifecycle.py` recovers boxes from their `smolbench:experiment` tags; only termination
reclaims them. Re-checks each AWS tag before termination because callers do not control those
values.
"""

from __future__ import annotations

import argparse
from typing import Any, Optional

from smolbench.core.ec2.fleet import status


def terminate_fleet(
    rows: list[dict], *, client_factory: Optional[Any] = None
) -> list[dict]:
    """Terminate eligible instances and return the terminated rows.

    Skips rows whose `experiment_tag` is outside the study prefix.

    Args:
        client_factory: Client factory, or None for the lazy boto3 client.

    Returns:
        Terminated row dicts.
    """
    factory = client_factory or status._default_client_factory
    terminated: list[dict] = []
    for row in rows:
        tag = row.get("experiment_tag", "")
        if not tag.startswith(status.FLEET.tag_prefix):
            continue  # Never terminate a row outside the study prefix.
        client = factory(row["region"])
        client.terminate_instances(InstanceIds=[row["instance_id"]])
        terminated.append(row)
    return terminated


def main(argv: Optional[list[str]] = None) -> int:
    """Print the fleet table and terminate instances only when `--terminate` is passed.

    Returns:
        1 if confirmation is declined; otherwise 0.
    """
    parser = argparse.ArgumentParser(
        description="Enumerate (and, with --terminate, kill) the scaling study's EC2 fleet."
    )
    parser.add_argument(
        "--terminate",
        action="store_true",
        help="Terminate every enumerated instance. No local file is deleted.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt for --terminate.",
    )
    args = parser.parse_args(argv)

    rows = status.fleet_rows()
    print(status.format_fleet_table(rows))

    if not args.terminate:
        print(
            "(read-only listing -- pass --terminate to actually terminate these instances)"
        )
        return 0

    if not rows:
        print("Nothing to terminate.")
        return 0

    lanes = sorted(row.get("lane", "?") for row in rows)
    if not args.yes:
        answer = (
            input(f"Terminate {len(rows)} instance(s) ({', '.join(lanes)})? [y/N] ")
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            print("Aborted; nothing terminated.")
            return 1

    terminated = terminate_fleet(rows)
    print(f"Terminated {len(terminated)} instance(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
