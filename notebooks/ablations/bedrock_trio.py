"""Run the induction and Horn studies on Amazon Bedrock for three ladder models.

The notebook ``bedrock_trio.ipynb`` drives this module. Everything here reuses
the existing run code: ``serving.bedrock`` (bedrock-mantle, OpenAI-compatible)
sends the requests, ``ReplicateHarness`` and
``notebooks/induction/run_study.make_quizzes`` run the induction study, and
``smolbench/deduction/horn/sweep.py`` runs and scores the Horn cells. This
module adds only what Bedrock needs on top: the model roster, a per-model
endpoint switch, a results store with the released-results layout, and a check
that every response was reasoned. The induction study also has one opt-in
ablation arm, ``related_intens``, next to the three arms of the ICLR table.

The private S3 bucket (``RESULTS_S3``) is the store of record for both studies
and ``RESULTS_DIR`` is a local mirror of it that the report cells read. Objects
in the bucket are append-only: every writer here adds a new stamped key and none
replaces one. Pass ``s3_uri=None`` everywhere to keep the results local only.
"""

from __future__ import annotations

import collections
import contextlib
import csv
import importlib.util
import itertools
import json
import logging
import os
import posixpath
import re
import string
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

import requests

from smolbench.deduction.horn import render as horn_render
from smolbench.deduction.horn import sweep
from smolbench.deduction.horn.render import ALL_ARMS
from smolbench.deduction.horn.stats import (
    model_key,
    parse_rows,
    row_key,
    row_lines,
)
from smolbench.common import Marks
from smolbench.common.paths import parse_s3_uri
from smolbench.io import objects
from smolbench.io.result_files import marks_from_yaml, marks_to_yaml, yaml_loads
from smolbench.io.results_store import (
    ReplicateAddress,
    ResultsStore,
    S3ResultsStore,
    format_run_ts,
    utcnow,
)
from smolbench.serving import bedrock
from smolbench.serving.tokenization import WHITESPACE_UNITS

REPO_ROOT = Path(__file__).resolve().parents[2]
ABLATIONS_DIR = REPO_ROOT / "notebooks" / "ablations"
#: Local mirror of the bucket (``RESULTS_S3``), not committed: induction YAMLs
#: and Horn rows.
RESULTS_DIR = ABLATIONS_DIR / "results"
#: Rendered Horn rungs; deterministic and digest-checked, so not committed.
RUNGS_DIR = ABLATIONS_DIR / "rungs"
# Per-cell verdicts of the paper's Bedrock Horn cells and of the ablation arms
# ``rep`` and ``tjunk`` cells (Converse API, us-east-2, 131,072-token output
# cap).
ABLATION_CELLS = (
    REPO_ROOT / "notebooks" / "deduction" / "ablations" / "bedrock_cells.csv"
)

DEFAULT_REGION = "us-east-1"
#: The three induction arms of the ICLR table (``zero`` is left out, as there).
INDUCTION_PAPER_ARMS = ("intens", "noise_intens", "extens")
#: The paper arms, then the ablation arm ``related_intens``
#: (``periodic.ABLATION_CONDITIONS``). A literal, so that importing this module
#: does not import ``periodic``.
INDUCTION_ARMS = INDUCTION_PAPER_ARMS + ("related_intens",)
#: The arms the paper reports; ``horn_repro.report`` contrasts cover these only.
HORN_PAPER_ARMS = ("lem", "pad", "disc", "both")
#: The paper arms, then the four ablation arms (``render.ALL_ARMS``).
HORN_ARMS = tuple(ALL_ARMS)
HORN_TEMPERATURE = 0.7
# Output budgets are the ICLR ones; bedrock-mantle honours them
# (``cap_probe.py``; the model cards list 8K and 32K output caps, which the
# first smoke sent and which truncated it).
# Horn: the protocol's cap and context (``sampling`` in ``horn/iclr.json``).
# ``sweep.run_cell`` cuts the cap per cell so that prompt and output fit the
# context.
# Induction: ``induction_budget``.
HORN_MAX_TOKENS = 131072
HORN_CONTEXT_LENGTH = 131072
# Answer-extraction rule of the paper table (``scoring`` in ``horn/iclr.json``).
HORN_SCORING = "iclr"
# Output cap of the one-question reasoning probe.
PROBE_MAX_TOKENS = 4096
#: Store of record for both studies (private, append-only); ``None`` keeps
#: results local.
RESULTS_S3 = "s3://smolbench-rebuttals-414266451290/bedrock-trio"
#: Region of the results bucket; Bedrock inference has its own region
#: (``DEFAULT_REGION``).
RESULTS_S3_REGION = "us-west-2"
# Sub-prefix (and local mirror folder) of smoke runs. ``smoke/`` holds the first
# smoke of 2026-11-13, whose non-ASCII text was stored mis-decoded (UTF-8 read
# as ISO-8859-1); the bucket is append-only, so that run stays where it is and
# is not read.
SMOKE_PREFIX = "smoke-2"
#: Opening of the listing in a released ``extens`` prompt (positions are listed
#: from 1).
LISTING_START = "Position 1: "
#: Opening of the template text after the context (``run_study.template``);
#: rules and listing lines never contain it, as labels are lowercase letters.
QUESTION_START = "\nQuestion:"
#: One rule line of a prompt (real or added), without its newline.
_RULE_LINE = re.compile(
    r"^Every (\d+) positions write ([a-z]+)\.$", re.MULTILINE
)
#: Between the real rules and the question of a ``related_intens`` prompt: added
#: rule lines, then the whitespace pad. The pad's characters are those of the
#: generator's pad units, so the pattern follows them if a unit is added.
_RELATED_MIDDLE = re.compile(
    r"((?:Every \d+ positions write [a-z]+\.\n)*)"
    r"([" + re.escape("".join(sorted(set("".join(WHITESPACE_UNITS))))) + r"]*)"
)
#: The generator drops back at most 3 added lines when the pad cannot hit the
#: token target, so a pad of more than 4 lines' worth of tokens is whitespace
#: standing in for rules.
_MAX_PAD_LINES = 4


@dataclass(frozen=True)
class BedrockModel:
    """One model of the trio, keyed by its ICLR roster key."""

    #: Roster key in both ``iclr.json`` files and ``EC2_DEPLOY_SPECS``.
    key: str
    #: Bedrock model id.
    bedrock_id: str
    #: Base path on bedrock-mantle, up to ``/chat/completions``.
    base_path: str
    #: Context window from the Bedrock model card.
    context_length: int
    #: Request fields that switch reasoning on, tried in order by
    #: ``pick_reasoning_args``.
    reasoning_candidates: tuple[dict, ...]
    #: Harness tag (``smolbench/common/study_config.toml``).
    tag: str


# Context windows come from the Bedrock model cards. DeepSeek and Nemotron take
# ``reasoning_effort`` (the ICLR Horn Bedrock rows used exactly that); for Gemma
# 4 the working spelling is found by the probe.
TRIO: dict[str, BedrockModel] = {
    m.key: m
    for m in (
        BedrockModel(
            key="gemma-4-31b",
            bedrock_id="google.gemma-4-31b",
            base_path="/openai/v1",
            context_length=262144,
            reasoning_candidates=(
                {"reasoning_effort": "high"},
                {"chat_template_kwargs": {"enable_thinking": True}},
            ),
            tag="gemma4_31b",
        ),
        BedrockModel(
            key="nemotron-3-super-120b-a12b",
            bedrock_id="nvidia.nemotron-super-3-120b",
            base_path="/v1",
            context_length=262144,
            reasoning_candidates=({"reasoning_effort": "high"},),
            tag="nemo3_120b",
        ),
        BedrockModel(
            key="deepseek-v3.1",
            bedrock_id="deepseek.v3.1",
            base_path="/v1",
            context_length=131072,
            reasoning_candidates=(
                {"reasoning_effort": "high"},
                {"chat_template_kwargs": {"thinking": True}},
            ),
            tag="ds_v31",
        ),
    )
}


# ------------------------------------------------------- shared by the drivers


def results_location(smoke: bool) -> tuple[str, Path]:
    """The bucket URI and the local mirror folder of a protocol or smoke run.

    A smoke run gets its own prefix and folder: the bucket is append-only, so
    the protocol prefix must stay clean. ``RESULTS_DIR`` is read here, at call
    time.
    """
    if smoke:
        return f"{RESULTS_S3}/{SMOKE_PREFIX}", RESULTS_DIR / SMOKE_PREFIX
    return RESULTS_S3, RESULTS_DIR


# ------------------------------------------------------------------------- auth


def mint_token(region: str) -> None:
    """Set ``AWS_BEARER_TOKEN_BEDROCK`` to a short-term token.

    The token is minted from the AWS profile. An already-set token is kept, so a
    long-term key or a token minted elsewhere wins.
    """
    if not os.environ.get("AWS_BEARER_TOKEN_BEDROCK"):
        # Late: loads botocore, which a run with a token already set does not
        # need.
        # pylint: disable-next=import-outside-toplevel
        from aws_bedrock_token_generator import provide_token

        os.environ["AWS_BEARER_TOKEN_BEDROCK"] = provide_token(region=region)


def base_url(model: BedrockModel, region: str) -> str:
    """Return the model's bedrock-mantle base URL.

    The URL is ``.../v1`` or ``.../openai/v1``.
    """
    return bedrock.mantle_url(region, model.base_path)


def resolve_ids(
    listing: Sequence[str], trio: Mapping[str, BedrockModel] = TRIO
) -> dict[str, BedrockModel]:
    """Return the roster, logging a warning for every ID missing from a listing.

    Args:
        listing: IDs from ``GET /models`` (all paths combined).
    """
    for key, model in trio.items():
        if model.bedrock_id not in listing:
            # The probe is the access check: it reports the HTTP error body
            # (such as a 401 for a model not enabled on the account), which says
            # more than an absence from a listing that may not cover every path.
            logging.warning(
                "%s: %r not in GET /models; the probe will check it",
                key,
                model.bedrock_id,
            )
    return dict(trio)


@contextlib.contextmanager
def scoped_env(**env: str) -> Iterator[None]:
    """Set environment variables while a block runs, then restore them."""
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def use_model(
    model: BedrockModel, region: str
) -> contextlib.AbstractContextManager:
    """Route ``smolbench.serving.provider`` calls to this bedrock-mantle model.

    ``serving.bedrock`` reads these environment variables on each request, so
    the roster key stays the model name everywhere else (harness tags,
    tokenizer, result paths) while the request body carries the Bedrock ID.
    Responses are streamed because long reasoning responses can outlast an idle
    non-streamed connection.
    """
    return scoped_env(
        INFERENCE_PROVIDER="aws",
        AWS_REGION=region,
        AWS_INFERENCE_BASE_URL=base_url(model, region),
        AWS_INFERENCE_BODY_MODEL=model.bedrock_id,
        AWS_BEDROCK_CONTEXT_LENGTH=str(model.context_length),
        AWS_BEDROCK_STREAM_COMPLETIONS="1",
    )


# -------------------------------------------------------------------- reasoning


def reasoned(reasoning: Optional[str]) -> bool:
    """Return whether a response carried reasoning.

    ``ChatClient`` fills ``reasoning`` from ``reasoning_content``/``reasoning``
    or, with no reasoning channel, from the text before ``</think>``, so this
    one field covers all three ways a server can return it.
    """
    return bool(reasoning and reasoning.strip())


def probe(
    model: BedrockModel, region: str, extra_args: dict, seed: int = 0
) -> dict:
    """Send one short request and report whether it was reasoned.

    Args:
        extra_args: Reasoning fields to send.
        seed: Decoding seed.

    Returns:
        Dict with ``ok``, ``reasoned``, and either ``error`` (the endpoint
        refused the request with HTTP 400 or 422) or ``content``,
        ``reasoning_chars``, ``finish_reason``, and ``completion_tokens``.

    Raises:
        requests.exceptions.RequestException: If the request failed otherwise.
    """
    # Late: loads ``hosting.fleet``, which importing this module must not load.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.serving import provider

    with use_model(model, region):
        try:
            result = provider.complete(
                "What is 17 * 23? Answer with the integer only.",
                model.key,
                seed,
                extra_args={"max_completion_tokens": PROBE_MAX_TOKENS}
                | extra_args,
                request_timeout=600,
                max_retries=2,
            )
        except requests.exceptions.HTTPError as err:
            # Only a refused request says something about the fields; an outage
            # or a rejected token does not.
            if err.response.status_code not in (400, 422):
                raise
            return {
                "ok": False,
                "reasoned": False,
                "error": f"{type(err).__name__}: {err}"[:600],
            }
    return {
        "ok": True,
        "reasoned": reasoned(result.reasoning),
        "content": result.content[:80],
        "reasoning_chars": len(result.reasoning or ""),
        "finish_reason": result.finish_reason,
        "completion_tokens": result.completion_tokens,
    }


def pick_reasoning_args(
    model: BedrockModel, region: str
) -> tuple[dict, list[dict]]:
    """Return the model's first reasoning candidate yielding a reasoned answer.

    Returns:
        The chosen fields and every probe result made.

    Raises:
        RuntimeError: If no candidate yields reasoning: the study must not run
            unreasoned.
        requests.exceptions.RequestException: If a probe fails (see ``probe``).
    """
    tried = []
    for args in model.reasoning_candidates:
        result = probe(model, region, args) | {"args": args}
        tried.append(result)
        if result["reasoned"]:
            return args, tried
    raise RuntimeError(f"{model.key}: no reasoning candidate worked: {tried}")


# ---------------------------------------------------------------------- bucket


def check_bucket(s3_uri: str) -> None:
    """Fail early with a clear message if the results bucket cannot be reached.

    Makes one listing (``MaxKeys=1``) under the URI's prefix. The notebook calls
    this before any request that bills inference.

    Args:
        s3_uri: Bucket URI (``s3://bucket[/prefix]``).

    Raises:
        RuntimeError: If the listing fails (no credentials, no access, wrong
            region, or no network).
        ValueError: If ``s3_uri`` is malformed.
    """
    bucket, base = parse_s3_uri(s3_uri)
    err = objects.listing_error(
        bucket, f"{base}/" if base else "", RESULTS_S3_REGION
    )
    if err is not None:
        raise RuntimeError(
            f"cannot list {s3_uri} in {RESULTS_S3_REGION}: "
            f"{type(err).__name__}: {err}. "
            "Refresh the AWS credentials, or set RESULTS_S3 = None to keep "
            "results local."
        ) from err


def push_file(path: Path, s3_uri: str, rel_key: str) -> str:
    """Upload one local file to ``<prefix>/<rel_key>``.

    Args:
        path: File to upload; read in full.
        s3_uri: Bucket URI (``s3://bucket[/prefix]``) of the results store.
        rel_key: Key below the prefix, such as ``probes/probes--<stamp>.json``.

    Returns:
        The full key written.

    Raises:
        FileExistsError: If the key exists; nothing is uploaded.
        ValueError: If ``rel_key`` is empty.
    """
    if not rel_key.strip("/"):
        raise ValueError("rel_key must not be empty")
    bucket, base = parse_s3_uri(s3_uri)
    key = posixpath.join(base, rel_key.strip("/"))
    objects.put_new(
        objects.fresh_client(RESULTS_S3_REGION),
        bucket,
        key,
        Path(path).read_bytes(),
    )
    return key


# -------------------------------------------------------------------- induction


@dataclass
class ReproLayoutStore(ResultsStore):
    """Local results store in the released-results layout.

    Writes ``<root>/induction/<model>/seed=<seed>/<arm>--<stamp>.yaml``, which
    ``smolbench.induction.repro`` (``select_runs``, ``load_cells``, ``report``)
    reads. The built-in ``LocalResultsStore`` uses a different layout.
    """

    root: Path

    def _seed_dir(self, model: str, seed: int) -> Path:
        return self.root / "induction" / model / f"seed={seed}"

    def _runs(self, addr: ReplicateAddress) -> list[Path]:
        if addr.model is None:
            return []
        return sorted(
            self._seed_dir(addr.model, addr.seed).glob(f"{addr.info}--*.yaml")
        )

    def exists(self, addr: ReplicateAddress) -> bool:
        return bool(self._runs(addr))

    def dump_marks(
        self, marks: Marks, addr: ReplicateAddress, run_ts: datetime
    ) -> None:
        if addr.model is None:
            raise ValueError(
                f"refusing to write {addr!r}: the layout is keyed by model"
            )
        path = (
            self._seed_dir(addr.model, addr.seed)
            / f"{addr.info}--{format_run_ts(run_ts)}.yaml"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marks_to_yaml(marks), encoding="utf-8")

    def load_marks(self, addr: ReplicateAddress) -> Marks:
        runs = self._runs(addr)
        if not runs:
            raise FileNotFoundError(f"no run for {addr!r} under {self.root}")
        return marks_from_yaml(runs[0].read_text(encoding="utf-8"))

    def list_seeds(
        self, model: Optional[str], tag: str, info: str
    ) -> list[int]:
        if model is None:
            return []
        base = self.root / "induction" / model
        return sorted(
            int(d.name.removeprefix("seed="))
            for d in base.glob("seed=*")
            if any(d.glob(f"{info}--*.yaml"))
        )

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        raise NotImplementedError(
            "re-collection is not supported here; delete the files"
        )

    def describe(self) -> str:
        return f"local {self.root}/induction"


def load_run_study() -> ModuleType:
    """Import ``notebooks/induction/run_study.py`` for its quiz factory, once.

    The script is not in a package, so it is loaded by path and cached in
    ``sys.modules``.
    """
    name = "smolbench_run_study"
    if name in sys.modules:
        return sys.modules[name]
    path = REPO_ROOT / "notebooks" / "induction" / "run_study.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def induction_quizzes(seed: int, model: str) -> dict[str, tuple]:
    """Return one replicate's quizzes for every arm in ``INDUCTION_ARMS``.

    Calls ``run_study.make_quizzes`` for ``run_study.CONDITIONS`` plus the
    ablation arm of ``periodic.ABLATION_CONDITIONS``. ``CONDITIONS`` is read at
    call time.

    Args:
        seed: Replicate seed.
        model: Model whose tokenizer pads ``noise_intens`` and
            ``related_intens``.

    Returns:
        Mapping of arm name to that arm's quiz, one per arm of ``CONDITIONS``
        and the ablation arm.
    """
    # Late: importing this module must not import ``periodic`` (see
    # ``INDUCTION_ARMS``).
    # pylint: disable-next=import-outside-toplevel
    from smolbench.induction.periodic import ABLATION_CONDITIONS

    rs = load_run_study()
    return rs.make_quizzes(
        seed, model, conditions={**rs.CONDITIONS, **ABLATION_CONDITIONS}
    )


def induction_harness(
    models: Sequence[BedrockModel],
    seeds: Sequence[int],
    results_dir: Path = RESULTS_DIR,
    s3_uri: Optional[str] = None,
):
    """Build a ``ReplicateHarness`` over the ICLR arms and ``related_intens``.

    There are three ICLR arms. Writes the released layout. Resume is per arm: a
    replicate whose three paper arms are already stored gets only the ablation
    arm's requests.

    Args:
        models: Models the harness may run.
        seeds: Replicate seeds (ICLR: 0-29); each is also the decoding seed.
        results_dir: Local results root; without ``s3_uri``, YAMLs go under
            ``<results_dir>/induction/``.
        s3_uri: ``s3://bucket[/prefix]`` of the store of record. When set,
            replicates are written and looked up as
            ``<prefix>/induction/<model>/seed=<seed>/<arm>--<stamp>.yaml`` and
            nothing is written locally; ``pull_induction`` mirrors them
            afterwards. ``None`` writes to ``results_dir``.

    Returns:
        ``ReplicateHarness`` backed by ``S3ResultsStore`` (if ``s3_uri`` is set)
        or ``ReproLayoutStore``.
    """
    # Late: loads ``serving.provider`` and ``hosting.fleet``, which importing
    # this module must not load.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.experiments.replicates import ReplicateHarness

    harness = ReplicateHarness(
        results_dir=results_dir / "induction",
        archetype_tags={m.key: m.tag for m in models},
        make_quizzes=induction_quizzes,
        seeds=tuple(seeds),
        info_types=INDUCTION_ARMS,
    )
    # ``store`` is a cached_property; set it before first use.
    if s3_uri is None:
        harness.__dict__["store"] = ReproLayoutStore(results_dir / "induction")
    else:
        bucket, base = parse_s3_uri(s3_uri)
        harness.__dict__["store"] = S3ResultsStore(
            bucket,
            base_prefix=base,
            experiment="induction",
            region=RESULTS_S3_REGION,
        )
    return harness


#: A replicate file or supersession marker as ``select_runs`` reads it.
_INDUCTION_KEY = re.compile(r"[^/]+/seed=\d+/[^/]+--[^/]+\.(?:yaml|superseded)")


def pull_induction(s3_uri: str, results_dir: Path = RESULTS_DIR) -> int:
    """Mirror the bucket's induction replicates into a local tree.

    The local tree has the released-results layout. Copies
    ``<prefix>/induction/<rest>`` to
    ``<results_dir>/induction/induction/<rest>``, the tree
    ``smolbench.induction.repro.load_cells(results_dir / "induction")`` reads. A
    local file of the same size is kept, so a repeat pull downloads nothing.
    Local files not in the bucket are left alone; a file of a different size
    under the same name is replaced because the bucket is the store of record.

    Both ``.yaml`` runs and ``.superseded`` markers (which ``S3ResultsStore``
    can write beside a run) are copied: ``repro.select_runs`` skips a run that
    has its marker and takes the earliest run left, as
    ``S3ResultsStore.load_marks`` does. Any other object is not copied:
    ``select_runs`` ignores a file with another suffix but fails on a ``seed=``
    folder whose name is not an integer.

    Args:
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        results_dir: Local mirror root.

    Returns:
        Number of files written.
    """
    bucket, base = parse_s3_uri(s3_uri)
    root = posixpath.join(base, "induction", "")

    def dest_of(key: str) -> Optional[Path]:
        rest = key[len(root) :]
        return (
            results_dir / "induction" / "induction" / rest
            if _INDUCTION_KEY.fullmatch(rest)
            else None
        )

    return objects.mirror_objects(
        objects.fresh_client(RESULTS_S3_REGION), bucket, root, dest_of
    )[0]


def induction_budget(key: str) -> int:
    """Return the model's ICLR completion budget for induction.

    Calls ``run_study.completion_budget`` over the protocol's seeds: the context
    limit of the ICLR runs less the longest prompt under the model's tokenizer
    and a template reserve.
    """
    rs = load_run_study()
    return rs.completion_budget(key, rs.STUDY.all_seeds)


def run_induction(
    harness,
    model: BedrockModel,
    region: str,
    reasoning_args: dict,
    max_parallel: int = 8,
) -> None:
    """Collect every outstanding induction replicate of one model.

    Temperature is not sent: the ICLR induction runs used the server default.
    """
    budget = induction_budget(model.key)
    extra_args = {"max_completion_tokens": budget} | reasoning_args
    with use_model(model, region):
        harness.run_replicates(
            model.key,
            extra_args=extra_args,
            max_parallel=max_parallel,
            request_timeout=max(600, budget // 10),
            server_config={
                "provider": f"bedrock-mantle:{region}",
                "bedrock_id": model.bedrock_id,
                "extra_args": extra_args,
            },
        )


def released_queries(key: str, seed: int = 0) -> dict[str, list[str]]:
    """Fetch one released ICLR replicate's prompts per arm anonymously from S3.

    Returns:
        Mapping of arm name to its 9 ``marks[i].query`` strings (empty if
        absent).
    """
    # Late: only the functions that call it need ``induction.repro``; importing
    # this module must not load it.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.induction import repro

    proto = repro.load_protocol()
    s3 = repro.s3_client(proto["bucket"], proto["region"])
    prefix = f"{proto["prefix"]}/{key}/seed={seed}/"
    keys = [
        o["Key"]
        for o in s3.list_objects_v2(Bucket=proto["bucket"], Prefix=prefix).get(
            "Contents", []
        )
    ]
    out: dict[str, list[str]] = {}
    # The ablation arm has no released counterpart.
    for arm in INDUCTION_PAPER_ARMS:
        runs = sorted(
            k
            for k in keys
            if k.rsplit("/", 1)[1].startswith(f"{arm}--")
            and k.endswith(".yaml")
        )
        if not runs:
            continue
        body = s3.get_object(Bucket=proto["bucket"], Key=runs[0])["Body"].read()
        marks = yaml_loads(body)["marks"]
        out[arm] = [m.get("query", "") for m in marks]
    return out


def _need(ok: object, problem: str) -> None:
    """Raise ``AssertionError`` with the message ``problem`` unless ``ok``."""
    if not ok:
        raise AssertionError(problem)


def check_induction_prompts(
    mine: Mapping[str, Sequence[Any]],
    released: Mapping[str, Sequence[str]],
    tokenizer: Any,
) -> list[dict]:
    """Check this branch's induction prompts against the released ICLR prompts.

    Per arm:

    - ``intens``: byte-identical to the released prompts.
    - ``extens``: equals the released prompt with the rules block of the
      question's ``intens`` prompt inserted before the listing, byte for byte.
    - ``noise_intens``: padded to this branch's matching ``extens`` prompt, so
      its text differs from the released one; its token count under
      ``tokenizer`` must match that ``extens`` prompt's.
    - ``related_intens``: has no released prompt; ``check_related_prompts``
      checks it against this branch's ``intens`` and ``extens`` prompts.

    Args:
        mine: Arm to questions with a ``.prompt`` (``induction_quizzes(seed,
            key)``), in question order. Needs ``intens``, ``extens``,
            ``noise_intens`` and ``related_intens``.
        released: Arm to released prompt strings (``released_queries``). Needs
            ``intens`` and ``extens``; ``noise_intens`` is not compared.
        tokenizer: The model's own tokenizer, with ``count(text) -> int``.

    Returns:
        ``check_related_prompts`` report for the ablation arm (one dict with
        ``added_lines`` and ``pad_tokens`` per question, in question order).

    Raises:
        AssertionError: On the first mismatch, naming the arm and question
            index, or if an arm is missing or has a different number of
            questions.
    """
    for arm in INDUCTION_PAPER_ARMS:
        _need(mine.get(arm), f"{arm}: no prompts of this branch to check")
        if arm != "noise_intens":
            _need(released.get(arm), f"{arm}: the released file has no prompts")
            n_mine, n_released = len(mine[arm]), len(released[arm])
            _need(
                n_mine == n_released,
                f"{arm}: {n_mine} prompts, released {n_released}",
            )
    for i, (intens, extens, noise) in enumerate(
        zip(mine["intens"], mine["extens"], mine["noise_intens"], strict=True)
    ):
        _need(
            intens.prompt == released["intens"][i],
            f"intens[{i}]: differs from the released prompt",
        )
        # ``intens`` is template head + rules + tail, the released ``extens``
        # head + listing + tail. Both ends of the rules are located by the
        # template's own text, not by comparing common prefix and suffix: rules
        # and listing both end in a period and a newline, so a common-suffix
        # match can place the cut one line off.
        prompt, old = intens.prompt, released["extens"][i]
        cut = old.find(LISTING_START)
        if cut < 0:
            raise AssertionError(
                f"extens[{i}]: no listing ({LISTING_START!r})"
                " in the released prompt"
            )
        end = prompt.find(QUESTION_START, cut)
        if end < 0:
            raise AssertionError(
                f"extens[{i}]: no {QUESTION_START!r} after the template head"
                " in the intens prompt"
            )
        if end == cut:
            raise AssertionError(
                f"extens[{i}]: the intens prompt has no rules block"
            )
        expected = old[:cut] + prompt[cut:end] + old[cut:]
        _need(
            extens.prompt == expected,
            f"extens[{i}]: not the released prompt with the intens prompt's"
            " rules block inserted before the listing",
        )
        same_count = tokenizer.count(noise.prompt) == tokenizer.count(
            extens.prompt
        )
        _need(
            same_count,
            f"noise_intens[{i}]: token count differs from the extens prompt's",
        )
    _need(
        mine.get("related_intens"),
        "related_intens: no prompts of this branch to check",
    )
    return check_related_prompts(
        mine["intens"], mine["extens"], mine["related_intens"], tokenizer
    )


def _permitted_labels(length: int, real_labels: Sequence[str]) -> int:
    """Count the lowercase labels that may be added next to ``real_labels``.

    The labels counted are those of ``length``. A label is permitted when it is
    not a real label and neither contains nor is contained in one. Enumerated,
    not derived: it is the check's own statement of the generator's rule.
    """
    count = 0
    for chars in itertools.product(string.ascii_lowercase, repeat=length):
        label = "".join(chars)
        if not any(r in label or label in r for r in real_labels):
            count += 1
    return count


def check_related_prompts(
    intens: Sequence[Any],
    extens: Sequence[Any],
    related: Sequence[Any],
    tokenizer: Any,
) -> list[dict]:
    """Check one replicate's ``related_intens`` prompts from their text alone.

    Parses prompts directly without calling the generator. A ``related_intens``
    prompt is the ``intens`` prompt with irrelevant rule lines (``Every {k}
    positions write {label}.``) and a whitespace pad inserted before the
    question. Checks, in order:

    - the three sequences have the same length;
    - per question, real rules in the ``intens`` prompt before the question
      exist and share one label length ``L0``;
    - the prompt starts with that text and ends with the ``intens`` prompt's
      question text, with only added rule lines and then whitespace between
      them;
    - each added line has a real period and a lowercase label of length at least
      ``L0`` that is not a real label and neither contains nor is contained in
      one;
    - no ``(period, label)`` pair repeats;
    - label lengths do not decrease, and a longer label appears only after every
      permitted pair of each shorter length is used (enumerated via
      ``26**length`` strings only when a longer label appears).

    Across all questions, every added-lines block must be a prefix of the
    longest one (the stream is shared). Then per question, the token count must
    match ``extens``, and the whitespace pad must be at most ``_MAX_PAD_LINES``
    lines' worth of tokens (the generator drops back at most 3 lines when the
    pad cannot hit the target).

    Args:
        intens: Questions with a ``.prompt``, in question order, of the same
            replicate.
        extens: Matching ``extens`` questions of the same replicate.
        related: Matching ``related_intens`` questions of the same replicate.
        tokenizer: The model's own tokenizer, with ``count(text) -> int``.

    Returns:
        Per question in order: ``{"added_lines": int, "pad_tokens": int}``
        giving the count of added rule lines and the tokens in the whitespace
        pad.

    Raises:
        AssertionError: On the first failed check, prefixed with
            ``related_intens[i]: `` (or ``related_intens: `` for the length
            check).
    """
    _need(
        len(intens) == len(extens) == len(related),
        f"related_intens: {len(intens)} intens, {len(extens)} extens and "
        f"{len(related)} related_intens prompts; expected the same number",
    )
    # Phase 1: per-question structure, before any cross-question or token check.
    parsed = []
    for i, (base, rel) in enumerate(zip(intens, related)):
        tag = f"related_intens[{i}]: "
        base_text, rel_text = base.prompt, rel.prompt
        q = base_text.find(QUESTION_START)
        _need(
            q >= 0,
            f"{tag}the intens prompt has no question text ({QUESTION_START!r})",
        )
        head = base_text[:q]
        real = _RULE_LINE.findall(head)
        _need(real, f"{tag}no rules in the intens prompt's head")
        real_labels = [label for _, label in real]
        real_periods = {int(k) for k, _ in real}
        base_len = len(real_labels[0])
        _need(
            len(set(map(len, real_labels))) == 1,
            f"{tag}the real rules' labels differ in length",
        )
        _need(
            rel_text.startswith(head),
            f"{tag}does not start with the intens prompt's rules",
        )
        t = rel_text.rfind(QUESTION_START)
        _need(
            t >= 0 and rel_text[t:] == base_text[q:],
            f"{tag}question text differs from the intens prompt's",
        )
        middle = _RELATED_MIDDLE.fullmatch(rel_text, len(head), t)
        _need(
            middle is not None,
            f"{tag}between the rules and the question is neither rule lines"
            " nor whitespace",
        )
        added = middle.group(1)
        pairs = [(int(k), label) for k, label in _RULE_LINE.findall(added)]
        for k, label in pairs:
            _need(
                k in real_periods,
                f"{tag}period {k} is not a real period {sorted(real_periods)}",
            )
            _need(
                len(label) >= base_len
                and not any(r in label or label in r for r in real_labels),
                f"{tag}label {label!r} is shorter than the real labels, or is "
                "a real label, or contains or is contained in one",
            )
        dup = next(
            (p for p, n in collections.Counter(pairs).items() if n > 1), None
        )
        _need(dup is None, f"{tag}pair {dup} repeats")
        lengths = [len(label) for _, label in pairs]
        for before, after in zip(lengths, lengths[1:]):
            _need(
                after >= before,
                f"{tag}a length-{before} label comes before the "
                f"length-{after} pool is used up (label lengths must not "
                "decrease)",
            )
        # A longer label is allowed only once every shorter pair is used.
        longest = max(lengths, default=base_len)
        for short in range(base_len, longest):
            used = lengths.count(short)  # no pair repeats
            pool = _permitted_labels(short, real_labels) * len(real_periods)
            _need(
                used == pool,
                f"{tag}a length-{longest} label appears before the "
                f"length-{short} pool is used up ({used} of {pool} pairs)",
            )
        parsed.append((head, t, added, real))
    # Phase 2: one stream, so every added block is a prefix of the longest
    # (first on ties).
    reference = max((p[2] for p in parsed), key=len)
    for i, (_, _, added, _) in enumerate(parsed):
        _need(
            reference.startswith(added),
            f"related_intens[{i}]: added lines are not a prefix of the stream"
            " the other questions share",
        )
    # Phase 3: token count of the extens prompt, and a pad that is under a few
    # lines.
    report = []
    for i, (ext, rel, (head, t, added, real)) in enumerate(
        zip(extens, related, parsed)
    ):
        tag = f"related_intens[{i}]: "
        rel_text = rel.prompt
        total, target = tokenizer.count(rel_text), tokenizer.count(ext.prompt)
        _need(
            total == target,
            f"{tag}token count {total} differs from the extens prompt's "
            f"{target}",
        )
        pad_tokens = total - tokenizer.count(
            rel_text[: len(head)] + added + rel_text[t:]
        )
        lines = [f"Every {k} positions write {label}.\n" for k, label in real]
        lines += added.splitlines(keepends=True)
        line_tokens = max(tokenizer.count(line) for line in lines)
        _need(
            pad_tokens <= _MAX_PAD_LINES * line_tokens,
            f"{tag}leftover whitespace of {pad_tokens} tokens exceeds"
            f" {_MAX_PAD_LINES} lines of {line_tokens} tokens",
        )
        report.append(
            {"added_lines": len(added.splitlines()), "pad_tokens": pad_tokens}
        )
    return report


def induction_reasoning_report(
    results_dir: Path = RESULTS_DIR,
) -> dict[tuple[str, str], dict]:
    """Return per-(model, arm) counts.

    The counts are of replicates, marks, reasoning, scores, and compliance.
    Reads ``results_dir/induction`` and counts ``replicates``, ``marks``,
    ``unreasoned``, ``null_score``, ``empty_response`` (reasoned but blank
    response), and ``compliance:<value>``.
    """
    # Late: only the functions that call it need ``induction.repro``; importing
    # this module must not load it.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.induction import repro

    out: dict[tuple[str, str], dict] = collections.defaultdict(
        collections.Counter
    )
    runs = repro.select_runs(results_dir / "induction", INDUCTION_ARMS)
    for (model, _, arm), path in sorted(runs.items()):
        marks = yaml_loads(path.read_text(encoding="utf-8"))["marks"]
        c = out[(model, arm)]
        c["replicates"] += 1
        c["marks"] += len(marks)
        c["unreasoned"] += sum(not reasoned(m.get("reasoning")) for m in marks)
        c["null_score"] += sum(m.get("score") is None for m in marks)
        # An answer left in the reasoning channel: reasoning came back, the
        # response is empty.
        c["empty_response"] += sum(
            reasoned(m.get("reasoning"))
            and not (m.get("response") or "").strip()
            for m in marks
        )
        for m in marks:
            c[f"compliance:{m.get("compliance")}"] += 1
    return {k: dict(v) for k, v in out.items()}


# ------------------------------------------------------------------------- horn


def horn_m(key: str) -> int:
    """Return the model's ICLR chain length."""
    # Late: loads ``horn.cli``, which importing this module must not load.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.deduction.horn import repro

    return int(repro.model_entry(key)["m"])


def render_horn_rung(
    m: int,
    seeds: Sequence[int],
    rungs_dir: Path = RUNGS_DIR,
    arms: Sequence[str] = HORN_ARMS,
) -> Path:
    """Render rung ``m<m>`` and verify it against ICLR digests.

    Renders the rung for ``seeds`` and ``arms``. Writes
    ``<rung>/s<seed:04d>/<arm>/prompt.md`` for every requested arm and for the
    four paper arms (which the digest check always reads). Existing arms are
    kept; missing arms are rendered into the existing seed folder. Rebuilds the
    theory from the protocol's parameters via ``cli.write_seed`` so the paper
    arms remain byte-identical to the ICLR rung.

    Args:
        m: Chain length.
        seeds: Theory seeds.
        rungs_dir: Folder holding ``m<m>``.
        arms: Arms to render; any of ``render.ALL_ARMS``.

    Returns:
        The rung folder.

    Raises:
        ValueError: If an arm is not one of ``render.ALL_ARMS``.
        RuntimeError: If a seed differs from the ICLR rung (including an
            unpinned ``m``, as in ``repro.verify_rung``).
    """
    # Late: loads ``horn.cli``, which importing this module must not load.
    # pylint: disable-next=import-outside-toplevel
    from smolbench.deduction.horn import repro

    for arm in arms:
        horn_render.check_arm(arm)
    # The digest check below reads the four paper arms, so they are rendered
    # with any request.
    arms = tuple(dict.fromkeys([*arms, *horn_render.ARMS]))
    rung = rungs_dir / f"m{m}"
    repro.render_rung(rung, m, list(seeds), arms, keep_existing=True)
    problems = repro.verify_rung(rung, m, list(seeds))
    if problems:
        raise RuntimeError(
            f"rung m{m} differs from the ICLR rung: {problems[:5]}"
        )
    return rung


#: Characters a rows-file label may hold: the label becomes part of a file name.
HORN_LABEL = re.compile(r"[A-Za-z0-9._-]+")


def horn_rows_path(
    key: str, results_dir: Path = RESULTS_DIR, label: Optional[str] = None
) -> Path:
    """Return the path of one model's rows file, or of a labelled working copy.

    Reports read ``horn/<key>.jsonl``. With ``label``, returns
    ``horn/<key>--<label>.jsonl`` so a second process for the same model can
    hold its own ``run_horn`` rows lock.

    Args:
        key: Roster key of the model.
        results_dir: Local mirror root.
        label: ``None`` for the main file; otherwise only ``A-Za-z0-9._-`` (no
            separator).

    Returns:
        Path to the rows file; neither it nor its parent directory is created.

    Raises:
        ValueError: If ``label`` is empty or contains characters outside
            ``A-Za-z0-9._-``.

    Examples:
        >>> horn_rows_path("m", Path("r")).as_posix()
        'r/horn/m.jsonl'
        >>> horn_rows_path("m", Path("r"), "east-2").as_posix()
        'r/horn/m--east-2.jsonl'
    """
    if label is None:
        return results_dir / "horn" / f"{key}.jsonl"
    if not HORN_LABEL.fullmatch(label):
        raise ValueError(
            "rows label must be non-empty and use only A-Za-z0-9._-, "
            f"got {label!r}"
        )
    return results_dir / "horn" / f"{key}--{label}.jsonl"


def _dump_row(row: dict) -> str:
    """Serialize one row as a JSON line safe for ``str.splitlines`` readers.

    Such a reader cannot split the line. ``json.dumps`` (``ensure_ascii=False``)
    leaves U+0085, U+2028 and U+2029 raw inside strings, where such a reader
    would cut the row in two.
    """
    line = json.dumps(row, ensure_ascii=False)
    for ch in ("\x85", "\u2028", "\u2029"):
        line = line.replace(ch, f"\\u{ord(ch):04x}")
    return line


def _horn_parts(client: Any, bucket: str, prefix: str) -> list[str]:
    """Return row-part keys under ``prefix`` in key (stamp) order."""
    return sorted(
        key
        for key, _ in objects.list_objects(client, bucket, prefix)
        if re.fullmatch(r"rows--[^/]*\.jsonl", key[len(prefix) :])
    )


def _open_horn_prefix(s3_uri: str, key: str) -> tuple[Any, str, str]:
    """Return a new S3 client, the bucket and one model's key prefix.

    The key prefix is that of the model's row parts.
    """
    bucket, base = parse_s3_uri(s3_uri)
    return (
        objects.fresh_client(RESULTS_S3_REGION),
        bucket,
        posixpath.join(base, "deduction", "horn", key.strip("/"), ""),
    )


def _remote_horn_lines(client: Any, bucket: str, prefix: str) -> Iterator[str]:
    """Yield every row line under ``prefix``, in part-key and line order."""
    for part in _horn_parts(client, bucket, prefix):
        yield from row_lines(
            client.get_object(Bucket=bucket, Key=part)["Body"]
            .read()
            .decode("utf-8")
        )


def _local_text(out: Path) -> str:
    """Read a local rows file as UTF-8 text, or ``""`` if absent.

    The text is read without newline translation.
    """
    return out.read_bytes().decode("utf-8") if out.exists() else ""


def pull_horn_rows(
    key: str,
    s3_uri: str,
    results_dir: Path = RESULTS_DIR,
    *,
    out: Optional[Path] = None,
) -> int:
    """Append the bucket's rows of one model to the local rows file.

    Downloads every part under ``<prefix>/deduction/horn/<key>/`` in key order
    (cost grows with the bucket) and appends each line not already present
    locally (exact match, so lines shared by two parts are appended once). If
    the existing file lacks a trailing newline (a crash mid-write), writes one
    first.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        results_dir: Local mirror root; sets the default ``out``.
        out: Target rows file; defaults to ``horn_rows_path(key, results_dir)``.

    Returns:
        Number of lines appended.
    """
    # Made first, so that a bad URI fails before the local file is read; it
    # lists nothing until it is iterated.
    remote = _remote_horn_lines(*_open_horn_prefix(s3_uri, key))
    out = out or horn_rows_path(key, results_dir)
    text = _local_text(out)
    have = set(row_lines(text))
    new = [line for line in dict.fromkeys(remote) if line not in have]
    if new:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("ab") as fh:
            fh.write(
                (
                    ("\n" if text and not text.endswith("\n") else "")
                    + "".join(f"{x}\n" for x in new)
                ).encode()
            )
    return len(new)


def push_horn_rows(key: str, s3_uri: str, *, out: Path) -> Optional[str]:
    """Upload one model's local rows missing from the bucket as one new part.

    Writes ``<prefix>/deduction/horn/<key>/rows--<stamp>.jsonl`` using
    ``format_run_ts(utcnow())``, advancing the stamp one second at a time on
    collision so nothing is overwritten. Downloads every existing part to
    deduplicate. Drops an unterminated trailing line (a crash mid-write) because
    the bucket is append-only.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        out: Source rows file.

    Returns:
        The key written, or ``None`` (with no upload) when no new whole lines
        exist.

    Raises:
        FileNotFoundError: If ``out`` does not exist.
    """
    client, bucket, prefix = _open_horn_prefix(s3_uri, key)
    remote = set(_remote_horn_lines(client, bucket, prefix))
    # dict.fromkeys: each missing line once, in file order.
    text = out.read_bytes().decode("utf-8")
    whole = text if text.endswith("\n") else text[: text.rfind("\n") + 1]
    new = [
        line for line in dict.fromkeys(row_lines(whole)) if line not in remote
    ]
    if not new:
        return None
    when = utcnow()
    while objects.key_exists(
        client, bucket, f"{prefix}rows--{format_run_ts(when)}.jsonl"
    ):
        when += timedelta(seconds=1)
    part = f"{prefix}rows--{format_run_ts(when)}.jsonl"
    objects.put_new(
        client,
        bucket,
        part,
        "".join(f"{line}\n" for line in new).encode("utf-8"),
    )
    return part


def count_horn_duplicates(key: str, s3_uri: str, rows: Sequence[dict]) -> int:
    """Count rows that duplicate another bucket row for the same cell.

    Only rows in ``rows`` are counted. A row is a duplicate when the bucket
    holds a different line with the same ``(model, rung, arm, seed, rep)`` and a
    verdict other than ``exception`` (which ``sweep.done_keys`` retries).
    Downloads every part for ``key``; non-JSON-object lines are ignored. If both
    rows of a pair are in ``rows``, each counts.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        rows: Already-pushed rows with the ``provider`` field, as returned by
            ``run_horn``. Rows absent from the bucket are not counted.

    Returns:
        Number of rows in ``rows`` that are duplicates.
    """
    by_cell: dict[tuple, list[str]] = collections.defaultdict(list)
    for line in _remote_horn_lines(*_open_horn_prefix(s3_uri, key)):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            lines = by_cell[row_key(row)]
            if row.get("verdict") != "exception":
                lines.append(line)
    return sum(
        any(line != _dump_row(row) for line in by_cell[row_key(row)])
        for row in rows
    )


def _ramp_clock() -> float:
    """Return monotonic seconds for ``_Ramp``.

    Factored out so tests can observe it.
    """
    return time.monotonic()


class _Ramp:
    """A limit on cells in flight that starts low and doubles at intervals.

    The interval is fixed. ``acquire`` is called by a pool thread that is about
    to start a cell. It waits until fewer than ``limit()`` cells are in flight,
    or until the stop flag is set or the deadline has passed. ``limit()`` is
    ``start * 2 ** n`` (at most ``ceiling``) after ``n`` whole intervals since
    construction, so the first ``interval_s`` seconds run at most ``start``
    cells.

    Design: a condition variable, not polling. A waiter sleeps until a cell
    finishes (``release``), the next doubling, the deadline or ``wake`` (the
    stop flag), whichever is first, so it neither spins nor starts a cell late.
    The pool keeps ``ceiling`` threads; a limit on the pool size alone could not
    shrink or grow while it runs.
    """

    #: Added to a computed sleep so that a waiter wakes just after a boundary,
    #: not just before it.
    _SLACK_S = 0.001

    def __init__(self, start: int, ceiling: int, interval_s: float) -> None:
        self.start, self.ceiling, self.interval_s = start, ceiling, interval_s
        self._t0 = _ramp_clock()
        self._cond = threading.Condition()
        self._running = 0

    def limit(self) -> int:
        """Return the number of cells allowed in flight now."""
        steps = int((_ramp_clock() - self._t0) // self.interval_s)
        # The exponent is capped: the result is clamped to ``ceiling`` long
        # before 2**62.
        return min(self.ceiling, self.start * 2 ** min(steps, 62))

    def _seconds_to_next_step(self) -> Optional[float]:
        """Return seconds until the limit next doubles.

        Returns ``None`` at ``ceiling``.
        """
        if self.limit() >= self.ceiling:
            return None
        return (
            self.interval_s
            - (_ramp_clock() - self._t0) % self.interval_s
            + self._SLACK_S
        )

    def acquire(
        self, stop: threading.Event, deadline: Optional[datetime]
    ) -> bool:
        """Wait for a free slot and take it.

        Returns:
            ``True`` with a slot taken (caller must ``release`` it), or
            ``False`` with no slot when ``stop`` is set or ``deadline`` has
            passed.
        """
        with self._cond:
            while True:
                if stop.is_set() or (
                    deadline is not None and utcnow() >= deadline
                ):
                    return False
                if self._running < self.limit():
                    self._running += 1
                    return True
                sleeps = (
                    []
                    if deadline is None
                    else [(deadline - utcnow()).total_seconds()]
                )
                step = self._seconds_to_next_step()
                if step is not None:
                    sleeps.append(step)
                self._cond.wait(min(sleeps) if sleeps else None)

    def release(self) -> None:
        """Give a slot back and wake the waiters."""
        with self._cond:
            self._running -= 1
            self._cond.notify_all()

    def wake(self) -> None:
        """Wake the waiters so that they see a stop flag that was just set."""
        with self._cond:
            self._cond.notify_all()


class HornRunStopped(RuntimeError):
    """``run_horn`` stopped early because consecutive cells failed.

    Raised after the cells not yet started were dropped, the running ones
    finished and the final push was made, so every row collected is on disk and
    in the bucket. The message carries the failure count and the error text of
    the last failed row.
    """


def run_horn(
    model: BedrockModel,
    region: str,
    reasoning_args: dict,
    rung: Path,
    seeds: Sequence[int],
    reps: int,
    concurrency: int = 8,
    out: Optional[Path] = None,
    arms: Sequence[str] = HORN_ARMS,
    s3_uri: Optional[str] = None,
    push_every: int = 200,
    max_tokens: int = HORN_MAX_TOKENS,
    deadline: Optional[datetime] = None,
    max_consecutive_failures: int = 8,
    rep_indices: Optional[Sequence[int]] = None,
    ramp_start: Optional[int] = None,
    ramp_minutes: float = 30,
) -> list[dict]:
    """Run and score one model's outstanding Horn cells with ``sweep.run_cell``.

    Uses the replicate index as decoding seed and temperature 0.7 (ICLR
    protocol). Skips rows already in ``out`` other than ``exception`` rows.

    With ``s3_uri``, pulls bucket rows into ``out`` under the per-file rows
    lock, pushes new rows periodically, and pushes again in a ``finally`` block.
    Do not call ``pull_horn_rows`` on a locked ``out`` file (pull does not take
    the lock). Prints a pre-run count of already-done cells, a post-push
    duplicate count (when ``s3_uri`` is set), and any unstarted cell count.

    ``rep_indices`` and a distinct ``out`` (``horn_rows_path(key, label=...)``)
    allow parallel processes for one model on disjoint cells.

    Args:
        model: Model to run.
        region: Bedrock region.
        reasoning_args: Reasoning fields to send.
        rung: Rendered rung directory from ``render_horn_rung``.
        seeds: Theory seeds.
        reps: Replicates per ``(arm, seed)``.
        concurrency: Parallel requests.
        out: Local rows file; defaults to ``horn_rows_path(model.key)``.
        arms: Arms to run; each needs a rendered prompt for every seed.
        s3_uri: ``s3://bucket[/prefix]`` of the store of record; ``None`` keeps
            rows local.
        push_every: New rows per periodic push; at least 1.
        max_tokens: Requested output cap; ``sweep.run_cell`` cuts it per cell to
            fit ``HORN_CONTEXT_LENGTH``.
        deadline: Timezone-aware stop instant for starting new cells; ``None``
            means none.
        max_consecutive_failures: Consecutive ``exception`` rows (in write
            order) that stop the run; at least 0, and ``0`` disables the check.
        rep_indices: Replicate indices within ``range(reps)`` to run; ``None``
            runs all, and an empty sequence runs nothing.
        ramp_start: Initial in-flight cell limit in ``1..concurrency``; ``None``
            disables ramping.
        ramp_minutes: Positive, finite minutes between doublings of the ramp
            limit (used only when ``ramp_start`` is set).

    Returns:
        The rows written by this call.

    Raises:
        ValueError: If an option does not meet the limit its entry above states.
        RuntimeError: If another sweep holds the rows lock.
        HornRunStopped: If ``max_consecutive_failures`` stopped the run.
        FileNotFoundError: If a requested arm of a seed has no rendered prompt.
        OSError: If ``out`` is gone when its rows are pushed.
    """
    if push_every < 1:
        raise ValueError(f"push_every must be >= 1, got {push_every}")
    if max_consecutive_failures < 0:
        raise ValueError(
            "max_consecutive_failures must be >= 0, "
            f"got {max_consecutive_failures}"
        )
    if deadline is not None and deadline.utcoffset() is None:
        # A naive deadline would raise a TypeError in a worker thread at the
        # first compare.
        raise ValueError(f"deadline must be timezone-aware, got {deadline!r}")
    wanted = None if rep_indices is None else set(rep_indices)
    if wanted is not None and not wanted <= set(range(reps)):
        outside = sorted(wanted - set(range(reps)))
        raise ValueError(
            f"rep_indices must lie in range({reps}), got {outside} outside it"
        )
    if ramp_start is not None:
        if not 1 <= ramp_start <= concurrency:
            raise ValueError(
                "ramp_start must be between 1 and concurrency "
                f"({concurrency}), got {ramp_start}"
            )
        if not 0 < ramp_minutes < float("inf"):
            raise ValueError(
                f"ramp_minutes must be positive and finite, got {ramp_minutes}"
            )
    push_errors = objects.aws_errors()
    out = out or horn_rows_path(model.key)
    out.parent.mkdir(parents=True, exist_ok=True)
    st = sweep.Settings(
        model=model.bedrock_id,
        spec_key=model.key,
        extra_args={"max_tokens": max_tokens, "temperature": HORN_TEMPERATURE}
        | reasoning_args,
        context_length=HORN_CONTEXT_LENGTH,
        scoring=HORN_SCORING,
        timeout=max(900, max_tokens // 10),
        max_retries=8,
        system_prompt=None,
    )
    client = bedrock.mantle_client(
        base_url(model, region),
        name="horn-bedrock",
        env_prefix="HORN",
        context_length=HORN_CONTEXT_LENGTH,
        retry_backoff_s=30,
        read_timeout_s=st.timeout,
    )
    fh = sweep.lock_rows(out)
    if fh is None:
        raise RuntimeError(f"{out} is locked by another sweep")
    rows: list[dict] = []
    with fh:
        # Pull under the lock and before ``done_keys``: another process cannot
        # append meanwhile, and the cells another machine finished are not run
        # again.
        if s3_uri is not None:
            pull_horn_rows(model.key, s3_uri, out=out)
        done = sweep.done_keys(out)
        # Each arm once: a repeated arm would run and bill every cell twice.
        cells = sweep.cells_in(
            rung, list(dict.fromkeys(arms)), list(seeds), reps
        )
        if wanted is not None:
            cells = [c for c in cells if c.rep in wanted]
        todo = [c for c in cells if (st.model,) + c.key not in done]
        # The overlap guard, first half: a process that was given cells that the
        # other process already pushed sees them here, before it bills anything.
        print(
            f"{model.key}: {len(cells) - len(todo)} of {len(cells)} cells "
            "of this call are already done "
            f"(rows file after the pull); {len(todo)} to run"
        )
        # Design: the deadline and the stop flag are checked in the worker, at
        # the moment a cell is about to start. Pool threads take queued cells on
        # their own, so a check in the result loop alone would let them start
        # cells after the deadline.
        stop = threading.Event()
        # Design: the ramp is a limit checked when a cell is about to start, not
        # a smaller pool, so the deadline and the stop flag keep their meaning
        # while a thread waits. A ramp that starts at ``concurrency`` limits
        # nothing, so none is built.
        ramp = (
            None
            if ramp_start is None or ramp_start == concurrency
            else _Ramp(ramp_start, concurrency, ramp_minutes * 60)
        )

        def halt() -> None:
            """Set the stop flag and wake the threads that wait for the ramp."""
            stop.set()
            if ramp is not None:
                ramp.wake()

        def start_cell(cell):
            if stop.is_set() or (deadline is not None and utcnow() >= deadline):
                return None  # not started: no request, no row
            if ramp is None:
                return sweep.run_cell(client, cell, st)
            if not ramp.acquire(stop, deadline):
                return (
                    None  # the stop flag or the deadline came while it waited
                )
            try:
                return sweep.run_cell(client, cell, st)
            finally:
                ramp.release()

        stopped: Optional[str] = None
        missing: Optional[OSError] = None
        with (
            scoped_env(HORN_STREAM_COMPLETIONS="1"),
            ThreadPoolExecutor(concurrency) as pool,
        ):
            futs = [pool.submit(start_cell, c) for c in todo]
            kept: set = set()
            unpushed = 0
            failures = 0

            def keep(fut) -> Optional[dict]:
                result = fut.result()
                if result is None:  # the cell was not started
                    kept.add(fut)
                    return None
                row = result | {"provider": f"bedrock-mantle:{region}"}
                fh.write(_dump_row(row) + "\n")
                fh.flush()
                rows.append(row)
                kept.add(fut)
                return row

            try:
                for fut in as_completed(futs):
                    row = keep(fut)
                    if row is None:
                        continue
                    unpushed += 1
                    if row["verdict"] == "exception":
                        failures += 1
                    else:
                        failures = 0
                    if (
                        max_consecutive_failures
                        and failures >= max_consecutive_failures
                    ):
                        # Workers may pick a cell before the cancel below; the
                        # flag stops them.
                        halt()
                        stopped = (
                            f"{model.key}: {failures} consecutive cells "
                            "failed; "
                            f"last error: {row.get("reason")}"
                        )
                        break
                    if s3_uri is not None and unpushed >= push_every:
                        # The rows are safe on disk; the push after the loop
                        # retries.
                        try:
                            push_horn_rows(model.key, s3_uri, out=out)
                            unpushed = 0
                        except push_errors as err:
                            print(
                                f"{model.key}: periodic push failed, "
                                f"continuing: {err}"
                            )
            finally:
                # Cells that have not started are dropped, so an interrupt does
                # not bill the rest of the queue. Cells already running are
                # billed either way, so their rows are kept before the final
                # push. A thread that waits for the ramp counts as started, so
                # it is stopped by the flag, not by the cancel.
                halt()
                for fut in futs:
                    fut.cancel()
                for fut in futs:
                    if fut in kept or fut.cancelled():
                        continue
                    try:
                        keep(fut)
                    # Broad: the failure is printed, and the other running
                    # cells' rows and the final push must still go through.
                    except (
                        Exception  # pylint: disable=broad-exception-caught
                    ) as err:
                        print(
                            f"{model.key}: a running cell left no row: {err!r}"
                        )
                if s3_uri is not None:
                    try:
                        push_horn_rows(model.key, s3_uri, out=out)
                    except push_errors as err:
                        # A run stopped by failures usually has expired
                        # credentials, and the push fails with them. The stop is
                        # the error to report.
                        if not stopped:
                            raise
                        print(
                            f"{model.key}: final push failed, "
                            f"the rows are in {out}: {err}"
                        )
                    except OSError as err:
                        if err.filename != str(out) or out.exists():
                            raise
                        # The rows file is gone. Raised at the end, so that a
                        # stop or an error that ended the loop is still the one
                        # to report.
                        missing = err
        # The overlap guard, second half. A failed read is reported, not raised:
        # the rows are on disk and pushed, and the count is only a warning.
        if s3_uri is not None and rows:
            try:
                dups = count_horn_duplicates(model.key, s3_uri, rows)
                print(
                    f"{model.key}: {dups} of {len(rows)} rows written by "
                    "this call duplicate "
                    f"cells that another row in the bucket covers"
                )
            except push_errors as err:
                print(f"{model.key}: could not count duplicate rows: {err}")
        # Every future is done here (the pool has shut down); a cell that
        # returned ``None`` or was cancelled never started.
        unstarted = sum(
            1
            for f in futs
            if f.cancelled() or (not f.exception() and f.result() is None)
        )
        if unstarted:
            why = (
                "stopped after consecutive failures"
                if stopped
                else "deadline passed"
            )
            print(
                f"{model.key}: {unstarted} of {len(todo)} cells left "
                f"unstarted ({why})"
            )
        if stopped:
            raise HornRunStopped(stopped)
        if missing is not None:
            raise missing
    return rows


def horn_breakdown(paths: Sequence[Path]) -> dict[tuple[str, str], dict]:
    """Map (model, arm) to row, verdict, finish-reason, and unreasoned counts.

    Finish reasons and unreasoned counts exclude rows with verdict
    ``"exception"``. Malformed JSON lines are skipped.
    """
    out: dict[tuple[str, str], dict] = collections.defaultdict(
        collections.Counter
    )
    for path in paths:
        for r in parse_rows(row_lines(Path(path).read_text(encoding="utf-8"))):
            c = out[(model_key(r), r["arm"])]
            c["rows"] += 1
            c[f"verdict:{r["verdict"]}"] += 1
            if r["verdict"] != "exception":
                c[f"finish:{r.get("finish_reason")}"] += 1
                c["unreasoned"] += not reasoned(r.get("reasoning"))
    return {k: dict(v) for k, v in out.items()}


def horn_reference(
    keys: Sequence[str], path: Path = ABLATION_CELLS
) -> dict[tuple[str, str], dict]:
    """Return pass rate and output length of published Bedrock Horn cells.

    Both are per (model, arm). Cells in ``path`` ran via the Converse API in
    us-east-2 with ``HORN_MAX_TOKENS``, cut to fit ``HORN_CONTEXT_LENGTH``.

    Args:
        keys: Roster keys. Models absent from ``path`` (Gemma 4 ran on vLLM) are
            omitted.
        path: Per-cell CSV with columns ``model``, ``m``, ``arm``, ``verdict``,
            and ``completion_tokens``.

    Returns:
        Mapping of ``(model, arm)`` to ``cells``, ``m``, ``pass`` (percent),
        ``tokens_median``, and ``tokens_max``.
    """
    wanted = set(keys)
    cells: dict[tuple[str, str], list[tuple[bool, int, int]]] = (
        collections.defaultdict(list)
    )
    with Path(path).open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["model"] in wanted:
                cells[(r["model"], r["arm"])].append(
                    (
                        r["verdict"] == "success",
                        int(r["completion_tokens"]),
                        int(r["m"]),
                    )
                )
    out = {}
    for (key, arm), rows in cells.items():
        tokens = sorted(toks for _, toks, _ in rows)
        out[(key, arm)] = {
            "cells": len(rows),
            "m": rows[0][2],
            "pass": 100 * sum(ok for ok, _, _ in rows) / len(rows),
            "tokens_median": tokens[len(tokens) // 2],
            "tokens_max": tokens[-1],
        }
    return out
