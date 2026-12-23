"""Run the induction and Horn studies on Amazon Bedrock for three ladder models.

The notebook ``bedrock_trio.ipynb`` drives this module. Everything here reuses the
existing run code: ``llm_compat.bedrock`` (bedrock-mantle, OpenAI-compatible) sends the
requests, ``ReplicateHarness`` and ``notebooks/induction/run_study.make_quizzes`` run
the induction study, and ``scripts/deduction/horn/sweep.py`` runs and scores the Horn
cells. This module adds only what Bedrock needs on top: the model roster, a per-model
endpoint switch, a results store with the released-results layout, and a check that
every response was reasoned. The induction study also has one opt-in ablation arm,
``related_intens``, next to the three arms of the ICLR table.

The private S3 bucket (``RESULTS_S3``) is the store of record for both studies and
``RESULTS_DIR`` is a local mirror of it that the report cells read. Objects in the bucket
are append-only: every writer here adds a new stamped key and none replaces one.
Pass ``s3_uri=None`` everywhere to keep the results local only.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import importlib.util
import itertools
import json
import logging
import os
import re
import shutil
import string
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

import requests

from smolbench.deduction.horn.render import ALL_ARMS
from smolbench.core import Marks, _aws
from smolbench.core.results_store import (
    ReplicateAddress,
    ResultsStore,
    S3ResultsStore,
    format_run_ts,
    parse_s3_uri,
    utcnow,
)
from smolbench.core.tokenization import WHITESPACE_UNITS

REPO_ROOT = Path(__file__).resolve().parents[2]
ABLATIONS_DIR = REPO_ROOT / "notebooks" / "ablations"
#: Local mirror of the bucket (``RESULTS_S3``), not committed: induction YAMLs and Horn rows.
RESULTS_DIR = ABLATIONS_DIR / "results"
#: Rendered Horn rungs; deterministic and digest-checked, so not committed.
RUNGS_DIR = ABLATIONS_DIR / "rungs"
# Per-cell verdicts of the paper's Bedrock Horn cells and of the ablation arms ``rep`` and
# ``tjunk`` cells (Converse API, us-east-2, 131,072-token output cap).
ABLATION_CELLS = REPO_ROOT / "notebooks" / "deduction" / "ablations" / "bedrock_cells.csv"

MANTLE_URL = "https://bedrock-mantle.{region}.api.aws{path}"
DEFAULT_REGION = "us-east-1"
#: The three induction arms of the ICLR table (``zero`` is left out, as there).
INDUCTION_PAPER_ARMS = ("intens", "noise_intens", "extens")
#: The paper arms, then the ablation arm ``related_intens`` (``periodic.ABLATION_CONDITIONS``).
#: A literal, so that importing this module does not import ``periodic``.
INDUCTION_ARMS = INDUCTION_PAPER_ARMS + ("related_intens",)
#: The arms the paper reports; ``horn_repro.report`` contrasts cover these only.
HORN_PAPER_ARMS = ("lem", "pad", "disc", "both")
#: The paper arms, then the four ablation arms (``render.ALL_ARMS``).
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
    #: Bedrock model id.
    bedrock_id: str
    #: Base path on bedrock-mantle, up to ``/chat/completions``.
    base_path: str
    #: Context window from the Bedrock model card.
    context_length: int
    #: Request fields that switch reasoning on, tried in order by ``pick_reasoning_args``.
    reasoning_candidates: tuple[dict, ...]
    #: Harness tag (``smolbench/core/study_config.toml``).
    tag: str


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


# ------------------------------------------------------- shared by the command lines


def results_location(smoke: bool) -> tuple[str, Path]:
    """The bucket URI and the local mirror folder of a protocol run or a smoke run.

    A smoke run gets its own prefix and folder: the bucket is append-only, so the protocol
    prefix must stay clean. ``RESULTS_DIR`` is read here, at call time.
    """
    if smoke:
        return f"{RESULTS_S3}/{SMOKE_PREFIX}", RESULTS_DIR / SMOKE_PREFIX
    return RESULTS_S3, RESULTS_DIR


_SEED_ITEM = re.compile(r"(\d+)(?:\s*-\s*(\d+))?")


def parse_seeds(text: str) -> list[int]:
    """Parse a seed list such as ``"100-103"``, ``"100,105"``, or ``"0-3,10"`` (argparse type).

    A range ``a-b`` includes both ends. Items are separated by commas; a seed named twice
    is kept once, in the position of its first mention.

    Args:
        text: Seed list of non-negative integers and ranges where ``a <= b``.

    Returns:
        The seeds, in the order given.

    Raises:
        argparse.ArgumentTypeError: If an item is not an integer or a range, a range runs
            backwards, or the list is empty.

    Examples:
        >>> parse_seeds("100-103")
        [100, 101, 102, 103]
        >>> parse_seeds("0-1,5,1")
        [0, 1, 5]
    """
    seeds: list[int] = []
    for item in text.split(","):
        item = item.strip()
        match = _SEED_ITEM.fullmatch(item)
        if match is None:
            raise argparse.ArgumentTypeError(
                f"bad seed list {text!r}: {item!r} is neither an integer nor a range such as 100-199"
            )
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first:
            raise argparse.ArgumentTypeError(f"bad seed list {text!r}: {item!r} ends below its start")
        seeds += range(first, last + 1)
    # dict.fromkeys: each seed once, in first-mention order.
    return list(dict.fromkeys(seeds))


def number(cast: Callable[[str], Any], accept: Callable[[Any], bool], rule: str) -> Callable[[str], Any]:
    """Return an argparse type that parses with ``cast`` and rejects values failing ``accept``."""

    def parse(text: str) -> Any:
        try:
            value = cast(text)
        except ValueError:
            kind = "an integer" if cast is int else "a number"
            raise argparse.ArgumentTypeError(f"{text!r} is not {kind}") from None
        if not accept(value):
            raise argparse.ArgumentTypeError(f"{text!r} {rule}")
        return value

    return parse


positive_int = number(int, lambda value: value >= 1, "must be at least 1")
non_negative_int = number(int, lambda value: value >= 0, "must not be negative")
positive_float = number(float, lambda value: 0 < value < float("inf"), "must be positive and finite")


# --------------------------------------------------------------------------- auth


def mint_token(region: str = DEFAULT_REGION) -> str:
    """Set ``AWS_BEARER_TOKEN_BEDROCK`` to a short-term token minted from the AWS profile.

    An already-set token is kept, so a long-term key or a token minted elsewhere wins.

    Returns:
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
    """Return the model's bedrock-mantle base URL (``.../v1`` or ``.../openai/v1``)."""
    return MANTLE_URL.format(region=region, path=model.base_path)


def list_mantle_models(region: str, path: str = "/v1") -> list[str]:
    """Return model IDs from ``GET /models`` on one bedrock-mantle path.

    Reads ``AWS_BEARER_TOKEN_BEDROCK`` for the bearer token.
    """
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
    """Return the roster, logging a warning for every ID missing from a listing.

    Args:
        listing: IDs from ``GET /models`` (all paths combined).
    """
    for key, model in trio.items():
        if model.bedrock_id not in listing:
            # The probe is the access check: it reports the HTTP error body (such as
            # a 401 for a model not enabled on the account), which says more than
            # an absence from a listing that may not cover every path.
            logging.warning("%s: %r not in GET /models; the probe will check it", key, model.bedrock_id)
    return dict(trio)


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
    """Route ``smolbench.core.llm_compat.provider`` calls to this model on bedrock-mantle.

    ``llm_compat.bedrock`` reads these environment variables on each request, so the roster key
    stays the model name everywhere else (harness tags, tokenizer, result paths) while the
    request body carries the Bedrock ID. Streaming defaults to ``True`` because long
    reasoning responses can outlast an idle non-streamed connection.
    """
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
    """Return whether a response carried reasoning.

    ``ChatClient`` fills ``reasoning`` from ``reasoning_content``/``reasoning`` or, with
    no reasoning channel, from the text before ``</think>``, so this one field covers all
    three ways a server can return it.
    """
    return bool(reasoning and reasoning.strip())


def probe(model: BedrockModel, region: str, extra_args: dict, seed: int = 0) -> dict:
    """Send one short request and report whether it was reasoned.

    Args:
        extra_args: Reasoning fields to send.
        seed: Decoding seed.

    Returns:
        Dict with ``ok``, ``reasoned``, and either ``error`` or ``content``,
        ``reasoning_chars``, ``finish_reason``, and ``completion_tokens``.
    """
    from smolbench.core.llm_compat import provider  # pylint: disable=import-outside-toplevel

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
    """Return the first of the model's reasoning candidates that yields a reasoned answer.

    Returns:
        The chosen fields and every probe result made.

    Raises:
        RuntimeError: If no candidate yields reasoning: the study must not run unreasoned.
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
    """Return an uncached S3 client (matching ``S3ResultsStore``) so rotated credentials apply."""
    return _aws.fresh_client("s3", region)


def list_objects(client: Any, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    """Yield ``(key, size)`` of every object under ``prefix``, following pagination.

    Raises:
        KeyError: If a truncated page names no next page (it would be fetched forever).
    """
    token: dict = {}
    while True:
        page = client.list_objects_v2(Bucket=bucket, Prefix=prefix, **token)
        for obj in page.get("Contents") or []:
            yield obj["Key"], int(obj["Size"])
        if not page.get("IsTruncated"):
            return
        token = {"ContinuationToken": page["NextContinuationToken"]}


def _key_exists(client: Any, bucket: str, key: str) -> bool:
    """Return whether ``key`` exists, using one listing so errors are not read as absence."""
    # Design: an exact key sorts before every longer key that shares it as a prefix, so
    # ``MaxKeys=1`` is enough to see it.
    resp = client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
    return any(obj["Key"] == key for obj in resp.get("Contents", []))


def put_new(client: Any, bucket: str, key: str, body: bytes, **put_args: Any) -> None:
    """Write ``body`` to ``key``, refusing to replace an existing object.

    The put sends ``IfNoneMatch="*"``, so S3 rejects a key that appears after the existence
    check.

    Args:
        put_args: Additional ``put_object`` arguments, such as ``ContentType``.

    Raises:
        FileExistsError: If the key already exists.
    """
    from botocore.exceptions import ClientError  # pylint: disable=import-outside-toplevel

    exists = FileExistsError(f"refusing to overwrite s3://{bucket}/{key}: the bucket is append-only")
    if _key_exists(client, bucket, key):
        raise exists
    try:
        client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*", **put_args)
    except ClientError as err:
        if (
            err.response.get("Error", {}).get("Code") == "PreconditionFailed"
            or err.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412
        ):
            raise exists from err
        raise


def mirror_objects(
    client: Any, bucket: str, prefix: str, dest_of: Callable[[str], Optional[Path]]
) -> int:
    """Copy objects under ``prefix`` to local files and return how many files were written.

    A local file matching the listed size is kept. Other files are written to
    ``<name>.<random>.part`` and renamed, so an interrupted copy never leaves a partial
    file under its final name.

    Args:
        dest_of: Maps an object key to its local path, or ``None`` to skip it.
    """
    written = 0
    for key, size in list_objects(client, bucket, prefix):
        dest = dest_of(key)
        if dest is None or (dest.is_file() and dest.stat().st_size == size):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.part")
        try:
            with part.open("xb") as out:
                shutil.copyfileobj(client.get_object(Bucket=bucket, Key=key)["Body"], out)
            part.replace(dest)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        written += 1
    return written


def check_bucket(s3_uri: str, region: str = RESULTS_S3_REGION) -> None:
    """Fail early with a clear message if the results bucket cannot be reached.

    Makes one listing (``MaxKeys=1``) under the URI's prefix. The notebook calls this
    before any request that bills inference.

    Args:
        s3_uri: Bucket URI (``s3://bucket[/prefix]``).

    Raises:
        RuntimeError: If the listing fails (no credentials, no access, wrong region, or no
            network).
        ValueError: If ``s3_uri`` is malformed.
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
    key = _join_key(base, rel_key)
    put_new(_s3(region), bucket, key, Path(path).read_bytes())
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
    """Return one replicate's quizzes for every arm in ``INDUCTION_ARMS``.

    Calls ``run_study.make_quizzes`` for ``run_study.CONDITIONS`` plus the ablation arm of
    ``periodic.ABLATION_CONDITIONS``. ``CONDITIONS`` is read at call time.

    Args:
        seed: Replicate seed.
        model: Model whose tokenizer pads ``noise_intens`` and ``related_intens``.

    Returns:
        Mapping of arm name to that arm's quiz, one per arm of ``CONDITIONS`` and the
        ablation arm.
    """
    from smolbench.induction.periodic import (  # pylint: disable=import-outside-toplevel
        ABLATION_CONDITIONS,
    )

    rs = load_run_study()
    return rs.make_quizzes(seed, model, conditions={**rs.CONDITIONS, **ABLATION_CONDITIONS})


def induction_harness(
    models: Sequence[BedrockModel],
    seeds: Sequence[int],
    results_dir: Path = RESULTS_DIR,
    s3_uri: Optional[str] = None,
    s3_region: str = RESULTS_S3_REGION,
):
    """Build a ``ReplicateHarness`` over the three ICLR arms and ``related_intens``.

    Writes the released layout. Resume is per arm: a replicate whose three paper arms are
    already stored gets only the ablation arm's requests.

    Args:
        models: Models the harness may run.
        seeds: Replicate seeds (ICLR: 0-29); each is also the decoding seed.
        results_dir: Local results root; without ``s3_uri``, YAMLs go under
            ``<results_dir>/induction/``.
        s3_uri: ``s3://bucket[/prefix]`` of the store of record. When set, replicates are
            written and looked up as
            ``<prefix>/induction/<model>/seed=<seed>/<arm>--<stamp>.yaml`` and nothing is
            written locally; ``pull_induction`` mirrors them afterwards. ``None`` writes
            to ``results_dir``.
        s3_region: Region of the bucket.

    Returns:
        ``ReplicateHarness`` backed by ``S3ResultsStore`` (if ``s3_uri`` is set) or
        ``ReproLayoutStore``.
    """
    from smolbench.core.replicates import (  # pylint: disable=import-outside-toplevel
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
    local file of the same size is kept, so a repeat pull downloads nothing. Local files
    not in the bucket are left alone; a file of a different size under the same name is
    replaced because the bucket is the store of record.

    Both ``.yaml`` runs and ``.superseded`` markers (which ``S3ResultsStore`` can write
    beside a run) are copied: ``repro.select_runs`` skips a run that has its marker and
    takes the earliest run left, as ``S3ResultsStore.load_marks`` does. Any other object
    is not copied: ``select_runs`` ignores a file with another suffix but fails on a
    ``seed=`` folder whose name is not an integer.

    Args:
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        results_dir: Local mirror root.
        region: Region of the bucket.

    Returns:
        Number of files written.
    """
    bucket, base = parse_s3_uri(s3_uri)
    root = _join_key(base, "induction") + "/"

    def dest_of(key: str) -> Optional[Path]:
        rest = key[len(root) :]
        return results_dir / "induction" / "induction" / rest if _INDUCTION_KEY.fullmatch(rest) else None

    return mirror_objects(_s3(region), bucket, root, dest_of)


def induction_budget(key: str) -> int:
    """Return the model's ICLR completion budget for induction.

    Calls ``run_study.completion_budget`` over the protocol's seeds: the context limit of
    the ICLR runs less the longest prompt under the model's tokenizer and a template
    reserve.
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

    Temperature is not sent: the ICLR induction runs used the server default.

    Args:
        budget: Completion budget; defaults to ``induction_budget(model.key)``.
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
    """Fetch one released ICLR replicate's prompts per arm anonymously from S3.

    Returns:
        Mapping of arm name to its 9 ``marks[i].query`` strings (empty if absent).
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
    # The ablation arm has no released counterpart.
    for arm in INDUCTION_PAPER_ARMS:
        runs = sorted(k for k in keys if k.rsplit("/", 1)[1].startswith(f"{arm}--") and k.endswith(".yaml"))
        if not runs:
            continue
        body = s3.get_object(Bucket=proto["bucket"], Key=runs[0])["Body"].read()
        marks = yaml.load(body, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))["marks"]
        out[arm] = [m.get("query", "") for m in marks]
    return out


def _expected_extens(intens: str, released: str) -> str:
    """Rebuild this branch's ``extens`` prompt from an ``intens`` and a released prompt.

    This branch's ``extens`` context is the intensional rules followed by the listing; the
    released ``extens`` context is the listing only. The prompts of one question share the
    template text:

    - ``intens``   = template head + rules + template tail
    - ``released`` = template head + listing + template tail
    - ``extens``   = template head + rules + listing + template tail

    Both ends are located by the template's own text, not by comparing common prefix and
    suffix: rules and listing both end in a period and a newline, so a common-suffix match
    can place the cut one line off.

    Raises:
        ValueError: If the released prompt has no listing, ``intens`` has no template tail
            after it, or the rules block is empty.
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
    - ``extens``: equals the released prompt with the rules block of the question's
      ``intens`` prompt inserted before the listing, byte for byte.
    - ``noise_intens``: padded to this branch's matching ``extens`` prompt, so its text
      differs from the released one; its token count under ``tokenizer`` must match that
      ``extens`` prompt's.
    - ``related_intens``: has no released prompt; ``check_related_prompts`` checks it
      against this branch's ``intens`` and ``extens`` prompts.

    Args:
        mine: Arm to questions with a ``.prompt`` (``induction_quizzes(seed, key)``), in
            question order. Needs ``intens``, ``extens``, ``noise_intens`` and
            ``related_intens``.
        released: Arm to released prompt strings (``released_queries``). Needs ``intens``
            and ``extens``; ``noise_intens`` is not compared.
        tokenizer: The model's own tokenizer, with ``count(text) -> int``.

    Returns:
        ``check_related_prompts`` report for the ablation arm (one dict with ``added_lines``
        and ``pad_tokens`` per question, in question order).

    Raises:
        AssertionError: On the first mismatch, naming the arm and question index, or if an
            arm is missing or has a different number of questions.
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

    Parses prompts directly without calling the generator. A ``related_intens`` prompt is
    the ``intens`` prompt with irrelevant rule lines (``Every {k} positions write
    {label}.``) and a whitespace pad inserted before the question. Checks, in order:

    - the three sequences have the same length;
    - per question, real rules in the ``intens`` prompt before the question exist and share
      one label length ``L0``;
    - the prompt starts with that text and ends with the ``intens`` prompt's question text,
      with only added rule lines and then whitespace between them;
    - each added line has a real period and a lowercase label of length at least ``L0``
      that is not a real label and neither contains nor is contained in one;
    - no ``(period, label)`` pair repeats;
    - label lengths do not decrease, and a longer label appears only after every permitted
      pair of each shorter length is used (enumerated via ``26**length`` strings only when
      a longer label appears).

    Across all questions, every added-lines block must be a prefix of the longest one (the
    stream is shared). Then per question, the token count must match ``extens``, and the
    whitespace pad must be at most ``_MAX_PAD_LINES`` lines' worth of tokens (the generator
    drops back at most 3 lines when the pad cannot hit the target).

    Args:
        intens: Questions with a ``.prompt``, in question order, of the same replicate.
        extens: Matching ``extens`` questions of the same replicate.
        related: Matching ``related_intens`` questions of the same replicate.
        tokenizer: The model's own tokenizer, with ``count(text) -> int``.

    Returns:
        Per question in order: ``{"added_lines": int, "pad_tokens": int}`` giving the count
        of added rule lines and the tokens in the whitespace pad.

    Raises:
        AssertionError: On the first failed check, prefixed with ``related_intens[i]: ``
            (or ``related_intens: `` for the length check).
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
    """Return per-(model, arm) counts of replicates, marks, reasoning, scores, and compliance.

    Reads ``results_dir/induction`` and counts ``replicates``, ``marks``, ``unreasoned``,
    ``null_score``, ``empty_response`` (reasoned but blank response), and
    ``compliance:<value>``.
    """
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
    """Return the model's ICLR chain length."""
    from smolbench.deduction.horn import repro  # pylint: disable=import-outside-toplevel

    return int(repro.model_entry(key)["m"])


def render_horn_rung(
    m: int, seeds: Sequence[int], rungs_dir: Path = RUNGS_DIR, arms: Sequence[str] = HORN_ARMS
) -> Path:
    """Render rung ``m<m>`` for ``seeds`` and ``arms`` and verify it against ICLR digests.

    Writes ``<rung>/s<seed:04d>/<arm>/prompt.md`` for every requested arm and for the four
    paper arms (which the digest check always reads). Existing arms are kept; missing arms
    are rendered into the existing seed folder. Rebuilds the theory from the protocol's
    parameters via ``cli.write_seed`` so the paper arms remain byte-identical to the ICLR
    rung.

    Args:
        m: Chain length.
        seeds: Theory seeds.
        rungs_dir: Folder holding ``m<m>``.
        arms: Arms to render; any of ``render.ALL_ARMS``.

    Returns:
        The rung folder.

    Raises:
        ValueError: If an arm is not one of ``render.ALL_ARMS``.
        RuntimeError: If a seed differs from the ICLR rung (including an unpinned ``m``, as
            in ``repro.verify_rung``).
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
    """Return the rows file path for one model, or a labelled working copy of it.

    Reports read ``horn/<key>.jsonl``. With ``label``, returns ``horn/<key>--<label>.jsonl``
    so a second process for the same model can hold its own ``run_horn`` rows lock.

    Args:
        key: Roster key of the model.
        results_dir: Local mirror root.
        label: ``None`` for the main file; otherwise only ``A-Za-z0-9._-`` (no separator).

    Returns:
        Path to the rows file; neither it nor its parent directory is created.

    Raises:
        ValueError: If ``label`` is empty or contains characters outside ``A-Za-z0-9._-``.

    Examples:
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
    """Serialize one row as a JSON line that ``str.splitlines`` readers cannot split.

    ``json.dumps`` (``ensure_ascii=False``) leaves U+0085, U+2028 and U+2029 raw inside
    strings. ``sweep.done_keys`` and ``stats.load_rows`` split on them, so a row holding
    one would never count as done and would be billed again on every run.
    """
    line = json.dumps(row, ensure_ascii=False)
    for ch in ("\x85", "\u2028", "\u2029"):
        line = line.replace(ch, f"\\u{ord(ch):04x}")
    return line


def _horn_parts(client: Any, bucket: str, prefix: str) -> list[str]:
    """Return row-part keys under ``prefix`` in key (stamp) order."""
    return sorted(
        key
        for key, _size in list_objects(client, bucket, prefix)
        if re.fullmatch(r"rows--[^/]*\.jsonl", key[len(prefix) :])
    )


def _part_lines(client: Any, bucket: str, key: str) -> list[str]:
    """Return the row lines of one S3 part."""
    return _row_lines(client.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8"))


def _remote_horn_lines(client: Any, bucket: str, base: str, key: str) -> Iterator[str]:
    """Yield every row line of ``key`` in the bucket, in part-key and line order."""
    prefix = _join_key(base, "deduction", "horn", key) + "/"
    for part in _horn_parts(client, bucket, prefix):
        yield from _part_lines(client, bucket, part)


def _local_text(out: Path) -> str:
    """Read a local rows file as UTF-8 text without newline translation, or ``""`` if absent."""
    return out.read_bytes().decode("utf-8") if out.exists() else ""


def pull_horn_rows(
    key: str,
    s3_uri: str,
    results_dir: Path = RESULTS_DIR,
    region: str = RESULTS_S3_REGION,
    out: Optional[Path] = None,
) -> int:
    """Append the bucket's rows of one model to the local rows file.

    Downloads every part under ``<prefix>/deduction/horn/<key>/`` in key order (cost grows
    with the bucket) and appends each line not already present locally (exact match, so
    lines shared by two parts are appended once). If the existing file lacks a trailing
    newline (a crash mid-write), writes one first.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        results_dir: Local mirror root; sets the default ``out``.
        region: Region of the bucket.
        out: Target rows file; defaults to ``horn_rows_path(key, results_dir)``.

    Returns:
        Number of lines appended.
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
    """Upload local rows of one model missing from the bucket as a single new part.

    Writes ``<prefix>/deduction/horn/<key>/rows--<stamp>.jsonl`` using
    ``format_run_ts(utcnow())``, advancing the stamp one second at a time on collision so
    nothing is overwritten. Downloads every existing part to deduplicate. Drops an
    unterminated trailing line (a crash mid-write) because the bucket is append-only.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        results_dir: Local mirror root; sets the default ``out``.
        region: Region of the bucket.
        out: Source rows file; defaults to ``horn_rows_path(key, results_dir)``.

    Returns:
        The key written, or ``None`` (with no upload) when no new whole lines exist.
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
    put_new(client, bucket, part, "".join(f"{line}\n" for line in new).encode("utf-8"))
    return part


def _cell_key(row: dict) -> tuple:
    """Return a Horn row's resume key (model, rung, arm, seed, rep), as ``sweep.done_keys`` does."""
    return tuple(row.get(f) for f in ("model", "rung", "arm", "seed", "rep"))


def count_horn_duplicates(
    key: str,
    s3_uri: str,
    rows: Sequence[dict],
    region: str = RESULTS_S3_REGION,
) -> int:
    """Count rows in ``rows`` that duplicate another bucket row for the same cell.

    A row is a duplicate when the bucket holds a different line with the same
    ``(model, rung, arm, seed, rep)`` and a verdict other than ``exception`` (which
    ``sweep.done_keys`` retries). Downloads every part for ``key``; non-JSON-object lines
    are ignored. If both rows of a pair are in ``rows``, each counts.

    Args:
        key: Roster key of the model.
        s3_uri: ``s3://bucket[/prefix]`` of the results store.
        rows: Already-pushed rows with the ``provider`` field, as returned by ``run_horn``.
            Rows absent from the bucket are not counted.
        region: Region of the bucket.

    Returns:
        Number of rows in ``rows`` that are duplicates.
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
    """Return monotonic seconds for ``_Ramp`` (factored out so tests can observe it)."""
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
        """Return the number of cells allowed in flight now."""
        steps = int((_ramp_clock() - self._t0) // self.interval_s)
        # The exponent is capped: the result is clamped to ``ceiling`` long before 2**62.
        return min(self.ceiling, self.start * 2 ** min(steps, 62))

    def _seconds_to_next_step(self) -> Optional[float]:
        """Return seconds until the limit next doubles, or ``None`` at ``ceiling``."""
        if self.limit() >= self.ceiling:
            return None
        return self.interval_s - (_ramp_clock() - self._t0) % self.interval_s + self._SLACK_S

    def acquire(self, stop: threading.Event, deadline: Optional[datetime]) -> bool:
        """Wait for a free slot and take it.

        Returns:
            ``True`` with a slot taken (caller must ``release`` it), or ``False`` with no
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

    Uses the replicate index as decoding seed and temperature 0.7 (ICLR protocol). Skips
    rows already in ``out`` other than ``exception`` rows.

    With ``s3_uri``, pulls bucket rows into ``out`` after acquiring the per-file rows lock,
    pushes new rows every ``push_every`` rows, and pushes again in a ``finally`` block. Do
    not call ``pull_horn_rows`` on a locked ``out`` file (pull does not take the lock).
    Prints a pre-run count of already-done cells, a post-push duplicate count (when
    ``s3_uri`` is set), and any unstarted cell count.

    ``rep_indices`` and a distinct ``out`` (via ``horn_rows_path(key, label=...)``) allow
    parallel processes for one model on disjoint cells. After ``deadline`` no new cell
    starts; after ``max_consecutive_failures`` consecutive ``exception`` rows the run
    halts and raises ``HornRunStopped`` after finishing running cells and the final push.

    Args:
        model: Model to run.
        region: Bedrock region.
        reasoning_args: Reasoning fields to send.
        rung: Rendered rung directory from ``render_horn_rung``.
        seeds: Theory seeds.
        reps: Replicates per ``(arm, seed)``.
        concurrency: Parallel requests.
        out: Local rows file; defaults to ``horn_rows_path(model.key)``.
        stream: Whether to stream responses.
        arms: Arms to run; arms without a rendered prompt are skipped.
        s3_uri: ``s3://bucket[/prefix]`` of the store of record; ``None`` keeps rows local.
        s3_region: Region of the bucket.
        push_every: New rows per periodic push; at least 1.
        max_tokens: Requested output cap; ``sweep.run_cell`` cuts it per cell to fit
            ``HORN_CONTEXT_LENGTH``.
        deadline: Timezone-aware stop instant for starting new cells; ``None`` means none.
        max_consecutive_failures: Consecutive ``exception`` rows (in write order) that stop
            the run; ``0`` disables the check.
        rep_indices: Replicate indices within ``range(reps)`` to run; ``None`` runs all,
            and an empty sequence runs nothing.
        ramp_start: Initial in-flight cell limit in ``1..concurrency``; ``None`` disables
            ramping.
        ramp_minutes: Positive, finite minutes between doublings of the ramp limit (used
            only when ``ramp_start`` is set).

    Returns:
        The rows written by this call.

    Raises:
        ValueError: If ``push_every < 1``, ``max_consecutive_failures < 0``, ``deadline``
            is naive, any ``rep_indices`` entry is outside ``range(reps)``, ``ramp_start``
            is outside ``1..concurrency``, or ``ramp_minutes`` is not positive and finite
            while ``ramp_start`` is set.
        RuntimeError: If another sweep holds the rows lock.
        HornRunStopped: If ``max_consecutive_failures`` consecutive ``exception`` rows
            occurred (raised after the final push).
    """
    from botocore.exceptions import (  # pylint: disable=import-outside-toplevel
        BotoCoreError,
        ClientError,
    )

    from smolbench.core.llm_compat.client import (  # pylint: disable=import-outside-toplevel
        ChatClient,
    )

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
    """Return per-(model, arm) row, verdict, finish-reason, and unreasoned counts.

    Finish reasons and unreasoned counts exclude rows with verdict ``"exception"``.
    Malformed JSON lines are skipped.
    """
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
    keys: Sequence[str], path: Path = ABLATION_CELLS
) -> dict[tuple[str, str], dict]:
    """Return per-(model, arm) pass rate and output length of published Bedrock Horn cells.

    Cells in ``path`` ran via the Converse API in us-east-2 with ``HORN_MAX_TOKENS``, cut
    to fit ``HORN_CONTEXT_LENGTH``.

    Args:
        keys: Roster keys. Models absent from ``path`` (Gemma 4 ran on vLLM) are omitted.
        path: Per-cell CSV with columns ``model``, ``m``, ``arm``, ``verdict``, and
            ``completion_tokens``.

    Returns:
        Mapping of ``(model, arm)`` to ``cells``, ``m``, ``pass`` (percent),
        ``tokens_median``, and ``tokens_max``.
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
