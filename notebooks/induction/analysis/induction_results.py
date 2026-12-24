"""Accuracy table for the induction study, from a results folder.

    python notebooks/induction/analysis/induction_results.py notebooks/induction/analysis/configs/iclr.yaml table

Reads ``<data>/induction/<model>/seed=<seed>/<arm>--<run stamp>.yaml``: the released
results, or a ``run_study.py`` run, as a ``fetch`` run of ``smolbench.induction.repro``
downloads them. Checks the folder against the published runs (``skip_check: true`` for
your own run), then writes:

* ``induction_table.tex``: the paper table (``tab:induction-results``) three times, with
  the ``±`` as one sample standard deviation across seeds, two, and the half-width of the
  95% t confidence interval for the mean (labels ``-2sd`` and ``-ci95``). One row per
  model, ladder order, the accuracy of the high-density (``intens``), high-density +
  irrelevant (``noise_intens``) and low-density (``extens``) arms, and the two deltas
  against low density.
* ``induction_table.md``: the same three tables in markdown, with the seeds per model.
* ``induction_summary.json``: every number in the tables.

Each output opens with ``CAPTION_NOTE``: the submission's table was improperly captioned.

Statistics (``smolbench.induction.repro``). A replicate's accuracy is the fraction of its 9
marks scored correct; a ``null`` score is wrong. A cell is the mean over seeds and the
sample standard deviation over seeds. Bold marks the row's highest mean, ties included. A
delta is ``100 x (a - b)`` in points from the means rounded to three decimals, as printed.

``TableRun`` lists the keys of a run.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated

from pydantic import Field

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

# pylint: disable=wrong-import-position
from smolbench.core.run_config import RunModel, run_from_argv  # noqa: E402
from smolbench.induction.repro import (  # noqa: E402
    DELTAS,
    cell_stats,
    check_data,
    delta,
    load_cells,
    load_protocol,
)

#: Family -> models, small to large, in the paper's family order.
FAMILIES = (
    ("Gemma 4", ("gemma-4-e2b", "gemma-4-12b", "gemma-4-31b")),
    (
        "Nemotron 3",
        ("nemotron-3-nano-4b", "nemotron-3-nano-30b-a3b", "nemotron-3-super-120b-a12b"),
    ),
    ("Qwen3.5", ("qwen3.5-27b", "qwen3.5-122b-a10b", "qwen3.5-397b-a17b")),
    ("DeepSeek", ("deepseek-v4-flash", "deepseek-v3.1")),
    ("GLM", ("glm-4.7-flash", "glm-4.7")),
    ("Ministral 3", ("ministral-3-3b", "ministral-3-8b", "ministral-3-14b")),
)
ARMS = ("intens", "noise_intens", "extens")
#: Spread key -> (heading, what ± means in the caption, table label), in output order.
SPREADS = {
    "sd": (
        "1 SD",
        r"$\pm$ one sample standard deviation across seeds",
        "tab:induction-results",
    ),
    "2sd": (
        "2 SD",
        r"$\pm$ two sample standard deviations across seeds",
        "tab:induction-results-2sd",
    ),
    "ci": (
        "95% CI",
        r"$\pm$ the half-width of the $95\%$ $t$ confidence interval for the mean",
        "tab:induction-results-ci95",
    ),
}
#: Opens every output: the published ± is the 1 SD table's, under a wrong caption.
CAPTION_NOTE = (
    "The induction table in the ICLR 2027 submission was improperly captioned. Its ± is "
    "one sample standard deviation across seeds, as in the 1 SD table here; the captions "
    "below state what each ± is."
)
HEADER = r"""\begin{table}[t]
    \centering
    \footnotesize
    LLM Induction Accuracy
    \begin{tabular}{lcccrr}
        \toprule
        Model
            & \makecell{high density}
            & \makecell{high density \\ $+$ irrelevant}
            & \makecell{low density}
            & \makecell{$\Delta$ (high \\ $-$ low)}
            & \makecell{$\Delta$ (irrelevant \\ $-$ low)} \\
        \hline"""
CAPTION = (
    "For induction, LLMs with high density information generally outperform low "
    "density information, even when context length is accounted for by appending "
    "irrelevant information to high density information. Each cell is the mean "
    "accuracy over {n} seeds {spread}."
)


def spread_of(sd: float, n: int, spread: str) -> float:
    """Return the ``±`` spread for one cell.

    Args:
        sd: Sample standard deviation over seeds.
        n: Number of seeds.
        spread: A ``SPREADS`` key.

    Returns:
        ``sd``, ``2 * sd``, or the 95% t half-width ``t * sd / sqrt(n)``, with the
        two-sided t quantile for ``n - 1`` degrees of freedom rounded to three decimals
        (2.045 for 30 seeds).
    """
    if spread == "sd":
        return sd
    if spread == "2sd":
        return 2 * sd
    from scipy.stats import t  # pylint: disable=import-outside-toplevel

    return round(float(t.ppf(0.975, n - 1)), 3) * sd / n**0.5


def summarise(cells: dict[tuple[str, str], dict[int, float]]) -> dict[str, dict]:
    """Compute per-model cell statistics and deltas in ladder order.

    Models outside the roster follow the roster, in name order.

    Args:
        cells: Mapping of ``(model, arm)`` to ``{seed: accuracy}``, from
            ``repro.load_cells``.

    Returns:
        Mapping of model to ``{"name", "family", "n", "arms", "deltas"}``. Each
        ``arms[arm]`` holds ``mean`` and the ``±`` spread under every ``SPREADS`` key
        (including ``sd``).
    """
    names = {key: e["name"] for key, e in load_protocol()["models"].items()}
    family = {m: f for f, ms in FAMILIES for m in ms}
    found = {m for m, _ in cells}
    order = [m for _, ms in FAMILIES for m in ms if m in found] + sorted(
        found - set(family)
    )
    summary = {}
    for model in order:
        stats = {
            arm: cell_stats(cells[model, arm]) for arm in ARMS if (model, arm) in cells
        }
        n = min(len(cells[model, arm]) for arm in stats)
        summary[model] = {
            "name": names.get(model, model),
            "family": family.get(model, "other"),
            "n": n,
            "arms": {
                arm: {"mean": m, **{k: spread_of(sd, n, k) for k in SPREADS}}
                for arm, (m, sd) in stats.items()
            },
            "deltas": {
                f"{a}-{b}": delta(stats[a][0], stats[b][0])
                for a, b in DELTAS
                if a in stats and b in stats
            },
        }
    return summary


def fmt_delta(points: float) -> str:
    """Format a delta to one decimal place, wrapping negatives in math mode.

    Args:
        points: Delta in points.

    Returns:
        LaTeX string for the cell.
    """
    return f"{points:.1f}" if points >= 0 else f"$-{abs(points):.1f}$"


def latex_table(summary: dict[str, dict], spread: str = "sd") -> str:
    """Render the paper table in LaTeX for one kind of ``±`` spread.

    Args:
        summary: Output of ``summarise``; every model needs all three arms.
        spread: A ``SPREADS`` key.

    Returns:
        The LaTeX ``table`` environment.
    """
    rows = []
    previous = None
    for s in summary.values():
        best = max(a["mean"] for a in s["arms"].values())
        cells = [s["name"]]
        for arm in ARMS:
            a = s["arms"][arm]
            body = f"{a['mean']:.3f} \\pm {a[spread]:.3f}"
            cells.append(f"$\\mathbf{{{body}}}$" if a["mean"] == best else f"${body}$")
        cells += [fmt_delta(s["deltas"][f"{a}-{b}"]) for a, b in DELTAS]
        rows.append(
            (r"\addlinespace" if previous not in (None, s["family"]) else None, cells)
        )
        previous = s["family"]
    widths = [max(len(cells[i]) for _, cells in rows) for i in range(6)]
    lines = [HEADER]
    for rule, cells in rows:
        if rule:
            lines.append(f"        {rule}")
        padded = [cells[0].ljust(widths[0])] + [
            c.rjust(w) for c, w in zip(cells[1:], widths[1:])
        ]
        lines.append("        " + " & ".join(padded) + r" \\")
    seeds = sorted({s["n"] for s in summary.values()})
    _, text, label = SPREADS[spread]
    lines += [
        r"        \bottomrule",
        r"    \end{tabular}",
        f"    \\caption{{{CAPTION.format(n='/'.join(map(str, seeds)), spread=text)}}}",
        f"    \\label{{{label}}}",
        r"\end{table}",
    ]
    return "\n".join(lines) + "\n"


def latex_tables(summary: dict[str, dict]) -> str:
    """Render ``CAPTION_NOTE`` as a comment, then the LaTeX table for each ``SPREADS`` key.

    Args:
        summary: Output of ``summarise``.

    Returns:
        Contents of ``induction_table.tex``.
    """
    parts = [f"% {CAPTION_NOTE}\n"]
    parts += [
        f"% ---- ± = {heading} ----\n" + latex_table(summary, k)
        for k, (heading, _, _) in SPREADS.items()
    ]
    return "\n".join(parts)


def markdown_table(summary: dict[str, dict], spread: str = "sd") -> str:
    """Render the paper table in markdown, with the seed count per model.

    Args:
        summary: Output of ``summarise``.
        spread: A ``SPREADS`` key.

    Returns:
        A markdown table.
    """
    head = "| Model | n | high density | high density + irrelevant | low density | Δ (high − low) | Δ (irrelevant − low) |"
    lines = [head, "|---|---:|---:|---:|---:|---:|---:|"]
    for s in summary.values():
        cells = [s["name"], str(s["n"])]
        for arm in ARMS:
            a = s["arms"].get(arm)
            cells.append(f"{a['mean']:.3f} ± {a[spread]:.3f}" if a else "")
        cells += [
            f"{s['deltas'][f'{a}-{b}']:+.1f}" if f"{a}-{b}" in s["deltas"] else ""
            for a, b in DELTAS
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def markdown_tables(summary: dict[str, dict]) -> str:
    """Render ``CAPTION_NOTE``, then the markdown table for each ``SPREADS`` key.

    Args:
        summary: Output of ``summarise``.

    Returns:
        Contents of ``induction_table.md``.
    """
    parts = [f"> {CAPTION_NOTE}\n"]
    parts += [
        f"## ± = {heading}\n\n{text}\n\n" + markdown_table(summary, k)
        for k, (heading, text, _) in SPREADS.items()
    ]
    return "\n".join(parts)


def published_mismatches(summary: dict[str, dict]) -> tuple[int, list[str]]:
    """Compare printed cells (mean, sd, deltas) with the published table.

    Args:
        summary: Output of ``summarise``.

    Returns:
        ``(cells compared, one line per cell that differs)``.
    """
    compared, diffs = 0, []
    for model, e in load_protocol()["models"].items():
        if model not in summary:
            continue
        got, ref = summary[model], e["results"]
        for arm in ARMS:
            for field in ("mean", "sd"):
                compared += 1
                want, have = f"{ref[arm][field]:.3f}", f"{got['arms'][arm][field]:.3f}"
                if want != have:
                    diffs.append(f"{model} {arm} {field}: {have}, published {want}")
        for name, have in got["deltas"].items():
            compared += 1
            if f"{have:.1f}" != f"{ref[name]:.1f}":
                diffs.append(f"{model} {name}: {have:.1f}, published {ref[name]:.1f}")
    return compared, diffs


def write_outputs(summary: dict[str, dict], out: Path) -> list[Path]:
    """Write the LaTeX table, markdown table, and JSON summary under ``out``.

    Args:
        summary: Output of ``summarise``.
        out: Output directory, created if missing.

    Returns:
        The paths of the files written.
    """
    out.mkdir(parents=True, exist_ok=True)
    written = [
        out / "induction_table.tex",
        out / "induction_table.md",
        out / "induction_summary.json",
    ]
    written[0].write_text(latex_tables(summary), encoding="utf-8")
    written[1].write_text(markdown_tables(summary), encoding="utf-8")
    record = {
        "note": CAPTION_NOTE,
        "spreads": {k: v[0] for k, v in SPREADS.items()},
        "models": summary,
    }
    written[2].write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return written


class TableRun(RunModel):
    """The keys of this script."""

    #: The results folder.
    data: Annotated[Path, Field(strict=False)]
    out: Annotated[Path, Field(strict=False)]
    #: Do not check the data against the published runs.
    skip_check: bool = False


def main(argv: list[str] | None = None) -> int:
    """Check the data, then write and print the tables.

    Args:
        argv: ``<config.yaml> <run-name>``; ``None`` reads ``sys.argv``.

    Returns:
        Exit status: 1 when the data check fails, 0 otherwise.
    """
    a = run_from_argv(TableRun, argv)
    if not a.skip_check:
        problems = check_data(a.data)
        if problems:
            for p in problems[:20]:
                print(f"data: {p}")
            print(f"data: {len(problems)} problems; set skip_check: true for your own run")
            return 1
        print(f"data: {a.data} matches the published runs")
    summary = summarise(load_cells(a.data))
    written = write_outputs(summary, a.out)
    print(markdown_tables(summary))
    compared, diffs = published_mismatches(summary)
    for line in diffs:
        print(f"- {line}")
    print(f"{compared - len(diffs)} of {compared} cells match the published table")
    print("Wrote " + ", ".join(str(p) for p in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
