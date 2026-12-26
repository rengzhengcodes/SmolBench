"""Terminate the EC2 fleet's instances.

Deleting local state cannot stop billing because `lifecycle.py` recovers boxes
from their `smolbench:experiment` tags; only termination reclaims them.
Re-checks each AWS tag before termination because callers do not control those
values.
"""

from __future__ import annotations

from typing import Any, Optional

from smolbench.hosting import aws as _aws
from smolbench.hosting.fleet import status


def terminate_fleet(
    rows: list[dict], *, client_factory: Optional[Any] = None
) -> list[dict]:
    """Terminate eligible instances and return the terminated rows.

    Skips rows whose `experiment_tag` is outside the fleet prefix.

    Args:
        client_factory: Client factory, or None for the lazy boto3 client.

    Returns:
        Terminated row dicts.
    """
    factory = client_factory or _aws.ec2_client
    terminated: list[dict] = []
    for row in rows:
        tag = row.get("experiment_tag", "")
        if not tag.startswith(status.FLEET.tag_prefix):
            continue  # Never terminate a row outside the fleet prefix.
        client = factory(row["region"])
        client.terminate_instances(InstanceIds=[row["instance_id"]])
        terminated.append(row)
    return terminated
