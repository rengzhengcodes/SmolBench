"""Store replicate results in S3, with local files as an offline fallback.

S3 uses immutable, earliest-surviving runs to preserve pass@1; supersession
writes sibling markers so spent runs remain visible to resume checks. Local
storage overwrites one file per (tag, info, seed); ``sync_down`` copies S3's
earliest survivors into that layout.

``S3RunLog`` holds the S3 key layout and the raw reads and writes. A run is
``<base_prefix>/<experiment>/<model>/seed=<seed>/<arm>--<stamp>.yaml`` and is
never replaced or deleted; a sibling ``.superseded`` marker retires it.
"""

import abc
import hashlib
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from smolbench.common import Marks
from smolbench.common.paths import parse_s3_uri, repo_root
from smolbench.common.study_config import load_study_config
from smolbench.io.result_files import (
    marks_from_yaml,
    marks_to_yaml,
    read_marks,
    write_marks,
)
from smolbench.storage import s3


def resolve_results_location() -> tuple[str, str]:
    """Resolve the S3 ``(bucket, base_prefix)`` pair.

    This is for tools that address the bucket directly. Reads and strips
    ``SMOLBENCH_RESULTS_S3`` at call time (not import time, since notebooks run
    ``load_dotenv`` after importing smolbench). Tools without a ``results_dir``
    (provisioners, auditors, snapshot exporters) use this instead of
    ``resolve_store``, which takes the local store when the variable is unset.

    Returns:
        ``(bucket, base_prefix)`` with ``base_prefix`` empty for a bucket-only
        URI and without leading or trailing slashes. Unset, empty, or
        whitespace-only ``SMOLBENCH_RESULTS_S3`` falls back to
        ``default_results_uri()`` (the committed ``[results]`` config from
        ``study_config.toml``), logged at INFO.

    Raises:
        ValueError: Propagated from ``parse_s3_uri`` when
            ``SMOLBENCH_RESULTS_S3`` is set but malformed; fails loudly instead
            of falling back to the wrong bucket.
    """
    uri = os.environ.get("SMOLBENCH_RESULTS_S3", "").strip()
    if not uri:
        uri = default_results_uri()
        logging.info(
            "resolve_results_location: SMOLBENCH_RESULTS_S3 is unset/empty; "
            "falling back to the committed study results (%r).",
            uri,
        )
    return parse_s3_uri(uri)


def results_region() -> Optional[str]:
    """Return the results region, read from the environment at call time.

    The value is ``SMOLBENCH_RESULTS_S3_REGION``, else ``AWS_REGION``, else
    ``None``.
    """
    return (
        os.environ.get("SMOLBENCH_RESULTS_S3_REGION")
        or os.environ.get("AWS_REGION")
        or None
    )


def default_results_uri() -> str:
    """Return the committed project's canonical results URI."""
    results = load_study_config().results
    uri = f"s3://{results.bucket}"
    return f"{uri}/{results.base_prefix}" if results.base_prefix else uri


def utcnow() -> datetime:
    """Return a timezone-aware UTC instant for patchable run timestamps."""
    return datetime.now(timezone.utc)


def format_run_ts(when: datetime) -> str:
    """Format a UTC timestamp for lexicographically ordered S3 keys.

    ``when`` must already be UTC because the literal ``"Z"`` is not converted.
    Microseconds are carried because this stamp is a run's only identity: two
    writes to one address within a second would otherwise share a key, and
    ``put_object`` would overwrite rather than log.
    """
    return when.strftime("%Y%m%dT%H%M%S.%fZ")


def experiment_name(results_dir: Path) -> str:
    """Derive an S3 experiment segment from a repository results directory.

    Notebook result paths use the notebook name; the repository root maps to
    ``""`` rather than ``"."``.

    Args:
        results_dir: Results directory under ``repo_root()``.

    Raises:
        ValueError: If ``results_dir`` resolves outside ``repo_root()``.
    """
    parts = results_dir.resolve().relative_to(repo_root()).parts
    if len(parts) == 3 and parts[0] == "notebooks" and parts[2] == "results":
        parts = parts[1:2]
    return "/".join(parts)


@dataclass(frozen=True)
class ReplicateAddress:
    """Identify a replicate; local storage keys on ``tag``, S3 on ``model``."""

    #: Local directory key; ignored by S3.
    tag: str
    #: Condition information dimension.
    info: str
    #: Replicate seed.
    seed: int
    #: S3 key; ``None`` is read-only because an immutable log cannot correct a
    #: bad key.
    model: Optional[str] = None


class ResultsStore(abc.ABC):
    """Backend-agnostic interface for one experiment's results."""

    @abc.abstractmethod
    def exists(self, addr: ReplicateAddress) -> bool:
        """Return whether a replicate result is already stored at ``addr``.

        S3 counts superseded runs so resume checks do not re-bill them; backend
        failures propagate.
        """

    @abc.abstractmethod
    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        """Persist ``marks`` for ``addr``, stamped with ``run_ts``.

        Performs no existence check; a caller wanting resume-skip calls
        ``exists`` first.
        """

    @abc.abstractmethod
    def load_marks(self, addr: ReplicateAddress) -> Marks:
        """Deserialize the replicate result stored or logged at ``addr``.

        Returns:
            The single local file, or on S3 the earliest surviving logged run.

        Raises:
            FileNotFoundError: When no surviving result exists for ``addr`` (S3
                names the missing prefix).
        """

    @abc.abstractmethod
    def list_seeds(
        self, model: Optional[str], tag: str, info: str
    ) -> list[int]:
        """List every seed with a surviving replicate.

        At least one stored or logged replicate of the seed survives.
        Superseded-only seeds are omitted so a listing is always loadable;
        ``exists`` is the marker-blind resume check.

        Args:
            model: S3 key dimension, which S3 requires. Ignored locally.
            tag: Local key dimension; ignored by S3.
            info: Condition information dimension.

        Returns:
            Sorted, distinct seed values (a seed re-collected many times counts
            once).
        """

    @abc.abstractmethod
    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire every currently surviving run stored or logged at ``addr``.

        S3 writes markers rather than changing immutable runs; local storage
        renames files.

        Args:
            reason: Freeform operator-facing text describing why the retirement
                happened.

        Returns:
            Number of retired runs.
        """

    @abc.abstractmethod
    def describe(self) -> str:
        """Return this store's display location."""


@dataclass(frozen=True)
class LocalResultsStore(ResultsStore):
    """Store replicate results in local files, overwriting each address.

    The files are ``{tag}_{info}/rep_{seed}.yaml``.
    """

    #: Experiment results directory.
    root: Path

    def path(self, addr: ReplicateAddress) -> Path:
        """Return the replicate file path for ``addr``."""
        return self.root / f"{addr.tag}_{addr.info}" / f"rep_{addr.seed}.yaml"

    def exists(self, addr: ReplicateAddress) -> bool:
        """Return whether the local result file exists."""
        return self.path(addr).exists()

    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        """Persist marks in the local layout; ``run_ts`` is unused."""
        path = self.path(addr)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_marks(marks, path)

    def load_marks(self, addr: ReplicateAddress) -> Marks:
        """Load local marks for ``addr``."""
        return read_marks(self.path(addr))

    def list_seeds(
        self, model: Optional[str], tag: str, info: str
    ) -> list[int]:
        """List local seeds, skipping malformed and superseded file names."""
        lane = self.path(ReplicateAddress(tag, info, seed=0)).parent
        seeds: set[int] = set()
        for path in lane.glob("rep_*.yaml"):
            try:
                seeds.add(int(path.stem[len("rep_") :]))
            except ValueError:
                continue
        return sorted(seeds)

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire the local run by renaming it to an ignored filename.

        Same-microsecond supersedes share a destination, preserving the
        one-file-per-address layout; the bytes survive on disk, so an operator
        can restore them by renaming back.
        """
        path = self.path(addr)
        if not path.exists():
            return 0
        stamp = format_run_ts(utcnow())
        # Lean deduction runs were retired under a SUPERSEDED-<stamp> name too.
        retired = path.with_name(f"{path.stem}.SUPERSEDED-{stamp}.yaml")
        os.replace(path, retired)
        logging.info(
            "LocalResultsStore.supersede_all: %s -> %s (%s)",
            path,
            retired,
            reason,
        )
        return 1

    def describe(self) -> str:
        """See ``ResultsStore.describe``."""
        return str(self.root)


def parse_seed_dir(name: str) -> Optional[int]:
    """Return the seed of a ``seed=<integer>`` folder name.

    Return ``None`` for another name.
    """
    prefix, sep, seed = name.partition("=")
    try:
        return int(seed) if (prefix, sep) == ("seed", "=") else None
    except ValueError:
        return None


#: One replicate's runs ``{stamp: S3 (key, etag) or local path}`` and its marker
# stamps.
Cell = tuple[dict[str, Any], set[str]]
#: Every replicate of one model, by ``(seed, arm)``.
Cells = dict[tuple[int, str], Cell]


def file_run(cells: Cells, seed: int, filename: str, run: Any) -> None:
    """Add one file of a seed folder to `cells`, by the one shared naming rule.

    A run is ``<arm>--<stamp>.yaml`` and its marker
    ``<arm>--<stamp>.superseded``, both parts non-empty; any other name is
    ignored. The last ``"--"`` ends the arm, because an arm may hold one and a
    stamp never does.
    """
    stem, _, kind = filename.rpartition(".")
    arm, _, stamp = stem.rpartition("--")
    if not (arm and stamp and kind in ("yaml", "superseded")):
        return
    runs, markers = cells.setdefault((seed, arm), ({}, set()))
    if kind == "superseded":
        markers.add(stamp)
    else:
        runs.setdefault(stamp, run)


def survivors(cell: Cell) -> list[str]:
    """Return ascending run stamps without sibling supersession markers."""
    runs, markers = cell
    return sorted(runs.keys() - markers)


@dataclass(frozen=True)
class S3RunLog:
    """One experiment's append-only run log in S3."""

    #: S3 bucket name.
    bucket: str
    #: URI base prefix without edge slashes.
    base_prefix: str
    #: Experiment log path segment.
    experiment: str
    #: Client region, or boto3's resolution chain.
    region: Optional[str] = None

    def __post_init__(self) -> None:
        """Refuse a log whose :attr:`log_prefix` would be ``""``.

        An empty prefix would address the whole bucket.
        """
        if not self.log_prefix:
            raise ValueError(
                f"S3RunLog: refusing an empty log prefix on bucket "
                f"s3://{self.bucket} -- base_prefix and experiment are both "
                "empty, which would address the ENTIRE bucket."
            )

    @property
    def log_prefix(self) -> str:
        """Return this log's key root: `base_prefix` and `experiment` joined.

        Uses one slash and has no edge slashes.
        """
        return "/".join(p for p in (self.base_prefix, self.experiment) if p)

    def info_prefix(self, model: Optional[str], seed: int, info: str) -> str:
        """Return the prefix every logged run of this replicate shares."""
        return f"{self.log_prefix}/{model}/seed={seed}/{info}--"

    def client(self) -> Any:
        """Return an uncached S3 client.

        It is uncached so rotated credentials apply immediately.
        """
        return s3.fresh_client("s3", self.region)

    def scan(self, model: Optional[str]) -> Cells:
        """List one model's log in a single traversal.

        This is the only reader of its key layout. Selection happens after the
        traversal, so every marker shares the runs' snapshot. S3 listings are
        untrusted: keys other than ``seed=<int>/`` plus a name that ``file_run``
        accepts are skipped.

        Returns:
            ``{(seed, info): (runs, marker_stamps)}``; a stray marker gives
                empty ``runs``.
        """
        model_prefix = f"{self.log_prefix}/{model}/"
        paginator = self.client().get_paginator("list_objects_v2")
        cells: Cells = {}
        for page in paginator.paginate(Bucket=self.bucket, Prefix=model_prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                seed_part, _, filename = key[len(model_prefix) :].partition("/")
                seed = parse_seed_dir(seed_part)
                if seed is not None and "/" not in filename:
                    file_run(cells, seed, filename, (key, obj.get("ETag")))
        return cells

    def cell(self, model: Optional[str], seed: int, info: str) -> Cell:
        """Return one replicate's runs and markers.

        Lists the whole model, because a narrower prefix misses a ``seed=07``
        folder.
        """
        return self.scan(model).get((seed, info), ({}, set()))

    def read(self, key: str, client: Any = None) -> bytes:
        """Return the bytes of one object.

        The read goes through ``client`` when the caller shares one.
        """
        client = self.client() if client is None else client
        return client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def _write(self, key: str, text: str) -> str:
        self.client().put_object(
            Bucket=self.bucket, Key=key, Body=text.encode()
        )
        return key

    def write_run(
        self, model: str, seed: int, info: str, stamp: str, text: str
    ) -> str:
        """Log one run under its stamped key and return the key."""
        return self._write(
            f"{self.info_prefix(model, seed, info)}{stamp}.yaml", text
        )

    def write_marker(
        self, model: str, seed: int, info: str, stamp: str, text: str
    ) -> str:
        """Log the sibling marker that retires run ``stamp``.

        Return its key.
        """
        return self._write(
            f"{self.info_prefix(model, seed, info)}{stamp}.superseded", text
        )


def earliest_local_runs(model_dir: Path) -> dict[tuple[int, str], Path]:
    """Find the run that counts for every replicate of one model.

    Searches a local copy of the model's log. Selects as
    ``S3ResultsStore.load_marks`` does. A non-directory named like a seed folder
    is ignored.

    Args:
        model_dir: Folder holding ``seed=<seed>/<arm>--<stamp>.yaml``; it need
            not exist.

    Returns:
        Mapping from ``(seed, arm)`` to the earliest surviving run's path on
        disk.

    Raises:
        ValueError: When a ``seed=`` name does not end in an integer.
    """
    cells: Cells = {}
    for seed_dir in sorted(model_dir.glob("seed=*")):
        seed = parse_seed_dir(seed_dir.name)
        if seed is None:
            raise ValueError(
                f"{seed_dir}: seed directory name must be seed=<int>"
            )
        if seed_dir.is_dir():
            for path in seed_dir.iterdir():
                file_run(cells, seed, path.name, path)
    return {
        address: cell[0][stamps[0]]
        for address, cell in cells.items()
        if (stamps := survivors(cell))
    }


@dataclass(frozen=True)
class S3ResultsStore(ResultsStore):
    """Store immutable replicate runs in an S3 log.

    A write, ``exists`` or ``list_seeds`` without a model raises ``ValueError``.
    """

    #: S3 bucket name.
    bucket: str
    #: URI base prefix without edge slashes.
    base_prefix: str
    #: Experiment log path segment.
    experiment: str
    #: Client region, or boto3's resolution chain.
    region: Optional[str] = None

    def __post_init__(self) -> None:
        """Refuse a store whose log prefix would be ``""``.

        ``S3RunLog`` refuses it, but ``Experiment.provision`` only builds the
        store before it launches a billed box.
        """
        _ = self.run_log

    @property
    def run_log(self) -> S3RunLog:
        """Return the S3 log that holds this store's runs."""
        return S3RunLog(
            self.bucket, self.base_prefix, self.experiment, self.region
        )

    def exists(self, addr: ReplicateAddress) -> bool:
        """Return whether a run or marker is listed; a denied call raises."""
        if addr.model is None:
            raise ValueError(
                f"S3ResultsStore.exists: {addr!r} has no model, and the S3 "
                "log is keyed by model."
            )
        return any(self._cell(addr))

    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        """Write marks under a timestamped S3 key."""
        if addr.model is None:
            raise ValueError(
                f"S3ResultsStore.dump_marks: refusing to write {addr!r} -- "
                "model=None is a READ-only address shape (see "
                "ReplicateAddress.model) and the S3 log is keyed by model."
            )
        stamp = format_run_ts(run_ts)
        text = marks_to_yaml(marks)
        self.run_log.write_run(addr.model, addr.seed, addr.info, stamp, text)

    def _cell(self, addr: ReplicateAddress) -> Cell:
        """Return `addr`'s runs and markers."""
        return self.run_log.cell(addr.model, addr.seed, addr.info)

    def list_runs(self, addr: ReplicateAddress) -> "list[str]":
        """Return ascending run stamps without sibling supersession markers."""
        return survivors(self._cell(addr))

    def load_marks(self, addr: ReplicateAddress) -> Marks:
        """Load the earliest surviving S3 run."""
        prefix = self.run_log.info_prefix(addr.model, addr.seed, addr.info)
        runs, markers = self._cell(addr)
        stamps = survivors((runs, markers))
        if not stamps:
            if markers:
                raise FileNotFoundError(
                    "no surviving logged run under "
                    f"s3://{self.bucket}/{prefix} "
                    f"-- {len(markers)} logged run(s) there were superseded "
                    "and never replaced"
                )
            raise FileNotFoundError(
                f"no logged run under s3://{self.bucket}/{prefix}"
            )
        earliest_key, _ = runs[stamps[0]]
        return marks_from_yaml(self.run_log.read(earliest_key).decode())

    def supersede(
        self, addr: ReplicateAddress, run_ts: str, reason: str
    ) -> str:
        """Write a sibling marker to retire one immutable S3 run.

        The run stamp need not exist; a stray marker is harmless.

        Args:
            run_ts: Fixed-width stamp exactly as it appears in the run's key,
                not a ``datetime``.
            reason: Freeform operator-facing text stored in the marker body.

        Returns:
            Key of the written supersession marker.
        """
        if addr.model is None:
            raise ValueError(
                f"S3ResultsStore.supersede: refusing {addr!r} -- model=None "
                "is a READ-only address shape (see ReplicateAddress.model); "
                "nothing is ever logged there to supersede."
            )
        body = json.dumps(
            {"superseded_at": utcnow().isoformat(), "reason": reason}
        )
        return self.run_log.write_marker(
            addr.model, addr.seed, addr.info, run_ts, body
        )

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire every surviving S3 run; repeated calls return zero."""
        retiring = self.list_runs(addr)
        for run_ts in retiring:
            self.supersede(addr, run_ts, reason)
        return len(retiring)

    def list_seeds(
        self, model: Optional[str], tag: str, info: str
    ) -> list[int]:
        """List S3 seeds whose runs survive."""
        if model is None:
            raise ValueError(
                f"S3ResultsStore.list_seeds: no model given for {tag}/{info}, "
                "and the S3 log is keyed by model."
            )
        return sorted(
            seed
            for (seed, entry_info), cell in self.run_log.scan(model).items()
            if entry_info == info and survivors(cell)
        )

    def describe(self) -> str:
        """See ``ResultsStore.describe``."""
        return f"s3://{self.bucket}/{self.run_log.log_prefix}"


def resolve_store(results_dir: Path) -> ResultsStore:
    """Resolve the local or S3 store for ``results_dir``.

    The store is local only when ``SMOLBENCH_RESULTS_S3`` is unset or blank.
    Configured regions apply only to the project's bucket. Environment
    variables (``SMOLBENCH_RESULTS_S3``, ``SMOLBENCH_RESULTS_S3_REGION``,
    ``AWS_REGION``) are read at call time, not import: notebooks run
    ``load_dotenv`` after importing smolbench.

    Args:
        results_dir: Need not exist; resolved non-strictly.

    Raises:
        ValueError: If ``SMOLBENCH_RESULTS_S3`` is malformed, or is set while
            ``results_dir`` resolves outside ``repo_root()``.
    """
    uri = os.environ.get("SMOLBENCH_RESULTS_S3", "").strip()
    if not uri:
        return LocalResultsStore(results_dir)

    bucket, base_prefix = parse_s3_uri(uri)
    experiment = experiment_name(results_dir)

    # Use configured region only for the configured bucket.
    results_config = load_study_config().results
    config_region = (
        results_config.region if bucket == results_config.bucket else None
    )
    region = results_region() or config_region
    return S3ResultsStore(
        bucket=bucket,
        base_prefix=base_prefix,
        experiment=experiment,
        region=region,
    )


def sync_down(results_dir: Path, tags: Mapping[str, str]) -> int:
    """Copy earliest surviving S3 runs into the local analysis layout.

    Selects as ``load_marks`` does, from one listing per model. Skips only
    matching single-part ETag MD5s, since size can match regrades. One-way and
    destructive: overwrites local files, removes local copies of
    superseded-only runs, and never touches the log, so a local-only regrade is
    silently destroyed.

    Args:
        tags: ``{model: tag}`` mapping (an experiment's ``archetype_tags``).

    Returns:
        Count of objects actually downloaded, excluding those skipped as
        identical.

    Raises:
        RuntimeError: When ``SMOLBENCH_RESULTS_S3`` is unset/empty.
        ValueError: When ``resolve_store`` refuses ``results_dir``, or a run's
            destination is not inside it.
    """
    store = resolve_store(results_dir)
    if not isinstance(store, S3ResultsStore):
        raise RuntimeError(
            f"sync_down: no S3 log for {results_dir}: it must be under "
            f"repo_root() ({repo_root()}), and SMOLBENCH_RESULTS_S3 must be "
            f"set, e.g. SMOLBENCH_RESULTS_S3={default_results_uri()!r}."
        )

    local = LocalResultsStore(results_dir.resolve())
    log = store.run_log
    client = log.client()
    downloaded = 0
    skipped = 0
    for model, tag in tags.items():
        for (seed, info), (runs, markers) in log.scan(model).items():
            if not runs:
                # A stray marker retires nothing, so the local file stays.
                continue
            stamps = survivors((runs, markers))
            key, etag = runs[stamps[0] if stamps else min(runs)]
            local_path = local.path(ReplicateAddress(tag, info, seed)).resolve()
            # S3 keys are untrusted: validate before filesystem changes.
            if local.root not in local_path.parents:
                raise ValueError(
                    f"sync_down: refusing S3 key {key!r}: resolves to "
                    f"{local_path}, outside results_dir {local.root}"
                )
            if not stamps:
                # Remove the local copy of a run the log no longer serves.
                local_path.unlink(missing_ok=True)
                continue
            # A multipart ETag contains "-", so it never equals a digest. Cache
            # check, not security; FIPS permits this flag.
            if (
                local_path.exists()
                and (etag or "").strip('"')
                == hashlib.md5(
                    local_path.read_bytes(), usedforsecurity=False
                ).hexdigest()
            ):
                skipped += 1
                continue
            local_path.parent.mkdir(parents=True, exist_ok=True)
            body = log.read(key, client)
            # Resume checks require existing files never be torn writes.
            tmp = local_path.with_name(local_path.name + ".tmp")
            tmp.write_bytes(body)
            os.replace(tmp, local_path)
            downloaded += 1

    logging.info(
        "sync_down: %s -> %s: %s downloaded, %s skipped (already present).",
        store.describe(),
        results_dir,
        downloaded,
        skipped,
    )
    return downloaded
