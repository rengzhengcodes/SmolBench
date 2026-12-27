"""Run the sizing report under a banner that attributes its output.

``run_all.py`` takes no arguments; it reads the pilot replicates of the
study's results tree.
"""

import sys
from pathlib import Path

# The sibling scripts import each other by bare name.
sys.path.insert(0, str(Path(__file__).resolve().parent))

# The path line above must run before a sibling is imported.
# pylint: disable=wrong-import-position
import power_analysis
import study_design

# pylint: enable=wrong-import-position


def main(results_dir: Path = study_design.RESULTS_DIR) -> int:
    """Run the report on ``results_dir`` and return zero.

    Every failure propagates as an exception.
    """
    name = power_analysis.__name__
    print(f"\n{"=" * 78}\n{name}\n{"=" * 78}", flush=True)
    power_analysis.main(results_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
