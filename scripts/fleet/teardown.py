"""List the fleet's EC2 instances, and terminate them only when told to.

    scripts/fleet/teardown.py [<config.yaml> <run-name>] [--terminate [--yes]]

Takes no parameters, like ``status.py``; ``configs/teardown.yaml`` holds the one possible run.
Deleting local state cannot stop billing, because the provider recovers boxes from their tags;
only termination reclaims them.
"""

from typing import Sequence

from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.serving import provider


def main(argv: Sequence[str] | None = None) -> int:
    """Print the fleet table and terminate instances only when ``--terminate`` is passed.

    ``--yes`` skips the confirmation prompt. No local file is deleted.

    Returns:
        1 if confirmation is declined; otherwise 0.
    """
    _, given = run_from_argv(RunModel, argv, switches=("--terminate", "--yes"))

    rows = provider.fleet_status()
    print(provider.format_fleet_status(rows))

    if "--terminate" not in given:
        print(
            "(read-only listing -- pass --terminate to actually terminate these instances)"
        )
        return 0

    if not rows:
        print("Nothing to terminate.")
        return 0

    lanes = sorted(row.get("lane", "?") for row in rows)
    if "--yes" not in given:
        answer = (
            input(f"Terminate {len(rows)} instance(s) ({', '.join(lanes)})? [y/N] ")
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            print("Aborted; nothing terminated.")
            return 1

    terminated = provider.teardown_fleet(rows)
    print(f"Terminated {len(terminated)} instance(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
