"""Reasoning length relative to the high-density arm, induction and deduction averaged.

One panel of grouped bars. Each group is a model, plus a ``geomean`` group; each bar is
the ratio of an arm's mean output tokens to the high-density arm of the same model,
averaged over the two benchmarks on the log scale (geometric mean of the induction and
deduction token ratios). High density is the dotted line at 1.

Induction ratios come from the means of the induction reasoning-length table (thousands
of tokens). Deduction ratios come from the released Horn rows through
``horn_results.run_pipeline``. Rows pair by ``PAPER_NAME``; a model without deduction
rows is left out.
No interval is drawn: the induction side has none.

usage: horn_reasoning_figure.py --data DIR [--scoring iclr|default] [--out DIR]
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import horn_results as hr  # noqa: E402

#: Induction reasoning-length table: model -> (high density, high density + whitespace,
#: low density) mean output tokens in thousands.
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

def deduction_ratios(res: hr.Results) -> dict[str, dict[str, float]]:
    """Return model -> arm -> ratio of mean output tokens to lem over shared seeds."""
    out: dict[str, dict[str, float]] = {}
    for model, mr in res.models.items():
        per_seed: dict[str, dict[int, list[float]]] = {a: collections.defaultdict(list) for a in ("lem", "pad", "both")}
        for arm, by_seed in per_seed.items():
            for r in mr.arms[arm]:
                if isinstance(r.get("completion_tokens"), (int, float)):
                    by_seed[int(r["seed"])].append(float(r["completion_tokens"]))
        out[model] = {}
        for arm in ("pad", "both"):
            seeds = sorted(set(per_seed["lem"]) & set(per_seed[arm]))
            if not seeds:
                continue
            base = np.array([np.mean(per_seed["lem"][s]) for s in seeds])
            other = np.array([np.mean(per_seed[arm][s]) for s in seeds])
            out[model][arm] = float(other.mean() / base.mean())
    return out


def combined_ratios(res: hr.Results) -> dict[str, dict[str, tuple[float, float, float]]]:
    """Return paper name -> arm -> (induction ratio, deduction ratio, geometric mean).

    Entries follow ladder order.
    """
    ded = deduction_ratios(res)
    out = {}
    for model in hr.MODELS:
        if model not in ded:
            continue
        h, w, l = INDUCTION[model]
        ind = {"pad": w / h, "both": l / h}
        out[hr.PAPER_NAME[model]] = {
            arm: (ind[arm], d, float(np.sqrt(ind[arm] * d))) for arm, d in ded[model].items()
        }
    return out


def figure(res: hr.Results, out: Path):
    """Save the figure under out and return the combined ratios it draws."""
    import matplotlib.pyplot as plt

    detail = combined_ratios(res)
    arms = (("pad", "high density + irrelevant"), ("both", "low density"))
    labels = list(detail) + ["geomean"]
    xs = np.arange(len(labels))
    width = 0.4
    fig, ax = plt.subplots(figsize=(12, 4))
    for k, (arm, label) in enumerate(arms):
        ys = [v[arm][2] if arm in v else np.nan for v in detail.values()]
        ys.append(float(np.exp(np.nanmean(np.log(ys)))))
        ax.bar(xs + (k - 0.5) * width, ys, width=width, label=label)
    ax.axhline(1.0, linestyle=":", color="black", label="high density")
    ax.set_xticks(xs)
    ax.set_xticklabels(labels, rotation=45, ha="right")
    ax.set_ylabel("normalized reasoning tokens")
    ax.set_ylim(bottom=0)
    ax.legend()
    hr.save_fig(fig, out, "reasoning_length_increase", bbox_inches="tight")
    return detail


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", maxsplit=1)[0])
    ap.add_argument("--data", type=Path, required=True, help="the released results folder")
    ap.add_argument("--scoring", choices=list(hr.SCORING_MODES), default=hr.DEFAULT_SCORING)
    ap.add_argument("--out", type=Path, default=hr.OUT, help="outputs go to <out>/<scoring>/")
    a = ap.parse_args(argv)
    a.out = a.out / a.scoring
    a.out.mkdir(parents=True, exist_ok=True)
    import matplotlib

    matplotlib.use("Agg")
    res = hr.run_pipeline(a.data, scoring=a.scoring)
    detail = figure(res, a.out)
    print("| Model | + irrelevant: induction | deduction | average | low density: induction | deduction | average |")
    print("|---|---|---|---|---|---|---|")
    for name, v in detail.items():
        cells = []
        for arm in ("pad", "both"):
            i, d, g = v.get(arm, (float("nan"),) * 3)
            cells += [f"{(i - 1) * 100:+,.0f}%", f"{(d - 1) * 100:+,.0f}%", f"{(g - 1) * 100:+,.0f}%"]
        print(f"| {name} | " + " | ".join(cells) + " |")
    print(f"\nWrote {a.out / 'reasoning_length_increase.png'} and .pdf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
