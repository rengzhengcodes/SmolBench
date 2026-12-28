"""Supervise shards: jobs that each run one part of a model's run.

Each shard runs on a box of its own. A shard outlives its supervisor, and a
replacement supervisor adopts it. The supervisor terminates the box of a clean
exit, because a shard's own program has no teardown and the box would idle about
30 minutes for the watchdog.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Optional

from smolbench.hosting import aws as _aws
from smolbench.hosting.fleet.jobs import REPO_ROOT, ShardJob
from smolbench.hosting.fleet.supervisor import ChildRun, Supervisor, box_may_run

#: Seconds between passes; policy controls relaunch delays.
POLL_SECONDS = 30
#: Stagger cold launches gently.
LAUNCH_STAGGER_SECONDS = 5


@dataclass(kw_only=True)
class ShardRun(ChildRun):
    """One shard on its own box.

    A shard is launched (``proc``) or adopted (``adopted_pid``), never both.
    Adopted PID reuse can falsely report liveness.
    """

    # A new session prevents a supervisor-group signal from killing a paid GPU
    # run.
    popen_options: ClassVar[Mapping[str, Any]] = {
        "cwd": str(REPO_ROOT),
        "start_new_session": True,
    }

    job: ShardJob
    adopted_pid: Optional[int] = None

    def adopt(self) -> bool:
        """Take over this shard's live process, if one is running."""
        found = find_adoptable(self.job.process_pattern, self.job.process_env)
        if found is None:
            return False
        self.adopted_pid, self.launch_id = found
        logging.info("%s: adopted live pid %s", self.key, self.adopted_pid)
        return True

    def poll(self) -> Optional[int]:
        """Return the exit status, inferring it for an adopted process.

        Adopted processes infer success from the job's done marker, if the last
        launch logged it; an unreadable log fails, preferring a bounded relaunch
        to a false completed run.
        """
        if self.adopted_pid is None:
            return super().poll()
        if Path(f"/proc/{self.adopted_pid}").exists():
            return None
        output = self.since_launch(self.tail_chars(4000))
        return 0 if self.job.done_marker in output else 1

    def exit_evidence(self) -> str:
        """Return the last launch's part of the log's last 2,000 characters.

        Returns it however many lines it spans.
        """
        return self.since_launch(self.tail_chars(2000))

    def launch(self) -> None:
        """Start the child.

        From here on this shard owns a real process handle.
        """
        super().launch()
        self.adopted_pid = None

    def shutdown(self) -> None:
        """Best-effort terminate the completed shard's instance.

        Terminates it via its state file. Uses the shard's carried file so
        termination targets what it launched. Unlinks it after success so
        reattach cannot latch onto a terminated instance ID.
        """
        try:
            state = json.loads(self.job.state_file.read_text(encoding="utf-8"))
            _aws.ec2_client(state["region"]).terminate_instances(
                InstanceIds=[state["instance_id"]]
            )
            logging.info(
                "%s: terminated %s (%s)",
                self.key,
                state["instance_id"],
                state["region"],
            )
            self.job.state_file.unlink(missing_ok=True)
        # Logged, and the other shards go on: the box's idle watchdog is the
        # backstop.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning("%s: box termination skipped (%s)", self.key, exc)


class ShardFleet(Supervisor):
    """The supervised shards; AWS says whether a dead shard's box still runs."""

    runs: dict[str, ShardRun]

    def present(self, key: str) -> Optional[bool]:
        """Return whether the box on record for the shard may be live.

        See `box_may_run`.
        """
        run = self.runs[key]
        return box_may_run(run, run.job.state_file)


def _environ(pid: int) -> dict[str, str]:
    """Return a process's environment, empty if the process is gone."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    entries = environ.decode(errors="replace").split("\0")
    return dict(e.split("=", 1) for e in entries if "=" in e)


def find_adoptable(
    pattern: str, env: Mapping[str, Optional[str]]
) -> Optional[tuple[int, Optional[str]]]:
    """Return the PID and launch id of a live process to adopt, or ``None``.

    The process is one that ``pgrep -f pattern`` finds and ``env`` fits.
    Compares each variable of ``env`` (None means unset or empty) with
    ``/proc/<pid>/environ``; first match wins because launch discipline permits
    at most one process per shard. The launch id, None if the process has none,
    comes from the same read: the process may end before a second one.
    """
    try:
        pids = subprocess.run(
            ["pgrep", "-f", pattern],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
    except OSError:
        return None
    for pid in map(int, pids):
        kv = _environ(pid)
        if kv and all(
            (kv.get(name) or None) == value for name, value in env.items()
        ):
            return pid, kv.get(_aws.LAUNCH_ID_ENV) or None
    return None


def run_shards(
    name: str, jobs: Sequence[ShardJob], log_dir: Path
) -> dict[str, str]:
    """Adopt or launch every shard, then supervise them all.

    Supervises them to completion or halt.

    Args:
        name: Launcher name that prefixes the log lines.
        log_dir: Folder of the per-shard logs.

    Returns:
        Mapping from each halted shard key to its halt reason.
    """
    runs = {job.key: ShardRun(job=job, log_dir=log_dir) for job in jobs}
    shards = ShardFleet(
        name,
        runs,
        poll_seconds=POLL_SECONDS,
        stagger_seconds=LAUNCH_STAGGER_SECONDS,
    )
    shards.launch([key for key, run in runs.items() if not run.adopt()])
    return shards.supervise()
