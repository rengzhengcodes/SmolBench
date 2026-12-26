"""Publish an analysis-ready induction snapshot to S3.

Copy into ``<dest>/induction/<model>/...``, sources unmodified; matching-size
objects resume safely. Server-side copying keeps ~4.5 GB across ~55k objects
off this host. Include superseded, stale, and broken files as the repair audit trail.
Write ``<dest>/MANIFEST.json`` with computed counts only, no prose.
    scripts/results/snapshot_analysis_data.py [<config.yaml> [<run-name>]] [--dry-run]

``SnapshotRun`` lists the keys of a run file. ``--dry-run`` lists the objects and writes nothing.
"""

import collections
import concurrent.futures
import json
import logging
import pathlib
from collections.abc import Sequence
from typing import Any, Optional

from pydantic import PositiveInt

from smolbench.io import objects
from smolbench.io.results_store import resolve_results_location
from smolbench.experiments.run_config import RunModel, run_from_argv

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Prefixes that are not study data: smoke-test canaries and verifier scratch.
SKIP_SUBSTRINGS = ("canary", "/_verify/", "live_smoke")
#: Provenance documents copied alongside the induction data.
PROVENANCE_DOCS = ("notebooks/README.md",)


class SnapshotRun(RunModel):
    """The keys of a snapshot."""

    #: Destination prefix inside the study bucket.
    dest: str = "analysis/2026-08-16"
    #: Concurrent copies; the work is pure network wait.
    workers: PositiveInt = 32


def _s3() -> Any:
    return objects.fresh_client()


def iter_source_keys(client: Any, *, bucket: str) -> list[tuple[str, int]]:
    """Return ``(key, size)`` of every ``induction/<model>/...`` object.

    Excludes ``SKIP_SUBSTRINGS`` and stray objects directly under
    ``induction/``. Keeps ``bucket`` parameterized for redirects.
    """
    paginator = client.get_paginator("list_objects_v2")
    return [
        (obj["Key"], obj["Size"])
        for page in paginator.paginate(Bucket=bucket, Prefix="induction/")
        for obj in page.get("Contents", [])
        if obj["Key"].count("/") > 1
        and not any(s in obj["Key"] for s in SKIP_SUBSTRINGS)
    ]


def copy_one(
    client: Any, bucket: str, src_key: str, dest_key: str, size: int
) -> str:
    """Copy one object server-side within ``bucket`` and verify its size.

    Skips an existing destination only when its size matches ``size``.

    Returns:
        ``"skipped"`` or ``"copied"``.

    Raises:
        RuntimeError: If the copied size differs from ``size``.
        ClientError, BotoCoreError: If the look at the destination fails for
            another reason than its absence.
    """
    try:
        head = client.head_object(Bucket=bucket, Key=dest_key)
        if head["ContentLength"] == size:
            return "skipped"
    except objects.aws_errors() as err:
        # A HEAD answer has no body, so an absent object is a bare status code.
        # A transport or credential error has no response at all.
        code = getattr(err, "response", {}).get("Error", {}).get("Code")
        if code != "404":
            raise
    client.copy_object(
        Bucket=bucket,
        Key=dest_key,
        CopySource={"Bucket": bucket, "Key": src_key},
        # REPLACE, not the default COPY: the default reads the source's tags,
        # needing s3:GetObjectTagging, which the scoped operator key lacks.
        TaggingDirective="REPLACE",
    )
    got = client.head_object(Bucket=bucket, Key=dest_key)["ContentLength"]
    if got != size:
        raise RuntimeError(f"size mismatch copying {src_key}: {got} != {size}")
    return "copied"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Copy the analysis snapshot and write its computed manifest."""
    run, given = run_from_argv(SnapshotRun, argv, switches=("--dry-run",))
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    # Source and destination are the same bucket (a within-bucket server-side
    # copy), resolved here so a redirected SMOLBENCH_RESULTS_S3 isn't missed.
    bucket, _base_prefix = resolve_results_location()

    client = _s3()
    rows = iter_source_keys(client, bucket=bucket)
    per_model: dict[str, dict[str, int]] = collections.defaultdict(
        lambda: {"objects": 0, "bytes": 0}
    )
    for key, size in rows:
        agg = per_model["/".join(key.split("/")[:2])]  # "induction/<model>"
        agg["objects"] += 1
        agg["bytes"] += size

    total_bytes = sum(size for _key, size in rows)
    logging.info(
        "%s object(s), %.2f GB across %s model(s), 1 leg -> s3://%s/%s/",
        len(rows),
        total_bytes / 1e9,
        len(per_model),
        bucket,
        run.dest,
    )
    for name, agg in sorted(per_model.items()):
        leg, model = name.split("/")
        logging.info(
            "  %s %s %s obj  %s MB",
            f"{leg:<10}",
            f"{model:<30}",
            f"{agg["objects"]:>6}",
            f"{agg["bytes"]/1e6:>9.1f}",
        )

    if "--dry-run" in given:
        logging.info("--dry-run: nothing written.")
        return 0

    # Two S3 round trips per copy (copy, then verify) is pure network wait, so
    # threads are the right tool.
    counts = collections.Counter()

    def _one(item: tuple[str, int]) -> str:
        key, size = item
        return copy_one(client, bucket, key, f"{run.dest}/{key}", size)

    with concurrent.futures.ThreadPoolExecutor(max_workers=run.workers) as pool:
        for done, result in enumerate(pool.map(_one, rows), 1):
            counts[result] += 1
            if done % 5000 == 0:
                logging.info("  %s/%s ... (%s)", done, len(rows), dict(counts))

    provenance_keys: list[str] = []
    for doc in PROVENANCE_DOCS:
        path = REPO_ROOT / doc
        dest_key = f"{run.dest}/provenance/{path.name}"
        client.put_object(
            Bucket=bucket,
            Key=dest_key,
            Body=path.read_bytes(),
        )
        counts["provenance"] += 1
        provenance_keys.append(dest_key)

    manifest = {
        "snapshot_prefix": run.dest,
        "source_bucket": bucket,
        "total_objects": len(rows),
        "total_bytes": total_bytes,
        "copied": counts["copied"],
        "skipped_already_present": counts["skipped"],
        "provenance_docs": counts["provenance"],
        "per_model": dict(sorted(per_model.items())),
        "provenance_keys": provenance_keys,
    }
    client.put_object(
        Bucket=bucket,
        Key=f"{run.dest}/MANIFEST.json",
        Body=json.dumps(manifest, indent=2).encode(),
    )
    logging.info(
        "done: %s; MANIFEST.json written to %s/", dict(counts), run.dest
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
