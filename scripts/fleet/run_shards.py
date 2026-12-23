"""Supervise direct ``run_study.py`` shard fleets.

Adopts or relaunches shards with the shared supervisor and terminates
clean-exit boxes, because direct runs have no teardown and would idle about
30 minutes for the watchdog. Default tags stay outside fleet teardown's
scope. Launch detached (``setsid nohup ... &``) after sourcing
``notebooks/induction/keys.env``, because children inherit this environment
and ``shard_env`` only layers onto it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, Mapping, Optional, Sequence

from study_paths import DRIVER, LOG_DIR

from smolbench.core import _aws
from smolbench.core.ec2.fleet.supervisor import (
    REPO_ROOT,
    VENV_PYTHON,
    ChildRun,
    Supervisor,
)
from smolbench.core.study_config import load_study_config

FLEET = load_study_config().fleet

#: Seconds between passes; policy controls relaunch delays.
POLL_SECONDS = 30
#: Stagger cold launches gently.
LAUNCH_STAGGER_SECONDS = 5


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


def shard_env(args: argparse.Namespace, index: int) -> Dict[str, str]:
    """Build the complete child environment for shard ``index``.

    Preserves the base tag because the driver derives shard tags and state
    paths.

    Args:
        index: Zero-based shard index.
    """
    env = dict(os.environ)
    env["INDUCTION_MODELS"] = args.model
    env["EC2_EXPERIMENT_TAG"] = args.tag
    env["EC2_INSTANCE_TYPES"] = args.types
    env["EC2_REGIONS"] = args.regions
    if args.request_timeout:
        env["EC2_REQUEST_TIMEOUT_SECONDS"] = str(args.request_timeout)
    if args.force_rerun:
        env["INDUCTION_FORCE_RERUN"] = args.force_rerun
    if args.no_shard:
        if args.state_file:
            env["INDUCTION_STATE_FILE"] = args.state_file
    else:
        env["INDUCTION_SHARD"] = f"{index}/{args.count}"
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


def state_file_for(args: argparse.Namespace, index: int) -> Path:
    """Return shard ``index``'s EC2 state file path, anchored at the repo root.

    Shards use ``.ec2_state_induction-<model>-s<i>of<n>.json``, mirroring the
    driver's ``_LANE`` suffix, so state stays separate from fleet tags.

    Args:
        index: Zero-based shard index.
    """
    if args.no_shard:
        return REPO_ROOT / args.state_file
    return REPO_ROOT / f".ec2_state_induction-{args.model}-s{index}of{args.count}.json"


def build_parser() -> argparse.ArgumentParser:
    """Build this script's CLI parser."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", required=True, help="Spec key, e.g. gemma-4-12b.")
    parser.add_argument("--count", type=int, required=True, help="Number of shards.")
    parser.add_argument(
        "--force-rerun",
        default="",
        help="INDUCTION_FORCE_RERUN value ('all' or 'a-b'; empty = off).",
    )
    parser.add_argument(
        "--types", required=True, help="EC2_INSTANCE_TYPES for every shard."
    )
    parser.add_argument("--regions", required=True, help="EC2_REGIONS for every shard.")
    parser.add_argument(
        "--request-timeout",
        type=int,
        default=0,
        help="EC2_REQUEST_TIMEOUT_SECONDS override.",
    )
    parser.add_argument(
        # Use the study-config tag so driver and supervisor cannot drift.
        "--tag",
        default=FLEET.standalone_tag,
        help="Base EC2_EXPERIMENT_TAG (shard suffix is derived by the driver). "
        "Defaults to the committed study config's [fleet].standalone_tag, "
        "which sits deliberately outside the fleet's tag prefix -- see "
        "refuse_fleet_prefix_tag -- so smolbench.core.ec2.fleet.teardown --terminate "
        "cannot reach these shard boxes.",
    )
    parser.add_argument(
        "--no-shard",
        action="store_true",
        help="Single unsharded run (requires --state-file; --count must be 1).",
    )
    parser.add_argument(
        "--state-file", default="", help="INDUCTION_STATE_FILE for --no-shard runs."
    )
    parser.add_argument(
        "--allow-fleet-prefix",
        action="store_true",
        help="Allow --tag to fall inside the fleet's 'scaling-' tag prefix "
        "anyway. See refuse_fleet_prefix_tag for the blast-radius reason "
        "this is refused by default.",
    )
    # Skip empty shards so they do not consume vCPU quota before exiting;
    # --count still fixes seed-to-shard mapping, and this only skips their launch.
    parser.add_argument(
        "--only-shards",
        default="",
        help="Comma-separated shard indices to run (default: all). "
        "--count still defines the seed->shard mapping.",
    )
    return parser


def refuse_fleet_prefix_tag(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    """Refuse a ``--tag`` whose derived per-shard tag falls in the fleet's blast radius.

    Checks ``f"{args.tag}-"`` so fleet teardown cannot reach shard boxes; this
    catches ``"scaling"`` (one character short of the prefix) without
    over-matching ``"scalingful"``.

    Raises:
        SystemExit: Unsafe derived tag without ``--allow-fleet-prefix``.
    """
    if args.allow_fleet_prefix:
        return
    if f"{args.tag}-".startswith(FLEET.tag_prefix):
        parser.error(
            f"--tag {args.tag!r}: shard tags become "
            f"'{args.tag}-<model>-s<i>of<n>', which starts with the fleet's "
            f"{FLEET.tag_prefix!r} prefix -- these shard boxes would "
            "sit inside smolbench.core.ec2.fleet.teardown --terminate's blast radius, so a "
            "routine fleet teardown would terminate them. Pass a --tag outside "
            "that prefix (the default, 'induction-scaling', already is), or "
            "pass --allow-fleet-prefix to launch anyway."
        )


def main() -> int:
    """Parse the command line, build and start the shards, then supervise them.

    Returns:
        ``1`` for halted shards, else ``0``.

    Raises:
        SystemExit: Invalid ``--no-shard`` combination, out-of-range
            ``--only-shards`` index, or tag inside the fleet's blast radius.
    """
    parser = build_parser()
    args = parser.parse_args()
    if args.no_shard and (args.count != 1 or not args.state_file):
        parser.error("--no-shard requires --count 1 and --state-file")
    # Validate tags before any launch.
    refuse_fleet_prefix_tag(parser, args)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    selected = (
        sorted({int(i) for i in args.only_shards.split(",") if i.strip() != ""})
        if args.only_shards
        else list(range(args.count))
    )
    out_of_range = [i for i in selected if not 0 <= i < args.count]
    if out_of_range:
        parser.error(f"--only-shards {out_of_range} outside 0..{args.count - 1}")
    if args.only_shards:
        logging.info(
            "running %d of %d shard(s): %s (the rest are not launched, so they "
            "cannot provision no-op boxes)",
            len(selected),
            args.count,
            selected,
        )

    # Snapshot the inherited launch environment once.
    runs = {}
    for index in selected:
        key = args.model if args.no_shard else f"{args.model}-s{index}of{args.count}"
        runs[key] = ShardRun(
            key=key,
            log_dir=LOG_DIR,
            model=args.model,
            selector=None if args.no_shard else f"{index}/{args.count}",
            env=shard_env(args, index),
            state_file=state_file_for(args, index),
        )
    logging.info(f"run_shards[{args.model}]: supervising {len(runs)} shard(s)")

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
