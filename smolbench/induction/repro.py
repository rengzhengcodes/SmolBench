"""Reproduce the induction results of the ICLR 2027 submission.

    python -m smolbench.induction.repro models
    python -m smolbench.induction.repro fetch --out <results folder>
    python -m smolbench.induction.repro check-data <results folder>
    python -m smolbench.induction.repro report <results folder>

``iclr.json`` (next to this file) records the protocol: the public bucket, seeds, arms,
every model's pinned checkpoint, a SHA-256 digest of each seed's published runs, and the
published accuracies. ``fetch`` copies an ``induction/`` results prefix (the public one,
or the bucket a ``run_study.py`` run wrote to) into a local folder with the store's key
layout, ``<folder>/induction/<model>/seed=<seed>/<arm>--<run stamp>.yaml``.
``check-data`` checks a folder against the recorded digests. ``report`` scores a folder
and prints it next to the published values.

A replicate's accuracy is the fraction of its marks with a truthy ``score``; a ``null``
score (an answer that could not be graded) counts as wrong. A replicate collected more
than once keeps its earliest surviving run, as ``S3ResultsStore.load_marks`` does.
``report`` also scores the review-round arms in ``REVIEW_ARMS`` when a folder holds them,
without published values; ``check-data`` covers the protocol arms only. The
files are read as plain YAML because the released ones predate the ``server_config`` and
``regraded_from`` fields ``Marks.loads`` requires.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Optional

PROTOCOL_PATH = Path(__file__).with_name("iclr.json")
#: The results-store key layout's ``.superseded`` marker suffix (``results_store``).
SUPERSEDED_SUFFIX = ".superseded"
#: (a, b) -> delta "a-b", both relative to the low-density arm.
DELTAS = (("intens", "extens"), ("noise_intens", "extens"))
#: Review-arm deltas: no published value, so kept out of ``DELTAS``, which the
#: published-table script and the protocol record read.
REVIEW_DELTAS: tuple[tuple[str, str], ...] = (("related_intens", "extens"),)
#: Review-round arms collected after the ICLR run. They are not in ``iclr.json``, so
#: they have no published values and no digests; they are scored and reported when a
#: folder holds them. Must equal ``periodic.REVIEW_CONDITIONS`` (not imported, to keep
#: this module light; a test pins the equality).
REVIEW_ARMS: tuple[str, ...] = ("related_intens",)
#: Parallel S3 requests in ``fetch``.
FETCH_WORKERS = 32

Cells = dict[tuple[str, str], dict[int, float]]


def load_protocol() -> dict:
    """Read the recorded protocol from ``iclr.json``."""
    return json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))


def parse_seeds(spec: str) -> list[int]:
    """Expand a seed list such as ``"0-29"`` or ``"0-2,7"``.

    Args:
        spec: Comma-separated seeds and inclusive ``a-b`` ranges.

    Returns:
        The seeds in the order given.
    """
    seeds: list[int] = []
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        seeds += range(int(lo), int(hi or lo) + 1)
    return seeds


def select_runs(data: Path, arms: tuple[str, ...]) -> dict[tuple[str, int, str], Path]:
    """Find the run that counts for every replicate in a results folder.

    Args:
        data: Results folder holding ``induction/<model>/seed=<seed>/``.
        arms: Arms to select; others (such as ``zero``) are skipped.

    Returns:
        Mapping from ``(model, seed, arm)`` to the earliest run without a ``.superseded``
        marker.
    """
    root = data / load_protocol()["prefix"]
    runs: dict[tuple[str, int, str], list[str]] = {}
    for seed_dir in sorted(root.glob("*/seed=*")):
        names = {p.name for p in seed_dir.iterdir()}
        for name in names:
            arm, sep, stamp = name.removesuffix(".yaml").partition("--")
            if not name.endswith(".yaml") or not sep or arm not in arms:
                continue
            if name.removesuffix(".yaml") + SUPERSEDED_SUFFIX in names:
                continue
            seed = int(seed_dir.name.removeprefix("seed="))
            runs.setdefault((seed_dir.parent.name, seed, arm), []).append(stamp)
    return {
        (model, seed, arm): root / model / f"seed={seed}" / f"{arm}--{min(stamps)}.yaml"
        for (model, seed, arm), stamps in runs.items()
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
            found = {arm: runs.get((model, int(seed), arm)) for arm in proto["arms"]}
            missing = [arm for arm, path in found.items() if path is None]
            if missing:
                problems.append(f"{where}: missing {', '.join(missing)}")
            elif seed_digest(found) != digest:
                problems.append(f"{where}: digest differs from the published runs")
    return problems


def replicate_accuracy(path: Path) -> float:
    """Score one replicate as the fraction of its marks with a truthy ``score``.

    Returns:
        Accuracy in ``[0, 1]``; a ``null`` score counts as wrong.

    Raises:
        ValueError: If the file does not hold the protocol's number of marks.
    """
    import yaml  # pylint: disable=import-outside-toplevel

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    marks = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)["marks"]
    expected = load_protocol()["marks_per_replicate"]
    if len(marks) != expected:
        raise ValueError(f"{path}: {len(marks)} marks, expected {expected}")
    return sum(bool(mark["score"]) for mark in marks) / len(marks)


def load_cells(data: Path, arms: Optional[tuple[str, ...]] = None) -> Cells:
    """Score every selected replicate in a results folder.

    Args:
        arms: Arms to score. ``None`` selects the protocol arms followed by
            ``REVIEW_ARMS``; a tuple restricts the selection to those arms.

    Returns:
        Mapping from ``(model, arm)`` to ``{seed: accuracy}``.
    """
    if arms is None:
        arms = (*load_protocol()["arms"], *REVIEW_ARMS)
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
    return statistics.mean(values), statistics.stdev(values) if len(values) > 1 else 0.0


def delta(mean_a: float, mean_b: float) -> float:
    """Compute ``a - b`` in points from means rounded to three decimals as printed.

    Returns:
        ``100 * (round(mean_a, 3) - round(mean_b, 3))``.
    """
    return 100 * (round(mean_a, 3) - round(mean_b, 3))


def report(data: Path) -> str:
    """Format accuracies and deltas per model next to the published values.

    Returns:
        One formatted block per model found in ``data``.
    """
    proto = load_protocol()
    cells = load_cells(data)
    lines = []
    order = list(proto["models"])
    for model in sorted(
        {m for m, _ in cells},
        key=lambda m: (order.index(m) if m in order else len(order), m),
    ):
        ref = proto["models"].get(model, {}).get("results", {})
        stats = {
            arm: cell_stats(cells[model, arm])
            for arm in (*proto["arms"], *REVIEW_ARMS)
            if (model, arm) in cells
        }
        seeds = sorted({s for (m, _), v in cells.items() if m == model for s in v})
        lines.append(f"== {model}: {len(seeds)} seeds")
        lines.append(
            f"   {'':20s} {'mean':>6s} {'sd':>6s}"
            + (f" {'published':>16s}" if ref else "")
        )
        for arm, (mean, sd) in stats.items():
            row = f"   {arm:20s} {mean:6.3f} {sd:6.3f}"
            if arm in ref:
                row += f" {ref[arm]['mean']:9.3f} {ref[arm]['sd']:6.3f}"
            lines.append(row)
        for a, b in DELTAS + REVIEW_DELTAS:
            if a in stats and b in stats:
                name = f"{a}-{b}"
                row = f"   {name:20s} {delta(stats[a][0], stats[b][0]):+6.1f}"
                lines.append(
                    row + (f" {'':6s} {ref[name]:+9.1f}" if name in ref else "")
                )
    return "\n".join(lines)


def s3_client(bucket: str, region: Optional[str]) -> Any:
    """Create a boto3 S3 client, anonymous for the public bucket and signed otherwise.

    Args:
        region: Bucket region, or ``None`` to use boto3's resolution chain.
    """
    import boto3  # pylint: disable=import-outside-toplevel
    from botocore import UNSIGNED  # pylint: disable=import-outside-toplevel
    from botocore.config import Config  # pylint: disable=import-outside-toplevel

    public = bucket == load_protocol()["bucket"]
    config = Config(
        signature_version=UNSIGNED if public else None,
        max_pool_connections=FETCH_WORKERS,
    )
    return boto3.client("s3", region_name=region, config=config)


def fetch(out: Path, bucket: str, prefix: str, client: Any) -> tuple[int, int]:
    """Copy every object under ``<prefix>/induction/`` into ``out``, keeping the key layout.

    Files already present with the object's size are skipped, so an interrupted fetch
    resumes.

    Args:
        out: Local results folder.
        prefix: Key root above ``induction/``, without edge slashes; empty for the public
            bucket and for a ``SMOLBENCH_RESULTS_S3`` that names a bucket root.
        client: A boto3 S3 client for ``bucket``.

    Returns:
        ``(downloaded, skipped)`` object counts.
    """
    study = load_protocol()["prefix"]
    root = "/".join(p for p in (prefix, study) if p) + "/"
    keep = len(root) - len(study) - 1
    todo, skipped = [], 0
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=root
    ):
        for obj in page.get("Contents", []):
            dest = out / obj["Key"][keep:]
            if dest.exists() and dest.stat().st_size == obj["Size"]:
                skipped += 1
            else:
                todo.append((obj["Key"], dest))

    def get(job: tuple[str, Path]) -> None:
        key, dest = job
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(client.get_object(Bucket=bucket, Key=key)["Body"].read())
        part.replace(dest)

    with concurrent.futures.ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        list(pool.map(get, todo))
    return len(todo), skipped


def cmd_models(_: argparse.Namespace) -> int:
    """List the models, their checkpoints, and published accuracies."""
    proto = load_protocol()
    print(f"{'model':28s} {'intens':>7s} {'noise':>7s} {'extens':>7s}  checkpoint")
    for key, e in proto["models"].items():
        r = e["results"]
        means = " ".join(f"{r[arm]['mean']:7.3f}" for arm in proto["arms"])
        print(f"{key:28s} {means}  {e['hf_model_id']}@{e['revision'][:12]}")
    return 0


def cmd_fetch(a: argparse.Namespace) -> int:
    """Download a results prefix into a local folder."""
    proto = load_protocol()
    bucket = a.bucket or proto["bucket"]
    region = a.region or (proto["region"] if bucket == proto["bucket"] else None)
    got, skipped = fetch(
        Path(a.out), bucket, a.prefix.strip("/"), s3_client(bucket, region)
    )
    print(
        f"fetched {got} files from s3://{bucket} to {a.out} ({skipped} already present)"
    )
    return 0


def cmd_check_data(a: argparse.Namespace) -> int:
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


def cmd_report(a: argparse.Namespace) -> int:
    """Score a results folder next to the published values."""
    print(report(Path(a.data)))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    """Run the command-line entry point.

    Args:
        argv: Arguments; ``None`` reads ``sys.argv``.

    Returns:
        Exit status.
    """
    p = argparse.ArgumentParser(
        prog="induction-repro", description=(__doc__ or "").split("\n\n", maxsplit=1)[0]
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list the models of the ICLR run").set_defaults(
        func=cmd_models
    )
    pf = sub.add_parser("fetch", help="download a results prefix into a local folder")
    pf.add_argument("--out", required=True)
    pf.add_argument("--bucket", default=None, help="default: the public release bucket")
    pf.add_argument(
        "--prefix",
        default="",
        help="key root above induction/ (default: the bucket root)",
    )
    pf.add_argument("--region", default=None)
    pf.set_defaults(func=cmd_fetch)
    pd = sub.add_parser(
        "check-data", help="check a results folder against the published runs"
    )
    pd.add_argument("data")
    pd.set_defaults(func=cmd_check_data)
    prep = sub.add_parser(
        "report", help="score a results folder next to the published values"
    )
    prep.add_argument("data")
    prep.set_defaults(func=cmd_report)
    a = p.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
