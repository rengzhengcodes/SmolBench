"""Run one study of the Bedrock protocol for one model from the command line.

``bedrock_trio.ipynb`` runs models sequentially at low concurrency, which is too slow for the full
protocol (2,400 Horn cells per model, some 15 minutes long). Running one study and one model per
process lets models run side by side with independent concurrency, deadlines, and failure limits::

    python notebooks/ablations/run_protocol.py induction --model <key> [--seeds 0-29]
        [--concurrency 12] [--smoke] [--region us-east-1] [--no-s3] [--skip-prompt-check]
    python notebooks/ablations/run_protocol.py horn --model <key> [--seeds 100-199] [--reps 3]
        [--arms lem pad ...] [--concurrency 24] [--deadline 2026-11-16T10:30:00Z]
        [--max-consecutive-failures 8] [--push-every 200] [--smoke] [--region us-east-1]
        [--no-s3] [--rep-indices 0,2] [--rows-label LABEL] [--ramp-start K [--ramp-minutes 30]]

Each run checks the results bucket, mints a Bedrock token belonging to this process, finds the
reasoning arguments with one small billed request (refusing to proceed if the model does not
reason), and runs the study. Both studies resume from the bucket, so rerunning the same command
continues after a deadline stop or repeated failures.

Two processes can collect one model's cells concurrently (for example, across two Bedrock regions
without confounding arm with region) by giving each disjoint cells (``--rep-indices``) and its own
local rows file (``--rows-label``, naming ``horn/<model>--<label>.jsonl``; the rows lock is per
file). Each process pulls bucket rows before choosing cells and pushes only rows the bucket lacks.
A labelled file is a working copy; reports read ``horn/<model>.jsonl``, refreshed from the bucket
by ``bedrock_trio.pull_horn_rows``. The caller keeps cells disjoint; ``run_horn`` prints how many
were already done at start and how many were covered twice at the end. ``--ramp-start K`` caps
in-flight cells at K and doubles every ``--ramp-minutes`` (default 30) up to ``--concurrency``,
avoiding Bedrock 503 responses when load more than doubles within 30 minutes.

Exit codes: 0 when the run finishes or stops at its deadline; 2 when ``run_horn`` stops after
consecutive failures (``bedrock_trio.HornRunStopped``, usually expired credentials); 1 on any other
error, including unparseable command-line arguments.

This module imports without touching AWS or the network.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import NoReturn, Optional, Sequence

# ``bedrock_trio.py`` is not a package: its folder goes on ``sys.path``, as in the notebook
# (running this file does that already; an import of this module from elsewhere does not).
# An already-registered ``bedrock_trio`` is reused, so a caller keeps one shared copy.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import bedrock_trio as bt  # noqa: E402  # pylint: disable=wrong-import-position

LOG = logging.getLogger("run_protocol")

#: The protocol: induction replicate seeds 0-29; Horn theory seeds 100-199, 3 replicates.
PROTOCOL_INDUCTION_SEEDS = tuple(range(30))
PROTOCOL_HORN_SEEDS = tuple(range(100, 200))
PROTOCOL_HORN_REPS = 3
#: The notebook's smoke values (``SMOKE`` in its config cell).
SMOKE_INDUCTION_SEEDS = (0, 1)
SMOKE_HORN_SEEDS = (100, 101)
SMOKE_HORN_REPS = 1
#: Parallel requests per process; Horn cells are long and few per second, induction short.
DEFAULT_INDUCTION_CONCURRENCY = 12
DEFAULT_HORN_CONCURRENCY = 24
#: Exit codes (see the module docstring).
EXIT_OK, EXIT_ERROR, EXIT_STOPPED = 0, 1, 2


def parse_deadline(text: str) -> datetime:
    """Parse an ISO 8601 timestamp with a UTC offset (``Z`` accepted).

    Args:
        text: Timestamp string such as ``2026-11-16T10:30:00Z`` or ``2026-11-16T11:30:00+01:00``.

    Returns:
        Timezone-aware instant.

    Raises:
        argparse.ArgumentTypeError: If ``text`` is not an ISO 8601 timestamp or lacks a UTC
            offset (naive times are refused because the host timezone may differ from the
            operator's).

    Example:
        >>> parse_deadline("2026-11-16T10:30:00Z").isoformat()
        '2026-11-16T10:30:00+00:00'
    """
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"bad deadline {text!r}: use ISO 8601 with a UTC offset, such as 2026-11-16T10:30:00Z"
        ) from None
    if when.utcoffset() is None:
        raise argparse.ArgumentTypeError(
            f"deadline {text!r} has no UTC offset: add Z or an offset such as +00:00"
        )
    return when


def _index_list(text: str) -> list[int]:
    """Parse a comma-separated list of non-negative integers, deduplicating in order.

    Raises:
        argparse.ArgumentTypeError: If any item is not a non-negative integer or the list is empty.

    Examples:
        >>> _index_list("0,2")
        [0, 2]
        >>> _index_list("1,1")
        [1]
    """
    items = [item.strip() for item in text.split(",")]
    if not all(item.isascii() and item.isdigit() for item in items):
        raise argparse.ArgumentTypeError(f"bad index list {text!r}: use non-negative integers such as 0,2")
    return list(dict.fromkeys(int(item) for item in items))


def _rows_label(text: str) -> str:
    """Validate a rows-file label containing only ``A-Za-z0-9._-`` (used in filenames)."""
    if not bt.HORN_LABEL.fullmatch(text):
        raise argparse.ArgumentTypeError(f"bad label {text!r}: use only A-Za-z0-9._- (at least one character)")
    return text


class _Parser(argparse.ArgumentParser):
    """ArgumentParser subclass whose usage errors exit with code 1 instead of 2.

    Exit code 2 is reserved for ``run_horn`` stopping after consecutive failures so wrappers
    retrying on expired credentials do not confuse a mistyped option with a stopped run.
    """

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_ERROR, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser with ``induction`` and ``horn`` subcommands.

    Unset seeds, reps, and arms stay ``None`` until ``resolve_defaults`` fills them from
    the protocol or smoke values.
    """
    parser = _Parser(description=__doc__.split("\n\n", maxsplit=1)[0])
    sub = parser.add_subparsers(dest="study", required=True, parser_class=_Parser)

    def common(p: argparse.ArgumentParser, concurrency: int, seeds_help: str) -> None:
        # The model key is checked in ``run`` (against ``bt.TRIO``), not with ``choices``,
        # so that an unknown key exits 1 with the roster in the message.
        p.add_argument("--model", required=True, help=f"roster key: one of {', '.join(bt.TRIO)}")
        p.add_argument("--seeds", type=bt.parse_seeds, default=None, help=seeds_help)
        p.add_argument("--concurrency", type=bt.positive_int, default=concurrency, help="parallel requests (default %(default)s)")
        p.add_argument("--smoke", action="store_true", help="smoke seeds, bucket prefix and mirror folder")
        p.add_argument("--region", default=bt.DEFAULT_REGION, help="Bedrock region (default %(default)s)")
        p.add_argument("--no-s3", action="store_true", help="keep results local; no bucket")

    ind = sub.add_parser("induction", help="periodic induction study")
    common(ind, DEFAULT_INDUCTION_CONCURRENCY, "replicate seeds, e.g. 0-29 (default; smoke: 0-1)")
    ind.add_argument("--skip-prompt-check", action="store_true", help="skip the check against the released prompts")

    horn = sub.add_parser("horn", help="Horn-rule deduction study")
    common(horn, DEFAULT_HORN_CONCURRENCY, "theory seeds, e.g. 100-199 (default; smoke: 100-101)")
    horn.add_argument("--reps", type=bt.positive_int, default=None, help="replicates per arm and seed (default 3; smoke: 1)")
    horn.add_argument("--arms", nargs="+", choices=bt.HORN_ARMS, default=None, metavar="ARM",
                      help=f"arms to run (default: all of {', '.join(bt.HORN_ARMS)})")
    horn.add_argument("--deadline", type=parse_deadline, default=None,
                      help="ISO 8601 time with an offset; no cell starts after it. Running cells "
                           "still finish (a long one takes 15 minutes or more), so set it well "
                           "before the credentials expire")
    horn.add_argument("--max-consecutive-failures", type=bt.non_negative_int, default=8,
                      help="stop after this many failed cells in a row; 0 disables (default %(default)s)")
    horn.add_argument("--push-every", type=bt.positive_int, default=200, help="new rows per upload (default %(default)s)")
    horn.add_argument("--rep-indices", type=_index_list, default=None, metavar="I,J",
                      help="run only these replicate indices, e.g. 0,2 (default: all of range(reps)); "
                           "a second process takes the others")
    horn.add_argument("--rows-label", type=_rows_label, default=None, metavar="LABEL",
                      help="use the local rows file horn/<model>--LABEL.jsonl so that a second process of "
                           "this model can run at once (only A-Za-z0-9._-)")
    horn.add_argument("--ramp-start", type=bt.positive_int, default=None, metavar="K",
                      help="start with at most K cells in flight and double that every --ramp-minutes "
                           "up to --concurrency (default: no ramp)")
    horn.add_argument("--ramp-minutes", type=bt.positive_float, default=30, metavar="M",
                      help="minutes between doublings with --ramp-start (default %(default)s)")
    return parser


def resolve_defaults(args: argparse.Namespace) -> argparse.Namespace:
    """Mutate and return ``args`` with unset seeds, reps, and arms filled from defaults."""
    if args.seeds is None:
        if args.study == "induction":
            args.seeds = list(SMOKE_INDUCTION_SEEDS if args.smoke else PROTOCOL_INDUCTION_SEEDS)
        else:
            args.seeds = list(SMOKE_HORN_SEEDS if args.smoke else PROTOCOL_HORN_SEEDS)
    if args.study == "horn":
        if args.reps is None:
            args.reps = SMOKE_HORN_REPS if args.smoke else PROTOCOL_HORN_REPS
        if args.arms is None:
            args.arms = list(bt.HORN_ARMS)
    return args


def check_horn_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Validate cross-dependent Horn flags before the billed reasoning probe runs.

    ``--rep-indices`` is checked against ``--reps`` and ``--ramp-start`` against
    ``--concurrency`` once ``resolve_defaults`` has run. ``bt.run_horn`` repeats these
    checks, but only after the reasoning probe has been billed.
    """
    if args.study != "horn":
        return
    if args.rep_indices is not None and max(args.rep_indices) >= args.reps:
        parser.error(f"--rep-indices {args.rep_indices} must lie in range(--reps), that is 0-{args.reps - 1}")
    if args.ramp_start is not None and args.ramp_start > args.concurrency:
        parser.error(f"--ramp-start {args.ramp_start} must not exceed --concurrency {args.concurrency}")


def _seed_text(seeds: Sequence[int]) -> str:
    """Format consecutive seeds as ``start-end`` and non-consecutive ones as a comma list."""
    if len(seeds) > 1 and list(seeds) == list(range(seeds[0], seeds[0] + len(seeds))):
        return f"{seeds[0]}-{seeds[-1]}"
    return ",".join(map(str, seeds))


def _horn_scope_text(args: argparse.Namespace) -> str:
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


def _results_location(args: argparse.Namespace) -> tuple[Optional[str], Path]:
    """Return ``(s3_uri, results_dir)``, with ``s3_uri`` as ``None`` when ``--no-s3`` is set."""
    s3_uri, results = bt.results_location(args.smoke)
    return None if args.no_s3 else s3_uri, results


def _prepare(args: argparse.Namespace, s3_uri: Optional[str]) -> tuple[bt.BedrockModel, dict]:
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


def _run_induction(args: argparse.Namespace, s3_uri: Optional[str], results: Path) -> int:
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
            print(f"  {path} is a working copy of this process; with --no-s3 nothing links it to {main}")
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


def _run_horn(args: argparse.Namespace, s3_uri: Optional[str], results: Path) -> int:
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
        # The rows are on disk and pushed; the run is continued by running the command again.
        LOG.error("stopped: %s", err)
        _print_horn_summary(model.key, results, None, args.rows_label, s3_uri)
        return EXIT_STOPPED
    _print_horn_summary(model.key, results, len(rows), args.rows_label, s3_uri)
    return EXIT_OK


def run(args: argparse.Namespace) -> int:
    """Run the selected study and return the exit code.

    Args:
        args: Parsed and defaulted arguments from ``build_parser`` and ``resolve_defaults``.

    Returns:
        0 on completion or passed deadline, 2 on ``HornRunStopped``, or 1 on any other error
        (unknown model, unreachable bucket, unreasoning model, etc.).
    """
    if args.model not in bt.TRIO:
        print(f"unknown model {args.model!r}: choose one of {', '.join(bt.TRIO)}", file=sys.stderr)
        return EXIT_ERROR
    s3_uri, results = _results_location(args)
    deadline = getattr(args, "deadline", None)
    arms = args.arms if args.study == "horn" else bt.INDUCTION_ARMS
    print(
        f"{args.model} {args.study}: seeds {_seed_text(args.seeds)}"
        + (f" x {args.reps} reps" if args.study == "horn" else "")
        + f", arms {' '.join(arms)}, concurrency {args.concurrency}, results {s3_uri or results}"
        + (f" (mirror {results})" if s3_uri else "")
        + f", deadline {deadline.isoformat() if deadline else 'none'}"
        + (_horn_scope_text(args) if args.study == "horn" else "")
    )
    # Design: a deadline already past is answered before authenticating, so that a late
    # start costs neither a token nor the (billed) reasoning probe.
    if deadline is not None and bt.utcnow() >= deadline:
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
        argv: Arguments after the program name; defaults to ``sys.argv[1:]``.

    Returns:
        Exit code as documented in the module docstring. Usage errors raise ``SystemExit(1)``.
    """
    parser = build_parser()
    args = resolve_defaults(parser.parse_args(argv))
    check_horn_args(parser, args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
