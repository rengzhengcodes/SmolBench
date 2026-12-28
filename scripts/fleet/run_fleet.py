"""Launch the 21 EC2 lanes of the family-ladder scaling study.

This entry point chooses the lanes, warms their inputs, and judges whether each
one thinks; ``smolbench/hosting/fleet/lanes.py`` launches and supervises them,
and holds tiers B/C behind the family gate to limit image risk. Each lane's box
shuts down after a successful induction exit, with no post-run results sync. An
ungated launch can bill 21 spot instances at once.

    scripts/fleet/run_fleet.py [<config.yaml> [<run-name>]] [--dry-run] \\
        [--no-gate]

``FleetPlan`` lists the keys of a run file; with no file, all 21 lanes run on
the published pattern.
``--dry-run`` prints the launch plan (tier, command, full environment per lane
with credentials masked) and exits: it launches no subprocess, makes no AWS call
and skips ``preflight``, so it proves the wiring and not that the lanes will
start. ``--no-gate`` launches tiers B/C immediately after tiers D/A.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import Field

# Never call logging.basicConfig here: the driver, which lane_env imports, calls
# it, and the first handler wins. Importing lifecycle here would freeze its
# ``EC2_*`` constants before lane_env has loaded the dotenv file.
import lane_env
import study_paths

from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.induction.pattern_options import PUBLISHED, PatternOptions
from smolbench.io.results_store import ReplicateAddress, resolve_store
from smolbench.serving import provider

# 0.5 separates failed 0–11% toggles from working 78–100% protocols without a
# 0.9 threshold misfiring on one or two direct answers among only 9 intens
# marks.
COT_MIN_FRACTION = 0.5
#: Longer responses carry reasoning because quiz answers are bare integers.
COT_CONTENT_REASONING_MIN_CHARS = 200

GATE_MODELS = ("gemma-4-e2b", "nemotron-3-nano-4b", "ministral-3-3b")
#: Launch order of the tiers that do not wait for the gate; tier D is the
#: scarcest capacity.
FIRST_TIERS = ("D", "A")
GATED_TIERS = ("B", "C")


def reasoning_fraction(store: Any, lane: lane_env.Lane) -> Optional[float]:
    """Measure the lane's first-seed intens marks with reasoning evidence.

    Long responses cover protocols that put chains outside reasoning markup.
    Only intens checks toggle wiring; an all-arms pool would halt lanes that
    collapse on the long extens listing that the study measures.

    Returns:
        Fraction of marks with reasoning evidence, or ``None`` if no marks
        landed.
    """
    addr = ReplicateAddress(
        tag=lane.tag,
        info="intens",
        seed=lane_env.run_study.BASE_SEED,
        model=lane.key,
    )
    marks = store.load_marks(addr).marks if store.exists(addr) else ()
    if not marks:
        return None
    return sum(
        1
        for mark in marks
        if mark.reasoning
        or len(mark.response or "") > COT_CONTENT_REASONING_MIN_CHARS
    ) / len(marks)


def build_results_store(pattern: PatternOptions) -> Any:
    """Build the store that the lanes write to; separate for test fakes."""
    return resolve_store(study_paths.results_dir(pattern.results_name))


def preflight(lanes: Sequence[lane_env.Lane]) -> None:
    """Warm tokenizers and derive completion budgets before provisioning.

    Raises:
        SystemExit: Names every failed lane before any subprocess is launched.
    """
    run_study = lane_env.run_study
    failures = []
    for lane in lanes:
        try:
            run_study.completion_budget(
                lane.key, run_study.STUDY.all_seeds, pattern=lane.pattern
            )
        # SystemExit isn't an Exception; both are collected. Any failure is
        # recorded for its lane, and the other lanes are still checked.
        except (  # pylint: disable=broad-exception-caught
            Exception,
            SystemExit,
        ) as exc:
            failures.append(f"{lane.key}: {type(exc).__name__}: {exc}")
    if failures:
        raise SystemExit(
            f"run_fleet: preflight failed for {len(failures)} lane(s); "
            "aborting before any subprocess is launched "
            "(no billing box was ever touched):\n" + "\n".join(failures)
        )
    logging.info("run_fleet: preflight OK for %s lane(s).", len(lanes))


def check_cot(
    keys: Sequence[str], *, pattern: PatternOptions = PUBLISHED
) -> dict[str, Optional[str]]:
    """Judge whether each lane with a landed replicate thinks.

    Args:
        pattern: The lanes' pattern, which names the experiment to read.

    Returns:
        The halt reason, or ``None`` for a lane at or above the minimum
        fraction. A lane with no marks yet, or whose results could not be read,
        is left out.
    """
    try:
        store = build_results_store(pattern)  # once per tick, not once per lane
    # Must not crash the monitor: the failure is logged, and the fleet's loop
    # goes on supervising paid boxes.
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logging.warning(
            "run_fleet: reasoning_fraction store unavailable: %s", exc
        )
        return {}
    verdicts: dict[str, Optional[str]] = {}
    for key in keys:
        try:
            fraction = reasoning_fraction(store, lane_env.LANES[key])
        # Must not crash the monitor: the failure is logged, and the other
        # lanes are still judged.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "run_fleet[%s]: reasoning_fraction check failed: %s", key, exc
            )
            continue
        if fraction is None:
            continue  # nothing landed yet -- check again next tick
        # Silently non-thinking data is worse than no data.
        verdicts[key] = (
            f"CoT-ON check failed: {fraction:.1%} < {COT_MIN_FRACTION:.0%}"
            if fraction < COT_MIN_FRACTION
            else None
        )
    return verdicts


class FleetPlan(RunModel):
    """The keys of a fleet launch."""

    #: Spec keys to run; launched in ``lane_env.LANES`` order.
    lanes: list[Literal[tuple(lane_env.LANES)]] = Field(
        list(lane_env.LANES), min_length=1
    )
    #: Other periods, labels or separator for every lane, and the experiment
    #: name that they need.
    pattern: PatternOptions = PUBLISHED
    #: Folder of the per-lane logs and the state file; null is
    #: ``study_paths.log_dir`` of the experiment. Another experiment's folder
    #: would mark its finished lanes as done here.
    log_dir: Optional[str] = None


def _print_dry_run_plan(lanes: dict[str, lane_env.Lane]) -> None:
    """Print each lane's induction command and following shutdown command.

    Skips live checks so dry runs make no network calls.
    """
    print(f"run_fleet DRY RUN -- {len(lanes)} lane(s) selected\n")
    print(
        "NOTE: WIRING preview only -- preflight and the image-digest check run "
        "on the live path.\n"
    )
    for key, lane in lanes.items():
        job = lane_env.lane_job(lane)
        print(f"=== {key} (tier {job.tier}, budget {job.budget_hours}h) ===")
        print(f"  [{job.label}] command: {" ".join(job.command)}")
        print(f"  [{job.label}] env:")
        for env_key, env_val in sorted(job.env.items()):
            if env_val and env_key in lane_env.CREDENTIAL_ENV:
                env_val = "<set, not shown>"
            print(f"        {env_key}={env_val}")
        print(
            f"  [shutdown] command (after a successful {job.label} exit): "
            f"{" ".join(job.shutdown_command)}"
        )
        print()


def main(argv: Optional[list[str]] = None) -> int:
    """Load the plan, then print the dry-run plan or launch the fleet live.

    Returns:
        ``0`` when all lanes reach a terminal state; individual lanes may still
        be halted as the printed summary reports.
    """
    plan, given = run_from_argv(
        FleetPlan, argv, switches=("--dry-run", "--no-gate")
    )
    lanes = {
        key: dataclasses.replace(lane, pattern=plan.pattern)
        for key, lane in lane_env.LANES.items()
        if key in plan.lanes
    }

    if "--dry-run" in given:
        _print_dry_run_plan(lanes)
        return 0

    log_dir = (
        Path(plan.log_dir).resolve()
        if plan.log_dir
        else study_paths.log_dir(plan.pattern.results_name)
    )

    preflight(list(lanes.values()))
    logging.info("run_fleet: launching against %s.", lane_env.FLEET_IMAGE)
    fleet = provider.LaneFleet(
        "run_fleet",
        [lane_env.lane_job(lane) for lane in lanes.values()],
        log_dir,
        first_tiers=FIRST_TIERS,
        gated_tiers=GATED_TIERS,
        gate_keys=GATE_MODELS,
        check=functools.partial(check_cot, pattern=plan.pattern),
    )
    fleet.run(gate="--no-gate" not in given)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
