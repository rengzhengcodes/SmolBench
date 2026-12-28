"""Supervise child processes that each own an EC2 box.

`ChildRun` is one supervised process; `Supervisor` is the launch, poll,
restart-policy, back-off, halt, and shutdown loop over many of them. `lanes.py`
supervises lanes (one model on one box) and `shards.py` supervises shards (one
part of a model's run). Nothing in this package loads a dotenv file or imports
`lifecycle`, so a child's environment is only what its job says and the id of
the launch.
"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Optional

from smolbench.hosting import aws as _aws
from smolbench.hosting.fleet import policy
from smolbench.hosting.fleet.jobs import Job
from smolbench.storage import s3

#: Read enough tail data that a reclaim pattern cannot fall outside the window
#: and be misclassified as a crash.
TAIL_MAX_BYTES = 262144


@dataclass(kw_only=True)
class ChildRun:
    """One supervised child process and its restart state.

    `job` says what to run; subclasses define `shutdown`.
    """

    popen_options: ClassVar[Mapping[str, Any]] = {}

    job: Job
    log_dir: Path
    proc: Optional[subprocess.Popen] = None
    #: Id of the last launch, which its child writes in the state file of its
    #: box. None before a launch, and for a child that no fleet launched.
    launch_id: Optional[str] = None
    #: Crash relaunch count for policy caps.
    crash_relaunches: int = 0
    #: Reclaim relaunch count for policy caps.
    reclaim_relaunches: int = 0
    #: ``time.monotonic()`` deadline of a backed-off relaunch, so a wall-clock
    #: step cannot move it; None when absent.
    pending_relaunch_at: Optional[float] = None
    #: Whether `Supervisor.step` must leave this run alone until
    #: `Supervisor.launch`.
    held: bool = False
    halted: bool = False
    halt_reason: str = ""
    done: bool = False

    @property
    def key(self) -> str:
        """The job's key."""
        return self.job.key

    @property
    def log(self) -> Path:
        """Log file that every launch of this child appends to."""
        return self.log_dir / f"{self.key}.log"

    @property
    def separator(self) -> str:
        """Line that `launch` logs before each child, without its newline."""
        return f"==== smolbench fleet: launch of {self.key} ===="

    @property
    def terminal(self) -> bool:
        """Whether this run halted or completed.

        Such a run must not be launched again.
        """
        return self.halted or self.done

    @property
    def alive(self) -> bool:
        """Whether a process launched here is still running."""
        return self.proc is not None and self.proc.poll() is None

    def shutdown(self) -> None:
        """Release the run's box after a clean exit."""
        raise NotImplementedError

    def poll(self) -> Optional[int]:
        """Return the exit status, or None.

        It is None while running or before any launch.
        """
        return None if self.proc is None else self.proc.poll()

    def launch(self) -> None:
        """Start the child, appending to its log.

        Appending preserves earlier failure evidence and the healthy-serve line
        the family gate checks. The separator marks where this launch begins.
        """
        self.pending_relaunch_at = None
        self.launch_id = uuid.uuid4().hex
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # Unbuffered: the separator is in the file before the child writes, and
        # closing the log has nothing left to flush.
        with self.log.open("ab", buffering=0) as sink:
            self._mark_launch(sink)
            # No `with` on the child: it outlives this block, and poll() owns
            # it.
            self.proc = subprocess.Popen(
                self.job.command,
                stdout=sink,
                stderr=subprocess.STDOUT,
                env={**self.job.env, _aws.LAUNCH_ID_ENV: self.launch_id},
                **self.popen_options,
            )
        logging.info(
            "%s: launched pid %s: %s",
            self.key,
            self.proc.pid,
            " ".join(self.job.command),
        )

    def _mark_launch(self, sink: io.RawIOBase) -> None:
        """Write the separator, warning if the log does not take all of it.

        A full disk must not stop the launch. Without this separator the readers
        start at an earlier one, or judge the whole window as they did before
        separators existed.
        """
        line = f"{self.separator}\n".encode()
        try:
            written = sink.write(line)
        except OSError as error:
            logging.warning(
                "%s: no launch separator in %s: %s", self.key, self.log, error
            )
            return
        if written != len(line):
            logging.warning(
                "%s: launch separator cut short in %s", self.key, self.log
            )

    def _log_end(self) -> tuple[str, bool]:
        """Return the log's end and whether it starts past the log's first byte.

        The end is the log's last `TAIL_MAX_BYTES`.
        """
        try:
            with self.log.open("rb") as f:
                start = max(0, f.seek(0, os.SEEK_END) - TAIL_MAX_BYTES)
                f.seek(start)
                return f.read().decode("utf-8", errors="replace"), start > 0
        except OSError:
            return "", False

    def tail(self, n: int = 40) -> str:
        """Return the log's last `n` lines, or `""` if it is unreadable."""
        text, cut = self._log_end()
        # A seek lands mid-line, and the fragment could match a pattern by
        # accident.
        return "\n".join(text.splitlines()[1 if cut else 0 :][-n:])

    def tail_chars(self, n: int) -> str:
        """Return the log's last `n` characters, or `""` if it is unreadable."""
        return self._log_end()[0][-n:]

    def since_launch(self, window: str) -> str:
        """Return the part of a log window after the last launch separator.

        The last launch wrote it, unless a child of an earlier launch or of a
        second supervisor still writes to this log: nothing tells those apart.
        It is the whole window if that holds no separator: the launch began
        before the window, or an older version, which wrote none, launched it.
        A launch whose separator the log did not take is read together with the
        launch before it.
        """
        # Not matched as a whole line: a killed child can leave a partial line
        # before the separator, and `tail` drops the last newline.
        return window.rpartition(self.separator)[2]

    def exit_evidence(self) -> str:
        """Return the last launch's part of the log's last 40 lines.

        The restart policy classifies a dead child by this text.
        """
        return self.since_launch(self.tail())


def box_may_run(run: ChildRun, state_file: Path) -> Optional[bool]:
    """Ask AWS now whether the box on record for a run is live.

    The box of an earlier launch counts too: it is billed all the same. A box
    counts as live without an answer, or if the file is unreadable: the exit is
    then a crash, which has few relaunches.

    Returns:
        True if the box may run. False if it is gone and the run's last launch
        saved it. None if that launch saved no box: there is no file, or the box
        is gone and the file holds the id of another launch.
    """
    try:
        if not state_file.exists():
            logging.warning("%s: has no box on record", run.key)
            return None
        state = json.loads(state_file.read_text(encoding="utf-8"))
        region, box = state["region"], state["instance_id"]
        saved_by = state.get("launch_id")
        live = _aws.live_instances(
            _aws.quick_ec2_client(region),
            {"Name": "instance-id", "Values": [box]},
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        *s3.aws_errors(),
    ) as exc:
        logging.warning("%s: cannot tell if its box runs (%r)", run.key, exc)
        return True
    if live:
        return True
    if saved_by != run.launch_id:
        logging.warning("%s: its last launch saved no box", run.key)
        return None
    return False


class Supervisor:
    """Keep `runs` going until each one completes or halts.

    Subclasses add checks in `observe`, instance knowledge in `present`, and
    persistence in `save`.
    """

    def __init__(
        self,
        name: str,
        runs: Mapping[str, ChildRun],
        *,
        poll_seconds: float,
        stagger_seconds: float,
    ) -> None:
        self.name = name
        self.runs = runs
        self.poll_seconds = poll_seconds
        self.stagger_seconds = stagger_seconds
        self.ticks = 0

    def observe(self) -> None:
        """Inspect the runs before each tick's restart decisions."""

    def present(self, key: str) -> Optional[bool]:
        """Return whether the instance of `key` may still run.

        None means that its last launch saved no instance and that none on
        record may run. `step` asks this once for each non-zero exit.
        """
        del key
        return True

    def save(self) -> None:
        """Persist what a replacement supervisor needs."""

    def launch(self, keys: Sequence[str]) -> None:
        """Launch `keys` with the configured stagger.

        Terminal runs stay down, and a run that is backing off is released to
        `step`.
        """
        released = [self.runs[key] for key in keys]
        for run in released:
            run.held = False
        due = [
            run
            for run in released
            if not run.terminal and run.pending_relaunch_at is None
        ]
        for i, run in enumerate(due):
            if i:
                time.sleep(self.stagger_seconds)
            run.launch()

    def halt(self, run: ChildRun, reason: str) -> None:
        """Stop `run` permanently so it is never relaunched automatically."""
        run.halted, run.halt_reason = True, reason
        if run.alive:
            run.proc.terminate()
        logging.error(
            "%s[%s]: HALTED -- %s; see %s", self.name, run.key, reason, run.log
        )

    def step(self) -> None:
        """Finish clean exits, then apply the restart policy to the others.

        The clean exits come first because their boxes bill until the shutdown,
        and `present` can take seconds for each failed one.

        Uses a deadline rather than sleeping for backoff so one run cannot stall
        the rest.
        """
        polled = [
            (run.poll(), run)
            for run in self.runs.values()
            if not (run.terminal or run.held)
        ]
        for rc, run in sorted(polled, key=lambda pair: pair[0] != 0):
            if run.pending_relaunch_at is not None:
                if time.monotonic() >= run.pending_relaunch_at:
                    run.launch()
            elif rc == 0:
                logging.info(
                    "%s[%s]: complete; shutting down its instance.",
                    self.name,
                    run.key,
                )
                run.shutdown()
                run.done = True
            elif rc is not None:
                decision = policy.count_and_decide(
                    run, run.exit_evidence(), self.present(run.key), rc
                )
                if decision.delay_seconds is None:
                    self.halt(run, decision.reason)
                    continue
                logging.warning(
                    "%s[%s]: %s", self.name, run.key, decision.reason
                )
                if decision.delay_seconds:
                    run.pending_relaunch_at = (
                        time.monotonic() + decision.delay_seconds
                    )
                else:
                    run.launch()

    def tick(self) -> None:
        """Run one pass and save last.

        Saving last means a host failure loses at most this tick.
        """
        self.ticks += 1
        time.sleep(self.poll_seconds)
        self.observe()
        self.step()
        self.save()

    def supervise(self) -> dict[str, str]:
        """Tick until every run is terminal and return the halt reasons.

        The result holds the halt reason of each halted run.
        """
        while not all(run.terminal for run in self.runs.values()):
            self.tick()
        halted = {
            key: run.halt_reason for key, run in self.runs.items() if run.halted
        }
        logging.log(
            logging.ERROR if halted else logging.INFO,
            "%s: fleet finished with %s of %s run(s) halted: %s",
            self.name,
            len(halted),
            len(self.runs),
            halted or "none",
        )
        return halted
