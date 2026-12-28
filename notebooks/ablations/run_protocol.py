"""Run one study of the Bedrock protocol for one model, from a YAML run file.

    python notebooks/ablations/run_protocol.py <config.yaml> <run-name>

One process runs one study of one model, with its own concurrency, deadline and
failure limit: the full protocol is 2,400 Horn cells per model, some 15 minutes
long. ``InductionRun`` and ``HornRun`` list the keys and their defaults,
``configs/protocol.yaml`` holds the published protocol, and leaving out the run
name lists the runs.

Each run checks the results bucket, mints a Bedrock token belonging to this
process, finds the reasoning arguments with one small billed request (refusing
to proceed if the model does not reason), stores the record of that probe in the
bucket, and runs the study. Both studies resume from the bucket, so rerunning
the same entry continues after a deadline stop or repeated failures. A run whose
stored answers include one without reasoning ends in an error.

``study: report`` (``ReportRun``) sends no request to a model: it mirrors both
studies of all three models from the bucket, prints their counts next to the
published Bedrock Horn cells, and makes the same reasoning check.

Run each entry in one process at a time: two would collect, and bill, the same
cells.

Exit codes: 0 when the run finishes or stops at its deadline; 2 when
``run_horn`` stops after consecutive failures (``bedrock_trio.HornRunStopped``,
usually expired credentials); 1 on any other error, including an answer without
reasoning and anything wrong in the run file.

This module imports without touching AWS or the network.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Optional, Union

import requests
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
from smolbench.io.results_store import format_run_ts
from smolbench.serving import bedrock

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

    #: Values that ``smoke`` gives to keys left out.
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


class ReportRun(RunModel):
    """The keys of a report over what the bucket holds."""

    study: Literal["report"]
    #: Report the smoke runs, not the protocol runs.
    smoke: bool = False


#: The schema of one run; ``study`` selects the model.
ProtocolRun = Annotated[
    Union[InductionRun, HornRun, ReportRun], Field(discriminator="study")
]


def _seed_text(seeds: Sequence[int]) -> str:
    """Format consecutive seeds as ``start-end``, others as a comma list."""
    if len(seeds) > 1 and list(seeds) == list(
        range(seeds[0], seeds[0] + len(seeds))
    ):
        return f"{seeds[0]}-{seeds[-1]}"
    return ",".join(map(str, seeds))


def _warn_if_unlisted(model: bt.BedrockModel, region: str) -> None:
    """Warn when ``GET /models`` does not list the model, or fails.

    Neither is an error: the listing is not the serving path, and the reasoning
    probe that follows fails if the model cannot be called.
    """
    try:
        listing = bedrock.list_mantle_models(region, model.base_path)
    except (requests.exceptions.RequestException, RuntimeError) as err:
        LOG.warning("GET %s/models failed: %s", model.base_path, err)
    else:
        bt.resolve_ids(listing, {model.key: model})


def _prepare(
    args: Union[InductionRun, HornRun], s3_uri: str, results: Path
) -> tuple[bt.BedrockModel, dict]:
    """Authenticate, probe the reasoning arguments and store the probe record.

    Checks the bucket, drops an inherited ``AWS_BEARER_TOKEN_BEDROCK`` before it
    mints a token for this process, and runs one small billed probe. The record
    (model id, accepted fields, every probe made) is written to
    ``<results>/probes/probes--<stamp>.json`` and uploaded under the same name;
    the stamp moves on one second at a time while its name is taken.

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
    _warn_if_unlisted(model, args.region)
    reasoning, probes = bt.pick_reasoning_args(model, args.region)
    LOG.info("reasoning arguments %s (probe: %s)", reasoning, probes[-1])
    record = {
        "region": args.region,
        "ids": {model.key: model.bedrock_id},
        "reasoning_args": {model.key: reasoning},
        "probes": {model.key: probes},
    }
    (results / "probes").mkdir(parents=True, exist_ok=True)
    when = bt.utcnow()
    while True:
        name = f"probes/probes--{format_run_ts(when)}.json"
        path = results / name
        # The probe is billed by now, so a taken name must not end the run.
        try:
            with path.open("x", encoding="utf-8") as fh:
                fh.write(json.dumps(record, indent=2) + "\n")
            try:
                key = bt.push_file(path, s3_uri, name)
                break
            except FileExistsError:
                # The bucket holds another run's record under this name.
                path.unlink()
                raise
        except FileExistsError:
            when += timedelta(seconds=1)
    LOG.info("probe record uploaded to %s", key)
    return model, reasoning


#: What ``bt.induction_reasoning_report`` and ``bt.horn_breakdown`` return.
_Counts = Mapping[tuple[str, str], Mapping[str, int]]


def _print_counts(title: str, counts: _Counts) -> None:
    """Print one line of counts per model and arm."""
    print(title)
    for (model, arm), c in sorted(counts.items()):
        print(f"  {model} {arm}: {c}")


def _refuse_unreasoned(counts: _Counts) -> None:
    """Raise ``RuntimeError`` if any answer came back without reasoning."""
    unreasoned = {
        f"{model} {arm}": c["unreasoned"]
        for (model, arm), c in sorted(counts.items())
        if c.get("unreasoned")
    }
    if unreasoned:
        raise RuntimeError(f"answers without reasoning: {unreasoned}")


def _run_induction(args: InductionRun, s3_uri: str, results: Path) -> int:
    """Check the prompts and run the induction study for ``args.model``."""
    model, reasoning = _prepare(args, s3_uri, results)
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
    counts = {
        cell: c
        for cell, c in bt.induction_reasoning_report(results).items()
        if cell[0] == model.key
    }
    _print_counts("== induction counts by (model, arm)", counts)
    _refuse_unreasoned(counts)
    return EXIT_OK


def _summarize_horn(key: str, results: Path) -> None:
    """Print the counts of the model's rows file, then check its reasoning."""
    path = bt.horn_rows_path(key, results)
    counts = bt.horn_breakdown([path])
    _print_counts(f"== horn counts by (model, arm) over {path}", counts)
    _refuse_unreasoned(counts)


def _run_horn(args: HornRun, s3_uri: str, results: Path) -> int:
    """Render the rung and run the Horn study for ``args.model``."""
    model, reasoning = _prepare(args, s3_uri, results)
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
        # entry again. An unreasoned answer raises here and wins over that code:
        # running again would not repair it.
        LOG.error("stopped: %s", err)
        _summarize_horn(model.key, results)
        return EXIT_STOPPED
    print(f"== {model.key} horn: {len(rows)} rows written by this call")
    _summarize_horn(model.key, results)
    return EXIT_OK


def _print_published_horn() -> None:
    """Print the pass rates and answer lengths of the published Bedrock cells.

    Gemma 4 31B ran on vLLM at ICLR and has no row.
    """
    print(
        "== published Bedrock Horn cells (Converse API, us-east-2, unseeded, "
        "same output budget)"
    )
    published = bt.horn_reference(list(bt.TRIO))
    for key, arm in sorted(
        published, key=lambda cell: (cell[0], bt.HORN_ARMS.index(cell[1]))
    ):
        v = published[key, arm]
        print(
            f"  {key} m{v["m"]} {arm}: pass {v["pass"]:.1f}% of {v["cells"]}, "
            f"completion tokens median {v["tokens_median"]}, "
            f"longest {v["tokens_max"]}"
        )


def _run_report(args: ReportRun, s3_uri: str, results: Path) -> int:
    """Mirror both studies of every model and report over the mirror."""
    del args  # Unused: ``smoke`` already chose ``s3_uri`` and ``results``.
    bt.check_bucket(s3_uri)
    print(
        f"induction: {bt.pull_induction(s3_uri, results)} files written to "
        f"{results / "induction"}"
    )
    paths = [bt.horn_rows_path(key, results) for key in bt.TRIO]
    for key, path in zip(bt.TRIO, paths, strict=True):
        # The pull appends to the file, so it must not meet a run that does. The
        # lock needs the file, so a model without rows is left with an empty
        # one: removing it could take it from a run that has just opened it.
        fh = bt.sweep.lock_rows(path)
        if fh is None:
            raise RuntimeError(f"{path} is locked: a Horn run is writing it")
        with fh:
            added = bt.pull_horn_rows(key, s3_uri, out=path)
        print(f"horn {key}: {added} rows added to {path}")
    induction = bt.induction_reasoning_report(results)
    horn = bt.horn_breakdown(paths)
    _print_counts("== induction counts by (model, arm)", induction)
    _print_counts("== horn counts by (model, arm)", horn)
    _print_published_horn()
    # No arm name is in both studies, so no entry is lost.
    _refuse_unreasoned({**induction, **horn})
    return EXIT_OK


def _announce(
    args: Union[InductionRun, HornRun], s3_uri: str, results: Path
) -> None:
    """Print the scope of a study run."""
    horn = args.study == "horn"
    deadline = args.deadline if horn else None
    print(
        f"{args.model} {args.study}: seeds {_seed_text(args.seeds)}"
        + (f" x {args.reps} reps" if horn else "")
        + f", arms {" ".join(args.arms if horn else bt.INDUCTION_ARMS)}, "
        f"concurrency {args.concurrency}, results {s3_uri} (mirror {results}), "
        f"deadline {deadline.isoformat() if deadline else "none"}"
    )


_STUDIES = {
    "induction": _run_induction,
    "horn": _run_horn,
    "report": _run_report,
}


def run(args: ProtocolRun) -> int:
    """Run the selected study; the exit codes are in the module docstring."""
    s3_uri, results = bt.results_location(args.smoke)
    name = args.study
    if args.study != "report":
        name = f"{args.model} {args.study}"
        if args.model not in bt.TRIO:
            print(
                f"unknown model {args.model!r}: choose one of "
                f"{", ".join(bt.TRIO)}",
                file=sys.stderr,
            )
            return EXIT_ERROR
        _announce(args, s3_uri, results)
    # Design: a deadline already past is answered before authenticating, so
    # that a late start costs neither a token nor the (billed) reasoning probe.
    if (
        args.study == "horn"
        and args.deadline is not None
        and bt.utcnow() >= args.deadline
    ):
        print(f"{args.model}: the deadline has passed; nothing started")
        return EXIT_OK
    try:
        return _STUDIES[args.study](args, s3_uri, results)
    # Any failure is logged with its traceback and becomes the documented exit
    # code.
    except Exception as err:  # pylint: disable=broad-exception-caught
        LOG.error(
            "%s failed: %s: %s", name, type(err).__name__, err, exc_info=True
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
