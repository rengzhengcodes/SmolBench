"""Command-line runner of the attention replay: one model per process.

    python notebooks/ablations/run_attention.py --model gemma-4-31b --smoke            # plan only
    python notebooks/ablations/run_attention.py --model gemma-4-31b --seeds 0-9 --approved
    python notebooks/ablations/run_attention.py --model gemma-4-31b --audit-only       # audit stored captures
    python notebooks/ablations/run_attention.py --model gemma-4-31b --study horn --arms lem pad --reps 0-1
    python notebooks/ablations/run_attention.py --model gemma-4-31b --study horn --reps 0-1 --approved
    python notebooks/ablations/run_attention.py --model gemma-4-31b --study horn --audit-only
    python notebooks/ablations/run_attention.py --model <model> --job-ids ID ID --fill --exec-timeout-s 3600
    python notebooks/ablations/run_attention.py --model <model> --job-ids @ids.txt --approved

Without ``--approved`` this prints the plan from ``attention_replay.plan_replay`` (sizes, errors,
storage estimate), builds no AWS client, and exits 0. With ``--approved`` it calls
``attention_replay.replay_model``, which provisions ONE billed spot GPU box, captures the stored
induction transcripts, shuts the box down, and then audits and records what landed. One model runs
per process so a failure or an expired 4-hour AWS session stops only that model; ``--seeds`` splits
one model across several runs.

With ``--audit-only`` it calls ``attention_replay.audit_existing`` to audit and manifest captures
already in the bucket that no manifest records yet. It reads and writes S3 only, launches nothing,
and ignores ``--approved``. Reruns resume by skipping already recorded run folders.
``--audit-workers`` sets concurrent audits in both modes (each worker holds one multi-GB array in
memory).

``--study horn`` replays the deduction (Horn) study using the model's rows file (``--rows``,
default ``<results folder>/horn/<model>.jsonl``) and stored rung prompts (``--rungs-dir``, default
``bedrock_trio.RUNGS_DIR``). ``--arms`` and ``--reps`` (same syntax as ``--seeds``) narrow jobs
and ``--seeds`` selects instance seeds; ``--arms``, ``--reps``, ``--rows``, and ``--rungs-dir`` are
errors with ``--study induction``. ``--mode {mass,summary}`` picks the capture mode (default: mass
for induction, summary for horn) and ``--capture-max-model-len N`` overrides the capture context
length in both studies. All work with ``--audit-only`` (``--mode`` is unneeded there because stored
objects record their mode).

``--label-added-lines`` labels added lines as class 1 in both studies: padded-arm added lines for
horn (defining the pad ratio for deduction) and the ``extens`` listing for induction (other arms
keep their classes). ``--label-answer-tokens`` labels answer tokens (the completion after the
reasoning block) as class 4 so summary captures also sum answer rows separately. Both are counted
per arm in the plan and recorded in every manifest. Without ``--label-added-lines``, no deduction
token is class 1 and ``extens`` is labelled by rule. Stored jobs are skipped regardless of classes,
so labelled runs need their own ``--s3-uri``.

Recapture flags: ``--job-ids ID [ID ...]`` narrows the plan, run, or audit to those ids (unknown ids
are rejected). An ``@file`` argument lists one id per line (blank lines skipped); an unreadable file
or empty selection exits 2. ``--fill`` completes stems holding some but not all objects and
requires ``--job-ids`` (exits 2 without it) so it cannot re-send a whole seed range.
``--exec-timeout-s`` (vLLM step timeout), ``--gate-tol``, and ``--gpu-memory-utilization`` override
serve settings; bad values exit 1 before launch. With ``--audit-only``, ``--fill`` and those three
serve flags are errors (``--job-ids`` is allowed). The plan prints the selected jobs and a
``serve settings`` block showing what ``--approved`` would launch with.

Default locations follow the notebook: the results root is ``bedrock_trio.RESULTS_DIR / "induction"``
(or under the smoke folder with ``--smoke``) and the destination is
``<RESULTS_S3>[/<smoke prefix>]/attention-v2``.

Exit codes: 0 when all sent jobs pass capture and audit; 1 on an exception (including refusing an
unverified serve); 2 on a bad command line; 3 when any job fails capture or audit, or was not sent
(a dead engine stops sending the rest, listed in the report); 4 when the box could not be shut down
(it may still be billing; the report is written first). With ``--audit-only``: 0 when all audited
jobs are verified (or there is nothing to audit), 3 on audit failures, 1 on an exception. Reports
are ``attention_report[--horn]--<model>--<stamp>.json`` and
``attention_audit[--horn]--<model>--<stamp>.json``.

This module imports without touching AWS or the network.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent

#: Environment the EC2 provider reads WHEN IT IS IMPORTED (module-level constants), so
#: it must be set before anything imports ``smolbench.core.ec2.lifecycle``. ``setdefault``
#: keeps a value the caller already exported. The mirror is the fleet's weight cache (an
#: instance without it fetches the checkpoint anonymously from the hub and its workers
#: failed that way); 240 minutes is the provider's lifetime backstop, matching an AWS
#: session, instead of its 24-hour default.
PROVIDER_ENV_DEFAULTS: Dict[str, str] = {
    "EC2_S3_MODEL_CACHE": "s3://smolbench-model-cache-414266451290/hf",
    "EC2_S3_CACHE_REGION": "us-west-2",
    "EC2_MAX_LIFETIME_MIN": "240",
}
for _name, _value in PROVIDER_ENV_DEFAULTS.items():
    os.environ.setdefault(_name, _value)

# notebooks/ablations/ is not a package. Run as a script this directory is already first on
# sys.path; the guard covers a caller that loaded the file by path.
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import attention_replay as ar  # noqa: E402 -- must follow the environment defaults above
from smolbench.core.ec2.specs import EC2_DEPLOY_SPECS  # noqa: E402
from smolbench.core.results_store import format_run_ts, utcnow  # noqa: E402

#: Per-batch ceiling (seconds) of one ``/attn`` call; 40 minutes.
DEFAULT_BATCH_TIMEOUT_S: int = 2400
#: Presigned-URL lifetime (seconds); must exceed the batch timeout.
DEFAULT_URL_TTL_S: int = 3600
#: Jobs audited at once, as ``attention_replay.replay_model`` and ``audit_existing`` default.
DEFAULT_AUDIT_WORKERS: int = 8
#: Sub-folder of the destination holding the captures (the notebook's ``attention-v2``).
ATTENTION_SUBPREFIX: str = "attention-v2"

EXIT_OK: int = 0
EXIT_EXCEPTION: int = 1
EXIT_JOBS_FAILED: int = 3
EXIT_SHUTDOWN_FAILED: int = 4

#: Values of ``--study``.
STUDIES: Tuple[str, ...] = ar.STUDIES

#: How many plan errors / failed jobs the console lists; the full set is in the report file.
_LIST_LIMIT: int = 10


def default_locations(smoke: bool) -> Tuple[Path, str]:
    """Return the default (results root, S3 destination).

    Args:
        smoke: Use the smoke folder and prefix so a smoke run stays separate from the
            append-only protocol prefix.

    Returns:
        ``bt.RESULTS_DIR[/<smoke prefix>] / "induction"`` and
        ``<bt.RESULTS_S3>[/<smoke prefix>]/attention-v2``.
    """
    s3_root, results_dir = ar.bt.results_location(smoke)
    return results_dir / "induction", f"{s3_root}/{ATTENTION_SUBPREFIX}"


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser; see the module docstring for flag details."""
    parser = argparse.ArgumentParser(
        prog="run_attention.py",
        description="Plan or run the attention replay of ONE model (a run is billed).",
    )
    parser.add_argument("--model", required=True, help="roster key, e.g. gemma-4-31b")
    parser.add_argument("--results-root", type=Path, default=None,
                        help="folder holding induction/<model>/seed=<s>/ (default: the induction mirror)")
    parser.add_argument("--s3-uri", default=None,
                        help="s3://bucket/prefix destination (default: <RESULTS_S3>/attention-v2)")
    parser.add_argument("--smoke", action="store_true",
                        help="use the smoke mirror folder and the smoke S3 prefix for the defaults")
    parser.add_argument("--seeds", type=ar.bt.parse_seeds, default=None,
                        help="only these seeds, e.g. 0-9 or 0,2,5-7 (default: every seed)")
    parser.add_argument("--run-label", default=None,
                        help="label of this run in the instance tag; needed when two runs of one "
                             "model are live at once (for example s0-14)")
    parser.add_argument("--approved", action="store_true",
                        help="launch the billed spot box; without it only the plan is printed")
    parser.add_argument("--allow-unverified-serve", action="store_true",
                        help="also run a model whose serving on the pinned image is unverified")
    parser.add_argument("--instance-types", nargs="+", default=None, metavar="TYPE",
                        help="instance types to hunt, overriding the model's list")
    parser.add_argument("--batch-timeout-s", type=int, default=DEFAULT_BATCH_TIMEOUT_S,
                        help="ceiling of one capture batch (default: %(default)s)")
    parser.add_argument("--url-ttl-s", type=int, default=DEFAULT_URL_TTL_S,
                        help="presigned-URL lifetime; must exceed --batch-timeout-s (default: %(default)s)")
    parser.add_argument("--audit-arrays", choices=("all", "sample"), default="all",
                        help="download every array for the audit, or one job per run (default: all)")
    parser.add_argument("--audit-workers", type=ar.bt.positive_int, default=DEFAULT_AUDIT_WORKERS,
                        help="jobs audited at once; each holds one array in memory (default: %(default)s)")
    parser.add_argument("--audit-only", action="store_true",
                        help="audit and manifest the captures already in the bucket; launches nothing "
                             "and needs no --approved")
    parser.add_argument("--report-dir", type=Path, default=None,
                        help="where the JSON report goes (default: the results folder next to the mirror)")
    parser.add_argument("--study", choices=STUDIES, default="induction",
                        help="which study to replay (default: %(default)s)")
    parser.add_argument("--mode", choices=ar.MODES, default=None,
                        help="capture mode (default: the driver's choice, mass for induction and "
                             "summary for horn)")
    parser.add_argument("--capture-max-model-len", type=ar.bt.positive_int, default=None, metavar="N",
                        help="capture context length in tokens, overriding the driver's default")
    parser.add_argument("--arms", nargs="+", default=None, metavar="ARM",
                        help="horn only: only these arms (default: every arm)")
    parser.add_argument("--reps", type=ar.bt.parse_seeds, default=None,
                        help="horn only: only these replicates, e.g. 0-1 or 0,2 (default: every replicate)")
    parser.add_argument("--rows", dest="horn_rows", type=Path, default=None, metavar="ROWS",
                        help="horn only: the model's rows file (default: <results folder>/horn/<model>.jsonl)")
    parser.add_argument("--rungs-dir", type=Path, default=None,
                        help="horn only: folder of the stored rung prompts (default: bedrock_trio.RUNGS_DIR)")
    parser.add_argument("--label-added-lines", action="store_true",
                        help="label the added lines as class 1, the pad class (horn: the padded arms' added "
                             "lines; induction: the extens listing); use a new --s3-uri, stored jobs are skipped")
    parser.add_argument("--label-answer-tokens", action="store_true",
                        help="label the answer tokens (the stored response after the reasoning) as class 4; "
                             "use a new --s3-uri, stored jobs are skipped")
    parser.add_argument("--job-ids", nargs="+", default=None, metavar="ID",
                        help="only these job ids; an argument starting with @ is a file with one id per "
                             "line (default: every planned job)")
    parser.add_argument("--fill", action="store_true",
                        help="complete the stems that hold some but not all objects; needs --job-ids")
    parser.add_argument("--gate-tol", type=float, default=None, metavar="X",
                        help="tolerance of the capture gate, overriding the driver's default")
    parser.add_argument("--exec-timeout-s", dest="execute_model_timeout_s", type=int, default=None, metavar="N",
                        help="vLLM's step timeout in seconds for the capture serve "
                             "(default: the driver's, 3600)")
    parser.add_argument("--gpu-memory-utilization", type=float, default=None, metavar="X",
                        help="share of GPU memory vLLM may use, overriding the driver's default")
    return parser


def expand_job_ids(parser: argparse.ArgumentParser, raw: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Expand ``@file`` arguments of ``--job-ids`` into the ids they list.

    Args:
        parser: Used to report a bad selection as a command-line error (exit 2).
        raw: ``--job-ids`` values, or ``None`` when the flag is omitted.

    Returns:
        ``None`` for ``None``; otherwise the ids in order with duplicates kept (the driver
        collapses them). Each ``@file`` line is stripped and blank lines are skipped.

    Raises:
        SystemExit: Via ``parser.error`` (code 2) if a ``@file`` cannot be read or no id is
            selected.
    """
    if raw is None:
        return None
    ids: List[str] = []
    for item in raw:
        if not item.startswith("@"):
            ids.append(item)
            continue
        try:
            text = Path(item[1:]).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            parser.error(f"--job-ids: cannot read {item[1:]!r}: {exc}")
        ids.extend(line.strip() for line in text.splitlines() if line.strip())
    if not ids:
        parser.error("--job-ids: the selection holds no job id")
    return ids


def _print_plan(model: str, results_root: Path, s3_uri: str, serve: Dict[str, object],
                **kwargs: object) -> int:
    """Print the offline plan, its errors, and the serve settings without building an AWS client.

    A setting rejected by ``attention_replay.serve_settings`` raises ``ValueError`` before the
    plan-only line is printed.

    Args:
        serve: ``fill``, ``gate_tol``, ``execute_model_timeout_s``, and
            ``gpu_memory_utilization`` keywords for ``attention_replay.serve_settings``.
        **kwargs: Planning keywords for ``attention_replay.plan_replay``.

    Returns:
        Process exit code (``EXIT_OK``).
    """
    plan = ar.plan_replay(results_root, [model], s3_uri=s3_uri, **kwargs)[model]
    print(plan.summary())
    for err in plan.errors[:_LIST_LIMIT]:
        print("  error:", err)
    if len(plan.errors) > _LIST_LIMIT:
        print(f"  ... and {len(plan.errors) - _LIST_LIMIT} more errors")
    settings = ar.serve_settings(
        spec=EC2_DEPLOY_SPECS[model], capture_max_model_len=plan.capture_max_model_len, **serve,
    )
    print("serve settings (what --approved would launch with):")
    print(f"  capture context (max_model_len): {settings['max_model_len']} tokens")
    print(f"  execute timeout: {settings['execute_model_timeout_s']} s")
    print(f"  gate tolerance: {settings['gate_tol']}")
    print(f"  fill: {settings['fill']}")
    print(f"  GPU memory share: {settings['gpu_memory_utilization']}")
    print("plan only: nothing was launched (pass --approved to run it)")
    return EXIT_OK


def _print_report(model: str, report: "ar.ReplayReport") -> None:
    """Print report counts, per-arm over-context counts, and the first failures."""
    print(
        f"{model}: {len(report.verified)} verified, {len(report.failed)} failed, "
        f"{len(report.audit_failures)} failed the audit, {len(report.skipped_existing)} already stored, "
        f"{len(report.partial)} partial, {len(report.manifests)} manifests, "
        f"{len(report.not_sent)} not sent"
    )
    if report.engine_died:
        print(f"  engine died: {report.engine_died}")
        if report.engine_log:
            print(f"  engine log: {report.engine_log}")
    if report.refilled:
        print(f"  {len(report.refilled)} job(s) completed by --fill")
    if report.plan is not None:
        for arm, stats in report.plan.per_arm.items():
            print(f"  arm {arm}: {stats['over_context']} over the "
                  f"{report.plan.capture_max_model_len}-token capture context (excluded)")
    failures = {**report.failed, **report.audit_failures}
    for job, why in list(failures.items())[:_LIST_LIMIT]:
        print(f"  {job}: {why}")
    if len(failures) > _LIST_LIMIT:
        print(f"  ... and {len(failures) - _LIST_LIMIT} more (see the report file)")
    if report.manifest_error:
        print("  manifest error:", report.manifest_error)


def _write_report(report: "ar.ReplayReport", report_dir: Path, kind: str = "report",
                  study: str = "induction") -> Path:
    """Write the report JSON to ``<report_dir>/attention_<kind>[--horn]--<model>--<stamp>.json``.

    Creates the file exclusively (mode ``"x"``) so a billed run's record is never overwritten.
    The timestamp has microsecond precision.

    Args:
        kind: ``"report"`` for a capture run or ``"audit"`` for ``--audit-only``.
        study: Adds ``--horn`` after ``kind`` when ``"horn"``; induction names are unchanged.

    Returns:
        Path to the written report file.

    Raises:
        FileExistsError: If the target file already exists.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    infix = "--horn" if study == "horn" else ""
    path = report_dir / f"attention_{kind}{infix}--{report.model}--{format_run_ts(utcnow())}.json"
    with open(path, "x", encoding="utf-8") as handle:
        json.dump(dataclasses.asdict(report), handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the command line and return the process exit code.

    ``--approved`` is the only path that spends money: ``replay_model`` receives the literal
    ``True`` and still refuses anything else. ``--audit-only`` is checked first and never
    reaches ``replay_model``. Interrupts are not caught because the driver has already shut
    down the box (and ``--audit-only`` launches none).

    Args:
        argv: Arguments without the program name; defaults to ``sys.argv[1:]``.

    Returns:
        Exit code 0, 1, 3, or 4 as documented in the module docstring; a bad command line
        exits 2 via argparse.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    study = args.study
    if study == "induction":
        # These flags only mean something for the horn study; a silent ignore would let a
        # typo launch the wrong (billed) replay, so name the flag and exit 2.
        for flag, value in (("--arms", args.arms), ("--reps", args.reps),
                            ("--rows", args.horn_rows), ("--rungs-dir", args.rungs_dir)):
            if value is not None:
                parser.error(f"{flag} is only valid with --study horn")
    job_ids = expand_job_ids(parser, args.job_ids)
    if args.fill and job_ids is None:
        parser.error("--fill requires --job-ids (fill must never re-send a whole seed range)")
    if args.audit_only:
        # The audit launches nothing, so a serve flag would be ignored; name it instead.
        for flag, value in (("--fill", args.fill or None), ("--gate-tol", args.gate_tol),
                            ("--exec-timeout-s", args.execute_model_timeout_s),
                            ("--gpu-memory-utilization", args.gpu_memory_utilization)):
            if value is not None:
                parser.error(f"{flag} has no effect with --audit-only (the audit launches nothing)")
    default_root, default_s3 = default_locations(args.smoke)
    results_root = args.results_root if args.results_root is not None else default_root
    s3_uri = args.s3_uri if args.s3_uri is not None else default_s3
    # The mirror's parent is the results folder (it also holds horn/ and attention-v2/).
    report_dir = args.report_dir if args.report_dir is not None else results_root.parent

    # The parsed options carry the drivers' own keyword names, so each call is a list of names.
    def options(*names: str) -> Dict[str, object]:
        return {name: getattr(args, name) for name in names}

    # Keywords shared by plan, replay and audit.
    select = {
        **options("seeds", "capture_max_model_len", "label_added_lines", "label_answer_tokens"), "job_ids": job_ids,
    }
    if study == "horn":
        select |= {
            "study": "horn",
            "horn_rows": args.horn_rows or results_root.parent / "horn" / f"{args.model}.jsonl",
            "rungs_dir": args.rungs_dir or ar.bt.RUNGS_DIR,
            **options("arms", "reps"),
        }
    serve = options("fill", "gate_tol", "execute_model_timeout_s", "gpu_memory_utilization")
    try:
        if args.audit_only:
            # Design: checked before --approved so that the two flags together can never
            # launch a box; the audit path has no way to reach the EC2 provider.
            report = ar.audit_existing(
                args.model, results_root, s3_uri,
                arrays=args.audit_arrays, workers=args.audit_workers, **select,
            )
            _print_report(args.model, report)
            print(f"  {report.not_captured} planned job(s) have no capture in the bucket")
            print(f"report: {_write_report(report, report_dir, 'audit', study)}")
            # NOTE: as for a capture run, a manifest error or a partial job still exits 0 (both
            # are printed above and held in the report file); only a failed audit exits 3. After
            # a manifest error the audited jobs are not recorded: run --audit-only again.
            return EXIT_JOBS_FAILED if report.audit_failures else EXIT_OK
        if not args.approved:
            return _print_plan(args.model, results_root, s3_uri, serve, mode=args.mode, **select)
        try:
            report = ar.replay_model(
                args.model, results_root, s3_uri,
                approved=True,
                # The server log tail of a dead engine is saved next to the report.
                engine_log_dir=report_dir,
                **options(
                    "allow_unverified_serve", "instance_types", "batch_timeout_s", "url_ttl_s",
                    "audit_arrays", "audit_workers", "run_label", "mode",
                ),
                **serve,
                **select,
            )
        except ar.ShutdownFailed as exc:
            # The capture and audit are done and the results ride on the exception:
            # keep them, then report the incident. A failed write must not turn this
            # exit code into 1.
            print(f"error: {exc}", file=sys.stderr)
            _print_report(args.model, exc.report)
            try:
                print(f"report: {_write_report(exc.report, report_dir, study=study)}")
            except OSError as write_exc:
                print(f"error: the report could not be written: {write_exc!r}", file=sys.stderr)
            return EXIT_SHUTDOWN_FAILED
        _print_report(args.model, report)
        print(f"report: {_write_report(report, report_dir, study=study)}")
        # NOTE: the exit rule counts failed, audit-failed and not-sent jobs (a dead engine
        # leaves the rest unsent, so they were not captured). A manifest error or a partial
        # job (a stored job missing a rank object) still exits 0; both are printed above and
        # held in the report file.
        return EXIT_JOBS_FAILED if report.failed or report.audit_failures or report.not_sent else EXIT_OK
    except Exception as exc:  # noqa: BLE001 -- any failure is an exit code, with its message
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_EXCEPTION


if __name__ == "__main__":
    sys.exit(main())
