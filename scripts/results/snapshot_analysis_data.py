"""Publish an analysis-ready induction snapshot to S3.

Copy into ``<dest>/<leg>/<model>/...`` without modifying sources; matching-size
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
from typing import Any, Dict, List, Optional, Sequence, Tuple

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


def iter_source_keys(client: Any, *, bucket: str) -> List[Tuple[str, str, str, int]]:
    """Return ``(leg, model, source_key, size)`` per induction object.

    Excludes ``SKIP_SUBSTRINGS`` and stray objects directly under
    ``induction/``. Keeps ``bucket`` parameterized for redirects.
    """
    out: List[Tuple[str, str, str, int]] = []
    paginator = client.get_paginator("list_objects_v2")
    prefix = "induction/"
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if any(s in key for s in SKIP_SUBSTRINGS):
                continue
            rest = key[len(prefix) :]
            model = rest.split("/", 1)[0]
            if "/" not in rest:
                continue  # skip a stray object directly under the prefix
            out.append(("induction", model, key, obj["Size"]))
    return out


def copy_one(client: Any, bucket: str, src_key: str, dest_key: str, size: int) -> str:
    """Copy one object server-side within ``bucket`` and verify its size.

    Skips an existing destination only when its size matches ``size``.

    Returns:
        ``"skipped"`` or ``"copied"``.

    Raises:
        RuntimeError: If the copied size differs from ``size``.
    """
    try:
        head = client.head_object(Bucket=bucket, Key=dest_key)
        if head["ContentLength"] == size:
            return "skipped"
    except Exception:  # noqa: BLE001 -- an absent destination is the normal case
        pass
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
    per_model: Dict[Tuple[str, str], Dict[str, int]] = collections.defaultdict(
        lambda: {"objects": 0, "bytes": 0}
    )
    for leg, model, _key, size in rows:
        per_model[(leg, model)]["objects"] += 1
        per_model[(leg, model)]["bytes"] += size

    total_objects = len(rows)
    total_bytes = sum(r[3] for r in rows)
    logging.info(
        f"{total_objects} object(s), {total_bytes/1e9:.2f} GB across "
        f"{len({m for _l, m in per_model})} model(s), 1 leg -> s3://{bucket}/{run.dest}/"
    )
    for (leg, model), agg in sorted(per_model.items()):
        logging.info(
            f"  {leg:<10} {model:<30} {agg['objects']:>6} obj  {agg['bytes']/1e6:>9.1f} MB"
        )

    if "--dry-run" in given:
        logging.info("--dry-run: nothing written.")
        return 0

    # Two S3 round trips per copy (copy, then verify) is pure network wait, so
    # threads are the right tool.
    counts = collections.Counter()
    done = 0

    def _one(item: Tuple[str, str, str, int]) -> str:
        leg, model, key, size = item
        prefix = "induction/"
        tail = key[len(prefix) :].split("/", 1)[1]
        return copy_one(client, bucket, key, f"{run.dest}/{leg}/{model}/{tail}", size)

    with concurrent.futures.ThreadPoolExecutor(max_workers=run.workers) as pool:
        for result in pool.map(_one, rows):
            counts[result] += 1
            done += 1
            if done % 5000 == 0:
                logging.info(f"  {done}/{total_objects} ... ({dict(counts)})")

    # Tracks keys actually written, not `PROVENANCE_DOCS` itself, so a doc
    # missing from disk is visible in MANIFEST.json instead of claimed present.
    provenance_keys: List[str] = []
    for doc in PROVENANCE_DOCS:
        path = REPO_ROOT / doc
        if path.exists():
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
        "total_objects": total_objects,
        "total_bytes": total_bytes,
        "copied": counts["copied"],
        "skipped_already_present": counts["skipped"],
        "provenance_docs": counts["provenance"],
        "per_model": {
            f"{leg}/{model}": agg for (leg, model), agg in sorted(per_model.items())
        },
        "provenance_keys": provenance_keys,
    }
    client.put_object(
        Bucket=bucket,
        Key=f"{run.dest}/MANIFEST.json",
        Body=json.dumps(manifest, indent=2).encode(),
    )
    logging.info(f"done: {dict(counts)}; MANIFEST.json written to {run.dest}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
