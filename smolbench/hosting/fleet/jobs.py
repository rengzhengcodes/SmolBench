"""The payload a caller hands to the fleet.

The payload is one command, run file and environment per box. The caller builds
every value, so the fleet runs a job without knowing what it computes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from smolbench.common.paths import repo_root

REPO_ROOT: Path = repo_root()
VENV_PYTHON: Path = REPO_ROOT / ".venv" / "bin" / "python"


@dataclass(frozen=True, kw_only=True)
class Job:
    """One child process, which owns one EC2 box.

    Attributes:
        key: Name in logs and reports, and stem of the log file.
        command: Program and arguments, without the run file.
        env: Complete child environment, not a parent overlay.
        run_file: Run file passed after `command`, or None if the program takes
            none.
        run_name: Run of `run_file` to use.

    Raises:
        ValueError: If `run_name` comes without `run_file`.
    """

    key: str
    command: tuple[str, ...]
    env: Mapping[str, str] = field(repr=False)  # holds AWS/HF credentials
    run_file: Optional[str] = None
    run_name: Optional[str] = None

    def __post_init__(self) -> None:
        if self.run_name is not None and self.run_file is None:
            raise ValueError(
                f"{self.key}: run_name {self.run_name!r} needs a run_file"
            )

    @property
    def argv(self) -> list[str]:
        """The child's whole command line."""
        return [
            *self.command,
            *(w for w in (self.run_file, self.run_name) if w is not None),
        ]


@dataclass(frozen=True, kw_only=True)
class LaneJob(Job):
    """A job on a box of a hardware tier.

    A lane fleet gates, watches and shuts down such a job.

    Attributes:
        label: The job's name in status lines while it runs.
        tier: Tier name; the fleet launches by tier.
        budget_hours: Expected wall clock hours; the monitor alerts past twice
            that.
        state_file_env: Variable of `env` that holds the box's state file,
            relative to the repo root.
    """

    label: str
    tier: str
    budget_hours: int
    state_file_env: str

    @property
    def shutdown_command(self) -> list[str]:
        """Command that shuts the job's box down.

        It needs `env` too, so that ``EC2_EXPERIMENT_TAG`` and
        ``EC2_STATE_FILE`` resolve to this lane's box. The state file resolves
        from the repo root, never cwd.
        """
        snippet = (
            "import os; "
            "from smolbench.common.paths import repo_root; "
            "os.environ['EC2_STATE_FILE'] = str(repo_root() / "
            f"os.environ[{self.state_file_env!r}]); "
            "from smolbench.hosting.lifecycle import shutdown_instance; "
            "shutdown_instance()"
        )
        return [str(VENV_PYTHON), "-c", snippet]


@dataclass(frozen=True, kw_only=True)
class ShardJob(Job):
    """A job that survives its supervisor.

    It survives so that a replacement can adopt the live process.

    Attributes:
        state_file: EC2 state file of the box, which `ShardRun.shutdown`
            terminates.
        process_pattern: `pgrep -f` pattern of the command.
        process_env: Variables that identify this shard among those processes;
            None means unset.
        done_marker: Log text of a successful run, because an adopted process
            has no exit status.
    """

    state_file: Path
    process_pattern: str
    process_env: Mapping[str, Optional[str]]
    done_marker: str
