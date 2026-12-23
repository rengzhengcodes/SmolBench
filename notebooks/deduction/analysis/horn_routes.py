"""Route choice and proof length per model and arm for the Horn bench.

Reads the deduped released rows through ``horn_results.run_pipeline`` and
writes ``horn_routes.md``, ``horn_routes.tex``, ``horn_routes.json``,
``horn_routes.{png,pdf}``, ``horn_route_outcomes.{png,pdf}``,
``horn_route_outcomes5.{png,pdf}``, and ``horn_route_outcomes5_models.{png,pdf}``
into ``<out>/<scoring>/`` (defaulting to ``horn_results.OUT`` /
``horn_results.DEFAULT_SCORING``).

Route (``smolbench.deduction.horn.checker.route_of``) is ``short`` (only chain
lemmas applied), ``long`` (only derivation-tree rules), or ``mixed`` (both).
For a failure the failing step's rule is included, so a failure with route
``long`` or ``mixed`` applied or tried a tree rule (``both``) or a dead-tree
rule (``disc``) before failing. An empty route means no recognised rule at all
(output-cap hit, no answer, or an invented rule on the first step). Only
``both`` has a valid tree route. In ``disc`` a non-lemma step is a detour into
a dead rule, which can never be a valid step, so every ``disc`` success is
lemma-only. ``lem`` and ``pad`` show no non-lemma rule, so the share is 0
there by construction.

Proof length is ``steps`` (valid derive lines) on successes divided by the
theory's chain length ``m``. 1.0 is the designed lemma route; the full tree
route at depth 2 is about 3. A lemma-only proof above 1.0 applied redundant
alternative lemmas.

Usage: ``horn_routes.py --data DIR [--scoring iclr|default] [--out DIR] [--no-figures]``
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import horn_results as hr  # noqa: E402

ARMS = ("lem", "pad", "disc", "both")
NON_LEMMA = {"long", "mixed"}
ROUTES = (("short", "lemma only"), ("mixed", "mixed"), ("long", "tree only"))
LENGTH_ARMS = (("lem", "high density (lem)"), ("both", "low density (both)"))
N_BOOT = 5000
#: Output cap of the roster runs (tokens).
OUTPUT_CAP = "131k"
#: Failure kinds, in table order. ``no_route`` = an invalid or incomplete answer whose first
#: step matched no rule, so the checker records no route.
FAIL_KINDS = (
    ("cap", f"hit the output cap ({OUTPUT_CAP}), no answer"),
    ("no_route", "invalid first step, no recognised rule"),
    ("no_answer", "no answer or gave up"),
    ("lemma", "invalid step after valid lemma steps"),
    ("tree", "invalid step after entering a tree"),
)
#: Upper limit of the steps/m panel. Ministral 3B and 8B run at m = 1, where whiskers reach 8.
Y_CLIP = 4.5


# --------------------------------------------------------------------------- statistics


def _pct(k: int, n: int) -> float | None:
    return 100.0 * k / n if n else None


def _mean_ci(x: np.ndarray, rng: np.random.Generator) -> tuple[float, float, float] | None:
    """Return the mean and 95% percentile-bootstrap CI over cells."""
    if x.size == 0:
        return None
    if x.size == 1:
        return float(x[0]), float(x[0]), float(x[0])
    draws = rng.choice(x, size=(N_BOOT, x.size), replace=True).mean(axis=1)
    return float(x.mean()), float(np.percentile(draws, 2.5)), float(np.percentile(draws, 97.5))


def _fail_kind(r: dict) -> str:
    v = r.get("verdict")
    if v == "length":
        return "cap"
    if v in ("no_answer", "given_up"):
        return "no_answer"
    route = r.get("route")
    if route in NON_LEMMA:
        return "tree"
    return "lemma" if route == "short" else "no_route"


def arm_stats(rows: list[dict], m: int, rng: np.random.Generator) -> dict:
    """Compute counts, non-lemma shares, and steps/m on successes for one model and arm."""
    succ = [r for r in rows if r.get("verdict") == "success"]
    fail = [r for r in rows if r.get("verdict") != "success"]
    fail_routed = [r for r in fail if r.get("route")]
    steps_m = np.array(
        [r["steps"] / m for r in succ if isinstance(r.get("steps"), (int, float))], dtype=float
    )
    ci = _mean_ci(steps_m, rng)
    routes = {k: sum(r.get("route") == k for r in succ) for k, _ in ROUTES}
    return {
        "n": len(rows),
        "n_success": len(succ),
        "n_fail": len(fail),
        "n_fail_routed": len(fail_routed),
        "pass_rate": _pct(len(succ), len(rows)),
        "non_lemma_all": _pct(sum(r.get("route") in NON_LEMMA for r in rows), len(rows)),
        "non_lemma_success": _pct(sum(r.get("route") in NON_LEMMA for r in succ), len(succ)),
        "non_lemma_fail": _pct(sum(r.get("route") in NON_LEMMA for r in fail), len(fail)),
        "non_lemma_fail_routed": _pct(
            sum(r.get("route") in NON_LEMMA for r in fail_routed), len(fail_routed)
        ),
        "success_routes": routes,
        "n_non_lemma_success": sum(r.get("route") in NON_LEMMA for r in succ),
        "n_non_lemma_fail": sum(r.get("route") in NON_LEMMA for r in fail),
        "fail_breakdown": {k: sum(_fail_kind(r) == k for r in fail) for k, _ in FAIL_KINDS},
        "success_routes_pct_attempts": {k: _pct(v, len(rows)) for k, v in routes.items()},
        "steps_m_mean": ci[0] if ci else None,
        "steps_m_ci": [ci[1], ci[2]] if ci else None,
        "steps_m_median": float(np.median(steps_m)) if steps_m.size else None,
        "steps_m_p25": float(np.percentile(steps_m, 25)) if steps_m.size else None,
        "steps_m_p75": float(np.percentile(steps_m, 75)) if steps_m.size else None,
        "steps_m_max": float(steps_m.max()) if steps_m.size else None,
        "steps_m": steps_m.tolist(),
    }


def route_stats(res: hr.Results, seed: int = 0) -> dict[str, dict]:
    """Return per-model (ladder order) ``{"m": m, "arms": {arm: stats}}``.

    Imputed ``missing`` cells (flag ``d`` in the main table) carry no route or
    steps and are omitted, so ``n`` can be slightly below the main table's.
    """
    rng = np.random.default_rng(seed)
    out: dict[str, dict] = {}
    for model, mr in res.models.items():
        by_arm = {a: [r for r in mr.arms[a] if r.get("verdict") != "missing"] for a in ARMS}
        out[model] = {"m": mr.m, "arms": {a: arm_stats(by_arm[a], mr.m, rng) for a in ARMS}}
    return out


# --------------------------------------------------------------------------- tables


def _f(v: float | None, fmt: str = "{:.0f}") -> str:
    return "—" if v is None else fmt.format(v)


#: (markdown head, LaTeX head or None to leave the column out, cell) after the model and arm.
COLUMNS = (
    ("n", "$n$", lambda d: str(d["n"])),
    ("pass %", "pass \\%", lambda d: _f(d["pass_rate"])),
    ("non-lemma % of attempts", "non-lemma \\% attempts", lambda d: _f(d["non_lemma_all"])),
    ("non-lemma % of successes", "non-lemma \\% successes", lambda d: _f(d["non_lemma_success"])),
    ("non-lemma % of failures", "non-lemma \\% failures", lambda d: _f(d["non_lemma_fail"])),
    ("same, failures with a recognised rule (count)", None,
     lambda d: f"{_f(d['non_lemma_fail_routed'])} ({d['n_fail_routed']})"),
    ("success routes lemma/mixed/tree", None, lambda d: "/".join(str(d["success_routes"][k]) for k, _ in ROUTES)),
    ("steps/m mean", "steps/$m$ mean", lambda d: _f(d["steps_m_mean"], "{:.2f}")),
    ("median", "steps/$m$ median", lambda d: _f(d["steps_m_median"], "{:.2f}")),
    ("p25–p75", None, lambda d: f"{_f(d['steps_m_p25'], '{:.2f}')}–{_f(d['steps_m_p75'], '{:.2f}')}"),
    ("max", None, lambda d: _f(d["steps_m_max"], "{:.1f}")),
)


def markdown_table(stats: dict[str, dict]) -> str:
    rows = []
    for model, s in stats.items():
        for arm in ARMS:
            d = s["arms"][arm]
            if d["n"]:
                rows.append([f"{hr.PAPER_NAME[model]} (m={s['m']})", arm, *(cell(d) for _, _, cell in COLUMNS)])
    return hr.md_table(["Model", "arm", *(head for head, _, _ in COLUMNS)], rows)


def length_table(stats: dict[str, dict]) -> str:
    """Format proof length on successes (lem vs both), one row per model."""
    heads = ["Model", "m", "lem n succ", "lem mean [95% CI]", "lem median", "both n succ", "both mean [95% CI]", "both median", "both − lem (mean)"]
    rows = []
    for model, s in stats.items():
        l, b = s["arms"]["lem"], s["arms"]["both"]
        if not l["n"] and not b["n"]:
            continue
        diff = (b["steps_m_mean"] - l["steps_m_mean"]) if b["steps_m_mean"] is not None and l["steps_m_mean"] is not None else None
        rows.append([
            hr.PAPER_NAME[model], str(s["m"]), str(l["n_success"]), _ci(l), _f(l["steps_m_median"], "{:.2f}"),
            str(b["n_success"]), _ci(b), _f(b["steps_m_median"], "{:.2f}"), _f(diff, "{:+.2f}"),
        ])
    return hr.md_table(heads, rows)


def _ci(d: dict) -> str:
    if d["steps_m_mean"] is None:
        return "—"
    lo, hi = d["steps_m_ci"]
    return f"{d['steps_m_mean']:.2f} [{lo:.2f}, {hi:.2f}]"


def _span(xs: list[float], fmt: str = "{:.0f}") -> str:
    """Return ``lo–hi`` for ``xs``, or ``—`` when empty."""
    return f"{fmt.format(min(xs))}–{fmt.format(max(xs))}" if xs else "—"


def reading(stats: dict[str, dict]) -> str:
    """Return a short plain-English summary computed from the current numbers."""
    both = [(m, s["arms"]["both"]) for m, s in stats.items() if s["arms"]["both"]["n_success"]]
    if not both:
        return "No both-arm successes yet.\n"
    succ_share = [d["non_lemma_success"] for _, d in both]
    fail_share = [d["non_lemma_fail"] for _, d in both if d["n_fail"]]
    disc_fail = [s["arms"]["disc"]["non_lemma_fail"] for s in stats.values() if s["arms"]["disc"]["n_fail"]]
    lost = [
        (m, s["arms"]["pad"]["pass_rate"], s["arms"]["both"]["success_routes_pct_attempts"]["short"])
        for m, s in stats.items()
        if s["arms"]["pad"]["n"] and s["arms"]["both"]["n"]
    ]
    n_lost = sum(pad > short for _, pad, short in lost)
    lens = [
        (s["arms"]["lem"]["steps_m_mean"], s["arms"]["both"]["steps_m_mean"])
        for s in stats.values()
        if s["arms"]["lem"]["steps_m_mean"] is not None and s["arms"]["both"]["steps_m_mean"] is not None and s["m"] > 1
    ]
    n_longer = sum(b > l for l, b in lens)
    return (
        f"In the both arm, {_span(succ_share)}% of a model's successful proofs apply at "
        f"least one derivation-tree rule (median over models {np.median(succ_share):.0f}%), and "
        f"{_span(fail_share)}% of its failures had entered a tree before the failing step, "
        f"against {_span(disc_fail)}% of failures touching a dead rule in disc. "
        f"The lemma-only success rate in both is below pad's success rate for {n_lost} of {len(lost)} models: "
        f"usable trees pull attempts off the short route, and the tree-route successes do not make up the loss. "
        f"Successful both-arm proofs are longer than lem proofs for {n_longer} of {len(lens)} models with m > 1, "
        f"with means of {_span([b for _, b in lens], '{:.2f}')} m against "
        f"{_span([l for l, _ in lens], '{:.2f}')} m, far below the 3 m of a full tree route, "
        f"so models mix a few tree steps into a mostly lemma proof rather than replacing it.\n"
    )


def markdown(stats: dict[str, dict]) -> str:
    return (
        "# Horn bench: proof routes and proof length\n\n"
        "Generated by `notebooks/deduction/analysis/horn_routes.py`. Do not edit by hand.\n\n"
        "## Reading\n\n" + reading(stats) + "\n"
        "## Routes per model and arm\n\n" + markdown_table(stats) + "\n"
        "non-lemma = route `long` or `mixed` from the checker: a derivation-tree rule in `both`, a dead-tree rule in "
        "`disc`. Only `both` has a valid tree route; a non-lemma step in `disc` is a detour into a dead rule and "
        "fails, so every `disc` success is lemma-only; `lem` and `pad` show no non-lemma rule, so the share is 0 "
        "there by construction. For a failure the failing step's rule counts, so 'non-lemma % of failures' is the "
        "share of failures that applied or tried a non-lemma rule before failing. The next column restricts the "
        "denominator to failures with at least one recognised rule (it drops output-cap hits, empty answers and "
        "an invented first rule), count in parentheses. steps/m = valid derive lines on successes over the chain "
        "length; 1 = the lemma route, about 3 = the full depth-2 tree route; a lemma-only proof above 1 applied "
        "redundant alternative lemmas. n counts cells on disk; imputed missing cells (flag d in the main table) "
        "are left out.\n\n"
        "## Route by outcome, % of attempts, mean over models\n\n" + outcomes_markdown(stats, split=False) + "\n"
        "Figure `horn_route_outcomes.png`. Lemma route = no non-lemma rule applied, which includes failures with "
        "no valid step (cap hit, no answer, invented first rule). Each model weighs equally at its own m.\n\n"
        "### With no-proof failures split out\n\n" + outcomes_markdown(stats, split=True) + "\n"
        f"Figure `horn_route_outcomes5.png`. 'no proof' = output-cap hit ({OUTPUT_CAP}), no answer, or no recognised "
        "step; 'lemma, failure' is then only a proof of valid lemma steps that broke.\n\n"
        "### Per model\n\n" + outcomes_markdown(stats, split=True, per_model=True) + "\n"
        "Figure `horn_route_outcomes5_models.png`. `mean` is the arithmetic mean of each segment over models.\n\n"
        "### Failure kinds, % of attempts, pooled over all cells\n\n" + decomposition_markdown(stats) + "\n"
        f"The output cap is {OUTPUT_CAP} tokens; the largest prompts "
        "leave about 101k-126k). A cap hit has no derive lines. 'invalid step after valid lemma steps' is a "
        "lemma-only route that broke: an invented rule or a lemma whose premise was not yet derived. 'after "
        "entering a tree' exists only in both (dead-tree detours in disc count here too). Pooled, not "
        "model-averaged, so it differs slightly from the tables above.\n\n"
        "## Proof length on successes, high (lem) vs low density (both)\n\n" + length_table(stats) + "\n"
        "Mean steps/m with a 95% percentile-bootstrap CI over cells (5000 draws). The distribution is the right "
        "panel of `horn_routes.png`: boxes give the median and quartiles, whiskers 1.5 IQR, no outliers, and the "
        f"axis is clipped at {Y_CLIP}. Ministral 3B and 8B run at m = 1, where one extra step doubles the ratio.\n"
    )


def latex(stats: dict[str, dict]) -> str:
    """Format a LaTeX table with one row per model and arm."""
    columns = [(head, cell) for _, head, cell in COLUMNS if head is not None]
    heads = ["Model", "arm", *(head for head, _ in columns)]
    lines = [
        "% Generated by notebooks/deduction/analysis/horn_routes.py. Needs booktabs.",
        "\\begin{tabular}{llrrrrrrr}",
        "\\toprule",
        " & ".join(heads) + " \\\\",
        "\\midrule",
    ]
    first = True
    for model, s in stats.items():
        if not any(s["arms"][a]["n"] for a in ARMS):
            continue
        if not first:
            lines.append("\\addlinespace")
        first = False
        for i, arm in enumerate(ARMS):
            d = s["arms"][arm]
            if not d["n"]:
                continue
            name = f"{hr.PAPER_NAME[model]} ($m={s['m']}$)" if i == 0 else ""
            lines.append(" & ".join([name, arm, *(cell(d) for _, cell in columns)]) + " \\\\")
    lines += ["\\bottomrule", "\\end{tabular}"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- figure


def figure(stats: dict[str, dict], out: Path) -> list[Path]:
    """Plot both-arm route shares and lem vs both proof lengths.

    Left panel: both-arm successes by route as % of attempts (stacked), with
    pad's pass rate as a marker. Right panel: steps/m on successes for lem vs
    both as boxplots (median, quartiles, 1.5 IQR whiskers, no outliers) clipped
    at ``Y_CLIP``.
    """
    import matplotlib.pyplot as plt

    models = [m for m in stats if stats[m]["arms"]["both"]["n"] and stats[m]["arms"]["lem"]["n"]]
    names = [hr.PAPER_NAME[m] for m in models]
    xs = np.arange(len(models))
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4))

    bottom = np.zeros(len(models))
    for key, label in ROUTES:
        vals = np.array([stats[m]["arms"]["both"]["success_routes_pct_attempts"][key] or 0.0 for m in models])
        ax1.bar(xs, vals, bottom=bottom, label=f"both: {label}")
        bottom += vals
    pad = [stats[m]["arms"]["pad"]["pass_rate"] if stats[m]["arms"]["pad"]["n"] else np.nan for m in models]
    ax1.plot(xs, pad, linestyle="none", marker="_", markersize=14, markeredgewidth=2, color="black", label="pad: pass rate (all lemma only)")
    ax1.set_xticks(xs)
    ax1.set_xticklabels(names, rotation=45, ha="right")
    ax1.set_ylabel("% of attempts, low density (both)")
    ax1.set_ylim(0, 100)
    ax1.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=2, fontsize=8, frameon=False)

    width = 0.38
    for k, (arm, label) in enumerate(LENGTH_ARMS):
        data = [stats[m]["arms"][arm]["steps_m"] or [np.nan] for m in models]
        color = f"C{k}"
        if models:  # boxplot rejects an empty list
            bp = ax2.boxplot(
                data,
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
    ax2.set_xticks(xs)
    ax2.set_xticklabels(names, rotation=45, ha="right")
    ax2.set_ylabel("proof steps / m (successes)")
    ax2.set_ylim(0.8, Y_CLIP)
    ax2.legend(loc="upper left", fontsize=8, frameon=False)
    fig.tight_layout()
    return hr.save_fig(fig, out, "horn_routes", dpi=150, bbox_inches="tight")


OUTCOME_ARMS = ("lem", "pad", "both")
#: Outcome segments, bottom to top of a bar: key -> (label, colour, hatch, alpha).
SEGMENTS = {
    "lemma_success": ("lemma, success", "C0", "", 1.0),
    "lemma_fail": ("lemma, failure", "C0", "//", 0.55),
    "no_proof": ("no proof", "0.6", "", 1.0),
    "tree_success": ("tree, success", "C1", "", 1.0),
    "tree_fail": ("tree, failure", "C1", "//", 0.55),
}
#: Under each bar of the per-model figure: H = high density, H+I = high density + irrelevant, L = low density.
BAR_LABEL = ("H", "H+I", "L")
#: Arm labels on the outcome figures: the paper's names, never the arm codes.
OUTCOME_ARM_LABEL = {"lem": "high density", "pad": "high density +\nirrelevant", "both": "low density"}


def _segments(split: bool) -> list[str]:
    """Return ``SEGMENTS`` keys, omitting ``no_proof`` when ``split`` is false."""
    return [k for k in SEGMENTS if split or k != "no_proof"]


def _percentages(d: dict, split: bool) -> dict[str, float]:
    """Return segment percentages of one model and arm's attempts.

    Args:
        d: Arm statistics dictionary.
        split: If true, give failures with no route their own ``no_proof``
            segment; otherwise count them as lemma failures.
    """
    ts = d["n_non_lemma_success"]
    if split:
        fb = d["fail_breakdown"]
        counts = (d["n_success"] - ts, fb["lemma"], fb["cap"] + fb["no_route"] + fb["no_answer"], ts, fb["tree"])
    else:
        tf = d["n_non_lemma_fail"]
        counts = (d["n_success"] - ts, d["n_fail"] - tf, ts, tf)
    return {k: 100.0 * c / d["n"] for k, c in zip(_segments(split), counts)}


def model_shares(stats: dict[str, dict], split: bool) -> dict[str, dict[str, dict[str, float]]]:
    """Return paper name -> arm -> segment -> % of that model's attempts."""
    out = {}
    for model, s in stats.items():
        per_arm = {a: _percentages(s["arms"][a], split) for a in OUTCOME_ARMS if s["arms"][a]["n"]}
        if per_arm:
            out[hr.PAPER_NAME[model]] = per_arm
    return out


def mean_shares(stats: dict[str, dict], split: bool) -> dict[str, dict[str, float]]:
    """Return arm -> segment -> % of attempts, averaged equally over models.

    "lemma route" means no non-lemma rule applied, which includes failures with
    no valid step (cap hit, no answer, invented first rule). Only ``both`` can
    show a tree rule; in ``lem`` and ``pad`` the tree segments are 0 by
    construction.
    """
    by_model = model_shares(stats, split).values()
    out: dict[str, dict[str, float]] = {}
    for arm in OUTCOME_ARMS:
        rows = [d[arm] for d in by_model if arm in d]
        out[arm] = {k: float(np.mean([r[k] for r in rows])) if rows else 0.0 for k in _segments(split)}
    return out


def _with_mean(by_model: dict[str, dict[str, dict[str, float]]]) -> dict[str, dict[str, dict[str, float]]]:
    """Return ``by_model`` plus a ``mean`` group with per-segment arithmetic means."""
    mean = {}
    for arm in OUTCOME_ARMS:
        rows = [d[arm] for d in by_model.values() if arm in d]
        if rows:
            # Summed model by model, unlike mean_shares; the two can differ in the last bit.
            mat = np.array([list(r.values()) for r in rows])
            mean[arm] = dict(zip(rows[0], mat.mean(axis=0)))
    return {**by_model, "mean": mean}


def _stack(ax, xs: np.ndarray, bars: list[dict[str, float]], split: bool, labelled: bool = True,
           annotate: bool = False, **style) -> None:
    """Stack segments of ``bars[i]`` at ``xs[i]``.

    Args:
        annotate: If true, label segments of 4% or more with their value.
    """
    bottom = np.zeros(len(bars))
    for key in _segments(split):
        label, color, hatch, alpha = SEGMENTS[key]
        vals = np.array([bar.get(key, 0.0) for bar in bars])
        ax.bar(xs, vals, bottom=bottom, color=color, hatch=hatch, edgecolor="white", alpha=alpha,
               label=label if labelled else None, **style)
        if annotate:
            for x, v, b in zip(xs, vals, bottom):
                if v >= 4:
                    ax.text(x, b + v / 2, f"{v:.0f}", ha="center", va="center", fontsize=9)
        bottom += vals


def figure_outcomes(stats: dict[str, dict], out: Path, split: bool) -> list[Path]:
    """Plot one stacked bar per arm comparing lemma route vs tree rule outcomes.

    Args:
        split: If true, show no-proof failures as a fifth segment.
    """
    import matplotlib.pyplot as plt

    shares = mean_shares(stats, split)
    n_models = sum(1 for s in stats.values() if s["arms"]["both"]["n"])
    fig, ax = plt.subplots(figsize=(5, 4))
    xs = np.arange(len(OUTCOME_ARMS))
    _stack(ax, xs, [shares[a] for a in OUTCOME_ARMS], split, annotate=True)
    ax.set_xticks(xs)
    ax.set_xticklabels([OUTCOME_ARM_LABEL[a] for a in OUTCOME_ARMS], fontsize=9)
    ax.set_ylabel(f"% of attempts, mean over {n_models} models")
    ax.set_ylim(0, 100)
    ax.legend(fontsize=8, loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=3 if split else 2, frameon=False)
    fig.tight_layout()
    stem = "horn_route_outcomes5" if split else "horn_route_outcomes"
    return hr.save_fig(fig, out, stem, dpi=150, bbox_inches="tight")


def figure_outcomes_models(stats: dict[str, dict], out: Path) -> list[Path]:
    """Plot per-model stacked bars (H, H+I, L) with five outcome segments and a mean group."""
    import matplotlib.pyplot as plt

    by_model = model_shares(stats, split=True)
    groups = _with_mean(by_model)
    names = list(groups)
    xs = np.arange(len(names))
    width = 0.27
    fig, ax = plt.subplots(figsize=(12, 4))
    for k, arm in enumerate(OUTCOME_ARMS):
        _stack(ax, xs + (k - 1) * width, [groups[n].get(arm, {}) for n in names], split=True, labelled=k == 0,
               width=width, linewidth=0.5)
    ax.axvline(len(by_model) - 0.5, color="black", linewidth=0.8, linestyle=":")
    for k, short in enumerate(BAR_LABEL):
        for x in xs:
            ax.text(x + (k - 1) * width, -1.5, short, ha="center", va="top", fontsize=6)
    ax.set_xticks(xs)
    ax.set_xticklabels(names, rotation=45, ha="right")
    ax.tick_params(axis="x", length=0, pad=10)
    ax.set_ylabel("% of attempts")
    ax.set_ylim(0, 100)
    ax.set_xlim(-0.6, len(names) - 0.4)
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=5, fontsize=8, frameon=False,
              title="H = high density, H+I = high density + irrelevant, L = low density", title_fontsize=8)
    fig.tight_layout()
    return hr.save_fig(fig, out, "horn_route_outcomes5_models", dpi=150, bbox_inches="tight")


def outcomes_markdown(stats: dict[str, dict], split: bool, per_model: bool = False) -> str:
    """Format the shares behind an outcome figure as a Markdown table."""
    groups = _with_mean(model_shares(stats, split)) if per_model else {"mean": mean_shares(stats, split)}
    heads = (["Model"] if per_model else []) + ["arm"] + [SEGMENTS[k][0] for k in _segments(split)]
    rows = [
        ([name] if per_model else [])
        + [OUTCOME_ARM_LABEL[arm].replace("\n", " "), *(f"{v:.1f}" for v in d[arm].values())]
        for name, d in groups.items()
        for arm in OUTCOME_ARMS
        if arm in d
    ]
    return hr.md_table(heads, rows)


def decomposition_markdown(stats: dict[str, dict]) -> str:
    """Format failure kinds per arm as % of attempts, pooled over all models."""
    heads = ["failure kind"] + list(ARMS)
    rows = []
    n = {a: sum(s["arms"][a]["n"] for s in stats.values()) for a in ARMS}
    for key, label in FAIL_KINDS:
        cells = []
        for a in ARMS:
            k = sum(s["arms"][a]["fail_breakdown"][key] for s in stats.values())
            cells.append(f"{100.0 * k / n[a]:.1f}" if n[a] else "—")
        rows.append([label, *cells])
    succ = [f"{100.0 * sum(s['arms'][a]['n_success'] for s in stats.values()) / n[a]:.1f}" if n[a] else "—" for a in ARMS]
    rows.append(["success", *succ])
    rows.append(["n attempts", *(str(n[a]) for a in ARMS)])
    return hr.md_table(heads, rows)


# --------------------------------------------------------------------------- driver


def write_outputs(stats: dict[str, dict], out: Path = hr.OUT, figures: bool = True) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    written = [out / "horn_routes.md", out / "horn_routes.tex", out / "horn_routes.json"]
    written[0].write_text(markdown(stats), encoding="utf-8")
    written[1].write_text(latex(stats), encoding="utf-8")
    slim = {
        m: {"m": s["m"], "arms": {a: {k: v for k, v in d.items() if k != "steps_m"} for a, d in s["arms"].items()}}
        for m, s in stats.items()
    }
    written[2].write_text(json.dumps(slim, indent=1), encoding="utf-8")
    if figures:
        written += figure(stats, out)
        written += figure_outcomes(stats, out, split=False) + figure_outcomes(stats, out, split=True)
        written += figure_outcomes_models(stats, out)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", maxsplit=1)[0])
    ap.add_argument("--data", type=Path, required=True, help="the released results folder")
    ap.add_argument("--scoring", choices=list(hr.SCORING_MODES), default=hr.DEFAULT_SCORING)
    ap.add_argument("--out", type=Path, default=hr.OUT, help="outputs go to <out>/<scoring>/")
    ap.add_argument("--no-figures", action="store_true")
    a = ap.parse_args(argv)
    if not a.no_figures:
        import matplotlib

        matplotlib.use("Agg")
    res = hr.run_pipeline(a.data, scoring=a.scoring)
    stats = route_stats(res)
    written = write_outputs(stats, a.out / a.scoring, not a.no_figures)
    print(markdown(stats))
    print("Wrote " + ", ".join(str(p) for p in written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
