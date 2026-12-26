"""Route choice and proof length per model and arm for the Horn bench.

Reads the deduped released rows through ``horn_results.run_pipeline`` and
writes ``horn_routes.md``, ``horn_routes.tex``, ``horn_routes.json``,
``horn_routes.{png,pdf}``, ``horn_route_outcomes.{png,pdf}``,
``horn_route_outcomes5.{png,pdf}``, and
``horn_route_outcomes5_models.{png,pdf}`` into ``<out>/<scoring>/``.
``make_figures.py`` calls ``run`` once per scoring mode.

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
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

import horn_results as hr

from smolbench.io import tables
from smolbench.io.figures import (
    grouped_outcome_figure,
    outcome_figure,
    routes_figure,
)

ARMS = hr.ARMS
NON_LEMMA = {"long", "mixed"}
ROUTES = (("short", "lemma only"), ("mixed", "mixed"), ("long", "tree only"))
LENGTH_ARMS = (("lem", "high density (lem)"), ("both", "low density (both)"))
#: Output cap of the roster runs (tokens).
OUTPUT_CAP = "131k"
#: Failure kinds, in table order. ``no_route`` = an invalid or incomplete answer
#: whose first step matched no rule, so the checker records no route.
FAIL_KINDS = (
    ("cap", f"hit the output cap ({OUTPUT_CAP}), no answer"),
    ("no_route", "invalid first step, no recognised rule"),
    ("no_answer", "no answer or gave up"),
    ("lemma", "invalid step after valid lemma steps"),
    ("tree", "invalid step after entering a tree"),
)
#: Upper limit of the steps/m panel. Ministral 3B and 8B run at m = 1, where
#: whiskers reach 8.
Y_CLIP = 4.5


# ---------------------------------------------------------------------------
# statistics


def _pct(k: int, n: int) -> float | None:
    return 100.0 * k / n if n else None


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
    """Compute counts, non-lemma shares, and steps/m for one model and arm.

    steps/m is computed on successes.
    """
    succ = [r for r in rows if r.get("verdict") == "success"]
    fail = [r for r in rows if r.get("verdict") != "success"]
    steps_m = np.array(
        [
            r["steps"] / m
            for r in succ
            if isinstance(r.get("steps"), (int, float))
        ],
        dtype=float,
    )
    mean, lo, hi = hr.mean_ci(steps_m, rng)
    routes = {k: sum(r.get("route") == k for r in succ) for k, _ in ROUTES}
    n_fail_routed = sum(bool(r.get("route")) for r in fail)
    non_lemma_succ = sum(r.get("route") in NON_LEMMA for r in succ)
    non_lemma_fail = sum(r.get("route") in NON_LEMMA for r in fail)
    return {
        "n": len(rows),
        "n_success": len(succ),
        "n_fail": len(fail),
        "n_fail_routed": n_fail_routed,
        "pass_rate": _pct(len(succ), len(rows)),
        "non_lemma_all": _pct(non_lemma_succ + non_lemma_fail, len(rows)),
        "non_lemma_success": _pct(non_lemma_succ, len(succ)),
        "non_lemma_fail": _pct(non_lemma_fail, len(fail)),
        "non_lemma_fail_routed": _pct(non_lemma_fail, n_fail_routed),
        "success_routes": routes,
        "n_non_lemma_success": non_lemma_succ,
        "n_non_lemma_fail": non_lemma_fail,
        "fail_breakdown": {
            k: sum(_fail_kind(r) == k for r in fail) for k, _ in FAIL_KINDS
        },
        "success_routes_pct_attempts": {
            k: _pct(v, len(rows)) for k, v in routes.items()
        },
        "steps_m_mean": mean,
        "steps_m_ci": [lo, hi] if steps_m.size else None,
        "steps_m_median": float(np.median(steps_m)) if steps_m.size else None,
        "steps_m_p25": (
            float(np.percentile(steps_m, 25)) if steps_m.size else None
        ),
        "steps_m_p75": (
            float(np.percentile(steps_m, 75)) if steps_m.size else None
        ),
        "steps_m_max": float(steps_m.max()) if steps_m.size else None,
        "steps_m": steps_m.tolist(),
    }


def route_stats(models: dict[str, hr.ModelRows]) -> dict[str, dict]:
    """Return per-model (ladder order) ``{"m": m, "arms": {arm: stats}}``.

    Imputed ``missing`` cells (flag ``d`` in the main table) carry no route or
    steps and are omitted, so ``n`` can be slightly below the main table's.
    """
    rng = np.random.default_rng(0)
    out: dict[str, dict] = {}
    for model, mr in models.items():
        by_arm = {
            a: [r for r in mr.arms[a] if r.get("verdict") != "missing"]
            for a in ARMS
        }
        out[model] = {
            "m": mr.m,
            "arms": {a: arm_stats(by_arm[a], mr.m, rng) for a in ARMS},
        }
    return out


# ---------------------------------------------------------------------------
# tables


def _f(v: float | None, fmt: str = "{:.0f}") -> str:
    return "—" if v is None else fmt.format(v)


#: (markdown head, LaTeX head or None to leave the column out, cell) after the
#: model and arm.
COLUMNS = (
    ("n", "$n$", lambda d: str(d["n"])),
    ("pass %", "pass \\%", lambda d: _f(d["pass_rate"])),
    (
        "non-lemma % of attempts",
        "non-lemma \\% attempts",
        lambda d: _f(d["non_lemma_all"]),
    ),
    (
        "non-lemma % of successes",
        "non-lemma \\% successes",
        lambda d: _f(d["non_lemma_success"]),
    ),
    (
        "non-lemma % of failures",
        "non-lemma \\% failures",
        lambda d: _f(d["non_lemma_fail"]),
    ),
    (
        "same, failures with a recognised rule (count)",
        None,
        lambda d: f"{_f(d["non_lemma_fail_routed"])} ({d["n_fail_routed"]})",
    ),
    (
        "success routes lemma/mixed/tree",
        None,
        lambda d: "/".join(str(d["success_routes"][k]) for k, _ in ROUTES),
    ),
    (
        "steps/m mean",
        "steps/$m$ mean",
        lambda d: _f(d["steps_m_mean"], "{:.2f}"),
    ),
    ("median", "steps/$m$ median", lambda d: _f(d["steps_m_median"], "{:.2f}")),
    (
        "p25–p75",
        None,
        lambda d: (
            f"{_f(d["steps_m_p25"], "{:.2f}")}–{_f(d["steps_m_p75"], "{:.2f}")}"
        ),
    ),
    ("max", None, lambda d: _f(d["steps_m_max"], "{:.1f}")),
)


def _ci(d: dict) -> str:
    if d["steps_m_mean"] is None:
        return "—"
    lo, hi = d["steps_m_ci"]
    return f"{d["steps_m_mean"]:.2f} [{lo:.2f}, {hi:.2f}]"


#: (head after the arm name, cell) of the proof-length table, for lem and both.
LENGTH_COLUMNS = (
    ("n succ", lambda d: str(d["n_success"])),
    ("mean [95% CI]", _ci),
    ("median", lambda d: _f(d["steps_m_median"], "{:.2f}")),
)


def markdown_table(stats: dict[str, dict]) -> str:
    rows = [
        [
            f"{hr.PAPER_NAME[model]} (m={s["m"]})",
            arm,
            *(cell(s["arms"][arm]) for _, _, cell in COLUMNS),
        ]
        for model, s in stats.items()
        for arm in ARMS
        if s["arms"][arm]["n"]
    ]
    return tables.md_table(
        ["Model", "arm", *(head for head, _, _ in COLUMNS)], rows
    )


def length_table(stats: dict[str, dict]) -> str:
    """Format proof length on successes (lem vs both), one row per model."""
    heads = [
        f"{arm} {head}" for arm in ("lem", "both") for head, _ in LENGTH_COLUMNS
    ]
    rows = []
    for model, s in stats.items():
        lem, both = s["arms"]["lem"], s["arms"]["both"]
        if lem["n"] or both["n"]:
            lem_m, both_m = lem["steps_m_mean"], both["steps_m_mean"]
            diff = None if lem_m is None or both_m is None else both_m - lem_m
            cells = (cell(d) for d in (lem, both) for _, cell in LENGTH_COLUMNS)
            rows.append(
                [hr.PAPER_NAME[model], str(s["m"]), *cells, _f(diff, "{:+.2f}")]
            )
    return tables.md_table(["Model", "m", *heads, "both − lem (mean)"], rows)


def _span(xs: list[float], fmt: str = "{:.0f}") -> str:
    """Return ``lo–hi`` for ``xs``, or ``—`` when empty."""
    return f"{fmt.format(min(xs))}–{fmt.format(max(xs))}" if xs else "—"


def reading(stats: dict[str, dict]) -> str:
    """Return a short plain-English summary.

    It is computed from the current numbers.
    """
    arms = [s["arms"] for s in stats.values()]
    both = [a["both"] for a in arms if a["both"]["n_success"]]
    if not both:
        return "No both-arm successes yet.\n"
    succ_share = [d["non_lemma_success"] for d in both]
    fail_share = [d["non_lemma_fail"] for d in both if d["n_fail"]]
    disc_fail = [
        a["disc"]["non_lemma_fail"] for a in arms if a["disc"]["n_fail"]
    ]
    below_pad = [
        a["pad"]["pass_rate"]
        > a["both"]["success_routes_pct_attempts"]["short"]
        for a in arms
        if a["pad"]["n"] and a["both"]["n"]
    ]
    lens = [
        (a["lem"]["steps_m_mean"], a["both"]["steps_m_mean"])
        for s, a in zip(stats.values(), arms)
        if a["lem"]["steps_m_mean"] is not None
        and a["both"]["steps_m_mean"] is not None
        and s["m"] > 1
    ]
    n_longer = sum(b > l for l, b in lens)
    return (
        f"In the both arm, {_span(succ_share)}% of a model's successful proofs "
        "apply at least one derivation-tree rule (median over models "
        f"{np.median(succ_share):.0f}%), and {_span(fail_share)}% of its "
        "failures had entered a tree before the failing step, against "
        f"{_span(disc_fail)}% of failures touching a dead rule in disc. The "
        "lemma-only success rate in both is below pad's success rate for "
        f"{sum(below_pad)} of {len(below_pad)} models: usable trees pull "
        "attempts off the short route, and the tree-route successes do not "
        "make up the loss. Successful both-arm proofs are longer than lem "
        f"proofs for {n_longer} of {len(lens)} models with m > 1, with means "
        f"of {_span([b for _, b in lens], "{:.2f}")} m against "
        f"{_span([l for l, _ in lens], "{:.2f}")} m, far below the 3 m of a "
        "full tree route, so models mix a few tree steps into a mostly lemma "
        "proof rather than replacing it.\n"
    )


def markdown(stats: dict[str, dict]) -> str:
    return (
        "# Horn bench: proof routes and proof length\n\n"
        "Generated by `notebooks/deduction/analysis/horn_routes.py`. Do not "
        "edit by hand.\n\n"
        "## Reading\n\n" + reading(stats) + "\n"
        "## Routes per model and arm\n\n" + markdown_table(stats) + "\n"
        "non-lemma = route `long` or `mixed` from the checker: a "
        "derivation-tree rule in `both`, a dead-tree rule in `disc`. Only "
        "`both` has a valid tree route; a non-lemma step in `disc` is a detour "
        "into a dead rule and fails, so every `disc` success is lemma-only; "
        "`lem` and `pad` show no non-lemma rule, so the share is 0 there by "
        "construction. For a failure the failing step's rule counts, so "
        "'non-lemma % of failures' is the share of failures that applied or "
        "tried a non-lemma rule before failing. The next column restricts the "
        "denominator to failures with at least one recognised rule (it drops "
        "output-cap hits, empty answers and an invented first rule), count in "
        "parentheses. steps/m = valid derive lines on successes over the chain "
        "length; 1 = the lemma route, about 3 = the full depth-2 tree route; a "
        "lemma-only proof above 1 applied redundant alternative lemmas. n "
        "counts cells on disk; imputed missing cells (flag d in the main "
        "table) are left out.\n\n"
        "## Route by outcome, % of attempts, mean over models\n\n"
        + outcomes_markdown(stats, split=False)
        + "\n"
        "Figure `horn_route_outcomes.png`. Lemma route = no non-lemma rule "
        "applied, which includes failures with no valid step (cap hit, no "
        "answer, invented first rule). Each model weighs equally at its own "
        "m.\n\n"
        "### With no-proof failures split out\n\n"
        + outcomes_markdown(stats, split=True)
        + "\n"
        "Figure `horn_route_outcomes5.png`. 'no proof' = output-cap hit "
        f"({OUTPUT_CAP}), no answer, or no recognised step; 'lemma, failure' "
        "is then only a proof of valid lemma steps that broke.\n\n"
        "### Per model\n\n"
        + outcomes_markdown(stats, split=True, per_model=True)
        + "\n"
        "Figure `horn_route_outcomes5_models.png`. `mean` is the arithmetic "
        "mean of each segment over models.\n\n"
        "### Failure kinds, % of attempts, pooled over all cells\n\n"
        + decomposition_markdown(stats)
        + "\n"
        f"The output cap is {OUTPUT_CAP} tokens; the largest prompts leave "
        "about 101k-126k). A cap hit has no derive lines. 'invalid step after "
        "valid lemma steps' is a lemma-only route that broke: an invented rule "
        "or a lemma whose premise was not yet derived. 'after entering a tree' "
        "exists only in both (dead-tree detours in disc count here too). "
        "Pooled, not model-averaged, so it differs slightly from the tables "
        "above.\n\n"
        "## Proof length on successes, high (lem) vs low density (both)\n\n"
        + length_table(stats)
        + "\n"
        "Mean steps/m with a 95% percentile-bootstrap CI over cells (5000 "
        "draws). The distribution is the right panel of `horn_routes.png`: "
        "boxes give the median and quartiles, whiskers 1.5 IQR, no outliers, "
        f"and the axis is clipped at {Y_CLIP}. Ministral 3B and 8B run at m = "
        "1, where one extra step doubles the ratio.\n"
    )


def latex(stats: dict[str, dict]) -> str:
    """Format a LaTeX table with one row per model and arm."""
    columns = [(head, cell) for _, head, cell in COLUMNS if head is not None]
    groups = []
    for model, s in stats.items():
        name = f"{hr.PAPER_NAME[model]} ($m={s["m"]}$)"
        rows = [
            [
                name if i == 0 else "",
                arm,
                *(cell(s["arms"][arm]) for _, cell in columns),
            ]
            for i, arm in enumerate(ARMS)
            if s["arms"][arm]["n"]
        ]
        if rows:
            groups.append(rows)
    note = (
        "% Generated by notebooks/deduction/analysis/horn_routes.py. "
        "Needs booktabs.\n"
    )
    return note + tables.tabular(
        "llrrrrrrr", ["Model", "arm", *(head for head, _ in columns)], groups
    )


# ---------------------------------------------------------------------------
# figure


def figure(stats: dict[str, dict], out: Path) -> list[Path]:
    """Plot both-arm route shares and lem vs both proof lengths.

    Left panel: both-arm successes by route as % of attempts (stacked), with
    pad's pass rate as a marker. Right panel: steps/m on successes for lem vs
    both as boxplots (median, quartiles, 1.5 IQR whiskers, no outliers) clipped
    at ``Y_CLIP``.
    """
    models = [
        m
        for m, s in stats.items()
        if s["arms"]["both"]["n"] and s["arms"]["lem"]["n"]
    ]
    arms = [stats[m]["arms"] for m in models]
    routes = [a["both"]["success_routes_pct_attempts"] for a in arms]
    return routes_figure(
        [hr.PAPER_NAME[m] for m in models],
        {
            f"both: {label}": [r[key] or 0.0 for r in routes]
            for key, label in ROUTES
        },
        (
            "pad: pass rate (all lemma only)",
            [a["pad"]["pass_rate"] if a["pad"]["n"] else np.nan for a in arms],
        ),
        {
            label: [a[arm]["steps_m"] for a in arms]
            for arm, label in LENGTH_ARMS
        },
        Y_CLIP,
        out,
        "horn_routes",
    )


#: Outcome segments, bottom to top of a bar: ``figures.OUTCOME_STYLE`` key ->
#: label.
SEGMENTS = {
    "lemma_success": "lemma, success",
    "lemma_fail": "lemma, failure",
    "no_proof": "no proof",
    "tree_success": "tree, success",
    "tree_fail": "tree, failure",
}
#: Under each bar of the per-model figure: H = high density, H+I = high
#: density + irrelevant, L = low density.
BAR_LABEL = {"lem": "H", "pad": "H+I", "both": "L"}
#: Arm labels on the outcome figures: the paper's names, never the arm codes.
OUTCOME_ARM_LABEL = {
    "lem": "high density",
    "pad": "high density +\nirrelevant",
    "both": "low density",
}


def _segments(split: bool) -> dict[str, str]:
    """Return ``SEGMENTS``, omitting ``no_proof`` when ``split`` is false."""
    return {
        k: label for k, label in SEGMENTS.items() if split or k != "no_proof"
    }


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
        counts = (
            d["n_success"] - ts,
            fb["lemma"],
            fb["cap"] + fb["no_route"] + fb["no_answer"],
            ts,
            fb["tree"],
        )
    else:
        tf = d["n_non_lemma_fail"]
        counts = (d["n_success"] - ts, d["n_fail"] - tf, ts, tf)
    return {k: 100.0 * c / d["n"] for k, c in zip(_segments(split), counts)}


def model_shares(
    stats: dict[str, dict], split: bool
) -> dict[str, dict[str, dict[str, float]]]:
    """Return paper name -> arm -> segment -> % of that model's attempts."""
    out = {}
    for model, s in stats.items():
        per_arm = {
            a: _percentages(s["arms"][a], split)
            for a in hr.PAPER_ARMS
            if s["arms"][a]["n"]
        }
        if per_arm:
            out[hr.PAPER_NAME[model]] = per_arm
    return out


def mean_shares(
    stats: dict[str, dict], split: bool
) -> dict[str, dict[str, float]]:
    """Return arm -> segment -> % of attempts, averaged equally over models.

    "lemma route" means no non-lemma rule applied, which includes failures with
    no valid step (cap hit, no answer, invented first rule). Only ``both`` can
    show a tree rule; in ``lem`` and ``pad`` the tree segments are 0 by
    construction.
    """
    by_model = model_shares(stats, split).values()
    out: dict[str, dict[str, float]] = {}
    for arm in hr.PAPER_ARMS:
        rows = [d[arm] for d in by_model if arm in d]
        out[arm] = {
            k: float(np.mean([r[k] for r in rows])) if rows else 0.0
            for k in _segments(split)
        }
    return out


def _with_mean(
    by_model: dict[str, dict[str, dict[str, float]]],
) -> dict[str, dict[str, dict[str, float]]]:
    """Return ``by_model`` plus a ``mean`` group.

    The group holds per-segment arithmetic means.
    """
    mean = {}
    for arm in hr.PAPER_ARMS:
        rows = [d[arm] for d in by_model.values() if arm in d]
        if rows:
            # Summed model by model, unlike mean_shares; the two can differ in
            # the last bit.
            mat = np.array([list(r.values()) for r in rows])
            mean[arm] = dict(zip(rows[0], mat.mean(axis=0)))
    return {**by_model, "mean": mean}


def figure_outcomes(
    stats: dict[str, dict], out: Path, split: bool
) -> list[Path]:
    """Plot one stacked bar per arm comparing lemma route vs tree rule outcomes.

    Args:
        split: If true, show no-proof failures as a fifth segment.
    """
    shares = mean_shares(stats, split)
    n_models = sum(1 for s in stats.values() if s["arms"]["both"]["n"])
    return outcome_figure(
        {OUTCOME_ARM_LABEL[a]: shares[a] for a in hr.PAPER_ARMS},
        _segments(split),
        f"% of attempts, mean over {n_models} models",
        out,
        "horn_route_outcomes5" if split else "horn_route_outcomes",
    )


def figure_outcomes_models(stats: dict[str, dict], out: Path) -> list[Path]:
    """Plot per-model stacked bars (H, H+I, L) and a mean group.

    The bars have five outcome segments.
    """
    return grouped_outcome_figure(
        _with_mean(model_shares(stats, split=True)),
        BAR_LABEL,
        SEGMENTS,
        "H = high density, H+I = high density + irrelevant, L = low density",
        out,
        "horn_route_outcomes5_models",
    )


def outcomes_markdown(
    stats: dict[str, dict], split: bool, per_model: bool = False
) -> str:
    """Format the shares behind an outcome figure as a Markdown table."""
    groups = (
        _with_mean(model_shares(stats, split))
        if per_model
        else {"mean": mean_shares(stats, split)}
    )
    heads = (["Model"] if per_model else []) + [
        "arm",
        *_segments(split).values(),
    ]
    rows = [
        ([name] if per_model else [])
        + [
            OUTCOME_ARM_LABEL[arm].replace("\n", " "),
            *(f"{v:.1f}" for v in d[arm].values()),
        ]
        for name, d in groups.items()
        for arm in hr.PAPER_ARMS
        if arm in d
    ]
    return tables.md_table(heads, rows)


def decomposition_markdown(stats: dict[str, dict]) -> str:
    """Format failure kinds per arm as % of attempts, pooled over all models."""
    arms = {a: [s["arms"][a] for s in stats.values()] for a in ARMS}
    n = {a: sum(d["n"] for d in arms[a]) for a in ARMS}
    counts = {
        label: {a: sum(d["fail_breakdown"][key] for d in arms[a]) for a in ARMS}
        for key, label in FAIL_KINDS
    }
    counts["success"] = {a: sum(d["n_success"] for d in arms[a]) for a in ARMS}
    rows = [
        [label, *(_f(_pct(k[a], n[a]), "{:.1f}") for a in ARMS)]
        for label, k in counts.items()
    ]
    return tables.md_table(
        ["failure kind", *ARMS],
        [*rows, ["n attempts", *(str(n[a]) for a in ARMS)]],
    )


# ---------------------------------------------------------------------------
# driver


def run(data: Path, scoring: str, out: Path) -> None:
    """Write route tables and figures to ``out`` and print the markdown ones."""
    stats = route_stats(hr.run_pipeline(data, scoring)[0])
    out.mkdir(parents=True, exist_ok=True)
    slim = {
        m: {
            "m": s["m"],
            "arms": {
                arm: {k: v for k, v in d.items() if k != "steps_m"}
                for arm, d in s["arms"].items()
            },
        }
        for m, s in stats.items()
    }
    texts = {
        "horn_routes.md": markdown(stats),
        "horn_routes.tex": latex(stats),
        "horn_routes.json": json.dumps(slim, indent=1),
    }
    written = tables.write_texts(out, texts) + figure(stats, out)
    written += figure_outcomes(stats, out, split=False) + figure_outcomes(
        stats, out, split=True
    )
    written += figure_outcomes_models(stats, out)
    print(texts["horn_routes.md"])
    print("Wrote " + ", ".join(str(p) for p in written))
