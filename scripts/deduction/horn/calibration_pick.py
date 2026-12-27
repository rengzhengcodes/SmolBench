"""Pick each model's chain length from its calibration levels.

Reads ``<results_dir>/<spec_key>_m<m>.jsonl`` files (one lem-only calibration
level per file, as ``sweep.py`` / ``bedrock_sweep.py`` write them), fits a
logistic curve of the pass rate against ``log m`` per model over every level
with at least ``min_cells`` scored cells, and reports the level nearest (in log
m) to where the fitted curve crosses ``target``. Models whose fitted curve never
reaches the target on the ladder are "below floor"; those above it everywhere
are "near ceiling". Exception rows are ignored.

usage: calibration_pick.py <config.yaml> <run-name>

    runs:
      picks: {dirs: [<results_dir>, ...], target: 0.7, json_out: out.json}
"""

from __future__ import annotations

import collections
import json
import math
import re
import sys
from pathlib import Path
from typing import Optional

from pydantic import Field

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The imports below need the repository root that the lines above put on
# sys.path.
# pylint: disable=wrong-import-position
from smolbench.deduction.horn.stats import row_lines
from smolbench.experiments.run_config import RunModel, run_from_argv

# pylint: enable=wrong-import-position

_NAME = re.compile(r"^(?P<model>.+)_m(?P<m>\d+)\.jsonl$")


def read_rows(path: Path) -> list[dict]:
    """Return every parsed row from a non-empty line in a JSONL file.

    Splits on ``\\n`` only: a row's text may hold U+0085, U+2028 or U+2029.
    """
    return [json.loads(l) for l in row_lines(path.read_text(encoding="utf-8"))]


def tally(rows: list[dict]) -> tuple[int, int, int, int]:
    """Return (passed, scored, length, exceptions).

    Exception rows are excluded from scored.
    """
    scored = [r for r in rows if r.get("verdict") != "exception"]
    passed = sum(r["verdict"] == "success" for r in scored)
    length = sum(r.get("finish_reason") == "length" for r in scored)
    return passed, len(scored), length, len(rows) - len(scored)


def load_levels(dirs: list[Path]) -> dict[str, dict[int, tuple[int, int, int]]]:
    """Load model -> m -> (passed, scored, length).

    Counts are summed across directories.
    """
    out = collections.defaultdict(dict)
    for path in (f for d in dirs for f in sorted(d.glob("*_m*.jsonl"))):
        if mt := _NAME.match(path.name):
            *counts, _ = tally(read_rows(path))
            if counts[1]:
                m = int(mt["m"])
                prev = out[mt["model"]].get(m, (0, 0, 0))
                out[mt["model"]][m] = tuple(map(sum, zip(prev, counts)))
    return out


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _loglik(
    a: float, b: float, points: list[tuple[float, int, int]], ridge: float
) -> float:
    ll = -0.5 * ridge * (a * a + b * b)
    for x, k, n in points:
        p = min(max(_sigmoid(a + b * x), 1e-12), 1 - 1e-12)
        ll += k * math.log(p) + (n - k) * math.log(1 - p)
    return ll


def fit_logistic(
    points: list[tuple[float, int, int]], ridge: float = 0.05
) -> tuple[float, float]:
    """Fit penalized MLE (a, b) for P(pass) = sigmoid(a + b * x).

    Uses damped Newton steps with backtracking and a small ridge so separable
    data (all pass or all fail) still yields a finite fit.

    Args:
        points: Sequence of (x, passed, n) observations.
    """
    a, b = 0.0, -1.0
    ll = _loglik(a, b, points, ridge)
    for _ in range(200):
        g_a, g_b = -ridge * a, -ridge * b
        h_aa = h_bb = ridge
        h_ab = 0.0
        for x, k, n in points:
            p = _sigmoid(a + b * x)
            w = n * p * (1 - p)
            g_a += k - n * p
            g_b += (k - n * p) * x
            h_aa += w
            h_ab += w * x
            h_bb += w * x * x
        det = h_aa * h_bb - h_ab * h_ab
        da = (h_bb * g_a - h_ab * g_b) / det
        db = (h_aa * g_b - h_ab * g_a) / det
        step = 1.0
        while step > 1e-4:
            ll_new = _loglik(a + step * da, b + step * db, points, ridge)
            if ll_new >= ll:
                break
            step /= 2
        a, b, ll_prev, ll = a + step * da, b + step * db, ll, ll_new
        if abs(ll - ll_prev) < 1e-10:
            break
    return a, b


def pick(
    levels: dict[int, tuple[int, ...]], target: float, min_cells: int
) -> dict:
    """Select the chain length and logistic fit for one model.

    Args:
        levels: Mapping from m to (passed, scored, length, ...).
        target: Target pass rate for choosing m.
        min_cells: Minimum scored cells required for a level to enter the fit.
    """
    full = {m: v for m, v in levels.items() if v[1] >= min_cells}
    if not full:
        return {"status": "no complete level", "levels": {}}
    pts = [(math.log(m), v[0], v[1]) for m, v in sorted(full.items())]
    a, b = fit_logistic(pts)
    logit_t = math.log(target / (1 - target))
    rates = {m: v[0] / v[1] for m, v in full.items()}
    if (
        b >= 0 or abs(b) < 1e-6
    ):  # no decreasing trend: fall back to the closest level
        best = min(full, key=lambda m: (abs(rates[m] - target), -m))
        m_fit = None
    else:
        x_fit = (logit_t - a) / b
        m_fit = math.exp(x_fit)
        best = min(full, key=lambda m: abs(math.log(m) - x_fit))
    status = "ok"
    if max(rates.values()) < target - 0.1 and best == min(full):
        status = "below floor"
    elif min(rates.values()) > target + 0.1 and best == max(full):
        status = "near ceiling"
    return {
        "status": status,
        "chosen_m": best,
        "chosen_rate": round(rates[best], 3),
        "target": target,
        "fitted_m": None if m_fit is None else round(m_fit, 1),
        "fit": {"a": round(a, 3), "b": round(b, 3)},
        "levels": {
            str(m): {
                "pass": round(rates[m], 3),
                "n": full[m][1],
                "length": full[m][2],
            }
            for m in sorted(full)
        },
    }


class PickRun(RunModel):
    """The keys of a pick."""

    #: Folders of calibration rows files.
    dirs: list[str] = Field(min_length=1)
    target: float = 0.70
    min_cells: int = 25
    #: Also write the picks to this JSON file.
    json_out: Optional[str] = None


def main(argv: list[str] | None = None) -> int:
    """Print the calibration pick table and optionally write picks to JSON."""
    a = run_from_argv(PickRun, argv)
    levels = load_levels([Path(d) for d in a.dirs])
    picks = {
        model: pick(lv, a.target, a.min_cells)
        for model, lv in sorted(levels.items())
    }
    ms = sorted({m for lv in levels.values() for m in lv})
    print(
        f"{"model":28s}"
        + "".join(f"{"m"+str(m):>7s}" for m in ms)
        + "   chosen    fitted m  status"
    )
    for model, p in picks.items():
        cells = []
        for m in ms:
            v = levels[model].get(m)
            cells.append(
                (
                    f"{100*v[0]/v[1]:4.0f}{"L" if v[2] else " "}"
                    f"{"" if v[1] >= a.min_cells else "?"}"
                )
                if v
                else "-"
            )
        print(
            f"{model:28s}"
            + "".join(f"{c:>7s}" for c in cells)
            + f"   {p.get("chosen_m", "-"):>6}"
            f"  {p.get("fitted_m", "-")!s:>10}  {p["status"]}"
        )
    print(
        "(pass %; L = cap hits; ? = fewer than the minimum cells, "
        "not used in the fit)"
    )
    if a.json_out:
        Path(a.json_out).write_text(
            json.dumps(picks, indent=1), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
