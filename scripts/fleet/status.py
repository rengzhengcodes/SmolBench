"""Print the live EC2 instances of the fleet that ``run_fleet.py`` launches.

Changes nothing.

    scripts/fleet/status.py [<config.yaml> <run-name>]

The listing takes no parameters: ``[fleet]`` in ``study_config.toml`` sets its
regions and tag prefix. ``configs/status.yaml`` holds the one possible run.
"""

from collections.abc import Sequence
from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.serving import provider


def main(argv: Sequence[str] | None = None) -> int:
    """Print the live fleet table; always returns 0."""
    run_from_argv(RunModel, argv)
    print(provider.format_fleet_status(provider.fleet_status()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
