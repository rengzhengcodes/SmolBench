"""Plot the mean prompt entropy per model, study and condition.

The means are plotted with 95% intervals.

Usage::

    python notebooks/ablations/plot_entropy.py  # plot from the stored intervals
    python notebooks/ablations/plot_entropy.py \\
        notebooks/ablations/configs/plot_entropy.yaml recompute

The second run (``recompute: true``) first reads the local mirror of the
attention captures (``results/attention-v2``, see
``attention_replay.pull_captures``), bootstraps the intervals with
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


class PlotRun(RunModel):
    """The keys of a plot run."""

    #: Bootstrap the intervals from the capture mirror before plotting.
    recompute: bool = False


def recompute(models: tuple[tuple[str, str, str], ...] = MODELS) -> None:
    """Bootstrap intervals from the capture mirror and write them as JSON.

    Writes one JSON file per model. Reads results/attention-v2 via
    attention_replay.read_entropy_table and writes
    results/attention_ci--<model>.json. Requires the cached model configuration.
    """
    # Late on purpose: plotting from the stored intervals must not load the
    # replay driver, which brings in the Bedrock and GPU-serving modules.
    import attention_replay as ar  # pylint: disable=import-outside-toplevel

    for key, _, layers in models:
        table = ar.read_entropy_table(key, RESULTS_DIR / ar.CAPTURE_FOLDER)
        out: dict[str, dict[str, object]] = {}
        for (study, arm), stats in table.items():
            mean, lower, upper, n, n_seeds = ar.entropy_ci(
                stats, layers=layers, n_boot=N_BOOT, seed=0
            )
            out[f"{study}/{arm}"] = {
                "mean": mean,
                "lower": lower,
                "upper": upper,
                "responses": n,
                "seeds": n_seeds,
                "layers": layers,
                "n_boot": N_BOOT,
            }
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
    """Draw entropy_ci.pdf and entropy_ci.png under out_dir.

    Return their paths.
    """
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
    """Run the plot that the arguments describe and return the exit status.

    The arguments are ``[<config.yaml> [<run-name>]]``.
    """
    if run_from_argv(PlotRun, argv).recompute:
        recompute()
    for path in plot():
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
