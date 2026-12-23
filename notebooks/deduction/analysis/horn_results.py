"""Generate results tables and ladder figures for the Horn-rule deduction benchmark.

Reads ``<data>/horn/rows/<model>.jsonl`` (one file per model with the 1,200 cells
behind the paper table) and writes under ``<out>/<scoring>/``:
    horn_table.tex: Paper table with one row per model in ladder order, pass rates for
        ``lem``, ``pad``, and ``both``, and the two seed-paired deltas against ``both``
        as plain point values.
    horn_table_full.tex: Same table grouped by family, with ``m``, ``n``, the ``disc``
        arm, and its delta.
    horn_table.md: Full markdown table with ``n`` per arm, followed by the per-arm
        diagnostics table.
    horn_summary.json: All table values for downstream scripts.
    horn_diagnostics.md: Verdict counts, output-cap hits, and mean tokens per arm.
    horn_ladder_arms.{pdf,png}: Arm pass rates per family ladder.
    horn_ladder_deltas.{pdf,png}: The three deltas per family ladder with CI bands.

Statistics: The unit is the cell mean over replicates (pass@1), paired by theory seed.
A pass rate is the mean over seeds of per-seed pass@1; its ``±`` is the half-width of a
95% percentile bootstrap CI over seeds (``--spread sd`` prints the sd over seeds
instead; ``horn_table.tex`` always prints sd). A delta is the mean seed-paired
difference in points with a 95% bootstrap CI and a sign-flip permutation p-value
(``smolbench.deduction.horn.stats.contrast``).

Scoring: Each row holds its verdict under both scoring modes
(``smolbench.deduction.horn.extract``): ``--scoring iclr`` uses the verdicts from the
ICLR 2027 submission, and ``--scoring default`` uses the default extractor.

Example:
    horn_results.py --data DIR [--scoring iclr|default] [--out DIR] [--spread ci|sd]
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from smolbench.deduction.horn.extract import DEFAULT_SCORING, SCORING_MODES  # noqa: E402
from smolbench.deduction.horn.stats import contrast  # noqa: E402
from smolbench.induction.repro import load_protocol  # noqa: E402

OUT = REPO / "notebooks" / "deduction" / "results"
#: A token the Bedrock DeepSeek-V3.1 endpoint inserts into atoms (``bakal(极)``). Rows
#: that contain it are scored as written and counted in the notes.
CORRUPT_TOKEN = "极"

ARMS = ("lem", "pad", "disc", "both")
#: (a, b) -> column "a - b", all relative to the low-density arm.
DELTAS = (("lem", "both"), ("pad", "both"), ("disc", "both"))
#: The paper table (``horn_table.tex``): three arms, two deltas, full model names, no m or n.
PAPER_ARMS = ("lem", "pad", "both")
PAPER_DELTAS = (("lem", "both"), ("pad", "both"))
ARM_NAME = {"lem": "high density", "pad": "high density + irrelevant", "both": "low density", "disc": "dead trees"}
DELTA_NAME = {("lem", "both"): "$\\Delta$ (high $-$ low)", ("pad", "both"): "$\\Delta$ (irrelevant $-$ low)"}
FAIL = {"length", "invalid_step", "incomplete", "given_up", "no_answer", "missing"}

#: Family -> models, small to large, in the paper's family order.
FAMILIES = (
    ("Gemma 4", ("gemma-4-e2b", "gemma-4-12b", "gemma-4-31b")),
    ("Nemotron 3", ("nemotron-3-nano-4b", "nemotron-3-nano-30b-a3b", "nemotron-3-super-120b-a12b")),
    ("Qwen3.5", ("qwen3.5-27b", "qwen3.5-122b-a10b", "qwen3.5-397b-a17b")),
    ("DeepSeek", ("deepseek-v4-flash", "deepseek-v3.1")),
    ("GLM", ("glm-4.7-flash", "glm-4.7")),
    ("Ministral 3", ("ministral-3-3b", "ministral-3-8b", "ministral-3-14b")),
)
MODELS = tuple(m for _, ms in FAMILIES for m in ms)
DISPLAY = {
    "gemma-4-e2b": "E2B",
    "gemma-4-12b": "12B",
    "gemma-4-31b": "31B",
    "nemotron-3-nano-4b": "Nano-4B",
    "nemotron-3-nano-30b-a3b": "Nano-30B-A3B",
    "nemotron-3-super-120b-a12b": "Super-120B-A12B",
    "qwen3.5-27b": "27B",
    "qwen3.5-122b-a10b": "122B-A10B",
    "qwen3.5-397b-a17b": "397B-A17B",
    "deepseek-v4-flash": "V4-Flash",
    "deepseek-v3.1": "V3.1",
    "glm-4.7-flash": "4.7-Flash",
    "glm-4.7": "4.7",
    "ministral-3-3b": "3B",
    "ministral-3-8b": "8B",
    "ministral-3-14b": "14B",
}
#: Model column of the paper table: the names the induction table used.
PAPER_NAME = {m: load_protocol()["models"][m]["name"] for m in MODELS}

#: m set by hand, outside the calibration rule (flag b).
FORCED = {"qwen3.5-397b-a17b"}
#: lem below 60% at m = 1 on the calibration seeds, so run at m = 1 (flag c).
BELOW_FLOOR = {"ministral-3-3b", "ministral-3-8b"}

N_FULL = 1200
N_SEEDS = 100
N_REPS = 3
SEED0 = 100
N_BOOT = 5000
ALPHA = 0.05
#: Data checks that compare arms or judge the calibration wait for this many cells per model:
#: rows from a running box arrive in completion order, so early pass rates are biased.
MIN_CHECK_CELLS = 300
#: A point or delta with fewer seeds than this is left off the figures (still in the table).
MIN_PLOT_SEEDS = 10

# Categorical slots 1-4 of the validated default palette.
ARM_COLOR = {"lem": "#2a78d6", "pad": "#eb6834", "disc": "#1baf7a", "both": "#eda100"}
ARM_MARKER = {"lem": "o", "pad": "s", "disc": "^", "both": "D"}
DELTA_COLOR = ("#2a78d6", "#eb6834", "#1baf7a")
DELTA_MARKER = ("o", "s", "^")
INK = "#0b0b0b"
MUTED = "#898781"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"


# ----------------------------------------------------------------------------- loading


def rung_m(rung: str) -> int | None:
    """Extract the chain length from a rung name such as ``m48`` or ``calib_m48``."""
    mt = re.search(r"m(\d+)$", str(rung))
    return int(mt.group(1)) if mt else None


@dataclass
class ModelRows:
    """One model's deduplicated rows."""

    m: int
    #: Whether some cells are ``missing`` and counted as failures (flag d).
    imputed: bool
    #: Arm -> rows in file order, which fixes the bootstrap draws.
    arms: dict[str, list[dict]]


def load_data(
    data: Path, anomalies: list[str], scoring: str = DEFAULT_SCORING, keep_text: bool = False
) -> dict[str, ModelRows]:
    """Read ``<data>/horn/rows/<model>.jsonl`` for every model.

    A repeated ``(arm, seed, rep)`` keeps its first position and last row.

    Args:
        anomalies: List that receives load warnings and summary notes.
        scoring: Verdict mode to extract (``"default"`` overlays ``scoring_default``).
        keep_text: Retain ``content``, ``reasoning``, and ``answer`` fields when True.

    Returns:
        Mapping ``model -> ModelRows`` in ``MODELS`` order.

    Raises:
        ValueError: If a model file contains more than one chain length.
    """
    models: dict[str, ModelRows] = {}
    corrupt: collections.Counter = collections.Counter()
    for model in MODELS:
        path = data / "horn" / "rows" / f"{model}.jsonl"
        if not path.exists():
            anomalies.append(f"{model}: {path} not found; model left out")
            continue
        levels: set[int] = set()
        n_missing = 0
        by_arm: dict[str, dict[tuple[int, int], dict]] = {a: {} for a in ARMS}
        for line in path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if scoring == "default":
                r = {**r, **r["scoring_default"]}
            r.pop("scoring_default", None)
            if CORRUPT_TOKEN in (r.get("content") or ""):
                corrupt[(model, r["arm"])] += 1
            if not keep_text:
                for heavy in ("content", "reasoning", "answer"):
                    r.pop(heavy, None)
            levels.add(rung_m(r["rung"]))
            n_missing += r["verdict"] == "missing"
            by_arm.setdefault(r["arm"], {})[(int(r["seed"]), int(r["rep"]))] = r
        if len(levels) != 1:
            raise ValueError(f"{path}: expected one chain length, found {sorted(levels)}")
        arms = {a: list(v.values()) for a, v in by_arm.items()}
        models[model] = ModelRows(levels.pop(), bool(n_missing), arms)
        if n_missing:
            anomalies.append(f"{model}: {n_missing} missing cells counted as failures (flag d)")
    n_cells = sum(len(v) for mr in models.values() for v in mr.arms.values())
    anomalies.append(f"read {len(models)} models, {n_cells} cells, scoring {scoring}")
    for model in sorted({mdl for mdl, _ in corrupt}):
        per_arm = {arm: corrupt[(model, arm)] for arm in ARMS}
        anomalies.append(
            f"{model}: {sum(per_arm.values())} rows contain the stray token {CORRUPT_TOKEN!r} "
            f"(provider output corruption; still scored) {per_arm}"
        )
    return models


def cells(model: str, arms: dict[str, list[dict]]) -> dict[str, dict[int, list[bool]]]:
    """Reshape rows to ``arm -> seed -> [pass per replicate]`` for ``stats.contrast``."""
    out: dict[str, dict[int, list[bool]]] = {a: collections.defaultdict(list) for a in ARMS}
    for arm in ARMS:
        for r in arms[arm]:
            v = r.get("verdict")
            if v != "success" and v not in FAIL:
                raise ValueError(f"{model}: unknown verdict {v!r}")
            out[arm][int(r["seed"])].append(v == "success")
    return out


# --------------------------------------------------------------------------- statistics


def arm_stats(per_seed: dict[int, list[bool]], rng: np.random.Generator) -> dict:
    """Return mean per-seed pass@1, 95% bootstrap CI, sd over seeds, and cell count."""
    means = np.array([sum(v) / len(v) for v in per_seed.values()], dtype=float)
    n_cells = sum(len(v) for v in per_seed.values())
    if means.size == 0:
        return {"mean": None, "lo": None, "hi": None, "sd": None, "n": 0, "n_seeds": 0}
    idx = rng.integers(0, means.size, size=(N_BOOT, means.size))
    bs = means[idx].mean(axis=1)
    return {
        "mean": float(means.mean()),
        "lo": float(np.percentile(bs, 2.5)),
        "hi": float(np.percentile(bs, 97.5)),
        "sd": float(means.std(ddof=1)) if means.size > 1 else 0.0,
        "n": n_cells,
        "n_seeds": int(means.size),
    }


def holm(pvals: dict[str, float], alpha: float = ALPHA) -> set[str]:
    """Return keys whose p-value survives Holm step-down at ``alpha``."""
    items = sorted((p, k) for k, p in pvals.items() if p == p)
    survivors: set[str] = set()
    n = len(items)
    for i, (p, k) in enumerate(items):
        if p > alpha / (n - i):
            break
        survivors.add(k)
    return survivors


def summarise(models: dict[str, ModelRows]) -> dict[str, dict]:
    """Return per-model chain length, arm statistics, paired deltas, and flags."""
    rng_np = np.random.default_rng(0)
    rng_py = random.Random(0)
    out: dict[str, dict] = {}
    for model, mr in models.items():
        c = cells(model, mr.arms)
        arms = {a: arm_stats(c[a], rng_np) for a in ARMS}
        deltas = {}
        for a, b in DELTAS:
            mean, lo, hi, p, n = contrast(c[a], c[b], rng_py)
            deltas[f"{a}-{b}"] = {"mean": mean, "lo": lo, "hi": hi, "p": p, "n_seeds": n}
        n_total = sum(s["n"] for s in arms.values())
        out[model] = {
            "m": mr.m,
            "arms": arms,
            "deltas": deltas,
            "n": n_total,
            "incomplete": n_total < N_FULL,
            "forced": model in FORCED,
            "below_floor": model in BELOW_FLOOR,
            "imputed": mr.imputed,
        }
    for name in (f"{a}-{b}" for a, b in DELTAS):
        pv = {mo: s["deltas"][name]["p"] for mo, s in out.items() if s["deltas"][name]["n_seeds"] > 0}
        for mo in holm(pv):
            out[mo]["deltas"][name]["holm"] = True
    return out


# ------------------------------------------------------------------------- diagnostics

VERDICTS = ("success", "length", "invalid_step", "incomplete", "given_up", "no_answer", "missing")


def diagnostics(models: dict[str, ModelRows]) -> dict[str, dict[str, dict]]:
    """Return per-model and per-arm verdict counts, cap hits, and mean token counts."""
    out: dict[str, dict[str, dict]] = {}
    for model, mr in models.items():
        per_arm: dict[str, dict] = {}
        for arm in ARMS:
            sel = mr.arms[arm]
            counts = collections.Counter(r.get("verdict") for r in sel)
            toks = [r["completion_tokens"] for r in sel if isinstance(r.get("completion_tokens"), (int, float))]
            per_arm[arm] = {
                "n": len(sel),
                **{v: counts.get(v, 0) for v in VERDICTS},
                "finish_length": sum(r.get("finish_reason") == "length" for r in sel),
                "mean_completion_tokens": float(np.mean(toks)) if toks else None,
                "mean_prompt_tokens": float(np.mean([r["prompt_tokens"] for r in sel if r.get("prompt_tokens") is not None])) if sel else None,
            }
        out[model] = per_arm
    return out


def md_table(heads: list[str], rows: list[list[str]]) -> str:
    """Format a newline-terminated markdown table; empty cells render as one space."""
    lines = ["| " + " | ".join(heads) + " |", "|" + "|".join(["---"] * len(heads)) + "|"]
    lines += ["|" + "".join(f" {c} |" if c else " |" for c in row) for row in rows]
    return "\n".join(lines) + "\n"


def diagnostics_markdown(diag: dict[str, dict[str, dict]], only: set[str] | None = None) -> str:
    heads = ["Model", "arm", "n", "success", "length", "invalid_step", "incomplete", "no_answer", "missing", "mean out tok", "mean in tok"]
    rows = []
    for model, per_arm in diag.items():
        if only and model not in only:
            continue
        for arm in ARMS:
            d = per_arm[arm]
            if d["n"] == 0:
                continue
            tok = f"{d['mean_completion_tokens']:,.0f}" if d["mean_completion_tokens"] is not None else "—"
            ptok = f"{d['mean_prompt_tokens']:,.0f}" if d["mean_prompt_tokens"] is not None else "—"
            counts = ("n", "success", "length", "invalid_step", "incomplete", "no_answer", "missing")
            rows.append([model, arm, *(str(d[k]) for k in counts), tok, ptok])
    note = ("\n`length` = verdict length (output cap hit before an answer). Cells whose finish_reason is "
            "length but that still parsed an answer keep their checker verdict. `missing` = cell never written by a run "
            "that stopped just short of 1200, counted as a failure. Token means are over the arm's cells.\n")
    return md_table(heads, rows) + note


# ------------------------------------------------------------------------------ tables


def stars(p: float) -> str:
    if p != p:
        return ""
    return "***" if p < 0.001 else "**" if p < 0.01 else "*" if p < 0.05 else ""


def flags(s: dict) -> str:
    f = ""
    if s["incomplete"]:
        f += "a"
    if s["forced"]:
        f += "b"
    if s["below_floor"]:
        f += "c"
    if s.get("imputed"):
        f += "d"
    return f


def best_worst(arms: dict[str, dict]) -> tuple[str | None, str | None]:
    vals = {a: s["mean"] for a, s in arms.items() if s["mean"] is not None}
    if len(vals) < 2 or len(set(vals.values())) == 1:
        return None, None
    return max(vals, key=vals.get), min(vals, key=vals.get)


def latex_table(summary: dict[str, dict], spread: str, with_n: bool, layout: str = "full") -> str:
    """Format the summary as a LaTeX tabular environment.

    Args:
        spread: ``"sd"`` for standard deviation or ``"ci"`` for 95% CI half-width
            (``layout="paper"`` always prints sd).
        layout: ``"full"`` uses family groups, short ``DISPLAY`` names, ``m``, ``n``,
            four arms, and three deltas with significance marks and CIs. ``"paper"``
            uses ``PAPER_NAME`` in one flat column, ladder order, no family rows, no
            ``m`` or ``n``, the three ``PAPER_ARMS`` under ``ARM_NAME`` headings, and
            ``PAPER_DELTAS`` as plain point values with no bold, italic, stars,
            daggers, flags, or CIs.
    """
    paper = layout == "paper"
    arms = PAPER_ARMS if paper else ARMS
    deltas = PAPER_DELTAS if paper else DELTAS
    with_m = not paper
    with_n = with_n and not paper
    ncol = 1 + (1 if with_m else 0) + (1 if with_n else 0) + len(arms) + len(deltas)
    heads = ["Model"] + (["$m$"] if with_m else []) + (["$n$"] if with_n else [])
    heads += [ARM_NAME[a] if paper else a for a in arms]
    heads += [DELTA_NAME[(a, b)] if paper else f"{a}$-${b}" for a, b in deltas]
    align = "l" + ("r" if with_m else "") + ("r" if with_n else "") + "c" * len(arms) + "r" * len(deltas)
    lines = [f"\\begin{{tabular}}{{{align}}}", "\\toprule", " & ".join(heads) + " \\\\", "\\midrule"]
    first = True
    for family, models in FAMILIES:
        if not paper:
            if not first:
                lines.append("\\addlinespace")
            lines.append(f"\\multicolumn{{{ncol}}}{{l}}{{\\emph{{{family}}}}} \\\\")
        first = False
        for model in models:
            s = summary.get(model)
            name = PAPER_NAME[model] if paper else DISPLAY[model]
            if s is None:
                lines.append(f"{name} & \\multicolumn{{{ncol - 1}}}{{l}}{{\\textit{{not run}}}} \\\\")
                continue
            f = flags(s)
            if f and not paper:
                name += f"$^{{{f}}}$"
            row = [name] + ([str(s["m"])] if with_m else []) + ([str(s["n"])] if with_n else [])
            best, worst = best_worst({a: s["arms"][a] for a in arms})
            for arm in arms:
                st = s["arms"][arm]
                if st["mean"] is None:
                    row.append("--")
                    continue
                pm = st["sd"] if spread == "sd" or paper else (st["hi"] - st["lo"]) / 2
                cell = f"{st['mean']:.3f} \\pm {pm:.3f}"
                if paper:
                    row.append(f"${cell}$")
                    continue
                if arm == best:
                    cell = f"\\mathbf{{{cell}}}"
                elif arm == worst:
                    cell = f"\\mathit{{{cell}}}"
                row.append(f"${cell}$")
            for a, b in deltas:
                d = s["deltas"][f"{a}-{b}"]
                if d["n_seeds"] == 0:
                    row.append("--")
                    continue
                mark = stars(d["p"]) + ("\\dagger" if d.get("holm") else "")
                sup = f"^{{{mark}}}" if mark else ""
                if paper:
                    row.append(f"${d['mean']:.1f}$")
                else:
                    row.append(f"${d['mean']:+.1f}{sup}$ {{\\scriptsize $[{d['lo']:+.1f}, {d['hi']:+.1f}]$}}")
            lines.append(" & ".join(row) + " \\\\")
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines) + "\n"


def markdown_table(summary: dict[str, dict], spread: str) -> str:
    pm_name = "sd" if spread == "sd" else "95% CI half-width"
    heads = ["Family", "Model", "m", "n"] + [f"{a} (n)" for a in ARMS] + [f"{a} − {b}" for a, b in DELTAS]
    rows = []
    for family, models in FAMILIES:
        for model in models:
            s = summary.get(model)
            if s is None:
                rows.append([family, DISPLAY[model], "", "0"] + ["—"] * (len(ARMS) + len(DELTAS)))
                continue
            name = DISPLAY[model] + (f" ^{flags(s)}" if flags(s) else "")
            row = [family, name, str(s["m"]), str(s["n"])]
            best, worst = best_worst(s["arms"])
            for arm in ARMS:
                st = s["arms"][arm]
                if st["mean"] is None:
                    row.append("—")
                    continue
                pm = st["sd"] if spread == "sd" else (st["hi"] - st["lo"]) / 2
                cell = f"{st['mean']:.3f} ± {pm:.3f} ({st['n']})"
                if arm == best:
                    cell = f"**{cell}**"
                elif arm == worst:
                    cell = f"*{cell}*"
                row.append(cell)
            for a, b in DELTAS:
                d = s["deltas"][f"{a}-{b}"]
                if d["n_seeds"] == 0:
                    row.append("—")
                    continue
                mark = stars(d["p"]) + ("†" if d.get("holm") else "")
                row.append(f"{d['mean']:+.1f}{mark} [{d['lo']:+.1f}, {d['hi']:+.1f}]")
            rows.append(row)
    note = (
        f"\nPass rate = mean over theory seeds of per-seed pass@1 (3 replicates); ± = {pm_name} "
        "over seeds. Bold = best arm, italic = worst arm in the row. Deltas in points, "
        "seed-paired, with 95% bootstrap CI; * p<0.05, ** p<0.01, *** p<0.001 (sign-flip), "
        "† survives Holm across models in that column. Flags: a = incomplete "
        f"(n < {N_FULL} cells), b = m set by hand, c = below floor (lem < 60% at m=1 on "
        "calibration seeds), d = a few missing cells counted as failures.\n"
    )
    return md_table(heads, rows) + note


# ----------------------------------------------------------------------------- figures


def _style(ax) -> None:
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=MUTED, labelsize=8, length=3)
    ax.yaxis.grid(True, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def _tick_labels(models: tuple[str, ...], summary: dict[str, dict]) -> list[str]:
    return [
        re.sub(r"-A\d+B$", "", DISPLAY[mo]) + (f"\nm={summary[mo]['m']}" if mo in summary else "\n(not run)")
        for mo in models
    ]


def save_fig(fig, out: Path, stem: str, dpi: int | None = None, **options) -> list[Path]:
    """Save ``<out>/<stem>.pdf`` and ``.png`` and close ``fig``.

    Args:
        dpi: Resolution applied to the PNG output only.
    """
    import matplotlib.pyplot as plt

    pdf, png = out / f"{stem}.pdf", out / f"{stem}.png"
    fig.savefig(pdf, **options)
    fig.savefig(png, dpi=dpi, **options)
    plt.close(fig)
    return [pdf, png]


def _ladder_figure(
    summary: dict[str, dict], out: Path, stem: str, draw_panel, legend_panel, legend_title: str, ylabel: str, title: str
) -> list[Path]:
    """Save one panel per family ladder filled by ``draw_panel(ax, models)``.

    The spare panel takes the legend from ``legend_panel(axes)``, or none if that
    returns None.
    """
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 4, figsize=(11, 5.4), sharey=True)
    axes = axes.ravel()
    for ax in axes[len(FAMILIES):]:
        ax.axis("off")
    for ax, (family, models) in zip(axes, FAMILIES):
        _style(ax)
        draw_panel(ax, models)
        ax.set_xticks(np.arange(len(models)), _tick_labels(models, summary))
        ax.set_xlim(-0.5, len(models) - 0.5)
        ax.set_title(family, fontsize=10, color=INK, loc="left")
    for ax in axes[::4]:
        ax.set_ylabel(ylabel, color=INK, fontsize=9)
    source = legend_panel(axes)
    if source is not None:
        handles, labels = source.get_legend_handles_labels()
        axes[-1].legend(handles, labels, loc="center", frameon=False, fontsize=9, title=legend_title, title_fontsize=9)
    fig.suptitle(title, fontsize=11, color=INK, x=0.01, ha="left")
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    return save_fig(fig, out, stem, dpi=200)


def figure_arms(summary: dict[str, dict], out: Path) -> list[Path]:
    """Save arm pass rates along each family ladder as PDF and PNG under ``out``."""

    def panel(ax, models):
        for k, arm in enumerate(ARMS):
            off = (k - 1.5) * 0.08
            y, lo, hi, x = [], [], [], []
            for i, model in enumerate(models):
                st = summary.get(model, {}).get("arms", {}).get(arm)
                if not st or st["mean"] is None or st["n_seeds"] < MIN_PLOT_SEEDS:
                    continue
                x.append(i + off)
                y.append(st["mean"])
                lo.append(st["mean"] - st["lo"])
                hi.append(st["hi"] - st["mean"])
            if x:
                ax.errorbar(x, y, yerr=[lo, hi], color=ARM_COLOR[arm], marker=ARM_MARKER[arm], markersize=5,
                            linewidth=1.5, capsize=2, elinewidth=1, label=arm)
        ax.set_ylim(0, 1.02)

    return _ladder_figure(summary, out, "horn_ladder_arms", panel, lambda axes: axes[0], "arm", "pass@1",
                          "Horn bench: pass rate per arm along each family ladder (95% CI over seeds)")


def figure_deltas(summary: dict[str, dict], out: Path) -> list[Path]:
    """Save the three deltas along each family ladder with CI bands under ``out``."""

    def panel(ax, models):
        ax.axhline(0, color=AXIS, linewidth=1)
        for k, (a, b) in enumerate(DELTAS):
            name = f"{a}-{b}"
            x, y, lo, hi = [], [], [], []
            for i, model in enumerate(models):
                d = summary.get(model, {}).get("deltas", {}).get(name)
                if not d or d["n_seeds"] < MIN_PLOT_SEEDS:
                    continue
                x.append(i)
                y.append(d["mean"])
                lo.append(d["lo"])
                hi.append(d["hi"])
            if not x:
                continue
            color = DELTA_COLOR[k]
            if len(x) == 1:
                ax.errorbar(x, y, yerr=[[y[0] - lo[0]], [hi[0] - y[0]]], color=color, capsize=2, elinewidth=1, linewidth=0)
            else:
                ax.fill_between(x, lo, hi, color=color, alpha=0.15, linewidth=0)
            ax.plot(x, y, color=color, marker=DELTA_MARKER[k], markersize=5, linewidth=1.5, label=f"{a} − {b}")

    def first_with_all(axes):
        return next((ax for ax in axes if len(ax.get_legend_handles_labels()[1]) == len(DELTAS)), None)

    return _ladder_figure(summary, out, "horn_ladder_deltas", panel, first_with_all, "contrast",
                          "Δ pass@1 (points) vs both",
                          "Horn bench: arm minus both along each family ladder (band = seed-paired 95% CI)")


# -------------------------------------------------------------------------------- main


def data_checks(summary: dict[str, dict], anomalies: list[str]) -> None:
    """Append notes to ``anomalies`` for readings that need a second look."""
    for model, s in summary.items():
        a = s["arms"]
        ns = {arm: a[arm]["n"] for arm in ARMS}
        for arm in ARMS:
            if 0 < a[arm]["n"] and a[arm]["n"] > N_SEEDS * N_REPS:
                anomalies.append(f"{model}/{arm}: {a[arm]['n']} cells, more than {N_SEEDS * N_REPS}")
        if s["n"] < MIN_CHECK_CELLS:
            anomalies.append(f"{model}: n={s['n']} < {MIN_CHECK_CELLS}, early rows only; arm checks skipped")
            continue
        if max(ns.values()) - min(ns.values()) > 30:
            anomalies.append(f"{model}: unbalanced arms {ns}")
        if a["pad"]["mean"] is not None and a["lem"]["mean"] is not None and a["pad"]["mean"] > a["lem"]["mean"] + 0.02:
            anomalies.append(f"{model}: pad ({a['pad']['mean']:.3f}) above lem ({a['lem']['mean']:.3f})")
        if a["lem"]["mean"] is not None and not (0.5 <= a["lem"]["mean"] <= 0.95):
            anomalies.append(f"{model}: lem = {a['lem']['mean']:.3f} at m={s['m']}, outside the 50-95% band")


@dataclass
class Results:
    """Pipeline outputs collected before any file is written."""

    models: dict[str, ModelRows]
    summary: dict[str, dict]
    diag: dict[str, dict[str, dict]]
    anomalies: list[str]


def run_pipeline(data: Path, scoring: str = DEFAULT_SCORING, keep_text: bool = False) -> Results:
    """Load, summarise, check, and diagnose without writing any files."""
    anomalies: list[str] = []
    models = load_data(data, anomalies, scoring, keep_text)
    summary = summarise(models)
    data_checks(summary, anomalies)
    return Results(models, summary, diagnostics(models), anomalies)


def write_outputs(res: Results, out: Path = OUT, spread: str = "ci", with_n: bool = True, figures: bool = True) -> list[Path]:
    """Write tables, JSON summary, and optional figures under ``out``."""
    out.mkdir(parents=True, exist_ok=True)
    md = markdown_table(res.summary, spread)
    diag_md = diagnostics_markdown(res.diag)
    written = [
        out / "horn_table.md",
        out / "horn_diagnostics.md",
        out / "horn_table.tex",
        out / "horn_table_full.tex",
        out / "horn_summary.json",
    ]
    written[0].write_text(md + "\n## Diagnostics per arm\n\n" + diag_md, encoding="utf-8")
    written[1].write_text(diag_md, encoding="utf-8")
    written[2].write_text(latex_table(res.summary, spread, with_n, "paper"), encoding="utf-8")
    written[3].write_text(latex_table(res.summary, spread, with_n, "full"), encoding="utf-8")
    written[4].write_text(
        json.dumps({"models": res.summary, "diagnostics": res.diag, "anomalies": res.anomalies}, indent=1),
        encoding="utf-8",
    )
    if figures:
        written += figure_arms(res.summary, out) + figure_deltas(res.summary, out)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", maxsplit=1)[0])
    ap.add_argument("--data", type=Path, required=True, help="the released results folder")
    ap.add_argument("--scoring", choices=list(SCORING_MODES), default=DEFAULT_SCORING)
    ap.add_argument("--out", type=Path, default=OUT, help="outputs go to <out>/<scoring>/")
    ap.add_argument("--spread", choices=("ci", "sd"), default="ci", help="what ± means in the arm columns")
    ap.add_argument("--no-n", action="store_true", help="drop the n column from the LaTeX table")
    ap.add_argument("--no-figures", action="store_true")
    a = ap.parse_args(argv)

    if not a.no_figures:
        import matplotlib

        matplotlib.use("Agg")
    res = run_pipeline(a.data, a.scoring)
    written = write_outputs(res, a.out / a.scoring, a.spread, not a.no_n, not a.no_figures)

    print(markdown_table(res.summary, a.spread))
    print("## Diagnostics per arm\n")
    print(diagnostics_markdown(res.diag))
    print("Notes:")
    for line in res.anomalies:
        print(f"- {line}")
    print("\nWrote " + ", ".join(str(p) for p in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
