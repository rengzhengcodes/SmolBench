"""The study figures: drawing, styling and saving.

Used by ``notebooks/deduction/analysis/`` and
``notebooks/ablations/plot_entropy.py``. Each ``*_figure`` function takes the
numbers and labels to draw, saves ``<out>/<stem>.pdf`` and ``.png`` and returns
both paths. ``out`` must exist.

matplotlib is imported inside each function, so importing this module does not
need it.
"""

from collections.abc import Mapping, Sequence
from operator import sub
from pathlib import Path
from types import ModuleType

import numpy as np

#: Series colours, slots 1-4 of the validated default palette, and their
#: markers.
SERIES_COLOR = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100")
SERIES_MARKER = ("o", "s", "^", "D")
INK = "#0b0b0b"
MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"

#: Outcome segment -> (colour, hatch, alpha).
OUTCOME_STYLE = {
    "lemma_success": ("C0", "", 1.0),
    "lemma_fail": ("C0", "//", 0.55),
    "no_proof": ("0.6", "", 1.0),
    "tree_success": ("C1", "", 1.0),
    "tree_fail": ("C1", "//", 0.55),
}


def use_agg() -> None:
    """Select matplotlib's file-only Agg backend."""
    # Late: importing this module must not load matplotlib.
    import matplotlib  # pylint: disable=import-outside-toplevel

    matplotlib.use("Agg")


def _pyplot() -> ModuleType:
    """Return ``matplotlib.pyplot``, imported at the first call.

    Importing this module must not load matplotlib.
    """
    import matplotlib.pyplot as plt  # pylint: disable=import-outside-toplevel

    return plt


def save_fig(
    fig, out: Path, stem: str, dpi: int | None = None, **options
) -> list[Path]:
    """Save ``<out>/<stem>.pdf`` and ``.png`` and close ``fig``.

    Args:
        dpi: Resolution applied to the PNG output only.
    """
    plt = _pyplot()

    pdf, png = out / f"{stem}.pdf", out / f"{stem}.png"
    fig.savefig(pdf, **options)
    fig.savefig(png, dpi=dpi, **options)
    plt.close(fig)
    return [pdf, png]


# --------------------------------------------------------------- family ladders

#: One model on a ladder line: x position, value, and both interval ends.
Point = tuple[int, float, float, float]


def _style(ax) -> None:
    ax.spines[["top", "right"]].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=MUTED, labelsize=8, length=3)
    ax.yaxis.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def _draw_ladder(ax, lines: Mapping[str, Sequence[Point]], bands: bool) -> None:
    """Draw one panel: pass rates, or with ``bands`` differences around zero.

    Rates get error bars, side by side at each model. Differences get interval
    bands, or an error bar for a single model.
    """
    if bands:
        ax.axhline(0, color=AXIS, linewidth=1)
    else:
        ax.set_ylim(0, 1.02)
    for k, (label, points) in enumerate(lines.items()):
        if not points:
            continue
        x, y, lo, hi = map(list, zip(*points))
        color = SERIES_COLOR[k]
        line = {
            "color": color,
            "marker": SERIES_MARKER[k],
            "markersize": 5,
            "linewidth": 1.5,
            "label": label,
        }
        caps = {"capsize": 2, "elinewidth": 1}
        if bands and len(points) > 1:
            ax.fill_between(x, lo, hi, color=color, alpha=0.15, linewidth=0)
        else:
            yerr = [[*map(sub, y, lo)], [*map(sub, hi, y)]]
            if bands:
                ax.errorbar(x, y, yerr, color=color, linewidth=0, **caps)
            else:
                off = (k - (len(lines) - 1) / 2) * 0.08
                ax.errorbar([i + off for i in x], y, yerr, **line, **caps)
        if bands:
            ax.plot(x, y, **line)


def ladder_figure(
    panels: Mapping[str, tuple[Sequence[str], Mapping[str, Sequence[Point]]]],
    out: Path,
    stem: str,
    *,
    bands: bool,
    legend_title: str,
    ylabel: str,
    title: str,
) -> list[Path]:
    """Draw one panel per family ladder, up to seven.

    The legend is in the last panel. The legend names every series that a panel
    draws. Its order is that of the first panel, or with ``bands`` of the first
    panel that holds every series.

    Args:
        panels: Family -> the tick label of each model, and legend label ->
            points, in colour order.
        bands: Draw differences around zero with interval bands. Otherwise draw
            pass rates from 0 to 1 with error bars.

    Raises:
        ValueError: If there are more than seven panels.
    """
    if len(panels) > 7:
        raise ValueError(f"{len(panels)} panels; the figure holds up to seven")
    plt = _pyplot()

    fig, axes = plt.subplots(2, 4, figsize=(11, 5.4), sharey=True)
    axes = axes.ravel()
    for ax in axes[len(panels) :]:
        ax.axis("off")
    for ax, (family, (ticks, lines)) in zip(axes, panels.items()):
        _style(ax)
        _draw_ladder(ax, lines, bool(bands))
        ax.set_xticks(np.arange(len(ticks)), ticks)
        ax.set_xlim(-0.5, len(ticks) - 0.5)
        ax.set_title(family, fontsize=10, color=INK, loc="left")
    for ax in axes[::4]:
        ax.set_ylabel(ylabel, color=INK, fontsize=9)
    source = axes[0]
    if bands:
        filled = (all(lines.values()) for _, lines in panels.values())
        source = next((ax for ax, full in zip(axes, filled) if full), None)
    handles, labels = source.get_legend_handles_labels() if source else ([], [])
    # The other panels add the series that the source panel does not draw.
    for ax in axes:
        for handle, label in zip(*ax.get_legend_handles_labels()):
            if label not in labels:
                handles.append(handle)
                labels.append(label)
    if labels or source is not None:
        axes[-1].legend(
            handles,
            labels,
            loc="center",
            frameon=False,
            fontsize=9,
            title=legend_title,
            title_fontsize=9,
        )
    fig.suptitle(title, fontsize=11, color=INK, x=0.01, ha="left")
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    return save_fig(fig, out, stem, dpi=200)


# ----------------------------------------------------------------- proof routes


def routes_figure(
    names: Sequence[str],
    shares: Mapping[str, Sequence[float]],
    reference: tuple[str, Sequence[float]],
    lengths: Mapping[str, Sequence[Sequence[float]]],
    y_clip: float,
    out: Path,
    stem: str,
) -> list[Path]:
    """Draw route shares (left) and proof lengths (right) per model.

    Args:
        names: Model names along both x axes.
        shares: Label -> % of attempts per model, stacked bottom to top.
        reference: Label and % per model (NaN for none), drawn as a dash over
            the bars.
        lengths: Label -> per model, the steps/m of its successes. Boxplots show
            the median, quartiles and 1.5 IQR whiskers, no outliers.
        y_clip: Upper limit of the right panel.
    """
    plt = _pyplot()

    xs = np.arange(len(names))
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4))

    bottom = np.zeros(len(names))
    for label, share in shares.items():
        vals = np.array(share)
        ax1.bar(xs, vals, bottom=bottom, label=label)
        bottom += vals
    label, marks = reference
    ax1.plot(
        xs,
        marks,
        linestyle="none",
        marker="_",
        markersize=14,
        markeredgewidth=2,
        color="black",
        label=label,
    )
    ax1.set_xticks(xs, names, rotation=45, ha="right")
    ax1.set_ylabel("% of attempts, low density (both)")
    ax1.set_ylim(0, 100)
    ax1.legend(
        loc="lower center",
        bbox_to_anchor=(0.5, 1.0),
        ncol=2,
        fontsize=8,
        frameon=False,
    )

    width = 0.38
    for k, (label, per_model) in enumerate(lengths.items()):
        color = f"C{k}"
        if names:  # boxplot rejects an empty list
            bp = ax2.boxplot(
                [steps or [np.nan] for steps in per_model],
                positions=xs + (k - 0.5) * width,
                widths=width * 0.9,
                showfliers=False,
                patch_artist=True,
                medianprops={"color": "black"},
            )
            for box in bp["boxes"]:
                box.set_facecolor(color)
                box.set_alpha(0.6)
        ax2.bar([np.nan], [np.nan], color=color, alpha=0.6, label=label)
    ax2.axhline(1.0, linestyle=":", color="black", linewidth=1)
    ax2.set_xticks(xs, names, rotation=45, ha="right")
    ax2.set_ylabel("proof steps / m (successes)")
    ax2.set_ylim(0.8, y_clip)
    ax2.legend(loc="upper left", fontsize=8, frameon=False)
    fig.tight_layout()
    return save_fig(fig, out, stem, dpi=150, bbox_inches="tight")


def _stack(
    ax,
    xs: np.ndarray,
    bars: Sequence[Mapping[str, float]],
    segments: Mapping[str, str],
    labelled: bool = True,
    annotate: bool = False,
    **style,
) -> None:
    """Stack the ``segments`` of ``bars[i]`` at ``xs[i]``.

    ``segments`` is ``OUTCOME_STYLE`` key -> label.

    Args:
        annotate: If true, label segments of 4% or more with their value.

    Raises:
        KeyError: If a bar that is not empty lacks a segment.
    """
    bottom = np.zeros(len(bars))
    for key, label in segments.items():
        color, hatch, alpha = OUTCOME_STYLE[key]
        # An empty bar is an arm without rows and is drawn as nothing.
        if any(bar.get(key) is None and len(bar) for bar in bars):
            raise KeyError(key)
        vals = np.array([bar.get(key, 0.0) for bar in bars])
        ax.bar(
            xs,
            vals,
            bottom=bottom,
            color=color,
            hatch=hatch,
            edgecolor="white",
            alpha=alpha,
            label=label if labelled else None,
            **style,
        )
        if annotate:
            for x, v, b in zip(xs, vals, bottom):
                if v >= 4:
                    ax.text(
                        x,
                        b + v / 2,
                        f"{v:.0f}",
                        ha="center",
                        va="center",
                        fontsize=9,
                    )
        bottom += vals


def outcome_figure(
    bars: Mapping[str, Mapping[str, float]],
    segments: Mapping[str, str],
    ylabel: str,
    out: Path,
    stem: str,
) -> list[Path]:
    """Draw one stacked bar per entry of ``bars``.

    Args:
        bars: Tick label -> segment -> %.
        segments: ``OUTCOME_STYLE`` key -> legend label, bottom to top.
    """
    plt = _pyplot()

    fig, ax = plt.subplots(figsize=(5, 4))
    xs = np.arange(len(bars))
    _stack(ax, xs, list(bars.values()), segments, annotate=True)
    ax.set_xticks(xs, list(bars), fontsize=9)
    ax.set_ylabel(ylabel)
    ax.set_ylim(0, 100)
    ax.legend(
        fontsize=8,
        loc="lower center",
        bbox_to_anchor=(0.5, 1.0),
        ncol=3 if len(segments) > 4 else 2,
        frameon=False,
    )
    fig.tight_layout()
    return save_fig(fig, out, stem, dpi=150, bbox_inches="tight")


def grouped_outcome_figure(
    groups: Mapping[str, Mapping[str, Mapping[str, float]]],
    arms: Mapping[str, str],
    segments: Mapping[str, str],
    legend_title: str,
    out: Path,
    stem: str,
) -> list[Path]:
    """Draw three stacked bars per group.

    A dotted line is drawn before the last group (the mean).

    Args:
        groups: Tick label -> arm -> segment -> %. An absent arm leaves a gap.
        arms: The three arms -> the short text under their bars.
        segments: ``OUTCOME_STYLE`` key -> legend label, bottom to top.
    """
    plt = _pyplot()

    names = list(groups)
    xs = np.arange(len(names))
    width = 0.27
    fig, ax = plt.subplots(figsize=(12, 4))
    for k, (arm, short) in enumerate(arms.items()):
        at = xs + (k - 1) * width
        _stack(
            ax,
            at,
            [groups[n].get(arm, {}) for n in names],
            segments,
            labelled=k == 0,
            width=width,
            linewidth=0.5,
        )
        for x in at:
            ax.text(x, -1.5, short, ha="center", va="top", fontsize=6)
    ax.axvline(len(names) - 1.5, color="black", linewidth=0.8, linestyle=":")
    ax.set_xticks(xs, names, rotation=45, ha="right")
    ax.tick_params(axis="x", length=0, pad=10)
    ax.set_ylabel("% of attempts")
    ax.set_ylim(0, 100)
    ax.set_xlim(-0.6, len(names) - 0.4)
    ax.legend(
        loc="lower center",
        bbox_to_anchor=(0.5, 1.0),
        ncol=5,
        fontsize=8,
        frameon=False,
        title=legend_title,
        title_fontsize=8,
    )
    fig.tight_layout()
    return save_fig(fig, out, stem, dpi=150, bbox_inches="tight")


# ------------------------------------------------------------- reasoning length


def ratio_figure(
    names: Sequence[str],
    ratios: Mapping[str, Sequence[float]],
    baseline: str,
    ylabel: str,
    out: Path,
    stem: str,
) -> list[Path]:
    """Draw two bars per name, with a dotted line at 1.

    Args:
        ratios: The two legend labels -> one ratio per name (NaN for none).
        baseline: Legend label of the line at 1.
    """
    plt = _pyplot()

    xs = np.arange(len(names))
    width = 0.4
    fig, ax = plt.subplots(figsize=(12, 4))
    for k, (label, ys) in enumerate(ratios.items()):
        ax.bar(xs + (k - 0.5) * width, ys, width=width, label=label)
    ax.axhline(1.0, linestyle=":", color="black", label=baseline)
    ax.set_xticks(xs, names, rotation=45, ha="right")
    ax.set_ylabel(ylabel)
    ax.set_ylim(bottom=0)
    ax.legend()
    return save_fig(fig, out, stem, bbox_inches="tight")


# ------------------------------------------------------------ attention entropy


def interval_grid_figure(
    columns: Sequence[str],
    rows: Sequence[str],
    conditions: Sequence[str],
    cells: Sequence[Sequence[Sequence[Mapping[str, float]]]],
    title: str,
    out: Path,
    stem: str,
) -> list[Path]:
    """Draw a grid of bar panels, each bar labelled with its mean and interval.

    Args:
        columns: Title of each column of panels.
        rows: y-axis label of each row of panels.
        conditions: Tick label of each bar.
        cells: ``cells[row][column][condition]`` with ``mean``, ``lower`` and
            ``upper``.
    """
    plt = _pyplot()

    # Design: bars from a zero baseline in the default matplotlib colour cycle,
    # one colour per condition, the same in every panel. The tick labels name
    # the conditions, so colour is never the only cue. Each bar is labelled with
    # its mean and its interval, because most intervals are too narrow to read
    # off the error bar.
    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    fig, axes = plt.subplots(
        len(rows),
        len(columns),
        figsize=(12.0, 6.4),
        sharex=True,
        constrained_layout=True,
    )
    for col, column in enumerate(columns):
        for row, ylabel in enumerate(rows):
            ax = axes[row][col]
            top = 0.0
            for x, cell in enumerate(cells[row][col]):
                lower, upper = (
                    cell["mean"] - cell["lower"],
                    cell["upper"] - cell["mean"],
                )
                ax.bar(
                    x,
                    cell["mean"],
                    width=0.72,
                    color=colors[x],
                    edgecolor="white",
                    linewidth=1.0,
                )
                ax.errorbar(
                    x,
                    cell["mean"],
                    yerr=[[lower], [upper]],
                    fmt="none",
                    ecolor="black",
                    capsize=4,
                    elinewidth=1.2,
                    capthick=1.2,
                )
                ax.annotate(
                    (
                        f"{cell["mean"]:.3f}\n[{cell["lower"]:.3f}, "
                        f"{cell["upper"]:.3f}]"
                    ),
                    (x, cell["upper"]),
                    textcoords="offset points",
                    xytext=(0, 3),
                    ha="center",
                    va="bottom",
                    fontsize=7,
                    color="0.15",
                    linespacing=1.15,
                )
                top = max(top, cell["upper"])
            ax.set_xlim(-0.6, len(conditions) - 0.4)
            ax.set_ylim(0.0, top * 1.22)  # headroom for the two-line labels
            ax.grid(axis="y", color="0.9", linewidth=0.8)
            ax.set_axisbelow(True)
            ax.spines[["top", "right"]].set_visible(False)
            if row == 0:
                ax.set_title(column, fontsize=10)
            if col == 0:
                ax.set_ylabel(ylabel, fontsize=9)
            ax.set_xticks(range(len(conditions)), conditions, fontsize=8)
            ax.tick_params(axis="y", labelsize=8)
    fig.suptitle(title, fontsize=11)
    return save_fig(fig, out, stem, dpi=200)
