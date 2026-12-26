"""Start the sweep of ``smolbench/deduction/horn/bedrock_sweep.py``.

That module documents the run file and the exit status.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The import below needs the repository root that the lines above put on
# sys.path.
# pylint: disable=wrong-import-position
from smolbench.deduction.horn.bedrock_sweep import main

# pylint: enable=wrong-import-position

if __name__ == "__main__":
    sys.exit(main())
