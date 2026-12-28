"""Supervise lanes: jobs that each serve one model on one box.

`LaneFleet` adds four things to the shared `Supervisor`: the family gate, which
limits image risk before the gated tiers; the caller's output check; the
live-instance sweep; and the persisted state, which stops a replacement
supervisor from re-granting every billing box a fresh relaunch budget. Each
lane's box shuts down after a successful exit.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from smolbench.hosting import aws as _aws
from smolbench.hosting.fleet import status
from smolbench.hosting.fleet.jobs import LaneJob
from smolbench.hosting.fleet.supervisor import ChildRun, Supervisor, box_may_run

# Match serve_model's ready line, not its earlier in-flight line.
SERVE_HEALTHY_RE = re.compile(r"serve_model: '.+?' is up at http://\S+")

LAUNCH_STAGGER_SECONDS = 30
MONITOR_INTERVAL_SECONDS = 60
DESCRIBE_EVERY_N_TICKS = 5

FLEET_STATE_FILENAME = "fleet_state.json"

#: Lane keys to the halt reason, or None for a pass, of each lane it could
#: settle.
OutputCheck = Callable[[Sequence[str]], Mapping[str, Optional[str]]]


@dataclass(kw_only=True)
class LaneRun(ChildRun):
    """One lane: a model served on one box of its own."""

    job: LaneJob
    #: ``time.monotonic()`` of the first launch, preserving the cumulative
    #: budget alert.
    lane_started_at: Optional[float] = None
    #: Whether `LaneFleet.check` has settled this lane; the state file fixes
    #: the name.
    cot_checked: bool = False
    #: Latched healthy-serve result avoids later I/O.
    gate_passed: bool = False

    def launch(self) -> None:
        """Start the child and stamp the lane's first launch."""
        super().launch()
        if self.lane_started_at is None:
            self.lane_started_at = time.monotonic()

    def shutdown(self) -> None:
        """Shut the lane's instance down through its own environment."""
        subprocess.run(self.job.shutdown_command, env=self.job.env, check=False)

    def serve_healthy(self) -> bool:
        """Return whether the lane log ever held the healthy-serve line.

        Latch the result.
        """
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


class LaneFleet(Supervisor):
    """The supervised lanes, with their gate, checks and persisted state.

    Args:
        name: Launcher name that prefixes the log lines.
        jobs: One job per lane; tiers launch in this order.
        log_dir: Folder of the per-lane logs and the state file. The same folder
            resumes a supervisor; a different one starts fresh.
        first_tiers: Tiers to launch at once, in order.
        gated_tiers: Tiers to hold until every lane of `gate_keys` has served.
        gate_keys: Lanes that prove the image; those not in `jobs` are ignored.
        check: Judges the output of lanes, given their keys. Returns a halt
            reason or None (passed) for each lane it could settle, and leaves
            out the others, which it is asked about again on the next tick. It
            must not raise: that ends the supervisor.

    Raises:
        ValueError: If a job's tier is in neither or both tier lists; the fleet
            would never launch it, and never finish.
    """

    runs: dict[str, LaneRun]

    def __init__(
        self,
        name: str,
        jobs: Sequence[LaneJob],
        log_dir: Path,
        *,
        first_tiers: Sequence[str],
        gated_tiers: Sequence[str],
        gate_keys: Sequence[str],
        check: Optional[OutputCheck] = None,
    ) -> None:
        super().__init__(
            name,
            {job.key: LaneRun(job=job, log_dir=log_dir) for job in jobs},
            poll_seconds=MONITOR_INTERVAL_SECONDS,
            stagger_seconds=LAUNCH_STAGGER_SECONDS,
        )
        for job in jobs:
            if (job.tier in first_tiers) == (job.tier in gated_tiers):
                raise ValueError(
                    f"{name}: lane {job.key!r} has tier {job.tier!r}, which "
                    f"must be in exactly one of {[*first_tiers]} and "
                    f"{[*gated_tiers]}"
                )
        self.first_tiers = first_tiers
        self.gated_tiers = gated_tiers
        self.gate_keys = gate_keys
        self.gate_runs = [
            self.runs[key] for key in gate_keys if key in self.runs
        ]
        self.check = check
        self.state_path = log_dir / FLEET_STATE_FILENAME
        #: Lanes whose box a sweep has listed. One never listed may still wait
        #: for its box, so it is not gone.
        self.sighted: set[str] = set()
        #: Sighted lanes that the last sweep did not list, for the status lines
        #: alone. Empty when any region gave no answer.
        self.gone: set[str] = set()

    def save(self) -> None:
        """Atomically save resumable lane state.

        The save is atomic, so readers never see a torn file.
        """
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
        """Restore persisted lane state and return the resumed lane count.

        The state is restored in place. Fields this version does not know are
        ignored.

        Raises:
            ValueError: Names the file and remedy if unreadable or incomplete,
                because silently resetting every lane would re-grant burned
                relaunch budgets.
        """
        path = self.state_path
        if not path.exists():
            logging.info(
                "%s: no supervisor state file at %s; first run.",
                self.name,
                path,
            )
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
                f"{self.name}: cannot resume from the supervisor state file "
                f"{path} ({type(exc).__name__}: {exc}). Delete it to start "
                "fresh (every lane's counters restart from zero)."
            ) from exc
        for key, state in resumed.items():
            vars(self.runs[key]).update(state)
        halted = [key for key in resumed if self.runs[key].halted]
        logging.info(
            "%s: resumed %s lane(s) from %s; starting clean: %s; "
            "in the file but not selected: %s; already halted and not "
            "relaunched: %s (delete the file to retry them).",
            self.name,
            len(resumed),
            path,
            sorted(set(self.runs) - set(resumed)) or "none",
            sorted(set(stored) - set(self.runs)) or "none",
            halted or "none",
        )
        return len(resumed)

    def present(self, key: str) -> Optional[bool]:
        """Return whether the box on record for the lane may be live.

        See `box_may_run`. The sweep does not tell: it can be minutes old.
        """
        run = self.runs[key]
        return box_may_run(run, run.job.state_file)

    def sweep(self) -> None:
        """Refresh `gone`; only an answer of every region can fill it.

        It runs before `step` shuts finished boxes down, so it asks AWS with
        the short limits of `aws.quick_ec2_client`.
        """
        self.gone = set()
        try:
            rows, unanswered = status.fleet_rows(
                client_factory=_aws.quick_ec2_client
            )
        # One bad sweep is logged and must not end the monitor loop of every
        # lane.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "%s: describe_instances sweep failed this tick: %s",
                self.name,
                exc,
            )
            return
        # By tag, not by lane name: another experiment can have a box for the
        # same model.
        tags = {row["experiment_tag"] for row in rows}
        swept = {
            key
            for key, run in self.runs.items()
            if run.job.env["EC2_EXPERIMENT_TAG"] in tags
        }
        self.sighted |= swept
        if not unanswered:
            self.gone = self.sighted - swept

    def print_status(self) -> None:
        """Print one line per lane, and its alerts."""
        print(
            f"\n=== fleet tick {self.ticks} "
            f"({time.strftime("%Y-%m-%d %H:%M:%S")}) ==="
        )
        for key, run in sorted(self.runs.items()):
            state = (
                "halted"
                if run.halted
                else "done" if run.done else run.job.label
            )
            print(
                f"{key:<28} status={state:<10} alive={str(run.alive):<5} "
                f"last: {run.tail(1)[-120:]}"
            )
            if not run.terminal and run.poll():
                print(
                    f"ALERT [{key}]: process exited non-zero (rc={run.poll()})."
                )
            if run.alive and key in self.gone:
                print(
                    f"ALERT [{key}]: subprocess is still running but its "
                    "instance is gone or shutting down."
                )
            if run.lane_started_at is not None:
                age_hours = (time.monotonic() - run.lane_started_at) / 3600
                budget = 2 * run.job.budget_hours
                if age_hours > budget:
                    print(
                        f"ALERT [{key}]: wall clock {age_hours:.1f}h "
                        f"exceeds 2x budget ({budget}h)."
                    )

    def check_output(self) -> None:
        """Apply `check` once to each lane, and halt the lanes it rejects."""
        pending = [
            r.key
            for r in self.runs.values()
            if not (r.cot_checked or r.terminal)
        ]
        if self.check is None or not pending:
            return
        for key, reason in self.check(pending).items():
            self.runs[key].cot_checked = True
            if reason is not None:
                self.halt(self.runs[key], reason)

    def observe(self) -> None:
        """Sweep instances, print the lanes, and check their output.

        The sweep runs on a schedule.
        """
        if self.ticks == 1 or self.ticks % DESCRIBE_EVERY_N_TICKS == 0:
            self.sweep()
        self.print_status()
        self.check_output()

    def wait_for_gate(self) -> bool:
        """Tick until each selected ``gate_keys`` lane serves or ends.

        Full ticks retry or halt a crashing gate lane promptly.

        Returns:
            True only if every gate lane served. One that halted, or ended
            without serving (its work was already done), shows nothing about the
            image, so it keeps the gate closed. All of them halting also closes
            it.
        """
        while not all(
            run.serve_healthy() or run.terminal for run in self.gate_runs
        ):
            self.tick()
            if all(run.halted for run in self.gate_runs):
                return False
        return all(run.gate_passed for run in self.gate_runs)

    def run(self, *, gate: bool) -> dict[str, str]:
        """Launch and supervise the lanes to completion or halt.

        Launches ``first_tiers`` in order, staggered. When ``gate`` is true,
        holds ``gated_tiers`` until ``wait_for_gate`` passes; if it fails they
        are halted without ever being launched.

        Returns:
            Mapping from each halted lane key to its halt reason.
        """
        self.load()

        def in_tiers(names: Sequence[str]) -> list[str]:
            return [k for k, run in self.runs.items() if run.job.tier in names]

        gated = in_tiers(self.gated_tiers)

        # A resumed lane that is backing off must not relaunch ahead of the
        # gate.
        for key in gated:
            self.runs[key].held = True
        for tier in self.first_tiers:
            self.launch(in_tiers([tier]))
        if not gate or self.wait_for_gate():
            logging.info(
                "%s: family gate passed (or was skipped) -- launching "
                "tiers %s.",
                self.name,
                " and ".join(self.gated_tiers),
            )
            self.launch(gated)
        else:
            closed = [
                r.key for r in self.gate_runs if r.halted or not r.gate_passed
            ]
            logging.error(
                "%s: FAMILY GATE FAILED -- %s halted or never served; "
                "NOT launching tiers %s. Investigate FLEET_IMAGE before "
                "retrying. If those lanes had nothing left to run, delete "
                "%s and pass --no-gate.",
                self.name,
                closed,
                "/".join(self.gated_tiers),
                self.state_path,
            )
            # Mark unlaunched lanes terminal so the loop can finish.
            for key in gated:
                if not self.runs[key].terminal:
                    self.halt(
                        self.runs[key],
                        f"never launched: family gate failed ({closed} "
                        "halted or never served)",
                    )
            self.save()
        return self.supervise()
