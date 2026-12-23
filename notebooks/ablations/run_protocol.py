"""Run one study of the Bedrock protocol for one model, as a YAML run file describes it.

``bedrock_trio.ipynb`` runs models sequentially at low concurrency, which is too slow for the full
protocol (2,400 Horn cells per model, some 15 minutes long). Running one study and one model per
process lets models run side by side with independent concurrency, deadlines, and failure limits::

    python notebooks/ablations/run_protocol.py <config.yaml> <run-name>

One file describes an experiment, one entry under ``runs`` per process; ``ProtocolRun`` lists the
keys and their defaults, ``configs/protocol.yaml`` holds the published protocol, and leaving out
the run name lists the runs::

    defaults: {region: us-east-1, deadline: "2026-11-16T10:30:00Z"}   # under every run; optional
    runs:
      gemma-a: {study: horn, model: gemma-4-31b, rep_indices: [0, 2], rows_label: a}
      gemma-b: {study: horn, model: gemma-4-31b, rep_indices: [1], rows_label: b, region: us-east-2}

Each run checks the results bucket, mints a Bedrock token belonging to this process, finds the
reasoning arguments with one small billed request (refusing to proceed if the model does not
reason), and runs the study. Both studies resume from the bucket, so rerunning the same entry
continues after a deadline stop or repeated failures.

Two processes can collect one model's cells concurrently (for example, across two Bedrock regions
without confounding arm with region) by giving each disjoint cells (``rep_indices``) and its own
local rows file (``rows_label``, naming ``horn/<model>--<label>.jsonl``; the rows lock is per
file). Each process pulls bucket rows before choosing cells and pushes only rows the bucket lacks.
A labelled file is a working copy; reports read ``horn/<model>.jsonl``, refreshed from the bucket
by ``bedrock_trio.pull_horn_rows``. The caller keeps cells disjoint; ``run_horn`` prints how many
were already done at start and how many were covered twice at the end. ``ramp_start: K`` caps
in-flight cells at K and doubles every ``ramp_minutes`` (default 30) up to ``concurrency``,
avoiding Bedrock 503 responses when load more than doubles within 30 minutes.

Exit codes: 0 when the run finishes or stops at its deadline; 2 when ``run_horn`` stops after
consecutive failures (``bedrock_trio.HornRunStopped``, usually expired credentials); 1 on any other
error, including anything wrong in the run file.

This module imports without touching AWS or the network.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from smolbench.core.run_config import checked, run_from_argv

# ``bedrock_trio.py`` is not a package: its folder goes on ``sys.path``, as in the notebook
# (running this file does that already; an import of this module from elsewhere does not).
# An already-registered ``bedrock_trio`` is reused, so a caller keeps one shared copy.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import bedrock_trio as bt  # noqa: E402  # pylint: disable=wrong-import-position

LOG = logging.getLogger("run_protocol")

#: Values of unset keys, per study: the protocol, then what ``smoke`` changes (the notebook's
#: ``SMOKE`` values). Horn cells are long and few per second, induction short, hence the
#: two concurrencies.
PROTOCOL = {
    "induction": {"seeds": list(range(30)), "concurrency": 12, "skip_prompt_check": False},
    "horn": {"seeds": list(range(100, 200)), "reps": 3, "arms": list(bt.HORN_ARMS), "concurrency": 24,
             "max_consecutive_failures": 8, "push_every": 200, "ramp_minutes": 30},
}
SMOKE = {"induction": {"seeds": [0, 1]}, "horn": {"seeds": [100, 101], "reps": 1}}
#: The study a key belongs to, for the keys that only one study takes.
ONLY = {"skip_prompt_check": "induction"} | dict.fromkeys(
    ("reps", "arms", "deadline", "max_consecutive_failures", "push_every", "rep_indices", "rows_label",
     "ramp_start", "ramp_minutes"), "horn")
#: Exit codes (see the module docstring).
EXIT_OK, EXIT_ERROR, EXIT_STOPPED = 0, 1, 2


def parse_deadline(value: datetime | str) -> datetime:
    """Parse an ISO 8601 timestamp with a UTC offset (``Z`` accepted).

    Args:
        value: Timestamp such as ``2026-11-16T10:30:00Z``; YAML reads an unquoted one as a
            ``datetime``.

    Returns:
        Timezone-aware instant.

    Raises:
        ValueError: If ``value`` is not an ISO 8601 timestamp or lacks a UTC offset (naive times
            are refused because the host timezone may differ from the operator's).

    Example:
        >>> parse_deadline("2026-11-16T10:30:00Z").isoformat()
        '2026-11-16T10:30:00+00:00'
    """
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        raise ValueError(
            f"bad deadline {value!r}: use ISO 8601 with a UTC offset, such as 2026-11-16T10:30:00Z"
        ) from None
    if when.utcoffset() is None:
        raise ValueError(f"deadline {str(value)!r} has no UTC offset: add Z or an offset such as +00:00")
    return when


def _seeds(value: list[int] | str) -> list[int]:
    """Parse seeds given as a list or as text such as ``0-29``, by the rules of ``bt.parse_seeds``."""
    return bt.parse_seeds(value if isinstance(value, str) else ",".join(map(str, value)))


@dataclass
class ProtocolRun:
    """The keys of one run, checked before anything is billed.

    Keys left out (or null) take the ``PROTOCOL`` value of the study, or the ``SMOKE`` one. The
    model is checked in ``run``. ``bt.run_horn`` repeats the checks of ``rep_indices`` and
    ``ramp_start``, but only after the reasoning probe has been billed.
    """

    study: str = field(metadata=checked(PROTOCOL.__contains__, f"is not one of {', '.join(PROTOCOL)}"))
    #: Roster key (``bt.TRIO``).
    model: str
    #: Replicate seeds (induction) or theory seeds (Horn): a list, or text such as ``0-29``.
    seeds: list[int] | str | None = field(default=None, metadata={"parse": _seeds})
    #: Parallel requests.
    concurrency: Optional[int] = field(default=None, metadata={"parse": bt.positive_int})
    #: Use the smoke seeds, bucket prefix and mirror folder.
    smoke: bool = False
    #: Bedrock region.
    region: str = bt.DEFAULT_REGION
    #: False keeps results local, without the bucket.
    s3: bool = True
    #: Skip the check against the released prompts.
    skip_prompt_check: Optional[bool] = None
    #: Replicates per arm and seed.
    reps: Optional[int] = field(default=None, metadata={"parse": bt.positive_int})
    arms: Optional[list[str]] = field(default=None, metadata=checked(
        lambda arms: arms and set(arms) <= set(bt.HORN_ARMS), f"must name one or more of {', '.join(bt.HORN_ARMS)}"))
    #: No cell starts after this time. Running cells still finish (a long one takes 15 minutes or
    #: more), so set it well before the credentials expire.
    deadline: datetime | str | None = field(default=None, metadata={"parse": parse_deadline})
    #: Stop after this many failed cells in a row; 0 disables.
    max_consecutive_failures: Optional[int] = field(default=None, metadata={"parse": bt.non_negative_int})
    #: New rows per upload.
    push_every: Optional[int] = field(default=None, metadata={"parse": bt.positive_int})
    #: Run only these of ``range(reps)``; a second process takes the others.
    rep_indices: Optional[list[int]] = field(default=None, metadata=checked(
        lambda indices: indices and min(indices) >= 0, "must hold one or more non-negative integers"))
    #: Use the rows file ``horn/<model>--<label>.jsonl``, so that a second process can run at once.
    rows_label: Optional[str] = field(default=None, metadata=checked(
        bt.HORN_LABEL.fullmatch, "must be one or more of A-Za-z0-9._-"))
    #: Cells in flight at the start, doubled every ``ramp_minutes`` up to ``concurrency``.
    ramp_start: Optional[int] = field(default=None, metadata={"parse": bt.positive_int})
    ramp_minutes: Optional[float] = field(default=None, metadata={"parse": bt.positive_float})

    def __post_init__(self) -> None:
        defaults = PROTOCOL[self.study] | (SMOKE[self.study] if self.smoke else {})
        for key, value in list(vars(self).items()):
            if value is None:
                setattr(self, key, defaults.get(key))
            elif ONLY.get(key, self.study) != self.study:
                raise ValueError(f"{key}: applies to {ONLY[key]} runs only")
        if self.rep_indices is not None:
            self.rep_indices = list(dict.fromkeys(self.rep_indices))
            if max(self.rep_indices) >= self.reps:
                raise ValueError(f"rep_indices: {self.rep_indices} must lie in range(reps), that is 0-{self.reps - 1}")
        if self.ramp_start is not None and self.ramp_start > self.concurrency:
            raise ValueError(f"ramp_start: {self.ramp_start} must not exceed concurrency {self.concurrency}")


def _seed_text(seeds: Sequence[int]) -> str:
    """Format consecutive seeds as ``start-end`` and non-consecutive ones as a comma list."""
    if len(seeds) > 1 and list(seeds) == list(range(seeds[0], seeds[0] + len(seeds))):
        return f"{seeds[0]}-{seeds[-1]}"
    return ",".join(map(str, seeds))


def _horn_scope_text(args: ProtocolRun) -> str:
    """Format Horn scoping and ramp options for the start line (always includes ramp status)."""
    text = ""
    if args.rep_indices is not None:
        text += f", rep indices {','.join(map(str, args.rep_indices))}"
    if args.rows_label is not None:
        text += f", rows label {args.rows_label}"
    if args.ramp_start is not None and args.ramp_start < args.concurrency:
        text += f", ramp {args.ramp_start} doubling every {args.ramp_minutes:g} min to {args.concurrency}"
    else:
        text += ", ramp none"
    return text


def _results_location(args: ProtocolRun) -> tuple[Optional[str], Path]:
    """Return ``(s3_uri, results_dir)``, with ``s3_uri`` as ``None`` when ``s3`` is false."""
    s3_uri, results = bt.results_location(args.smoke)
    return s3_uri if args.s3 else None, results


def _prepare(args: ProtocolRun, s3_uri: Optional[str]) -> tuple[bt.BedrockModel, dict]:
    """Authenticate and probe reasoning arguments (notebook cells 3 and 5).

    Checks the bucket when ``s3_uri`` is set, drops any inherited
    ``AWS_BEARER_TOKEN_BEDROCK`` before minting a token for this process, and runs one
    small billed reasoning probe.

    Returns:
        ``(model, reasoning_args)``.

    Raises:
        RuntimeError: If the bucket is unreachable or the model does not reason.
    """
    if s3_uri is not None:
        bt.check_bucket(s3_uri)
        LOG.info("results bucket %s is reachable", s3_uri)
    # A token left in the environment may belong to another session (and expire with it);
    # drop it so that the one used here is minted for this process.
    os.environ.pop("AWS_BEARER_TOKEN_BEDROCK", None)
    bt.mint_token(args.region)
    model = bt.TRIO[args.model]
    LOG.info("%s is %s at %s", model.key, model.bedrock_id, bt.base_url(model, args.region))
    reasoning, probes = bt.pick_reasoning_args(model, args.region)
    LOG.info("reasoning arguments %s (probe: %s)", reasoning, probes[-1])
    return model, reasoning


def _run_induction(args: ProtocolRun, s3_uri: Optional[str], results: Path) -> int:
    """Run the induction study for ``args.model`` (notebook cells 7 and 9)."""
    model, reasoning = _prepare(args, s3_uri)
    if not args.skip_prompt_check:
        run_study = bt.load_run_study()
        related = bt.check_induction_prompts(
            bt.induction_quizzes(0, model.key), bt.released_queries(model.key, 0), run_study.for_model(model.key)
        )
        added = sorted({(r["added_lines"], r["pad_tokens"]) for r in related})
        LOG.info("prompts consistent with the released ICLR prompts; related_intens (added lines, pad tokens): %s",
                 added)
    harness = bt.induction_harness([model], args.seeds, results_dir=results, s3_uri=s3_uri)
    bt.run_induction(harness, model, args.region, reasoning, max_parallel=args.concurrency)
    if s3_uri is not None:
        LOG.info("mirrored %d files to %s", bt.pull_induction(s3_uri, results), results / "induction")
    print(f"== {model.key} induction summary (marks, unreasoned, null scores, empty responses per arm)")
    for (key, arm), counts in sorted(bt.induction_reasoning_report(results).items()):
        if key == model.key:
            print(f"  {arm}: {counts}")
    return EXIT_OK


def _print_horn_summary(
    key: str, results: Path, written: Optional[int], label: Optional[str] = None, s3_uri: Optional[str] = None
) -> None:
    """Print rows written and verdict/finish-reason counts for the process's rows file.

    When ``label`` is set, notes that the file is a working copy and prints the command to
    refresh the main rows file that reports read.
    """
    if written is not None:
        print(f"== {key} horn: {written} rows written by this call")
    path = bt.horn_rows_path(key, results, label)
    if label is not None:
        main = bt.horn_rows_path(key, results)
        if s3_uri is None:
            print(f"  {path} is a working copy of this process; with s3: false nothing links it to {main}")
        else:
            print(
                f"  {path} is a working copy: it holds this process's rows and the bucket's rows as of its start, "
                f"not the other process's later rows, and the reports read {main}.\n"
                f"  Refresh {main} with every row of the bucket (no process may be writing it) by running from "
                f"the repository root:\n"
                f"    python -c \"import sys; sys.path.insert(0, 'notebooks/ablations'); import bedrock_trio as bt; "
                f"print(bt.pull_horn_rows({key!r}, {s3_uri!r}, results_dir=bt.Path({str(results)!r})))\""
            )
    if not path.exists():
        return
    print(f"  counts by (model, arm) over {path}")
    for (model, arm), counts in sorted(bt.horn_breakdown([path]).items()):
        if model == key:
            print(f"  {arm}: {counts}")


def _run_horn(args: ProtocolRun, s3_uri: Optional[str], results: Path) -> int:
    """Run the Horn study for ``args.model`` (notebook cell 11)."""
    model, reasoning = _prepare(args, s3_uri)
    m = bt.horn_m(model.key)
    rung = bt.render_horn_rung(m, args.seeds, rungs_dir=bt.RUNGS_DIR, arms=args.arms)
    try:
        rows = bt.run_horn(
            model, args.region, reasoning, rung, args.seeds, args.reps,
            concurrency=args.concurrency, out=bt.horn_rows_path(model.key, results, args.rows_label),
            arms=args.arms, s3_uri=s3_uri, push_every=args.push_every,
            deadline=args.deadline, max_consecutive_failures=args.max_consecutive_failures,
            rep_indices=args.rep_indices, ramp_start=args.ramp_start, ramp_minutes=args.ramp_minutes,
        )
    except bt.HornRunStopped as err:
        # The rows are on disk and pushed; the run is continued by running its entry again.
        LOG.error("stopped: %s", err)
        _print_horn_summary(model.key, results, None, args.rows_label, s3_uri)
        return EXIT_STOPPED
    _print_horn_summary(model.key, results, len(rows), args.rows_label, s3_uri)
    return EXIT_OK


def run(args: ProtocolRun) -> int:
    """Run the selected study and return the exit code.

    Args:
        args: The run, checked and with its defaults filled in.

    Returns:
        0 on completion or passed deadline, 2 on ``HornRunStopped``, or 1 on any other error
        (unknown model, unreachable bucket, unreasoning model, etc.).
    """
    if args.model not in bt.TRIO:
        print(f"unknown model {args.model!r}: choose one of {', '.join(bt.TRIO)}", file=sys.stderr)
        return EXIT_ERROR
    s3_uri, results = _results_location(args)
    arms = args.arms if args.study == "horn" else bt.INDUCTION_ARMS
    print(
        f"{args.model} {args.study}: seeds {_seed_text(args.seeds)}"
        + (f" x {args.reps} reps" if args.study == "horn" else "")
        + f", arms {' '.join(arms)}, concurrency {args.concurrency}, results {s3_uri or results}"
        + (f" (mirror {results})" if s3_uri else "")
        + f", deadline {args.deadline.isoformat() if args.deadline else 'none'}"
        + (_horn_scope_text(args) if args.study == "horn" else "")
    )
    # Design: a deadline already past is answered before authenticating, so that a late
    # start costs neither a token nor the (billed) reasoning probe.
    if args.deadline is not None and bt.utcnow() >= args.deadline:
        print(f"{args.model}: the deadline has passed; nothing started")
        return EXIT_OK
    try:
        if args.study == "induction":
            return _run_induction(args, s3_uri, results)
        return _run_horn(args, s3_uri, results)
    except Exception as err:  # pylint: disable=broad-exception-caught
        LOG.error("%s %s failed: %s: %s", args.model, args.study, type(err).__name__, err, exc_info=True)
        return EXIT_ERROR


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the command-line entry point.

    Args:
        argv: ``<config.yaml> <run-name>``; defaults to ``sys.argv[1:]``.

    Returns:
        Exit code as documented in the module docstring. Errors in the run file raise
        ``SystemExit`` with code 1.
    """
    args = run_from_argv(ProtocolRun, argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
