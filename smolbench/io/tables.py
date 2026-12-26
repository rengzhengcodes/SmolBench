"""LaTeX tables, and the markdown helpers that share their formatting.

Used by the analysis scripts under ``notebooks/``. A script passes numbers,
headings and captions and gets the table back as text, which it saves with
``write_texts``.
"""

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

# ------------------------------------------------------------------------------
# shared


def tabular(
    align: str, heads: Sequence[str], groups: Iterable[Iterable[Sequence[str]]]
) -> str:
    """Return a newline-terminated booktabs ``tabular``.

    The groups have ``\\addlinespace`` between them.

    Args:
        align: Column specification, such as ``"lrr"``.
        groups: Groups of rows; a row is its cells.
    """

    def line(cells: Sequence[str]) -> str:
        return " & ".join(cells) + " \\\\"

    lines = [
        f"\\begin{{tabular}}{{{align}}}",
        "\\toprule",
        line(heads),
        "\\midrule",
    ]
    for i, group in enumerate(groups):
        if i:
            lines.append("\\addlinespace")
        lines += [line(row) for row in group]
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines) + "\n"


def md_table(heads: list[str], rows: list[list[str]]) -> str:
    """Format a newline-terminated markdown table.

    Empty cells render as one space.
    """
    lines = [
        "| " + " | ".join(heads) + " |",
        "|" + "|".join(["---"] * len(heads)) + "|",
    ]
    lines += [
        "|" + "".join(f" {c} |" if c else " |" for c in row) for row in rows
    ]
    return "\n".join(lines) + "\n"


def stars(p: float) -> str:
    """Return the significance stars of a p-value, none for NaN."""
    if p != p:
        return ""
    return "***" if p < 0.001 else "**" if p < 0.01 else "*" if p < 0.05 else ""


def best_worst(arms: Mapping[str, dict]) -> tuple[str | None, str | None]:
    """Return the arms with the highest and lowest ``mean``.

    Return ``(None, None)`` when all tie.
    """
    vals = {a: s["mean"] for a, s in arms.items() if s["mean"] is not None}
    if len(vals) < 2 or len(set(vals.values())) == 1:
        return None, None
    return max(vals, key=vals.get), min(vals, key=vals.get)


def half_width(cell: dict, spread: str) -> float:
    """Return the ``±`` of a cell.

    The ``±`` is the cell's ``sd``, or half its ``lo`` to ``hi`` interval for
    ``"ci"``.
    """
    if spread == "sd":
        return cell["sd"]
    if spread != "ci":
        raise ValueError(f"unknown spread {spread!r}; known: sd, ci")
    return (cell["hi"] - cell["lo"]) / 2


def write_texts(out: Path, texts: Mapping[str, str]) -> list[Path]:
    """Write each ``file name -> text`` into the existing folder ``out``.

    Return the paths in order.
    """
    for name, text in texts.items():
        (out / name).write_text(text, encoding="utf-8")
    return [out / name for name in texts]


# ---------------------------------------------------------------------------
# deduction


def pass_rate_table(
    summary: Mapping[str, dict],
    families: Iterable[tuple[str, Sequence[str]]],
    names: Mapping[str, str],
    arms: Mapping[str, str],
    deltas: Mapping[tuple[str, str], str],
    spread: str,
    *,
    flags: Mapping[str, str] | None = None,
    plain: bool = False,
) -> str:
    """Format pass rates per arm and paired deltas, one row per model.

    Args:
        summary: Model -> ``{"m", "n", "arms", "deltas"}``. ``arms[arm]`` holds
            ``mean`` (None for no data), ``sd``, ``lo`` and ``hi``;
            ``deltas["a-b"]`` holds ``mean``, ``lo``, ``hi``, ``p``, ``n_seeds``
            and optionally ``holm``. A model of ``families`` that is absent
            prints as "not run".
        families: ``(family, models)`` in row order.
        names: Model -> first column.
        arms: Arm -> column heading, in column order.
        deltas: ``(a, b)`` -> heading of the column "a minus b", in column
            order.
        spread: ``"sd"`` for standard deviation or ``"ci"`` for 95% CI
            half-width.
        flags: Model -> letters set as a superscript on its name.
        plain: One flat column of models with no family rows, no ``m`` or ``n``,
            and deltas as point values with no bold, italic, stars, daggers, or
            CIs.
    """
    with_n = not plain
    ncol = 1 + (0 if plain else 1) + with_n + len(arms) + len(deltas)
    heads = ["Model"] + ([] if plain else ["$m$"]) + (["$n$"] if with_n else [])
    heads += [*arms.values(), *deltas.values()]
    align = "l" + ("" if plain else "r") + ("r" if with_n else "")
    align += "c" * len(arms) + "r" * len(deltas)
    not_run = f"\\multicolumn{{{ncol - 1}}}{{l}}{{\\textit{{not run}}}}"
    groups: list[list[list[str]]] = []
    for family, models in families:
        rows = (
            []
            if plain
            else [[f"\\multicolumn{{{ncol}}}{{l}}{{\\emph{{{family}}}}}"]]
        )
        for model in models:
            s = summary.get(model)
            name = names[model]
            if s is None:
                rows.append([name, not_run])
                continue
            if flags and flags.get(model):
                name += f"$^{{{flags[model]}}}$"
            row = [name] + ([] if plain else [str(s["m"])])
            if with_n:
                row.append(str(s["n"]))
            best = worst = None
            if not plain:
                best, worst = best_worst({a: s["arms"][a] for a in arms})
            for arm in arms:
                st = s["arms"][arm]
                if st["mean"] is None:
                    row.append("--")
                    continue
                cell = f"{st["mean"]:.3f} \\pm {half_width(st, spread):.3f}"
                if arm == best:
                    cell = f"\\mathbf{{{cell}}}"
                elif arm == worst:
                    cell = f"\\mathit{{{cell}}}"
                row.append(f"${cell}$")
            for a, b in deltas:
                d = s["deltas"][f"{a}-{b}"]
                if d["n_seeds"] == 0:
                    row.append("--")
                elif plain:
                    row.append(f"${d["mean"]:.1f}$")
                else:
                    mark = stars(d["p"]) + ("\\dagger" if d.get("holm") else "")
                    sup = f"^{{{mark}}}" if mark else ""
                    row.append(
                        f"${d["mean"]:+.1f}{sup}$ "
                        f"{{\\scriptsize $[{d["lo"]:+.1f}, {d["hi"]:+.1f}]$}}"
                    )
            rows.append(row)
        groups.append(rows)
    if plain:
        groups = [[row for rows in groups for row in rows]]
    return tabular(align, heads, groups)


# ---------------------------------------------------------------------------
# induction

_ACCURACY_HEADER = r"""\begin{table}[t]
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


def fmt_delta(points: float) -> str:
    """Format a delta in points to one decimal place.

    Negatives are wrapped in math mode.
    """
    return f"{points:.1f}" if points >= 0 else f"$-{abs(points):.1f}$"


def accuracy_table(
    models: Iterable[dict],
    arms: Sequence[str],
    deltas: Sequence[str],
    spread: str,
    caption: str,
    label: str,
) -> str:
    """Render the induction paper table as a LaTeX ``table`` environment.

    Args:
        models: One ``{"name", "family", "arms", "deltas"}`` per row.
            ``arms[arm]`` holds ``mean`` and the ``±`` under ``spread``; a
            change of family adds a gap.
        arms: The three arms, in the order of the fixed headings: high density,
            high density + irrelevant, low density.
        deltas: The two keys of ``deltas`` to print, in the order of the
            headings.
        spread: Key of the ``±`` to print.

    Raises:
        ValueError: If ``arms`` and ``deltas`` give more columns than headings.
    """
    rows = []
    families = [None]  # no gap before the first row
    for s in models:
        best = max(a["mean"] for a in s["arms"].values())
        cells = [s["name"]]
        for arm in arms:
            a = s["arms"][arm]
            body = f"{a["mean"]:.3f} \\pm {a[spread]:.3f}"
            cells.append(
                f"$\\mathbf{{{body}}}$" if a["mean"] == best else f"${body}$"
            )
        rows.append(cells + [fmt_delta(s["deltas"][key]) for key in deltas])
        if len(rows[-1]) > 6:
            raise ValueError(f"{len(rows[-1]) - 1} numbers under five headings")
        families.append(s["family"])
    first, *widths = [max(len(cells[i]) for cells in rows) for i in range(6)]
    lines = [_ACCURACY_HEADER]
    for previous, family, (name, *cells) in zip(families, families[1:], rows):
        if previous not in (None, family):
            lines.append(r"        \addlinespace")
        padded = [name.ljust(first), *map(str.rjust, cells, widths)]
        lines.append("        " + " & ".join(padded) + r" \\")
    lines += [
        r"        \bottomrule",
        r"    \end{tabular}",
        f"    \\caption{{{caption}}}",
        f"    \\label{{{label}}}",
        r"\end{table}",
    ]
    return "\n".join(lines) + "\n"
