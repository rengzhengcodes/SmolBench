"""21-lane EC2 fleet supervisor for the family-ladder scaling study.

This entry point adds lanes to the shared ``Supervisor``: the family
gate, which limits image risk before tiers B/C, the CoT check, the live-instance
sweep and the persisted state, which stops a replacement supervisor from
re-granting 21 billing boxes fresh relaunch budgets. Each lane's box shuts down
after a successful induction exit, with no post-run results sync.
An ungated launch can bill 21 spot instances at once.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Optional, Sequence

# Never call logging.basicConfig here: lane_env must configure it before importing
# the driver, whose first handler wins. Importing lifecycle here would freeze its
# ``EC2_*`` constants before lane_env has loaded the dotenv file.
import lane_env
from study_paths import LOG_DIR

from smolbench.core.ec2.fleet import status, supervisor
from smolbench.core.results_store import ReplicateAddress, resolve_store

# Match ec2's ready line, not its earlier in-flight line.
SERVE_HEALTHY_RE = re.compile(r"serve_model: '.+?' is up at http://\S+")

# 0.5 separates failed 0–11% toggles from working 78–100% protocols without a
# 0.9 threshold misfiring on one or two direct answers among only 9 intens marks.
COT_MIN_FRACTION = 0.5
#: Longer responses carry reasoning because quiz answers are bare integers.
COT_CONTENT_REASONING_MIN_CHARS = 200

GATE_MODELS = ("gemma-4-e2b", "nemotron-3-nano-4b", "ministral-3-3b")
LAUNCH_STAGGER_SECONDS = 30
MONITOR_INTERVAL_SECONDS = 60
DESCRIBE_EVERY_N_TICKS = 5

FLEET_STATE_FILENAME = "fleet_state.json"


def reasoning_fraction(store: Any, lane: lane_env.Lane) -> Optional[float]:
    """Measure the lane's first-seed intens marks with reasoning evidence.

    Long responses cover protocols that put chains outside reasoning markup. Only
    intens checks toggle wiring; an all-arms pool would halt lanes that collapse
    on the long extens listing that the study measures.

    Returns:
        Fraction of marks with reasoning evidence, or ``None`` if no marks landed.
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
        if mark.reasoning or len(mark.response or "") > COT_CONTENT_REASONING_MIN_CHARS
    ) / len(marks)


def build_results_store() -> Any:
    """Build the production results store; kept separate for test fakes."""
    return resolve_store(lane_env.run_study.EXPERIMENT.results_dir)


def preflight(lanes: Sequence[lane_env.Lane]) -> None:
    """Warm tokenizers and derive completion budgets before provisioning.

    Raises:
        SystemExit: Names every failed lane before any subprocess is launched.
    """
    run_study = lane_env.run_study
    seeds = range(run_study.BASE_SEED, run_study.BASE_SEED + run_study.N_REPLICATES)
    failures = []
    for lane in lanes:
        try:
            run_study.completion_budget(lane.key, seeds)
        # SystemExit isn't an Exception; both are collected.
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            failures.append(f"{lane.key}: {type(exc).__name__}: {exc}")
    if failures:
        raise SystemExit(
            f"run_fleet: preflight failed for {len(failures)} lane(s); aborting before any "
            "subprocess is launched (no billing box was ever touched):\n"
            + "\n".join(failures)
        )
    logging.info(f"run_fleet: preflight OK for {len(lanes)} lane(s).")


@dataclass(kw_only=True)
class LaneRun(supervisor.ChildRun):
    """One lane: a model served on one box of its own."""

    command: ClassVar[Sequence[str]] = lane_env.INDUCTION_CMD

    lane: lane_env.Lane
    #: ``time.monotonic()`` of the first launch, preserving the cumulative budget alert.
    lane_started_at: Optional[float] = None
    cot_checked: bool = False
    #: Latched healthy-serve result avoids later I/O.
    gate_passed: bool = False

    def environment(self) -> dict[str, str]:
        """Return the lane's isolated environment."""
        return lane_env.lane_env(self.lane)

    def launch(self) -> None:
        """Start the driver and stamp the lane's first launch."""
        super().launch()
        if self.lane_started_at is None:
            self.lane_started_at = time.monotonic()

    def shutdown(self) -> None:
        """Shut the lane's instance down through its own environment."""
        subprocess.run(lane_env.SHUTDOWN_CMD, env=self.environment(), check=False)

    def serve_healthy(self) -> bool:
        """Return whether the lane log ever held the healthy-serve line, and latch it."""
        if not self.gate_passed:
            try:
                text = self.log.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return False
            self.gate_passed = SERVE_HEALTHY_RE.search(text) is not None
        return self.gate_passed


#: The `LaneRun` fields kept in the state file, under the same names.
PERSISTED = (
    "crash_relaunches",
    "reclaim_relaunches",
    "cot_checked",
    "gate_passed",
    "halted",
    "halt_reason",
    "done",
)
#: Monotonic fields, stored as epoch seconds under an ``_epoch`` suffix because
#: the monotonic origin differs in every process.
PERSISTED_CLOCKS = ("lane_started_at", "pending_relaunch_at")


def _shifted(moment: Optional[float], seconds: float) -> Optional[float]:
    """Move a clock reading between time frames; an unset one stays None."""
    return None if moment is None else moment + seconds


class LaneFleet(supervisor.Supervisor):
    """The supervised lanes, with their gate, checks and persisted state."""

    runs: dict[str, LaneRun]

    def __init__(self, lanes: dict[str, lane_env.Lane], log_dir: Path) -> None:
        super().__init__(
            "run_fleet",
            {
                key: LaneRun(key=key, log_dir=log_dir, lane=lane)
                for key, lane in lanes.items()
            },
            poll_seconds=MONITOR_INTERVAL_SECONDS,
            stagger_seconds=LAUNCH_STAGGER_SECONDS,
        )
        # The same --log-dir resumes a supervisor; a different one starts fresh.
        self.state_path = log_dir / FLEET_STATE_FILENAME
        #: Lanes in the last successful sweep. None until a sweep has found any:
        #: an empty first sweep is unknown, not gone, or every lane would get
        #: reclaim retries before a single box had been described.
        self.seen: Optional[set[str]] = None

    def save(self) -> None:
        """Atomically save resumable lane state, so readers never see a torn file."""
        to_epoch = time.time() - time.monotonic()
        lanes = {
            key: {name: getattr(run, name) for name in PERSISTED}
            | {
                f"{name}_epoch": _shifted(getattr(run, name), to_epoch)
                for name in PERSISTED_CLOCKS
            }
            for key, run in self.runs.items()
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(
            json.dumps({"lanes": lanes}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.state_path)

    def load(self) -> int:
        """Restore persisted lane state in place and return the resumed lane count.

        Fields this version does not know are ignored.

        Raises:
            ValueError: Names the file and remedy if unreadable or incomplete,
                because silently resetting 21 lanes would re-grant burned relaunch
                budgets.
        """
        path = self.state_path
        if not path.exists():
            logging.info(f"run_fleet: no supervisor state file at {path}; first run.")
            return 0
        to_monotonic = time.monotonic() - time.time()
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))["lanes"]
            if not isinstance(stored, dict):
                raise TypeError("'lanes' is not an object")
            resumed = {
                key: {name: stored[key][name] for name in PERSISTED}
                | {
                    name: _shifted(stored[key][f"{name}_epoch"], to_monotonic)
                    for name in PERSISTED_CLOCKS
                }
                for key in self.runs
                if key in stored
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                f"run_fleet: cannot resume from the supervisor state file {path} "
                f"({type(exc).__name__}: {exc}). Delete it to start fresh (every "
                "lane's counters restart from zero)."
            ) from exc
        for key, state in resumed.items():
            for name, value in state.items():
                setattr(self.runs[key], name, value)
        halted = [key for key in resumed if self.runs[key].halted]
        logging.info(
            f"run_fleet: resumed {len(resumed)} lane(s) from {path}; starting clean: "
            f"{sorted(set(self.runs) - set(resumed)) or 'none'}; in the file but not "
            f"selected: {sorted(set(stored) - set(self.runs)) or 'none'}; already halted "
            f"and not relaunched: {halted or 'none'} (delete the file to retry them)."
        )
        return len(resumed)

    def present(self, key: str) -> bool:
        """Return presence, treating a never-sighted fleet as unknown and present."""
        return self.seen is None or key in self.seen

    def sweep(self) -> None:
        """Refresh presence; a failed describe sweep leaves it unchanged."""
        try:
            swept = {row["lane"] for row in status.fleet_rows()}
        except (
            Exception
        ) as exc:  # noqa: BLE001 -- one bad sweep must not crash the monitor
            logging.warning(
                f"run_fleet: describe_instances sweep failed this tick: {exc}"
            )
            return
        if swept or self.seen is not None:
            self.seen = swept

    def print_status(self) -> None:
        """Print one line per lane, and its alerts."""
        print(
            f"\n=== fleet tick {self.ticks} ({time.strftime('%Y-%m-%d %H:%M:%S')}) ==="
        )
        for key, run in sorted(self.runs.items()):
            state = "halted" if run.halted else "done" if run.done else "induction"
            print(
                f"{key:<28} status={state:<10} alive={str(run.alive):<5} "
                f"last: {run.tail(1)[-120:]}"
            )
            if not run.terminal and run.poll():
                print(f"ALERT [{key}]: process exited non-zero (rc={run.poll()}).")
            if run.alive and not self.present(key):
                print(
                    f"ALERT [{key}]: subprocess is still running but its instance is "
                    "gone or shutting down."
                )
            if run.lane_started_at is not None:
                age_hours = (time.monotonic() - run.lane_started_at) / 3600
                budget = 2 * run.lane.tier.budget_hours
                if age_hours > budget:
                    print(
                        f"ALERT [{key}]: wall clock {age_hours:.1f}h exceeds 2x budget "
                        f"({budget}h)."
                    )

    def check_cot(self) -> None:
        """Check CoT once per lane and halt below the minimum fraction."""
        pending = [r for r in self.runs.values() if not (r.cot_checked or r.terminal)]
        if not pending:
            return
        try:
            store = build_results_store()  # once per tick, not once per lane
        except Exception as exc:  # noqa: BLE001 -- must not crash the monitor
            logging.warning(f"run_fleet: reasoning_fraction store unavailable: {exc}")
            return
        for run in pending:
            try:
                fraction = reasoning_fraction(store, run.lane)
            except Exception as exc:  # noqa: BLE001 -- must not crash the monitor
                logging.warning(
                    f"run_fleet[{run.key}]: reasoning_fraction check failed: {exc}"
                )
                continue
            if fraction is None:
                continue  # nothing landed yet -- check again next tick
            run.cot_checked = True
            if fraction < COT_MIN_FRACTION:
                # Silently non-thinking data is worse than no data.
                self.halt(
                    run,
                    f"CoT-ON check failed: {fraction:.1%} < {COT_MIN_FRACTION:.0%}",
                )

    def observe(self) -> None:
        """Sweep instances on a schedule, print the lanes, and check their CoT."""
        if self.ticks == 1 or self.ticks % DESCRIBE_EVERY_N_TICKS == 0:
            self.sweep()
        self.print_status()
        self.check_cot()

    def wait_for_gate(self) -> bool:
        """Tick until each selected ``GATE_MODELS`` lane serves or ends.

        Full ticks retry or halt a crashing gate lane promptly.

        Returns:
            True only if every gate lane served. One that halted, or ended without
            serving (its replicates had all landed), shows nothing about the image,
            so it keeps the gate closed. All of them halting also closes it.
        """
        gate = [self.runs[key] for key in GATE_MODELS if key in self.runs]
        while not all(run.serve_healthy() or run.terminal for run in gate):
            self.tick()
            if all(run.halted for run in gate):
                return False
        return all(run.gate_passed for run in gate)

    def run(self, *, gate: bool) -> dict[str, str]:
        """Launch and supervise the lanes to completion or halt.

        Launches tier D (the scarcest capacity), then tier A, staggered. When
        ``gate`` is true, holds tiers B and C until ``wait_for_gate`` passes; if it
        fails they are halted without ever being launched.

        Returns:
            Mapping from each halted lane key to its halt reason.
        """
        self.load()

        def in_tiers(names: str) -> list[str]:
            return [k for k, run in self.runs.items() if run.lane.tier.name in names]

        # A resumed lane that is backing off must not relaunch ahead of the gate.
        for key in in_tiers("BC"):
            self.runs[key].held = True
        self.launch(in_tiers("D"))
        self.launch(in_tiers("A"))
        if not gate or self.wait_for_gate():
            logging.info(
                "run_fleet: family gate passed (or was skipped) -- launching tiers B and C."
            )
            self.launch(in_tiers("BC"))
        else:
            closed = [
                key
                for key in GATE_MODELS
                if key in self.runs
                and (self.runs[key].halted or not self.runs[key].gate_passed)
            ]
            logging.error(
                f"run_fleet: FAMILY GATE FAILED -- {closed} halted or never served; NOT "
                "launching tiers B/C. Investigate FLEET_IMAGE before retrying. If those "
                f"lanes had nothing left to run, delete {self.state_path} and pass "
                "--no-gate."
            )
            # Mark unlaunched lanes terminal so the loop can finish.
            for key in in_tiers("BC"):
                if not self.runs[key].terminal:
                    self.halt(
                        self.runs[key],
                        f"never launched: family gate failed ({closed} halted or never "
                        "served)",
                    )
            self.save()
        return self.supervise()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="21-lane EC2 fleet supervisor for the family-ladder scaling study."
    )
    parser.add_argument(
        "--lanes",
        default="",
        help="Comma-separated spec keys to run (default: all 21 lanes in lane_env.LANES).",
    )
    parser.add_argument(
        "--no-gate",
        action="store_true",
        help="Skip the family gate: launch tiers B/C immediately after tiers D/A.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help=f"Directory for per-lane log files (default: {LOG_DIR}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the launch plan (tier, command, full environment per lane) "
        "and exit. Launches no subprocess and makes no AWS call. Does NOT run "
        "preflight (tokenizer warm-up + completion-budget derivation), which only "
        "runs on a live launch. This proves the wiring is correct, not that the lanes will actually "
        "start.",
    )
    return parser


def _selected_lanes(raw: str) -> dict[str, lane_env.Lane]:
    """Resolve ``--lanes`` into selected lanes in ``lane_env.LANES`` order.

    Args:
        raw: Comma-separated lane keys; empty selects all lanes.

    Raises:
        SystemExit: If ``raw`` contains an unknown lane key.
    """
    lanes = lane_env.LANES
    if not raw.strip():
        return dict(lanes)
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    unknown = [k for k in keys if k not in lanes]
    if unknown:
        raise SystemExit(
            f"run_fleet: unknown --lanes key(s) {unknown}; choose from {sorted(lanes)}"
        )
    chosen = set(keys)
    return {k: lanes[k] for k in lanes if k in chosen}


_DRY_RUN_NOTICE = (
    "NOTE: WIRING preview only -- preflight and the image-digest check run on "
    "the live path.\n"
)


def _print_dry_run_plan(lanes: dict[str, lane_env.Lane]) -> None:
    """Print each lane's induction command and following shutdown command.

    Skips live checks so dry runs make no network calls.
    """
    print(f"run_fleet DRY RUN -- {len(lanes)} lane(s) selected\n")
    print(_DRY_RUN_NOTICE)
    for key, lane in lanes.items():
        print(
            f"=== {key} (tier {lane.tier.name}, budget {lane.tier.budget_hours}h) ==="
        )
        print(f"  [induction] command: {' '.join(lane_env.INDUCTION_CMD)}")
        print("  [induction] env:")
        for env_key, env_val in sorted(lane_env.lane_env(lane).items()):
            print(f"        {env_key}={env_val}")
        print(
            "  [shutdown] command (after a successful induction exit): "
            f"{' '.join(lane_env.SHUTDOWN_CMD)}"
        )
        print()


def main(argv: Optional[list[str]] = None) -> int:
    """Parse arguments, then print the dry-run plan or launch the fleet live.

    Returns:
        ``0`` when all lanes reach a terminal state; individual lanes may still be
        halted as the printed summary reports.
    """
    args = _build_arg_parser().parse_args(argv)
    lanes = _selected_lanes(args.lanes)

    if args.dry_run:
        _print_dry_run_plan(lanes)
        return 0

    log_dir = Path(args.log_dir).resolve() if args.log_dir else LOG_DIR

    preflight(list(lanes.values()))
    logging.info(f"run_fleet: launching against {lane_env.FLEET_IMAGE}.")
    LaneFleet(lanes, log_dir).run(gate=not args.no_gate)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
