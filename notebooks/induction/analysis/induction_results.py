"""Accuracy table for the induction study, from a results folder.

    python notebooks/induction/analysis/induction_results.py \\
        notebooks/induction/analysis/configs/iclr.yaml table

Reads ``<data>/induction/<model>/seed=<seed>/<arm>--<run stamp>.yaml``: the
released results, or a ``run_study.py`` run, as a ``fetch`` run of
``smolbench.induction.repro`` downloads them. Checks the folder against the
published runs (``skip_check: true`` for your own run), then writes:

* ``induction_table.tex``: the paper table (``tab:induction-results``) three
  times, with the ``±`` as one sample standard deviation across seeds, two, and
  the half-width of the 95% t confidence interval for the mean (labels ``-2sd``
  and ``-ci95``). One row per model, ladder order, the accuracy of the
  high-density (``intens``), high-density + irrelevant (``noise_intens``) and
  low-density (``extens``) arms, and the two deltas against low density.
* ``induction_table.md``: the same three tables in markdown, with the seeds per
  model.
* ``induction_summary.json``: every number in the tables.

Each output opens with ``CAPTION_NOTE``: the submission's table was improperly
captioned.

Statistics (``smolbench.induction.repro``). A replicate's accuracy is the
fraction of its 9 marks scored correct; a ``null`` score is wrong. A cell is the
mean over seeds and the sample standard deviation over seeds. Bold marks the
row's highest mean, ties included. A delta is ``100 x (a - b)`` in points from
the means rounded to three decimals, as printed.

``TableRun`` lists the keys of a run.
"""

from __future__ import annotations

import json
import sys

from smolbench.experiments.run_config import FilePath, RunModel, run_from_argv
from smolbench.io.tables import accuracy_table, write_texts
from smolbench.induction.repro import (
    DELTAS,
    FAMILIES,
    check_data,
    load_cells,
    load_protocol,
    model_stats,
)

ARMS = ("intens", "noise_intens", "extens")
#: Spread key -> (heading, what ± means in the caption, table label), in output
#: order.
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
        (
            r"$\pm$ the half-width of the $95\%$ $t$ confidence interval "
            r"for the mean"
        ),
        "tab:induction-results-ci95",
    ),
}
#: Opens every output: the published ± is the 1 SD table's, under a wrong
#: caption.
CAPTION_NOTE = (
    "The induction table in the ICLR 2027 submission was improperly "
    "captioned. Its ± is one sample standard deviation across seeds, as in "
    "the 1 SD table here; the captions below state what each ± is."
)
CAPTION = (
    "For induction, LLMs with high density information generally outperform "
    "low density information, even when context length is accounted for by "
    "appending irrelevant information to high density information. Each cell "
    "is the mean accuracy over {n} seeds {spread}."
)


def spread_of(sd: float, n: int, spread: str) -> float:
    """Return the ``±`` spread for one cell.

    Args:
        sd: Sample standard deviation over seeds.
        n: Number of seeds.
        spread: A ``SPREADS`` key.

    Returns:
        ``sd``, ``2 * sd``, or the 95% t half-width ``t * sd / sqrt(n)``, with
        the two-sided t quantile for ``n - 1`` degrees of freedom rounded to
        three decimals (2.045 for 30 seeds).

    Raises:
        ValueError: If ``spread`` is not a ``SPREADS`` key.
    """
    if spread == "sd":
        return sd
    if spread == "2sd":
        return 2 * sd
    if spread != "ci":
        raise ValueError(f"unknown spread {spread!r}; known: {list(SPREADS)}")
    # Late on purpose: importing this script stays free of scipy and numpy.
    from scipy.stats import t  # pylint: disable=import-outside-toplevel

    return round(float(t.ppf(0.975, n - 1)), 3) * sd / n**0.5


def summarise(
    cells: dict[tuple[str, str], dict[int, float]],
) -> dict[str, dict]:
    """Compute per-model cell statistics and deltas in ladder order.

    Models outside the roster follow the roster, in name order.

    Args:
        cells: Mapping of ``(model, arm)`` to ``{seed: accuracy}``, from
            ``repro.load_cells``.

    Returns:
        Mapping of model to ``{"name", "family", "n", "arms", "deltas"}``. Each
        ``arms[arm]`` holds ``mean`` and the ``±`` spread under every
        ``SPREADS`` key (including ``sd``).

    Raises:
        KeyError: If a model lacks one of ``ARMS``.
    """
    names = {key: e["name"] for key, e in load_protocol()["models"].items()}
    family = {m: f for f, ms in FAMILIES for m in ms}
    summary = {}
    for model, stats, deltas in model_stats(cells, ARMS, DELTAS):
        for arm in ARMS:
            if arm not in stats:
                raise KeyError((model, arm))
        n = min(len(cells[model, arm]) for arm in stats)
        summary[model] = {
            "name": names.get(model, model),
            "family": family.get(model, "other"),
            "n": n,
            "arms": {
                arm: {"mean": m, **{k: spread_of(sd, n, k) for k in SPREADS}}
                for arm, (m, sd) in stats.items()
            },
            "deltas": deltas,
        }
    return summary


def latex_tables(summary: dict[str, dict]) -> str:
    """Return the contents of ``induction_table.tex``.

    ``CAPTION_NOTE`` as a comment, then the LaTeX table for each ``SPREADS``
    key.

    Args:
        summary: Output of ``summarise``; every model needs all three arms.
    """
    seeds = "/".join(map(str, sorted({s["n"] for s in summary.values()})))
    deltas = [f"{a}-{b}" for a, b in DELTAS]
    parts = [f"% {CAPTION_NOTE}\n"]
    for key, (heading, text, label) in SPREADS.items():
        caption = CAPTION.format(n=seeds, spread=text)
        table = accuracy_table(
            summary.values(), ARMS, deltas, key, caption, label
        )
        parts.append(f"% ---- ± = {heading} ----\n{table}")
    return "\n".join(parts)


def markdown_table(summary: dict[str, dict], spread: str = "sd") -> str:
    """Return the paper table in markdown, with the seed count per model.

    Args:
        summary: Output of ``summarise``.
        spread: A ``SPREADS`` key.

    Raises:
        KeyError: If a model lacks an arm or a delta of the table.
    """
    head = (
        "| Model | n | high density | high density + irrelevant | "
        "low density | Δ (high − low) | Δ (irrelevant − low) |"
    )
    lines = [head, "|---|---:|---:|---:|---:|---:|---:|"]
    for s in summary.values():
        cells = [s["name"], str(s["n"])]
        for arm in ARMS:
            a = s["arms"].get(arm)
            if not a:
                raise KeyError(arm)
            cells.append(f"{a["mean"]:.3f} ± {a[spread]:.3f}")
        for name in [f"{a}-{b}" for a, b in DELTAS]:
            if name not in s["deltas"]:
                raise KeyError(name)
            cells.append(f"{s["deltas"][name]:+.1f}")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def markdown_tables(summary: dict[str, dict]) -> str:
    """Return the contents of ``induction_table.md``.

    ``CAPTION_NOTE``, then the markdown table for each ``SPREADS`` key.

    Args:
        summary: Output of ``summarise``.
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
        pairs = [
            (f"{arm} {field}", 3, got["arms"][arm][field], ref[arm][field])
            for arm in ARMS
            for field in ("mean", "sd")
        ]
        pairs += [
            (name, 1, points, ref[name])
            for name, points in got["deltas"].items()
        ]
        compared += len(pairs)
        for name, digits, have, want in pairs:
            have, want = f"{have:.{digits}f}", f"{want:.{digits}f}"
            if have != want:
                diffs.append(f"{model} {name}: {have}, published {want}")
    return compared, diffs


class TableRun(RunModel):
    """The keys of this script."""

    #: The results folder.
    data: FilePath
    out: FilePath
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
            print(
                f"data: {len(problems)} problems; set skip_check: true for "
                "your own run"
            )
            return 1
        print(f"data: {a.data} matches the published runs")
    summary = summarise(load_cells(a.data))
    a.out.mkdir(parents=True, exist_ok=True)
    record = {
        "note": CAPTION_NOTE,
        "spreads": {k: v[0] for k, v in SPREADS.items()},
        "models": summary,
    }
    texts = {
        "induction_table.tex": latex_tables(summary),
        "induction_table.md": markdown_tables(summary),
        "induction_summary.json": json.dumps(
            record, indent=1, ensure_ascii=False
        )
        + "\n",
    }
    written = write_texts(a.out, texts)
    print(texts["induction_table.md"])
    compared, diffs = published_mismatches(summary)
    for line in diffs:
        print(f"- {line}")
    print(
        f"{compared - len(diffs)} of {compared} cells match the published table"
    )
    print("Wrote " + ", ".join(str(p) for p in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
