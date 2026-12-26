"""Provision the S3-backed replicate results bucket with ADMIN credentials.

Creates the configured bucket, blocks public access, enables versioning so
deletes are recoverable, and attaches the operator policy. Every step is
idempotent and nothing runs at import time. Denied calls exit 1 because operator
keys are EC2-only. The bucket starts empty; write to it through
``S3ResultsStore``.

A run file with ``bucket`` and ``policy_name`` provisions another private bucket
of the same shape. The policy is reused by name, so a new bucket needs its own
policy name.

Examples:
    .venv/bin/python scripts/results/provision_results_bucket.py

    .venv/bin/python scripts/results/provision_results_bucket.py \\
        scripts/results/configs/provision_results_bucket.yaml rebuttals
"""

from __future__ import annotations

import sys

from pydantic import Field, model_validator

from smolbench.io import objects
from smolbench.io.results_store import resolve_results_location
from smolbench.experiments.run_config import RunModel, run_from_argv

REGION = "us-west-2"
POLICY_NAME = "SmolbenchResultsBucketRW"
GROUP_NAME = "smolbench-ec2-operators"


class BucketRun(RunModel):
    """The bucket and policy to provision.

    The defaults are the replicate results bucket.
    """

    #: Resolved at call time so provisioning matches the store destination.
    bucket: str = Field(default_factory=lambda: resolve_results_location()[0])
    #: Managed read/write policy to create or reuse; required with another
    #: ``bucket``.
    policy_name: str = POLICY_NAME

    @model_validator(mode="after")
    def _another_bucket_has_its_own_policy(self) -> BucketRun:
        # ensure_policy reuses by name, so the new bucket would get no grant.
        if self.policy_name == POLICY_NAME and self.bucket != (
            results_bucket := resolve_results_location()[0]
        ):
            raise ValueError(
                f"bucket {self.bucket} needs its own policy_name: "
                f"{POLICY_NAME} grants access to {results_bucket} "
                "and would be reused unchanged"
            )
        return self


def main(argv: list[str] | None = None) -> int:
    """Provision the bucket and return 1 when an AWS call is denied, else 0."""
    run = run_from_argv(BucketRun, argv)
    bucket, policy_name = run.bucket, run.policy_name

    print(f"Provisioning {bucket!r} in {REGION} (policy {policy_name!r})...")
    denied = objects.provision_bucket(
        bucket, REGION, policy_name, GROUP_NAME, report=print
    )
    if denied:
        print(
            f"ACCESS DENIED on {denied}.\n"
            "The credentials in use are expired, or deliberately scoped-out: "
            f"the {GROUP_NAME!r} operator key used for day-to-day eval runs is "
            "EC2-only and cannot manage S3 or IAM. This script requires ADMIN "
            "credentials -- authenticate with an admin-scoped profile "
            "and re-run."
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
