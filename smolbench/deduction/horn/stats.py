"""Pass rates and seed-paired contrasts for Horn result rows.

Rows are the JSONL records that ``sweep.py`` and ``bedrock_sweep.py`` in this
folder write (fields ``model``, ``spec_key``, ``rung``, ``arm``, ``seed``,
``rep``, ``verdict``). The unit of analysis is the theory seed: a seed's pass
rate in an arm is the mean over its replicates, and two arms are compared on the
seeds they share.
"""

from __future__ import annotations

import collections
import itertools
import json
import random
from collections.abc import Iterable, Iterator
from pathlib import Path

from .render import ARMS

#: ``(model, rung) -> arm -> seed -> [pass per replicate]``.
Cells = dict[tuple[str, str], dict[str, dict[int, list[bool]]]]

#: (a, b) -> contrast "a-b", all relative to the low-density arm.
DELTAS = (("lem", "both"), ("pad", "both"), ("disc", "both"))

#: Resume key of a row: the model, then ``Cell.key`` of the sweep script; the
#: order matters.
KEY_FIELDS = ("model", "rung", "arm", "seed", "rep")

N_BOOT = 5000
N_SIGN_FLIP = 20000


def model_key(row: dict) -> str:
    """Return the roster key when in row, otherwise the served model name."""
    return row.get("spec_key") or row["model"]


def row_key(row: dict) -> tuple:
    """Return the values of `KEY_FIELDS` in `row`, None for a field it lacks."""
    return tuple(row.get(f) for f in KEY_FIELDS)


def row_lines(text: str) -> list[str]:
    """Return the non-blank lines of a rows file's text, split on ``\\n`` only.

    ``str.splitlines`` would also split on U+0085, U+2028 and U+2029, which
    ``json.dumps`` (``ensure_ascii=False``) leaves unescaped inside a string.
    """
    return [line for line in text.split("\n") if line.strip()]


def parse_rows(
    lines: Iterable[str], dropped: collections.Counter | None = None
) -> Iterator[dict]:
    """Yield the rows in `lines`, leaving out blank and torn ones.

    Count torn ones.
    """
    for line in lines:
        if line.strip():
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                if dropped is not None:
                    dropped["unparsable"] += 1


def load_rows(paths: list[Path]) -> tuple[Cells, dict[str, int]]:
    """Group rows by model and rung, one row per (model, rung, arm, seed, rep).

    Exception rows are infrastructure failures and are dropped. When a cell
    appears more than once (a resumed run or back-fill file), the first row read
    wins.

    Returns:
        A pair (cells, dropped) mapping cells and counts of dropped rows by
        reason.
    """
    seen: set[tuple] = set()
    dropped: collections.Counter = collections.Counter()
    cells: Cells = {}
    for path in paths:
        lines = row_lines(Path(path).read_text(encoding="utf-8"))
        for r in parse_rows(lines, dropped):
            if r.get("verdict") == "exception":
                dropped["exception"] += 1
                continue
            # Not ``row_key``: merges a model's ids by spec_key and requires
            # integer seeds.
            key = (
                model_key(r),
                r["rung"],
                r["arm"],
                int(r["seed"]),
                int(r["rep"]),
            )
            if key in seen:
                dropped["duplicate"] += 1
                continue
            seen.add(key)
            seeds = cells.setdefault(key[:2], {}).setdefault(key[2], {})
            seeds.setdefault(key[3], []).append(r["verdict"] == "success")
    return cells, dict(dropped)


def pass_rate(arm: dict[int, list[bool]]) -> float:
    """Return the mean over seeds of the per-seed pass rate, in percent."""
    if not arm:
        raise ValueError("pass_rate: the arm has no rows")
    return 100 * sum(sum(v) / len(v) for v in arm.values()) / len(arm)


def contrast(
    a: dict[int, list[bool]], b: dict[int, list[bool]], rng: random.Random
) -> tuple[float, float, float, float, int]:
    """Compute the seed-paired difference a - b in percentage points.

    Returns:
        A tuple (mean, lo, hi, p, n_seeds) with the mean difference, a 95%
        percentile bootstrap CI over seeds, a two-sided sign-flip permutation
        p-value (exact up to 16 seeds, else Monte Carlo), and the number of
        shared seeds.
    """
    seeds = sorted(set(a) & set(b))
    d = [100 * (sum(a[s]) / len(a[s]) - sum(b[s]) / len(b[s])) for s in seeds]
    n = len(d)
    if n == 0:
        return float("nan"), float("nan"), float("nan"), float("nan"), 0
    mean = sum(d) / n
    bs = sorted(sum(rng.choice(d) for _ in range(n)) / n for _ in range(N_BOOT))
    lo, hi = bs[int(0.025 * N_BOOT)], bs[int(0.975 * N_BOOT) - 1]
    obs = abs(mean)
    if n <= 16:
        hits = sum(
            abs(sum(s * x for s, x in zip(signs, d))) / n >= obs - 1e-9
            for signs in itertools.product((1, -1), repeat=n)
        )
        p = hits / 2**n
    else:
        hits = sum(
            abs(sum(rng.choice((1, -1)) * x for x in d)) / n >= obs - 1e-9
            for _ in range(N_SIGN_FLIP)
        )
        p = hits / N_SIGN_FLIP
    return mean, lo, hi, p, n


def format_p(p: float, n_seeds: int) -> str:
    """Format a p-value for printing.

    A Monte Carlo p-value of 0 indicates p < 1 / N_SIGN_FLIP.
    """
    if p == 0 and n_seeds > 16:
        return f"p<{1 / N_SIGN_FLIP:.0e}"
    return f"p={p:.4f}"


def arm_order(arm: str) -> int:
    """Return the sort key placing standard arms in order and others last."""
    return ARMS.index(arm) if arm in ARMS else len(ARMS)
