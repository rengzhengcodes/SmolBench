"""Generate results tables and ladder figures for the Horn-rule benchmark.

The benchmark is a deduction benchmark.

Reads ``<data>/horn/rows/<model>.jsonl`` (one file per model with the 1,200
cells behind the paper table) and writes under ``<out>/<scoring>/``:
    horn_table.tex: Paper table with one row per model in ladder order, pass
        rates for ``lem``, ``pad``, and ``both``, and the two seed-paired deltas
        against ``both`` as plain point values.
    horn_table_full.tex: Same table grouped by family, with ``m``, ``n``, the
        ``disc`` arm, and its delta.
    horn_table.md: Full markdown table with ``n`` per arm, followed by the
        per-arm diagnostics table.
    horn_summary.json: All table values for downstream scripts.
    horn_diagnostics.md: Verdict counts, output-cap hits, and mean tokens per
        arm.
    horn_ladder_arms.{pdf,png}: Arm pass rates per family ladder.
    horn_ladder_deltas.{pdf,png}: The three deltas per family ladder with CI
        bands.

Statistics: The unit is the cell mean over replicates (pass@1), paired by theory
seed. A pass rate is the mean over seeds of per-seed pass@1; its ``±`` is the
half-width of a 95% percentile bootstrap CI over seeds (in ``horn_table.tex``,
the sd over seeds). A delta is the mean seed-paired difference in points with a
95% bootstrap CI and a sign-flip permutation p-value
(``smolbench.deduction.horn.stats.contrast``).

Scoring: Each row holds its verdict under both scoring modes
(``smolbench.deduction.horn.extract``): ``scoring: iclr`` uses the verdicts from
the ICLR 2027 submission, and ``scoring: default`` uses the default extractor.

``make_figures.py`` calls ``run`` once per scoring mode.
"""

from __future__ import annotations

import collections
import json
import random
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from smolbench.io import tables
from smolbench.io.figures import Point, ladder_figure
from smolbench.deduction.horn.render import ARMS
from smolbench.deduction.horn.stats import DELTAS, contrast
from smolbench.induction.repro import FAMILIES, load_protocol

OUT = Path(__file__).resolve().parents[1] / "results"
#: A token the Bedrock DeepSeek-V3.1 endpoint inserts into atoms (``bakal(极)``).
#: Rows that contain it are scored as written and counted in the notes.
CORRUPT_TOKEN = "极"

#: The paper table (``horn_table.tex``): three arms, two deltas, full model
#: names, no m or n.
PAPER_ARMS = ("lem", "pad", "both")
PAPER_DELTAS = (("lem", "both"), ("pad", "both"))
ARM_NAME = {
    "lem": "high density",
    "pad": "high density + irrelevant",
    "both": "low density",
    "disc": "dead trees",
}
DELTA_NAME = {
    ("lem", "both"): "$\\Delta$ (high $-$ low)",
    ("pad", "both"): "$\\Delta$ (irrelevant $-$ low)",
}
FAIL = {
    "length",
    "invalid_step",
    "incomplete",
    "given_up",
    "no_answer",
    "missing",
}

MODELS = tuple(m for _, ms in FAMILIES for m in ms)
#: The key without its family, in title case: ``gemma-4-e2b`` -> ``E2B``.
DISPLAY = {
    m: m.split(family.lower().replace(" ", "-") + "-", 1)[1].title()
    for family, models in FAMILIES
    for m in models
}
#: Model column of the paper table: the names the induction table used.
PAPER_NAME = {m: load_protocol()["models"][m]["name"] for m in MODELS}

#: m set by hand, outside the calibration rule (flag b).
FORCED = {"qwen3.5-397b-a17b"}
#: lem below 60% at m = 1 on the calibration seeds, so run at m = 1 (flag c).
BELOW_FLOOR = {"ministral-3-3b", "ministral-3-8b"}

N_FULL = 1200
#: Cells of a complete arm: 100 seeds of 3 replicates.
CELLS_PER_ARM = 300
N_BOOT = 5000
ALPHA = 0.05
#: Data checks that compare arms or judge the calibration wait for this many
#: cells per model: rows from a running box arrive in completion order, so early
#: pass rates are biased.
MIN_CHECK_CELLS = 300
#: A point or delta with fewer seeds than this is left off the figures (still in
#: the table).
MIN_PLOT_SEEDS = 10


# ---------------------------------------------------------------------- loading


def rung_m(rung: str) -> int:
    """Extract the chain length from a rung name such as ``m48``, ``calib_m48``.

    Raises:
        ValueError: If the name does not end in ``m<digits>``.
    """
    mt = re.search(r"m(\d+)$", str(rung))
    if mt is None:
        raise ValueError(f"rung {rung!r} does not end in m<chain length>")
    return int(mt.group(1))


@dataclass
class ModelRows:
    """One model's deduplicated rows."""

    m: int
    #: Whether some cells are ``missing`` and counted as failures (flag d).
    imputed: bool
    #: Arm -> rows in file order, which fixes the bootstrap draws.
    arms: dict[str, list[dict]]


def load_data(
    data: Path, scoring: str
) -> tuple[dict[str, ModelRows], list[str]]:
    """Read ``<data>/horn/rows/<model>.jsonl`` for every model.

    A repeated ``(arm, seed, rep)`` keeps its first position and last row.

    Args:
        scoring: Verdict mode to extract (``"default"`` overlays
            ``scoring_default``).

    Returns:
        Mapping ``model -> ModelRows`` in ``MODELS`` order, and the load notes.

    Raises:
        ValueError: If a model file contains more than one chain length, or a
            rung name without one.
    """
    models: dict[str, ModelRows] = {}
    anomalies: list[str] = []
    corrupt: collections.Counter = collections.Counter()
    for model in MODELS:
        path = data / "horn" / "rows" / f"{model}.jsonl"
        if not path.exists():
            anomalies.append(f"{model}: {path} not found; model left out")
            continue
        levels: set[int] = set()
        n_missing = 0
        by_arm: dict[str, dict[tuple[int, int], dict]] = {a: {} for a in ARMS}
        text = path.read_text(encoding="utf-8")
        # Not ``splitlines``: a row's text may hold U+0085, U+2028 or U+2029.
        # Not ``stats.row_lines``: a blank line in a released file is an error.
        for line in text.removesuffix("\n").split("\n") if text else ():
            r = json.loads(line)
            if scoring == "default":
                r = {**r, **r["scoring_default"]}
            r.pop("scoring_default", None)
            if CORRUPT_TOKEN in (r.get("content") or ""):
                corrupt[(model, r["arm"])] += 1
            for heavy in ("content", "reasoning", "answer"):
                r.pop(heavy, None)
            levels.add(rung_m(r["rung"]))
            n_missing += r["verdict"] == "missing"
            by_arm.setdefault(r["arm"], {})[(int(r["seed"]), int(r["rep"]))] = r
        if len(levels) != 1:
            raise ValueError(
                f"{path}: expected one chain length, found {sorted(levels)}"
            )
        arms = {a: list(v.values()) for a, v in by_arm.items()}
        models[model] = ModelRows(levels.pop(), bool(n_missing), arms)
        if n_missing:
            anomalies.append(
                f"{model}: {n_missing} missing cells counted as failures "
                "(flag d)"
            )
    n_cells = sum(len(v) for mr in models.values() for v in mr.arms.values())
    anomalies.append(
        f"read {len(models)} models, {n_cells} cells, scoring {scoring}"
    )
    for model in sorted({mdl for mdl, _ in corrupt}):
        per_arm = {arm: corrupt[(model, arm)] for arm in ARMS}
        anomalies.append(
            f"{model}: {sum(per_arm.values())} rows contain the stray token "
            f"{CORRUPT_TOKEN!r} (provider output corruption; still scored) "
            f"{per_arm}"
        )
    return models, anomalies


def cells(
    model: str, arms: dict[str, list[dict]]
) -> dict[str, dict[int, list[bool]]]:
    """Reshape rows to ``arm -> seed -> [pass per replicate]``.

    The shape is for ``stats.contrast``.
    """
    out: dict[str, dict[int, list[bool]]] = {
        a: collections.defaultdict(list) for a in ARMS
    }
    for arm in ARMS:
        for r in arms[arm]:
            v = r.get("verdict")
            if v != "success" and v not in FAIL:
                raise ValueError(f"{model}: unknown verdict {v!r}")
            out[arm][int(r["seed"])].append(v == "success")
    return out


# ------------------------------------------------------------------- statistics


def mean_ci(
    x: np.ndarray, rng: np.random.Generator
) -> tuple[float, float, float] | tuple[None, None, None]:
    """Return the mean of ``x`` and its 95% percentile-bootstrap CI.

    Return three ``None`` when ``x`` is empty.
    """
    if x.size == 0:
        return None, None, None
    if (
        x.size == 1
    ):  # percentiles interpolate, so one infinite value would give nan
        return (float(x[0]),) * 3
    draws = x[rng.integers(0, x.size, size=(N_BOOT, x.size))].mean(axis=1)
    return (
        float(x.mean()),
        float(np.percentile(draws, 2.5)),
        float(np.percentile(draws, 97.5)),
    )


def arm_stats(
    per_seed: dict[int, list[bool]], rng: np.random.Generator
) -> dict:
    """Return mean per-seed pass@1, 95% bootstrap CI, sd over seeds, cell count.

    Raises:
        ValueError: If there is only one seed, which has no spread.
    """
    means = np.array([sum(v) / len(v) for v in per_seed.values()], dtype=float)
    if means.size == 0:
        return {
            "mean": None,
            "lo": None,
            "hi": None,
            "sd": None,
            "n": 0,
            "n_seeds": 0,
        }
    if means.size == 1:
        raise ValueError(f"one seed only {list(per_seed)}; a spread needs two")
    mean, lo, hi = mean_ci(means, rng)
    return {
        "mean": mean,
        "lo": lo,
        "hi": hi,
        "sd": float(means.std(ddof=1)),
        "n": sum(len(v) for v in per_seed.values()),
        "n_seeds": int(means.size),
    }


def holm(pvals: dict[str, float]) -> set[str]:
    """Return keys that survive Holm step-down at ``ALPHA``; NaN is no test."""
    items = sorted((p, k) for k, p in pvals.items() if p == p)
    for i, (p, _) in enumerate(items):
        if p > ALPHA / (len(items) - i):
            return {k for _, k in items[:i]}
    return {k for _, k in items}


def summarise(models: dict[str, ModelRows]) -> dict[str, dict]:
    """Return per-model chain length, arm statistics, deltas, and flags.

    The deltas are paired.
    """
    rng_np = np.random.default_rng(0)
    rng_py = random.Random(0)
    fields = ("mean", "lo", "hi", "p", "n_seeds")
    out: dict[str, dict] = {}
    for model, mr in models.items():
        c = cells(model, mr.arms)
        arms = {a: arm_stats(c[a], rng_np) for a in ARMS}
        deltas = {
            f"{a}-{b}": dict(
                zip(fields, contrast(c[a], c[b], rng_py), strict=True)
            )
            for a, b in DELTAS
        }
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
        for mo in holm({mo: s["deltas"][name]["p"] for mo, s in out.items()}):
            out[mo]["deltas"][name]["holm"] = True
    return out


# ------------------------------------------------------------------ diagnostics

VERDICTS = (
    "success",
    "length",
    "invalid_step",
    "incomplete",
    "given_up",
    "no_answer",
    "missing",
)


def diagnostics(models: dict[str, ModelRows]) -> dict[str, dict[str, dict]]:
    """Return verdict counts, cap hits, and mean token counts.

    Each is given per model and per arm.
    """

    def stats(rows: list[dict]) -> dict:
        counts = collections.Counter(r.get("verdict") for r in rows)
        out_toks = [
            r["completion_tokens"]
            for r in rows
            if isinstance(r.get("completion_tokens"), (int, float))
        ]
        in_toks = [
            r["prompt_tokens"]
            for r in rows
            if r.get("prompt_tokens") is not None
        ]
        return {
            "n": len(rows),
            **{v: counts[v] for v in VERDICTS},
            "finish_length": sum(
                r.get("finish_reason") == "length" for r in rows
            ),
            "mean_completion_tokens": (
                float(np.mean(out_toks)) if out_toks else None
            ),
            "mean_prompt_tokens": float(np.mean(in_toks)) if rows else None,
        }

    return {
        model: {arm: stats(mr.arms[arm]) for arm in ARMS}
        for model, mr in models.items()
    }


def diagnostics_markdown(diag: dict[str, dict[str, dict]]) -> str:
    counts = ["n", *(v for v in VERDICTS if v != "given_up")]
    means = {
        "mean_completion_tokens": "mean out tok",
        "mean_prompt_tokens": "mean in tok",
    }
    heads = ["Model", "arm", *counts, *means.values()]
    rows = []
    for model, per_arm in diag.items():
        for arm in ARMS:
            d = per_arm[arm]
            if d["n"] == 0:
                continue
            toks = ["—" if d[k] is None else f"{d[k]:,.0f}" for k in means]
            rows.append([model, arm, *(str(d[k]) for k in counts), *toks])
    note = (
        "\n`length` = verdict length (output cap hit before an answer). "
        "Cells whose finish_reason is length but that still parsed an answer "
        "keep their checker verdict. `missing` = cell never written by a run "
        "that stopped just short of 1200, counted as a failure. Token means "
        "are over the arm's cells.\n"
    )
    return tables.md_table(heads, rows) + note


# ----------------------------------------------------------------------- tables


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


def paper_table(summary: dict[str, dict]) -> str:
    """Return ``horn_table.tex``: ``PAPER_ARMS`` and ``PAPER_DELTAS``.

    The arms are with sd and the deltas are plain point values.
    """
    arms = {a: ARM_NAME[a] for a in PAPER_ARMS}
    deltas = {d: DELTA_NAME[d] for d in PAPER_DELTAS}
    return tables.pass_rate_table(
        summary, FAMILIES, PAPER_NAME, arms, deltas, "sd", plain=True
    )


def full_table(summary: dict[str, dict]) -> str:
    """Return ``horn_table_full.tex``: family groups, every arm and delta.

    The table also has significance marks and CIs.
    """
    return tables.pass_rate_table(
        summary,
        FAMILIES,
        DISPLAY,
        {a: a for a in ARMS},
        {(a, b): f"{a}$-${b}" for a, b in DELTAS},
        "ci",
        flags={model: flags(s) for model, s in summary.items()},
    )


def markdown_table(summary: dict[str, dict]) -> str:
    heads = (
        ["Family", "Model", "m", "n"]
        + [f"{a} (n)" for a in ARMS]
        + [f"{a} − {b}" for a, b in DELTAS]
    )
    rows = []
    for family, models in FAMILIES:
        for model in models:
            s = summary.get(model)
            if s is None:
                rows.append(
                    [family, DISPLAY[model], "", "0"]
                    + ["—"] * (len(ARMS) + len(DELTAS))
                )
                continue
            name = DISPLAY[model] + (f" ^{flags(s)}" if flags(s) else "")
            row = [family, name, str(s["m"]), str(s["n"])]
            best, worst = tables.best_worst(s["arms"])
            for arm in ARMS:
                st = s["arms"][arm]
                if st["mean"] is None:
                    row.append("—")
                    continue
                cell = (
                    f"{st["mean"]:.3f} ± "
                    f"{tables.half_width(st, "ci"):.3f} ({st["n"]})"
                )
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
                mark = tables.stars(d["p"]) + ("†" if d.get("holm") else "")
                row.append(
                    f"{d["mean"]:+.1f}{mark} [{d["lo"]:+.1f}, {d["hi"]:+.1f}]"
                )
            rows.append(row)
    note = (
        "\nPass rate = mean over theory seeds of per-seed pass@1 "
        "(3 replicates); ± = 95% CI half-width over seeds. Bold = best arm, "
        "italic = worst arm in the row. Deltas in points, seed-paired, with "
        "95% bootstrap CI; * p<0.05, ** p<0.01, *** p<0.001 (sign-flip), "
        "† survives Holm across models in that column. Flags: a = incomplete "
        f"(n < {N_FULL} cells), b = m set by hand, c = below floor "
        "(lem < 60% at m=1 on calibration seeds), d = a few missing cells "
        "counted as failures.\n"
    )
    return tables.md_table(heads, rows) + note


# ---------------------------------------------------------------------- figures


def _panels(
    summary: dict[str, dict], kind: str, labels: dict[str, str]
) -> dict[str, tuple[list[str], dict[str, list[Point]]]]:
    """Return one ``ladder_figure`` panel per family, with a line per label.

    ``kind`` is ``arms`` or ``deltas``; ``labels`` maps its keys to the legend.
    Models without at least ``MIN_PLOT_SEEDS`` seeds are left out.
    """
    panels = {}
    for family, models in FAMILIES:
        ticks = [
            re.sub(r"-A\d+B$", "", DISPLAY[mo])
            + (f"\nm={summary[mo]["m"]}" if mo in summary else "\n(not run)")
            for mo in models
        ]
        stats = [summary.get(mo, {}).get(kind, {}) for mo in models]
        panels[family] = ticks, {
            label: [
                (i, d["mean"], d["lo"], d["hi"])
                for i, s in enumerate(stats)
                if (d := s.get(key)) and d["n_seeds"] >= MIN_PLOT_SEEDS
            ]
            for key, label in labels.items()
        }
    return panels


def ladder_figures(summary: dict[str, dict], out: Path) -> list[Path]:
    """Save the arm pass rates and the deltas per family ladder in ``out``."""
    return ladder_figure(
        _panels(summary, "arms", {arm: arm for arm in ARMS}),
        out,
        "horn_ladder_arms",
        bands=False,
        legend_title="arm",
        ylabel="pass@1",
        title=(
            "Horn bench: pass rate per arm along each family ladder "
            "(95% CI over seeds)"
        ),
    ) + ladder_figure(
        _panels(
            summary, "deltas", {f"{a}-{b}": f"{a} − {b}" for a, b in DELTAS}
        ),
        out,
        "horn_ladder_deltas",
        bands=True,
        legend_title="contrast",
        ylabel="Δ pass@1 (points) vs both",
        title=(
            "Horn bench: arm minus both along each family ladder "
            "(band = seed-paired 95% CI)"
        ),
    )


# ------------------------------------------------------------------------- main


def data_checks(summary: dict[str, dict], anomalies: list[str]) -> None:
    """Append notes to ``anomalies`` for readings that need a second look."""
    for model, s in summary.items():
        ns = {arm: s["arms"][arm]["n"] for arm in ARMS}
        for arm, n in ns.items():
            if 0 < n and n > CELLS_PER_ARM:
                anomalies.append(
                    f"{model}/{arm}: {n} cells, more than {CELLS_PER_ARM}"
                )
        if s["n"] < MIN_CHECK_CELLS:
            anomalies.append(
                f"{model}: n={s["n"]} < {MIN_CHECK_CELLS}, "
                "early rows only; arm checks skipped"
            )
            continue
        if max(ns.values()) - min(ns.values()) > 30:
            anomalies.append(f"{model}: unbalanced arms {ns}")
        lem, pad = s["arms"]["lem"]["mean"], s["arms"]["pad"]["mean"]
        if lem is not None and pad is not None and pad > lem + 0.02:
            anomalies.append(f"{model}: pad ({pad:.3f}) above lem ({lem:.3f})")
        if lem is not None and not 0.5 <= lem <= 0.95:
            anomalies.append(
                f"{model}: lem = {lem:.3f} at m={s["m"]}, "
                "outside the 50-95% band"
            )


def run_pipeline(
    data: Path, scoring: str
) -> tuple[
    dict[str, ModelRows], dict[str, dict], dict[str, dict[str, dict]], list[str]
]:
    """Return rows, summary, diagnostics and notes without writing any files."""
    models, anomalies = load_data(data, scoring)
    summary = summarise(models)
    data_checks(summary, anomalies)
    return models, summary, diagnostics(models), anomalies


def run(data: Path, scoring: str, out: Path) -> None:
    """Write the tables and figures to ``out`` and print the markdown tables."""
    _, summary, diag, anomalies = run_pipeline(data, scoring)
    out.mkdir(parents=True, exist_ok=True)
    diag_md = diagnostics_markdown(diag)
    texts = {
        "horn_table.md": markdown_table(summary)
        + "\n## Diagnostics per arm\n\n"
        + diag_md,
        "horn_diagnostics.md": diag_md,
        "horn_table.tex": paper_table(summary),
        "horn_table_full.tex": full_table(summary),
        "horn_summary.json": json.dumps(
            {"models": summary, "diagnostics": diag, "anomalies": anomalies},
            indent=1,
        ),
    }
    written = tables.write_texts(out, texts) + ladder_figures(summary, out)

    print(texts["horn_table.md"])
    print("Notes:")
    for line in anomalies:
        print(f"- {line}")
    print("\nWrote " + ", ".join(str(p) for p in written))
