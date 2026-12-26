"""The shared LaTeX tables and the attention-entropy figure.

The tables are ``smolbench.io.tables``; the figure is ``plot_entropy.py``.
"""

import json
import math

import pytest

from smolbench.io import figures, tables
from tests._paths import NOTEBOOKS, load_by_path


def _cell(mean, half=0.1):
    return {
        "mean": mean,
        "sd": 0.25,
        "lo": mean and mean - half,
        "hi": mean and mean + half,
    }


def test_pass_rate_table_marks_the_full_layout_and_not_the_plain_one():
    delta = {
        "mean": -12.34,
        "lo": -20.0,
        "hi": 1.0,
        "p": 0.004,
        "n_seeds": 9,
        "holm": True,
    }
    summary = {
        "a": {
            "m": 6,
            "n": 27,
            "arms": {"x": _cell(0.5), "y": _cell(0.75)},
            "deltas": {"x-y": delta},
        },
        "b": {
            "m": 1,
            "n": 9,
            "arms": {"x": _cell(0.5), "y": _cell(None)},
            "deltas": {"x-y": {"n_seeds": 0}},
        },
    }
    args = (
        summary,
        [("F", ("a", "gone")), ("G", ("b",))],
        {"a": "A", "b": "B", "gone": "Gone"},
        {"x": "High", "y": "Low"},
        {("x", "y"): "D"},
    )
    assert tables.pass_rate_table(
        *args, "ci", flags={"a": "ab", "b": ""}
    ).splitlines() == [
        r"\begin{tabular}{lrrccr}",
        r"\toprule",
        r"Model & $m$ & $n$ & High & Low & D \\",
        r"\midrule",
        r"\multicolumn{6}{l}{\emph{F}} \\",
        r"A$^{ab}$ & 6 & 27 & $\mathit{0.500 \pm 0.100}$"
        r" & $\mathbf{0.750 \pm 0.100}$"
        r" & $-12.3^{**\dagger}$ {\scriptsize $[-20.0, +1.0]$} \\",
        r"Gone & \multicolumn{5}{l}{\textit{not run}} \\",
        r"\addlinespace",
        r"\multicolumn{6}{l}{\emph{G}} \\",
        r"B & 1 & 9 & $0.500 \pm 0.100$ & -- & -- \\",
        r"\bottomrule",
        r"\end{tabular}",
    ]
    assert tables.pass_rate_table(*args, "sd", plain=True).splitlines() == [
        r"\begin{tabular}{lccr}",
        r"\toprule",
        r"Model & High & Low & D \\",
        r"\midrule",
        r"A & $0.500 \pm 0.250$ & $0.750 \pm 0.250$ & $-12.3$ \\",
        r"Gone & \multicolumn{3}{l}{\textit{not run}} \\",
        r"B & $0.500 \pm 0.250$ & -- & -- \\",
        r"\bottomrule",
        r"\end{tabular}",
    ]


def test_half_width_refuses_an_unknown_spread():
    assert tables.half_width(_cell(0.5), "ci") == pytest.approx(0.1)
    with pytest.raises(ValueError, match="unknown spread '2sd'"):
        tables.half_width(_cell(0.5), "2sd")


def test_accuracy_table_bolds_every_tied_best_and_separates_families():
    def model(name, family, *means):
        return {
            "name": name,
            "family": family,
            "arms": {a: {"mean": m, "sd": 0.1} for a, m in zip("xyz", means)},
            "deltas": {"x-z": 1.25, "y-z": -3.0},
        }

    text = tables.accuracy_table(
        [model("A", "F", 0.5, 0.5, 0.25), model("Long", "G", 0.1, 0.2, 0.3)],
        "xyz",
        ("x-z", "y-z"),
        "sd",
        "Cap.",
        "tab:t",
    )
    best, plain = r"$\mathbf{0.500 \pm 0.100}$", r"         $0.250 \pm 0.100$"
    lines = text.splitlines()
    assert (
        rf"        A    & {best} & {best} & {plain} & 1.2 & $-3.0$ \\" in lines
    )
    assert lines[lines.index(r"        \addlinespace") + 1].startswith(
        "        Long & "
    )
    assert lines[-4:] == [
        r"    \end{tabular}",
        r"    \caption{Cap.}",
        r"    \label{tab:t}",
        r"\end{table}",
    ]


def test_accuracy_table_refuses_a_column_without_a_heading():
    row = {
        "name": "A",
        "family": "F",
        "deltas": {"x-z": 1.0, "y-z": 2.0},
        "arms": {a: {"mean": 0.5, "sd": 0.1} for a in "wxyz"},
    }
    with pytest.raises(ValueError, match="6 numbers under five headings"):
        tables.accuracy_table([row], "wxyz", ("x-z", "y-z"), "sd", "C", "l")


def test_markdown_helpers():
    assert (
        tables.md_table(["a", "b"], [["1", ""]])
        == "| a | b |\n|---|---|\n| 1 | |\n"
    )
    assert [tables.stars(p) for p in (0.0005, 0.005, 0.03, 0.05, math.nan)] == [
        "***",
        "**",
        "*",
        "",
        "",
    ]


def test_ladder_figure_names_every_series_and_refuses_an_eighth_panel(
    tmp_path, monkeypatch
):
    mpl_figure = pytest.importorskip("matplotlib.figure")

    saved = []
    monkeypatch.setattr(
        mpl_figure.Figure, "savefig", lambda fig, *_, **__: saved.append(fig)
    )
    words = {"legend_title": "t", "ylabel": "y", "title": "T"}
    point = [(0, 0.5, 0.4, 0.6)]
    split = {
        "F": (["a"], {"x": [], "y": point}),
        "G": (["b"], {"x": point, "y": []}),
    }
    for bands in (False, True):
        figures.ladder_figure(split, tmp_path, "s", bands=bands, **words)
        legend = saved[-1].axes[-1].get_legend()
        assert [t.get_text() for t in legend.get_texts()] == ["y", "x"]
    seven = {f"F{i}": split["F"] for i in range(7)}
    figures.ladder_figure(seven, tmp_path, "s", bands=False, **words)
    with pytest.raises(ValueError, match="8 panels"):
        figures.ladder_figure(
            {**seven, "F7": split["F"]}, tmp_path, "s", bands=False, **words
        )


def test_an_outcome_bar_without_a_segment_is_refused(tmp_path):
    pytest.importorskip("matplotlib")
    segments = {"lemma_success": "ok", "lemma_fail": "failed"}
    whole = {"lemma_success": 60.0, "lemma_fail": 40.0}
    figures.outcome_figure(
        {"a": whole, "gap": {}}, segments, "%", tmp_path, "s"
    )
    with pytest.raises(KeyError, match="lemma_fail"):
        figures.outcome_figure(
            {"a": {"lemma_success": 60.0}}, segments, "%", tmp_path, "s"
        )


def test_entropy_plot_draws_one_labelled_bar_per_condition(
    tmp_path, monkeypatch
):
    mpl_figure = pytest.importorskip("matplotlib.figure")

    plot = load_by_path(
        NOTEBOOKS / "ablations" / "plot_entropy.py", "plot_entropy_under_test"
    )
    monkeypatch.setattr(plot, "RESULTS_DIR", tmp_path)
    with pytest.raises(FileNotFoundError, match="recompute: true"):
        plot.plot(tmp_path / "figures")
    value = 0.0
    want = {}
    for key, *_ in plot.MODELS:
        cells = {}
        for study, _, arm in plot.STUDIES:
            for condition in plot.CONDITIONS:
                value += 1.0
                cells[f"{study}/{condition[arm]}"] = {
                    "mean": value,
                    "lower": value - 0.5,
                    "upper": value + 0.25,
                }
            want[key, study] = [value - 3, value - 2, value - 1, value]
        (tmp_path / f"attention_ci--{key}.json").write_text(json.dumps(cells))
    saved = []
    monkeypatch.setattr(
        mpl_figure.Figure,
        "savefig",
        lambda fig, path, **_: saved.append((path, fig)),
    )
    paths = plot.plot(tmp_path / "figures")
    assert (
        [p.name for p in paths]
        == ["entropy_ci.pdf", "entropy_ci.png"]
        == [p.name for p, _ in saved]
    )
    axes = iter(saved[0][1].axes)
    for study, *_ in plot.STUDIES:
        for key, *_ in plot.MODELS:
            ax = next(axes)
            assert [bar.get_height() for bar in ax.patches] == want[key, study]
            last = want[key, study][-1]
            assert (
                ax.texts[-1].get_text()
                == f"{last:.3f}\n[{last - 0.5:.3f}, {last + 0.25:.3f}]"
            )
