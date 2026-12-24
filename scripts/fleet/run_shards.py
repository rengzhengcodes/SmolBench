"""Supervise direct ``run_study.py`` shard fleets.

Adopts or relaunches shards with the shared supervisor and terminates
clean-exit boxes, because direct runs have no teardown and would idle about
30 minutes for the watchdog. Default tags stay outside fleet teardown's
scope. Launch detached (``setsid nohup ... &``) after sourcing
``notebooks/induction/keys.env``, because children inherit this environment
and ``shard_env`` only layers onto it.

    scripts/fleet/run_shards.py <config.yaml> <run-name> [--allow-fleet-prefix]

``ShardPlan`` lists the keys of a run::

    runs:
      gemma-4-12b: {model: gemma-4-12b, count: 3, types: g6e.12xlarge, regions: "us-east-2,us-west-2"}
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, Mapping, Optional, Sequence

from pydantic import Field, model_validator
from study_paths import DRIVER, LOG_DIR

from smolbench.core import _aws
from smolbench.core.ec2.fleet.supervisor import (
    REPO_ROOT,
    VENV_PYTHON,
    ChildRun,
    Supervisor,
)
from smolbench.core.run_config import RunModel, run_from_argv
from smolbench.core.study_config import load_study_config

FLEET = load_study_config().fleet

#: Seconds between passes; policy controls relaunch delays.
POLL_SECONDS = 30
#: Stagger cold launches gently.
LAUNCH_STAGGER_SECONDS = 5


class ShardPlan(RunModel):
    """The keys of one model's shard launch."""

    #: Spec key, e.g. ``gemma-4-12b``.
    model: str
    #: Number of shards; fixes the seed-to-shard mapping, whatever ``only_shards`` launches.
    count: int
    #: ``EC2_INSTANCE_TYPES`` for every shard, comma-separated.
    types: str
    #: ``EC2_REGIONS`` for every shard, comma-separated.
    regions: str
    #: ``INDUCTION_FORCE_RERUN``: ``all`` or ``a-b``; empty is off.
    force_rerun: str = ""
    #: ``EC2_REQUEST_TIMEOUT_SECONDS``; 0 keeps the inherited value.
    request_timeout: int = 0
    #: Base ``EC2_EXPERIMENT_TAG``; the driver derives the shard suffix. The study-config
    #: default keeps driver and supervisor together, outside the fleet's tag prefix (see
    #: ``refuse_fleet_prefix_tag``).
    tag: str = FLEET.standalone_tag
    #: One unsharded run; needs ``count: 1`` and ``state_file``.
    no_shard: bool = False
    #: ``INDUCTION_STATE_FILE`` of a ``no_shard`` run.
    state_file: str = ""
    #: Shard indices to launch; null is all. Skipping empty shards keeps them from consuming
    #: vCPU quota before they exit.
    only_shards: Optional[list[int]] = Field(None, min_length=1)

    @model_validator(mode="after")
    def _check_against_each_other(self) -> ShardPlan:
        if self.no_shard and (self.count != 1 or not self.state_file):
            raise ValueError("no_shard requires count: 1 and state_file")
        if outside := [i for i in self.only_shards or () if not 0 <= i < self.count]:
            raise ValueError(f"only_shards: {outside} outside 0..{self.count - 1}")
        return self


@dataclass(kw_only=True)
class ShardRun(ChildRun):
    """One seed stride of a model's direct ``run_study.py`` run on its own box.

    A shard is launched (``proc``) or adopted (``adopted_pid``), never both.
    Adopted PID reuse can falsely report liveness.

    Attributes:
        selector: ``"i/n"`` value ``find_adoptable`` matches, or ``None`` for
            an unsharded run.
        env: Complete child environment, not a parent overlay.
    """

    command: ClassVar[Sequence[str]] = (str(VENV_PYTHON), "-u", str(DRIVER))
    # A new session prevents a supervisor-group signal from killing a paid GPU run.
    popen_options: ClassVar[Mapping[str, Any]] = {
        "cwd": str(REPO_ROOT),
        "start_new_session": True,
    }

    model: str
    selector: Optional[str]
    env: Mapping[str, str] = field(repr=False)  # holds AWS/HF credentials
    state_file: Path
    adopted_pid: Optional[int] = None

    def environment(self) -> Mapping[str, str]:
        """Return the environment captured when the shard was built."""
        return self.env

    def adopt(self) -> bool:
        """Take over this shard's live driver, if one is running."""
        self.adopted_pid = find_adoptable(self.model, self.selector)
        if self.adopted_pid is None:
            return False
        logging.info(f"{self.key}: adopted live pid {self.adopted_pid}")
        return True

    def poll(self) -> Optional[int]:
        """Return the exit status, inferring it for an adopted process.

        Adopted processes infer success from the completion line; an unreadable
        log fails, preferring a bounded relaunch to a false completed run.
        """
        if self.adopted_pid is None:
            return super().poll()
        if Path(f"/proc/{self.adopted_pid}").exists():
            return None
        return 0 if "INDUCTION STUDY RUN COMPLETE" in self.tail_chars(4000) else 1

    def exit_evidence(self) -> str:
        """Return the log's last 2,000 characters, however many lines they span."""
        return self.tail_chars(2000)

    def launch(self) -> None:
        """Start the driver; from here on this shard owns a real process handle."""
        super().launch()
        self.adopted_pid = None

    def shutdown(self) -> None:
        """Best-effort terminate the completed shard's instance via its state file.

        Uses the shard's carried file so termination targets what it launched.
        Unlinks it after success so reattach cannot latch onto a terminated
        instance ID.
        """
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
            _aws.fresh_client("ec2", state["region"]).terminate_instances(
                InstanceIds=[state["instance_id"]]
            )
            logging.info(
                f"{self.key}: terminated {state['instance_id']} ({state['region']})"
            )
            self.state_file.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 -- watchdog is the backstop
            logging.warning(f"{self.key}: box termination skipped ({exc})")


def shard_env(plan: ShardPlan, index: int) -> Dict[str, str]:
    """Build the complete child environment for shard ``index``.

    Preserves the base tag because the driver derives shard tags and state
    paths.

    Args:
        index: Zero-based shard index.
    """
    env = dict(os.environ)
    env["INDUCTION_MODELS"] = plan.model
    env["EC2_EXPERIMENT_TAG"] = plan.tag
    env["EC2_INSTANCE_TYPES"] = plan.types
    env["EC2_REGIONS"] = plan.regions
    if plan.request_timeout:
        env["EC2_REQUEST_TIMEOUT_SECONDS"] = str(plan.request_timeout)
    if plan.force_rerun:
        env["INDUCTION_FORCE_RERUN"] = plan.force_rerun
    if plan.no_shard:
        if plan.state_file:
            env["INDUCTION_STATE_FILE"] = plan.state_file
    else:
        env["INDUCTION_SHARD"] = f"{index}/{plan.count}"
    return env


def find_adoptable(model: str, shard: Optional[str]) -> Optional[int]:
    """Return the PID of a live ``run_study.py`` process for ``(model, shard)``, or ``None``.

    Matches ``INDUCTION_MODELS`` and ``INDUCTION_SHARD`` in
    ``/proc/<pid>/environ``; first match wins because launch discipline permits
    at most one per pair.
    """
    try:
        pids = subprocess.run(
            ["pgrep", "-f", "notebooks/induction/run_study.py"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
    except OSError:
        return None
    for pid in pids:
        try:
            environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError:
            continue
        kv = dict(
            e.decode(errors="replace").split("=", 1) for e in environ if b"=" in e
        )
        if kv.get("INDUCTION_MODELS") != model:
            continue
        if kv.get("INDUCTION_SHARD") != shard:
            continue
        return int(pid)
    return None


def state_file_for(plan: ShardPlan, index: int) -> Path:
    """Return shard ``index``'s EC2 state file path, anchored at the repo root.

    Shards use ``.ec2_state_induction-<model>-s<i>of<n>.json``, mirroring the
    driver's ``_LANE`` suffix, so state stays separate from fleet tags.

    Args:
        index: Zero-based shard index.
    """
    if plan.no_shard:
        return REPO_ROOT / plan.state_file
    return REPO_ROOT / f".ec2_state_induction-{plan.model}-s{index}of{plan.count}.json"


def refuse_fleet_prefix_tag(plan: ShardPlan, allow: bool) -> None:
    """Refuse a ``tag`` whose derived per-shard tag falls in the fleet's blast radius.

    Checks ``f"{plan.tag}-"`` so fleet teardown cannot reach shard boxes; this
    catches ``"scaling"`` (one character short of the prefix) without
    over-matching ``"scalingful"``.

    Args:
        allow: ``--allow-fleet-prefix`` was given for this launch.

    Raises:
        SystemExit: Unsafe derived tag without ``allow``.
    """
    if allow:
        return
    if f"{plan.tag}-".startswith(FLEET.tag_prefix):
        raise SystemExit(
            f"error: tag {plan.tag!r}: shard tags become "
            f"'{plan.tag}-<model>-s<i>of<n>', which starts with the fleet's "
            f"{FLEET.tag_prefix!r} prefix -- these shard boxes would "
            "sit inside smolbench.core.ec2.fleet.teardown --terminate's blast radius, so a "
            "routine fleet teardown would terminate them. Set a tag outside "
            "that prefix (the default, 'induction-scaling', already is), or "
            "pass --allow-fleet-prefix to launch anyway."
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Load the plan, build and start the shards, then supervise them.

    Returns:
        ``1`` for halted shards, else ``0``.

    Raises:
        SystemExit: Invalid run file, or tag inside the fleet's blast radius.
    """
    plan, given = run_from_argv(ShardPlan, argv, switches=("--allow-fleet-prefix",))
    # Validate tags before any launch.
    refuse_fleet_prefix_tag(plan, allow="--allow-fleet-prefix" in given)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    selected = sorted(set(plan.only_shards or range(plan.count)))
    if plan.only_shards:
        logging.info(
            "running %d of %d shard(s): %s (the rest are not launched, so they "
            "cannot provision no-op boxes)",
            len(selected),
            plan.count,
            selected,
        )

    # Snapshot the inherited launch environment once.
    runs = {}
    for index in selected:
        key = plan.model if plan.no_shard else f"{plan.model}-s{index}of{plan.count}"
        runs[key] = ShardRun(
            key=key,
            log_dir=LOG_DIR,
            model=plan.model,
            selector=None if plan.no_shard else f"{index}/{plan.count}",
            env=shard_env(plan, index),
            state_file=state_file_for(plan, index),
        )
    logging.info(f"run_shards[{plan.model}]: supervising {len(runs)} shard(s)")

    shards = Supervisor(
        "run_shards",
        runs,
        poll_seconds=POLL_SECONDS,
        stagger_seconds=LAUNCH_STAGGER_SECONDS,
    )
    shards.launch([key for key, run in runs.items() if not run.adopt()])
    return 1 if shards.supervise() else 0


if __name__ == "__main__":
    sys.exit(main())
