"""Plot the mean prompt entropy per model, study and condition, with intervals.

Usage::

    python notebooks/ablations/plot_entropy.py  # plot from the stored intervals
    python notebooks/ablations/plot_entropy.py \\
        notebooks/ablations/configs/plot_entropy.yaml recompute

The second run (``recompute: true``) first copies the attention captures that
are missing locally from the bucket to ``results/attention-v2``
(``attention_replay.pull_captures``; needs AWS credentials), prints the entropy
statistics per study and arm, bootstraps the intervals with
``attention_replay.entropy_ci`` and writes
``results/attention_ci--<model>.json``. Without it the figure is drawn from
those files. The figure goes to ``figures/entropy_ci.pdf`` and
``figures/entropy_ci.png``.

Each panel is one model and one study, induction in the first row. A bar is the
mean, over responses, of the Shannon entropy (nats) of a response token's
attention on the input prompt; the error bar and the bracket in the label are
the 95% bootstrap interval that resamples seeds. Gemma 4 31B is shown over its
global-attention layers and the other models over all attention layers.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

from smolbench.io.figures import interval_grid_figure, use_agg
from smolbench.experiments.run_config import RunModel, run_from_argv

_HERE = Path(__file__).resolve().parent
RESULTS_DIR = _HERE / "results"
FIGURES_DIR = _HERE / "figures"

#: Roster key, display name and the layers its entropy is averaged over.
MODELS: tuple[tuple[str, str, str], ...] = (
    ("gemma-4-31b", "Gemma4 31B-it", "global"),
    ("nemotron-3-super-120b-a12b", "Nemotron3 Super-120B", "all"),
    ("deepseek-v3.1", "Deepseek V3.1", "all"),
)
#: Condition label and its arm in each study, in plotting order.
CONDITIONS: tuple[tuple[str, str, str], ...] = (
    ("high density", "intens", "lem"),
    ("high density\n+ irrelevant", "noise_intens", "pad"),
    ("high density\n+ related", "related_intens", "tjunk"),
    ("low density", "extens", "both"),
)
#: Study key in the interval files, row title and index of its arm in
#: ``CONDITIONS``.
STUDIES: tuple[tuple[str, str, int], ...] = (
    ("induction", "Induction", 1),
    ("horn", "Deduction", 2),
)
N_BOOT = 10_000
#: Label, key in ``attention_replay.read_entropy_table`` and format of the
#: statistics that ``recompute`` prints: over all layers unless the label says
#: otherwise. In Gemma's sliding-window layers only the first response tokens
#: reach the prompt, so read its global value.
STATISTICS: tuple[tuple[str, str, str], ...] = (
    ("n", "prompt_entropy_jobs", "d"),
    ("prompt H", "prompt_entropy_mean", ".3f"),
    ("sd", "prompt_entropy_sd", ".3f"),
    ("global", "prompt_entropy_global_mean", ".3f"),
    ("window", "prompt_entropy_window_mean", ".3f"),
    ("row H", "entropy_mean", ".3f"),
    ("pad ratio", "ratio_mean", ".4f"),
)


class PlotRun(RunModel):
    """The keys of a plot run."""

    #: Bootstrap the intervals from the capture mirror before plotting.
    recompute: bool = False


def recompute(models: tuple[tuple[str, str, str], ...] = MODELS) -> None:
    """Bootstrap intervals from the captures into one JSON file per model.

    Brings the mirror ``results/attention-v2`` up to date with the bucket and
    writes ``results/attention_ci--<model>.json``. Requires the cached model
    configuration.
    """
    # Late on purpose: plotting from the stored intervals must not load the
    # replay driver, which brings in the Bedrock and GPU-serving modules.
    import attention_replay as ar  # pylint: disable=import-outside-toplevel

    mirror = RESULTS_DIR / ar.CAPTURE_FOLDER
    keys = [key for key, _, _ in models]
    for study in ar.STUDIES:
        copied = ar.pull_captures(ar.DEFAULT_S3_URI, mirror, keys, study=study)
        print(f"{study}: {copied} capture files copied to {mirror}")
    for key, _, layers in models:
        print(f"{key} (H: entropy in nats; interval over {layers} layers)")
        table = ar.read_entropy_table(key, mirror)
        out: dict[str, dict[str, object]] = {}
        for (study, arm), stats in table.items():
            ci = ar.entropy_ci(stats, layers=layers, n_boot=N_BOOT, seed=0)
            names = ("mean", "lower", "upper", "responses", "seeds")
            out[f"{study}/{arm}"] = dict(zip(names, ci, strict=True)) | {
                "layers": layers,
                "n_boot": N_BOOT,
            }
            printed = ", ".join(
                f"{label} {stats[name]:{spec}}"
                for label, name, spec in STATISTICS
            )
            print(
                f"  {study} {arm}: {printed}, 95% interval "
                f"[{ci[1]:.3f}, {ci[2]:.3f}] over {ci[4]} seeds"
            )
        path = RESULTS_DIR / f"attention_ci--{key}.json"
        path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {path}")


def load_intervals(key: str) -> dict[str, dict[str, float]]:
    """Return the stored intervals of one model, keyed by <study>/<arm>.

    Raises:
        FileNotFoundError: If results/attention_ci--<key>.json does not exist.
    """
    path = RESULTS_DIR / f"attention_ci--{key}.json"
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing: run with recompute: true")
    return json.loads(path.read_text(encoding="utf-8"))


def plot(out_dir: Path = FIGURES_DIR) -> list[Path]:
    """Draw ``entropy_ci.pdf`` and ``entropy_ci.png``; return their paths."""
    use_agg()
    intervals = [load_intervals(key) for key, _, _ in MODELS]
    out_dir.mkdir(parents=True, exist_ok=True)
    return interval_grid_figure(
        columns=[f"{name}\n({layers} layers)" for _, name, layers in MODELS],
        rows=[
            f"{study_name}\nprompt entropy (nats)"
            for _, study_name, _ in STUDIES
        ],
        conditions=[condition[0] for condition in CONDITIONS],
        cells=[
            [
                [
                    model[f"{study}/{condition[arm_index]}"]
                    for condition in CONDITIONS
                ]
                for model in intervals
            ]
            for study, _, arm_index in STUDIES
        ],
        title=(
            "Mean prompt entropy of response tokens "
            "(label: mean [95% bootstrap interval])"
        ),
        out=out_dir,
        stem="entropy_ci",
    )


def main(argv: Optional[list[str]] = None) -> int:
    """Run the plot that ``[<config.yaml> [<run-name>]]`` describes."""
    if run_from_argv(PlotRun, argv).recompute:
        recompute()
    for path in plot():
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
