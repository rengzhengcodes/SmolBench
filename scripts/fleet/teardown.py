"""List the fleet's EC2 instances, and terminate them only when told to.

    scripts/fleet/teardown.py [--terminate [--yes]]

Takes no parameters: ``[fleet]`` in ``study_config.toml`` sets the regions and
the tag prefix. Deleting local state cannot stop billing, because the provider
recovers boxes from their tags; only termination reclaims them.

The exit code is 1 if a region gave no answer, for a plain listing too, because
instances there may still bill. It is also 1 if the prompt is declined.
"""

import sys
from collections.abc import Sequence

from smolbench.serving import provider


def main(argv: Sequence[str] | None = None) -> int:
    """Print the fleet table; terminate instances only with ``--terminate``.

    ``--yes`` skips the confirmation prompt. No local file is deleted.

    Returns:
        1 if confirmation is declined or a region gave no answer, because
        instances there may still bill; otherwise 0.

    Raises:
        SystemExit: On any other word; nothing is listed or terminated.
    """
    given = set(sys.argv[1:] if argv is None else argv)
    if given - {"--terminate", "--yes"}:
        sys.exit("usage: teardown.py [--terminate [--yes]]")

    rows, unanswered = provider.fleet_status()
    print(provider.format_fleet_status(rows, unanswered))
    code = 1 if unanswered else 0

    if "--terminate" not in given:
        print(
            "(read-only listing -- pass --terminate to actually terminate "
            "these instances)"
        )
        return code

    if not rows:
        print("Nothing to terminate.")
        return code

    lanes = sorted(row.get("lane", "?") for row in rows)
    if "--yes" not in given:
        answer = input(
            f"Terminate {len(rows)} instance(s) ({", ".join(lanes)})? [y/N] "
        )
        if answer.strip().lower() not in ("y", "yes"):
            print("Aborted; nothing terminated.")
            return 1

    terminated = provider.teardown_fleet(rows)
    print(f"Terminated {len(terminated)} instance(s).")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
