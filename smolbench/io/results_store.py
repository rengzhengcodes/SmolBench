"""Store replicate results in S3, with local files as an offline fallback.

S3 uses immutable, earliest-surviving runs to preserve pass@1; supersession writes sibling
markers so spent runs remain visible to resume checks. Local storage overwrites one file per
(tag, info, seed); ``sync_down`` copies S3's earliest survivors into that layout. The S3 key
layout and the raw reads and writes are in ``smolbench.storage.results``.
"""

import abc
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from smolbench.common import Marks
from smolbench.common.paths import parse_s3_uri, repo_root
from smolbench.common.study_config import load_study_config
from smolbench.io.result_files import marks_from_yaml, marks_to_yaml, read_marks, write_marks
from smolbench.storage.results import Cell, Cells, S3RunLog, file_run, parse_seed_dir, survivors

# Keep local retirement names consistent with the deduction layout.
LOCAL_SUPERSEDED_INFIX = ".SUPERSEDED-"


def resolve_results_location() -> tuple[str, str]:
    """Resolve the S3 ``(bucket, base_prefix)`` for tools that address the bucket directly.

    Reads and strips ``SMOLBENCH_RESULTS_S3`` at call time (not import time, since notebooks run
    ``load_dotenv`` after importing smolbench). Tools without a ``results_dir`` (provisioners,
    auditors, snapshot exporters) use this instead of ``resolve_store``, which also handles
    local-store and offline-test hermeticity fallbacks.

    Returns:
        ``(bucket, base_prefix)`` with ``base_prefix`` empty for a bucket-only URI and without
        leading or trailing slashes. Unset, empty, or whitespace-only ``SMOLBENCH_RESULTS_S3``
        falls back to ``default_results_uri()`` (the committed ``[results]`` config from
        ``study_config.toml``), logged at INFO.

    Raises:
        ValueError: Propagated from ``parse_s3_uri`` when ``SMOLBENCH_RESULTS_S3`` is set but
            malformed; fails loudly instead of falling back to the wrong bucket.
    """
    uri = os.environ.get("SMOLBENCH_RESULTS_S3", "").strip()
    if not uri:
        uri = default_results_uri()
        logging.info(
            "resolve_results_location: SMOLBENCH_RESULTS_S3 is unset/empty; "
            f"falling back to the committed study results ({uri!r})."
        )
    return parse_s3_uri(uri)


def results_region() -> Optional[str]:
    """Return ``SMOLBENCH_RESULTS_S3_REGION``, else ``AWS_REGION``, else ``None``, at call time."""
    return os.environ.get("SMOLBENCH_RESULTS_S3_REGION") or os.environ.get("AWS_REGION") or None


def default_results_uri() -> str:
    """Return the committed project's canonical results URI."""
    results = load_study_config().results
    if not results.base_prefix:
        return f"s3://{results.bucket}"
    return f"s3://{results.bucket}/{results.base_prefix}"


def utcnow() -> datetime:
    """Return a timezone-aware UTC instant for patchable run timestamps."""
    return datetime.now(timezone.utc)


def format_run_ts(when: datetime) -> str:
    """Format a UTC timestamp for lexicographically ordered S3 keys.

    ``when`` must already be UTC because the literal ``"Z"`` is not converted. Microseconds
    are carried because this stamp is a run's only identity: two writes to one address within
    a second would otherwise share a key, and ``put_object`` would overwrite rather than log.
    """
    return when.strftime("%Y%m%dT%H%M%S.%fZ")


def experiment_name(results_dir: Path, prefix: str = "") -> str:
    """Derive an S3 experiment segment from a repository results directory.

    Notebook result paths use the notebook name; the repository root maps to ``""`` rather
    than ``"."``.

    Args:
        results_dir: Results directory under ``repo_root()``.
        prefix: Optional prefix folded into the experiment segment (trailing ``"_"`` stripped).
    """
    rel = results_dir.resolve().relative_to(repo_root())
    parts = rel.parts
    if len(parts) == 3 and parts[0] == "notebooks" and parts[2] == "results":
        base = parts[1]
    else:
        base = "" if rel == Path(".") else rel.as_posix()
    if not prefix:
        return base
    sub = prefix[:-1] if prefix.endswith("_") else prefix
    return f"{base}/{sub}" if base else sub


@dataclass(frozen=True)
class ReplicateAddress:
    """Identify a replicate; local storage keys on ``tag``, S3 on ``model``."""

    #: Local directory key; ignored by S3.
    tag: str
    #: Condition information dimension.
    info: str
    #: Replicate seed.
    seed: int
    #: S3 key; ``None`` is read-only because an immutable log cannot correct a bad key.
    model: Optional[str] = None


class ResultsStore(abc.ABC):
    """Backend-agnostic interface for one experiment's results."""

    @abc.abstractmethod
    def exists(self, addr: ReplicateAddress) -> bool:
        """Return whether a replicate result is already stored at ``addr``.

        S3 counts superseded runs so resume checks do not re-bill them; backend failures propagate.
        """

    @abc.abstractmethod
    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        """Persist ``marks`` for ``addr``, stamped with ``run_ts``.

        Performs no existence check; a caller wanting resume-skip calls ``exists`` first.
        """

    @abc.abstractmethod
    def load_marks(self, addr: ReplicateAddress) -> Marks:
        """Deserialize the replicate result stored or logged at ``addr``.

        Returns:
            The single local file, or on S3 the earliest surviving logged run.

        Raises:
            FileNotFoundError: When no surviving result exists for ``addr`` (S3 names the
                missing prefix).
        """

    @abc.abstractmethod
    def list_seeds(self, model: Optional[str], tag: str, info: str) -> list[int]:
        """List every seed with at least one surviving stored or logged replicate.

        Superseded-only seeds are omitted so a listing is always loadable; ``exists`` is the
        marker-blind resume check.

        Args:
            model: S3 key dimension; ``None`` yields ``[]``.
            tag: Local key dimension.
            info: Condition information dimension.

        Returns:
            Sorted, distinct seed values (a seed re-collected many times counts once).
        """

    @abc.abstractmethod
    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire every currently surviving run stored or logged at ``addr``.

        S3 writes markers rather than changing immutable runs; local storage renames files.

        Args:
            reason: Freeform operator-facing text describing why the retirement happened.

        Returns:
            Number of retired runs.
        """

    @abc.abstractmethod
    def describe(self) -> str:
        """Return this store's display location."""


@dataclass(frozen=True)
class LocalResultsStore(ResultsStore):
    """Store ``{prefix}{tag}_{info}/rep_{seed}.yaml`` files, overwriting each address."""

    #: Experiment results directory.
    root: Path
    #: Namespace prefix for directory names.
    prefix: str = ""

    def _dirname(self, tag: str, info: str) -> str:
        return f"{self.prefix}{tag}_{info}"

    def path(self, addr: ReplicateAddress) -> Path:
        """Return the replicate file path for ``addr``.

        Returns:
            ``{root}/{prefix}{tag}_{info}/rep_{seed}.yaml``.
        """
        return self.root / self._dirname(addr.tag, addr.info) / f"rep_{addr.seed}.yaml"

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

    def list_seeds(self, model: Optional[str], tag: str, info: str) -> list[int]:
        """List sorted seeds from local ``rep_*.yaml`` files.

        Malformed and superseded filenames fail integer parsing and are skipped.

        Args:
            model: Ignored by the local store.
        """
        dirpath = self.root / self._dirname(tag, info)
        seeds: set[int] = set()
        for path in dirpath.glob("rep_*.yaml"):
            seed_str = path.stem[len("rep_") :]
            try:
                seeds.add(int(seed_str))
            except ValueError:
                continue
        return sorted(seeds)

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire the local run by renaming it to an ignored filename.

        Same-microsecond supersedes share a destination, preserving the one-file-per-address
        layout; the bytes survive on disk, so an operator can restore them by renaming back.

        Args:
            reason: Logged only, at INFO level.

        Returns:
            Number of retired local runs: zero or one.
        """
        path = self.path(addr)
        if not path.exists():
            return 0
        retired = path.with_name(
            f"{path.stem}{LOCAL_SUPERSEDED_INFIX}{format_run_ts(utcnow())}.yaml"
        )
        os.replace(path, retired)
        logging.info(f"LocalResultsStore.supersede_all: {path} -> {retired} ({reason})")
        return 1

    def describe(self) -> str:
        """See ``ResultsStore.describe``."""
        return str(self.root)


def earliest_local_runs(model_dir: Path) -> dict[tuple[int, str], Path]:
    """Find the run that counts for every replicate in a local copy of one model's log.

    Selects as ``S3ResultsStore.load_marks`` does. A non-directory named like a seed folder is
    ignored.

    Args:
        model_dir: Folder holding ``seed=<seed>/<arm>--<stamp>.yaml``; it need not exist.

    Returns:
        Mapping from ``(seed, arm)`` to the earliest surviving run's path on disk.

    Raises:
        ValueError: When a ``seed=`` name does not end in an integer.
    """
    cells: Cells = {}
    for seed_dir in sorted(model_dir.glob("seed=*")):
        seed = parse_seed_dir(seed_dir.name)
        if seed is None:
            raise ValueError(f"{seed_dir}: seed directory name must be seed=<int>")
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

    Supersession uses sibling markers; presence checks remain marker-blind to avoid re-billing.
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
        """Refuse a store whose log prefix would be ``""``, as ``S3RunLog`` does."""
        self._log  # pylint: disable=pointless-statement

    @property
    def _log(self) -> S3RunLog:
        return S3RunLog(self.bucket, self.base_prefix, self.experiment, self.region)

    def _client(self) -> Any:
        """Return an uncached S3 client so rotated credentials apply immediately."""
        return self._log.client()

    def exists(self, addr: ReplicateAddress) -> bool:
        """Return whether an S3 run or marker exists; ``None`` model returns ``False``.

        Listing avoids treating credential failures as absence.
        """
        return addr.model is not None and any(self._cell(addr))

    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        """Write marks under a timestamped S3 key.

        Raises:
            ValueError: When ``addr.model`` is ``None``, because immutable logs cannot correct a
                bad key.
        """
        if addr.model is None:
            # model=None is the READ-only tag-lookup shape; the append-only
            # log cannot correct a bad key.
            raise ValueError(
                f"S3ResultsStore.dump_marks: refusing to write {addr!r} -- "
                "model=None is a READ-only address shape (see "
                "ReplicateAddress.model) and the S3 log is keyed by model."
            )
        self._log.write_run(
            addr.model, addr.seed, addr.info, format_run_ts(run_ts), marks_to_yaml(marks)
        )

    def _cell(self, addr: ReplicateAddress) -> Cell:
        """Return `addr`'s runs and markers."""
        return self._log.cell(addr.model, addr.seed, addr.info)

    def list_runs(self, addr: ReplicateAddress) -> "list[str]":
        """Return ascending run stamps without sibling supersession markers."""
        return survivors(self._cell(addr))

    def load_marks(self, addr: ReplicateAddress) -> Marks:
        """Load the earliest surviving S3 run.

        Raises:
            FileNotFoundError: When no surviving run exists; notes if markers retired prior runs.
        """
        log = self._log
        prefix = log.info_prefix(addr.model, addr.seed, addr.info)
        runs, markers = self._cell(addr)
        stamps = survivors((runs, markers))
        if not stamps:
            if markers:
                raise FileNotFoundError(
                    f"no surviving logged run under s3://{self.bucket}/{prefix} "
                    f"-- {len(markers)} logged run(s) there were superseded "
                    "and never replaced"
                )
            raise FileNotFoundError(f"no logged run under s3://{self.bucket}/{prefix}")
        earliest_key, _etag = runs[stamps[0]]
        return marks_from_yaml(log.read(earliest_key).decode())

    def supersede(self, addr: ReplicateAddress, run_ts: str, reason: str) -> str:
        """Write a sibling marker to retire one immutable S3 run.

        The run stamp need not exist; a stray marker is harmless.

        Args:
            run_ts: Fixed-width stamp exactly as it appears in the run's key, not a ``datetime``.
            reason: Freeform operator-facing text stored in the marker body.

        Returns:
            Key of the written supersession marker.

        Raises:
            ValueError: When ``addr.model`` is ``None``.
        """
        if addr.model is None:
            raise ValueError(
                f"S3ResultsStore.supersede: refusing {addr!r} -- model=None "
                "is a READ-only address shape (see ReplicateAddress.model); "
                "nothing is ever logged there to supersede."
            )
        body = json.dumps({"superseded_at": utcnow().isoformat(), "reason": reason})
        return self._log.write_marker(addr.model, addr.seed, addr.info, run_ts, body)

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        """Retire every surviving S3 run; repeated calls return zero.

        Args:
            reason: Operator-facing retirement reason.

        Returns:
            Number of retired logged runs.
        """
        retiring = self.list_runs(addr)
        for run_ts in retiring:
            self.supersede(addr, run_ts, reason)
        return len(retiring)

    def list_seeds(self, model: Optional[str], tag: str, info: str) -> list[int]:
        """List S3 seeds whose runs survive; ``None`` model yields ``[]``.

        Superseded-only seeds are omitted because every reader of this listing loads the seed
        next, and ``load_marks`` has nothing to serve there. Resume checks stay marker-blind
        through ``exists``.

        Args:
            tag: Unused on this backend.

        Returns:
            Sorted seed values with surviving logged entries for ``info``.
        """
        if model is None:
            return []
        return sorted(
            seed
            for (seed, entry_info), cell in self._log.scan(model).items()
            if entry_info == info and survivors(cell)
        )

    def describe(self) -> str:
        """See ``ResultsStore.describe``."""
        return f"s3://{self.bucket}/{self._log.log_prefix}"


def resolve_store(results_dir: Path, prefix: str = "") -> ResultsStore:
    """Resolve the local or S3 store for ``results_dir``.

    Validates ``SMOLBENCH_RESULTS_S3`` before the hermetic local fallback so typos do not
    silently lose results. Configured regions apply only to the project's bucket. Environment
    variables (``SMOLBENCH_RESULTS_S3``, ``SMOLBENCH_RESULTS_S3_REGION``, ``AWS_REGION``) are
    read at call time, not import: notebooks run ``load_dotenv`` after importing smolbench.

    Args:
        results_dir: Need not exist; resolved non-strictly.
        prefix: Becomes ``LocalResultsStore.prefix``, or folds into ``S3ResultsStore.experiment``.
    """
    uri = os.environ.get("SMOLBENCH_RESULTS_S3", "").strip()
    if not uri:
        return LocalResultsStore(results_dir, prefix)

    bucket, base_prefix = parse_s3_uri(uri)

    try:
        results_dir.resolve().relative_to(repo_root())
    except ValueError:
        logging.info(
            f"resolve_store: SMOLBENCH_RESULTS_S3 is set, but {results_dir} is "
            f"not under repo_root() ({repo_root()}); using the local store "
            "(this is the offline-test-suite hermeticity fallback)."
        )
        return LocalResultsStore(results_dir, prefix)

    experiment = experiment_name(results_dir, prefix)

    # Use configured region only for the configured bucket.
    results_config = load_study_config().results
    config_region = results_config.region if bucket == results_config.bucket else None
    region = results_region() or config_region
    return S3ResultsStore(
        bucket=bucket, base_prefix=base_prefix, experiment=experiment, region=region
    )


def _resolve_download_path(local: LocalResultsStore, addr: ReplicateAddress, key: str) -> Path:
    """Return the resolved path of ``addr``, an untrusted S3-derived address, in ``local``.

    Args:
        local: Destination store; its ``root`` is already resolved.
        key: S3 key being downloaded, named in errors.

    Raises:
        ValueError: When the destination equals or lies outside ``local.root``.
    """
    candidate = local.path(addr).resolve()
    if candidate == local.root or not candidate.is_relative_to(local.root):
        raise ValueError(
            f"sync_down: refusing S3 key {key!r}: resolves to {candidate}, "
            f"outside results_dir {local.root}"
        )
    return candidate


def sync_down(results_dir: Path, tags: Mapping[str, str], prefix: str = "") -> int:
    """Copy earliest surviving S3 runs into the local analysis layout.

    Selects as ``load_marks`` does, from one listing per model. Skips only matching single-part
    ETag MD5s, since size can match regrades. One-way and destructive: overwrites local files,
    removes local copies of superseded-only runs, and never touches the log, so a local-only
    regrade is silently destroyed.

    Args:
        tags: ``{model: tag}`` mapping (an experiment's ``archetype_tags``).
        prefix: Forwarded to ``experiment_name`` and used in each local directory name.

    Returns:
        Count of objects actually downloaded, excluding those skipped as identical.

    Raises:
        RuntimeError: When ``SMOLBENCH_RESULTS_S3`` is unset/empty or ``results_dir`` resolves to
            a local store.
    """
    store = resolve_store(results_dir, prefix)
    if not isinstance(store, S3ResultsStore):
        uri = os.environ.get("SMOLBENCH_RESULTS_S3", "").strip()
        if not uri:
            raise RuntimeError(
                "sync_down: SMOLBENCH_RESULTS_S3 is unset or empty -- export "
                f"it, e.g. SMOLBENCH_RESULTS_S3={default_results_uri()!r}."
            )
        raise RuntimeError(
            f"sync_down: {results_dir} is not under repo_root() "
            f"({repo_root()}), so resolve_store uses the local store for it "
            f"and there is no S3 log to sync down from "
            f"(SMOLBENCH_RESULTS_S3={uri!r})."
        )

    local = LocalResultsStore(results_dir.resolve(), prefix)
    log = store._log
    client = log.client()
    downloaded = 0
    skipped = 0
    for model, tag in tags.items():
        for (seed, info), (runs, markers) in log.scan(model).items():
            if not runs:
                continue  # A stray marker retires nothing, so the local file stays.
            stamps = survivors((runs, markers))
            key, etag = runs[stamps[0] if stamps else min(runs)]
            # Validate before filesystem changes.
            local_path = _resolve_download_path(local, ReplicateAddress(tag, info, seed), key)
            if not stamps:
                # Remove the local copy of a run the log no longer serves.
                local_path.unlink(missing_ok=True)
                continue
            # A multipart ETag contains "-", so it never equals a digest. Cache check, not
            # security; FIPS permits this flag.
            if local_path.exists() and (etag or "").strip('"') == hashlib.md5(
                local_path.read_bytes(), usedforsecurity=False
            ).hexdigest():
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
        f"sync_down: {store.describe()} -> {results_dir}: "
        f"{downloaded} downloaded, {skipped} skipped (already present)."
    )
    return downloaded
