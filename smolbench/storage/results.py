"""The S3 log of replicate results: its key layout, listing, and text in and bytes out.

A run is ``<base_prefix>/<experiment>/<model>/seed=<seed>/<arm>--<stamp>.yaml`` and is never
replaced or deleted; a sibling ``.superseded`` marker retires it. What the text holds is the
caller's business.
"""

from dataclasses import dataclass
from typing import Any, NamedTuple, Optional

from smolbench.storage import s3

# Retire immutable S3 runs with sibling markers.
S3_SUPERSEDED_SUFFIX = ".superseded"


class RunName(NamedTuple):
    """A result file name ``<arm>--<stamp>``, split."""

    arm: str
    stamp: str
    #: The name is the run's ``.superseded`` marker, not the run.
    superseded: bool


def parse_run_name(filename: str) -> Optional[RunName]:
    """Split a result file name, the one rule every reader of the log layout shares.

    The last ``"--"`` ends the arm, because an arm may hold one and a stamp never does.

    Returns:
        ``None`` unless the name is ``<arm>--<stamp>`` plus ``.yaml`` or ``.superseded``, with
        both parts non-empty.
    """
    superseded = filename.endswith(S3_SUPERSEDED_SUFFIX)
    suffix = S3_SUPERSEDED_SUFFIX if superseded else ".yaml"
    if not filename.endswith(suffix):
        return None
    arm, _, stamp = filename.removesuffix(suffix).rpartition("--")
    return RunName(arm, stamp, superseded) if arm and stamp else None


def parse_seed_dir(name: str) -> Optional[int]:
    """Return the seed of a ``seed=<integer>`` folder name, or ``None`` for another name."""
    prefix, sep, seed = name.partition("=")
    try:
        return int(seed) if (prefix, sep) == ("seed", "=") else None
    except ValueError:
        return None


#: One replicate's runs ``{stamp: S3 (key, etag) or local path}`` and its marker stamps.
Cell = tuple[dict[str, Any], set[str]]
#: Every replicate of one model, by ``(seed, arm)``.
Cells = dict[tuple[int, str], Cell]


def file_run(cells: Cells, seed: int, filename: str, run: Any) -> None:
    """Add one file of a seed folder to `cells`; a name that is no run or marker is ignored."""
    name = parse_run_name(filename)
    if name is None:
        return
    runs, markers = cells.setdefault((seed, name.arm), ({}, set()))
    if name.superseded:
        markers.add(name.stamp)
    else:
        runs.setdefault(name.stamp, run)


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
        """Return an uncached S3 client so rotated credentials apply immediately."""
        return s3.fresh_client("s3", self.region)

    def scan(self, model: Optional[str]) -> Cells:
        """List one model's log in a single traversal, the only reader of its key layout.

        Selection happens after the traversal, so every marker shares the runs' snapshot. S3
        listings are untrusted: keys other than ``seed=<int>/`` plus a name that
        ``parse_run_name`` accepts are skipped.

        Returns:
            ``{(seed, info): (runs, marker_stamps)}``; a stray marker gives empty ``runs``.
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

        Lists the whole model, because a narrower prefix misses a ``seed=07`` folder.
        """
        return self.scan(model).get((seed, info), ({}, set()))

    def read(self, key: str, client: Any = None) -> bytes:
        """Return the bytes of one object, through ``client`` when the caller shares one."""
        client = self.client() if client is None else client
        return client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def _write(self, key: str, text: str) -> str:
        self.client().put_object(Bucket=self.bucket, Key=key, Body=text.encode())
        return key

    def write_run(self, model: str, seed: int, info: str, stamp: str, text: str) -> str:
        """Log one run under its stamped key and return the key."""
        return self._write(f"{self.info_prefix(model, seed, info)}{stamp}.yaml", text)

    def write_marker(self, model: str, seed: int, info: str, stamp: str, text: str) -> str:
        """Log the sibling marker that retires run ``stamp`` and return its key."""
        return self._write(
            f"{self.info_prefix(model, seed, info)}{stamp}{S3_SUPERSEDED_SUFFIX}", text
        )
