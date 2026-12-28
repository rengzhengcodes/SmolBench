"""Run one study of the Bedrock protocol for one model, from a YAML run file.

    python notebooks/ablations/run_protocol.py <config.yaml> <run-name>

``bedrock_trio.ipynb`` runs models sequentially at low concurrency, which is too
slow for the full protocol (2,400 Horn cells per model, some 15 minutes long).
Here one process runs one study of one model, with its own concurrency, deadline
and failure limit. ``InductionRun`` and ``HornRun`` list the keys and their
defaults, ``configs/protocol.yaml`` holds the published protocol, and leaving
out the run name lists the runs.

Each run checks the results bucket, mints a Bedrock token belonging to this
process, finds the reasoning arguments with one small billed request (refusing
to proceed if the model does not reason), and runs the study. Both studies
resume from the bucket, so rerunning the same entry continues after a deadline
stop or repeated failures.

Run each entry in one process at a time: two would collect, and bill, the same
cells.

Exit codes: 0 when the run finishes or stops at its deadline; 2 when
``run_horn`` stops after consecutive failures (``bedrock_trio.HornRunStopped``,
usually expired credentials); 1 on any other error, including anything wrong in
the run file.

This module imports without touching AWS or the network.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Optional, Union

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from smolbench.experiments.run_config import (
    RunModel,
    Seeds,
    run_from_argv,
)

# An already-registered ``bedrock_trio`` is reused, so a caller keeps one
# shared copy.
import bedrock_trio as bt

LOG = logging.getLogger("run_protocol")

#: Exit codes (see the module docstring).
EXIT_OK, EXIT_ERROR, EXIT_STOPPED = 0, 1, 2


#: An instant with a UTC offset (a naive one is refused, as the host timezone
#: may differ from the operator's). YAML reads an unquoted timestamp as a
#: ``datetime`` and a quoted one as text.
Deadline = Annotated[
    AwareDatetime,
    BeforeValidator(
        lambda v: datetime.fromisoformat(v) if isinstance(v, str) else v
    ),
]


class _Run(RunModel):
    """The keys both studies take; ``run`` checks the model."""

    #: Values that ``smoke`` gives to keys left out (the notebook's ``SMOKE``
    #: values).
    SMOKE: ClassVar[dict[str, Any]]

    #: Roster key (``bt.TRIO``).
    model: str
    #: Use the smoke seeds, bucket prefix and mirror folder.
    smoke: bool = False
    #: Bedrock region.
    region: str = bt.DEFAULT_REGION

    @model_validator(mode="before")
    @classmethod
    def _fill(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Apply ``SMOKE`` to a smoke run."""
        return (cls.SMOKE if data.get("smoke") is True else {}) | dict(data)


class InductionRun(_Run):
    """The keys of an induction run; the defaults are the protocol."""

    SMOKE = {"seeds": [0, 1]}

    study: Literal["induction"]
    #: Replicate seeds.
    seeds: Seeds = list(range(30))
    #: Parallel requests (many short ones, unlike Horn).
    concurrency: PositiveInt = 12
    #: Skip the check against the released prompts.
    skip_prompt_check: bool = False


class HornRun(_Run):
    """The keys of a Horn run; the defaults are the protocol."""

    SMOKE = {"seeds": [100, 101], "reps": 1}

    study: Literal["horn"]
    #: Theory seeds.
    seeds: Seeds = list(range(100, 200))
    #: Parallel requests.
    concurrency: PositiveInt = 24
    #: Replicates per arm and seed.
    reps: PositiveInt = 3
    arms: list[Literal[bt.HORN_ARMS]] = Field(list(bt.HORN_ARMS), min_length=1)
    #: No cell starts after this time. Running cells still finish (a long one
    #: takes 15 minutes or more), so set it well before the credentials expire.
    deadline: Optional[Deadline] = None
    #: Stop after this many failed cells in a row; 0 disables.
    max_consecutive_failures: NonNegativeInt = 8
    #: New rows per upload.
    push_every: PositiveInt = 200


#: The schema of one run; ``study`` selects the model.
ProtocolRun = Annotated[
    Union[InductionRun, HornRun], Field(discriminator="study")
]


def _seed_text(seeds: Sequence[int]) -> str:
    """Format consecutive seeds as ``start-end``, others as a comma list."""
    if len(seeds) > 1 and list(seeds) == list(
        range(seeds[0], seeds[0] + len(seeds))
    ):
        return f"{seeds[0]}-{seeds[-1]}"
    return ",".join(map(str, seeds))


def _prepare(args: ProtocolRun, s3_uri: str) -> tuple[bt.BedrockModel, dict]:
    """Authenticate and probe reasoning arguments (notebook cells 3 and 5).

    Checks the bucket, drops an inherited ``AWS_BEARER_TOKEN_BEDROCK`` before it
    mints a token for this process, and runs one small billed probe.

    Returns:
        ``(model, reasoning_args)``.

    Raises:
        RuntimeError: If the bucket is unreachable or the model does not reason.
        requests.exceptions.RequestException: If the reasoning probe fails.
    """
    bt.check_bucket(s3_uri)
    LOG.info("results bucket %s is reachable", s3_uri)
    # A token left in the environment may belong to another session (and expire
    # with it); drop it so that the one used here is minted for this process.
    os.environ.pop("AWS_BEARER_TOKEN_BEDROCK", None)
    bt.mint_token(args.region)
    model = bt.TRIO[args.model]
    LOG.info(
        "%s is %s at %s",
        model.key,
        model.bedrock_id,
        bt.base_url(model, args.region),
    )
    reasoning, probes = bt.pick_reasoning_args(model, args.region)
    LOG.info("reasoning arguments %s (probe: %s)", reasoning, probes[-1])
    return model, reasoning


def _run_induction(args: InductionRun, s3_uri: str, results: Path) -> int:
    """Run the induction study for ``args.model`` (notebook cells 7 and 9)."""
    model, reasoning = _prepare(args, s3_uri)
    if not args.skip_prompt_check:
        run_study = bt.load_run_study()
        related = bt.check_induction_prompts(
            bt.induction_quizzes(0, model.key),
            bt.released_queries(model.key, 0),
            run_study.for_model(model.key),
        )
        added = sorted({(r["added_lines"], r["pad_tokens"]) for r in related})
        LOG.info(
            "prompts consistent with the released ICLR prompts; "
            "related_intens (added lines, pad tokens): %s",
            added,
        )
    harness = bt.induction_harness([model], args.seeds, s3_uri)
    bt.run_induction(
        harness, model, args.region, reasoning, max_parallel=args.concurrency
    )
    LOG.info(
        "mirrored %d files to %s",
        bt.pull_induction(s3_uri, results),
        results / "induction",
    )
    print(
        f"== {model.key} induction summary (marks, unreasoned, null scores, "
        "empty responses per arm)"
    )
    for (key, arm), counts in sorted(
        bt.induction_reasoning_report(results).items()
    ):
        if key == model.key:
            print(f"  {arm}: {counts}")
    return EXIT_OK


def _print_horn_summary(key: str, results: Path) -> None:
    """Print verdict and finish-reason counts for the model's rows file."""
    path = bt.horn_rows_path(key, results)
    if not path.exists():
        return
    print(f"  counts by (model, arm) over {path}")
    for (model, arm), counts in sorted(bt.horn_breakdown([path]).items()):
        if model == key:
            print(f"  {arm}: {counts}")


def _run_horn(args: HornRun, s3_uri: str, results: Path) -> int:
    """Run the Horn study for ``args.model`` (notebook cell 11)."""
    model, reasoning = _prepare(args, s3_uri)
    m = bt.horn_m(model.key)
    rung = bt.render_horn_rung(
        m, args.seeds, rungs_dir=bt.RUNGS_DIR, arms=args.arms
    )
    try:
        rows = bt.run_horn(
            model,
            args.region,
            reasoning,
            rung,
            args.seeds,
            args.reps,
            concurrency=args.concurrency,
            out=bt.horn_rows_path(model.key, results),
            arms=args.arms,
            s3_uri=s3_uri,
            push_every=args.push_every,
            deadline=args.deadline,
            max_consecutive_failures=args.max_consecutive_failures,
        )
    except bt.HornRunStopped as err:
        # The rows are on disk and pushed; the run is continued by running its
        # entry again.
        LOG.error("stopped: %s", err)
        _print_horn_summary(args.model, results)
        return EXIT_STOPPED
    print(f"== {model.key} horn: {len(rows)} rows written by this call")
    _print_horn_summary(args.model, results)
    return EXIT_OK


def run(args: ProtocolRun) -> int:
    """Run the selected study; the exit codes are in the module docstring."""
    if args.model not in bt.TRIO:
        print(
            f"unknown model {args.model!r}: choose one of {", ".join(bt.TRIO)}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    s3_uri, results = bt.results_location(args.smoke)
    arms, deadline = (
        (args.arms, args.deadline)
        if args.study == "horn"
        else (bt.INDUCTION_ARMS, None)
    )
    print(
        f"{args.model} {args.study}: seeds {_seed_text(args.seeds)}"
        + (f" x {args.reps} reps" if args.study == "horn" else "")
        + f", arms {" ".join(arms)}, concurrency {args.concurrency}, "
        f"results {s3_uri} (mirror {results})"
        f", deadline {deadline.isoformat() if deadline else "none"}"
    )
    # Design: a deadline already past is answered before authenticating, so
    # that a late start costs neither a token nor the (billed) reasoning probe.
    if deadline is not None and bt.utcnow() >= deadline:
        print(f"{args.model}: the deadline has passed; nothing started")
        return EXIT_OK
    try:
        if args.study == "induction":
            return _run_induction(args, s3_uri, results)
        return _run_horn(args, s3_uri, results)
    # Any failure is logged with its traceback and becomes the documented exit
    # code.
    except Exception as err:  # pylint: disable=broad-exception-caught
        LOG.error(
            "%s %s failed: %s: %s",
            args.model,
            args.study,
            type(err).__name__,
            err,
            exc_info=True,
        )
        return EXIT_ERROR


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the command-line entry point and return the exit code.

    An error in the run file raises ``SystemExit`` with code 1.
    """
    args = run_from_argv(ProtocolRun, argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
