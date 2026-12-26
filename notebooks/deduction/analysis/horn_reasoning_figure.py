"""Reasoning length relative to the high-density arm.

Induction and deduction are averaged.

One panel of grouped bars. Each group is a model, plus a ``geomean`` group; each
bar is the ratio of an arm's mean output tokens to the high-density arm of the
same model, averaged over the two benchmarks on the log scale (geometric mean of
the induction and deduction token ratios). High density is the dotted line at 1.

Induction ratios come from the means of the induction reasoning-length table
(thousands of tokens). Deduction ratios come from the released Horn rows through
``horn_results.run_pipeline``. Rows pair by ``PAPER_NAME``; a model without
deduction rows is left out. No interval is drawn: the induction side has none.

``make_figures.py`` calls ``run`` once per scoring mode.
"""

from __future__ import annotations

import collections
from pathlib import Path

import numpy as np

import horn_results as hr

from smolbench.io import tables
from smolbench.io.figures import ratio_figure

#: Induction reasoning-length table: model -> (high density, high density +
#: whitespace, low density) mean output tokens in thousands.
INDUCTION = {
    "gemma-4-e2b": (0.58, 0.48, 3.97),
    "gemma-4-12b": (3.19, 4.84, 46.16),
    "gemma-4-31b": (0.61, 1.02, 5.05),
    "nemotron-3-nano-4b": (0.31, 0.28, 8.96),
    "nemotron-3-nano-30b-a3b": (0.80, 0.92, 16.88),
    "nemotron-3-super-120b-a12b": (0.23, 0.27, 24.11),
    "qwen3.5-27b": (1.23, 1.11, 29.07),
    "qwen3.5-122b-a10b": (1.27, 1.41, 18.38),
    "qwen3.5-397b-a17b": (1.41, 1.42, 21.21),
    "deepseek-v4-flash": (0.84, 0.69, 5.05),
    "deepseek-v3.1": (0.49, 0.76, 2.04),
    "glm-4.7-flash": (2.17, 8.15, 35.66),
    # The induction table labels this row GLM-4.5-Air; it is GLM-4.7.
    "glm-4.7": (2.18, 2.25, 15.30),
    "ministral-3-3b": (2.64, 2.81, 13.00),
    "ministral-3-8b": (1.23, 4.33, 9.74),
    "ministral-3-14b": (6.41, 8.00, 22.00),
}


def seed_tokens(rows: list[dict]) -> dict[int, list[float]]:
    """Return seed -> output tokens of each replicate that has a number."""
    by_seed: dict[int, list[float]] = collections.defaultdict(list)
    for r in rows:
        if isinstance(r.get("completion_tokens"), (int, float)):
            by_seed[int(r["seed"])].append(float(r["completion_tokens"]))
    return by_seed


def combined_ratios(
    models: dict[str, hr.ModelRows],
) -> dict[str, dict[str, tuple[float, float, float]]]:
    """Return paper name -> arm -> ratios.

    The ratios are (induction ratio, deduction ratio, geometric mean). A ratio
    is mean output tokens over those of lem; in deduction, over the seeds both
    arms have. Entries follow ladder order.
    """
    tokens = {
        model: [seed_tokens(mr.arms[arm]) for arm in ("lem", "pad", "both")]
        for model, mr in models.items()
    }
    out = {}
    for model in hr.MODELS:
        if model not in tokens:
            continue
        out[hr.PAPER_NAME[model]] = ratios = {}
        high, *others = INDUCTION[model]
        lem, *arms = tokens[model]
        for arm, thousands, by_seed in zip(("pad", "both"), others, arms):
            # Sorted, because the order of the float sums sets their last bits.
            if seeds := sorted(lem.keys() & by_seed.keys()):
                base = np.mean([np.mean(lem[s]) for s in seeds])
                mean = np.mean([np.mean(by_seed[s]) for s in seeds])
                ind, ded = thousands / high, float(mean / base)
                ratios[arm] = (ind, ded, float(np.sqrt(ind * ded)))
    return out


def figure(
    detail: dict[str, dict[str, tuple[float, float, float]]], out: Path
) -> None:
    """Save the figure of the combined ratios under out."""
    ratios = {}
    for arm, label in (
        ("pad", "high density + irrelevant"),
        ("both", "low density"),
    ):
        ys = [v[arm][2] if arm in v else np.nan for v in detail.values()]
        ratios[label] = [*ys, float(np.exp(np.nanmean(np.log(ys))))]
    ratio_figure(
        [*detail, "geomean"],
        ratios,
        "high density",
        "normalized reasoning tokens",
        out,
        "reasoning_length_increase",
    )


def run(data: Path, scoring: str, out: Path) -> None:
    """Save the figure into ``out`` and print its ratios."""
    out.mkdir(parents=True, exist_ok=True)
    detail = combined_ratios(hr.run_pipeline(data, scoring)[0])
    figure(detail, out)
    heads = [
        "Model",
        "+ irrelevant: induction",
        "deduction",
        "average",
        "low density: induction",
        "deduction",
        "average",
    ]
    rows = [
        [
            name,
            *(
                f"{(x - 1) * 100:+,.0f}%"
                for arm in ("pad", "both")
                for x in v.get(arm, (float("nan"),) * 3)
            ),
        ]
        for name, v in detail.items()
    ]
    print(tables.md_table(heads, rows), end="")
    print(f"\nWrote {out / "reasoning_length_increase.png"} and .pdf")
