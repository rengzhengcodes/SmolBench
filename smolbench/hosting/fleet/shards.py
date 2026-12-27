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
from smolbench.hosting.fleet.supervisor import ChildRun, Supervisor
from smolbench.storage import s3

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
        self.adopted_pid = find_adoptable(
            self.job.process_pattern, self.job.process_env
        )
        if self.adopted_pid is None:
            return False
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

    def present(self, key: str) -> bool:
        """Return whether the box in the shard's state file is live.

        It counts as live without an answer: the exit is then a crash, which has
        few relaunches, because the box may still be billed.
        """
        path = self.runs[key].job.state_file
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            live = _aws.live_instances(
                _aws.ec2_client(state["region"]),
                {"Name": "instance-id", "Values": [state["instance_id"]]},
            )
        except (OSError, ValueError, KeyError, *s3.aws_errors()) as exc:
            logging.warning("%s: cannot tell if its box runs (%r)", key, exc)
            return True
        return bool(live)


def find_adoptable(
    pattern: str, env: Mapping[str, Optional[str]]
) -> Optional[int]:
    """Return the PID of a live process to adopt, or ``None``.

    The process is one that ``pgrep -f pattern`` finds and ``env`` fits.
    Compares each variable of ``env`` (None means unset) with
    ``/proc/<pid>/environ``; first match wins because launch discipline permits
    at most one process per shard.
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
    for pid in pids:
        try:
            environ = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            continue
        entries = environ.decode(errors="replace").split("\0")
        kv = dict(e.split("=", 1) for e in entries if "=" in e)
        if all(kv.get(name) == value for name, value in env.items()):
            return int(pid)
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
