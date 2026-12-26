"""Reproduce the induction results of the ICLR 2027 submission.

    python -m smolbench.induction.repro <config.yaml> <run-name>

A run's ``command`` is ``models``, ``fetch``, ``check-data`` or ``report``;
``ReproRun`` lists the keys of each, and ``configs/iclr.yaml`` holds the runs on
the released results.

``iclr.json`` (next to this file) records the protocol: the public bucket,
seeds, arms, every model's pinned checkpoint, a SHA-256 digest of each seed's
published runs, and the published accuracies. ``fetch`` copies an ``induction/``
results prefix (the public one, or the bucket a ``run_study.py`` run wrote to)
into a local folder with the store's key layout,
``<folder>/induction/<model>/seed=<seed>/<arm>--<run stamp>.yaml``.
``check-data`` checks a folder against the recorded digests. ``report`` scores a
folder and prints it next to the published values.

A replicate's accuracy is the fraction of its marks with a truthy ``score``; a
``null`` score (an answer that could not be graded) counts as wrong. A replicate
collected more than once keeps its earliest surviving run, as
``S3ResultsStore.load_marks`` does. ``report`` also scores the ablation arms in
``ABLATION_ARMS`` when a folder holds them, without published values;
``check-data`` covers the protocol arms only. The files are read as plain YAML
because the released ones predate the ``server_config`` and ``regraded_from``
fields ``marks_from_yaml`` requires.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import Field

from smolbench.io import objects
from smolbench.io.result_files import yaml_loads
from smolbench.io.results_store import earliest_local_runs
from smolbench.experiments.run_config import RunModel, run_from_argv

PROTOCOL_PATH = Path(__file__).with_name("iclr.json")
#: Family -> models, small to large, in the paper's family order: the model
#: order of ``iclr.json``, which ``model_stats`` follows.
FAMILIES = (
    ("Gemma 4", ("gemma-4-e2b", "gemma-4-12b", "gemma-4-31b")),
    (
        "Nemotron 3",
        (
            "nemotron-3-nano-4b",
            "nemotron-3-nano-30b-a3b",
            "nemotron-3-super-120b-a12b",
        ),
    ),
    ("Qwen3.5", ("qwen3.5-27b", "qwen3.5-122b-a10b", "qwen3.5-397b-a17b")),
    ("DeepSeek", ("deepseek-v4-flash", "deepseek-v3.1")),
    ("GLM", ("glm-4.7-flash", "glm-4.7")),
    ("Ministral 3", ("ministral-3-3b", "ministral-3-8b", "ministral-3-14b")),
)
#: (a, b) -> delta "a-b", both relative to the low-density arm.
DELTAS = (("intens", "extens"), ("noise_intens", "extens"))
#: Ablation-arm deltas: no published value, so kept out of ``DELTAS``, which the
#: published-table script and the protocol record read.
ABLATION_DELTAS: tuple[tuple[str, str], ...] = (("related_intens", "extens"),)
#: Ablation arms collected after the ICLR run. They are not in ``iclr.json``, so
#: they have no published values and no digests; they are scored and reported
#: when a folder holds them. Must equal ``periodic.ABLATION_CONDITIONS`` (not
#: imported, to keep this module light; a test pins the equality).
ABLATION_ARMS: tuple[str, ...] = ("related_intens",)
#: Parallel S3 requests in ``fetch``.
FETCH_WORKERS = 32

Cells = dict[tuple[str, str], dict[int, float]]


def load_protocol() -> dict:
    """Read the recorded protocol from ``iclr.json``."""
    return json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))


def parse_seeds(spec: str) -> list[int]:
    """Return seeds listed like ``"0-29"`` or ``"0-2,7"``, in the order given.

    Args:
        spec: Comma-separated seeds and inclusive ``a-b`` ranges.
    """
    seeds: list[int] = []
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        seeds += range(int(lo), int(hi or lo) + 1)
    return seeds


def select_runs(
    data: Path, arms: tuple[str, ...]
) -> dict[tuple[str, int, str], Path]:
    """Find the run that counts for every replicate in a results folder.

    Args:
        data: Results folder holding ``induction/<model>/seed=<seed>/``.
        arms: Arms to select; others (such as ``zero``) are skipped.

    Returns:
        Mapping from ``(model, seed, arm)`` to the earliest run without a
        ``.superseded`` marker.

    Raises:
        ValueError: When a ``seed=`` directory name does not end in an integer.
    """
    root = data / load_protocol()["prefix"]
    return {
        (model_dir.name, seed, arm): path
        for model_dir in sorted(root.glob("*"))
        for (seed, arm), path in earliest_local_runs(model_dir).items()
        if arm in arms
    }


def seed_digest(runs: dict[str, Path]) -> str:
    """Compute the SHA-256 hex digest of one seed's runs.

    Hashes the arm name, filename, and bytes of each run in protocol arm order.

    Args:
        runs: Mapping from arm name to its selected run path.
    """
    h = hashlib.sha256()
    for arm in load_protocol()["arms"]:
        h.update(f"{arm}/{runs[arm].name}".encode() + b"\0")
        h.update(runs[arm].read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def check_data(data: Path) -> list[str]:
    """Compare a results folder with the recorded digests.

    Returns:
        Problems found; empty when every published replicate is identical.
    """
    proto = load_protocol()
    runs = select_runs(data, tuple(proto["arms"]))
    problems = []
    for model, digests in proto["seed_digests"].items():
        for seed, digest in digests.items():
            where = f"{model}/seed={seed}"
            found = {
                arm: runs.get((model, int(seed), arm)) for arm in proto["arms"]
            }
            missing = [arm for arm, path in found.items() if path is None]
            if missing:
                problems.append(f"{where}: missing {", ".join(missing)}")
            elif seed_digest(found) != digest:
                problems.append(
                    f"{where}: digest differs from the published runs"
                )
    return problems


def replicate_accuracy(path: Path) -> float:
    """Score one replicate as the fraction of its marks with a truthy ``score``.

    Returns:
        Accuracy in ``[0, 1]``; a ``null`` score counts as wrong.

    Raises:
        ValueError: If the file does not hold the protocol's number of marks.
    """
    marks = yaml_loads(path.read_text(encoding="utf-8"))["marks"]
    expected = load_protocol()["marks_per_replicate"]
    if len(marks) != expected:
        raise ValueError(f"{path}: {len(marks)} marks, expected {expected}")
    return sum(bool(mark["score"]) for mark in marks) / len(marks)


def load_cells(data: Path, arms: Optional[tuple[str, ...]] = None) -> Cells:
    """Score every selected replicate in a results folder.

    Args:
        arms: Arms to score. ``None`` selects the protocol arms followed by
            ``ABLATION_ARMS``; a tuple restricts the selection to those arms.

    Returns:
        Mapping from ``(model, arm)`` to ``{seed: accuracy}``.
    """
    if arms is None:
        arms = (*load_protocol()["arms"], *ABLATION_ARMS)
    cells: Cells = {}
    for (model, seed, arm), path in sorted(select_runs(data, arms).items()):
        cells.setdefault((model, arm), {})[seed] = replicate_accuracy(path)
    return cells


def cell_stats(per_seed: dict[int, float]) -> tuple[float, float]:
    """Compute the mean and sample standard deviation (ddof = 1) over seeds.

    Args:
        per_seed: Mapping from seed to replicate accuracy.

    Returns:
        ``(mean, sd)``; ``sd`` is 0.0 for a single seed.
    """
    values = list(per_seed.values())
    return statistics.mean(values), (
        statistics.stdev(values) if len(values) > 1 else 0.0
    )


def delta(mean_a: float, mean_b: float) -> float:
    """Compute ``a - b`` in points from means rounded to three decimals.

    The means are rounded as printed.

    Returns:
        ``100 * (round(mean_a, 3) - round(mean_b, 3))``.
    """
    return 100 * (round(mean_a, 3) - round(mean_b, 3))


def model_stats(
    cells: Cells, arms: Sequence[str], pairs: Sequence[tuple[str, str]]
) -> Iterator[tuple[str, dict[str, tuple[float, float]], dict[str, float]]]:
    """Yield the arm statistics and pair deltas of every model in ``cells``.

    Each item is ``(model, {arm: (mean, sd)}, {"a-b": points})``. Models come in
    protocol order, then any others by name. An arm that a model lacks is left
    out, and so is every pair with it.
    """
    found = {model for model, _ in cells}
    roster = load_protocol()["models"]
    for model in [m for m in roster if m in found] + sorted(
        found.difference(roster)
    ):
        stats = {
            arm: cell_stats(cells[model, arm])
            for arm in arms
            if (model, arm) in cells
        }
        points = {
            f"{a}-{b}": delta(stats[a][0], stats[b][0])
            for a, b in pairs
            if a in stats and b in stats
        }
        yield model, stats, points


def report(data: Path) -> str:
    """Format accuracies and deltas per model next to the published values.

    Returns:
        One formatted block per model found in ``data``.
    """
    proto = load_protocol()
    cells = load_cells(data)
    lines = []
    arms = (*proto["arms"], *ABLATION_ARMS)
    for model, stats, deltas in model_stats(
        cells, arms, DELTAS + ABLATION_DELTAS
    ):
        ref = proto["models"].get(model, {}).get("results", {})
        seeds = sorted(
            {s for (m, _), v in cells.items() if m == model for s in v}
        )
        lines.append(f"== {model}: {len(seeds)} seeds")
        lines.append(
            f"   {"":20s} {"mean":>6s} {"sd":>6s}"
            + (f" {"published":>16s}" if ref else "")
        )
        for arm, (mean, sd) in stats.items():
            row = f"   {arm:20s} {mean:6.3f} {sd:6.3f}"
            if arm in ref:
                row += f" {ref[arm]["mean"]:9.3f} {ref[arm]["sd"]:6.3f}"
            lines.append(row)
        for name, points in deltas.items():
            row = f"   {name:20s} {points:+6.1f}"
            lines.append(
                row + (f" {"":6s} {ref[name]:+9.1f}" if name in ref else "")
            )
    return "\n".join(lines)


def s3_client(bucket: str, region: Optional[str]) -> Any:
    """Create a boto3 S3 client for a bucket.

    The client is anonymous for the public bucket and signed otherwise.

    Args:
        region: Bucket region, or ``None`` to use boto3's resolution chain.
    """
    public = bucket == load_protocol()["bucket"]
    return objects.bulk_client(region, FETCH_WORKERS, anonymous=public)


def fetch(out: Path, bucket: str, prefix: str, client: Any) -> tuple[int, int]:
    """Copy every object under ``<prefix>/induction/`` into ``out``.

    The copy keeps the key layout.

    Files already present with the object's size are skipped, so an interrupted
    fetch resumes.

    Args:
        out: Local results folder.
        prefix: Key root above ``induction/``, without edge slashes; empty for
            the public bucket and for a ``SMOLBENCH_RESULTS_S3`` that names a
            bucket root.
        client: A boto3 S3 client for ``bucket``.

    Returns:
        ``(downloaded, skipped)`` object counts.
    """
    study = load_protocol()["prefix"]
    root = "/".join(p for p in (prefix, study) if p) + "/"
    keep = len(root) - len(study) - 1
    return objects.mirror_objects(
        client, bucket, root, lambda key: out / key[keep:], FETCH_WORKERS
    )


class ModelsRun(RunModel):
    """List the models of the ICLR run."""

    command: Literal["models"]


class FetchRun(RunModel):
    """Download a results prefix into the local folder ``out``."""

    command: Literal["fetch"]
    out: str
    #: ``None`` is the public release bucket.
    bucket: Optional[str] = None
    #: Key root above ``induction/``; empty for the bucket root.
    prefix: str = ""
    region: Optional[str] = None


class DataRun(RunModel):
    """Check a results folder against the published runs, or score it.

    The folder is scored next to the published runs.
    """

    command: Literal["check-data", "report"]
    data: str


#: The schema of one run; ``command`` selects the model.
ReproRun = Annotated[
    Union[ModelsRun, FetchRun, DataRun], Field(discriminator="command")
]


def cmd_models(_: ModelsRun) -> int:
    """List the models, their checkpoints, and published accuracies."""
    proto = load_protocol()
    print(
        f"{"model":28s} {"intens":>7s} {"noise":>7s} {"extens":>7s}  checkpoint"
    )
    for key, e in proto["models"].items():
        r = e["results"]
        means = " ".join(f"{r[arm]["mean"]:7.3f}" for arm in proto["arms"])
        print(f"{key:28s} {means}  {e["hf_model_id"]}@{e["revision"][:12]}")
    return 0


def cmd_fetch(a: FetchRun) -> int:
    """Download a results prefix into a local folder."""
    proto = load_protocol()
    bucket = proto["bucket"] if a.bucket is None else a.bucket
    region = a.region or (
        proto["region"] if bucket == proto["bucket"] else None
    )
    got, skipped = fetch(
        Path(a.out), bucket, a.prefix.strip("/"), s3_client(bucket, region)
    )
    print(
        f"fetched {got} files from s3://{bucket} to {a.out} "
        f"({skipped} already present)"
    )
    return 0


def cmd_check_data(a: DataRun) -> int:
    """Check a results folder against the recorded digests.

    Returns:
        Exit status: 0 if all replicates match, 1 if any differ or are missing.
    """
    problems = check_data(Path(a.data))
    for p in problems[:20]:
        print(f"  {p}")
    print(
        f"FAIL: {len(problems)} problems"
        if problems
        else f"OK: {a.data} matches the published runs"
    )
    return 1 if problems else 0


def cmd_report(a: DataRun) -> int:
    """Score a results folder next to the published values."""
    print(report(Path(a.data)))
    return 0


COMMANDS = {
    "models": cmd_models,
    "fetch": cmd_fetch,
    "check-data": cmd_check_data,
    "report": cmd_report,
}


def main(argv: Optional[list[str]] = None) -> int:
    """Run the command-line entry point.

    Args:
        argv: ``<config.yaml> <run-name>``; ``None`` reads ``sys.argv``.

    Returns:
        Exit status.
    """
    run = run_from_argv(ReproRun, argv)
    return COMMANDS[run.command](run)


if __name__ == "__main__":
    sys.exit(main())
