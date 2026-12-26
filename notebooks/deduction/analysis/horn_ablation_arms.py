"""Ablation control arms (rep, tjunk) next to the paper's four arms.

The arms are on Bedrock and Haiku.

Reads the per-cell verdicts in ``notebooks/deduction/ablations/`` and writes
``notebooks/deduction/ablations/ablation_table.md``:

* Bedrock: one row per model at its paper chain length m. Pass rates of lem,
  pad, disc and both (the September 2026 cells behind the paper table) and of
  rep and tjunk (run in November 2026 with the same settings and the iclr
  scoring rule), followed by the seed-paired deltas rep - lem, rep - pad,
  tjunk - pad and both - tjunk.
* Haiku 4.5 at m = 160: pass rate per arm over the cells that completed (one
  replicate), and the lem calibration ladder.

Statistics are those of ``horn_results.py``: the unit is the per-seed pass rate
(mean over replicates), a delta is the mean seed-paired difference in points
with a 95% percentile bootstrap CI and a sign-flip p-value
(``smolbench.deduction.horn.stats.contrast``).

usage: ``horn_ablation_arms.py [<config.yaml> <run-name>]``; the one key is
``ablations``, the folder of cells.
"""

from __future__ import annotations

import csv
import random
from collections import defaultdict
from pathlib import Path

from smolbench.experiments.run_config import FilePath, RunModel, run_from_argv
from smolbench.deduction.horn.stats import contrast, format_p, pass_rate
from smolbench.io.tables import md_table

ABLATIONS = Path(__file__).resolve().parents[1] / "ablations"
BEDROCK_ARMS = ("lem", "pad", "disc", "both", "rep", "tjunk")
HAIKU_ARMS = (
    "lem",
    "pad",
    "disc",
    "both",
    "fwd",
    "tjunk",
    "rep",
    "marked-lemma",
)
CONTRASTS = (
    ("rep", "lem"),
    ("rep", "pad"),
    ("tjunk", "pad"),
    ("both", "tjunk"),
)
BELOW_FLOOR = {"ministral-3-8b", "ministral-3-3b"}


def bedrock_table(path: Path, rng: random.Random) -> str:
    """Return the Markdown table of the Bedrock models, in file order."""
    cells: dict[str, dict[str, dict[int, list[bool]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    m_of: dict[str, int] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            cells[r["model"]][r["arm"]][int(r["seed"])].append(
                r["verdict"] == "success"
            )
            m_of[r["model"]] = int(r["m"])
    heads = ["model", "m", *BEDROCK_ARMS, *(f"{a} − {b}" for a, b in CONTRASTS)]
    rows = []
    for model, arms in cells.items():
        flag = " †" if model in BELOW_FLOOR else ""
        rates = [f"{pass_rate(arms[a]):.1f}" for a in BEDROCK_ARMS]
        deltas = []
        for a, b in CONTRASTS:
            mean, lo, hi, p, n = contrast(arms[a], arms[b], rng)
            deltas.append(
                f"{mean:+.1f} [{lo:+.1f}, {hi:+.1f}] {format_p(p, n)}"
            )
        rows.append([model + flag, str(m_of[model]), *rates, *deltas])
    # Joined by hand: md_table writes an empty cell as one space, here two.
    return md_table(heads, []) + "".join(f"| {" | ".join(r)} |\n" for r in rows)


def haiku_tables(cells_path: Path, calib_path: Path) -> str:
    """Return Markdown tables for the Haiku arms and lem calibration ladder.

    The arms are those at m = 160.
    """
    by_arm: dict[str, list[bool]] = defaultdict(list)
    with cells_path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            by_arm[r["arm"]].append(r["verdict"] == "success")
    arms = []
    for a in HAIKU_ARMS:
        v = by_arm.get(a, [])
        arms.append([a, f"{100 * sum(v) / max(1, len(v)):.1f}", str(len(v))])
    ladder: dict[int, list[bool]] = defaultdict(list)
    with calib_path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ladder[int(r["m"])].append(r["verdict"] == "success")
    steps = [[str(m), f"{sum(v)}/{len(v)}"] for m, v in sorted(ladder.items())]
    return (
        md_table(["arm", "pass", "n"], arms)
        + "\n"
        + md_table(["m", "lem pass"], steps)
    )


class AblationRun(RunModel):
    """The keys of this script."""

    #: The folder of cell files, where the table is written.
    ablations: FilePath = ABLATIONS


def main(argv: list[str] | None = None) -> None:
    """Write ablation_table.md next to the cell files and print it."""
    a = run_from_argv(AblationRun, argv)
    text = (
        "# Ablation arms\n\n## Bedrock (300 cells per arm, "
        "100 seeds × 3 replicates)\n\n"
        + bedrock_table(a.ablations / "bedrock_cells.csv", random.Random(0))
        + "\n† below the calibration floor (lem < 60% at m = 1).\n\n"
        + "## Haiku 4.5, m = 160 (completed cells, 1 replicate)\n\n"
        + haiku_tables(
            a.ablations / "haiku_m160_cells.csv",
            a.ablations / "haiku_calibration.csv",
        )
    )
    (a.ablations / "ablation_table.md").write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    main()
