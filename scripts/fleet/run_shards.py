"""Launch direct ``run_study.py`` shard fleets.

``smolbench/hosting/fleet/shards.py`` adopts or relaunches the shards and
terminates clean-exit boxes, because direct runs have no teardown and would idle
about 30 minutes for the watchdog. Default tags stay outside fleet teardown's
scope. Launch detached (``setsid nohup ... &``) after sourcing
``notebooks/induction/keys.env``, because children inherit this environment
and ``shard_env`` only layers onto it.

    scripts/fleet/run_shards.py <config.yaml> <run-name> [--allow-fleet-prefix]

``ShardPlan`` lists the keys of a run, and ``PatternOptions`` those of its
``pattern``::

    runs:
      gemma-4-12b: {model: gemma-4-12b, count: 3, types: g6e.12xlarge,
                    regions: "us-east-2,us-west-2"}
      semicolons: {model: gemma-4-12b, count: 3, types: g6e.12xlarge,
                   regions: "us-east-2,us-west-2",
                   pattern: {experiment: induction-semicolons, sep: ";"}}
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Optional

from pydantic import Field, model_validator
from study_paths import DRIVER, REPO_ROOT, log_dir

from smolbench.common.study_config import load_study_config
from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.induction.pattern_options import (
    PATTERN_ENV,
    PUBLISHED,
    PatternOptions,
)
from smolbench.serving import provider

FLEET = load_study_config().fleet


class ShardPlan(RunModel):
    """The keys of one model's shard launch."""

    #: Spec key, e.g. ``gemma-4-12b``.
    model: str
    #: Number of shards; fixes the seed-to-shard mapping, whatever
    #: ``only_shards`` launches.
    count: int
    #: ``EC2_INSTANCE_TYPES`` for every shard, comma-separated.
    types: str
    #: ``EC2_REGIONS`` for every shard, comma-separated.
    regions: str
    #: ``INDUCTION_FORCE_RERUN``: ``all`` or ``a-b``; empty is off.
    force_rerun: str = ""
    #: ``EC2_REQUEST_TIMEOUT_SECONDS``; 0 keeps the inherited value.
    request_timeout: int = 0
    #: ``INDUCTION_PATTERN``: other periods, labels or separator, and the
    #: experiment name that they need.
    pattern: PatternOptions = PUBLISHED
    #: Base ``EC2_EXPERIMENT_TAG``; the driver derives the shard suffix. The
    #: default is the driver's own, which keeps driver and supervisor together,
    #: outside the fleet's tag prefix (see ``refuse_fleet_prefix_tag``).
    tag: str = Field(
        # An invalid pattern is not in ``run``, and is reported as such.
        default_factory=lambda run: run.get("pattern", PUBLISHED).default_tag
    )
    #: One unsharded run; needs ``count: 1`` and ``state_file``.
    no_shard: bool = False
    #: ``INDUCTION_STATE_FILE`` of a ``no_shard`` run. It names the box, so no
    #: two runs may share it.
    state_file: str = ""
    #: Shard indices to launch; null is all. Skipping empty shards keeps them
    #: from consuming vCPU quota before they exit.
    only_shards: Optional[list[int]] = Field(None, min_length=1)

    @model_validator(mode="after")
    def _check_against_each_other(self) -> ShardPlan:
        if self.no_shard and (self.count != 1 or not self.state_file):
            raise ValueError("no_shard requires count: 1 and state_file")
        if outside := [
            i for i in self.only_shards or () if not 0 <= i < self.count
        ]:
            raise ValueError(
                f"only_shards: {outside} outside 0..{self.count - 1}"
            )
        # Adoption tells the two patterns apart, so both drivers would run, and
        # the first to finish would terminate the other's box.
        if self.pattern.experiment and f"{self.tag}-".startswith(
            f"{FLEET.standalone_tag}-"
        ):
            raise ValueError(
                f"tag {self.tag!r} names the published study's boxes; leave it "
                f"out to use {self.pattern.default_tag!r}"
            )
        return self


def shard_env(plan: ShardPlan, index: int) -> dict[str, str]:
    """Build the complete child environment for shard ``index``.

    Preserves the base tag because the driver derives shard tags. Names the
    state file and the pattern so that an inherited value, or one of the
    driver's dotenv file, cannot replace them.

    Args:
        index: Zero-based shard index.
    """
    env = dict(os.environ)
    env["INDUCTION_MODELS"] = plan.model
    env[PATTERN_ENV] = plan.pattern.to_env()
    env["EC2_EXPERIMENT_TAG"] = plan.tag
    env["EC2_INSTANCE_TYPES"] = plan.types
    env["EC2_REGIONS"] = plan.regions
    if plan.request_timeout:
        env["EC2_REQUEST_TIMEOUT_SECONDS"] = str(plan.request_timeout)
    if plan.force_rerun:
        env["INDUCTION_FORCE_RERUN"] = plan.force_rerun
    if plan.no_shard:
        env["INDUCTION_STATE_FILE"] = plan.state_file
    else:
        env["INDUCTION_SHARD"] = f"{index}/{plan.count}"
        env["INDUCTION_STATE_FILE"] = state_file_for(plan, index).name
    return env


def state_file_for(plan: ShardPlan, index: int) -> Path:
    """Return shard ``index``'s EC2 state file path, anchored at the repo root.

    Shards use ``.ec2_state_<tag>-<model>-s<i>of<n>.json``, like the driver's
    own default, so plans with different tags do not share a box.

    Args:
        index: Zero-based shard index.
    """
    if plan.no_shard:
        return REPO_ROOT / plan.state_file
    # The driver reads an empty tag as the pattern's default.
    tag = plan.tag or plan.pattern.default_tag
    return (
        REPO_ROOT / f".ec2_state_{tag}-{plan.model}-s{index}of{plan.count}.json"
    )


def shard_job(plan: ShardPlan, index: int) -> provider.ShardJob:
    """Return the fleet's payload for shard ``index``.

    The payload is built with the environment as it is now. The driver takes no
    run file: ``shard_env`` selects the model, the pattern and the seeds.

    Args:
        index: Zero-based shard index.
    """
    return provider.ShardJob(
        key=(
            plan.model
            if plan.no_shard
            else f"{plan.model}-s{index}of{plan.count}"
        ),
        command=(str(provider.VENV_PYTHON), "-u", str(DRIVER)),
        env=shard_env(plan, index),
        state_file=state_file_for(plan, index),
        process_pattern="notebooks/induction/run_study.py",
        process_env={
            "INDUCTION_MODELS": plan.model,
            "INDUCTION_SHARD": (
                None if plan.no_shard else f"{index}/{plan.count}"
            ),
            # Without it, this run would adopt the published study's shard.
            PATTERN_ENV: plan.pattern.to_env() or None,
        },
        done_marker="INDUCTION STUDY RUN COMPLETE",
    )


def refuse_fleet_prefix_tag(plan: ShardPlan, allow: bool) -> None:
    """Refuse a ``tag`` whose per-shard tag falls in the fleet's blast radius.

    The per-shard tag is derived from ``tag``. Checks ``f"{plan.tag}-"`` so
    fleet teardown cannot reach shard boxes; this catches ``"scaling"`` (one
    character short of the prefix) without over-matching ``"scalingful"``.

    Args:
        allow: ``--allow-fleet-prefix`` was given for this launch.

    Raises:
        SystemExit: Unsafe derived tag without ``allow``.
    """
    if not allow and f"{plan.tag}-".startswith(FLEET.tag_prefix):
        raise SystemExit(
            f"error: tag {plan.tag!r}: shard tags become "
            f"'{plan.tag}-<model>-s<i>of<n>', which starts with the fleet's "
            f"{FLEET.tag_prefix!r} prefix -- these shard boxes would "
            "sit inside scripts/fleet/teardown.py --terminate's blast radius, "
            "so a "
            "routine fleet teardown would terminate them. Set a tag outside "
            f"that prefix (the default, {plan.pattern.default_tag!r}, "
            "already is), or "
            "pass --allow-fleet-prefix to launch anyway."
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Load the plan, build and start the shards, then supervise them.

    Returns:
        ``1`` for halted shards, else ``0``.

    Raises:
        SystemExit: Invalid run file, or tag inside the fleet's blast radius.
    """
    plan, given = run_from_argv(
        ShardPlan, argv, switches=("--allow-fleet-prefix",)
    )
    # Validate tags before any launch.
    refuse_fleet_prefix_tag(plan, allow="--allow-fleet-prefix" in given)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    selected = sorted(set(plan.only_shards or range(plan.count)))

    logs = log_dir(plan.pattern.results_name)
    # Snapshot the inherited launch environment once.
    jobs = [shard_job(plan, index) for index in selected]
    logging.info(
        "run_shards[%s]: shards %s of %d", plan.model, selected, plan.count
    )
    return 1 if provider.submit_shards("run_shards", jobs, logs) else 0


if __name__ == "__main__":
    sys.exit(main())
