"""Run the induction and Horn studies on Amazon Bedrock for three ladder models.

The notebook ``bedrock_trio.ipynb`` drives this module. Everything here reuses the
existing run code: ``providers.aws`` (bedrock-mantle, OpenAI-compatible) sends the
requests, ``ReplicateHarness`` and ``notebooks/induction/run_study.make_quizzes`` run
the induction study, and ``scripts/deduction/horn/sweep.py`` runs and scores the Horn
cells. This module adds only what Bedrock needs on top: the model roster, a per-model
endpoint switch, a results store with the released-results layout, and a check that
every response was reasoned. The induction study also has one opt-in review arm,
``related_intens``, next to the three arms of the ICLR table.

The private S3 bucket (``RESULTS_S3``) is the store of record for both studies and
``RESULTS_DIR`` is a local mirror of it that the report cells read. Objects in the bucket
are append-only: every writer here adds a new stamped key and none replaces one.
Pass ``s3_uri=None`` everywhere to keep the results local only.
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
import re
import string
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator, Mapping, Optional, Sequence

import requests

from smolbench.deduction.horn.render import ALL_ARMS
from smolbench.evals import Marks, _aws
from smolbench.evals.results_store import (
    ReplicateAddress,
    ResultsStore,
    S3ResultsStore,
    format_run_ts,
    parse_s3_uri,
    utcnow,
)
from smolbench.evals.tokenization import WHITESPACE_UNITS

REPO_ROOT = Path(__file__).resolve().parents[1]
REBUTTAL_DIR = REPO_ROOT / "rebuttal"
#: Local mirror of the bucket (``RESULTS_S3``), not committed: induction YAMLs and Horn rows.
RESULTS_DIR = REBUTTAL_DIR / "results"
#: Rendered Horn rungs; deterministic and digest-checked, so not committed.
RUNGS_DIR = REBUTTAL_DIR / "rungs"
# Per-cell verdicts of the paper's Bedrock Horn cells and of the review-round ``rep`` and
# ``tjunk`` cells (Converse API, us-east-2, 131,072-token output cap).
REVIEW_CELLS = REPO_ROOT / "notebooks" / "deduction" / "review" / "bedrock_cells.csv"

MANTLE_URL = "https://bedrock-mantle.{region}.api.aws{path}"
DEFAULT_REGION = "us-east-1"
#: The three induction arms of the ICLR table (``zero`` is left out, as there).
INDUCTION_PAPER_ARMS = ("intens", "noise_intens", "extens")
#: The paper arms, then the review arm ``related_intens`` (``periodic.REVIEW_CONDITIONS``).
#: A literal, so that importing this module does not import ``periodic``.
INDUCTION_ARMS = INDUCTION_PAPER_ARMS + ("related_intens",)
#: The arms the paper reports; ``horn_repro.report`` contrasts cover these only.
HORN_PAPER_ARMS = ("lem", "pad", "disc", "both")
#: The paper arms, then the four review arms (``render.ALL_ARMS``).
HORN_ARMS = tuple(ALL_ARMS)
HORN_TEMPERATURE = 0.7
# Output budgets are the ICLR ones; bedrock-mantle honours them (``cap_probe.py``; the model
# cards list 8K and 32K output caps, which the first smoke sent and which truncated it).
# Horn: the protocol's cap and context (``sampling`` in ``horn/iclr.json``).
# ``sweep.run_cell`` cuts the cap per cell so that prompt and output fit the context.
# Induction: ``induction_budget``.
HORN_MAX_TOKENS = 131072
HORN_CONTEXT_LENGTH = 131072
# Answer-extraction rule of the paper table (``scoring`` in ``horn/iclr.json``).
HORN_SCORING = "iclr"
# Output cap of the one-question reasoning probe.
PROBE_MAX_TOKENS = 4096
#: Store of record for both studies (private, append-only); ``None`` keeps results local.
RESULTS_S3 = "s3://smolbench-rebuttals-414266451290/bedrock-trio"
#: Region of the results bucket; Bedrock inference has its own region (``DEFAULT_REGION``).
RESULTS_S3_REGION = "us-west-2"
# Sub-prefix (and local mirror folder) of smoke runs. ``smoke/`` holds the first smoke of
# 2026-11-13, whose non-ASCII text was stored mis-decoded (UTF-8 read as ISO-8859-1); the
# bucket is append-only, so that run stays where it is and is not read.
SMOKE_PREFIX = "smoke-2"
#: Opening of the listing in a released ``extens`` prompt (positions are listed from 1).
LISTING_START = "Position 1: "
#: Opening of the template text after the context (``run_study.template``); rules and
#: listing lines never contain it, as labels are lowercase letters.
QUESTION_START = "\nQuestion:"
#: One rule line of a prompt (real or added), without its newline.
_RULE_LINE = re.compile(r"^Every (\d+) positions write ([a-z]+)\.$", re.MULTILINE)
#: Between the real rules and the question of a ``related_intens`` prompt: added rule
#: lines, then the whitespace pad. The pad's characters are those of the generator's
#: pad units, so the pattern follows them if a unit is added.
_RELATED_MIDDLE = re.compile(
    r"((?:Every \d+ positions write [a-z]+\.\n)*)"
    r"([" + re.escape("".join(sorted(set("".join(WHITESPACE_UNITS))))) + r"]*)"
)
#: The generator drops back at most 3 added lines when the pad cannot hit the token target,
#: so a pad of more than 4 lines' worth of tokens is whitespace standing in for rules.
_MAX_PAD_LINES = 4


@dataclass(frozen=True)
class BedrockModel:
    """One model of the trio, keyed by its ICLR roster key."""

    #: Roster key in both ``iclr.json`` files and ``EC2_DEPLOY_SPECS``.
    key: str
    #: Bedrock model id; ``None`` until resolved from ``GET /models``.
    bedrock_id: Optional[str]
    #: Base path on bedrock-mantle, up to ``/chat/completions``.
    base_path: str
    #: Context window from the Bedrock model card.
    context_length: int
    #: Request fields that switch reasoning on, tried in order by ``pick_reasoning_args``.
    reasoning_candidates: tuple[dict, ...]
    #: Harness tag (``smolbench/evals/study_config.toml``).
    tag: str
    #: Substrings that identify the id in a ``GET /models`` listing.
    id_hints: tuple[str, ...] = field(default=())


# Context windows come from the Bedrock model cards. DeepSeek and Nemotron take
# ``reasoning_effort`` (the ICLR Horn Bedrock rows used exactly that); for Gemma 4 the
# working spelling is found by the probe.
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
            bedrock_id=None,
            base_path="/v1",
            context_length=131072,
            reasoning_candidates=(
                {"reasoning_effort": "high"},
                {"chat_template_kwargs": {"thinking": True}},
            ),
            tag="ds_v31",
            id_hints=("deepseek", "v3"),
        ),
    )
}


# --------------------------------------------------------------------------- auth


def mint_token(region: str = DEFAULT_REGION) -> str:
    """Set ``AWS_BEARER_TOKEN_BEDROCK`` to a short-term token minted from the AWS profile.

    An already-set token is kept, so a long-term key or a token minted elsewhere wins.

    Parameters
    ----------
    region : str
        Region the token is minted for.

    Returns
    -------
    str
        The token in effect.
    """
    token = os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
    if not token:
        from aws_bedrock_token_generator import (  # pylint: disable=import-outside-toplevel
            provide_token,
        )

        token = provide_token(region=region)
        os.environ["AWS_BEARER_TOKEN_BEDROCK"] = token
    return token


def base_url(model: BedrockModel, region: str) -> str:
    """The model's bedrock-mantle base URL (``.../v1`` or ``.../openai/v1``)."""
    return MANTLE_URL.format(region=region, path=model.base_path)


def list_mantle_models(region: str, path: str = "/v1") -> list[str]:
    """Model ids from ``GET /models`` on one bedrock-mantle path."""
    resp = requests.get(
        f"{MANTLE_URL.format(region=region, path=path)}/models",
        headers={"Authorization": f"Bearer {os.environ['AWS_BEARER_TOKEN_BEDROCK']}"},
        timeout=60,
    )
    resp.raise_for_status()
    return [m["id"] for m in resp.json().get("data", [])]


def resolve_ids(
    listing: Sequence[str], trio: Mapping[str, BedrockModel] = TRIO
) -> dict[str, BedrockModel]:
    """Check every known id against a listing and fill the ones left ``None``.

    Parameters
    ----------
    listing : Sequence[str]
        Ids from ``GET /models`` (all paths combined).
    trio : Mapping[str, BedrockModel]
        The roster.

    Returns
    -------
    dict[str, BedrockModel]
        The roster with every ``bedrock_id`` set.

    Raises
    ------
    LookupError
        If the hints of an unresolved id match no id or more than one. A known id
        missing from the listing only logs a warning.
    """
    out = {}
    for key, model in trio.items():
        if model.bedrock_id is not None:
            if model.bedrock_id not in listing:
                # The probe is the access check: it reports the HTTP error body (such as
                # a 401 for a model not enabled on the account), which says more than
                # an absence from a listing that may not cover every path.
                logging.warning("%s: %r not in GET /models; the probe will check it", key, model.bedrock_id)
            out[key] = model
            continue
        hits = [i for i in listing if all(h in i.lower() for h in model.id_hints)]
        # DeepSeek V3.1 is spelled v3.1, v3-1 or v3-v1; V3.2 must not match.
        hits = [i for i in hits if not any(f"v3{s}2" in i.lower() for s in ".-")]
        if len(hits) != 1:
            raise LookupError(f"{key}: hints {model.id_hints} match {hits}: {sorted(listing)}")
        out[key] = replace(model, bedrock_id=hits[0])
    return out


@contextlib.contextmanager
def _env(**env: str) -> Iterator[None]:
    """Set environment variables for the duration of a block, then restore them."""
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


def use_model(model: BedrockModel, region: str, stream: bool = True) -> contextlib.AbstractContextManager:
    """Route ``smolbench.evals.provider`` calls to this model on bedrock-mantle.

    ``providers.aws`` reads these variables when each request is made, so the roster key
    stays the model name everywhere else (harness tags, tokenizer, result paths) while
    the request body carries the Bedrock id. Streaming is on by default: long reasoning
    responses can outlast an idle non-streamed connection.
    """
    if model.bedrock_id is None:
        raise ValueError(f"{model.key}: resolve the Bedrock id first (resolve_ids)")
    return _env(
        INFERENCE_PROVIDER="aws",
        AWS_REGION=region,
        AWS_INFERENCE_BASE_URL=base_url(model, region),
        AWS_INFERENCE_BODY_MODEL=model.bedrock_id,
        AWS_BEDROCK_CONTEXT_LENGTH=str(model.context_length),
        AWS_BEDROCK_STREAM_COMPLETIONS="1" if stream else "0",
    )


# ---------------------------------------------------------------------- reasoning


def reasoned(reasoning: Optional[str]) -> bool:
    """Whether a response carried reasoning.

    ``ChatClient`` fills ``reasoning`` from ``reasoning_content``/``reasoning`` or, with
    no reasoning channel, from the text before ``</think>``, so this one field covers
    all three ways a server can return it.
    """
    return bool(reasoning and reasoning.strip())


def probe(model: BedrockModel, region: str, extra_args: dict, seed: int = 0) -> dict:
    """Send one short request and report whether it was reasoned.

    Parameters
    ----------
    model : BedrockModel
        Model to probe.
    region : str
        Bedrock region.
    extra_args : dict
        Reasoning fields to send.
    seed : int
        Decoding seed.

    Returns
    -------
    dict
        ``ok``, ``reasoned``, ``finish_reason``, token counts, and the error if any.
    """
    from smolbench.evals import provider  # pylint: disable=import-outside-toplevel

    with use_model(model, region):
        try:
            result = provider.complete(
                "What is 17 * 23? Answer with the integer only.",
                model.key,
                seed,
                extra_args={"max_completion_tokens": PROBE_MAX_TOKENS} | extra_args,
                request_timeout=600,
                max_retries=2,
            )
        except Exception as err:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            return {"ok": False, "reasoned": False, "error": f"{type(err).__name__}: {err}"[:600]}
    return {
        "ok": True,
        "reasoned": reasoned(result.reasoning),
        "content": result.content[:80],
        "reasoning_chars": len(result.reasoning or ""),
        "finish_reason": result.finish_reason,
        "completion_tokens": result.completion_tokens,
    }


def pick_reasoning_args(model: BedrockModel, region: str) -> tuple[dict, list[dict]]:
    """The first of the model's reasoning candidates that yields a reasoned answer.

    Returns
    -------
    tuple[dict, list[dict]]
        The chosen fields and every probe made.

    Raises
    ------
    RuntimeError
        If no candidate yields reasoning: the study must not run unreasoned.
    """
    tried = []
    for args in model.reasoning_candidates:
        result = probe(model, region, args) | {"args": args}
        tried.append(result)
        if result["reasoned"]:
            return args, tried
    raise RuntimeError(f"{model.key}: no reasoning candidate worked: {tried}")


# ---------------------------------------------------------------------- bucket


def _join_key(*parts: str) -> str:
    """Join key segments with single slashes, skipping empty ones."""
    return "/".join(p.strip("/") for p in parts if p.strip("/"))


def _s3(region: str) -> Any:
    """An uncached S3 client, as ``S3ResultsStore`` builds one: rotated credentials apply."""
    return _aws.fresh_client("s3", region)


def _list_objects(client: Any, bucket: str, prefix: str) -> list[dict]:
    """Every object under ``prefix``, in key order (paginated)."""
    out: list[dict] = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        out += page.get("Contents", [])
    return sorted(out, key=lambda obj: obj["Key"])


def _key_exists(client: Any, bucket: str, key: str) -> bool:
    """Whether the exact key exists; one listing, so a credential error is not read as absence."""
    # Design: an exact key sorts before every longer key that shares it as a prefix, so
    # ``MaxKeys=1`` is enough to see it.
    resp = client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    return any(obj["Key"] == key for obj in resp.get("Contents", []))


def _put_new(client: Any, bucket: str, key: str, body: bytes) -> None:
    """Write ``body`` to ``key``, refusing to replace an existing object.

    Raises
    ------
    FileExistsError
        If the key exists.
    """
    # NOTE: check-then-put is not atomic; two writers that pick the same key within the
    # same instant can still collide. Stamps carry microseconds, which makes that remote.
    if _key_exists(client, bucket, key):
        raise FileExistsError(f"refusing to overwrite s3://{bucket}/{key}: the bucket is append-only")
    client.put_object(Bucket=bucket, Key=key, Body=body)


def check_bucket(s3_uri: str, region: str = RESULTS_S3_REGION) -> None:
    """Fail early, with a clear message, if the results bucket cannot be reached.

    Makes one listing (``MaxKeys=1``) under the URI's prefix. The notebook calls this
    before any request that bills inference.

    Parameters
    ----------
    s3_uri : str
        ``s3://bucket[/prefix]``.
    region : str
        Region of the bucket.

    Raises
    ------
    RuntimeError
        If the listing fails (no credentials, no access, wrong region, no network).
    ValueError
        If ``s3_uri`` is malformed.
    """
    from botocore.exceptions import (  # pylint: disable=import-outside-toplevel
        BotoCoreError,
        ClientError,
    )

    bucket, base = parse_s3_uri(s3_uri)
    try:
        _s3(region).list_objects_v2(Bucket=bucket, Prefix=f"{base}/" if base else "", MaxKeys=1)
    except (BotoCoreError, ClientError) as err:
        raise RuntimeError(
            f"cannot list {s3_uri} in {region}: {type(err).__name__}: {err}. "
            "Refresh the AWS credentials, or set RESULTS_S3 = None to keep results local."
        ) from err


def push_file(path: Path, s3_uri: str, rel_key: str, region: str = RESULTS_S3_REGION) -> str:
    """Upload one local file to ``<prefix>/<rel_key>``.

    Parameters
    ----------
    path : Path
        File to upload; it is read whole.
    s3_uri : str
        ``s3://bucket[/prefix]`` of the results store.
    rel_key : str
        Key below the prefix, such as ``probes/probes--<stamp>.json``.
    region : str
        Region of the bucket.

    Returns
    -------
    str
        The full key written.

    Raises
    ------
    FileExistsError
        If the key exists; nothing is uploaded.
    ValueError
        If ``rel_key`` is empty.
    """
    if not rel_key.strip("/"):
        raise ValueError("rel_key must not be empty")
    bucket, base = parse_s3_uri(s3_uri)
    key = _join_key(base, rel_key)
    _put_new(_s3(region), bucket, key, Path(path).read_bytes())
    return key


# ---------------------------------------------------------------------- induction


@dataclass
class ReproLayoutStore(ResultsStore):
    """Local results store in the released-results layout.

    Writes ``<root>/induction/<model>/seed=<seed>/<arm>--<stamp>.yaml``, which
    ``smolbench.induction.repro`` (``select_runs``, ``load_cells``, ``report``) reads.
    The built-in ``LocalResultsStore`` uses a different layout.
    """

    root: Path

    def _seed_dir(self, model: str, seed: int) -> Path:
        return self.root / "induction" / model / f"seed={seed}"

    def _runs(self, addr: ReplicateAddress) -> list[Path]:
        if addr.model is None:
            return []
        return sorted(self._seed_dir(addr.model, addr.seed).glob(f"{addr.info}--*.yaml"))

    def exists(self, addr: ReplicateAddress) -> bool:
        return bool(self._runs(addr))

    def dump_marks(self, marks: Marks, addr: ReplicateAddress, run_ts: datetime) -> None:
        if addr.model is None:
            raise ValueError(f"refusing to write {addr!r}: the layout is keyed by model")
        path = self._seed_dir(addr.model, addr.seed) / f"{addr.info}--{format_run_ts(run_ts)}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marks.dumps(), encoding="utf-8")

    def load_marks(self, addr: ReplicateAddress) -> Marks:
        runs = self._runs(addr)
        if not runs:
            raise FileNotFoundError(f"no run for {addr!r} under {self.root}")
        return Marks.loads(runs[0].read_text(encoding="utf-8"))

    def list_seeds(self, model: Optional[str], tag: str, info: str) -> list[int]:
        if model is None:
            return []
        base = self.root / "induction" / model
        return sorted(
            int(d.name.removeprefix("seed="))
            for d in base.glob("seed=*")
            if any(d.glob(f"{info}--*.yaml"))
        )

    def supersede_all(self, addr: ReplicateAddress, reason: str) -> int:
        raise NotImplementedError("re-collection is not supported here; delete the files")

    def describe(self) -> str:
        return f"local {self.root}/induction"


def _load_script(name: str, path: Path) -> ModuleType:
    """Import a non-package script by path and cache it under ``sys.modules[name]``."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_run_study() -> ModuleType:
    """Import ``notebooks/induction/run_study.py`` (not a package) for its quiz factory."""
    return _load_script("smolbench_run_study", REPO_ROOT / "notebooks" / "induction" / "run_study.py")


def induction_quizzes(seed: int, model: str) -> dict[str, tuple]:
    """One replicate's quizzes for every arm in ``INDUCTION_ARMS``.

    ``run_study.make_quizzes`` for the arms of ``run_study.CONDITIONS`` plus the review arm
    of ``periodic.REVIEW_CONDITIONS``. ``CONDITIONS`` is read at call time.

    Parameters
    ----------
    seed : int
        Replicate seed.
    model : str
        Model whose tokenizer pads ``noise_intens`` and ``related_intens``.

    Returns
    -------
    dict[str, tuple]
        Arm name -> that arm's quiz, one per arm of ``CONDITIONS`` and the review arm.
    """
    from smolbench.induction.periodic import (  # pylint: disable=import-outside-toplevel
        REVIEW_CONDITIONS,
    )

    rs = load_run_study()
    return rs.make_quizzes(seed, model, conditions={**rs.CONDITIONS, **REVIEW_CONDITIONS})


def induction_harness(
    models: Sequence[BedrockModel],
    seeds: Sequence[int],
    results_dir: Path = RESULTS_DIR,
    s3_uri: Optional[str] = None,
    s3_region: str = RESULTS_S3_REGION,
):
    """A ``ReplicateHarness`` over the three ICLR arms and the review arm ``related_intens``.

    Writes the released layout. Resume is per arm: a replicate whose three paper arms are
    already stored gets only the review arm's requests.

    Parameters
    ----------
    models : Sequence[BedrockModel]
        Models the harness may run.
    seeds : Sequence[int]
        Replicate seeds (ICLR: 0-29); each is also the decoding seed.
    results_dir : Path
        Local results root; with no ``s3_uri`` the YAMLs go under
        ``<results_dir>/induction/``.
    s3_uri : Optional[str]
        ``s3://bucket[/prefix]`` of the store of record. When set, replicates are written
        (and looked up, for resume) as
        ``<prefix>/induction/<model>/seed=<seed>/<arm>--<stamp>.yaml`` and nothing is
        written locally; ``pull_induction`` mirrors them afterwards. ``None`` writes to
        ``results_dir``.
    s3_region : str
        Region of the bucket.

    Returns
    -------
    ReplicateHarness
        Harness whose store is an ``S3ResultsStore`` (``s3_uri`` given) or a
        ``ReproLayoutStore``.
    """
    from smolbench.evals.replicates import (  # pylint: disable=import-outside-toplevel
        ReplicateHarness,
    )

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
            bucket, base_prefix=base, experiment="induction", region=s3_region
        )
    return harness


#: A replicate file or supersession marker as ``select_runs`` reads it.
_INDUCTION_KEY = re.compile(r"[^/]+/seed=\d+/[^/]+--[^/]+\.(?:yaml|superseded)")


def pull_induction(s3_uri: str, results_dir: Path = RESULTS_DIR, region: str = RESULTS_S3_REGION) -> int:
    """Mirror the bucket's induction replicates into the local released-results layout.

    Copies ``<prefix>/induction/<rest>`` to ``<results_dir>/induction/induction/<rest>``,
    the tree ``smolbench.induction.repro.load_cells(results_dir / "induction")`` reads. A
    local file of the same size is kept, so a repeat pull downloads nothing.

    Both the ``.yaml`` runs and the ``.superseded`` markers (which ``S3ResultsStore`` can
    write beside a run) are copied: ``repro.select_runs`` skips a run that has its marker
    and takes the earliest run left, as ``S3ResultsStore.load_marks`` does. Any other
    object is not copied: ``select_runs`` ignores a file with another suffix but fails on
    a ``seed=`` folder whose name is not an integer.

    Parameters
    ----------
    s3_uri : str
        ``s3://bucket[/prefix]`` of the results store.
    results_dir : Path
        Local mirror root.
    region : str
        Region of the bucket.

    Returns
    -------
    int
        Number of files written.

    Notes
    -----
    Local files that are not in the bucket are left alone. A file of a different size under
    the same name is replaced: the bucket is the store of record.
    """
    bucket, base = parse_s3_uri(s3_uri)
    root = _join_key(base, "induction") + "/"
    client = _s3(region)
    written = 0
    for obj in _list_objects(client, bucket, root):
        rest = obj["Key"][len(root) :]
        if not _INDUCTION_KEY.fullmatch(rest):
            continue
        dest = results_dir / "induction" / "induction" / rest
        if dest.is_file() and dest.stat().st_size == obj["Size"]:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Write beside, then rename, so an interrupted pull never leaves a half file under
        # a run's name (``select_runs`` ignores the ``.part`` suffix).
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(client.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read())
        part.replace(dest)
        written += 1
    return written


def induction_budget(key: str) -> int:
    """The model's ICLR completion budget for induction.

    ``run_study.completion_budget`` over the protocol's seeds: the context limit of the
    ICLR runs less the longest prompt under the model's tokenizer and a template reserve.
    """
    rs = load_run_study()
    return rs.completion_budget(key, range(rs.BASE_SEED, rs.BASE_SEED + rs.N_REPLICATES))


def run_induction(
    harness,
    model: BedrockModel,
    region: str,
    reasoning_args: dict,
    max_parallel: int = 8,
    stream: bool = True,
    budget: Optional[int] = None,
) -> None:
    """Collect every outstanding induction replicate of one model.

    Temperature is not sent: the ICLR induction runs used the server default. ``budget``
    is the completion budget; the default is ``induction_budget(model.key)``.
    """
    budget = induction_budget(model.key) if budget is None else budget
    extra_args = {"max_completion_tokens": budget} | reasoning_args
    with use_model(model, region, stream):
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
    """The prompts of one released ICLR replicate per arm, fetched anonymously.

    Returns
    -------
    dict[str, list[str]]
        Arm -> its 9 ``marks[i].query`` strings (empty if the field is absent).
    """
    import boto3  # pylint: disable=import-outside-toplevel
    import yaml  # pylint: disable=import-outside-toplevel
    from botocore import UNSIGNED  # pylint: disable=import-outside-toplevel
    from botocore.config import Config  # pylint: disable=import-outside-toplevel

    from smolbench.induction import repro  # pylint: disable=import-outside-toplevel

    proto = repro.load_protocol()
    s3 = boto3.client("s3", region_name=proto["region"], config=Config(signature_version=UNSIGNED))
    prefix = f"{proto['prefix']}/{key}/seed={seed}/"
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=proto["bucket"], Prefix=prefix).get("Contents", [])]
    out: dict[str, list[str]] = {}
    # The review arm has no released counterpart.
    for arm in INDUCTION_PAPER_ARMS:
        runs = sorted(k for k in keys if k.rsplit("/", 1)[1].startswith(f"{arm}--") and k.endswith(".yaml"))
        if not runs:
            continue
        body = s3.get_object(Bucket=proto["bucket"], Key=runs[0])["Body"].read()
        marks = yaml.load(body, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))["marks"]
        out[arm] = [m.get("query", "") for m in marks]
    return out


def _expected_extens(intens: str, released: str) -> str:
    """The ``extens`` prompt of this branch, rebuilt from an ``intens`` and a released prompt.

    This branch's ``extens`` context is the intensional rules followed by the listing; the
    released ``extens`` context is the listing only. The prompts of one question share the
    template text:

    - ``intens``   = template head + rules + template tail
    - ``released`` = template head + listing + template tail
    - ``extens``   = template head + rules + listing + template tail

    So the rules are the text of ``intens`` from the end of the template head (where the
    released listing starts) to the start of the template tail, and ``extens`` is those
    rules inserted before the released listing. Both ends are located by the template's
    own text, not by comparing the prompts' common prefix and suffix: rules and listing
    both end in a period and a newline, so a common-suffix match can place the cut one
    line off.

    Raises
    ------
    ValueError
        If the released prompt has no listing, ``intens`` has no template tail after it,
        or the rules block is empty.
    """
    cut = released.find(LISTING_START)
    if cut < 0:
        raise ValueError(f"no listing ({LISTING_START!r}) in the released prompt")
    end = intens.find(QUESTION_START, cut)
    if end < 0:
        raise ValueError(f"no {QUESTION_START!r} after the template head in the intens prompt")
    if end == cut:
        raise ValueError("the intens prompt has no rules block")
    return released[:cut] + intens[cut:end] + released[cut:]


def check_induction_prompts(
    mine: Mapping[str, Sequence[Any]], released: Mapping[str, Sequence[str]], tokenizer: Any
) -> list[dict]:
    """Check this branch's induction prompts against the released ICLR prompts.

    Per arm:

    - ``intens``: byte-identical to the released prompts.
    - ``extens``: this branch's context is the intensional rules and then the listing,
      the released one the listing only. A prompt must equal the released one with the
      rules block of the question's ``intens`` prompt inserted before the listing (that
      is, with the rules block removed it equals the released one), byte for byte.
    - ``noise_intens``: it is padded to the token count of the matching ``extens`` prompt of
      this branch, so it differs from the released text; its token count under
      ``tokenizer`` must equal that ``extens`` prompt's.
    - ``related_intens``: the review arm has no released prompt; ``check_related_prompts``
      checks it against this branch's ``intens`` and ``extens`` prompts.

    Parameters
    ----------
    mine : Mapping[str, Sequence[Any]]
        Arm -> questions with a ``.prompt`` (``induction_quizzes(seed, key)``), in question
        order. Needs ``intens``, ``extens``, ``noise_intens`` and ``related_intens``.
    released : Mapping[str, Sequence[str]]
        Arm -> released prompt strings (``released_queries``). Needs ``intens`` and
        ``extens``; ``noise_intens`` is not compared.
    tokenizer : Any
        The model's own tokenizer, with ``count(text) -> int``.

    Returns
    -------
    list[dict]
        ``check_related_prompts``' per-question report of the review arm (one dict with
        ``added_lines`` and ``pad_tokens`` per question, in question order).

    Raises
    ------
    AssertionError
        On the first mismatch, naming the arm and the question index; also if an arm is
        missing or has a different number of questions.
    """
    for arm in INDUCTION_PAPER_ARMS:
        if not mine.get(arm):
            raise AssertionError(f"{arm}: no prompts of this branch to check")
        if arm != "noise_intens":
            if not released.get(arm):
                raise AssertionError(f"{arm}: the released file has no prompts")
            if len(released[arm]) != len(mine[arm]):
                raise AssertionError(f"{arm}: {len(mine[arm])} prompts, released {len(released[arm])}")
    for i, (intens, extens, noise) in enumerate(
        zip(mine["intens"], mine["extens"], mine["noise_intens"], strict=True)
    ):
        if intens.prompt != released["intens"][i]:
            raise AssertionError(f"intens[{i}]: differs from the released prompt")
        try:
            expected = _expected_extens(intens.prompt, released["extens"][i])
        except ValueError as err:
            raise AssertionError(f"extens[{i}]: {err}") from err
        if extens.prompt != expected:
            raise AssertionError(
                f"extens[{i}]: not the released prompt with the intens prompt's rules "
                "block inserted before the listing"
            )
        if tokenizer.count(noise.prompt) != tokenizer.count(extens.prompt):
            raise AssertionError(f"noise_intens[{i}]: token count differs from the extens prompt's")
    if not mine.get("related_intens"):
        raise AssertionError("related_intens: no prompts of this branch to check")
    return check_related_prompts(mine["intens"], mine["extens"], mine["related_intens"], tokenizer)


def _permitted_labels(length: int, real_labels: Sequence[str]) -> int:
    """Count the lowercase labels of ``length`` that may be added next to ``real_labels``.

    A label is permitted when it is not a real label and neither contains nor is contained
    in one. Enumerated, not derived: it is the check's own statement of the generator's rule.
    """
    count = 0
    for chars in itertools.product(string.ascii_lowercase, repeat=length):
        label = "".join(chars)
        if not any(r in label or label in r for r in real_labels):
            count += 1
    return count


def check_related_prompts(
    intens: Sequence[Any], extens: Sequence[Any], related: Sequence[Any], tokenizer: Any
) -> list[dict]:
    """Check the ``related_intens`` prompts of one replicate from their text alone.

    The prompts are parsed here and the generator is not called, so this is independent of
    it. A ``related_intens`` prompt is the ``intens`` prompt with irrelevant rule lines
    (``Every {k} positions write {label}.``) and a whitespace pad inserted before the
    question. Per question, in this order:

    - the three sequences have the same length;
    - the real rules (the rule lines of the ``intens`` prompt before the question) exist and
      share one label length ``L0``;
    - the prompt starts with that text, and ends with the ``intens`` prompt's question text;
    - between the two there are only added rule lines, then whitespace;
    - each added line has a real period and a label of lowercase letters, at least ``L0``
      long, that is not a real label and neither contains nor is contained in one;
    - no (period, label) pair repeats;
    - label lengths do not decrease, and a longer label appears only after every permitted
      pair of each shorter length is used.

    After those checks have run for all questions, every question's added lines must be a
    prefix of the longest one's (the stream is shared). Then per question: the token count
    equals that of the ``extens`` prompt, and the whitespace left after the added lines is
    at most ``_MAX_PAD_LINES`` lines' worth of tokens (the generator drops back at most 3
    lines when the pad cannot hit the target; more means the arm pads with whitespace
    instead of rules).

    Parameters
    ----------
    intens, extens, related : Sequence[Any]
        Questions with a ``.prompt``, in question order, of the same replicate.
    tokenizer : Any
        The model's own tokenizer, with ``count(text) -> int``.

    Returns
    -------
    list[dict]
        Per question, in order: ``{"added_lines": number of added rule lines,
        "pad_tokens": tokens of the whitespace pad}``.

    Raises
    ------
    AssertionError
        On the first failed check, with a message starting ``related_intens[i]: `` (or
        ``related_intens: `` for the length check) that names the problem.

    Notes
    -----
    The permitted-pair count at a length below the longest label is enumerated
    (``26**length`` strings), and only when a longer label appears.
    """
    if not len(intens) == len(extens) == len(related):
        raise AssertionError(
            f"related_intens: {len(intens)} intens, {len(extens)} extens and "
            f"{len(related)} related_intens prompts; expected the same number"
        )
    # Phase 1: per-question structure, before any cross-question or token check.
    parsed = []
    for i, (base, rel) in enumerate(zip(intens, related)):
        tag = f"related_intens[{i}]: "
        base_text, rel_text = base.prompt, rel.prompt
        q = base_text.find(QUESTION_START)
        if q < 0:
            raise AssertionError(f"{tag}the intens prompt has no question text ({QUESTION_START!r})")
        head = base_text[:q]
        real = _RULE_LINE.findall(head)
        if not real:
            raise AssertionError(f"{tag}no rules in the intens prompt's head")
        real_labels = [label for _k, label in real]
        real_periods = {int(k) for k, _label in real}
        base_len = len(real_labels[0])
        if any(len(label) != base_len for label in real_labels):
            raise AssertionError(f"{tag}the real rules' labels differ in length")
        if not rel_text.startswith(head):
            raise AssertionError(f"{tag}does not start with the intens prompt's rules")
        t = rel_text.rfind(QUESTION_START)
        if t < 0 or rel_text[t:] != base_text[q:]:
            raise AssertionError(f"{tag}question text differs from the intens prompt's")
        middle = _RELATED_MIDDLE.fullmatch(rel_text, len(head), t)
        if middle is None:
            raise AssertionError(f"{tag}between the rules and the question is neither rule lines nor whitespace")
        added = middle.group(1)
        pairs = [(int(k), label) for k, label in _RULE_LINE.findall(added)]
        for k, label in pairs:
            if k not in real_periods:
                raise AssertionError(f"{tag}period {k} is not a real period {sorted(real_periods)}")
            if (
                len(label) < base_len
                or any(r in label or label in r for r in real_labels)
            ):
                raise AssertionError(
                    f"{tag}label {label!r} is shorter than the real labels, or is a real "
                    "label, or contains or is contained in one"
                )
        if len(set(pairs)) != len(pairs):
            dup = next(p for p in pairs if pairs.count(p) > 1)
            raise AssertionError(f"{tag}pair {dup} repeats")
        lengths = [len(label) for _k, label in pairs]
        for before, after in zip(lengths, lengths[1:]):
            if after < before:
                raise AssertionError(
                    f"{tag}a length-{before} label comes before the length-{after} pool "
                    "is used up (label lengths must not decrease)"
                )
        if lengths and max(lengths) > base_len:
            # A longer label is allowed only once every shorter pair is used.
            for short in range(base_len, max(lengths)):
                used = len({p for p in pairs if len(p[1]) == short})
                pool = _permitted_labels(short, real_labels) * len(real_periods)
                if used != pool:
                    raise AssertionError(
                        f"{tag}a length-{max(lengths)} label appears before the length-{short} "
                        f"pool is used up ({used} of {pool} pairs)"
                    )
        parsed.append((head, t, added, real))
    # Phase 2: one stream, so every added block is a prefix of the longest (first on ties).
    reference = max((p[2] for p in parsed), key=len)
    for i, (_head, _t, added, _real) in enumerate(parsed):
        if not reference.startswith(added):
            raise AssertionError(
                f"related_intens[{i}]: added lines are not a prefix of the stream the other "
                "questions share"
            )
    # Phase 3: token count of the extens prompt, and a pad that is under a few lines.
    report = []
    for i, (ext, rel, (head, t, added, real)) in enumerate(zip(extens, related, parsed)):
        tag = f"related_intens[{i}]: "
        rel_text = rel.prompt
        total, target = tokenizer.count(rel_text), tokenizer.count(ext.prompt)
        if total != target:
            raise AssertionError(f"{tag}token count {total} differs from the extens prompt's {target}")
        pad_tokens = total - tokenizer.count(rel_text[: len(head)] + added + rel_text[t:])
        lines = [f"Every {k} positions write {label}.\n" for k, label in real]
        lines += added.splitlines(keepends=True)
        line_tokens = max(tokenizer.count(line) for line in lines)
        if pad_tokens > _MAX_PAD_LINES * line_tokens:
            raise AssertionError(
                f"{tag}leftover whitespace of {pad_tokens} tokens exceeds {_MAX_PAD_LINES} "
                f"lines of {line_tokens} tokens"
            )
        report.append({"added_lines": len(added.splitlines()), "pad_tokens": pad_tokens})
    return report


def induction_reasoning_report(results_dir: Path = RESULTS_DIR) -> dict[tuple[str, str], dict]:
    """Per (model, arm): replicates, marks, unreasoned marks and ungradable (null) marks."""
    import yaml  # pylint: disable=import-outside-toplevel

    from smolbench.induction import repro  # pylint: disable=import-outside-toplevel

    out: dict[tuple[str, str], dict] = collections.defaultdict(collections.Counter)
    runs = repro.select_runs(results_dir / "induction", INDUCTION_ARMS)
    for (model, _seed, arm), path in sorted(runs.items()):
        marks = yaml.safe_load(path.read_text(encoding="utf-8"))["marks"]
        c = out[(model, arm)]
        c["replicates"] += 1
        c["marks"] += len(marks)
        c["unreasoned"] += sum(not reasoned(m.get("reasoning")) for m in marks)
        c["null_score"] += sum(m.get("score") is None for m in marks)
        # An answer left in the reasoning channel: reasoning came back, the response is empty.
        c["empty_response"] += sum(
            reasoned(m.get("reasoning")) and not (m.get("response") or "").strip() for m in marks
        )
        for m in marks:
            c[f"compliance:{m.get('compliance')}"] += 1
    return {k: dict(v) for k, v in out.items()}


# --------------------------------------------------------------------------- horn


def load_sweep() -> ModuleType:
    """Import ``scripts/deduction/horn/sweep.py`` (not a package) for its cell runner."""
    return _load_script("smolbench_horn_sweep", REPO_ROOT / "scripts" / "deduction" / "horn" / "sweep.py")


def horn_m(key: str) -> int:
    """The model's ICLR chain length."""
    from smolbench.deduction.horn import repro  # pylint: disable=import-outside-toplevel

    return int(repro.model_entry(key)["m"])


def render_horn_rung(
    m: int, seeds: Sequence[int], rungs_dir: Path = RUNGS_DIR, arms: Sequence[str] = HORN_ARMS
) -> Path:
    """Render rung ``m<m>`` for ``seeds`` and ``arms`` and check it against the ICLR digests.

    ``<rung>/s<seed>/<arm>/prompt.md`` exists for every requested arm afterwards, and for
    the four paper arms, which the digest check reads whatever was requested. An arm
    already rendered is kept; one that is missing (say, a review arm added to a rung that
    holds only the paper arms) is rendered into the existing seed folder. The theory is
    rebuilt from the protocol's parameters, so the paper arms stay byte-identical to the
    ICLR rung. ``repro.render_rung`` renders the four paper arms only, so this calls the
    renderer it uses (``cli.write_seed``) with the requested arms.

    Parameters
    ----------
    m : int
        Chain length.
    seeds : Sequence[int]
        Theory seeds.
    rungs_dir : Path
        Folder that holds ``m<m>``.
    arms : Sequence[str]
        Arms to render; any of ``render.ALL_ARMS``.

    Returns
    -------
    Path
        The rung folder.

    Raises
    ------
    ValueError
        If an arm is not one of ``render.ALL_ARMS``.
    RuntimeError
        If a seed differs from the ICLR rung (checked on the paper arms; an ``m`` the
        protocol does not pin fails here, as in ``repro.verify_rung``).
    """
    from smolbench.deduction.horn import render as horn_render  # pylint: disable=import-outside-toplevel
    from smolbench.deduction.horn import repro  # pylint: disable=import-outside-toplevel
    from smolbench.deduction.horn.cli import (  # pylint: disable=import-outside-toplevel
        build_theory,
        write_seed,
    )

    for arm in arms:
        horn_render.check_arm(arm)
    # The digest check below reads the four paper arms, so they are rendered with any request.
    arms = tuple(dict.fromkeys([*arms, *horn_render.ARMS]))
    rung = rungs_dir / f"m{m}"
    proto = repro.load_protocol()
    tok = None
    for seed in seeds:
        sd = rung / f"s{seed:04d}"
        todo = [
            arm
            for arm in arms
            if not all((sd / arm / name).exists() for name in repro.ARM_FILES)
        ]
        if not todo:
            continue
        tok = tok or horn_render.Tokenizer()
        write_seed(rung, build_theory(seed, m, proto["height"], proto["alt_per_lemma"]), todo, tok)
    problems = repro.verify_rung(rung, m, list(seeds))
    if problems:
        raise RuntimeError(f"rung m{m} differs from the ICLR rung: {problems[:5]}")
    return rung


#: Characters a rows-file label may hold: the label becomes part of a file name.
HORN_LABEL = re.compile(r"[A-Za-z0-9._-]+")


def horn_rows_path(key: str, results_dir: Path = RESULTS_DIR, label: Optional[str] = None) -> Path:
    """Rows file for one model, or a labelled working copy of it.

    ``horn/<key>.jsonl`` is the file the reports read. With ``label``, the file is
    ``horn/<key>--<label>.jsonl`` next to it, so that a second process of the same model
    can hold its own rows lock (``run_horn`` locks the rows file, one process per file).

    Parameters
    ----------
    key : str
        Roster key of the model.
    results_dir : Path
        Local mirror root.
    label : Optional[str]
        ``None`` for the main file; otherwise only ``A-Za-z0-9._-`` (no path separator).

    Returns
    -------
    Path
        The rows file; neither it nor its folder is created.

    Raises
    ------
    ValueError
        If ``label`` is empty or holds a character outside ``A-Za-z0-9._-``.

    Examples
    --------
    >>> horn_rows_path("m", Path("r")).as_posix()
    'r/horn/m.jsonl'
    >>> horn_rows_path("m", Path("r"), "east-2").as_posix()
    'r/horn/m--east-2.jsonl'
    """
    if label is None:
        return results_dir / "horn" / f"{key}.jsonl"
    if not HORN_LABEL.fullmatch(label):
        raise ValueError(f"rows label must be non-empty and use only A-Za-z0-9._-, got {label!r}")
    return results_dir / "horn" / f"{key}--{label}.jsonl"


def _row_lines(text: str) -> list[str]:
    """Non-blank lines of a rows file, split on ``\\n`` only.

    ``str.splitlines`` would also split on U+2028 and U+0085, which ``json.dumps``
    (``ensure_ascii=False``) leaves unescaped inside a row's text.
    """
    return [line for line in text.split("\n") if line.strip()]


def _dump_row(row: dict) -> str:
    """One row as a single JSON line that ``str.splitlines`` readers cannot split.

    ``json.dumps`` (``ensure_ascii=False``) leaves U+0085, U+2028 and U+2029 raw inside
    strings. ``sweep.done_keys`` and ``stats.load_rows`` split on them, so a row holding
    one would never count as done and would be billed again on every run.
    """
    line = json.dumps(row, ensure_ascii=False)
    for ch in ("\x85", "\u2028", "\u2029"):
        line = line.replace(ch, f"\\u{ord(ch):04x}")
    return line


def _horn_parts(client: Any, bucket: str, prefix: str) -> list[str]:
    """Keys of the row parts under ``prefix``, in key (that is, stamp) order."""
    return [
        obj["Key"]
        for obj in _list_objects(client, bucket, prefix)
        if "/" not in obj["Key"][len(prefix) :]
        and obj["Key"][len(prefix) :].startswith("rows--")
        and obj["Key"].endswith(".jsonl")
    ]


def _part_lines(client: Any, bucket: str, key: str) -> list[str]:
    """The rows of one part."""
    return _row_lines(client.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8"))


def _remote_horn_lines(client: Any, bucket: str, base: str, key: str) -> Iterator[str]:
    """Yield every row line of ``key`` in the bucket, in part-key and line order."""
    prefix = _join_key(base, "deduction", "horn", key) + "/"
    for part in _horn_parts(client, bucket, prefix):
        yield from _part_lines(client, bucket, part)


def _local_text(out: Path) -> str:
    """A local rows file as text, ``""`` when it does not exist (bytes, so no newline translation)."""
    return out.read_bytes().decode("utf-8") if out.exists() else ""


def pull_horn_rows(
    key: str,
    s3_uri: str,
    results_dir: Path = RESULTS_DIR,
    region: str = RESULTS_S3_REGION,
    out: Optional[Path] = None,
) -> int:
    """Append the bucket's rows of one model to the local rows file.

    Reads every part under ``<prefix>/deduction/horn/<key>/`` in key order and appends
    each line that the local file does not already contain (exact match, so a line that
    two parts share is appended once).

    Parameters
    ----------
    key : str
        Roster key of the model.
    s3_uri : str
        ``s3://bucket[/prefix]`` of the results store.
    results_dir : Path
        Local mirror root; sets the default ``out``.
    region : str
        Region of the bucket.
    out : Optional[Path]
        Rows file; default ``horn_rows_path(key, results_dir)``.

    Returns
    -------
    int
        Number of lines appended.

    Notes
    -----
    Every part is downloaded on every call, so the cost grows with the bucket. The file is
    only ever appended to. If its last line is unterminated (a crash mid-write), a newline
    is written first so the first new row is not glued to the fragment.
    """
    bucket, base = parse_s3_uri(s3_uri)
    out = out or horn_rows_path(key, results_dir)
    client = _s3(region)
    text = _local_text(out)
    have = set(_row_lines(text))
    new: list[str] = []
    for line in _remote_horn_lines(client, bucket, base, key):
        if line not in have:
            have.add(line)
            new.append(line)
    if new:
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("ab") as fh:
            fh.write((("\n" if text and not text.endswith("\n") else "") + "".join(f"{x}\n" for x in new)).encode())
    return len(new)


def push_horn_rows(
    key: str,
    s3_uri: str,
    results_dir: Path = RESULTS_DIR,
    region: str = RESULTS_S3_REGION,
    out: Optional[Path] = None,
) -> Optional[str]:
    """Upload the local rows of one model that the bucket does not have, as one new part.

    The part is ``<prefix>/deduction/horn/<key>/rows--<stamp>.jsonl`` with the stamp from
    ``format_run_ts(utcnow())``. If that key exists (another machine pushed in the same
    instant), the stamp moves on one second at a time to the first free one; nothing in the
    bucket is overwritten.

    Parameters
    ----------
    key : str
        Roster key of the model.
    s3_uri : str
        ``s3://bucket[/prefix]`` of the results store.
    results_dir : Path
        Local mirror root; sets the default ``out``.
    region : str
        Region of the bucket.
    out : Optional[Path]
        Rows file; default ``horn_rows_path(key, results_dir)``.

    Returns
    -------
    Optional[str]
        The key written, or ``None`` (and no upload) when every local line is already in
        some part, or the file is missing or empty.

    Notes
    -----
    Every part is downloaded to find which lines it holds. An unterminated last line (a
    crash mid-write) is left out: the bucket is append-only, so a fragment would stay.
    """
    bucket, base = parse_s3_uri(s3_uri)
    out = out or horn_rows_path(key, results_dir)
    client = _s3(region)
    prefix = _join_key(base, "deduction", "horn", key) + "/"
    remote = set(_remote_horn_lines(client, bucket, base, key))
    # dict.fromkeys: each missing line once, in file order.
    text = _local_text(out)
    whole = text if text.endswith("\n") else text[: text.rfind("\n") + 1]
    new = [line for line in dict.fromkeys(_row_lines(whole)) if line not in remote]
    if not new:
        return None
    when = utcnow()
    while _key_exists(client, bucket, f"{prefix}rows--{format_run_ts(when)}.jsonl"):
        when += timedelta(seconds=1)
    part = f"{prefix}rows--{format_run_ts(when)}.jsonl"
    _put_new(client, bucket, part, "".join(f"{line}\n" for line in new).encode("utf-8"))
    return part


def _cell_key(row: dict) -> tuple:
    """Resume key of a Horn row, as ``sweep.done_keys`` builds it (model, rung, arm, seed, rep)."""
    return tuple(row.get(f) for f in ("model", "rung", "arm", "seed", "rep"))


def count_horn_duplicates(
    key: str,
    s3_uri: str,
    rows: Sequence[dict],
    region: str = RESULTS_S3_REGION,
) -> int:
    """Count rows that the bucket holds next to another row for the same cell.

    Two processes of one model that were given overlapping cells each bill those cells
    and each push a row for them; neither sees the other's row before it starts. A row
    in ``rows`` is a duplicate when the bucket holds a different line with the same
    (model, rung, arm, seed, rep) and a verdict other than ``exception``. An
    ``exception`` row never covers a cell (``sweep.done_keys`` repeats those cells), so a
    retry after a failure is not counted.

    Parameters
    ----------
    key : str
        Roster key of the model.
    s3_uri : str
        ``s3://bucket[/prefix]`` of the results store.
    rows : Sequence[dict]
        Rows a call wrote, with the ``provider`` field, as ``run_horn`` returns them. They
        must already be pushed; a row the bucket lacks is not found and not counted.
    region : str
        Region of the bucket.

    Returns
    -------
    int
        Number of rows in ``rows`` that are duplicates.

    Notes
    -----
    Every part is downloaded. If both rows of a pair belong to ``rows`` (one call ran a
    cell twice) each counts. Lines that are not JSON objects are ignored.
    """
    bucket, base = parse_s3_uri(s3_uri)
    client = _s3(region)
    by_cell: dict[tuple, list[tuple[str, Any]]] = collections.defaultdict(list)
    for line in _remote_horn_lines(client, bucket, base, key):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            by_cell[_cell_key(row)].append((line, row.get("verdict")))
    return sum(
        1
        for row in rows
        if any(
            line != _dump_row(row) and verdict != "exception"
            for line, verdict in by_cell.get(_cell_key(row), ())
        )
    )


def _ramp_clock() -> float:
    """Monotonic seconds for ``_Ramp``; a function so that a test can observe it."""
    return time.monotonic()


class _Ramp:
    """A limit on cells in flight that starts low and doubles at a fixed interval.

    ``acquire`` is called by a pool thread that is about to start a cell. It waits until
    fewer than ``limit()`` cells are in flight, or until the stop flag is set or the
    deadline has passed. ``limit()`` is ``start * 2 ** n`` (at most ``ceiling``) after
    ``n`` whole intervals since construction, so the first ``interval_s`` seconds run at
    most ``start`` cells.

    Design: a condition variable, not polling. A waiter sleeps until a cell finishes
    (``release``), the next doubling, the deadline or ``wake`` (the stop flag), whichever
    is first, so it neither spins nor starts a cell late. The pool keeps ``ceiling``
    threads; a limit on the pool size alone could not shrink or grow while it runs.
    """

    #: Added to a computed sleep so that a waiter wakes just after a boundary, not just before it.
    _SLACK_S = 0.001

    def __init__(self, start: int, ceiling: int, interval_s: float) -> None:
        self.start, self.ceiling, self.interval_s = start, ceiling, interval_s
        self._t0 = _ramp_clock()
        self._cond = threading.Condition()
        self._running = 0

    def limit(self) -> int:
        """Cells allowed in flight now."""
        steps = int((_ramp_clock() - self._t0) // self.interval_s)
        # The exponent is capped: the result is clamped to ``ceiling`` long before 2**62.
        return min(self.ceiling, self.start * 2 ** min(steps, 62))

    def _seconds_to_next_step(self) -> Optional[float]:
        """Seconds until the limit next doubles; ``None`` once it is at ``ceiling``."""
        if self.limit() >= self.ceiling:
            return None
        return self.interval_s - (_ramp_clock() - self._t0) % self.interval_s + self._SLACK_S

    def acquire(self, stop: threading.Event, deadline: Optional[datetime]) -> bool:
        """Wait for a free slot and take it.

        Returns
        -------
        bool
            ``True`` with a slot taken (the caller must ``release`` it), ``False`` with no
            slot when ``stop`` is set or ``deadline`` has passed.
        """
        with self._cond:
            while True:
                if stop.is_set() or (deadline is not None and utcnow() >= deadline):
                    return False
                if self._running < self.limit():
                    self._running += 1
                    return True
                sleeps = [] if deadline is None else [(deadline - utcnow()).total_seconds()]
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

    Raised after the cells not yet started were dropped, the running ones finished and
    the final push was made, so every row collected is on disk and in the bucket. The
    message carries the failure count and the error text of the last failed row.
    """


def run_horn(  # pylint: disable=too-many-arguments,too-many-locals,too-many-statements,too-many-branches
    model: BedrockModel,
    region: str,
    reasoning_args: dict,
    rung: Path,
    seeds: Sequence[int],
    reps: int,
    concurrency: int = 8,
    out: Optional[Path] = None,
    stream: bool = True,
    arms: Sequence[str] = HORN_ARMS,
    s3_uri: Optional[str] = None,
    s3_region: str = RESULTS_S3_REGION,
    push_every: int = 200,
    max_tokens: int = HORN_MAX_TOKENS,
    deadline: Optional[datetime] = None,
    max_consecutive_failures: int = 8,
    rep_indices: Optional[Sequence[int]] = None,
    ramp_start: Optional[int] = None,
    ramp_minutes: float = 30,
) -> list[dict]:
    """Run and score every outstanding Horn cell of one model with ``sweep.run_cell``.

    The decoding seed is the replicate index and the temperature is 0.7, as in the ICLR
    protocol. Rows already in ``out`` (other than ``exception`` rows) are skipped.

    With ``s3_uri``, the bucket is the store of record. Once the rows lock is held, the
    bucket's rows are pulled into ``out`` so that resume sees rows collected on any
    machine. New rows are pushed as one part after every ``push_every`` of them, and
    again in a ``finally``, so an interrupted run keeps what it collected.

    ``rep_indices`` and a distinct ``out`` let two processes collect one model's cells at
    once (for example two regions: one runs replicate 1, the other replicates 0 and 2, so
    every arm has the same mix of regions). Each process pulls the bucket's rows into its
    own ``out`` before it chooses cells, so it sees what the other has pushed, and each
    pushes only rows the bucket lacks. The caller must give the processes disjoint cells;
    two lines of output make an overlap visible (see Notes).

    ``ramp_start`` makes the load rise gently: during the first ``ramp_minutes`` after
    the cells start, at most ``ramp_start`` of them run at once, and the limit doubles
    every ``ramp_minutes`` until it reaches ``concurrency``.

    Two limits end a run early without losing rows. After ``deadline`` no new cell is
    started (the run returns normally; a rerun sends the rest). After
    ``max_consecutive_failures`` rows in a row with verdict ``exception`` (an expired
    token, an unknown model, a persistent 4xx) the run stops and raises
    ``HornRunStopped``. In both cases the cells running at that moment finish and keep
    their rows, and the final push is made.

    Parameters
    ----------
    model : BedrockModel
        Model to run; ``bedrock_id`` must be resolved.
    region : str
        Bedrock region.
    reasoning_args : dict
        Reasoning fields to send.
    rung : Path
        Rendered rung (``render_horn_rung``) holding a prompt for every arm in ``arms``.
    seeds : Sequence[int]
        Theory seeds.
    reps : int
        Replicates per (arm, seed).
    concurrency : int
        Parallel requests.
    out : Optional[Path]
        Local rows file; default ``horn_rows_path(model.key)``.
    stream : bool
        Stream responses.
    arms : Sequence[str]
        Arms to run; cells of an arm with no rendered prompt are not run.
    s3_uri : Optional[str]
        ``s3://bucket[/prefix]`` of the store of record; ``None`` keeps rows local only.
    s3_region : str
        Region of the bucket.
    push_every : int
        New rows per push; at least 1.
    max_tokens : int
        Output cap requested; ``sweep.run_cell`` cuts it per cell so that prompt and
        output fit ``HORN_CONTEXT_LENGTH``.
    deadline : Optional[datetime]
        Timezone-aware instant. A cell that has not started by then sends no request and
        writes no row; ``None`` means no deadline.
    max_consecutive_failures : int
        Rows with verdict ``exception`` in a row (in the order they were written) that
        stop the run; a row with any other verdict resets the count. ``0`` disables the
        check.
    rep_indices : Optional[Sequence[int]]
        Replicate indices to run; ``None`` runs every replicate in ``range(reps)``. The
        decoding seed of a cell is still its replicate index. An empty sequence runs
        nothing.
    ramp_start : Optional[int]
        Cells allowed in flight at first, from 1 to ``concurrency``; ``None`` means no
        ramp (``concurrency`` from the start).
    ramp_minutes : float
        Minutes between doublings of the limit; positive and finite. Used only with
        ``ramp_start``.

    Returns
    -------
    list[dict]
        The rows written by this call.

    Raises
    ------
    ValueError
        If the Bedrock id is unresolved, ``push_every`` is below 1,
        ``max_consecutive_failures`` is negative, ``deadline`` is naive, an entry of
        ``rep_indices`` is outside ``range(reps)``, ``ramp_start`` is outside
        ``1..concurrency``, or ``ramp_minutes`` is not positive and finite while
        ``ramp_start`` is set.
    RuntimeError
        If another sweep holds the rows lock.
    HornRunStopped
        If ``max_consecutive_failures`` rows in a row were ``exception`` rows. Raised
        after the final push.

    Notes
    -----
    Before the first request, a line says how many of this call's cells (after the
    ``arms``, ``seeds`` and ``rep_indices`` filters) are already done in ``out`` once the
    bucket's rows are pulled. After the final push, with ``s3_uri``, a line says how many
    rows this call wrote for cells that another row in the bucket also covers
    (``count_horn_duplicates``). Both are zero for processes with disjoint cells. A line
    saying how many cells were left unstarted is printed when there are any.

    The rows lock is per ``out`` file, so two processes of one model need different
    ``out`` files (``horn_rows_path(key, label=...)``). Do not refresh the main rows file
    with ``pull_horn_rows`` while a process holds it: the pull does not take the lock.
    """
    from botocore.exceptions import (  # pylint: disable=import-outside-toplevel
        BotoCoreError,
        ClientError,
    )

    from smolbench.evals.openai_compat import (  # pylint: disable=import-outside-toplevel
        ChatClient,
    )

    if model.bedrock_id is None:
        raise ValueError(f"{model.key}: resolve the Bedrock id first (resolve_ids)")
    if push_every < 1:
        raise ValueError(f"push_every must be >= 1, got {push_every}")
    if max_consecutive_failures < 0:
        raise ValueError(f"max_consecutive_failures must be >= 0, got {max_consecutive_failures}")
    if deadline is not None and deadline.utcoffset() is None:
        # A naive deadline would raise a TypeError in a worker thread at the first compare.
        raise ValueError(f"deadline must be timezone-aware, got {deadline!r}")
    wanted = None if rep_indices is None else set(rep_indices)
    if wanted is not None and not wanted <= set(range(reps)):
        outside = sorted(wanted - set(range(reps)))
        raise ValueError(f"rep_indices must lie in range({reps}), got {outside} outside it")
    if ramp_start is not None:
        if not 1 <= ramp_start <= concurrency:
            raise ValueError(f"ramp_start must be between 1 and concurrency ({concurrency}), got {ramp_start}")
        if not 0 < ramp_minutes < float("inf"):
            raise ValueError(f"ramp_minutes must be positive and finite, got {ramp_minutes}")
    sweep = load_sweep()
    out = out or horn_rows_path(model.key)
    out.parent.mkdir(parents=True, exist_ok=True)
    st = sweep.Settings(
        model=model.bedrock_id,
        spec_key=model.key,
        extra_args={"max_tokens": max_tokens, "temperature": HORN_TEMPERATURE} | reasoning_args,
        context_length=HORN_CONTEXT_LENGTH,
        scoring=HORN_SCORING,
        timeout=max(900, max_tokens // 10),
        max_retries=8,
        system_prompt=None,
    )
    url = f"{base_url(model, region)}/chat/completions"
    client = ChatClient(
        name="horn-bedrock",
        env_prefix="HORN",
        connection=lambda _: (url, os.environ["AWS_BEARER_TOKEN_BEDROCK"]),
        context_length=lambda _: HORN_CONTEXT_LENGTH,
        retry_backoff_s=30,
        read_timeout_s=st.timeout,
    )
    fh = sweep.lock_rows(out)
    if fh is None:
        raise RuntimeError(f"{out} is locked by another sweep")
    rows: list[dict] = []
    with fh:
        # Pull under the lock and before ``done_keys``: another process cannot append
        # meanwhile, and the cells another machine finished are not run again.
        if s3_uri is not None:
            pull_horn_rows(model.key, s3_uri, region=s3_region, out=out)
        done = sweep.done_keys(out)
        # Each arm once: a repeated arm would run and bill every cell twice.
        cells = sweep.cells_in(rung, list(dict.fromkeys(arms)), list(seeds), reps)
        if wanted is not None:
            cells = [c for c in cells if c.rep in wanted]
        todo = [c for c in cells if (st.model,) + c.key not in done]
        # The overlap guard, first half: a process that was given cells that the other
        # process already pushed sees them here, before it bills anything.
        print(
            f"{model.key}: {len(cells) - len(todo)} of {len(cells)} cells of this call are already done "
            f"(rows file after the pull); {len(todo)} to run"
        )
        # Design: the deadline and the stop flag are checked in the worker, at the moment a
        # cell is about to start. Pool threads take queued cells on their own, so a check
        # in the result loop alone would let them start cells after the deadline.
        stop = threading.Event()
        # Design: the ramp is a limit checked when a cell is about to start, not a smaller
        # pool, so the deadline and the stop flag keep their meaning while a thread waits.
        # A ramp that starts at ``concurrency`` limits nothing, so none is built.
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
                return None  # the stop flag or the deadline came while it waited
            try:
                return sweep.run_cell(client, cell, st)
            finally:
                ramp.release()

        stopped: Optional[str] = None
        with _env(HORN_STREAM_COMPLETIONS="1" if stream else "0"), ThreadPoolExecutor(concurrency) as pool:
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
                    if max_consecutive_failures and failures >= max_consecutive_failures:
                        # Workers may pick a cell before the cancel below; the flag stops them.
                        halt()
                        stopped = (
                            f"{model.key}: {failures} consecutive cells failed; "
                            f"last error: {row.get('reason')}"
                        )
                        break
                    if s3_uri is not None and unpushed >= push_every:
                        # The rows are safe on disk; the push after the loop retries.
                        try:
                            push_horn_rows(model.key, s3_uri, region=s3_region, out=out)
                            unpushed = 0
                        except (BotoCoreError, ClientError) as err:
                            print(f"{model.key}: periodic push failed, continuing: {err}")
            finally:
                # Cells that have not started are dropped, so an interrupt does not bill
                # the rest of the queue. Cells already running are billed either way, so
                # their rows are kept before the final push. A thread that waits for the
                # ramp counts as started, so it is stopped by the flag, not by the cancel.
                halt()
                for fut in futs:
                    fut.cancel()
                for fut in futs:
                    if fut in kept or fut.cancelled():
                        continue
                    try:
                        keep(fut)
                    except Exception as err:  # pylint: disable=broad-exception-caught
                        print(f"{model.key}: a running cell left no row: {err!r}")
                if s3_uri is not None:
                    try:
                        push_horn_rows(model.key, s3_uri, region=s3_region, out=out)
                    except (BotoCoreError, ClientError) as err:
                        # A run stopped by failures usually has expired credentials, and the
                        # push fails with them. The stop is the error to report.
                        if not stopped:
                            raise
                        print(f"{model.key}: final push failed, the rows are in {out}: {err}")
        # The overlap guard, second half. A failed read is reported, not raised: the rows
        # are on disk and pushed, and the count is only a warning.
        if s3_uri is not None and rows:
            try:
                dups = count_horn_duplicates(model.key, s3_uri, rows, region=s3_region)
                print(
                    f"{model.key}: {dups} of {len(rows)} rows written by this call duplicate "
                    f"cells that another row in the bucket covers"
                )
            except (BotoCoreError, ClientError) as err:
                print(f"{model.key}: could not count duplicate rows: {err}")
        # Every future is done here (the pool has shut down); a cell that returned
        # ``None`` or was cancelled never started.
        unstarted = sum(1 for f in futs if f.cancelled() or (not f.exception() and f.result() is None))
        if unstarted:
            why = "stopped after consecutive failures" if stopped else "deadline passed"
            print(f"{model.key}: {unstarted} of {len(todo)} cells left unstarted ({why})")
        if stopped:
            raise HornRunStopped(stopped)
    return rows


def horn_breakdown(paths: Sequence[Path]) -> dict[tuple[str, str], dict]:
    """Per (model, arm): rows, verdicts, finish reasons and unreasoned rows (exceptions apart)."""
    out: dict[tuple[str, str], dict] = collections.defaultdict(collections.Counter)
    for path in paths:
        for line in _row_lines(Path(path).read_text(encoding="utf-8")):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            c = out[(r.get("spec_key") or r["model"], r["arm"])]
            c["rows"] += 1
            c[f"verdict:{r['verdict']}"] += 1
            if r["verdict"] != "exception":
                c[f"finish:{r.get('finish_reason')}"] += 1
                c["unreasoned"] += not reasoned(r.get("reasoning"))
    return {k: dict(v) for k, v in out.items()}


def horn_reference(
    keys: Sequence[str], path: Path = REVIEW_CELLS
) -> dict[tuple[str, str], dict]:
    """Per (model, arm): pass rate and output length of the published Bedrock Horn cells.

    The cells in `path` ran through the Converse API in us-east-2 with the budget this
    notebook sends (``HORN_MAX_TOKENS``, cut to fit ``HORN_CONTEXT_LENGTH``).

    Parameters
    ----------
    keys : Sequence[str]
        Roster keys. A model with no cell in `path` (Gemma 4 ran on vLLM) is left out.
    path : Path, optional
        The per-cell CSV (columns ``model``, ``m``, ``arm``, ``verdict``,
        ``completion_tokens``).

    Returns
    -------
    dict[tuple[str, str], dict]
        ``cells``; ``m``; ``pass``, the pass rate in percent; and ``tokens_median`` and
        ``tokens_max``, the median and longest completion in tokens.
    """
    wanted = set(keys)
    cells: dict[tuple[str, str], list[tuple[bool, int, int]]] = collections.defaultdict(list)
    with Path(path).open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r["model"] in wanted:
                cells[(r["model"], r["arm"])].append(
                    (r["verdict"] == "success", int(r["completion_tokens"]), int(r["m"]))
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
