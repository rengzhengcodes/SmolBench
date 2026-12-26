"""Replay stored ablation transcripts through an open-weights attention capture.

The Bedrock ablation collected the induction arms (``intens``, ``noise_intens``,
``extens``, ``related_intens``) and the deduction (Horn) arms from three hosted
models and stored only text: the query, reasoning, and response. Because those
hosted models expose no attention, this module rebuilds each transcript's token
sequence, sends it to a spot GPU box running the vLLM attention-capture plugin
(``smolbench.experiments.attention`` is the store-agnostic client half), and
stores the attention arrays in a private S3 bucket. The offline reader
(``read_captures``) computes the pad-mass ratio for the noise arm and the
attention entropies; ``read_entropy_table`` returns both studies' entropies in
one table.

Two studies share this driver via the ``study`` keyword of the entry points:
``"induction"`` (default; stored YAML runs) and ``"horn"`` (deduction rows
files; see "The deduction (Horn) replay" below). Everything that spends money or
touches the bucket shares one implementation.

Pipeline:
    1. ``plan_replay``: Read stored runs, rebuild each mark's prompt and
       completion token ids, label every token with its key class
       (``attention.token_classes``), and size the job. No AWS access or network
       beyond cached tokenizer/template files.
    2. ``replay_model``: Capture the jobs on one billed spot box, shut it down,
       then audit what landed and write a manifest per run.
    3. ``audit_existing``: Audit and manifest captures already in the bucket
       (for example, when an audit outlived the AWS session); S3 only, no box.
    4. ``read_captures``: Read a local mirror of the S3 tree (made by
       ``pull_captures``) offline; ``read_entropy_table`` returns both studies'
       entropies in one table.

Capture modes:
    ``mass`` stores per-row arrays, ``summary`` their sums over the response
    rows (``ReplaySelection.mode``); ``ACCEPTED_VERSIONS`` explains the format
    versions. The reader accepts both kinds, even mixed within one arm, and
    computes the same statistics from either.

Approximations in the rebuilt sequence:
    Stored marks hold text, not token ids, and capture runs a different copy of
    the model than the one that generated the text. ``APPROXIMATIONS`` lists the
    differences, and every plan and manifest carries it.

S3 layout, append-only rule, and approval gate:
    Objects live under
    ``s3://smolbench-rebuttals-<account>/bedrock-trio/attention-v2``::

        <prefix>/induction/<model>/seed=<s>/<arm>--<stamp>/q<idx>.r<rank>.npz
        <prefix>/induction/<model>/seed=<s>/<arm>--<stamp>/q<idx>.r<rank>.json
        <prefix>/induction/<model>/seed=<s>/<arm>--<stamp>/manifest--<utc>.json

    The directory name repeats the stored result file's ``<arm>--<stamp>``.
    ``rank`` runs over the tensor-parallel ranks.

    The bucket is append-only: nothing here deletes or overwrites an object.
    ``replay_model`` states the rules for skipping stored jobs, completing
    partial ones (``fill``) and approving a launch. The provider's spend guards
    stay active: idle watchdog, lifetime backstop, and termination in a
    ``finally`` block.

The deduction (Horn) replay:
    ``study="horn"`` reads the model's JSONL rows file (``horn_rows=``, default
    ``bt.horn_rows_path(model)``) and rendered rungs
    (``<rungs_dir>/<rung>/s<seed:04d>/<arm>/prompt.md`` and ``system.md``,
    default ``bt.RUNGS_DIR``). ``results_root`` is ignored. Each row holds
    ``content``, ``reasoning``, token counts, and ``ts``.

    ``_horn_select`` picks one generation row per cell, and
    ``_horn_cell_inputs`` checks that row against its rendered cell.

    Layout and keys::

      <prefix>/deduction/horn/<model>/<rung>/<arm>/s<seed>.rep<rep>.r<rank>.npz
      <prefix>/deduction/horn/<model>/<rung>/<arm>/s<seed>.rep<rep>.r<rank>.json
      <prefix>/deduction/horn/<model>/<rung>/<arm>/manifest--<utc>.json

    A manifest entry also records the seed, the replicate, ``prompt_sha256`` and
    ``row_index``. The listing prefix ``s<seed>.rep<rep>.`` never collides with
    other cells or induction keys.
"""

from __future__ import annotations

import functools
import hashlib
import io
import itertools
import json
import logging
import math
import numbers
import re
import signal
import sys
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Union

import numpy as np

from smolbench.deduction.horn import render as horn_render
from smolbench.deduction.horn.theory import Theory
from smolbench.experiments import attention, attention_analysis
from smolbench.serving import provider, tokenization
from smolbench.serving import vllm as specs
from smolbench.common.paths import parse_s3_uri
from smolbench.io import objects
from smolbench.io.result_files import marks_from_yaml
from smolbench.io.results_store import earliest_local_runs, format_run_ts

_HERE = Path(__file__).resolve().parent
# notebooks/ablations/ is not a package; the guard covers a caller that loaded
# this file by path.
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
# The import needs the sys.path line above, so it cannot join the other imports.
# pylint: disable=wrong-import-position
import bedrock_trio as bt

# pylint: enable=wrong-import-position

#: Private results bucket of the ablations (its name predates the term and
#: stays, because stored objects are keyed on it).
BUCKET: str = "smolbench-rebuttals-414266451290"
#: Folder of the captures, below a results prefix in the bucket and below a
#: local results folder.
CAPTURE_FOLDER: str = "attention-v2"
#: Default destination of the captures: bucket plus key prefix.
DEFAULT_S3_URI: str = f"s3://{BUCKET}/bedrock-trio/{CAPTURE_FOLDER}"
#: The induction arms replayed; the same arms the collection ran.
ARMS: tuple[str, ...] = tuple(bt.INDUCTION_ARMS)
#: Folder that holds ``induction/<model>/seed=<s>/<arm>--<stamp>.yaml``; this is
#: the convention of ``smolbench.induction.repro`` (its ``data`` argument).
DEFAULT_RESULTS_ROOT: Path = bt.RESULTS_DIR / "induction"
#: Directory of the EC2 state file this driver uses. The state holds secrets,
#: and generated files stay inside the repository tree, anchored on this file.
STATE_DIR: Path = _HERE / "attention_state"
#: Prefix of the EC2 experiment tag of a capture box (reattach, recovery,
#: termination). The provider reattaches to a live instance with its tag, so
#: each run gets its own tag and state file (``run_tag``); two runs that shared
#: them would share one box.
EC2_TAG: str = "smolbench-rebuttal-attention"

#: Spot instance types hunted per model, in preference order.
INSTANCE_TYPES: dict[str, tuple[str, ...]] = {
    # ~62 GB of BF16 weights: any 8-GPU H100 or H200 box holds them with room
    # for the un-chunked 131072-token prefill and the plugin's float32 chunks.
    "gemma-4-31b": ("p5.48xlarge", "p5e.48xlarge"),
    # ~240 GB of BF16 weights fit in 640 GB (p5) and 1128 GB (p5e) of HBM.
    "nemotron-3-super-120b-a12b": ("p5.48xlarge", "p5e.48xlarge"),
    # The ~690 GB FP8 checkpoint does not fit the p5's 640 GB of HBM, so the
    # larger-memory H200 types only.
    "deepseek-v3.1": ("p5e.48xlarge", "p5en.48xlarge"),
}

#: Models whose serving on the pinned vLLM image is not verified, with the
#: reason. ``replay_model`` refuses them (``ServeUnverified``) unless told
#: otherwise. They can still be planned, and they are capture-supported: the
#: plugin wraps vLLM's ``Attention.forward`` and its multi-head latent attention
#: (MLA) path.
SERVE_UNVERIFIED: dict[str, str] = {
    "deepseek-v3.1": (
        "on 2026-09-19, on the vLLM image pinned as EC2_VLLM_IMAGE in the EC2 "
        "provider (digest sha256:26354b5e...), this model died at engine "
        "start on every attempt with transformers' error \"Couldn't "
        "instantiate the backend tokenizer ... You need to have "
        'sentencepiece or tiktoken installed to convert a slow tokenizer"; '
        "the root cause was never diagnosed. The model served on EC2 before "
        "only on other (nightly) vLLM images. The capture plugin's multi-head "
        "latent attention path has never run live."
    ),
}

#: Context length to serve per model for capture, overriding the spec's
#: ``max_model_len``. DeepSeek-V3.1: vLLM's startup memory-profiling run at the
#: full 131072 tokens under eager mode is unmeasured, so capture uses a shorter
#: context.
CAPTURE_MAX_MODEL_LEN: dict[str, int] = {"deepseek-v3.1": 49152}


def resolve_capture_max_model_len(
    model: str, spec: Mapping[str, Any], override: Optional[int] = None
) -> int:
    """Return the context length capture serves `model` with and plans against.

    Args:
        spec: Deploy spec; must carry ``max_model_len`` (the override ceiling)
            unless `model` is in ``CAPTURE_MAX_MODEL_LEN`` and no override is
            given.
        override: ``ReplaySelection.capture_max_model_len``, or ``None``.

    Returns:
        `override` when given, else the ``CAPTURE_MAX_MODEL_LEN`` entry when
        listed, else ``spec["max_model_len"]``.

    Raises:
        ValueError: When `override` is not an integer (bools are refused)
            satisfying ``0 < value <= spec["max_model_len"]``. The message names
            ``capture_max_model_len``.

    Examples:
        >>> resolve_capture_max_model_len(
        ...     "deepseek-v3.1", {"max_model_len": 131072}
        ... )
        49152
        >>> resolve_capture_max_model_len("other", {"max_model_len": 8192})
        8192
    """
    if override is None:
        return int(CAPTURE_MAX_MODEL_LEN.get(model) or spec["max_model_len"])
    ceiling = int(spec["max_model_len"])
    if (
        isinstance(override, bool)
        or not isinstance(override, numbers.Integral)
        or not 0 < override <= ceiling
    ):
        raise ValueError(
            "capture_max_model_len must be an integer with "
            f"0 < value <= {ceiling} (the max_model_len of the {model} deploy "
            f"spec), got {override!r}"
        )
    return int(override)


#: How a rebuilt capture can differ from the hosted generation. Plans and
#: manifests carry this text, so it is frozen; the functions that apply an item
#: state its details. One effect of item 7 that it leaves out: the rule takes
#: the longest run, so a longer whitespace run elsewhere in the query is
#: labelled instead of the pad.
APPROXIMATIONS: tuple[str, ...] = (
    "1. token ids are re-encoded from stored text; the sampler's own token "
    "split is unknown",
    "2. prompt rendered from the pinned repository template by a "
    "re-implementation of the HF rendering environment; the hosted service's "
    "template, system prompt and date are unknown",
    "3. thinking delimiters are a hand-written table, checked only for "
    "vocabulary and prompt presence; whitespace around them is not restored",
    "4. reasoning/response were split by the hosted service; missing "
    "reasoning is rebuilt empty and capped generations get an end-of-turn "
    "token they never emitted; with label_answer_tokens the answer (class 4) "
    "is the rebuilt response plus that token, from the service's split",
    "5. induction: one user turn, no system message; deduction: one system "
    "turn (the cell's system.md) and one user turn (its prompt.md); "
    "server-side defaults are not represented",
    "6. the capture runs the pinned open-weights checkpoint on EC2, "
    "teacher-forced on the stored completion, not the hosted service's "
    "computation",
    "7. the pad class is found by rule for noise_intens (longest whitespace "
    "run of at least "
    f"{attention.MIN_PAD_RUN_CHARS} characters in the query) and by "
    "construction for related_intens (added rule lines and trailing "
    "whitespace, located from the intens query); with label_added_lines the "
    "extens listing (every position line with its newline, located from the "
    "intens query) is class 1, intens has none",
    "8. tokens straddling the query edge take their full token text as their "
    "piece",
    "9. induction: only the earliest stored run per seed and arm is replayed; "
    "deduction: only the earliest non-exception row per (rung, arm, seed, "
    "rep) cell",
    "10. induction: bedrock_token_counts is None (the stored marks carry no "
    "usage field); deduction: the row's prompt_tokens and completion_tokens "
    "as the service counted them",
    "11. deduction: the cell's system.md is rendered as a system turn before "
    "the user turn, as the collection sent it; its tokens are class 2; the "
    "template may trim or move it (Gemma-4 puts it after the thinking marker "
    "inside its system turn); by default no class-1 token exists; with "
    "label_added_lines the added lines of a padded arm (the derivation-tree "
    "slots, located from theory.json, each with its own newline) are class 1, "
    "a token straddling into another line is not, and lem has none",
)

#: Message when the plan cannot say how big the capture is.
_BEDROCK_COUNTS_NOTE: str = "not stored in the marks; no comparison possible"
#: The deduction counterpart: each row stores the service's own usage counts.
_HORN_BEDROCK_COUNTS_NOTE: str = (
    "stored per row (prompt_tokens, completion_tokens); summed per arm in "
    "per_arm"
)

#: Wire-safe job-id characters; ``attention.mass_job`` accepts exactly these.
_UNSAFE_ID_CHAR = re.compile(r"[^A-Za-z0-9._=+-]")
#: Where the repository vendors each checkpoint's ``config.json`` at its pinned
#: revision.
_ARCH_CONFIGS_PATH: Path = (
    _HERE.parents[1] / "scripts" / "arch" / "arch_configs_raw.json"
)
#: A special-token string, e.g. ``<think>``, ``<|channel>`` or ``<channel|>``.
_SPECIAL_TOKEN_RE = re.compile(r"<[^<>\s]*>")
#: Allowed deviation of ``mass.sum(-1) + sink`` from 1 in the content audit.
_ROW_SUM_TOL: float = 2e-2
#: Smallest entropy, mass or sink value the audit accepts: float16 rounding of a
#: zero only, so a row with a negative mass that compensates a large positive
#: one (sum still 1) is refused.
_ROUNDING_FLOOR: float = -1e-3
#: Slack added to the entropy ceiling ``ln(attended keys)``: the box stores
#: entropy as float16, whose spacing near the largest values (~12 nats) is about
#: 8e-3.
_ENTROPY_CEIL_TOL: float = 1e-2
#: Absolute part of the slack in the ``prompt_entropy`` chain-rule cross-check
#: (nats). Five float16 quantities enter the check (the prompt mass ``m``, the
#: response mass ``r``, the sink mass ``s``, the whole-row entropy ``H`` and
#: ``prompt_entropy`` ``Hp``). float16 keeps about 3 significant decimal digits
#: (relative error up to 2**-11), so ``H`` and ``Hp`` of about 11 nats are
#: stored to within about 4e-3, ``m * Hp`` inherits that scaled by ``m`` plus
#: ``m``'s own relative error times ``Hp``, and the grouping term
#: ``G = -(m ln m + r ln r + s ln s)`` has slope ``-(ln p + 1)`` in each mass,
#: which is unbounded as ``p`` goes to 0 or 1 but multiplied by an error
#: proportional to ``p`` itself. Measured on clean synthetic captures built from
#: real softmax rows (every combination of global or windowed layer, with or
#: without a sink, flat, peaked and mixed logits, response part random, one-hot
#: or uniform, 8 to 33000 keys, 1200 rows per configuration for the short
#: sequences and about 190 for the long ones), the largest violation of either
#: side before any tolerance was 0.0086 nats, and the largest violation as a
#: fraction of this tolerance was 0.13. The value 0.05 therefore keeps a margin
#: of 5.8 times on the absolute part alone (7.9 times with the relative part);
#: that is above the required 3 times, so the starting value was kept.
_PE_CHAIN_ABS_TOL: float = 0.05
#: Relative part of the slack:
#: ``tol = _PE_CHAIN_ABS_TOL + _PE_CHAIN_REL_TOL * (1 + H)``, since the float16
#: spacing of ``H`` and ``Hp`` grows with their size.
_PE_CHAIN_REL_TOL: float = 2e-3
#: The loosest self-consistency tolerance a capture may declare in its meta
#: (``gate_tol``). The audit refuses a rank above it. A recapture of jobs that
#: lost one rank at a gate figure of 0.031 to 0.040 (against the plugin default,
#: ``PLUGIN_DEFAULT_GATE_TOL``) needs 0.05, and that figure was approved as the
#: ceiling. Design: the cap lives here, in the audit, and not only in the serve
#: call, because a capture must not certify itself with a tolerance as loose as
#: it likes: the audit compares the gate figure with the tolerance the meta
#: declares, so without a cap any figure would pass.
MAX_GATE_TOL: float = 0.05
#: The plugin's tolerance when ``SMOLBENCH_ATTN_GATE_TOL`` is unset (the string
#: ``"3e-2"`` in the plugin source; a test pins the two together).
#: ``serve_settings`` reports it as the effective tolerance of a run that passed
#: no ``gate_tol``.
PLUGIN_DEFAULT_GATE_TOL: float = 0.03
#: Capture modes of the induction replay, ``mass`` first (the default). A subset
#: of ``attention.CAPTURE_MODES``: ``rows`` has no key classes, so this replay
#: never uses it.
MODES: tuple[str, ...] = ("mass", "summary")
#: Capture versions the audit accepts for each mode; a run requires the one in
#: ``attention.CAPTURE_VERSIONS``. No version is in both rows, so an audit of
#: one kind can never certify the other. Mass: 1 has no ``prompt_entropy`` and
#: no field in the meta; 2 added it and is what the shipped plugin writes.
#: Summary: 3 is what is stored in the bucket, without the class split; 4 added
#: ``sum_prompt_entropy_by_class`` and is audited further (``_summary_checks``).
ACCEPTED_VERSIONS = {"mass": (1, 2), "summary": (3, 4)}
#: Number of eight-byte values (float64 or int64) a version-4 summary npz, what
#: the plugin writes, holds per (layer, head): 26, as the ``est_basis`` text of
#: ``_estimate_bytes`` says.
_SUMMARY_VALUES_PER_HEAD: int = sum(
    math.prod(tail)
    for tail in (
        *attention.SUMMARY_V3_ARRAYS.values(),
        *attention.SUMMARY_V4_ARRAYS.values(),
    )
)
#: Relative part of the tolerance of the version-4 identity
#: ``sum_prompt_entropy_by_class.sum(-1) == sum_prompt_entropy``. Both sides are
#: float64 sums of float32 values the box derived from the SAME float32
#: ``p ln p`` terms of each row, summed in two orders (a ``torch.sum`` over the
#: prompt keys; a matmul with the class one-hot for the split). Every term has
#: the same sign, so each row's float32 sum has a relative error of at most
#: about ``k * 2**-24`` for ``k`` serial additions; the stored sums were
#: measured to agree to 5.4e-9 relative on the CPU (1000 rows, 11000 prompt
#: keys), and the GPU's blocked reductions at 1.2e5 keys are expected well below
#: 1e-5. The matmul may run in TF32 when ``VLLM_FLOAT32_MATMUL_PRECISION`` is
#: not ``highest`` (the default is), which rounds each term to a relative 2**-11
#: (4.9e-4); 1e-3 covers that with a margin of 2, as the mass audit's TF32
#: allowance does, and is still far below any difference between classes.
_BY_CLASS_IDENTITY_RTOL: float = 1e-3
#: Absolute part of that tolerance, per row with a defined prompt entropy
#: (nats): it covers a cell whose prompt entropy is near 0 (every row a point
#: mass), where the relative part vanishes.
_BY_CLASS_IDENTITY_ATOL_PER_ROW: float = 1e-6


#: The two studies this driver replays; ``"induction"`` is the default of every
#: entry point.
STUDIES: tuple[str, ...] = ("induction", "horn")


def _check_study(study: str) -> str:
    """Return `study` if it is in ``STUDIES``, else raise ``ValueError``."""
    if study not in STUDIES:
        raise ValueError(f"study must be one of {STUDIES}, got {study!r}")
    return study


def _resolve_mode(mode: Optional[str], study: str = "induction") -> str:
    """Return `mode`, or the study's default when `mode` is ``None``.

    ``None`` is the default so callers passing nothing keep pre-summary behavior
    while validation lives here. Deduction defaults to ``"summary"`` because its
    responses reach 131072 tokens; induction keeps ``"mass"``.

    Args:
        mode: ``None`` or one of ``MODES``.
        study: ``"induction"`` or ``"horn"``; only selects the default for
            ``None``.

    Returns:
        An element of ``MODES``.

    Raises:
        ValueError: When `mode` is neither ``None`` nor in ``MODES`` (``"rows"``
            included, as this replay needs key classes).

    Examples:
        >>> (
        ...     _resolve_mode(None),
        ...     _resolve_mode(None, "horn"),
        ...     _resolve_mode("mass", "horn"),
        ... )
        ('mass', 'summary', 'mass')
    """
    if mode is None:
        return "summary" if study == "horn" else "mass"
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    return mode


# ----------------------------------------------------------------------- errors


class ApprovalRequired(PermissionError):
    """Raised by ``replay_model`` unless the caller passes ``approved=True``."""


class ServeUnverified(RuntimeError):
    """Raised when serving on the pinned image is unverified.

    It is raised only when the caller does not override.
    """


class ShutdownFailed(RuntimeError):
    """Raised when the box cannot be terminated after a capture returns.

    ``replay_model`` raises this only after the content audit and manifests
    finish, so capture results are preserved on ``report``. A box may still be
    billing, so treat this as an incident. The original error is attached as
    ``__cause__``.

    Attributes:
        report: Finished report holding verified, failed, and audit-failed jobs
            and manifests.
    """

    def __init__(self, message: str, report: "ReplayReport") -> None:
        super().__init__(message)
        #: The finished report: verified, failed and audit-failed jobs and the
        #: manifests.
        self.report = report


class TemplateUnavailable(RuntimeError):
    """A model's pinned chat template, config or tokenizer failed to load."""


class TemplateMismatch(ValueError):
    """The rendered prompt does not contain the stored query."""


class ReasoningFormatError(ValueError):
    """A model's thinking delimiters fail validation.

    The validation is against its tokenizer or template.
    """


# ------------------------------------------------------------- reasoning format


@dataclass(frozen=True)
class ReasoningFormat:
    """The hand-written part of the rebuild: how a model delimits its thinking.

    Everything else of the prompt comes from the real chat template. These
    strings are needed because the stored reasoning and response are separate
    fields while the model saw one stream.
    """

    #: Chat-template variables that switch thinking on (e.g.
    #: ``{"enable_thinking": True}``).
    template_kwargs: dict[str, Any]
    #: Text that opens the thinking block.
    think_open: str
    #: Text that closes the thinking block.
    think_close: str
    #: Text that ends the assistant turn.
    end_of_turn: str
    #: Strings the rendered generation prompt must contain when thinking is on.
    prompt_markers: tuple[str, ...] = ()


#: Thinking delimiters per roster key. See ``check_reasoning_format`` for how
#: each is validated.
REASONING_FORMATS: dict[str, ReasoningFormat] = {
    "deepseek-v3.1": ReasoningFormat(
        template_kwargs={"thinking": True},
        think_open="<think>",
        think_close="</think>",
        end_of_turn="<｜end▁of▁sentence｜>",
    ),
    "nemotron-3-super-120b-a12b": ReasoningFormat(
        template_kwargs={"enable_thinking": True},
        think_open="<think>",
        think_close="</think>",
        end_of_turn="<|im_end|>",
    ),
    "gemma-4-31b": ReasoningFormat(
        template_kwargs={"enable_thinking": True},
        think_open="<|channel>thought\n",
        think_close="<channel|>",
        end_of_turn="<turn|>",
        prompt_markers=("<|think|>",),
    ),
}


def _reasoning_format(model: str) -> ReasoningFormat:
    """Return the model's ``REASONING_FORMATS`` entry.

    Raise ``ReasoningFormatError`` when the model has no entry.
    """
    if model not in REASONING_FORMATS:
        raise ReasoningFormatError(f"{model}: no entry in REASONING_FORMATS")
    return REASONING_FORMATS[model]


def check_reasoning_format(
    model: str, tokenizer: Any, prompt_text: str
) -> None:
    """Validate a model's thinking delimiters.

    The delimiters are validated against the model's tokenizer and a rendered
    prompt. Checks that: (a) the leading ``<...>`` token of every delimiter is a
    single vocabulary entry (``tokenizer.token_to_id`` is not ``None``), so
    ``"<|channel>thought\\n"`` checks ``"<|channel>"`` and a plain-text
    delimiter is skipped; and (b) every string in ``prompt_markers`` appears in
    `prompt_text`.

    Args:
        tokenizer: Object with ``token_to_id(str) -> int | None``
            (``HFTokenizer``).
        prompt_text: Prompt rendered by the real template with the format's
            template kwargs.

    Raises:
        ReasoningFormatError: When the model has no format, a special-token
            delimiter is not a single vocabulary entry, or a marker is absent
            from `prompt_text`. Lists all failures.
    """
    fmt = _reasoning_format(model)
    failures: list[str] = []

    # Phase 1: special-token delimiters must be single vocabulary entries.
    for name in ("think_open", "think_close", "end_of_turn"):
        match = _SPECIAL_TOKEN_RE.match(getattr(fmt, name).strip())
        if match and tokenizer.token_to_id(match.group()) is None:
            failures.append(
                f"{name} {match.group()!r} is not a vocabulary entry"
            )

    # Phase 2: the rendered prompt must show the template switched thinking on.
    for marker in fmt.prompt_markers:
        if marker not in prompt_text:
            failures.append(
                f"prompt marker {marker!r} is absent from the rendered prompt"
            )

    if failures:
        raise ReasoningFormatError(f"{model}: " + "; ".join(failures))


# ---------------------------------------------------------------- chat template


class ChatTemplate:
    """Chat template compiled in a re-implemented HF rendering environment.

    Rebuilds Hugging Face's immutable sandboxed Jinja environment
    (``trim_blocks``, ``lstrip_blocks``, loop-control extension,
    ``raise_exception``, ``strftime_now``, and ``tojson`` preserving non-ASCII
    text) because ``transformers`` is not installed here (approximation item 2).
    Anything outside this environment fails on compile or render.

    Args:
        source: Jinja source of the template.
        bos_token: Value of the ``bos_token`` template variable.
        eos_token: Value of the ``eos_token`` template variable.

    Raises:
        jinja2.exceptions.TemplateSyntaxError: When `source` fails to compile.

    Examples:
        >>> t = ChatTemplate(
        ...     "{{ bos_token }}{% for m in messages %}"
        ...     "[{{ m['content'] }}]{% endfor %}",
        ...     bos_token="<s>",
        ... )
        >>> t.render(messages=[{"role": "user", "content": "hi"}])
        '<s>[hi]'
    """

    def __init__(
        self, source: str, bos_token: str = "", eos_token: str = ""
    ) -> None:
        # Late: jinja2 comes only with the ``dev`` extra; importing this file
        # must not need it.
        import jinja2.sandbox  # pylint: disable=import-outside-toplevel

        def raise_exception(message: str) -> None:
            raise jinja2.TemplateError(message)

        def strftime_now(fmt: str) -> str:
            # The replay date, not the collection date.
            return datetime.now().strftime(fmt)

        def tojson(
            value: Any,
            ensure_ascii: bool = False,
            indent: Optional[int] = None,
            separators: Optional[tuple[str, str]] = None,
            sort_keys: bool = False,
        ) -> str:
            return json.dumps(
                value,
                ensure_ascii=ensure_ascii,
                indent=indent,
                separators=separators,
                sort_keys=sort_keys,
            )

        env = jinja2.sandbox.ImmutableSandboxedEnvironment(
            trim_blocks=True,
            lstrip_blocks=True,
            extensions=["jinja2.ext.loopcontrols"],
        )
        env.globals["raise_exception"] = raise_exception
        env.globals["strftime_now"] = strftime_now
        env.filters["tojson"] = tojson
        self.source = source
        self.bos_token = bos_token
        self.eos_token = eos_token
        self._template = env.from_string(source)

    def render(
        self,
        messages: Sequence[Mapping[str, Any]],
        add_generation_prompt: bool = True,
        **template_kwargs: Any,
    ) -> str:
        """Render `messages` to the prompt text.

        Args:
            messages: Chat turns, each with ``role`` and ``content``.
            add_generation_prompt: Whether to end with the assistant-turn
                opener.
            **template_kwargs: Extra template variables (for example,
                ``enable_thinking``).

        Returns:
            Rendered text, unmodified (no strip, no BOS added beyond what the
            template emits).

        Raises:
            jinja2.exceptions.TemplateError: When the template calls
                ``raise_exception`` or fails to render.
        """
        return self._template.render(
            messages=list(messages),
            add_generation_prompt=add_generation_prompt,
            bos_token=self.bos_token,
            eos_token=self.eos_token,
            **template_kwargs,
        )


def _spec_repo_revision(model: str) -> tuple[dict[str, Any], str, str]:
    """Return ``(deploy spec, tokenizer repo, pinned revision)`` for `model`.

    Matches ``tokenization.for_model``: the pinned revision applies only when
    the tokenizer comes from the weights repository.

    Raises:
        KeyError: When `model` has no deploy spec.
        TemplateUnavailable: When the spec pins no revision of the tokenizer
            repository.
    """
    spec = specs.EC2_DEPLOY_SPECS.get(model)
    if spec is None:
        raise KeyError(f"no EC2_DEPLOY_SPECS entry for model {model!r}")
    repo = spec.get("tokenizer_hf_id") or spec["hf_model_id"]
    revision = (
        tokenization.pinned_revision(spec)
        if repo == spec["hf_model_id"]
        else None
    )
    if revision is None:
        raise TemplateUnavailable(
            f"{model}: the deploy spec pins no tokenizer revision for {repo}; "
            "the prompt cannot be rebuilt from a moving HEAD"
        )
    return spec, repo, revision


def _hub_json(
    repo: str, filename: str, revision: Optional[str], local_files_only: bool
) -> Any:
    """Download one JSON file from the hub (cache-aware) and parse it."""
    # Late: importing this file, and reading a vendored config, stay free of the
    # hub package.
    # pylint: disable-next=import-outside-toplevel
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(
        repo, filename, revision=revision, local_files_only=local_files_only
    )
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _token_text(model: str, config: Mapping[str, Any], name: str) -> str:
    """Return the special token `name` of a tokenizer config as text.

    Raises:
        TemplateUnavailable: When the entry is neither a string nor a
            ``{"content": <string>}`` mapping.
    """
    value = config.get(name)
    if isinstance(value, Mapping):
        value = value.get("content")
    if not isinstance(value, str):
        raise TemplateUnavailable(
            f"{model}: tokenizer_config.json has no text for {name}: {value!r}"
        )
    return value


def load_chat_template(
    model: str, *, local_files_only: bool = False
) -> ChatTemplate:
    """Load the pinned chat template of `model`'s checkpoint.

    Reads the repository and revision from the deploy spec (the revision the box
    serves). Uses ``chat_template.jinja`` when present, else the
    ``chat_template`` entry of ``tokenizer_config.json`` (a string, or a list of
    ``{"name", "template"}`` entries of which ``"default"`` is taken), with
    ``bos_token`` and ``eos_token`` from the same config. Never falls back to a
    hand-written template.

    Args:
        model: Roster key with an ``EC2_DEPLOY_SPECS`` entry.
        local_files_only: Use only the local Hugging Face cache (no network).

    Returns:
        The compiled template with the config's special tokens.

    Raises:
        KeyError: When `model` has no deploy spec.
        TemplateUnavailable: When the deploy spec pins no revision, when no
            template can be read, when the config has no text for ``bos_token``
            or ``eos_token``, or when fetching ``chat_template.jinja`` fails
            without a confirmed "not in the repository" answer (including, with
            `local_files_only`, a file that is simply not cached rather than
            marked ``_CACHED_NO_EXIST``).
    """
    # Late: importing this file, and planning with an injected template, stay
    # free of the hub package.
    # pylint: disable-next=import-outside-toplevel
    from huggingface_hub import (
        _CACHED_NO_EXIST,
        hf_hub_download,
        try_to_load_from_cache,
    )

    # Late: as the import above.
    # pylint: disable-next=import-outside-toplevel
    from huggingface_hub.errors import (
        EntryNotFoundError,
        LocalEntryNotFoundError,
    )

    _, repo, revision = _spec_repo_revision(model)
    where = f"{repo}@{revision}"
    try:
        config = _hub_json(
            repo, "tokenizer_config.json", revision, local_files_only
        )
    # The hub raises a wide family here.
    except Exception as exc:
        raise TemplateUnavailable(
            f"{model}: cannot load tokenizer_config.json of {where}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    # Preference order: the repository's own template file, then the config
    # entry.
    source: Optional[str] = None
    try:
        path = hf_hub_download(
            repo,
            "chat_template.jinja",
            revision=revision,
            local_files_only=local_files_only,
        )
        source = Path(path).read_text(encoding="utf-8")
    except LocalEntryNotFoundError as exc:
        # LocalEntryNotFoundError subclasses EntryNotFoundError, so it must be
        # caught first. Offline, the hub raises it both for a file that is
        # simply not cached and for a file the hub once answered "not in the
        # repository" (recorded as a .no_exist marker). Only the second is a
        # real absence; falling back on the first could pick a different
        # template than the repository's own file.
        marker = try_to_load_from_cache(
            repo, "chat_template.jinja", revision=revision
        )
        if marker is not _CACHED_NO_EXIST:
            raise TemplateUnavailable(
                f"{model}: cannot fetch chat_template.jinja of {where}: it is "
                "not in the local cache and no cached 'not in the repository' "
                "answer exists: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
    except EntryNotFoundError:
        # the hub said the repository has no template file: the config entry
        # decides
        pass
    except Exception as exc:
        raise TemplateUnavailable(
            f"{model}: cannot fetch chat_template.jinja of {where}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if source is None:
        entry = config.get("chat_template")
        if isinstance(entry, str):
            source = entry
        elif isinstance(entry, list):
            named = {
                e.get("name"): e.get("template")
                for e in entry
                if isinstance(e, Mapping)
            }
            source = named.get("default")
    if not isinstance(source, str) or not source:
        raise TemplateUnavailable(
            f"{model}: {where} has no chat_template.jinja and its "
            "tokenizer_config.json has no usable chat_template; refusing to "
            "guess a template"
        )
    return ChatTemplate(
        source,
        bos_token=_token_text(model, config, "bos_token"),
        eos_token=_token_text(model, config, "eos_token"),
    )


def load_model_config(model: str) -> tuple[dict[str, Any], str]:
    """Return ``(config.json dict, source description)`` for `model`.

    Uses the vendored entry in ``scripts/arch/arch_configs_raw.json`` first when
    its ``revision`` matches the deploy spec's pinned revision; otherwise
    downloads ``config.json``.

    Args:
        model: Roster key with an ``EC2_DEPLOY_SPECS`` entry.

    Raises:
        KeyError: When `model` has no deploy spec.
        OSError: When the vendored file cannot be read.
        ValueError: When the vendored file is not valid JSON.
        TemplateUnavailable: When the deploy spec pins no revision, or when the
            vendored copy does not apply and the download fails.
    """
    _, repo, revision = _spec_repo_revision(model)
    entry = json.loads(_ARCH_CONFIGS_PATH.read_text(encoding="utf-8")).get(
        model
    )
    if (
        isinstance(entry, Mapping)
        and entry.get("revision") == revision
        and isinstance(entry.get("config"), dict)
    ):
        return (
            dict(entry["config"]),
            f"vendored scripts/arch/arch_configs_raw.json @{revision}",
        )
    try:
        config = _hub_json(repo, "config.json", revision, False)
    except Exception as exc:
        raise TemplateUnavailable(
            f"{model}: cannot load config.json of {repo}@{revision}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return config, f"downloaded config.json of {repo}@{revision}"


def attention_shape(config: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(n_attention_layers, n_heads)`` for a model config.

    Reads ``text_config`` when present (multimodal configs), else `config`
    itself. Heads come from ``num_attention_heads``. Layers are the count of
    ``"*"`` in ``hybrid_override_pattern`` when present and truthy (state-space
    blocks do not call the capture plugin), else ``num_hidden_layers``.

    Args:
        config: Parsed ``config.json``.

    Returns:
        Attention layer count and attention head count.

    Raises:
        ValueError: When the head or layer count cannot be read or the layer
            count is below 1.

    Examples:
        >>> attention_shape(
        ...     {"num_hidden_layers": 61, "num_attention_heads": 128}
        ... )
        (61, 128)
        >>> attention_shape(
        ...     {
        ...         "text_config": {
        ...             "num_hidden_layers": 60,
        ...             "num_attention_heads": 32,
        ...         }
        ...     }
        ... )
        (60, 32)
        >>> attention_shape(
        ...     {
        ...         "hybrid_override_pattern": "M-M*M-*",
        ...         "num_attention_heads": 32,
        ...         "num_hidden_layers": 7,
        ...     }
        ... )
        (2, 32)
    """
    cfg = config.get("text_config") or config
    heads = cfg.get("num_attention_heads")
    if not isinstance(heads, int):
        raise ValueError("config has no integer num_attention_heads")
    pattern = cfg.get("hybrid_override_pattern")
    if pattern:
        layers = str(pattern).count("*")
    else:
        layers = cfg.get("num_hidden_layers")
    if not isinstance(layers, int) or layers < 1:
        raise ValueError(
            "config has no attention layer count (hybrid_override_pattern / "
            "num_hidden_layers)"
        )
    return layers, heads


# --------------------------------------------------------------- rebuild a mark


@dataclass
class Rebuilt:
    """A mark's rebuilt token sequence and key classes."""

    #: Token ids of the rendered generation prompt.
    prompt_ids: tuple[int, ...]
    #: Token ids of reasoning, delimiters, response and end-of-turn.
    completion_ids: tuple[int, ...]
    #: Key class per token of ``prompt + completion`` (see
    #: ``attention.token_classes``).
    classes: tuple[int, ...]
    #: The rendered prompt.
    prompt_text: str
    #: The rebuilt completion text.
    completion_text: str
    #: Places where this mark's rebuild needed a judgement.
    notes: tuple[str, ...]


def _range_in_prompt(
    span: tuple[int, int], query: str, located: str, q_start: int
) -> tuple[int, int]:
    """Shift a pad range of `query` to prompt coordinates.

    Raises:
        ValueError: When the range reaches into whitespace that the template
            stripped from the query.
    """
    lead = len(query) - len(query.lstrip()) if located != query else 0
    low, high = span[0] - lead, span[1] - lead
    if low < 0 or high > len(located):
        raise ValueError(
            f"pad range {tuple(span)} reaches into whitespace that the chat "
            "template stripped from the query; the pad cannot be labelled"
        )
    return q_start + low, q_start + high


def _pad_span_in_pieces(
    offsets: Sequence[tuple[int, int]],
    pieces: Sequence[str],
    pad_query_span: tuple[int, int],
    query: str,
    located: str,
    q_start: int,
) -> tuple[tuple[int, int], int]:
    """Map a pad range of the query to ``token_classes`` coordinates.

    Also counts straddlers. ``rebuild_sequence`` blanks pieces outside the
    query, so the concatenated pieces start at the first token overlapping the
    query rather than at prompt offset 0. Shifts the range from query to prompt
    coordinates, then subtracts the first non-empty piece's start offset after
    checking that non-empty pieces tile the prompt without gaps or overlaps.

    Args:
        offsets: ``(start, end)`` prompt-text character offsets for every prompt
            token.
        pieces: Per-token pieces built by ``rebuild_sequence`` (empty outside
            the query).
        pad_query_span: Validated pad range in `query` coordinates.
        query: Stored query text.
        located: Query as found in the prompt (`query`, or its stripped form).
        q_start: Offset of `located` in the prompt text.

    Returns:
        ``(piece_span, straddling_count)``, where `straddling_count` is the
        number of tokens with a non-empty piece containing a span edge strictly
        inside them.

    Raises:
        ValueError: When the range reaches into stripped whitespace, or when the
            non-empty pieces are not adjacent in the prompt text (so no single
            shift maps between coordinate systems).
    """
    low, high = _range_in_prompt(pad_query_span, query, located, q_start)

    # The pieces concatenate to the prompt text from the first overlapping
    # token on only while those tokens tile it without gaps or overlaps.
    kept = [
        (start, end) for (start, end), piece in zip(offsets, pieces) if piece
    ]
    if any(
        a_end != b_start for (_, a_end), (b_start, _) in zip(kept, kept[1:])
    ):
        raise ValueError(
            "the tokens that overlap the query are not adjacent in the prompt "
            "text; the pad span cannot be mapped to piece coordinates"
        )
    origin = kept[0][0] if kept else 0
    straddling = sum(
        1 for start, end in kept if start < low < end or start < high < end
    )
    return (low - origin, high - origin), straddling


def _pad_spans_in_pieces(
    offsets: Sequence[tuple[int, int]],
    pieces: Sequence[str],
    pad_query_spans: Sequence[tuple[int, int]],
    query: str,
    located: str,
    q_start: int,
) -> tuple[list[tuple[int, int]], frozenset[int], int]:
    """Map several query pad ranges to ``token_classes`` coordinates.

    The mapping does not require tiling. Membership is decided per token in
    prompt coordinates (a token with a non-empty piece whose ``[start, end)``
    lies inside the merged union of the ranges), then each contiguous run of
    members is mapped via cumulative piece lengths. This avoids single-shift
    failures on byte-level tokenizers whose offsets overlap across a split
    character.

    Args:
        offsets: ``(start, end)`` prompt-text character offsets for every prompt
            token.
        pieces: Per-token pieces built by ``rebuild_sequence`` (empty outside
            the query).
        pad_query_spans: Validated pad ranges in `query` coordinates; they may
            touch.
        query: Stored query text.
        located: Query as found in the prompt (`query`, or its stripped form).
        q_start: Offset of `located` in the prompt text.

    Returns:
        ``(piece_spans, member_indices, straddling_count)``: one span per run of
        consecutive member tokens in piece-concatenation coordinates, the member
        token indices, and the count of non-empty-piece tokens that overlap the
        union without lying inside it.

    Raises:
        ValueError: When a range reaches into stripped whitespace.
    """
    # Prompt coordinates, joined where they touch, so a token crossing the
    # shared edge of two adjacent ranges lies inside the union.
    union = attention.union_of_spans(
        [
            _range_in_prompt(span, query, located, q_start)
            for span in pad_query_spans
        ],
        q_start + len(located),
    )

    members: list[int] = []
    straddling = 0
    cursor = (
        0  # first range that can still hold a token (tokens come in text order)
    )
    for index, ((start, end), piece) in enumerate(zip(offsets, pieces)):
        if not piece:
            continue
        while cursor < len(union) and union[cursor][1] <= start:
            cursor += 1
        # Ranges are disjoint and do not touch, so only the current one can
        # contain the token; the next one may still overlap it (a token that
        # spans a gap between two ranges).
        if (
            cursor < len(union)
            and union[cursor][0] <= start
            and end <= union[cursor][1]
        ):
            members.append(index)
        elif any(
            lo < end and start < hi for lo, hi in union[cursor : cursor + 2]
        ):
            straddling += 1

    # Piece coordinates: cumulative piece lengths, one span per run of
    # consecutive members.
    cum = [0]
    for piece in pieces:
        cum.append(cum[-1] + len(piece))
    piece_spans: list[tuple[int, int]] = []
    run_start: Optional[int] = None
    for pos, index in enumerate(members):
        if run_start is None:
            run_start = index
        if pos + 1 == len(members) or members[pos + 1] != index + 1:
            piece_spans.append((cum[run_start], cum[index + 1]))
            run_start = None
    return piece_spans, frozenset(members), straddling


def rebuild_sequence(
    query: str,
    reasoning: Optional[str],
    response: str,
    *,
    tokenizer: Any,
    template: Any,
    fmt: ReasoningFormat,
    pad_query_span: Optional[tuple[int, int]] = None,
    system: Optional[str] = None,
    pad_query_spans: Optional[Sequence[tuple[int, int]]] = None,
    label_answer: bool = False,
) -> Rebuilt:
    """Rebuild one mark's prompt ids, completion ids and key classes.

    Rebuilds them from stored text. Renders the generation prompt for a single
    user turn (preceded by a system turn when `system` is given) with thinking
    on, locates the query, builds the completion text without extra whitespace
    around delimiters (omitting `fmt.think_open` when the prompt already ends
    with it), and encodes prompt and completion separately. Prompt tokens
    overlapping the query keep their text as their piece; other prompt tokens
    get an empty piece (class 2). Completion tokens are class 3 unless
    `label_answer` marks the answer as class 4.

    The query must occur once in the rendered prompt. `pad_query_span` is mapped
    to piece coordinates and passed as ``pad_span``. An empty span
    (``start == end``) marks no class-1 token, skips piece-coordinate mapping
    (avoiding tiling failures on overlapping byte-split offsets), and records
    ``"no pad class (deduction)"``.

    With `pad_query_spans`, a prompt token is class 1 when its piece is
    non-empty and its range lies inside the union of the ranges
    (``_pad_spans_in_pieces``). The classes returned by ``token_classes`` are
    verified against that member set.

    With `label_answer`, completion tokens starting at or after `response`
    (including `fmt.end_of_turn`) are class 4 (``attention.ANSWER_CLASS``);
    tokens straddling the boundary stay class 3, and marks without stored
    reasoning have all completion tokens as class 4.

    With `system`, checks only that `system` or its stripped form appears in the
    rendered prompt (templates may trim or move it); system tokens stay class 2.

    Args:
        query: Stored user message; must contain a non-whitespace character.
        reasoning: Stored reasoning, or ``None``/empty (rebuilt as an empty
            block).
        response: Stored response text.
        tokenizer: ``HFTokenizer``-like object with ``encode_ids`` and
            ``encode_offsets``.
        template: ``ChatTemplate``-like object with ``render``.
        fmt: Model thinking delimiters and template kwargs.
        pad_query_span: Half-open ``[start, end)`` pad range inside `query`.
            ``None`` selects the longest whitespace run by rule. Shifted if the
            template stripped `query`.
        system: Optional system message rendered before the user turn.
        pad_query_spans: Half-open pad ranges inside `query`; may touch.
            Mutually exclusive with `pad_query_span`.
        label_answer: Whether to label answer tokens class 4.

    Returns:
        The rebuilt sequence, with
        ``len(classes) == len(prompt_ids) + len(completion_ids)``.

    Raises:
        TemplateMismatch: When `query` is empty/whitespace-only or does not
            occur exactly once in the rendered prompt, or when `system` (and
            its stripped form) is absent from it.
        ValueError: When `pad_query_span` and `pad_query_spans` are both given,
            any range is out of bounds or reaches into whitespace that the
            template stripped, non-empty pieces fail tiling for
            `pad_query_span`, or returned class-1
            tokens differ from the union members for `pad_query_spans`.
        AssertionError: When the tokenizer returns a different number of offsets
            than ids.
    """
    notes: list[str] = []
    if pad_query_span is not None and not 0 <= pad_query_span[
        0
    ] <= pad_query_span[1] <= len(query):
        raise ValueError(
            f"pad_query_span {tuple(pad_query_span)} must satisfy "
            "0 <= start <= end <= "
            f"{len(query)} (the length of the query)"
        )
    if pad_query_spans is not None:
        if pad_query_span is not None:
            raise ValueError("pass pad_query_span or pad_query_spans, not both")
        for item in pad_query_spans:
            if not 0 <= item[0] <= item[1] <= len(query):
                raise ValueError(
                    f"pad_query_spans element {tuple(item)} must satisfy "
                    "0 <= start <= end <= "
                    f"{len(query)} (the length of the query)"
                )

    # Phase 1: render the prompt and locate the query in it.
    messages: list[dict[str, str]] = [{"role": "user", "content": query}]
    if system is not None:
        messages.insert(0, {"role": "system", "content": system})
    prompt_text = template.render(
        messages=messages, add_generation_prompt=True, **fmt.template_kwargs
    )
    if not query.strip():
        raise TemplateMismatch("the stored query is empty or whitespace-only")
    # A template may drop system messages without complaint; the rebuilt prompt
    # would then lack the text the model was given, so refuse instead of
    # measuring another sequence.
    if (
        system is not None
        and system not in prompt_text
        and system.strip() not in prompt_text
    ):
        raise TemplateMismatch(
            "the rendered prompt does not contain the system message; "
            "the chat template dropped or rewrote it"
        )
    located = query
    q_start = prompt_text.find(located)
    if q_start < 0:
        located = query.strip()
        q_start = prompt_text.find(located)
        if q_start < 0:
            raise TemplateMismatch(
                "the rendered prompt does not contain the stored query"
            )
        notes.append("template stripped the query")
    q_end = q_start + len(located)
    if prompt_text.count(located) != 1:
        raise TemplateMismatch(
            f"the stored query occurs {prompt_text.count(located)} times "
            "in the rendered prompt; its position is ambiguous"
        )

    # Phase 2: completion text. No whitespace is inserted around the delimiters:
    # whatever separated reasoning from answer at collection time is unknown.
    if not reasoning:
        notes.append("no reasoning stored")
    body = reasoning or ""
    if prompt_text.rstrip().endswith(fmt.think_open.strip()):
        notes.append("thinking opened by the template")
        completion_text = body + fmt.think_close + response + fmt.end_of_turn
    else:
        completion_text = (
            fmt.think_open + body + fmt.think_close + response + fmt.end_of_turn
        )

    # Phase 3: encode the two halves separately. Generation never merges a token
    # across the prompt/completion boundary (the prompt was fixed before the
    # first token was sampled), whereas encoding the concatenation could. The
    # template already emits its own BOS, so no special tokens are added.
    prompt_ids = tuple(int(t) for t in tokenizer.encode_ids(prompt_text))
    completion_ids = tuple(
        int(t) for t in tokenizer.encode_ids(completion_text)
    )

    # Phase 3b: the first answer token, with `label_answer`. The response starts
    # right after the closer (nothing is inserted), so its offset in the
    # completion text is known exactly.
    answer_start: Optional[int] = None
    if label_answer:
        if not reasoning:
            answer_start = (
                0  # no stored reasoning: the whole completion is the answer
            )
            notes.append(
                f"answer tokens: all {len(completion_ids)} completion tokens "
                "class 4 (no reasoning)"
            )
        else:
            boundary = (
                len(completion_text) - len(fmt.end_of_turn) - len(response)
            )
            c_offsets = tokenizer.encode_offsets(completion_text)
            if len(c_offsets) != len(completion_ids):
                raise AssertionError(
                    f"tokenizer returned {len(c_offsets)} offsets for "
                    f"{len(completion_ids)} completion ids"
                )
            answer_start = next(
                (
                    i
                    for i, (start, _) in enumerate(c_offsets)
                    if start >= boundary
                ),
                len(c_offsets),
            )
            straddle = sum(
                1 for start, end in c_offsets if start < boundary < end
            )
            notes.append(
                f"answer tokens: {len(completion_ids) - answer_start} class 4, "
                f"{straddle} straddle the reasoning/answer boundary"
            )

    # Phase 4: key classes from character offsets. Offsets, not per-token
    # decode, on purpose: decoding one byte-level BPE token can split a UTF-8
    # character.
    offsets = tokenizer.encode_offsets(prompt_text)
    if len(offsets) != len(prompt_ids):
        raise AssertionError(
            f"tokenizer returned {len(offsets)} offsets for "
            f"{len(prompt_ids)} prompt ids"
        )
    pieces = [
        prompt_text[start:end] if start < q_end and end > q_start else ""
        for start, end in offsets
    ]
    pad_span: Optional[tuple[int, int]] = None
    n_straddle = 0
    if pad_query_spans is not None:
        piece_spans, members, n_straddle = _pad_spans_in_pieces(
            offsets, pieces, pad_query_spans, query, located, q_start
        )
        classes = attention.token_classes(
            prompt_ids,
            completion_ids,
            lambda ids: pieces,
            pad_spans=piece_spans,
            answer_start=answer_start,
        )
        # The member set was decided in prompt coordinates; the classes come
        # from piece coordinates. They must name the same tokens, or the mapping
        # went wrong somewhere (non-monotone offsets, say), and the job would
        # carry a pad it does not have.
        labelled = frozenset(
            i for i, c in enumerate(classes[: len(prompt_ids)]) if c == 1
        )
        if labelled != members:
            raise ValueError(
                f"the class-1 tokens ({len(labelled)}) differ from the "
                f"tokens inside the pad ranges ({len(members)}); "
                "the ranges cannot be mapped to piece coordinates"
            )
        notes.append(
            f"pad ranges by construction: {len(members)} tokens class 1 in "
            f"{len(pad_query_spans)} ranges, "
            f"{n_straddle} straddle an edge of a range"
        )
    else:
        if pad_query_span is None:
            pass
        elif pad_query_span[0] == pad_query_span[1]:
            # An empty span labels nothing, so the piece-coordinate mapping is
            # not needed, and it must be skipped: a tokenizer that splits one
            # character into byte tokens (U+2227 in Nemotron) gives overlapping
            # offsets such as (538, 540) then (539, 540), and the mapping's
            # tiling check would refuse the whole cell. (0, 0) is valid for any
            # text.
            pad_span = (0, 0)
            notes.append("no pad class (deduction)")
        else:
            pad_span, n_straddle = _pad_span_in_pieces(
                offsets, pieces, pad_query_span, query, located, q_start
            )
        classes = attention.token_classes(
            prompt_ids,
            completion_ids,
            lambda ids: pieces,
            pad_span=pad_span,
            answer_start=answer_start,
        )
        if (
            pad_query_span is not None
            and pad_query_span[0] != pad_query_span[1]
        ):
            n_pad = classes[: len(prompt_ids)].count(1)
            notes.append(
                f"pad span by construction: {n_pad} tokens class 1, "
                f"{n_straddle} straddle an edge of the span"
            )
    return Rebuilt(
        prompt_ids=prompt_ids,
        completion_ids=completion_ids,
        classes=tuple(classes),
        prompt_text=prompt_text,
        completion_text=completion_text,
        notes=tuple(notes),
    )


# --------------------------------------------------------------- stored results


@dataclass(frozen=True)
class Run:
    """The stored transcripts one manifest covers.

    Frozen, so planned jobs can be grouped by it.

    Induction: one result file, ``<arm>--<stamp>.yaml`` of one seed. Deduction:
    one ``<rung>/<arm>`` folder of one model's rows.
    """

    arm: str
    #: Induction: the result file. Deduction: the rows file the folder's cells
    #: were read from.
    path: Path
    #: Folder of the run's captures below the key prefix.
    key_dir: str
    #: Induction only.
    seed: Optional[int] = None
    #: Induction only: file stem after ``<arm>--`` (an ISO-like UTC stamp;
    #: contains ``:``).
    stamp: str = ""
    #: Deduction only.
    rung: str = ""


def find_runs(results_root: Path, model: str) -> list[Run]:
    """Return the run that counts for every seed and arm of `model`.

    Under ``<results_root>/induction/<model>/seed=<s>/``, chooses the
    earliest-stamped file (lexicographic minimum) per arm of ``ARMS`` because
    the results store is append-only and released results count the first
    collection. Files with a ``.superseded`` marker are skipped. Same rule as
    ``smolbench.induction.repro.select_runs``, but only `model`'s folder is
    read, so a stray folder of another model cannot stop this one's replay.

    Args:
        results_root: Folder holding
            ``induction/<model>/seed=<s>/<arm>--<stamp>.yaml``.
        model: Roster key.

    Returns:
        Runs sorted by seed, then ``ARMS`` order; empty when the model has no
        files.

    Raises:
        ValueError: When a ``seed=`` directory name does not end in an integer.
    """
    found = earliest_local_runs(Path(results_root) / "induction" / model)
    return [
        Run(
            arm,
            path,
            f"induction/{model}/seed={seed}/{path.stem}",
            seed=seed,
            stamp=path.stem.removeprefix(f"{arm}--"),
        )
        for seed in sorted({seed for seed, _ in found})
        for arm in ARMS
        if (path := found.get((seed, arm)))
    ]


def _int_set(
    values: Optional[Sequence[int]], name: str
) -> Optional[frozenset[int]]:
    """Return `values` as a frozen set, or ``None`` when `values` is ``None``.

    ``None`` selects all. Preserves empty sequences as an empty set (select
    nothing). Rejects strings and bools so ``seeds="01"`` or ``reps=[True]``
    cannot silently mis-filter.

    Args:
        values: Filter values, or ``None``.
        name: Filter name (``"seeds"`` or ``"reps"``) used in error messages.

    Raises:
        ValueError: When an entry is not an integer (or is a bool).
    """
    if values is None:
        return None
    chosen = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, numbers.Integral):
            raise ValueError(f"{name} must be integers, got {value!r}")
        chosen.add(int(value))
    return frozenset(chosen)


def run_prefix(s3_prefix: str, run: Run) -> str:
    """Return the key prefix (with trailing ``/``) holding one run's captures.

    Args:
        s3_prefix: Key prefix above ``induction/`` or ``deduction/`` (no
            bucket); may be empty.
        run: Stored induction run or deduction ``<rung>/<arm>`` folder.

    Returns:
        ``<s3_prefix>/induction/<model>/seed=<seed>/<arm>--<stamp>/`` for
        induction, or ``<s3_prefix>/deduction/horn/<model>/<rung>/<arm>/`` for
        deduction.

    Examples:
        >>> run_prefix(
        ...     "a/b/", Run("lem", Path("m.jsonl"), "deduction/horn/m/m64/lem")
        ... )
        'a/b/deduction/horn/m/m64/lem/'
    """
    return (
        "/".join(part for part in (s3_prefix.strip("/"), run.key_dir) if part)
        + "/"
    )


@dataclass(frozen=True)
class PlannedJob:
    """A capture job plus where it came from."""

    job: attention.Job
    #: Induction: the stored result file. Deduction: the ``<rung>/<arm>``
    #: folder.
    run: Run
    #: Induction: the mark's index in its run. Deduction: the row's 0-based line
    #: index in the rows file.
    mark_index: int
    notes: tuple[str, ...]
    #: Induction: always ``None``: the stored marks carry no token counts, so
    #: the rebuilt length cannot be compared with the hosted service's
    #: (approximation 10). Deduction:
    #: ``{"prompt_tokens": ..., "completion_tokens": ...}`` as the service
    #: counted them.
    bedrock_token_counts: Optional[dict[str, int]] = None
    #: Deduction only: the cell's theory seed.
    seed: Optional[int] = None
    #: Deduction only: the cell's replicate number.
    rep: Optional[int] = None
    #: Deduction only: the 16-hex digest of ``prompt.md`` the row recorded and
    #: the rebuild checked.
    prompt_sha256: Optional[str] = None


def looks_misdecoded(text: Optional[str]) -> bool:
    """Return whether `text` looks like UTF-8 text decoded as ISO-8859-1.

    Round-trips `text` through Latin-1 encode and UTF-8 decode. Mis-decoded text
    succeeds and changes; valid non-ASCII Unicode or invalid UTF-8 byte
    sequences raise ``UnicodeError``, and pure ASCII comes back unchanged.
    Genuine Latin-1 characters that happen to form valid UTF-8 also return
    ``True``.

    Args:
        text: Stored query, reasoning or response.

    Returns:
        ``False`` for ``None``, empty strings, pure ASCII, or when the round
        trip raises; ``True`` otherwise when the round-tripped text differs from
        `text`.

    Examples:
        >>> looks_misdecoded("a \\u00e2\\u0086\\u0092 b")
        True
        >>> looks_misdecoded("a \\u2192 b")
        False
        >>> (
        ...     looks_misdecoded("plain ascii"),
        ...     looks_misdecoded(""),
        ...     looks_misdecoded(None),
        ... )
        (False, False, False)
    """
    if not text or text.isascii():
        return False
    try:
        return text.encode("latin-1").decode("utf-8") != text
    except UnicodeError:
        # UnicodeEncodeError (a character above U+00FF) or UnicodeDecodeError
        # (the bytes are not UTF-8): the text was not produced by the defect.
        return False


#: The arm whose pad is stated by construction (added rule lines plus trailing
#: whitespace).
RELATED_ARM: str = "related_intens"
#: The arm whose query the ``related_intens`` query extends; the pad is located
#: against it.
RELATED_BASE_ARM: str = "intens"
#: The arm whose added lines (the position listing after the rules) are class 1
#: with ``label_added_lines``; located against the ``intens`` query like the
#: related pad.
EXTENS_ARM: str = "extens"


def _related_pad_span(
    intens_query: str, related_query: str, arm: str = RELATED_ARM
) -> tuple[int, int]:
    """Return the range a query adds after the rules.

    The range is found by comparison with the query's ``intens`` query. Both
    arms located this way match the ``intens`` query up to the end of the real
    rule lines (the head, before ``bt.QUESTION_START``), then add lines before
    the question. ``related_intens`` adds irrelevant rule lines and whitespace
    (its pad); ``extens`` adds the position listing, one line per position with
    its newline. The range spans from the head to the last ``QUESTION_START``
    (matching ``bedrock_trio.check_related_prompts``), leaving the newline that
    opens ``QUESTION_START`` outside.

    Args:
        intens_query: The ``intens`` query of the same seed and question.
        related_query: The query of `arm`.
        arm: Arm name used in error messages.

    Returns:
        Half-open ``[start, end)`` slice of `related_query` with
        ``0 < start < end``.

    Raises:
        ValueError: When `intens_query` lacks ``QUESTION_START``, or
            `related_query` does not start with the head, lacks
            ``QUESTION_START`` after it, or has nothing between them.
    """
    cut = intens_query.find(bt.QUESTION_START)
    if cut < 0:
        raise ValueError(
            f"the intens query has no {bt.QUESTION_START!r}; "
            "cannot find the head"
        )
    head = intens_query[:cut]
    if not related_query.startswith(head):
        raise ValueError(
            f"the {arm} query does not start with the intens query's rules"
        )
    end = related_query.rfind(bt.QUESTION_START)
    if end < len(head):
        raise ValueError(
            f"the {arm} query has no {bt.QUESTION_START!r} after the rules"
        )
    if end == len(head):
        raise ValueError(
            f"the {arm} query has an empty pad "
            "(nothing between rules and question)"
        )
    return len(head), end


def _extens_listing_span(
    intens_query: str, extens_query: str
) -> tuple[int, int]:
    """Return the range of the position listing in an ``extens`` query.

    The listing is the class-1 lines. An ``extens`` prompt places the listing
    between the ``intens`` rules and the question
    (``smolbench.induction.periodic``: ``intensional + extensional``). Uses
    ``_related_pad_span`` and additionally checks that the text from
    ``QUESTION_START`` onward matches `intens_query`.

    Args:
        intens_query: The ``intens`` query of the same seed and question.

    Returns:
        Half-open ``[start, end)`` slice of `extens_query` covering every
        listing line with its own newline, with ``0 < start < end``.

    Raises:
        ValueError: As ``_related_pad_span`` (naming ``extens``), or when the
            question text differs from `intens_query`.
    """
    start, end = _related_pad_span(intens_query, extens_query, EXTENS_ARM)
    if (
        extens_query[end:]
        != intens_query[intens_query.find(bt.QUESTION_START) :]
    ):
        raise ValueError(
            "the extens query's question differs from the intens query's; "
            "cannot locate the listing"
        )
    return start, end


@dataclass
class _Built:
    """Runs or cells one model's plan covers, and what rebuilding them gave."""

    #: Induction: the stored result files. Deduction: the ``<rung>/<arm>``
    #: folders with a selected cell.
    runs: list[Run] = field(default_factory=list)
    #: The arms of the plan, in plan order (deduction: see ``_horn_arm_order``).
    arm_order: list[str] = field(default_factory=list)
    #: Induction: marks read. Deduction: cells selected (planned plus errored).
    marks: int = 0
    unreasoned: int = 0
    planned: list[PlannedJob] = field(default_factory=list)
    #: Plan errors; for deduction the file- and line-level ones come first.
    errors: list[str] = field(default_factory=list)
    #: arm -> the number of plan errors of that arm's marks or cells.
    errors_by_arm: Counter[str] = field(default_factory=Counter)
    #: The transcripts to rebuild. Deduction: in plan order: rung (natural
    #: order), arm (``arm_order``), seed, rep. Induction: read lazily, when
    #: ``_rebuild`` iterates.
    items: Iterable["_Item"] = ()
    #: Deduction only: arm -> exception rows left out of the selection (after
    #: the filters).
    exception_rows: Counter[str] = field(default_factory=Counter)


#: Allowed spelling of a rung or arm name in a rows file. Both become a folder
#: name in the rungs directory and a key component, so ``/`` and every other
#: unusual character is refused (and ``.`` and ``..`` are refused separately:
#: this class admits them).
_HORN_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _horn_name_ok(name: Any) -> bool:
    """Return whether `name` has the allowed spelling.

    Allowed: it matches ``[A-Za-z0-9._-]+`` and is not ``.`` or ``..``.
    """
    return (
        isinstance(name, str)
        and bool(_HORN_NAME_RE.match(name))
        and name not in (".", "..")
    )


def _natural_key(text: str) -> list[Union[int, str]]:
    """Return a sort key that orders ``m20`` before ``m64`` before ``m128``.

    Digit runs are ordered as numbers. Even positions are strings and odd ones
    integers for every input, so two keys always compare.
    """
    return [
        int(tok) if tok.isdigit() else tok for tok in re.split(r"(\d+)", text)
    ]


def _horn_arm_order(
    seen: Iterable[str], wanted: Optional[Sequence[str]]
) -> list[str]:
    """Return the arms of a deduction plan, in plan order.

    With an ``arms`` filter: its order, every arm present (also with no rows).
    Without: every arm of ``bt.HORN_ARMS`` in that order, then the other arms
    found in the rows, sorted.

    Design: all of ``bt.HORN_ARMS`` is listed even for an arm with no rows, as
    the induction plan lists every one of ``ARMS``, so two plans of one model
    read the same way.
    """
    if wanted is not None:
        return list(wanted)
    return list(dict.fromkeys((*bt.HORN_ARMS, *sorted(seen))))


def _horn_cell_key(row: Any) -> tuple[str, str, int, int]:
    """Return ``(rung, arm, seed, rep)`` of a parsed rows-file line.

    Raises:
        ValueError: When `row` is not a dict, lacks ``rung``, ``arm``, ``seed``,
            ``rep``, or ``verdict``, a name fails ``_horn_name_ok``, ``seed`` or
            ``rep`` is not a non-negative int (bools refused), ``verdict`` is
            not a string, or a non-exception row has no string ``ts``.
    """
    if not isinstance(row, dict):
        raise ValueError(
            f"the line is JSON but not an object ({type(row).__name__})"
        )
    for name in ("rung", "arm", "seed", "rep", "verdict"):
        if name not in row:
            raise ValueError(f"the row has no {name!r}")
    rung, arm, seed, rep = row["rung"], row["arm"], row["seed"], row["rep"]
    for label, name in (("rung", rung), ("arm", arm)):
        if not _horn_name_ok(name):
            raise ValueError(
                f"{label} {name!r} is not a folder name made of [A-Za-z0-9._-]"
            )
    for label, number in (("seed", seed), ("rep", rep)):
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or number < 0
        ):
            raise ValueError(
                f"{label} {number!r} is not a non-negative integer"
            )
    if not isinstance(row["verdict"], str):
        raise ValueError(f"verdict {row["verdict"]!r} is not a string")
    if row["verdict"] != "exception" and not isinstance(row.get("ts"), str):
        raise ValueError(
            "the row has no 'ts' string to order the cell's rows by"
        )
    return rung, arm, seed, rep


def _horn_select(model: str, sel: "ReplaySelection") -> _Built:
    """Read a deduction rows file and select one generation row per cell.

    Single reader for building, planning, replaying, and auditing. Reads the
    file once as bytes and splits on ``\\n`` only (like ``stats.row_lines``;
    ``str.splitlines`` also splits on U+2028). Blank lines are skipped, and line
    indices remain physical 0-based positions. A malformed unterminated last
    line becomes a plan error with its 1-based line number, reported as torn
    when it does not parse. A missing or unreadable file yields one plan error.

    Filters in `sel` apply before grouping. Rows with ``verdict == "exception"``
    are counted per arm and never selected. Among remaining rows in a cell,
    keeps the earliest by ``(ts, line index)`` (ISO UTC strings sort as text).
    Only the best row per cell is retained during scanning to avoid holding all
    reasoning text in memory.

    Returns:
        Selected cells in plan order, their folders, file/line errors, exception
        counts per arm, and arm order; nothing is rebuilt yet.

    Raises:
        ValueError: When any other line is malformed (the message names the file
            and the line).
        KeyError: When a selected row has no ``reasoning``.
    """
    rows_path = sel.rows_file(model)
    built = _Built(arm_order=_horn_arm_order((), sel.arms))
    try:
        chunks = rows_path.read_bytes().split(b"\n")
    except FileNotFoundError:
        built.errors.append(f"{rows_path}: the rows file does not exist")
        return built
    except OSError as exc:
        built.errors.append(
            f"{rows_path}: cannot read the rows file: "
            f"{type(exc).__name__}: {exc}"
        )
        return built

    best: dict[tuple[str, str, int, int], tuple[int, dict[str, Any]]] = {}
    for index, chunk in enumerate(chunks):
        if not chunk.strip():
            # blank line (also the empty piece after the final newline)
            continue
        try:
            row = json.loads(chunk.decode("utf-8"))
            key = rung, arm, seed, rep = _horn_cell_key(row)
        except (
            ValueError
        ) as exc:  # UnicodeDecodeError and JSONDecodeError are ValueErrors too
            # Skipping a damaged row could make a later row of its cell the
            # earliest one.
            if index < len(chunks) - 1:
                raise ValueError(
                    f"{rows_path}: line {index + 1}: {exc}"
                ) from exc
            # Torn: the last line, cut off before its newline (after a newline
            # the last piece is empty), so it does not parse. A last line that
            # parses but has a bad shape is reported with that reason.
            what = str(exc)
            if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
                what = (
                    "torn last line (no trailing newline and it does not "
                    f"parse: {exc}); a writer was cut off or is still writing"
                )
            built.errors.append(f"{rows_path}: line {index + 1}: {what}")
            continue
        # Filters first: a filtered-out row takes no part in the cells or the
        # counts.
        if any(
            wanted is not None and value not in wanted
            for value, wanted in (
                (arm, sel.arms),
                (seed, sel.seeds),
                (rep, sel.reps),
            )
        ):
            continue
        if row["verdict"] == "exception":
            built.exception_rows[arm] += 1
        elif key not in best or row["ts"] < best[key][1]["ts"]:
            best[key] = index, row  # equal stamps: the earlier line stays

    built.arm_order = _horn_arm_order(
        {key[1] for key in best} | set(built.exception_rows), sel.arms
    )
    order = sorted(
        best,
        key=lambda key: (
            _natural_key(key[0]),
            built.arm_order.index(key[1]),
            key[2:],
        ),
    )
    # (rung, seed) -> theory and lem lines, read once.
    theories: dict[tuple[str, int], Any] = {}
    items = []
    for rung, arm, seed, rep in order:
        index, row = best[rung, arm, seed, rep]
        run = Run(
            arm, rows_path, f"deduction/horn/{model}/{rung}/{arm}", rung=rung
        )
        # ``_horn_stem`` takes it back out of the job id
        stem = f"s{seed}.rep{rep}"
        items.append(
            _Item(
                (
                    f"{rows_path} line {index + 1} "
                    f"({rung}/{arm} seed {seed} rep {rep})"
                ),
                run,
                index,
                _UNSAFE_ID_CHAR.sub("-", f"horn.{rung}.{arm}.{stem}"),
                stem,
                row["reasoning"],
                functools.partial(_horn_cell_inputs, model, row, sel, theories),
            )
        )
    built.items = items
    built.runs = list(dict.fromkeys(item.run for item in items))
    return built


@dataclass(frozen=True)
class ReplaySelection:
    """Which stored transcripts one call replays, and how their jobs are built.

    ``plan_replay``, ``replay_model``, and ``audit_existing`` accept these
    fields as keywords and construct one selection. After initialization,
    filters are frozen sets, `mode` is resolved, and paths are ``Path`` objects.

    Raises:
        ValueError: When `study` or `mode` is unknown; `label_added_lines` or
            `label_answer_tokens` is not a ``bool``; a deduction-only field
            (`horn_rows`, `rungs_dir`, `arms`, `reps`) is set for induction;
            `arms` is a string or holds a non-string; `seeds` or `reps` holds a
            non-integer; or `job_ids` is empty, a string/bytes, or not a
            sequence/set of strings.
    """

    #: ``"induction"`` (default) or ``"horn"``.
    study: str = "induction"
    #: Induction: folder holding ``induction/<model>/...`` (see ``find_runs``).
    #: Ignored for ``study="horn"``.
    results_root: Path = DEFAULT_RESULTS_ROOT
    #: Deduction only: the rows file of the ONE model planned (refused for
    #: several). ``None`` (default): ``bt.horn_rows_path(model)`` for each one.
    horn_rows: Optional[Path] = None
    #: Deduction only: the rendered rungs; default ``bt.RUNGS_DIR``.
    rungs_dir: Optional[Path] = None
    #: Deduction only: keep only these arms (their order orders the plan) /
    #: replicate numbers. ``None`` keeps all.
    arms: Optional[Sequence[str]] = None
    reps: Optional[Sequence[int]] = None
    #: Only the runs (induction) or cells (deduction) of these seeds; every
    #: count, token total, per-arm number and the storage estimate then cover
    #: only them. ``None`` (default) is every seed; an empty sequence selects
    #: nothing.
    seeds: Optional[Sequence[int]] = None
    #: Allow-list of job ids (both studies); ``None`` (default) keeps every job.
    #: Only these are planned, sent, audited and manifested
    #: (``ReplayPlan.selected``). Duplicates collapse. An id not among the
    #: model's built jobs is an error.
    #: Formats: induction ``s<seed>.<arm>.<stamp, ":" as "-">.q<i>``, deduction
    #: ``horn.<rung>.<arm>.s<seed>.rep<rep>``.
    job_ids: Optional[Sequence[str]] = None
    #: Capture mode, ``"mass"`` or ``"summary"``; ``None`` (default) means
    #: ``"mass"`` for induction and ``"summary"`` for deduction. It is set on
    #: every job and picks the storage estimate. Summary mode stores sums over
    #: the response rows instead of per-row arrays, so its objects do not grow
    #: with the response length. The captures of the two modes of one job share
    #: a key, so a job captured in one mode is never re-sent in the other.
    mode: Optional[str] = None
    #: Capture context of this call (both studies), replacing
    #: ``resolve_capture_max_model_len(model, spec)``: an integer with
    #: ``0 < value <= spec["max_model_len"]``. Longer jobs are over-context.
    capture_max_model_len: Optional[int] = None
    #: Both studies: label the lines a condition adds as class 1. Deduction:
    #: every derivation-tree slot of a padded arm (``_horn_added_line_spans``);
    #: ``lem`` has none. Induction: the ``extens`` listing
    #: (``_extens_listing_span``). ``False`` keeps the classes the stored
    #: captures were made with (no class 1 in deduction; ``extens`` by rule).
    #: A cell or mark whose added lines cannot be located, or get no class-1
    #: token, is a plan error. The job keys do not depend on the flag: capture
    #: under a new ``s3_uri`` prefix, since a stored job is never re-sent.
    label_added_lines: bool = False
    #: Both studies: label the answer tokens as class 4 instead of 3
    #: (`label_answer` of ``rebuild_sequence``). A job with none is a plan
    #: error. The job keys do not depend on this flag either.
    label_answer_tokens: bool = False
    #: ``model -> object`` overrides of the pinned tokenizer, chat template and
    #: ``config.json`` (tests and offline use).
    tokenizer_for: Optional[Callable[[str], Any]] = None
    template_for: Optional[Callable[[str], Any]] = None
    config_for: Optional[Callable[[str], Mapping[str, Any]]] = None

    def __post_init__(self) -> None:
        _check_study(self.study)
        clean: dict[str, Any] = {
            "results_root": Path(self.results_root),
            "mode": _resolve_mode(self.mode, self.study),
        }
        for name in ("label_added_lines", "label_answer_tokens"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(
                    f"{name} must be a bool, got {getattr(self, name)!r}"
                )
        if self.study == "induction":
            extras = [
                n
                for n in ("horn_rows", "rungs_dir", "arms", "reps")
                if getattr(self, n) is not None
            ]
            if extras:
                raise ValueError(
                    f"{", ".join(extras)} apply only to study='horn'"
                )
        else:
            clean["rungs_dir"] = Path(
                bt.RUNGS_DIR if self.rungs_dir is None else self.rungs_dir
            )
        if self.arms is not None:
            if isinstance(self.arms, str) or not all(
                isinstance(arm, str) for arm in self.arms
            ):
                raise ValueError(
                    f"arms must be a sequence of arm names, got {self.arms!r}"
                )
            clean["arms"] = tuple(
                dict.fromkeys(self.arms)
            )  # drop duplicates, keep the order given
        clean |= {
            name: _int_set(getattr(self, name), name)
            for name in ("reps", "seeds")
        }
        clean["job_ids"] = _job_id_set(self.job_ids)
        for name, value in clean.items():
            object.__setattr__(self, name, value)

    def rows_file(self, model: str) -> Path:
        """Return the deduction rows file of `model`, whether or not it exists.

        Raises:
            ValueError: When ``horn_rows`` names a folder.
        """
        if self.horn_rows is None:
            return bt.horn_rows_path(model)
        path = Path(self.horn_rows)
        if path.is_dir():
            raise ValueError(
                f"horn_rows must name one rows file, not the folder {path}"
            )
        return path

    def tokenizer(self, model: str) -> Any:
        """Return the tokenizer of `model`.

        A load failure is ``TemplateUnavailable``.
        """
        if self.tokenizer_for:
            return self.tokenizer_for(model)
        try:
            return tokenization.for_model(model)
        except RuntimeError as exc:
            raise TemplateUnavailable(
                f"{model}: cannot load the tokenizer: {exc}"
            ) from exc

    def config(self, model: str) -> tuple[Mapping[str, Any], str]:
        """Return ``(config.json of `model`, where it came from)``."""
        if self.config_for is not None:
            return self.config_for(model), "injected config"
        return load_model_config(model)

    def audit_config(self, model: str) -> Mapping[str, Any]:
        """Return the config the content audit needs.

        Raises:
            RuntimeError: When the config cannot be loaded or has no attention
                shape.
        """
        try:
            config = self.config(model)[0]
            attention_shape(config)
        except (TemplateUnavailable, ValueError, OSError) as exc:
            raise RuntimeError(
                f"{model}: cannot audit captures without the model "
                f"config: {exc}"
            ) from exc
        return config


#: What rebuilding one transcript needs beyond the model's tokenizer, template
#: and format: the stored-text keywords of ``rebuild_sequence``, the plan error
#: when the rebuild must have a class-1 token and has none (``None``: it need
#: not), and the study's ``PlannedJob`` fields.
_Inputs = tuple[dict[str, Any], Optional[str], dict[str, Any]]


@dataclass(frozen=True)
class _Item:
    """A stored transcript to rebuild: an induction mark or a deduction cell."""

    #: Where it is stored; its plan error starts with this text.
    where: str
    run: Run
    #: ``PlannedJob.mark_index``.
    index: int
    job_id: str
    #: File stem of the capture under the run's key prefix.
    stem: str
    reasoning: Optional[str]
    #: Returns the rebuild inputs; a ``ValueError`` is this item's plan error.
    prepare: Callable[[], _Inputs]


def _refuse_misdecoded(**fields: Optional[str]) -> None:
    """Raise ``ValueError`` naming the `fields` whose text is mis-decoded.

    A mis-decoded field would be re-encoded into tokens the model never saw, and
    the error would surface only as a skewed class mix.
    """
    bad = [name for name, value in fields.items() if looks_misdecoded(value)]
    if bad:
        raise ValueError(
            f"mis-decoded text (UTF-8 read as ISO-8859-1) in "
            f"{", ".join(bad)}; not planned"
        )


def _induction_items(
    sel: ReplaySelection, runs: Sequence[Run]
) -> Iterator[_Item]:
    """Yield every mark of `runs`.

    A ``related_intens`` run looks up its ``intens`` run of the SAME seed among
    `runs` (the one run per seed and arm that ``find_runs`` chose), so the
    pairing survives a seed filter. With the flag ``sel.label_added_lines`` an
    ``extens`` run does the same. A ``related_intens`` mark whose ``intens``
    query is missing or does not match is a plan error and is not planned, with
    or without the flag.
    """
    run_of = {(r.seed, r.arm): r for r in runs}

    @functools.lru_cache(maxsize=None)
    def marks_of(run: Run) -> Sequence[Any]:
        return marks_from_yaml(run.path.read_text(encoding="utf-8")).marks

    def prepare(run: Run, idx: int, mark: Any) -> _Inputs:
        _refuse_misdecoded(
            query=mark.query, reasoning=mark.reasoning, response=mark.response
        )
        # By construction, from the intens query of the same seed and question:
        # always for related_intens; for extens only with the flag (else its pad
        # is found by rule).
        pad_span: Optional[tuple[int, int]] = None
        listing = run.arm == EXTENS_ARM and sel.label_added_lines
        if run.arm == RELATED_ARM or listing:
            what = (
                "the listing of an extens"
                if listing
                else "the pad of a related_intens"
            )
            base_run = run_of.get((run.seed, RELATED_BASE_ARM))
            if base_run is None:
                raise ValueError(
                    f"no {RELATED_BASE_ARM} run for seed {run.seed}; "
                    f"cannot locate {what} mark"
                )
            base = marks_of(base_run)
            if idx >= len(base):
                raise ValueError(
                    f"question {idx} is missing from the "
                    f"{RELATED_BASE_ARM} run "
                    f"({len(base)} questions); cannot locate the "
                    + ("listing" if listing else "pad")
                )
            pad_span = (_extens_listing_span if listing else _related_pad_span)(
                base[idx].query, mark.query
            )
        return (
            {
                "query": mark.query,
                "reasoning": mark.reasoning,
                "response": mark.response,
                "pad_query_span": pad_span,
            },
            # A labelled extens job without a class-1 token would read as
            # unpadded.
            (
                "the extens listing was located but no token is class 1 "
                "after the rebuild; not planned "
                "unlabelled"
                if listing
                else None
            ),
            {},
        )

    for run in runs:
        id_stamp = _UNSAFE_ID_CHAR.sub("-", run.stamp)  # a stamp holds ":"
        for idx, mark in enumerate(
            marks_from_yaml(run.path.read_text(encoding="utf-8")).marks
        ):
            yield _Item(
                f"{run.path}#q{idx}",
                run,
                idx,
                f"s{run.seed}.{run.arm}.{id_stamp}.q{idx}",
                f"q{idx}",
                mark.reasoning,
                functools.partial(prepare, run, idx, mark),
            )


def _check_answer_labelled(rebuilt: Rebuilt, label_answer_tokens: bool) -> None:
    """Refuse a rebuild that was asked to label answer tokens and labelled none.

    Raises:
        ValueError: When `label_answer_tokens` is true and no completion token
            is class 4.
    """
    if (
        label_answer_tokens
        and attention.ANSWER_CLASS
        not in rebuilt.classes[len(rebuilt.prompt_ids) :]
    ):
        raise ValueError(
            "label_answer_tokens: no completion token is class 4 after "
            "the rebuild; not planned"
        )


class _HornRowError(ValueError):
    """A selected deduction row cannot be rebuilt faithfully.

    The message says why.
    """


def _horn_cell_inputs(
    model: str,
    row: Mapping[str, Any],
    sel: ReplaySelection,
    theories: dict[tuple[str, int], Any],
) -> _Inputs:
    """Check one selected deduction row and return rebuild inputs.

    The row is checked against its rendered cell. Checks run in order; the first
    failure is the cell's plan error: (1) ``spec_key`` matches the model; (2)
    ``provider_system_prompt`` is falsy (its text is not stored); (3)
    ``prompt.md`` and ``system.md`` exist; (4) the first 16 hex chars of the
    SHA-256 digest of ``prompt.md`` bytes equal ``prompt_sha256``; (5)
    ``content`` and ``reasoning`` are ``None`` or ``str`` and not mis-decoded;
    (6) ``prompt_tokens`` and ``completion_tokens`` are non-bool integers. Both
    files are read with UTF-8 ``Path.read_text``.

    By default the pad span is empty. With ``sel.label_added_lines``, the pad
    spans come from ``_horn_added_line_spans`` (cached in `theories`), and every
    arm except ``lem`` must produce at least one class-1 token.

    Raises:
        ValueError: With the failure reason when any check above fails
            (``_HornRowError`` for row/cell checks, ``ValueError`` for
            mis-decoded text).
        KeyError: When the row has no ``content`` or ``reasoning``.
    """
    rung, arm, seed, rep = _horn_cell_key(row)
    if row.get("spec_key") != model:
        raise _HornRowError(
            f"spec_key {row.get("spec_key")!r} is not {model!r}"
        )
    if row.get("provider_system_prompt"):
        raise _HornRowError(
            "the collection added a provider system prompt "
            "(provider_system_prompt is true); "
            "its text is not stored, so the prompt cannot be rebuilt"
        )
    # Set for the deduction study.
    rungs_dir: Path = sel.rungs_dir  # type: ignore[assignment]
    cell_dir = rungs_dir / rung / f"s{seed:04d}" / arm
    paths = {name: cell_dir / name for name in ("prompt.md", "system.md")}
    for name, path in paths.items():
        if not path.is_file():
            raise _HornRowError(f"{name} not found at {path}")
    digest = hashlib.sha256(paths["prompt.md"].read_bytes()).hexdigest()[:16]
    if digest != row.get("prompt_sha256"):
        raise _HornRowError(
            f"prompt_sha256 {row.get("prompt_sha256")!r} of the row is not "
            f"the digest {digest} of "
            f"{paths["prompt.md"]}; the rung was rendered again since the "
            "collection"
        )
    text = {name: row[name] for name in ("content", "reasoning")}
    for name, value in text.items():
        if value is not None and not isinstance(value, str):
            raise _HornRowError(f"{name} is {type(value).__name__}, not text")
    _refuse_misdecoded(**text)
    counts = {
        name: row.get(name) for name in ("prompt_tokens", "completion_tokens")
    }
    for name, value in counts.items():
        if isinstance(value, bool) or not isinstance(value, int):
            raise _HornRowError(
                f"{name} {value!r} is not an integer "
                "(the usage the collection counted)"
            )
    query, system = (
        path.read_text(encoding="utf-8") for path in paths.values()
    )
    pad: dict[str, Any] = {"pad_query_span": (0, 0)}
    must_label = None
    if sel.label_added_lines:
        spans = _horn_added_line_spans(
            rungs_dir, rung, seed, arm, query, theories
        )
        pad = {"pad_query_spans": spans}
        if arm != "lem":
            # A padded arm that labels nothing would read as an arm without a
            # pad.
            must_label = (
                f"{len(spans)} added lines but no class-1 token after the "
                "rebuild; not planned unlabelled"
            )
    return (
        {
            "query": query,
            "reasoning": text["reasoning"],
            "response": text["content"] or "",
            "system": system,
            **pad,
        },
        must_label,
        {
            "bedrock_token_counts": counts,
            "seed": seed,
            "rep": rep,
            "prompt_sha256": digest,
        },
    )


def _library_lines(text: str, where: Path) -> tuple[int, list[tuple[int, str]]]:
    """Return the library heading's line index and the lines of `text`.

    Each line of `text` is returned as ``(offset, line)``. Splits on ``\\n``
    only (``str.splitlines`` also splits on U+2028).

    Raises:
        _HornRowError: When ``LIBRARY_HEADING`` occurs zero or more than one
            time (`where` names the file in the message).
    """
    lines = text.split("\n")
    if lines.count(horn_render.LIBRARY_HEADING) != 1:
        raise _HornRowError(
            f"{where}: {lines.count(horn_render.LIBRARY_HEADING)} "
            f"'{horn_render.LIBRARY_HEADING}' lines, expected exactly one; "
            "the added lines cannot be located"
        )
    offsets = itertools.accumulate((len(line) + 1 for line in lines), initial=0)
    return lines.index(horn_render.LIBRARY_HEADING), list(zip(offsets, lines))


def _horn_added_line_spans(
    rungs_dir: Path,
    rung: str,
    seed: int,
    arm: str,
    query: str,
    cache: dict[tuple[str, int], Any],
) -> list[tuple[int, int]]:
    """Return character ranges of the added lines in a deduction prompt.

    The result is empty for ``lem``. Added lines are determined from the theory
    rather than by diffing against ``lem``, because ``rep`` copies lemma lines
    into tree slots: ``arm_keys`` lists shown rule keys in order, and a line is
    added when its key is not a lemma key (a derivation-tree slot; the docstring
    of the ``horn.render`` module says what each arm puts there). The prompt
    text verifies the mapping: (1) the library heading occurs once, followed by
    ``len(shown)`` lines, a blank line, and a ``## `` heading; (2) the arm's
    lemma lines match the ``lem`` arm's lines (each after
    ``horn_render.LEMMA_TAG`` for ``marked-lemma``) position by position; (3)
    the added-line count equals ``len(theory.tree_keys())`` for every arm except
    ``lem``.

    Each range is ``[line start, line end + 1)``, including the trailing
    newline, so consecutive added lines form one contiguous range.

    Args:
        rungs_dir: Root holding
            ``<rung>/s<seed:04d>/{theory.json,<arm>/prompt.md}``.
        query: The cell's ``prompt.md`` text, as the rebuild reads it.
        cache: ``(rung, seed) -> (theory, lem library lines)``, populated on
            first use so each theory is read once across replicates and arms.

    Returns:
        Half-open ranges in `query` coordinates, in line order; empty for
        ``lem``.

    Raises:
        _HornRowError: When ``theory.json`` or ``lem/prompt.md`` is missing or
            unreadable, `arm` is unknown to the renderer, or any check above
            fails.
    """
    seed_dir = rungs_dir / rung / f"s{seed:04d}"
    key = (rung, seed)
    if key not in cache:
        theory_path, lem_path = (
            seed_dir / "theory.json",
            seed_dir / "lem" / "prompt.md",
        )
        for path in (theory_path, lem_path):
            if not path.is_file():
                raise _HornRowError(
                    f"{path.name} not found at {path}; "
                    "the added lines cannot be located"
                )
        try:
            theory = Theory.from_json(theory_path.read_text(encoding="utf-8"))
        except (ValueError, KeyError, TypeError) as exc:
            raise _HornRowError(
                f"{theory_path}: cannot read the theory: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        lem_text = lem_path.read_text(encoding="utf-8")
        head, lines = _library_lines(lem_text, lem_path)
        n_lemmas = len(theory.lemmas())
        if (
            len(lines) <= head + 1 + n_lemmas
            or lines[head + 1 + n_lemmas][1] != ""
        ):
            raise _HornRowError(
                f"{lem_path}: the theory has {n_lemmas} lemmas, but the "
                "lem arm's library is not "
                f"{n_lemmas} lines followed by a blank line; the prompt and "
                "the theory disagree"
            )
        cache[key] = (
            theory,
            [line for _, line in lines[head + 1 : head + 1 + n_lemmas]],
        )
    theory, lem_lines = cache[key]
    try:
        shown, _ = horn_render.arm_keys(theory, arm)
    except ValueError as exc:
        raise _HornRowError(f"arm {arm!r}: {exc}") from exc
    lemma_keys = {rule.key for rule in theory.lemmas()}

    where = seed_dir / arm / "prompt.md"
    head, lines = _library_lines(query, where)
    first, after = head + 1, head + 1 + len(shown)
    tail = [line for _, line in lines[after : after + 2]]
    if len(lines) < after + 2 or tail[0] != "" or not tail[1].startswith("## "):
        raise _HornRowError(
            f"{where}: the theory shows {len(shown)} library lines for arm "
            f"{arm!r}, but line "
            f"{after + 1} of the prompt is not the blank line before the "
            "next heading; the "
            "prompt and the theory disagree"
        )
    tag = horn_render.LEMMA_TAG if arm == "marked-lemma" else ""
    kept = [
        line
        for (_, line), k in zip(lines[first:after], shown)
        if k in lemma_keys
    ]
    wanted = [tag + line for line in lem_lines]
    if kept != wanted:
        mismatch = next(
            (i for i, (a, b) in enumerate(zip(kept, wanted)) if a != b),
            min(len(kept), len(wanted)),
        )
        raise _HornRowError(
            f"{where}: {len(kept)} lemma lines, the lem arm has "
            f"{len(lem_lines)}; first "
            f"difference at lemma line {mismatch + 1}; the lemma lines are "
            "not where the theory "
            "puts them"
        )
    spans = [
        (offset, offset + len(line) + 1)
        for (offset, line), k in zip(lines[first:after], shown)
        if k not in lemma_keys
    ]
    expected = 0 if arm == "lem" else len(theory.tree_keys())
    if len(spans) != expected:
        raise _HornRowError(
            f"{where}: {len(spans)} added lines, the theory has {expected} "
            f"tree slots for arm {arm!r}"
        )
    return spans


def _select(model: str, sel: ReplaySelection) -> _Built:
    """Read which runs or cells of `model` the selection covers.

    Nothing is rebuilt yet.
    """
    if sel.study == "horn":
        return _horn_select(model, sel)
    runs = [
        r
        for r in find_runs(sel.results_root, model)
        if sel.seeds is None or r.seed in sel.seeds
    ]
    return _Built(
        runs=runs, arm_order=list(ARMS), items=_induction_items(sel, runs)
    )


def _rebuild(
    model: str, sel: ReplaySelection, s3_prefix: str, built: _Built
) -> None:
    """Rebuild every mark or cell in `built` into a planned job.

    Mutates `built` in place. Fetches the tokenizer and template only when
    `built.runs` is non-empty, so a model with no stored results never touches
    the hub. Records ``sel.mode`` on every job. Individual mark or cell failures
    (``ValueError`` or ``TemplateError``) are recorded in ``built.errors`` and
    ``built.errors_by_arm`` without stopping other items. With
    ``sel.label_answer_tokens``, answer tokens are class 4 and an item with no
    class-4 token fails planning.

    Raises:
        TemplateUnavailable: When the template or tokenizer cannot be loaded.
        ReasoningFormatError: When the model's delimiters fail validation (stops
            the whole model rather than recording per-item errors).
    """
    # Late: jinja2 comes only with the ``dev`` extra; importing this file must
    # not need it.
    import jinja2.exceptions  # pylint: disable=import-outside-toplevel

    if not built.runs:
        return
    tokenizer = sel.tokenizer(model)
    template = (sel.template_for or load_chat_template)(model)
    fmt = _reasoning_format(model)
    checked = False
    for item in built.items:
        built.marks += 1
        built.unreasoned += not bt.reasoned(item.reasoning)
        try:
            stored, must_label, extra = item.prepare()
            rebuilt = rebuild_sequence(
                **stored,
                tokenizer=tokenizer,
                template=template,
                fmt=fmt,
                label_answer=sel.label_answer_tokens,
            )
            if (
                must_label
                and 1 not in rebuilt.classes[: len(rebuilt.prompt_ids)]
            ):
                raise ValueError(must_label)
            _check_answer_labelled(rebuilt, sel.label_answer_tokens)
            if not checked:
                check_reasoning_format(model, tokenizer, rebuilt.prompt_text)
                checked = True
            job = attention.mass_job(
                item.job_id,
                rebuilt.prompt_ids,
                rebuilt.completion_ids,
                rebuilt.classes,
                f"{run_prefix(s3_prefix, item.run)}{item.stem}.npz",
                mode=sel.mode,
            )
        except ReasoningFormatError:
            raise
        except (ValueError, jinja2.exceptions.TemplateError) as exc:
            built.errors.append(f"{item.where}: {exc}")
            built.errors_by_arm[item.run.arm] += 1
            continue
        built.planned.append(
            PlannedJob(job, item.run, item.index, rebuilt.notes, **extra)
        )


# --------------------------------------------------------------------- the plan


@dataclass
class ReplayPlan:
    """What replaying one model would do.

    Built offline; nothing here costs money.
    """

    model: str
    #: Induction: stored runs found (one per seed and arm). Deduction:
    #: ``<rung>/<arm>`` folders with a selected cell.
    runs: int
    #: Induction: marks read from those runs. Deduction: cells selected (planned
    #: plus errored).
    marks: int
    #: Marks (induction) or cells (deduction) rebuilt into jobs.
    jobs: int
    #: Marks or cells with no stored reasoning.
    unreasoned_marks: int
    #: Per-mark, per-cell and per-model rebuild failures; for deduction also a
    #: malformed unterminated last line and a missing or unreadable rows file.
    errors: list[str]
    #: Per arm: ``marks`` (rebuilt), ``total_tokens``, ``max_tokens`` and
    #: ``over_context`` (jobs above the capture context, so excluded from the
    #: capture). Per arm because exclusions that differ by arm would bias a mean
    #: over responses.
    #: Deduction adds, per arm: ``errors`` (plan errors of the arm's cells),
    #: ``exception_rows`` (rows with no generation, never selected),
    #: ``prompt_tokens`` (rebuilt prompt lengths summed over the planned jobs),
    #: ``bedrock_prompt_tokens`` and ``bedrock_completion_tokens`` (the rows'
    #: own counts summed over the planned jobs) and ``est_capture_bytes`` (the
    #: arm's share of ``ReplayPlan.est_capture_bytes``, ``None`` when that is
    #: unknown).
    per_arm: dict[str, dict[str, Any]]
    #: Tokens over all rebuilt jobs, prompt plus completion.
    total_tokens: int
    #: Longest rebuilt sequence.
    max_tokens: int
    #: Jobs longer than the spec's ``max_model_len``; they cannot be captured.
    over_context: int
    instance_types: tuple[str, ...]
    #: Tensor-parallel degree on the first instance type, or ``None`` when none
    #: is listed.
    tp_estimate: Optional[int]
    #: False when the model is listed in ``SERVE_UNVERIFIED``.
    serve_verified: bool
    serve_unverified_reason: Optional[str]
    #: Context length of the capture serve; jobs above it are ``over_context``.
    capture_max_model_len: int
    #: Estimated bytes of captured arrays (capturable jobs only), or ``None``.
    est_capture_bytes: Optional[int]
    #: Formula, config source and caveats; always starts with ``"ESTIMATE:"``.
    est_basis: str
    bedrock_token_counts: str = _BEDROCK_COUNTS_NOTE
    approximations: list[str] = field(
        default_factory=lambda: list(APPROXIMATIONS)
    )
    #: Capture mode the plan sizes (an element of ``MODES``); it sets the
    #: storage estimate.
    mode: str = "mass"
    #: The study planned: ``"induction"`` or ``"horn"``.
    study: str = "induction"
    #: With a ``job_ids`` allow-list: one dict per selected job, in plan order,
    #: ``{"job_id": str, "n_tokens": int, "over_context": bool}``
    #: (``over_context`` against ``capture_max_model_len``). ``None`` without an
    #: allow-list. With one, every count of the plan (``jobs``, ``per_arm``, the
    #: token totals, ``over_context`` and the storage estimate) covers only
    #: these jobs; ``runs``, ``marks`` and ``errors`` stay as built.
    selected: Optional[list[dict[str, Any]]] = None
    #: Whether the added lines are labelled class 1 (deduction: the padded arms'
    #: added lines; induction: the ``extens`` listing). When true, ``per_arm``
    #: also holds ``class1_tokens`` (class-1 tokens summed over the arm's
    #: planned jobs) and ``class1_tokens_mean`` (per job; 0.0 for an arm without
    #: jobs), for every arm of either study.
    label_added_lines: bool = False
    #: Whether the answer tokens are labelled class 4. When true, ``per_arm``
    #: also holds ``class4_tokens`` (summed over the arm's planned jobs) and
    #: ``class4_tokens_mean``.
    label_answer_tokens: bool = False

    def summary(self) -> str:
        """Return a short multi-line summary of the plan.

        Returns:
            Counts, token sizes, capture mode, capture support, instance types,
            and the labelled storage estimate. With ``selected`` set, includes a
            ``  selected jobs (N):`` header and one line per job (id, token
            count, and an over-context note when applicable). With
            ``label_added_lines`` or ``label_answer_tokens``, includes a header
            note and per-arm total and mean token counts for class 1 or class 4.
        """
        horn = self.study == "horn"
        lines = [
            f"{self.model}: "
            + (
                f"deduction (horn), {self.runs} rung/arm folders, "
                f"{self.marks} cells -> {self.jobs} jobs "
                f"({self.unreasoned_marks} cells without stored reasoning)"
                if horn
                else f"{self.runs} runs, {self.marks} marks -> "
                f"{self.jobs} jobs "
                f"({self.unreasoned_marks} marks without stored reasoning)"
            )
            + f", {len(self.errors)} errors",
            f"  capture mode: {self.mode}",
            f"  tokens: total {self.total_tokens}, longest {self.max_tokens}; "
            f"{self.over_context} job(s) over the "
            f"{self.capture_max_model_len}-token capture "
            "context (excluded)",
        ]
        if self.label_added_lines:
            lines.append(
                "  label_added_lines: the added lines of every padded arm are "
                "class 1 "
                "(lem has none); the pad ratio is defined for those arms"
                if horn
                else "  label_added_lines: the extens listing is class 1 "
                "(intens, noise_intens and "
                "related_intens keep their classes); the pad ratio is defined "
                "for extens"
            )
        if self.label_answer_tokens:
            lines.append(
                "  label_answer_tokens: the completion tokens of the stored "
                "response (after the "
                "reasoning) are class 4"
            )
        for arm, stats in self.per_arm.items():
            line = (
                f"  arm {arm}: {stats["marks"]} jobs, "
                f"{stats["total_tokens"]} tokens, "
                f"longest {stats["max_tokens"]}, "
                f"{stats["over_context"]} over the "
                f"{self.capture_max_model_len}-token capture context"
            )
            if horn:
                line += (
                    f"; {stats["errors"]} error(s), "
                    f"{stats["exception_rows"]} exception row(s); "
                    f"prompt tokens {stats["prompt_tokens"]} rebuilt vs "
                    f"{stats["bedrock_prompt_tokens"]} "
                    "counted by the service, completion tokens "
                    f"{stats["bedrock_completion_tokens"]} "
                    "counted by the service"
                )
            for class_id in (1, 4):
                if f"class{class_id}_tokens" in stats:
                    line += (
                        f"; class-{class_id} tokens "
                        f"{stats[f"class{class_id}_tokens"]} total, "
                        f"{stats[f"class{class_id}_tokens_mean"]:.1f} per job"
                    )
            lines.append(line)
        if self.selected is not None:
            lines.append(f"  selected jobs ({len(self.selected)}):")
            for item in self.selected:
                lines.append(
                    f"    {item["job_id"]}: {item["n_tokens"]} tokens"
                    + (
                        f", over the {self.capture_max_model_len}-token "
                        "capture context (excluded)"
                        if item["over_context"]
                        else ""
                    )
                )
        lines.append("  capture: supported")
        if self.serve_verified:
            lines.append("  serving: no known blocker")
        else:
            lines.append(
                f"  serving: UNVERIFIED: {self.serve_unverified_reason}"
            )
        lines.append(
            f"  instance types: {", ".join(self.instance_types) or "none"}; "
            f"tp estimate: {self.tp_estimate}"
        )
        size = (
            "unknown"
            if self.est_capture_bytes is None
            else f"{self.est_capture_bytes / 1e9:.2f} GB"
        )
        lines.append(f"  storage {size}; {self.est_basis}")
        lines.append(f"  bedrock_token_counts: {self.bedrock_token_counts}")
        return "\n".join(lines)


def _estimate_bytes(
    planned: Sequence[PlannedJob],
    max_len: int,
    config: Optional[Mapping[str, Any]],
    tp: Optional[int],
    source: str,
    mode: str,
) -> tuple[Optional[int], str]:
    """Return the estimated capture bytes, or ``None``, and the ``est_basis``.

    ``est_basis`` states the formula of the mode. Jobs over `max_len` tokens are
    left out, and the small geometry arrays are ignored.
    """
    if mode == "summary":
        formula = (
            "ESTIMATE: summary mode, per job, summed over ranks, n_attn_layers "
            "x n_heads x 26 eight-byte values (float64 sums and int64 counts: "
            "sum_entropy, sum_prompt_entropy, n_prompt_entropy, sum_mass x 4, "
            "sum_sink, sum_pad_ratio, n_pad_ratio, sum_m_hp, sum_chain_hi, "
            "sum_chain_lo, sum_prompt_entropy_by_class x 3, "
            "sum_prompt_entropy_answer, n_prompt_entropy_answer, "
            "sum_prompt_entropy_by_class_answer x 3, sum_entropy_answer, "
            "sum_mass_answer x 4) x 8 bytes + tp x n_tokens (uint8 classes per "
            "rank); independent of the number of response rows; uncompressed "
            "npz, without the meta json and S3 overhead"
        )
    else:
        formula = (
            "ESTIMATE: per job, summed over ranks, n_attn_layers x P x n_heads "
            "x (4 mass + 1 entropy + 1 prompt_entropy + 1 sink) x 2 bytes "
            "(float16) + tp x n_tokens (uint8 classes per rank), with P = "
            "n_tokens - query_start; uncompressed npz, without the meta json "
            "and S3 overhead"
        )
    if config is None:
        return None, f"{formula}; not computed: {source}"
    if tp is None:
        return (
            None,
            f"{formula}; not computed: no instance type to derive tp from",
        )
    try:
        layers, heads = attention_shape(config)
    except ValueError as exc:
        return None, f"{formula}; not computed: {exc} (config from {source})"
    jobs = [item.job for item in planned if item.job.n_tokens <= max_len]
    if mode == "summary":
        per_head = len(jobs) * _SUMMARY_VALUES_PER_HEAD * 8
    else:
        queries = sum(
            job.n_tokens - int(job.query_start)  # type: ignore[arg-type]
            for job in jobs
        )
        per_head = queries * (4 + 1 + 1 + 1) * 2
    total = layers * heads * per_head + tp * sum(job.n_tokens for job in jobs)
    return (
        total,
        f"{formula}; layers={layers}, heads={heads}, tp={tp}; config: {source}",
    )


def _job_id_set(job_ids: Optional[Sequence[str]]) -> Optional[frozenset[str]]:
    """Validate the ``job_ids`` allow-list and return it as a frozen set.

    ``None`` means no filter. An empty allow-list is refused instead of meaning
    "nothing" so fill mode can never treat an empty list as "no filter" and
    re-send everything.

    Args:
        job_ids: ``None`` for no filter, or a non-string sequence/set/frozenset
            of job ids.

    Returns:
        ``None`` for no filter, else the ids with duplicates collapsed.

    Raises:
        ValueError: When `job_ids` is a ``str`` or ``bytes``, not a
            sequence/set/frozenset, empty, or contains a non-string.
    """
    if job_ids is None:
        return None
    if isinstance(job_ids, (str, bytes)) or not isinstance(
        job_ids, (Sequence, set, frozenset)
    ):
        raise ValueError(
            "job_ids must be a sequence of job id strings or None, "
            f"got {job_ids!r}"
        )
    ids = list(job_ids)
    if not ids:
        raise ValueError(
            "job_ids is empty: an allow-list that selects nothing is a mistake "
            "(pass None for no filter)"
        )
    bad = [item for item in ids if not isinstance(item, str)]
    if bad:
        raise ValueError(f"job_ids must hold strings only, got {bad[0]!r}")
    return frozenset(ids)


def serve_settings(
    *,
    spec: Mapping[str, Any],
    capture_max_model_len: int,
    fill: bool = False,
    gate_tol: Optional[float] = None,
    execute_model_timeout_s: Optional[int] = None,
    gpu_memory_utilization: Optional[float] = None,
) -> dict[str, Any]:
    """Validate the capture serve settings and return their effective values.

    The returned values are JSON-serializable. ``replay_model`` calls this
    before touching AWS or billing a box, and records the result on the report
    and in every manifest. Settings left as ``None`` resolve to the serve
    defaults.

    Args:
        spec: Model deploy spec; only ``vllm_args`` is read for
            ``--gpu-memory-utilization``.
        capture_max_model_len: Resolved capture context, reported as
            ``max_model_len`` unchanged.
        fill: Fill mode; must be an exact ``bool`` (``1`` is refused).
        gate_tol: Self-consistency tolerance in ``(0, MAX_GATE_TOL]`` (finite
            real, non-bool). ``None`` uses ``PLUGIN_DEFAULT_GATE_TOL``.
        execute_model_timeout_s: Engine step timeout in seconds, an integer
            (non-bool) at least ``lifecycle.MIN_CAPTURE_EXECUTE_TIMEOUT_S``.
            ``None`` uses ``provider.default_capture_execute_timeout_s()``.
        gpu_memory_utilization: Fraction of GPU memory for vLLM in ``(0, 1)``
            (finite real, non-bool). ``None`` uses the spec's
            ``--gpu-memory-utilization`` value, or ``None`` if absent.

    Returns:
        Dict with keys ``execute_model_timeout_s``, ``gate_tol``, ``fill``,
        ``gpu_memory_utilization``, and ``max_model_len``.

    Raises:
        ValueError: When a setting fails validation (the message names the
            parameter).

    Examples:
        >>> spec = {"vllm_args": ["--gpu-memory-utilization", "0.9"]}
        >>> serve_settings(spec=spec, capture_max_model_len=4096)["gate_tol"]
        0.03
        >>> serve_settings(spec=spec, capture_max_model_len=4096)[
        ...     "gpu_memory_utilization"
        ... ]
        0.9
        >>> serve_settings(  # doctest: +NORMALIZE_WHITESPACE
        ...     spec=spec, capture_max_model_len=4096, gate_tol=0.06
        ... )
        Traceback (most recent call last):
            ...
        ValueError: gate_tol must be a finite number with 0 < gate_tol <= 0.05,
        got 0.06
    """
    # Phase 1: the serve's own validation, then the tighter cap of a certified
    # capture.
    provider.check_capture_settings(
        execute_model_timeout_s=execute_model_timeout_s,
        gate_tol=gate_tol,
        fill=fill,
        gpu_memory_utilization=gpu_memory_utilization,
    )
    if gate_tol is not None and gate_tol > MAX_GATE_TOL:
        raise ValueError(
            "gate_tol must be a finite number with "
            f"0 < gate_tol <= {MAX_GATE_TOL}, got {gate_tol!r}"
        )

    # Phase 2: replace each unset setting with the value the serve would use.
    if gpu_memory_utilization is None:
        args = list(spec.get("vllm_args") or ())
        flag = "--gpu-memory-utilization"
        share: Optional[float] = (
            float(args[args.index(flag) + 1]) if flag in args else None
        )
    else:
        share = float(gpu_memory_utilization)
    return {
        "execute_model_timeout_s": (
            provider.default_capture_execute_timeout_s()
            if execute_model_timeout_s is None
            else int(execute_model_timeout_s)
        ),
        "gate_tol": (
            PLUGIN_DEFAULT_GATE_TOL if gate_tol is None else float(gate_tol)
        ),
        "fill": fill,
        "gpu_memory_utilization": share,
        "max_model_len": int(capture_max_model_len),
    }


def _plan_one(
    model: str, sel: ReplaySelection, s3_prefix: str
) -> tuple[ReplayPlan, list[PlannedJob]]:
    """Build one model's plan and its planned jobs without AWS access.

    Raises:
        ValueError: When ``capture_max_model_len`` is invalid for the model's
            spec, ``horn_rows`` names a folder, a line of the rows file is
            malformed (see ``_horn_select``), or ``job_ids`` names ids not
            among the built jobs (the message lists every missing id, sorted).
        KeyError: When a selected deduction row has no ``content`` or
            ``reasoning``.
    """
    horn = sel.study == "horn"
    spec = specs.EC2_DEPLOY_SPECS[model]
    max_len = resolve_capture_max_model_len(
        model, spec, sel.capture_max_model_len
    )
    built = _select(model, sel)
    try:
        _rebuild(model, sel, s3_prefix, built)
    except (TemplateUnavailable, ReasoningFormatError) as exc:
        # One model's missing template must not stop the other models' plans.
        # The marks are not counted, but the runs (induction) or folders and
        # exception rows (deduction) are. The errors found before are kept,
        # after this one: callers quote the first.
        built = _Built(
            built.runs,
            built.arm_order,
            errors=[f"{model}: {exc} (marks not counted)", *built.errors],
            errors_by_arm=built.errors_by_arm,
            exception_rows=built.exception_rows,
        )

    # The allow-list applies AFTER the build, to the jobs that exist: an id that
    # was excluded by another filter, never existed or failed to rebuild is an
    # error, because a recapture of the wrong job is worse than none. Design:
    # filter the built list, not the sources, so the job ids are the ones every
    # other entry point derives and the filters compose.
    all_planned = built.planned
    selected: Optional[list[dict[str, Any]]] = None
    if sel.job_ids is not None:
        unknown = sorted(
            sel.job_ids  # type: ignore[operator]
            - {p.job.job_id for p in all_planned}
        )
        if unknown:
            first_error = (
                f" First plan error: {built.errors[0]}" if built.errors else ""
            )
            raise ValueError(
                f"{model}: job_ids names {len(unknown)} job(s) that are "
                "unknown, excluded by the seeds/arms/reps filters, or failed "
                f"to rebuild: {", ".join(unknown)}.{first_error}"
            )
        all_planned = [p for p in all_planned if p.job.job_id in sel.job_ids]
        selected = [
            {
                "job_id": p.job.job_id,
                "n_tokens": p.job.n_tokens,
                "over_context": p.job.n_tokens > max_len,
            }
            for p in all_planned
        ]

    instance_types = tuple(INSTANCE_TYPES.get(model, ()))
    tp = (
        specs.derive_tp(model, instance_types[0], spec)
        if instance_types
        else None
    )
    config: Optional[Mapping[str, Any]]
    try:
        config, source_text = sel.config(model)
    except (TemplateUnavailable, OSError, ValueError) as exc:
        config, source_text = None, f"config unavailable: {exc}"
    estimate = functools.partial(
        _estimate_bytes,
        max_len=max_len,
        config=config,
        tp=tp,
        source=source_text,
        mode=sel.mode,
    )
    est_bytes, est_basis = estimate(all_planned)

    per_arm: dict[str, dict[str, Any]] = {}
    for arm in built.arm_order:
        jobs_of_arm = [p for p in all_planned if p.run.arm == arm]
        sizes = [p.job.n_tokens for p in jobs_of_arm]
        stats = per_arm[arm] = {
            "marks": len(sizes),
            "total_tokens": sum(sizes),
            "max_tokens": max(sizes, default=0),
            "over_context": sum(1 for size in sizes if size > max_len),
        }
        if horn:
            stats.update(
                {
                    "errors": built.errors_by_arm[arm],
                    "exception_rows": built.exception_rows[arm],
                    "prompt_tokens": sum(
                        int(p.job.query_start)  # type: ignore[arg-type]
                        for p in jobs_of_arm
                    ),
                    "bedrock_prompt_tokens": sum(
                        p.bedrock_token_counts["prompt_tokens"]
                        for p in jobs_of_arm
                    ),
                    "bedrock_completion_tokens": sum(
                        p.bedrock_token_counts["completion_tokens"]
                        for p in jobs_of_arm
                    ),
                    "est_capture_bytes": estimate(jobs_of_arm)[
                        0
                    ],  # the arm values add up to the total exactly
                }
            )
        # Only with the labels (both studies): the per-arm dict of a default
        # plan keeps its keys.
        for labelled, class_id in (
            (sel.label_added_lines, 1),
            (sel.label_answer_tokens, attention.ANSWER_CLASS),
        ):
            if labelled:
                counts = [p.job.classes.count(class_id) for p in jobs_of_arm]
                stats[f"class{class_id}_tokens"] = sum(counts)
                stats[f"class{class_id}_tokens_mean"] = (
                    sum(counts) / len(counts) if counts else 0.0
                )

    sizes_all = [p.job.n_tokens for p in all_planned]
    plan = ReplayPlan(
        model=model,
        runs=len(built.runs),
        marks=built.marks,
        jobs=len(all_planned),
        unreasoned_marks=built.unreasoned,
        errors=built.errors,
        per_arm=per_arm,
        total_tokens=sum(sizes_all),
        max_tokens=max(sizes_all, default=0),
        over_context=sum(1 for size in sizes_all if size > max_len),
        instance_types=instance_types,
        tp_estimate=tp,
        serve_verified=model not in SERVE_UNVERIFIED,
        serve_unverified_reason=SERVE_UNVERIFIED.get(model),
        capture_max_model_len=max_len,
        est_capture_bytes=est_bytes,
        est_basis=est_basis,
        mode=sel.mode,
        study=sel.study,
        bedrock_token_counts=(
            _HORN_BEDROCK_COUNTS_NOTE if horn else _BEDROCK_COUNTS_NOTE
        ),
        selected=selected,
        label_added_lines=sel.label_added_lines,
        label_answer_tokens=sel.label_answer_tokens,
    )
    return plan, all_planned


def plan_replay(
    results_root: Path = DEFAULT_RESULTS_ROOT,
    models: Optional[Sequence[str]] = None,
    *,
    s3_uri: str = DEFAULT_S3_URI,
    **select: Any,
) -> dict[str, ReplayPlan]:
    """Plan the replay of each model without AWS access.

    A plan holds sizes, errors, and storage estimate.

    Args:
        results_root: Induction root holding ``induction/<model>/...``;
            ignored for ``study="horn"``.
        models: Roster keys; defaults to ``bedrock_trio.TRIO``.
        s3_uri: Destination URI; only its key prefix is used to name jobs.
        **select: Additional ``ReplaySelection`` fields applied to every model.
            ``job_ids`` and ``horn_rows`` are accepted for one model only.

    Returns:
        Mapping from model key to its plan. Missing result or rows files yield
        zero marks. A ``TemplateUnavailable`` or ``ReasoningFormatError`` for
        one model is recorded in that plan's ``errors`` (``jobs == 0``) so
        other models still plan. For deduction, ``runs`` counts
        ``<rung>/<arm>`` folders.

    Raises:
        ValueError: When `s3_uri` is malformed, a selection field is invalid,
            ``capture_max_model_len`` is invalid for a model's spec, a model's
            spec pins no tokenizer revision (no model is planned then),
            ``horn_rows`` names a folder, a line of a rows file other than an
            unterminated last one is malformed, ``job_ids`` or ``horn_rows`` is
            used with multiple models, or ``job_ids`` names unbuilt jobs.
        TypeError: When a keyword is not a ``ReplaySelection`` field, or
            ``horn_rows`` is not a path.
        KeyError: When a model has no deploy spec, or a selected deduction row
            has no ``content`` or ``reasoning``.
    """
    _, prefix = parse_s3_uri(s3_uri)
    sel = ReplaySelection(results_root=results_root, **select)
    model_list = list(models) if models is not None else list(bt.TRIO)
    if sel.job_ids is not None and len(model_list) > 1:
        raise ValueError(
            "job_ids selects the jobs of one model, but "
            f"{len(model_list)} models were given: "
            "plan each model with its own list"
        )
    if sel.horn_rows is not None and model_list:
        # Looked at here, so that a bad path fails the call whole.
        sel.rows_file(model_list[0])
        if len(model_list) > 1:
            raise ValueError(
                "horn_rows names the rows file of one model, but "
                f"{len(model_list)} models were given: "
                "plan each model with its own file"
            )
    return {model: _plan_one(model, sel, prefix)[0] for model in model_list}


# ----------------------------------------------------------- audit and manifest


def _check_workers(workers: Any, name: str) -> None:
    """Raise ``ValueError`` unless `workers` is an integer of at least 1.

    ``True`` is refused.
    """
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {workers!r}")


#: One check of an array audit: its failure reason, or the mask of the offending
#: cells and the reason for one of them.
_Check = Union[str, tuple[np.ndarray, Callable[[tuple[int, ...]], str]]]


def _first_failure(checks: Iterator[_Check]) -> Optional[str]:
    """Return the first failed check's reason, or ``None``.

    The reason is for the check's first cell in C order. The audits yield their
    checks in a fixed order and are not resumed after a failure, so a check may
    rely on every earlier one having passed.
    """
    for check in checks:
        if isinstance(check, str):
            return check
        mask, reason = check
        if mask.any():
            return reason(tuple(np.argwhere(mask)[0].tolist()))
    return None


def _row_text(cell: Sequence[int]) -> str:
    """Return ``(layer l, row i, head h)`` for an index into a per-row array."""
    return f"(layer {cell[0]}, row {cell[1]}, head {cell[2]})"


def _prompt_entropy_checks(
    arrays: Any,
    job: attention.Job,
    entropy: np.ndarray,
    mass: np.ndarray,
    n_layers: int,
) -> Iterator[_Check]:
    """Yield the content checks of a version-2 rank's ``prompt_entropy`` array.

    Runs only after every version-1 check passed, so `entropy` and `mass` have
    the shapes ``_mass_checks`` verified. ``sliding_window`` holds one entry per
    layer, 0 on a global one.
    """
    if "prompt_entropy" not in arrays:
        yield "capture_version 2 npz has no prompt_entropy"
    pe16 = np.asarray(arrays["prompt_entropy"])
    if pe16.shape != entropy.shape:
        yield (
            f"prompt_entropy shape {pe16.shape} differs from entropy "
            f"{entropy.shape}"
        )
    if "sliding_window" not in arrays:
        yield (
            "capture_version 2 npz has no sliding_window (needed to place the "
            "NaNs of prompt_entropy)"
        )
    window = np.asarray(arrays["sliding_window"])
    if window.shape != (n_layers,):
        yield f"sliding_window shape {window.shape} is not ({n_layers},)"

    # Compare in float64 on the stored float16 values, as the other entropy
    # checks do.
    pe = pe16.astype(np.float64)
    query_start = int(job.query_start)  # type: ignore[arg-type]

    def value(cell: tuple[int, ...]) -> str:
        return f"prompt_entropy {float(pe[cell]):.4g} at {_row_text(cell)}"

    # Phase 1: range of the values. NaN is legitimate here, so it is judged in
    # phase 2. Comparisons with NaN are False, so a NaN never trips these masks.
    yield np.isinf(
        pe
    ), lambda cell: f"prompt_entropy holds inf at {_row_text(cell)}"
    yield pe < _ROUNDING_FLOOR, lambda cell: (
        f"{value(cell)} is below {_ROUNDING_FLOOR}"
    )
    # The renormalised distribution lives on the prompt keys a row can attend,
    # with the sink excluded: at most query_start, and on a windowed layer
    # (window w, row i) at most min(query_start, w - 1 - i). ln of that count
    # bounds it; the slack is the float16 spacing, as for the whole-row entropy.
    # With query_start == 0 there is no prompt key and no ceiling: every finite
    # value is then rejected by phase 2. Rows past a window hold no prompt key
    # at all; their count is floored at 1 here (ceiling 0 plus slack) so that
    # phase 2, not this check, reports a finite value there.
    rows = np.arange(mass.shape[1], dtype=np.int64)[None, :]
    win = window.astype(np.int64)[:, None]
    count = np.where(
        win > 0, np.minimum(query_start, win - 1 - rows), query_start
    )  # [L, P]
    if query_start > 0:
        ceiling = np.log(np.maximum(count, 1)) + _ENTROPY_CEIL_TOL
        yield pe > ceiling[:, :, None], lambda cell: (
            f"{value(cell)} is above the ceiling ln(attendable prompt keys) + "
            f"{_ENTROPY_CEIL_TOL} = {float(ceiling[cell[:2]]):.4g} (window "
            f"{int(window[cell[0]])}, query_start {query_start})"
        )

    # Phase 2: NaN placement. A row can see a prompt key unless the layer is
    # windowed and the row has moved past the window (row i is at absolute
    # position query_start + i, and a window w admits keys j >= pos - (w - 1),
    # i.e. a prompt key iff i < w - 1), or there is no prompt at all.
    no_prompt = (((win > 0) & (rows >= win - 1)) | (query_start == 0))[
        :, :, None
    ]
    # Masked keys get -inf logits, so softmax gives them EXACTLY 0 and the
    # one-hot class reduction sums exact zeros: where no prompt key is
    # attendable the stored prompt mass is exactly 0, and that is what makes a
    # NaN there trustworthy. The converse is NOT required: a finite value with
    # stored prompt mass 0 is accepted, because a peaked row's tiny prompt mass
    # underflows float16 (below about 6e-8) while the entropy renormalised on
    # the prompt keys is still defined. This rule encodes the plugin's masks
    # (causal plus sliding window); a layer type that masks prompt keys some
    # other way needs its geometry stored in the npz, or its NaNs are rejected
    # here.
    yield np.isfinite(pe) & no_prompt, lambda cell: (
        f"{value(cell)} is finite, but no prompt key is attendable there "
        f"(window {int(window[cell[0]])}, query_start {query_start})"
    )
    prompt_mass = mass[..., :3].astype(np.float64).sum(-1)  # [L, P, H]
    yield np.isnan(pe) & ~(no_prompt & (prompt_mass == 0.0)), lambda cell: (
        f"prompt_entropy is NaN at {_row_text(cell)} with prompt mass "
        f"{float(prompt_mass[cell]):.3g}; NaN is valid only where no prompt "
        "key is attendable and the stored prompt mass is 0"
    )

    # Phase 3: cross-check against the other stored arrays (grouping rule of
    # entropy). Group the row's keys into prompt (mass m), response so far (mass
    # r) and sink (mass s). With G = -(m ln m + r ln r + s ln s) the entropy of
    # the three-group split,
    #     H = G + m * Hp + r * Hr,
    #         0 <= Hr <= ln(attendable response keys) <= ln(i + 1),
    # where Hr is the (unstored) entropy of the renormalised response part and
    # the sink group is a single key. Solving for m * Hp gives H - G - r
    # ln(i + 1) <= m * Hp <= H - G, checked with the slack _PE_CHAIN_ABS_TOL +
    # _PE_CHAIN_REL_TOL * (1 + H) on every cell where Hp is finite. Design: an
    # interval (not an equality) because Hr is not stored; it still refuses
    # halved, shuffled and constant arrays. It cannot catch a wrong Hp on rows
    # where the interval is wide: late rows with a large response mass r, where
    # r * ln(i + 1) is large. The whole-row entropy copied in as Hp is caught
    # only when r is large: with a small r, H is close to Hp and the copy stays
    # inside the tolerance.
    r64 = mass[..., 3].astype(np.float64)
    s64 = arrays["sink"].astype(np.float64)
    h64 = entropy.astype(np.float64)

    def plogp(p: np.ndarray) -> np.ndarray:
        # A zero probability contributes exactly 0 (the limit of p ln p); the
        # inner where() only keeps the log away from 0, the outer one picks the
        # 0 branch.
        return np.where(p > 0.0, p * np.log(np.where(p > 0.0, p, 1.0)), 0.0)

    group = -(plogp(prompt_mass) + plogp(r64) + plogp(s64))
    # Row i holds at most i + 1 response keys, itself included.
    ln_resp = np.log(rows + 1.0)[:, :, None]
    tol = _PE_CHAIN_ABS_TOL + _PE_CHAIN_REL_TOL * (1.0 + h64)
    # NaN where pe is NaN, so those cells never trip a mask below.
    m_hp = prompt_mass * pe
    upper = h64 - group + tol
    lower = h64 - group - r64 * ln_resp - tol
    for side, bad, bound in (
        ("above", m_hp > upper, upper),
        ("below", m_hp < lower, lower),
    ):
        yield bad, lambda cell, side=side, bound=bound: (
            "prompt_entropy fails the chain-rule cross-check at "
            f"{_row_text(cell)}: "
            f"m * prompt_entropy = {float(m_hp[cell]):.4g} is {side} the bound "
            f"{float(bound[cell]):.4g} derived from entropy "
            f"{float(h64[cell]):.4g}, "
            f"mass {float(prompt_mass[cell]):.4g} (prompt) / "
            f"{float(r64[cell]):.4g} "
            f"(response) / {float(s64[cell]):.4g} (sink)"
        )


def _mass_checks(
    arrays: Any,
    job: attention.Job,
    n_layers: int,
    heads_local: int,
    capture_version: int,
) -> Iterator[_Check]:
    """Yield the content checks of one mass rank's arrays.

    Args:
        n_layers: Attention layer count from the model config.
        heads_local: Heads per tensor-parallel rank from the model config.
        capture_version: Rank's meta version. After all version-1 checks pass,
            versions >= 2 also run ``_prompt_entropy_checks``, and a version-1
            rank must hold no ``prompt_entropy``.
    """
    if not np.array_equal(
        np.asarray(arrays["classes"]), np.asarray(job.classes)
    ):
        yield "classes differ from the job's"
    mass = arrays["mass"]
    expected_p = job.n_tokens - int(job.query_start)  # type: ignore[arg-type]
    if (
        mass.ndim != 4
        or mass.shape[1] != expected_p
        or mass.shape[3] != attention.N_TOKEN_CLASSES
    ):
        yield (
            f"mass shape {mass.shape} is not (L, {expected_p}, H_local, "
            f"{attention.N_TOKEN_CLASSES})"
        )
    if mass.shape[0] != n_layers or mass.shape[2] != heads_local:
        yield (
            f"mass shape {mass.shape} has {mass.shape[0]} layers and "
            f"{mass.shape[2]} local heads, "
            f"the config gives {n_layers} layers and {heads_local} local heads"
        )
    entropy, sink = arrays["entropy"], arrays["sink"]
    if entropy.shape != mass.shape[:3] or sink.shape != mass.shape[:3]:
        yield (
            f"entropy {entropy.shape} / sink {sink.shape} differ from mass[:3] "
            f"{mass.shape[:3]}"
        )
    if "layers" in arrays and len(arrays["layers"]) != mass.shape[0]:
        yield (
            f"{len(arrays["layers"])} layer ids for {mass.shape[0]} mass layers"
        )
    mass32, entropy32, sink32 = (
        np.asarray(a, dtype=np.float32) for a in (mass, entropy, sink)
    )
    if not all(np.isfinite(a).all() for a in (mass32, entropy32, sink32)):
        yield "non-finite values in mass, entropy or sink"
    # Probabilities are non-negative: the row-sum check alone passes [1.5, -0.5,
    # 0, 0]. Cast to float64 so the comparison sees the stored float16 values
    # unrounded further.
    for name, values in (("mass", mass), ("sink", sink)):
        low = float(np.asarray(values, dtype=np.float64).min(initial=0.0))
        if low < _ROUNDING_FLOOR:
            yield f"{name} minimum {low:.4g} is below {_ROUNDING_FLOOR}"
    worst = float(np.abs(mass32.sum(-1) + sink32 - 1.0).max(initial=0.0))
    if worst > _ROW_SUM_TOL:
        yield (
            f"mass.sum(-1) + sink deviates from 1 by {worst:.4g} "
            f"(> {_ROW_SUM_TOL})"
        )
    if float(entropy32.min(initial=0.0)) < _ROUNDING_FLOOR:
        yield (
            f"entropy minimum {float(entropy32.min()):.4g} is below "
            f"{_ROUNDING_FLOOR}"
        )

    # Entropy ceiling: completion row i sits at absolute position query_start +
    # i and attends at most that many keys plus itself, plus one sink column on
    # the layers that have one; the box computes entropy over exactly those
    # columns, so it cannot exceed ln(count). Sliding windows only shrink the
    # support, so ignoring them keeps the bound valid. Without a has_sink array
    # the looser bound (a sink on every layer) is used.
    if "has_sink" in arrays:
        has_sink = np.asarray(arrays["has_sink"], dtype=bool)
        if has_sink.shape != (n_layers,):
            yield f"has_sink shape {has_sink.shape} is not ({n_layers},)"
        sink_cols = has_sink.astype(np.int64)
    else:
        sink_cols = np.ones(n_layers, dtype=np.int64)
    attended = (
        np.arange(int(job.query_start), job.n_tokens) + 1 + sink_cols[:, None]
    )
    ceiling = np.log(attended) + _ENTROPY_CEIL_TOL  # [L, P]
    excess = entropy32.astype(np.float64) - ceiling[:, :, None]
    if excess.max(initial=0.0) > 0.0:
        cell = np.unravel_index(excess.argmax(), excess.shape)
        yield (
            f"entropy {float(entropy32[cell]):.4g} at {_row_text(cell)} "
            f"exceeds the ceiling ln(attended keys) + {_ENTROPY_CEIL_TOL} = "
            f"{float(ceiling[cell[:2]]):.4g}"
        )
    if capture_version >= 2:
        yield from _prompt_entropy_checks(arrays, job, entropy, mass, n_layers)
    elif "prompt_entropy" in arrays:
        yield (
            "npz holds prompt_entropy but the meta names capture_version 1 "
            "(or none): the meta is damaged"
        )


def _cell_text(cell: Sequence[int]) -> str:
    """Return ``(layer l, head h[, class c])`` for a summary array index."""
    text = f"(layer {cell[0]}, head {cell[1]}"
    return text + (f", class {cell[2]})" if len(cell) > 2 else ")")


def _value_text(
    values: Mapping[str, np.ndarray], name: str, cell: tuple[int, ...]
) -> str:
    """Return ``<name> <value> at <cell>`` for one entry of a summary array."""
    return f"{name} {float(values[name][cell]):.4g} at {_cell_text(cell)}"


def _floor_checks(
    values: Mapping[str, np.ndarray], floors: Sequence[tuple[str, Any]]
) -> Iterator[_Check]:
    """Yield the check that each named array is at least its floor.

    A floor is a scalar or one per cell.
    """
    for name, low in floors:
        bound = np.broadcast_to(low, values[name].shape)
        yield values[name] < bound, lambda cell, name=name, bound=bound: (
            f"{_value_text(values, name, cell)} is below "
            f"{float(bound[cell]):.4g}"
        )


def _zero_checks(
    values: Mapping[str, np.ndarray],
    names: Sequence[str],
    undefined: np.ndarray,
    why: str,
) -> Iterator[_Check]:
    """Yield the check that each named array is exactly 0 where `undefined`.

    `undefined` is an ``[L, H]`` mask.
    """
    for name in names:
        mask = undefined if values[name].ndim == 2 else undefined[..., None]
        yield mask & (values[name] != 0.0), lambda cell, name=name: (
            f"{_value_text(values, name, cell)} is not 0 although {why}"
        )


def _summary_checks(
    arrays: Any,
    job: attention.Job,
    n_layers: int,
    heads_local: int,
    capture_version: int,
) -> Iterator[_Check]:
    """Yield the content checks of one rank's summary npz.

    The checks are against the job and config. Applies the mass audit's rules to
    the sums and counts over the ``P = n_tokens - query_start`` response rows;
    each phase states its rule. Checks run in a fixed order; each failure names
    the offending array and, where applicable, the first offending cell in C
    order. Pure; memory is a few float64 copies of ``[L, H_local]`` arrays (no
    row axis).

    Args:
        arrays: Loaded npz (``np.load`` result or mapping of arrays).
        job: Captured job; its ``classes`` and ``query_start`` are the
            reference.
        n_layers: Attention layer count of the config.
        heads_local: Heads per tensor-parallel rank (``n_heads // tp``).
        capture_version: Rank's meta version (3 or 4). Versions >= 4 also
            require ``attention.SUMMARY_V4_ARRAYS`` and ``rows_answer``, run
            ``_by_class_identity``, check non-negativity of the by-class
            prompt-entropy arrays, and run ``_answer_checks``. Version 3 ignores
            extra arrays.
    """
    query_start = int(job.query_start)  # type: ignore[arg-type]
    p = job.n_tokens - query_start

    # Phase 1: identity and presence. Classes first: a rank that captured
    # another sequence fails here, before any number is compared with this job's
    # geometry.
    if "classes" not in arrays:
        yield "summary npz has no classes"
    classes = np.asarray(arrays["classes"])
    if not np.array_equal(classes, np.asarray(job.classes)):
        yield "classes differ from the job's"
    by_class = attention.SUMMARY_BY_CLASS_ARRAY
    v4 = capture_version >= 4
    v4_names = (*attention.SUMMARY_V4_ARRAYS, "rows_answer") if v4 else ()
    required = (
        *attention.SUMMARY_ARRAYS,
        "sliding_window",
        "has_sink",
    ) + v4_names
    for name in required:
        if name not in arrays:
            yield f"summary npz has no {name}" + (
                f" (capture_version {capture_version})"
                if name in v4_names
                else ""
            )
    stored = {name: np.asarray(arrays[name]) for name in required}
    rows = stored["rows"]
    if rows.shape != () or int(rows) != p:
        yield (
            f"rows {rows.tolist()!r} != P = {p} (n_tokens {job.n_tokens} - "
            f"query_start {query_start})"
        )

    # Phase 2: shapes, then finiteness. Later phases index these arrays
    # together, so a wrong shape or a NaN must stop the audit here with its own
    # name.
    tails = dict(attention.SUMMARY_V3_ARRAYS)
    # sum_mass is checked after the other version-3 arrays: the first failure is
    # the reported one.
    tails["sum_mass"] = tails.pop("sum_mass")
    if v4:
        tails.update(attention.SUMMARY_V4_ARRAYS)
    expected_shapes = {
        name: (n_layers, heads_local) + tail for name, tail in tails.items()
    }
    if v4:
        expected_shapes["rows_answer"] = ()
    expected_shapes["sliding_window"] = (n_layers,)
    expected_shapes["has_sink"] = (n_layers,)
    for name, shape in expected_shapes.items():
        if stored[name].shape != shape:
            yield f"{name} shape {stored[name].shape} is not {shape}"
    if "layers" in arrays:
        layers_ids = np.asarray(arrays["layers"])
        if layers_ids.ndim != 1 or len(layers_ids) != n_layers:
            yield f"layers has shape {layers_ids.shape}, expected ({n_layers},)"
    values = {name: stored[name].astype(np.float64) for name in tails}
    for name in tails:
        yield ~np.isfinite(values[name]), lambda cell, name=name: (
            f"{name} holds a non-finite value at {_cell_text(cell)}"
        )

    window = stored["sliding_window"].astype(np.int64)
    has_sink = stored["has_sink"].astype(bool)
    n_pe = stored["n_prompt_entropy"]
    n_pad = stored["n_pad_ratio"]

    # Phase 3: exact counts. They are integers fixed by the geometry, so
    # equality is the right test and no tolerance enters. Row i is at absolute
    # position query_start + i; a window w admits keys j >= pos - (w - 1), so a
    # row sees a prompt key (j < query_start) iff i < w - 1.
    # Without a prompt no row sees a prompt key.
    defined = p if query_start else 0
    expected_pe = np.where(window > 0, np.minimum(defined, window - 1), defined)
    yield n_pe != expected_pe[:, None], lambda cell: (
        f"n_prompt_entropy {n_pe[cell].item()} at {_cell_text(cell)} != "
        f"{int(expected_pe[cell[0]])} given by the geometry "
        f"(window {int(window[cell[0]])}, "
        f"query_start {query_start}, P {p})"
    )
    # The pad ratio is defined on a row once its causal prefix holds a class-1
    # token, which holds for every row from the first pad token on (the prefix
    # only grows).
    pads = np.flatnonzero(classes == 1)
    expected_pad = (
        p - min(max(int(pads[0]) - query_start, 0), p) if pads.size else 0
    )
    yield n_pad != expected_pad, lambda cell: (
        f"n_pad_ratio {n_pad[cell].item()} at {_cell_text(cell)} != "
        f"{expected_pad}, the number "
        "of rows whose causal prefix holds a pad token"
    )

    # Phase 4: floors. A sum of per-row quantities each at least the per-row
    # floor is at least the floor times the row count; the per-row floors are
    # the mass audit's.
    n_pe_f = n_pe.astype(np.float64)
    yield from _floor_checks(
        values,
        (
            ("sum_mass", _ROUNDING_FLOOR * p),
            ("sum_sink", _ROUNDING_FLOOR * p),
            ("sum_entropy", _ROUNDING_FLOOR * p),
            ("sum_prompt_entropy", _ROUNDING_FLOOR * n_pe_f),
        ),
    )
    if v4:
        # No floor below 0: every per-row class contribution is -sum p ln p over
        # keys with 0 < p <= 1, a sum of terms that are each >= 0 in float32
        # too, and float64 sums of non-negative values stay non-negative. A
        # negative value is not rounding.
        for name in (by_class, "sum_prompt_entropy_by_class_answer"):
            yield values[name] < 0.0, lambda cell, name=name: (
                f"{_value_text(values, name, cell)} is negative"
            )

    # Phase 5: sums that must be exactly 0 where no row has a prompt entropy.
    zero_names = (
        "sum_prompt_entropy",
        "sum_m_hp",
        "sum_chain_hi",
        "sum_chain_lo",
    ) + ((by_class,) if v4 else ())
    yield from _zero_checks(
        values, zero_names, n_pe == 0, "n_prompt_entropy is 0 there"
    )
    if v4:
        # Phase 5b: the class split adds up to the prompt entropy. Per row Hp_0
        # + Hp_1 + Hp_2 = Hp exactly; the stored sums differ only by float32
        # summation order (and TF32, if enabled), so the tolerance is relative
        # to sum_prompt_entropy plus a tiny absolute part per defined row (see
        # _BY_CLASS_IDENTITY_RTOL).
        yield _by_class_identity(
            values, by_class, "sum_prompt_entropy", n_pe_f, show_tolerance=True
        )
        yield from _answer_checks(
            values, stored, classes[query_start : query_start + p], expected_pe
        )

    # Phase 6: the masses of a row sum to 1 with the sink, so the sums add up to
    # P.
    # Tolerance: the mass audit allows _ROW_SUM_TOL per row, and the sum over P
    # rows of a per-row deviation of at most _ROW_SUM_TOL is at most
    # _ROW_SUM_TOL * P. The summed rows are float32 (accumulation error near
    # 1e-6 per row), but the per-class reduction on the GPU is a matmul that may
    # run in TF32 (relative error about 2**-11, like float16 storage), so the
    # same per-row allowance as the mass audit is kept.
    deviation = np.abs(values["sum_mass"].sum(-1) + values["sum_sink"] - p)
    yield deviation > _ROW_SUM_TOL * p, lambda cell: (
        "sum_mass.sum(-1) + sum_sink = "
        + format(
            float(values["sum_mass"][cell].sum() + values["sum_sink"][cell]),
            ".6g",
        )
        + f" at {_cell_text(cell)} deviates from "
        f"P = {p} by {float(deviation[cell]):.4g} "
        f"(> {_ROW_SUM_TOL} x P = {_ROW_SUM_TOL * p:.4g})"
    )

    # Phase 7: mean-entropy ceilings. The per-row ceiling of the mass audit,
    # ln(attended keys) + slack, is averaged over the rows exactly, so a mean
    # over rows can never exceed the mean of the row ceilings. The slack is the
    # float16-era slack, far above the float32 accumulation error of the sums
    # (about log2(T) * 2**-24 * H, roughly 1e-5 nats).
    # Whole-row entropy: row i attends at most query_start + i + 1 keys plus the
    # sink column.
    # Design: only two distinct row-ceiling vectors exist (sink column or not),
    # so the mean is taken twice, not once per layer, which keeps memory at O(P)
    # for responses of 100k+ rows.
    attended = query_start + np.arange(p, dtype=np.float64) + 1.0
    mean_ln = np.array([np.log(attended).mean(), np.log(attended + 1.0).mean()])
    ceiling = mean_ln[has_sink.astype(np.int64)] + _ENTROPY_CEIL_TOL  # [L]
    mean_entropy = values["sum_entropy"] / p
    yield mean_entropy > ceiling[:, None], lambda cell: (
        f"sum_entropy {float(values["sum_entropy"][cell]):.6g} at "
        f"{_cell_text(cell)} gives a mean "
        f"entropy {float(mean_entropy[cell]):.4g} per row above the mean "
        f"ceiling ln(attended keys) + {_ENTROPY_CEIL_TOL} = "
        f"{float(ceiling[cell[0]]):.4g}"
    )
    # Prompt entropy: over the n defined rows the distribution lives on count_i
    # prompt keys, query_start on a global layer and min(query_start, w - 1 - i)
    # on a window w layer (defined rows are i < w - 1, and there w - 1 - i >=
    # 1).
    for layer in range(n_layers):
        n = int(expected_pe[layer])
        if n == 0:
            continue
        if window[layer] > 0:
            counts = np.minimum(
                query_start, window[layer] - 1 - np.arange(n, dtype=np.int64)
            )
            log_sum = float(np.log(counts.astype(np.float64)).sum())
        else:
            log_sum = n * float(np.log(query_start))
        layer_ceiling = log_sum / n + _ENTROPY_CEIL_TOL
        mean_prompt = values["sum_prompt_entropy"][layer] / n
        yield (
            mean_prompt > layer_ceiling,
            lambda head, layer=layer, n=n, mean_prompt=(
                mean_prompt
            ), layer_ceiling=layer_ceiling: (
                "sum_prompt_entropy "
                f"{float(values["sum_prompt_entropy"][layer][head]):.6g} at "
                f"{_cell_text((layer, *head))} gives a mean "
                f"{float(mean_prompt[head]):.4g} over its {n} "
                "defined rows above the mean ceiling "
                "ln(attendable prompt keys) + "
                f"{_ENTROPY_CEIL_TOL} = {layer_ceiling:.4g} "
                f"(window {int(window[layer])}, "
                f"query_start {query_start})"
            ),
        )

    # Phase 8: chain rule. The mass audit requires, per row where the prompt
    # entropy Hp is finite, H - G - r ln(i + 1) - tol_i <= m * Hp <= H - G +
    # tol_i with tol_i = abs + rel * (1 + H_i). Summed over the n defined rows
    # the three middle terms are sum_chain_lo, sum_m_hp and sum_chain_hi, and
    # the tolerances add to n * (abs + rel) + rel * (sum of H over the defined
    # rows). The entropies are non-negative, so that sum is at most sum_entropy
    # (over all rows), which gives the bound used here. The same TF32 argument
    # as in phase 6 applies: the per-class reduction behind m, r and s may run
    # in TF32, so the per-row tolerance of the mass audit is kept, not tightened
    # to float32 accumulation error. sum_entropy is clamped at 0 so a
    # legitimately tiny negative float rounding cannot shrink the tolerance
    # below 0 (it would then fail the comparison on a cell where all three sums
    # are 0).
    tolerance = n_pe_f * (
        _PE_CHAIN_ABS_TOL + _PE_CHAIN_REL_TOL
    ) + _PE_CHAIN_REL_TOL * np.maximum(values["sum_entropy"], 0.0)
    m_hp = values["sum_m_hp"]
    upper = values["sum_chain_hi"] + tolerance
    lower = values["sum_chain_lo"] - tolerance
    for side, bad, array, bound in (
        ("above", m_hp > upper, "sum_chain_hi", upper),
        ("below", m_hp < lower, "sum_chain_lo", lower),
    ):
        yield bad, lambda cell, side=side, array=array, bound=bound: (
            f"sum_m_hp fails the chain-rule cross-check at {_cell_text(cell)}: "
            f"sum_m_hp = {float(m_hp[cell]):.6g} is {side} the bound "
            f"{float(bound[cell]):.6g} "
            f"derived from {array} {float(values[array][cell]):.6g} with "
            f"tolerance {float(tolerance[cell]):.4g} "
            f"(n_prompt_entropy {int(n_pe[cell])})"
        )


def _by_class_identity(
    values: Mapping[str, np.ndarray],
    split_name: str,
    total_name: str,
    n_defined: np.ndarray,
    *,
    show_tolerance: bool = False,
) -> _Check:
    """Return the check that a split array adds up to its total array.

    The check is that ``values[split_name].sum(-1)`` agrees with
    ``values[total_name]``. The allowed difference is
    ``_BY_CLASS_IDENTITY_RTOL`` relative to the total plus
    ``_BY_CLASS_IDENTITY_ATOL_PER_ROW`` per defined row.

    Args:
        values: Summed arrays of one capture, keyed by name.
        split_name: Array whose last axis splits the total by key class.
        total_name: Array the split must add up to.
        n_defined: Defined rows per cell, scaling the absolute tolerance.
        show_tolerance: Whether the failure reason spells out both tolerance
            terms.
    """
    split_total = values[split_name].sum(-1)
    total = values[total_name]
    allowed = (
        _BY_CLASS_IDENTITY_RTOL * np.abs(total)
        + _BY_CLASS_IDENTITY_ATOL_PER_ROW * n_defined
    )
    detail = (
        f": {_BY_CLASS_IDENTITY_RTOL} relative + "
        f"{_BY_CLASS_IDENTITY_ATOL_PER_ROW} per defined row"
        if show_tolerance
        else ""
    )
    return np.abs(split_total - total) > allowed, lambda cell: (
        f"{split_name} sums to {float(split_total[cell]):.8g} at "
        f"{_cell_text(cell)}, but "
        f"{total_name} is {float(total[cell]):.8g} (allowed difference "
        f"{float(allowed[cell]):.3g}{detail})"
    )


def _answer_checks(
    values: Mapping[str, np.ndarray],
    stored: Mapping[str, np.ndarray],
    row_classes: np.ndarray,
    expected_pe: np.ndarray,
) -> Iterator[_Check]:
    """Yield checks of version-4 sums over answer rows.

    The checks run after phase 5b of ``_summary_checks``. Answer rows are
    response rows whose own token is class 4. Checks run in order:
    ``rows_answer`` equals their count in `row_classes`;
    ``n_prompt_entropy_answer`` is exact (answer rows among the first
    ``expected_pe[l]`` rows, those with an attendable prompt key, so also ``<=
    n_prompt_entropy``); floors (``sum_prompt_entropy_answer >= -1e-3 *
    n_prompt_entropy_answer``, ``sum_entropy_answer`` and ``sum_mass_answer >=
    -1e-3 * rows_answer``); where ``n_prompt_entropy_answer == 0`` the
    prompt-entropy answer sums are 0, and when ``rows_answer == 0`` every answer
    sum is 0; each answer sum is at most its all-rows counterpart plus ``1e-9 *
    max(|counterpart|, 1)`` (each sums a subset of the counterpart's
    non-negative terms in the same order); and
    ``sum_prompt_entropy_by_class_answer.sum(-1)`` matches
    ``sum_prompt_entropy_answer`` within the all-rows identity tolerance.
    """
    answer_idx = np.flatnonzero(row_classes == attention.ANSWER_CLASS)
    rows_answer = int(stored["rows_answer"])
    if rows_answer != answer_idx.size:
        yield (
            f"rows_answer {rows_answer} != {answer_idx.size}, the class-4 "
            "response rows of classes"
        )
    n_ans = stored["n_prompt_entropy_answer"]
    # Defined rows are a prefix of the response rows (rows i < expected_pe[l]).
    expected_ans = np.searchsorted(answer_idx, expected_pe)  # [L]
    yield n_ans != expected_ans[:, None], lambda cell: (
        f"n_prompt_entropy_answer {n_ans[cell].item()} at "
        f"{_cell_text(cell)} != {int(expected_ans[cell[0]])}, "
        "the answer rows with an attendable prompt key"
    )
    n_ans_f = n_ans.astype(np.float64)
    yield from _floor_checks(
        values,
        (
            ("sum_prompt_entropy_answer", _ROUNDING_FLOOR * n_ans_f),
            ("sum_entropy_answer", _ROUNDING_FLOOR * rows_answer),
            ("sum_mass_answer", _ROUNDING_FLOOR * rows_answer),
        ),
    )
    names = ("sum_prompt_entropy_answer", "sum_prompt_entropy_by_class_answer")
    yield from _zero_checks(
        values, names, n_ans == 0, "n_prompt_entropy_answer is 0 there"
    )
    if rows_answer == 0:
        names = ("sum_entropy_answer", "sum_mass_answer")
        yield from _zero_checks(
            values, names, np.ones_like(n_ans, dtype=bool), "rows_answer is 0"
        )
    for name, whole in (
        ("sum_prompt_entropy_answer", "sum_prompt_entropy"),
        (
            "sum_prompt_entropy_by_class_answer",
            attention.SUMMARY_BY_CLASS_ARRAY,
        ),
        ("sum_entropy_answer", "sum_entropy"),
        ("sum_mass_answer", "sum_mass"),
    ):
        over = values[name] > values[whole] + 1e-9 * np.maximum(
            np.abs(values[whole]), 1.0
        )
        yield over, lambda cell, name=name, whole=whole: (
            f"{name} {float(values[name][cell]):.8g} at {_cell_text(cell)} "
            "exceeds its all-rows "
            f"counterpart {whole} {float(values[whole][cell]):.8g}"
        )
    yield _by_class_identity(
        values,
        "sum_prompt_entropy_by_class_answer",
        "sum_prompt_entropy_answer",
        n_ans_f,
    )


def _audit_job(
    client: Any,
    bucket: str,
    job: attention.Job,
    tp: int,
    sampled: bool,
    model: str,
    n_layers: int,
    n_heads: int,
    capture_version: Optional[int],
    mode: Optional[str],
) -> Optional[str]:
    """Audit every rank of one job and return the first failure reason.

    Return ``None`` when there is no failure. Meta checks run in a fixed order
    (see ``audit_captures``); the first failing check of the first failing rank
    is returned immediately, while an array failure is held until every rank's
    arrays are read. Missing ``n_tokens``, ``query_start``, or (unless
    ``npz_put`` is ``"existing"``) ``bytes`` raises ``KeyError``; a missing
    ``capture_version`` defaults to 1; other missing meta keys are checked
    against ``None``.

    With `mode` ``None``, each rank is audited by its own meta mode (``"mass"``
    or ``"summary"``); otherwise every rank must match `mode`. All ranks of a
    job must agree on the mode. A rank with ``gate_tol > MAX_GATE_TOL`` is
    refused (the message names ``rank <r>``, ``gate_tol``, and the cap). A rank
    with ``"npz_put": "existing"`` skips only the npz size comparison.
    """
    if n_heads % tp != 0:
        return (
            f"config has {n_heads} heads, not divisible by tp={tp}; "
            "local heads are undefined"
        )
    heads_local = n_heads // tp
    expected_p = job.n_tokens - int(job.query_start)  # type: ignore[arg-type]
    array_failure: Optional[str] = None
    # Digest of each rank's mass bytes, for the duplicate-rank check below.
    digests: dict[bytes, int] = {}
    duplicate: Optional[str] = None
    job_mode: Optional[str] = None
    for rank in range(tp):
        npz_key, meta_key = attention.rank_keys(job.key, rank)
        meta = json.loads(
            client.get_object(Bucket=bucket, Key=meta_key)["Body"]
            .read()
            .decode()
        )
        for name, want, whose in (
            ("job_id", job.job_id, "job's "),
            ("rank", rank, ""),
            ("tp", tp, ""),
            ("model", model, ""),
        ):
            if meta.get(name) != want:
                return (
                    f"rank {rank}: meta {name} {meta.get(name)!r} != "
                    f"{whose}{want!r}"
                )
        if int(meta["n_tokens"]) != job.n_tokens:
            return (
                f"rank {rank}: meta n_tokens {meta["n_tokens"]} != "
                f"job's {job.n_tokens}"
            )
        rank_mode = meta.get("mode")
        if mode is not None and rank_mode != mode:
            return f"rank {rank}: meta mode {rank_mode!r} is not {mode!r}"
        if rank_mode not in MODES:
            return f"rank {rank}: meta mode {rank_mode!r} is not one of {MODES}"
        # NOTE: a job whose ranks mix modes cannot be read back (the reader
        # refuses it), so it is refused here instead of being certified rank by
        # rank.
        job_mode = job_mode or rank_mode
        if rank_mode != job_mode:
            return (
                f"rank {rank}: meta mode {rank_mode!r} differs from "
                f"rank 0's {job_mode!r}"
            )
        # A meta without the field is a version-1 capture (written before the
        # field existed).
        rank_version = int(meta.get("capture_version", 1))
        # The mode and the version must agree whatever the caller asked for: the
        # version is what tells a summary npz from a mass npz, so a disagreement
        # means the meta cannot be trusted to say which arrays the npz holds.
        accepted = ACCEPTED_VERSIONS[rank_mode]
        if rank_version not in accepted:
            needs = " or ".join(map(str, accepted))
            return (
                f"rank {rank}: meta capture_version "
                f"{meta.get("capture_version")!r} does not "
                f"fit mode {rank_mode!r} (needs {needs})"
            )
        if capture_version is not None and rank_version != capture_version:
            return (
                f"rank {rank}: meta capture_version "
                f"{meta.get("capture_version")!r} != {capture_version}"
            )
        if int(meta["query_start"]) != job.query_start:
            return (
                f"rank {rank}: meta query_start {meta["query_start"]} != "
                f"job's {job.query_start}"
            )
        layers_meta = meta.get("layers")
        if not isinstance(layers_meta, list) or len(layers_meta) != n_layers:
            count = (
                len(layers_meta)
                if isinstance(layers_meta, list)
                else layers_meta
            )
            return (
                f"rank {rank}: meta has {count} layers, the config has "
                f"{n_layers} attention layers"
            )
        if meta.get("num_heads_local") != heads_local:
            return (
                f"rank {rank}: meta num_heads_local "
                f"{meta.get("num_heads_local")!r} != "
                f"{heads_local} (config heads {n_heads} / tp {tp})"
            )
        expected_shape = [
            n_layers,
            expected_p,
            heads_local,
            attention.N_TOKEN_CLASSES,
        ]
        rows_shape = meta.get("rows_shape")
        if not isinstance(rows_shape, list) or rows_shape != expected_shape:
            return (
                f"rank {rank}: meta rows_shape {rows_shape!r} != "
                f"{expected_shape}"
            )
        gate, tol = meta.get("gate_max_rel"), meta.get("gate_tol")
        within_tol = (
            gate is not None and tol is not None and float(gate) <= float(tol)
        )
        # Not written as ``gate > tol``: a NaN gate figure or tolerance must be
        # refused too.
        if not within_tol:
            return (
                f"rank {rank}: self-consistency gate {gate} exceeds "
                f"tolerance {tol}"
            )
        # The gate compares the figure with the tolerance the meta itself
        # declares, so a capture could certify itself by declaring a loose one.
        # The cap closes that. Ranks of one job may declare different tolerances
        # (a fill run mixes the plugin default and the cap), so the ranks are
        # not required to agree.
        if float(tol) > MAX_GATE_TOL:
            return (
                f"rank {rank}: meta gate_tol {tol} exceeds the cap "
                f"{MAX_GATE_TOL} "
                "(no capture may certify itself with a looser tolerance)"
            )
        size = int(
            client.head_object(Bucket=bucket, Key=npz_key)["ContentLength"]
        )
        # Design: a rank whose meta says ``npz_put: "existing"`` was uploaded by
        # a fill run whose npz put was refused because the object already
        # existed (the append-only store keeps the first one). Its meta
        # ``bytes`` is the size of the blob THAT run built, which can differ
        # from the stored npz of the earlier run. Only this size comparison is
        # skipped: the object must still exist (``head_object`` fails on a
        # missing one), and every other meta check and, when sampled, the array
        # content checks still apply.
        if meta.get("npz_put") != "existing" and size != int(meta["bytes"]):
            return f"rank {rank}: npz size {size} != meta bytes {meta["bytes"]}"
        if sampled:
            body = client.get_object(Bucket=bucket, Key=npz_key)["Body"].read()
            loaded = np.load(io.BytesIO(body))
            checks_of, mass_name = (
                (_summary_checks, "sum_mass")
                if rank_mode == "summary"
                else (_mass_checks, "mass")
            )
            failure = _first_failure(
                checks_of(loaded, job, n_layers, heads_local, rank_version)
            )
            if failure:
                # Deferred, not returned: every rank's arrays are examined, so a
                # defect that sits in one rank only is not hidden behind the
                # first rank that fails. The first failure by rank order is the
                # reason.
                array_failure = array_failure or f"rank {rank}: {failure}"
            else:
                # Each rank holds a different slice of the heads, so
                # byte-identical mass means a duplicated or swapped upload.
                # All-zero mass is skipped: it is identical across ranks
                # legitimately, and must not trip the check.
                mass = np.asarray(loaded[mass_name])
                if mass.any():
                    digest = hashlib.sha256(
                        str(mass.shape).encode()
                        + str(mass.dtype).encode()
                        + mass.tobytes()
                    ).digest()
                    first = digests.setdefault(digest, rank)
                    if first != rank and duplicate is None:
                        duplicate = (
                            f"rank {rank} duplicates rank {first}: identical "
                            f"{mass_name} arrays"
                        )
    return array_failure or duplicate


def audit_captures(
    client_factory: Callable[[], Any],
    bucket: str,
    jobs: Sequence[attention.Job],
    tp: int,
    *,
    model: str,
    config: Mapping[str, Any],
    arrays: str = "sample",
    mode: Optional[str] = None,
    capture_version: Optional[int] = None,
    workers: int = 1,
) -> dict[str, Optional[str]]:
    """Audit captured objects by content; file counts prove nothing.

    Read-only. Every job fails when the head count is not divisible by `tp`.
    Otherwise ``_audit_job`` goes through a job rank by rank. It checks the meta
    JSON in this order, and the first failure ends the job's audit: ``job_id``,
    ``rank``, ``tp``, ``model``, ``n_tokens``, ``mode``, ``capture_version``
    (against the mode, then against `capture_version`), ``query_start``, the
    layer count, ``num_heads_local``, ``rows_shape``, the self-consistency gate,
    ``gate_tol`` against ``MAX_GATE_TOL``, and the npz size.

    For the jobs `arrays` selects it then downloads the rank's npz (up to a few
    GB and float32 copies per worker, so peak memory scales with `workers`).
    ``_mass_checks`` (per-row arrays, version 1 or 2) or ``_summary_checks``
    (row sums, version 3 or 4) checks it and states each rule beside its check.
    An array failure is held until every rank's arrays are read, and the first
    by rank order is reported. No two ranks of a job may hold byte-identical
    ``mass`` (or ``sum_mass``) unless all-zero.

    Args:
        client_factory: Factory returning a NEW S3 client per call; each worker
            thread keeps its own client so none is shared across threads.
        bucket: Bucket holding the captures.
        jobs: Jobs the box reported as captured, in order.
        tp: Tensor-parallel degree (ranks per job), at least 1.
        model: Served model name every rank's meta must carry.
        config: Parsed ``config.json`` giving ``L`` and ``H`` via
            ``attention_shape``.
        arrays: ``"sample"`` (first job per run prefix) or ``"all"``.
        mode: Required meta mode (``"mass"`` or ``"summary"``), or ``None`` to
            accept either per rank's meta.
        capture_version: Required meta capture version, or ``None`` to accept
            any version.
        workers: Jobs audited concurrently; output order and sampling depend
            only on `jobs`.

    Returns:
        Mapping of job id to failure reason (or ``None`` if passed), in the
        order of `jobs`. Non-access failures are recorded as strings
        (``audit raised <type>: ...``), never raised.

    Raises:
        ValueError: When `arrays`, `mode`, or `workers` is invalid, or `config`
            has no readable attention shape.
        Exception: Whatever `client_factory` raises, or S3 access/credential
            failures (``objects.is_access_failure``), cancelling unstarted jobs
            and letting running ones finish.
    """
    if arrays not in ("sample", "all"):
        raise ValueError(f"arrays must be 'sample' or 'all', got {arrays!r}")
    if mode is not None:
        _resolve_mode(
            mode
        )  # refuse an unknown mode here, not as one failure per job
    _check_workers(workers, "workers")
    n_layers, n_heads = attention_shape(config)

    # One client per worker thread, filled on first use: the audit is dominated
    # by multi-GB downloads, so a client per thread costs nothing, and no two
    # threads share one.
    local = threading.local()

    def audit_one(job: attention.Job, sampled: bool) -> Optional[str]:
        if not hasattr(local, "client"):
            # Outside the try: a failing factory must not be
            # recorded as a verdict on this job (manifests are append-only).
            local.client = client_factory()
        try:
            return _audit_job(
                local.client,
                bucket,
                job,
                tp,
                sampled,
                model,
                n_layers,
                n_heads,
                capture_version,
                mode,
            )
        # Recorded as this job's verdict, none hidden; the other jobs go on.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if objects.is_access_failure(exc):
                # Not a verdict on the capture: the store could not be read
                # (expired session, no network). Manifests are append-only, so
                # recording this as an audit failure would retire a good capture
                # for good.
                raise
            return f"audit raised {type(exc).__name__}: {exc}"

    results: dict[str, Optional[str]] = {}
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        # Which jobs get their arrays checked depends only on the job order (the
        # first of each run prefix, or all), and the outcomes are consumed in
        # that order.
        seen: set = set()
        futures = []
        for job in jobs:
            prefix = job.key.rsplit("/", 1)[0]
            futures.append(
                (
                    job,
                    pool.submit(
                        audit_one, job, arrays == "all" or prefix not in seen
                    ),
                )
            )
            seen.add(prefix)
        for job, future in futures:
            reason = future.result()
            if reason:
                logging.warning(
                    "attention_replay: audit failed for %s: %s",
                    job.job_id,
                    reason,
                )
            results[job.job_id] = reason
    finally:
        # An error or interrupt: drop the jobs not started; the running ones
        # finish.
        pool.shutdown(wait=True, cancel_futures=True)
    return results


def write_manifest(
    client: Any, bucket: str, run_key_prefix: str, payload: Mapping[str, Any]
) -> str:
    """Write one run's manifest, never overwriting.

    Writes to ``<run_key_prefix>manifest--<utc stamp with microseconds>.json``.
    Confirms the key is absent with ``list_objects_v2`` before uploading with
    ``IfNoneMatch="*"`` so S3 also rejects a concurrent overwrite.

    Args:
        client: S3 client with ``list_objects_v2`` and ``put_object``.
        run_key_prefix: Run key prefix with trailing ``/`` (see ``run_prefix``).
        payload: JSON-serialisable manifest content.

    Returns:
        The key written.

    Raises:
        TypeError: When `payload` holds a value that JSON cannot encode.
        FileExistsError: When the key already exists (two writers within one
            microsecond), whether seen by the listing or rejected by S3 with
            HTTP 412.
    """
    key = (
        f"{run_key_prefix}manifest--"
        f"{format_run_ts(datetime.now(timezone.utc))}.json"
    )
    body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    objects.put_new(client, bucket, key, body, ContentType="application/json")
    return key


# ----------------------------------------------------------------------- replay


@dataclass
class ReplayReport:
    """Outcome of ``replay_model`` or ``audit_existing``.

    Keyed by ``attention.Job.job_id``.
    """

    model: str
    #: Landed instance type; ``None`` when nothing was provisioned.
    instance_type: Optional[str] = None
    tp: Optional[int] = None
    served_model_name: Optional[str] = None
    #: Jobs that passed the box's report, the upload check AND the content
    #: audit.
    verified: list[str] = field(default_factory=list)
    #: job id -> why the capture failed.
    failed: dict[str, str] = field(default_factory=dict)
    #: job id -> keys already in the bucket; such a job was not sent.
    skipped_existing: dict[str, list[str]] = field(default_factory=dict)
    #: Skipped jobs that lack some of their rank objects; inspect them by hand.
    partial: list[str] = field(default_factory=list)
    #: job id -> reason, for jobs the box reported as captured but the audit
    #: rejected.
    audit_failures: dict[str, str] = field(default_factory=dict)
    #: Jobs longer than the context limit, excluded before sending.
    over_context: list[str] = field(default_factory=list)
    #: Planned jobs with no object in the bucket; counted by ``audit_existing``
    #: only (``replay_model`` sends such jobs instead).
    not_captured: int = 0
    #: Manifest keys written, those before a manifest failure included.
    manifests: list[str] = field(default_factory=list)
    #: ``"<ExceptionType>: <message>"`` when writing the manifests failed; the
    #: capture results above are still valid, and the report is returned instead
    #: of lost.
    manifest_error: Optional[str] = None
    plan: Optional[ReplayPlan] = None
    #: Jobs of the batches that were never sent because the engine died
    #: (``replay_model`` only); they hold no object and can be sent again as
    #: they are.
    not_sent: list[str] = field(default_factory=list)
    #: ``"<job id>: <error>"`` of the job in flight when the serving engine
    #: died, else ``None``.
    engine_died: Optional[str] = None
    #: Path of the file holding the box's log tail, written when the engine
    #: died; else ``None``.
    engine_log: Optional[str] = None
    #: Fill mode only: the partial jobs this run set out to complete.
    refilled: list[str] = field(default_factory=list)
    #: The run's ``serve_settings``, as in its manifests; ``None`` for an audit.
    serve_settings: Optional[dict[str, Any]] = None

    def status_of(self, job_id: str) -> str:
        """Return the status a manifest records for `job_id`."""
        if job_id in self.audit_failures:
            return f"audit_failed: {self.audit_failures[job_id]}"
        if job_id in self.verified:
            return "verified"
        if job_id in self.failed:
            return f"failed: {self.failed[job_id]}"
        if job_id in self.skipped_existing:
            return "skipped_existing"
        return (
            "excluded_over_context"
            if job_id in self.over_context
            else "not_sent"
        )

    def record_audit(
        self, outcome: Iterable[tuple[str, Optional[str]]]
    ) -> None:
        """File each job of `outcome`, in order, as audit failure or verified.

        Each item is ``(job id, failure reason or None)``.
        """
        for job_id, reason in outcome:
            if reason is None:
                self.verified.append(job_id)
            else:
                self.audit_failures[job_id] = reason


def run_tag(
    model_key: str, run_label: Optional[str] = None, study: str = "induction"
) -> str:
    """Return the EC2 experiment tag of one replay run.

    Names the study (deduction only), the model, and an optional label so
    concurrent runs or different studies each provision and terminate their own
    box. The state file is named after the tag.

    Args:
        model_key: Roster key.
        run_label: Distinguishes concurrent runs of one model, for example
            ``"s0-14"``.
        study: ``"induction"`` (default) or ``"horn"``.

    Returns:
        ``EC2_TAG-<model>[-<label>]`` for induction,
        ``EC2_TAG-horn-<model>[-<label>]`` for deduction, with characters
        outside ``A-Za-z0-9._-`` replaced by ``-``.

    Raises:
        ValueError: When `study` is neither ``"induction"`` nor ``"horn"``.

    Examples:
        >>> run_tag("gemma-4-31b")
        'smolbench-rebuttal-attention-gemma-4-31b'
        >>> run_tag("deepseek-v3.1", "s0-14")
        'smolbench-rebuttal-attention-deepseek-v3.1-s0-14'
        >>> run_tag("gemma-4-31b", study="horn")
        'smolbench-rebuttal-attention-horn-gemma-4-31b'
    """
    _check_study(study)
    parts = (
        [EC2_TAG]
        + (["horn"] if study == "horn" else [])
        + [model_key]
        + ([run_label] if run_label else [])
    )
    return re.sub(r"[^A-Za-z0-9._-]", "-", "-".join(parts))


def _launch_summary(
    plan: ReplayPlan, instance_types: Sequence[str], regions: Sequence[str]
) -> str:
    """Return the text shown before the approval gate.

    It says what would be launched and its size.
    """
    return "\n".join(
        [
            "attention replay launch summary",
            f"  model: {plan.model}",
            f"  instance types to hunt: {", ".join(instance_types)}; count: 1",
            f"  regions: {", ".join(regions)}",
            (
                "  spot price: looked up by the provider at launch; "
                "not known offline"
            ),
            (
                f"  jobs: {plan.jobs} "
                f"(over-context jobs excluded: {plan.over_context})"
            ),
            f"  tokens: total {plan.total_tokens}, longest {plan.max_tokens}",
            plan.summary(),
        ]
    )


def _record_partial(
    report: ReplayReport,
    job: attention.Job,
    present: Sequence[str],
    missing: Sequence[str],
    tp: Optional[int],
) -> None:
    """Record and log a job missing some rank objects.

    `tp` is ``None`` when unknown.
    """
    report.partial.append(job.job_id)
    scope = (
        f"ranks 0..{tp - 1}"
        if tp is not None
        else "rank 0 only (tp is unknown, so the higher ranks were not checked)"
    )
    logging.warning(
        (
            "attention_replay: %s has %s key(s) but is missing %s expected "
            "object(s) (%s); inspect it by hand. Missing keys: %s"
        ),
        job.job_id,
        len(present),
        len(missing),
        scope,
        missing,
    )


def replay_model(
    model_key: str,
    results_root: Path = DEFAULT_RESULTS_ROOT,
    s3_uri: str = DEFAULT_S3_URI,
    *,
    approved: bool = False,
    instance_types: Optional[Sequence[str]] = None,
    allow_unverified_serve: bool = False,
    batch_size: int = attention.DEFAULT_BATCH_SIZE,
    poll_s: int = attention.DEFAULT_POLL_S,
    batch_timeout_s: int = attention.DEFAULT_BATCH_TIMEOUT_S,
    url_ttl_s: int = attention.DEFAULT_URL_TTL_S,
    audit_arrays: str = "all",
    audit_workers: int = 8,
    run_label: Optional[str] = None,
    ec2: Any = None,
    s3_client_factory: Optional[Callable[[], Any]] = None,
    allow_horn_mass: bool = False,
    fill: bool = False,
    gate_tol: Optional[float] = None,
    execute_model_timeout_s: Optional[int] = None,
    gpu_memory_utilization: Optional[float] = None,
    engine_log_dir: Optional[Path] = None,
    **select: Any,
) -> ReplayReport:
    """Capture one model's stored transcripts on one spot box (billed).

    Order of events: the refusals that need no plan; the offline plan and the
    launch summary; the approval gate and the other refusals (see Raises); skip
    jobs with any existing bucket key (in fill mode, send compatible incomplete
    jobs instead) and return without provisioning if nothing remains; provision
    one box and run the batches; terminate the box in a ``finally`` block
    however the capture ends; and, only when the batches returned, audit the
    uploads by content (downloading arrays takes ~3.5 min/GB in a pilot, so the
    box must not bill during it) and write one manifest per run with sent jobs.

    A failed termination is logged at ERROR and never replaces an error of the
    capture. After a capture that returned, the audit and the manifests still
    run and ``ShutdownFailed`` is raised last, also when they raised an
    ``Exception`` (which is logged). An interrupt that escapes
    ``shutdown_instance`` triggers one retry with ``wait=False`` and SIGINT
    ignored, and is re-raised without auditing.

    Not raised: a manifest write failure (``report.manifest_error``) and the
    death of the engine. When the engine dies, the box's log tail goes to a new
    ``attention_engine_log--<tag>--<utc stamp>.log`` while the box is up
    (``report.engine_log``), the verified jobs are audited, and the report says
    what is left (``engine_died``, ``not_sent``).

    Args:
        model_key: Roster key; needs a deploy spec and ``INSTANCE_TYPES`` entry
            (or `instance_types`).
        results_root: Induction root folder; ignored for ``study="horn"``.
        s3_uri: ``s3://bucket/prefix`` destination.
        approved: Must be the singleton ``True`` (``1`` and ``"yes"`` are
            refused).
        instance_types: Types to hunt, overriding ``INSTANCE_TYPES[model_key]``.
        allow_unverified_serve: Must be the singleton ``True`` to run a model in
            ``SERVE_UNVERIFIED``.
        batch_size: Passed to ``attention.run_capture_batches``.
        poll_s: Passed to ``attention.run_capture_batches``.
        batch_timeout_s: Passed to ``attention.run_capture_batches``.
        url_ttl_s: Presigned PUT lifetime in seconds; must exceed
            `batch_timeout_s`.
        audit_arrays: ``"all"`` downloads every captured job's arrays;
            ``"sample"`` checks one job per run and only meta for the rest (see
            ``audit_captures``).
        audit_workers: Jobs audited concurrently after shutdown (at least 1;
            peak memory scales with it). Each worker uses its own client from
            `s3_client_factory`.
        run_label: Distinguishes concurrent runs of one model in the tag and
            state file name.
        ec2: Provider module or fake; defaults to
            ``smolbench.serving.provider``.
        s3_client_factory: Returns a new S3 client per call; defaults to
            ``_default_s3_factory``.
        allow_horn_mass: Must be the singleton ``True`` for deduction mass mode
            (responses reach 131072 tokens).
        fill: Exact ``bool`` requiring `job_ids`. Reuses the same append-only
            keys so only missing rank objects are written. Complete jobs go to
            ``skipped_existing``; partial jobs pass ``attention.fill_refusal``
            (same mode, capture version, and tp) and go to ``refilled``.
        gate_tol: Plugin self-consistency tolerance; ``serve_settings`` states
            the accepted range and what ``None`` means.
        execute_model_timeout_s: Engine step timeout in seconds; see `gate_tol`.
        gpu_memory_utilization: vLLM's GPU memory fraction; see `gate_tol`.
        engine_log_dir: Folder for engine-death logs (created if absent);
            defaults to ``STATE_DIR``.
        **select: Additional ``ReplaySelection`` fields.

    Returns:
        Report with verified, failed, skipped, audit-failed, refilled, and
        unsent jobs, manifests written, ``engine_died``, ``engine_log``,
        ``serve_settings``, and the plan.

    Raises:
        ShutdownFailed: When batches returned but ``shutdown_instance`` raised
            an ``Exception``.
        ApprovalRequired: When ``approved is not True`` (before any AWS client
            or factory).
        ServeUnverified: When the model is in ``SERVE_UNVERIFIED`` and
            `allow_unverified_serve` is not ``True`` (before any AWS call).
        ValueError: Before planning: `fill` without `job_ids`, invalid
            `job_ids`, non-bool `fill`, or invalid serve settings. At planning:
            unknown `job_ids` or a malformed line in the rows file. Right after
            approval: deduction mass mode without ``allow_horn_mass=True``
            (names the byte/GB estimate). Before provisioning: no instance
            types, invalid batch args, `audit_workers` < 1, unknown
            ``tp_estimate`` in fill mode, or fill refusals.
        KeyError: When the model has no deploy spec, or a selected deduction
            row has no ``content`` or ``reasoning`` (both before the gate).
        RuntimeError: When planning fails, ``config.json`` lacks an attention
            shape, or ``EC2_S3_MODEL_CACHE`` is unset (all before any AWS call).
    """
    # Phase 0: a bad selection, fill mode without an allow-list and a bad serve
    # setting are refused before anything is read or built (and so before the
    # gate and every client).
    sel = ReplaySelection(results_root=results_root, **select)
    if fill is True and sel.job_ids is None:
        raise ValueError(
            "fill=True needs job_ids: fill mode completes the named jobs only "
            "and must never re-send a whole seed range"
        )
    # The roster's own deploy spec, which the provider serves too: the checks
    # must not depend on an injected ``ec2``. A KeyError for an unknown model
    # surfaces here exactly as it does when the plan is built.
    spec = specs.EC2_DEPLOY_SPECS[model_key]
    # The serve gets these raw settings (an unset one keeps the serve's own
    # default); ``serve`` holds the effective values, for the record only.
    capture_settings: dict[str, Any] = {
        "fill": fill,
        "gate_tol": gate_tol,
        "execute_model_timeout_s": execute_model_timeout_s,
        "gpu_memory_utilization": gpu_memory_utilization,
    }
    serve = serve_settings(
        spec=spec,
        capture_max_model_len=resolve_capture_max_model_len(
            model_key, spec, sel.capture_max_model_len
        ),
        **capture_settings,
    )

    # Phase 1: offline plan and the launch summary, shown before the gate.
    bucket, prefix = parse_s3_uri(s3_uri)
    plan, planned = _plan_one(model_key, sel, prefix)
    types = tuple(instance_types or INSTANCE_TYPES.get(model_key, ()))
    regions = tuple((ec2 or provider).regions())
    print(_launch_summary(plan, types, regions))

    # Phase 2: the approval gate. Spend needs an explicit decision, so only the
    # True singleton passes (a truthy 1 or "yes" could come from a careless
    # call), and the gate sits before every EC2 or S3 client so a refusal costs
    # nothing.
    if approved is not True:
        raise ApprovalRequired(
            f"replay of {model_key} was not approved: pass approved=True after "
            "reading the launch summary above (it provisions a billed spot GPU "
            "box)"
        )
    # Each override follows the gate's rule: only the True singleton lifts its
    # refusal. The mass refusal sits directly after the gate, before any client,
    # so a refused run costs nothing.
    if (
        sel.study == "horn"
        and sel.mode == "mass"
        and allow_horn_mass is not True
    ):
        size = (
            "unknown (the config or the tp is not available)"
            if plan.est_capture_bytes is None
            else (
                f"{plan.est_capture_bytes} bytes (about "
                f"{plan.est_capture_bytes / 1e9:.1f} GB)"
            )
        )
        raise ValueError(
            f"{model_key}: a mass capture of the deduction cells is refused: "
            f"its estimated size is {size}, and it grows with the response "
            "length. Use mode='summary' (the default for study='horn'), or "
            "pass allow_horn_mass=True to capture the mass arrays anyway."
        )
    if model_key in SERVE_UNVERIFIED and allow_unverified_serve is not True:
        raise ServeUnverified(f"{model_key}: {SERVE_UNVERIFIED[model_key]}")
    if not types:
        raise ValueError(
            f"no instance types known for {model_key!r}; pass instance_types="
        )
    if batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")
    if url_ttl_s <= batch_timeout_s:
        raise ValueError(
            f"url_ttl_s={url_ttl_s} must exceed "
            f"batch_timeout_s={batch_timeout_s}"
        )
    if audit_arrays not in ("sample", "all"):
        raise ValueError(
            f"audit_arrays must be 'sample' or 'all', got {audit_arrays!r}"
        )
    # Checked here, not at the audit: a bad value must not be found after the
    # box is billed.
    _check_workers(audit_workers, "audit_workers")
    if not planned and plan.errors:
        raise RuntimeError(
            f"{model_key}: nothing to capture, the plan failed: "
            f"{plan.errors[0]}"
        )

    # The content audit needs the model's attention shape, and it only runs
    # after the box has been paid for. Load and validate the config now so a
    # missing or unreadable one stops the run before any AWS client exists.
    config = sel.audit_config(model_key)

    # Phase 3: bind the real collaborators now that the gate is passed.
    ec2 = ec2 or provider
    # The fleet serves from its weight mirror. Without it the box fetches the
    # checkpoint from Hugging Face anonymously, and the vLLM workers failed at
    # startup that way on 2026-11-16, after the instance was billed. The
    # provider reads the variable once, at its first EC2 call. No default here:
    # a provider without the function must fail, not pass.
    if ec2.model_cache_uri() == "":
        raise RuntimeError(
            f"{model_key}: EC2_S3_MODEL_CACHE is not set, so the instance "
            "would have no weight mirror. Set it (and EC2_S3_CACHE_REGION) in "
            "the environment before Python starts, as the notebook's first "
            "cell does."
        )
    make_s3 = s3_client_factory or _default_s3_factory
    max_len = plan.capture_max_model_len
    report = ReplayReport(model_key, plan=plan, serve_settings=serve)
    report.over_context = [
        p.job.job_id for p in planned if p.job.n_tokens > max_len
    ]
    candidates = [p.job for p in planned if p.job.n_tokens <= max_len]

    # Phase 4: resume. Append-only: a job with any existing key is never sent.
    # The presigned URLs sign ``If-None-Match: *``, so S3 would refuse a PUT
    # onto an existing key with 412: a re-sent job would only fail that way on a
    # billed box, and a partial rank set cannot be completed by re-sending. The
    # complete set is both objects of every rank 0..tp-1. The plan's tp is the
    # one known before the box exists; when it is unknown only rank 0 can be
    # checked. Fill mode is the one exception: it sends a stem that is
    # INCOMPLETE and compatible, and the plugin puts only the objects that are
    # absent. Completeness needs the rank count, so an unknown tp is refused
    # here, before any client exists, instead of guessing "rank 0 only".
    expected_tp = plan.tp_estimate
    if fill and not isinstance(expected_tp, int):
        raise ValueError(
            f"{model_key}: fill needs the plan's tensor-parallel degree to "
            "judge which jobs are complete, but it is unknown "
            f"(tp_estimate={expected_tp!r}); pass instance_types= that the "
            "provider can derive a tp for"
        )
    client = make_s3()
    remaining: list[attention.Job] = []
    refusals: dict[str, str] = {}
    for job in candidates:
        present = attention.job_keys_present(client, bucket, job)
        if not present:
            remaining.append(job)
            continue
        missing = attention.missing_keys(job, expected_tp or 1, present)
        if fill and missing:
            reason = attention.fill_refusal(
                client,
                bucket,
                job,
                expected_tp,  # type: ignore[arg-type]
                sel.mode,  # type: ignore[arg-type]
                present,
            )
            if reason is None:
                remaining.append(job)
                report.refilled.append(job.job_id)
            else:
                refusals[job.job_id] = reason
            continue
        report.skipped_existing[job.job_id] = present
        if missing:
            _record_partial(report, job, present, missing, expected_tp)
    # Every refusal is collected first so one call names them all, and raised
    # before the box exists: a refused stem would otherwise be found out on
    # billed hardware.
    if refusals:
        raise ValueError(
            f"{model_key}: fill refused {len(refusals)} job(s), "
            "nothing was provisioned:\n"
            + "\n".join(
                f"  {job_id}: {reason}" for job_id, reason in refusals.items()
            )
        )
    if not remaining:
        return report

    # Phase 5: capture, scoped to this driver's tag and state file. The box is
    # shut down in the ``finally`` right after the batches return, BEFORE the
    # audit: the audit downloads every array to this machine and would otherwise
    # keep the box idle and billed for as long as that takes.
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    primary: Optional[BaseException] = None
    shutdown_exc: Optional[Exception] = None
    tag = run_tag(model_key, run_label, sel.study)

    def save_engine_log(status: Mapping[str, Any]) -> None:
        """Write the box's log tail to a new file while the box is still up."""
        directory = (
            Path(engine_log_dir) if engine_log_dir is not None else STATE_DIR
        )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (
            f"attention_engine_log--{tag}--"
            f"{format_run_ts(datetime.now(timezone.utc))}.log"
        )
        tail, serve_tail = status.get("log_tail"), status.get("serve_log_tail")
        if isinstance(tail, str):
            text = tail
            if isinstance(serve_tail, str) and serve_tail:
                text += "\n--- serve_log_tail ---\n" + serve_tail
        else:
            # An unreadable or partial reply (for example the agent was
            # unreachable): keep the whole reply, it is the only evidence there
            # will be once the box is terminated.
            text = json.dumps(status, indent=2, sort_keys=True, default=str)
        # Mode "x": a log is never overwritten, like every other artefact of
        # this driver.
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
        report.engine_log = str(path)

    with bt.scoped_env(
        EC2_EXPERIMENT_TAG=tag,
        EC2_STATE_FILE=str(STATE_DIR / f".ec2_state--{tag}.json"),
    ):
        try:
            state = ec2.provision_spot_instance(instance_types=types)
            report.instance_type = state["instance_type"]
            tp = ec2.derive_tp(model_key, state["instance_type"], spec)
            report.tp = tp
            with ec2.serve_model(
                model_key,
                capture=capture_settings,
                max_model_len=(
                    max_len
                    if sel.capture_max_model_len is not None
                    else CAPTURE_MAX_MODEL_LEN.get(model_key)
                ),
            ) as served:
                report.served_model_name = served
                result = attention.run_capture_batches(
                    ec2,
                    state,
                    served,
                    remaining,
                    tp,
                    make_s3,
                    bucket,
                    mode=sel.mode,
                    batch_size=batch_size,
                    url_ttl_s=url_ttl_s,
                    poll_s=poll_s,
                    batch_timeout_s=batch_timeout_s,
                    fill=fill,
                    on_engine_death=save_engine_log,
                )
        except BaseException as exc:
            primary = exc
            raise
        finally:
            # Spend safety: the box is terminated however the capture ended
            # (provisioning, serving or a batch may raise). Cleanup must not
            # replace the error that matters, but a failed termination may leave
            # a billed box, so it is logged loudly. The call stays inline: an
            # interrupt that arrives before it is then raised inside it, where
            # it is retried.
            try:
                ec2.shutdown_instance()
            # Logged, then raised after the audit unless another error is in
            # flight.
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logging.error(
                    (
                        "attention_replay: shutdown_instance FAILED%s; a "
                        "billed instance may still be running: %r"
                    ),
                    (
                        " while another error was propagating"
                        if primary is not None
                        else ""
                    ),
                    exc,
                )
                # On the success path the failure is kept and raised after the
                # audit, which needs only S3 and must not be lost to a failed
                # termination. With a primary error in flight, that error
                # propagates instead.
                if primary is None:
                    shutdown_exc = exc
            except BaseException:
                # An interrupt inside shutdown_instance (its graceful /shutdown
                # POST only guards against Exception) escapes before
                # TerminateInstances. Terminate anyway, then let the interrupt
                # continue.
                _retry_shutdown_after_interrupt(ec2)
                raise

    # Phase 6: audit and manifests, after the box is gone. Reached only when the
    # batches returned: any exception above has already propagated, and the
    # audit of a capture that raised would have no result to check.
    # An engine death is not an error of this call: the box is down, the batches
    # that did finish are audited below, and the unsent jobs are reported so
    # they can be sent again.
    report.not_sent = list(result.not_sent)
    report.engine_died = result.engine_died
    if result.engine_died is not None:
        logging.warning(
            (
                "attention_replay: the serving engine died (%s); %s job(s) "
                "were not sent%s"
            ),
            result.engine_died,
            len(result.not_sent),
            (
                f"; the log tail is in {report.engine_log}"
                if report.engine_log
                else ""
            ),
        )
    try:
        report.failed.update(result.failed)
        for job_id, keys in result.skipped_existing.items():
            report.skipped_existing[job_id] = keys
        verified_set = set(result.verified)
        audit = audit_captures(
            make_s3,
            bucket,
            [j for j in remaining if j.job_id in verified_set],
            tp,
            model=model_key,
            config=config,
            arrays=audit_arrays,
            mode=sel.mode,
            # Compared, not looked up: a 0-d array of a mode name has no hash.
            capture_version=attention.CAPTURE_VERSIONS[
                "summary" if sel.mode == "summary" else "mass"
            ],
            workers=audit_workers,
        )
        report.record_audit(audit.items())
        # A manifest failure must not discard the capture results: they are
        # the only record of what the box just did. It is recorded on the
        # report (the manifests written so far are already on it) and is not
        # the primary error.
        try:
            # One manifest per run that had at least one job sent in this
            # invocation.
            sent, client = verified_set | set(result.failed), make_s3()
            for items in _group_by_run(planned).values():
                if any(item.job.job_id in sent for item in items):
                    _write_run_manifest(
                        client,
                        bucket,
                        prefix,
                        spec,
                        items,
                        report,
                        sel,
                        gates=result.gates,
                        tp=tp,
                        mode=sel.mode,
                    )
        except (
            # Recorded on the report, not hidden; the capture results must
            # survive it.
            Exception  # pylint: disable=broad-exception-caught
        ) as manifest_exc:
            report.manifest_error = (
                f"{type(manifest_exc).__name__}: {manifest_exc}"
            )
            logging.error(
                (
                    "attention_replay: writing the manifests failed after %s "
                    "were written; the capture results are kept on the report: "
                    "%s"
                ),
                len(report.manifests),
                report.manifest_error,
            )
    # Logged or raised again; a failed shutdown (a box may still be billing) is
    # raised below.
    except BaseException as late_exc:  # pylint: disable=broad-exception-caught
        # With the box down this error propagates as it always did. With a
        # failed shutdown it must not hide that failure (a box may still be
        # billing), so both are logged and the shutdown failure is the one
        # raised below. Only an interrupt wins over it; the failure is then the
        # last thing on the screen.
        if shutdown_exc is None:
            raise
        if not isinstance(late_exc, Exception):
            logging.error(
                (
                    "attention_replay: interrupted during the audit; "
                    "shutdown_instance had FAILED and a billed instance may "
                    "still be running: %r"
                ),
                shutdown_exc,
            )
            raise
        logging.error(
            (
                "attention_replay: the audit raised after the shutdown had "
                "failed; the shutdown failure is raised instead: %r"
            ),
            late_exc,
        )
    if shutdown_exc is not None:
        raise ShutdownFailed(
            f"{model_key}: the capture returned but shutdown_instance FAILED; "
            "a billed instance may still be running: "
            f"{shutdown_exc!r}. The capture results are on this exception's "
            "report.",
            report,
        ) from shutdown_exc
    return report


def _retry_shutdown_after_interrupt(ec2: Any) -> None:
    """Terminate the box again after an interrupted ``shutdown_instance``.

    The interrupted call never cleared its state file, so a second call with
    ``wait=False`` skips the waiter and terminates it quickly. On the main
    thread, when the current SIGINT handler is known to Python (not ``None``),
    SIGINT is ignored during the retry and restored afterwards. Never raises
    ``Exception``: a failed retry is logged at ERROR so the triggering interrupt
    propagates.

    Args:
        ec2: Provider module or fake with ``shutdown_instance(wait=...)``.
    """
    logging.warning("attention_replay: retrying termination after an interrupt")
    previous = signal.getsignal(signal.SIGINT)
    can_defer = (
        threading.current_thread() is threading.main_thread()
        and previous is not None
    )
    if can_defer:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        ec2.shutdown_instance(wait=False)
    # Logged; it must not replace the interrupt, which the caller raises again.
    except Exception as retry_exc:  # pylint: disable=broad-exception-caught
        logging.error(
            "attention_replay: the termination retry after an interrupt "
            "FAILED; a billed instance may still be running: %r",
            retry_exc,
        )
    finally:
        if can_defer:
            signal.signal(signal.SIGINT, previous)


def _default_s3_factory() -> Any:
    """Return a fresh boto3 S3 client that uses Signature V4.

    The client is in ``bt.RESULTS_S3_REGION``. Signature V4 because V2 presigned
    URLs silently drop ``IfNoneMatch``. Builds a new ``Session`` on every call
    so rotated credentials are picked up.
    """
    return objects.signing_client(bt.RESULTS_S3_REGION)


def _group_by_run(planned: Sequence[PlannedJob]) -> dict[Run, list[PlannedJob]]:
    """Group `planned` by the run that owns a manifest.

    Keeps the planned order of both levels.
    """
    by_run: dict[Run, list[PlannedJob]] = {}
    for item in planned:
        by_run.setdefault(item.run, []).append(item)
    return by_run


def _write_run_manifest(
    client: Any,
    bucket: str,
    prefix: str,
    spec: Mapping[str, Any],
    items: Sequence[PlannedJob],
    report: ReplayReport,
    sel: ReplaySelection,
    *,
    gates: Mapping[str, Any],
    tp: Optional[int],
    mode: str,
    post_hoc_audit: bool = False,
) -> None:
    """Write the manifest of the one run that owns `items`.

    Its key goes on ``report.manifests``. Shared by ``replay_model`` and
    ``audit_existing``. Each job's entry has the shape ``read_captures`` reads;
    its status is ``report.status_of`` and its gate figure comes from `gates`
    (null when absent). A job that an earlier manifest recorded as failed and
    that this run verified is plainly ``"verified"`` here: the reader takes the
    union of the verified entries of all manifests of a folder.

    `mode` is the capture mode of the run's jobs (``"mass"``, ``"summary"``, or
    ``"mixed"`` from ``audit_existing`` when one run directory holds both). Keys
    that are absent unless they apply, so that the other manifests are
    unchanged: ``"post_hoc_audit"``, ``"label_added_lines"``,
    ``"label_answer_tokens"`` (each ``True``) and ``"serve"`` (the run's
    effective ``serve_settings``; ``audit_existing`` has none, because the
    settings of the original run are unknown to it).
    """
    run, horn = items[0].run, sel.study == "horn"
    payload: dict[str, Any] = {
        "model": report.model,
        "run": {
            "arm": run.arm,
            "source_file": run.path.name,
            **(
                {"study": "horn", "rung": run.rung}
                if horn
                else {"seed": run.seed, "stamp": run.stamp}
            ),
        },
        "tp": tp,
        "instance_type": report.instance_type,
        "served_model_name": report.served_model_name,
        "hf_repo": spec["hf_model_id"],
        "hf_revision": tokenization.pinned_revision(spec),
        "capture": attention.CAPTURE_MARKER,
        "mode": mode,
        "jobs": [
            {
                "job_id": item.job.job_id,
                "n_tokens": item.job.n_tokens,
                "query_start": item.job.query_start,
                "status": report.status_of(item.job.job_id),
                "gate_max_rel": gates.get(item.job.job_id),
                "notes": list(item.notes),
                **(
                    {
                        "row_index": item.mark_index,
                        "seed": item.seed,
                        "rep": item.rep,
                        "prompt_sha256": item.prompt_sha256,
                    }
                    if horn
                    else {"mark_index": item.mark_index}
                ),
            }
            for item in items
        ],
        "approximations": list(APPROXIMATIONS),
        # Induction marks carry no usage; a deduction row carries its own (see
        # approximation 10).
        "bedrock_token_counts": _HORN_BEDROCK_COUNTS_NOTE if horn else None,
    }
    flags = {
        "post_hoc_audit": post_hoc_audit,
        "label_added_lines": sel.label_added_lines,
        "label_answer_tokens": sel.label_answer_tokens,
    }
    payload.update({name: True for name, on in flags.items() if on})
    if report.serve_settings is not None:
        payload["serve"] = report.serve_settings
    report.manifests.append(
        write_manifest(client, bucket, run_prefix(prefix, run), payload)
    )


# ----------------------------------------------------- audit of stored captures


def _is_audit_outcome(status: Any) -> bool:
    """Return whether a manifest job status records a content audit's result.

    ``"verified"`` and ``"audit_failed: ..."`` do. The other statuses
    ``_write_run_manifest`` writes (``failed:``, ``skipped_existing``,
    ``not_sent``, ``excluded_over_context``) say the job was NOT audited by that
    run, so a job that carries one of them still needs ``audit_existing``.
    """
    # NOTE: the spec said a job any manifest records, with any status, is
    # skipped. That would leave a job unaudited for good when a later
    # ``replay_model`` listed it as ``skipped_existing`` (its keys existed, its
    # audit never ran), so only the two audit outcomes count as recorded here.
    # To follow the spec literally, return ``True`` for every string status.
    return isinstance(status, str) and (
        status == "verified" or status.startswith("audit_failed")
    )


def _audited_job_ids(
    client: Any, bucket: str, manifest_keys: Sequence[str]
) -> set:
    """Return the job ids that manifests record with an audit outcome.

    A job id counts when some manifest in `manifest_keys` records it so.

    Raises:
        ValueError: When a manifest is invalid JSON or lacks the ``jobs``
            entries written by ``_write_run_manifest``.
    """
    audited: set = set()
    for key in manifest_keys:
        try:
            entries = json.loads(
                client.get_object(Bucket=bucket, Key=key)["Body"]
                .read()
                .decode()
            )["jobs"]
            for entry in entries:
                if _is_audit_outcome(entry["status"]):
                    audited.add(entry["job_id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                f"s3://{bucket}/{key}: unreadable manifest: {exc!r}"
            ) from exc
    return audited


def _rank0_tp_and_version(
    client: Any, bucket: str, job: attention.Job
) -> tuple[int, int, str]:
    """Return ``(tp, capture_version, mode)`` from the job's rank-0 meta JSON.

    A missing ``capture_version`` defaults to 1; a missing ``mode`` defaults to
    ``"mass"``.

    Raises:
        ValueError: When the meta is invalid JSON or not an object, ``tp`` or
            ``capture_version`` is not an integer >= 1, or ``mode`` is not in
            ``MODES``.
    """
    meta_key = attention.rank_keys(job.key, 0)[1]
    try:
        meta = json.loads(
            client.get_object(Bucket=bucket, Key=meta_key)["Body"]
            .read()
            .decode()
        )
        tp = meta["tp"]
        version = meta.get("capture_version", 1)
        mode = meta.get("mode", "mass")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"unreadable rank-0 meta {meta_key}: {exc!r}") from exc
    for name, value in (("tp", tp), ("capture_version", version)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(
                f"rank-0 meta {meta_key}: {name} {value!r} is not "
                "an integer >= 1"
            )
    # A mode outside MODES is refused here, as a failure of this one job: handed
    # on to audit_captures it would raise for the whole group of jobs sharing
    # its tp and version.
    if mode not in MODES:
        raise ValueError(
            f"rank-0 meta {meta_key}: mode {mode!r} is not one of {MODES}"
        )
    return tp, version, mode


def audit_existing(
    model_key: str,
    results_root: Path = DEFAULT_RESULTS_ROOT,
    s3_uri: str = DEFAULT_S3_URI,
    *,
    arrays: str = "all",
    workers: int = 8,
    s3_client_factory: Optional[Callable[[], Any]] = None,
    **select: Any,
) -> ReplayReport:
    """Audit captures of one model already in the bucket and manifest them.

    S3 only. Plans offline, then per run folder lists keys once and classifies
    each planned job as not captured, partial (logged, not audited), already
    audited in an existing manifest (``verified`` or ``audit_failed: ...``,
    skipped), or candidate. Rank count comes from each job's rank-0 meta ``tp``
    (winning over ``plan.tp_estimate`` with a warning). Candidates are audited
    with ``audit_captures``, grouped by rank-0 meta
    ``(tp, capture_version, mode)``, and each folder writes its manifest (never
    overwriting) as soon as it finishes so an interrupted call resumes on rerun.

    Cost: one paginated listing per run, one GET per existing manifest and
    candidate rank-0 meta, then ``audit_captures`` (array downloads dominate;
    memory scales with `workers`). An audit exception propagates while keeping
    manifests already written; a manifest write failure is recorded in
    ``manifest_error`` and stops further runs.

    Args:
        model_key: Roster key; needs a deploy spec.
        results_root: Induction root folder; ignored for ``study="horn"``.
        s3_uri: ``s3://bucket/prefix`` holding the captures.
        arrays: ``"all"`` or ``"sample"`` (see ``audit_captures``).
        workers: Jobs audited concurrently (at least 1); each worker uses its
            own client.
        s3_client_factory: Returns a new S3 client per call (used per listing,
            folder audit, and manifest write so rotated credentials are picked
            up). Defaults to ``_default_s3_factory``.
        **select: Additional ``ReplaySelection`` fields except ``mode`` (each
            capture is audited in its meta's mode). `capture_max_model_len` sets
            only the plan field. Pass the label flags used when capturing so
            planned classes match stored ones.

    Returns:
        Report with ``verified``, ``audit_failures``, ``skipped_existing``,
        ``partial``, ``not_captured``, ``manifests``, and ``manifest_error``;
        ``instance_type`` stays ``None``. Manifests written here carry
        ``"post_hoc_audit": true``, no ``"serve"`` key, and ``"mode"`` set to
        the audited jobs' shared mode or ``"mixed"``.

    Raises:
        ValueError: When `arrays`, `workers`, `s3_uri`, selection fields,
            `capture_max_model_len`, or `job_ids` are invalid, a line of the
            rows file is malformed, or an existing manifest is unreadable
            (before any audit starts).
        KeyError: When the model has no deploy spec, or a selected deduction
            row has no ``content`` or ``reasoning``.
        RuntimeError: When planning fails or ``config.json`` lacks an attention
            shape.
    """
    if arrays not in ("sample", "all"):
        raise ValueError(f"arrays must be 'sample' or 'all', got {arrays!r}")
    _check_workers(workers, "workers")

    # Phase 1: offline plan and config, exactly as replay_model builds them.
    bucket, prefix = parse_s3_uri(s3_uri)
    # No mode: a stored capture is audited in the mode its own meta declares.
    sel = ReplaySelection(results_root=results_root, mode=None, **select)
    plan, planned = _plan_one(model_key, sel, prefix)
    if not planned and plan.errors:
        raise RuntimeError(
            f"{model_key}: nothing to audit, the plan failed: {plan.errors[0]}"
        )
    config = sel.audit_config(model_key)
    spec = specs.EC2_DEPLOY_SPECS[model_key]
    report = ReplayReport(model_key, plan=plan)
    if not planned:
        return report
    make_s3 = s3_client_factory or _default_s3_factory

    # Phase 2: list and classify, per run, before any audit starts. Listing is
    # cheap and an unreadable manifest should stop the call before hours of
    # downloads, not after.
    # Design: one listing per run prefix, not one per job. It returns the same
    # keys ``attention.job_keys_present`` would (every key under ``<stem>.``) in
    # far fewer calls.
    client = make_s3()
    # (key prefix of the run, planned jobs to audit, their outcome so far, the
    # rest in groups)
    work: list[tuple[str, list[PlannedJob], dict, dict]] = []
    for run, items in _group_by_run(planned).items():
        run_keys_prefix = run_prefix(prefix, run)
        keys = [
            key
            for key, _ in objects.list_objects(client, bucket, run_keys_prefix)
        ]
        audited = _audited_job_ids(
            client,
            bucket,
            [
                key
                for key in keys
                if key.startswith(run_keys_prefix + "manifest--")
                and key.endswith(".json")
            ],
        )
        candidates: list[PlannedJob] = []
        outcome: dict[str, Optional[str]] = {}
        # audit_captures takes one tp, one capture version and one mode per
        # call, so group by them (a run is normally one group; a re-capture
        # under another plugin or in the other mode would be two).
        groups: dict[tuple[int, int, str], list[attention.Job]] = {}
        tps_seen: set = set()
        for item in items:
            job = item.job
            stem = job.key[: -len(".npz")] + "."
            present = [key for key in keys if key.startswith(stem)]
            if not present:
                report.not_captured += 1
                continue
            if job.job_id in audited:
                report.skipped_existing[job.job_id] = present
                continue
            # The rank count the capture was made with: its own meta, not the
            # plan's guess. With no rank-0 meta there is nothing to read, so the
            # plan's tp (else 1, as replay_model does) sets the expectation and
            # the missing meta makes it partial.
            found: Any = None
            if attention.rank_keys(job.key, 0)[1] in present:
                try:
                    found = _rank0_tp_and_version(client, bucket, job)
                except ValueError as exc:
                    # Audited as failed, not skipped: the job is stored but
                    # cannot be trusted.
                    candidates.append(item)
                    outcome[job.job_id] = f"audit raised ValueError: {exc}"
                    continue
                if plan.tp_estimate not in (None, found[0]):
                    tps_seen.add(found[0])
            expected_tp = found[0] if found else plan.tp_estimate or 1
            missing = attention.missing_keys(job, expected_tp, present)
            if missing:
                _record_partial(report, job, present, missing, expected_tp)
                continue
            candidates.append(item)
            groups.setdefault(found, []).append(job)
        for tp_meta in sorted(tps_seen):
            logging.warning(
                "attention_replay: %s: capture meta says tp=%s, the plan "
                "estimated tp=%s; the meta is trusted",
                run_keys_prefix,
                tp_meta,
                plan.tp_estimate,
            )
        if candidates:
            work.append((run_keys_prefix, candidates, outcome, groups))

    # Phase 3: audit and manifest, one run directory at a time. The manifest
    # goes out as soon as its directory is audited: a call cut short (an expired
    # session, an interrupt) keeps everything finished, and a rerun finds those
    # jobs recorded and skips them.
    for run_keys_prefix, candidates, outcome, groups in work:
        for (tp, version, group_mode), jobs in groups.items():
            outcome.update(
                audit_captures(
                    make_s3,
                    bucket,
                    jobs,
                    tp,
                    model=model_key,
                    config=config,
                    arrays=arrays,
                    mode=group_mode,
                    capture_version=version,
                    workers=workers,
                )
            )
        # ``candidates`` fixes the order of verified and audit_failures.
        report.record_audit(
            (item.job.job_id, outcome[item.job.job_id]) for item in candidates
        )
        # The manifest's mode is the mode of the audited jobs when they share
        # one. NOTE: a run directory with no readable meta at all has no known
        # mode (every job there was audited as failed), so it is written as
        # "mixed" like a directory that holds both modes; the reader does not
        # use this field.
        tps, modes = {fmt[0] for fmt in groups}, {fmt[2] for fmt in groups}
        try:
            # The box's gate figure is not known afterwards (the audit only
            # checks that it is within tolerance), so it is recorded as null.
            _write_run_manifest(
                make_s3(),
                bucket,
                prefix,
                spec,
                candidates,
                report,
                sel,
                gates={},
                tp=tps.pop() if len(tps) == 1 else None,
                mode=modes.pop() if len(modes) == 1 else "mixed",
                post_hoc_audit=True,
            )
        except (
            # Recorded on the report, not hidden; the finished audits must
            # survive it.
            Exception  # pylint: disable=broad-exception-caught
        ) as manifest_exc:
            report.manifest_error = (
                f"{type(manifest_exc).__name__}: {manifest_exc}"
            )
            logging.error(
                "attention_replay: writing the manifest of %s failed after "
                "%s were written; no further run is audited: %s",
                run_keys_prefix,
                len(report.manifests),
                report.manifest_error,
            )
            return report
        verified_count = sum(
            1 for item in candidates if outcome[item.job.job_id] is None
        )
        print(
            f"attention_replay: audited {len(candidates)} job(s) of "
            f"{run_keys_prefix}: {verified_count} verified"
        )
    return report


# --------------------------------------------------------------- offline reader


@dataclass(frozen=True)
class _StudyFiles:
    """How a study names its captures in the bucket and a local mirror of it."""

    #: Folders between the key prefix and the model folder.
    dirs: tuple[str, ...]
    #: What ``pull_captures`` copies, relative to the model folder: a capture
    #: array or its metadata, or a run manifest. Anything else (a ``_probe/``
    #: object, a stray file) does not match and is left in the bucket.
    pulled_key: "re.Pattern[str]"
    #: One rank's array file: the capture's stem, the numbers it is ordered by,
    #: then the rank.
    capture_file: "re.Pattern[str]"
    #: ``(manifest entry, folder of the manifest)`` -> stem of the entry's
    #: capture.
    stem_of: Callable[[Mapping[str, Any], Path], str]


def _horn_stem(entry: Mapping[str, Any], run_dir: Path) -> str:
    """Return the capture stem a deduction manifest entry names in `run_dir`.

    Raises:
        ValueError: When the id lacks the folder's ``horn.<rung>.<arm>.``
            prefix.
    """
    job_id, prefix = (
        str(entry["job_id"]),
        f"horn.{run_dir.parent.name}.{run_dir.name}.",
    )
    if not job_id.startswith(prefix):
        raise ValueError(
            f"job id {job_id!r} does not start with {prefix!r}, the prefix of "
            "its folder"
        )
    return job_id.removeprefix(prefix)


_STUDY_FILES: dict[str, _StudyFiles] = {
    # Inside ``seed=<s>/<arm>--<stamp>/``; one capture per mark.
    "induction": _StudyFiles(
        ("induction",),
        re.compile(
            r"^seed=\d+/[^/]+--[^/]+/"
            r"(?:q\d+\.r\d+\.(?:npz|json)|manifest--[^/]+\.json)$"
        ),
        re.compile(r"^(q(\d+))\.r(\d+)\.npz$"),
        lambda entry, _run_dir: f"q{int(entry["mark_index"])}",
    ),
    # Inside ``<rung>/<arm>/``, neither being ``.`` or ``..`` (a path component
    # that would climb out of the mirror); one capture per cell, whose job id
    # ``_horn_select`` makes.
    "horn": _StudyFiles(
        ("deduction", "horn"),
        re.compile(
            r"^(?:(?!\.{1,2}/)[A-Za-z0-9._-]+/){2}"
            r"(?:s\d+\.rep\d+\.r\d+\.(?:npz|json)|manifest--[^/]+\.json)$"
        ),
        re.compile(r"^(s(\d+)\.rep(\d+))\.r(\d+)\.npz$"),
        _horn_stem,
    ),
}


def pull_captures(
    s3_uri: str,
    local_root: Path,
    models: Optional[Sequence[str]] = None,
    *,
    s3_client_factory: Optional[Callable[[], Any]] = None,
    study: str = "induction",
) -> int:
    """Mirror captures and manifests from S3 to a local directory.

    The local directory is for ``read_captures``. For ``study="induction"``,
    downloads ``seed=<s>/<arm>--<stamp>/q<i>.r<rank>.{npz,json}`` and
    ``manifest--*.json`` from ``<prefix>/induction/<model>/``. For
    ``study="horn"``, downloads
    ``<rung>/<arm>/s<seed>.rep<rep>.r<rank>.{npz,json}`` and
    ``manifest--*.json`` from ``<prefix>/deduction/horn/<model>/`` (names in
    ``[A-Za-z0-9._-]``, not ``.`` or ``..``). Other objects (such as
    ``_probe/``) are ignored.

    Read-only on S3 (paginated ``list_objects_v2`` and ``get_object`` only; one
    listing per model or one for all when `models` is ``None``). Local files
    matching the listed size are kept; others are replaced via a temporary
    ``<name>.<random>.part`` file renamed into place (removed on download
    failure).

    Args:
        s3_uri: ``s3://<bucket>[/<prefix>]`` source; normally
            ``DEFAULT_S3_URI``.
        local_root: Mirror directory (created when absent); pass as
            ``read_captures``'s ``mirror_root``.
        models: Roster keys to pull; ``None`` pulls every model under the study
            prefix.
        s3_client_factory: Returns an S3 client with ``list_objects_v2`` and
            ``get_object``; defaults to ``_default_s3_factory``.
        study: ``"induction"`` or ``"horn"``.

    Returns:
        Number of files written (kept files are excluded).

    Raises:
        ValueError: When `s3_uri` is malformed, `study` is unknown, or a model
            name is empty, ``.``/``..``, or contains ``/``.
    """
    bucket, prefix = parse_s3_uri(s3_uri)
    _check_study(study)
    root = Path(local_root)
    for model in models or ():
        if not model or model in (".", "..") or "/" in model:
            raise ValueError(
                f"model name {model!r} must be a non-empty name without '/'"
            )
    client = (s3_client_factory or _default_s3_factory)()
    study_dirs = _STUDY_FILES[study].dirs
    study_root = "/".join(part for part in (prefix, *study_dirs) if part) + "/"

    def dest_of(key: str) -> Optional[Path]:
        below_root = key[len(study_root) :]
        model, _, rest = below_root.partition("/")
        if model in ("", ".", "..") or not _STUDY_FILES[study].pulled_key.match(
            rest
        ):
            return None
        # Every component is regex-limited or checked above, so none can climb
        # out of `root`.
        return root.joinpath(*study_dirs, *below_root.split("/"))

    # With explicit models, one listing per model prefix; otherwise one
    # listing of the whole study folder, grouped by the model folder in the key.
    listings = (
        [study_root + model + "/" for model in models]
        if models is not None
        else [study_root]
    )
    return sum(
        objects.mirror_objects(client, bucket, listing, dest_of)[0]
        for listing in listings
    )


#: The two entropy statistics ``read_captures`` summarises, in output order.
_ENTROPY_STATS: tuple[str, ...] = ("prompt_entropy", "entropy")
#: The statistics ``_job_stats`` pools over layers, with their shape per layer.
_POOLED_STATS: dict[str, tuple[int, ...]] = {
    "prompt_entropy": (),
    "entropy": (),
    "prompt_entropy_answer": (),
    "prompt_entropy_by_class": (attention.N_PROMPT_CLASSES,),
    "prompt_entropy_by_class_answer": (attention.N_PROMPT_CLASSES,),
}


def _pool(total: np.ndarray, count: np.ndarray, select: Any) -> np.ndarray:
    """Pool per-layer sums over selected layers with ``count > 0``.

    Divides ``sum(total)`` by ``sum(count)``, matching the mean of all defined
    values in those layers.

    Args:
        total: Array of shape ``[L]`` or ``[L, 3]`` (one sum per key class).
        count: Defined-value counts of shape ``[L]``.
        select: Mask or slice selecting layers to include.

    Returns:
        Pooled mean, or NaN (matching ``total.shape[1:]``) when no selected
        layer has ``count > 0``.
    """
    keep = np.zeros(count.shape, dtype=bool)
    keep[select] = True
    keep &= count > 0
    if not keep.any():
        return np.full(total.shape[1:], np.nan)
    return total[keep].sum(axis=0) / count[keep].sum()


def _mean_sd_over_jobs(values: Sequence[float]) -> tuple[float, int, float]:
    """Return ``(mean, n_defined, sample_sd)`` of per-job values, skipping NaN.

    Mean is NaN when no value is defined; sample sd (``ddof=1``) is NaN with
    fewer than two defined values. Filters NaN first to avoid all-NaN reduction
    warnings.
    """
    defined = np.asarray(
        [v for v in values if not np.isnan(v)], dtype=np.float64
    )
    if defined.size == 0:
        return float("nan"), 0, float("nan")
    sd = float(defined.std(ddof=1)) if defined.size >= 2 else float("nan")
    return float(defined.mean()), int(defined.size), sd


def _nanmean_columns(rows: Sequence[np.ndarray]) -> np.ndarray:
    """Return the per-column mean of 1-d arrays stacked as rows, skipping NaN.

    Columns with no non-NaN value become NaN without emitting a divide warning.
    """
    return attention_analysis.safe_divide(
        *attention_analysis.nan_sums(np.vstack(rows), axis=0)
    )


def _job_stats(
    job: Mapping[str, Any], label: str, sums: np.ndarray, counts: np.ndarray
) -> dict[str, Any]:
    """Reduce one loaded job to a flat record of its own means.

    The record also holds what ``_arm_stats`` sums. A mean's key is a statistic
    with a layer suffix: ``""`` (all layers), ``"_global"`` (global layers), or
    ``"_window"`` (sliding-window layers). Every ``_POOLED_STATS`` entry has all
    three and ``<stat>_layer`` (one row per layer); ``mass`` (``[4]``, by key
    class) and ``ratio`` (pad ratio over defined rows) have the first two.
    Missing statistics are NaN; ``has_split`` (version-4 summary) and
    ``has_answer`` (answer rows labelled) record availability.

    A missing ``sliding_window`` treats all layers as global for ``mass`` and
    ``ratio``, but leaves the global and window means of the other statistics
    NaN.

    Args:
        job: Loaded capture dictionary from ``attention_analysis.load_capture``.
        label: ``<folder>/<stem>`` of the job.
        sums: ``[L, H]`` pad-ratio sums from
            ``attention_analysis.pad_ratio_sums``. A summary job holds them
            (summed on the box) and a mass job reduces its rows to them, so the
            two kinds mix freely in one arm.
        counts: ``[L, H]`` defined-row counts from the same call.
    """
    by_layer = attention_analysis.entropy_by_layer(job)
    n_layers, window = sums.shape[0], job.get("sliding_window")
    every, no_layer = slice(None), np.zeros(n_layers, bool)
    layers = {"": every, "_global": no_layer, "_window": no_layer}
    if window is not None:
        layers |= {
            "_global": np.asarray(window) == 0,
            "_window": np.asarray(window) > 0,
        }
    by_class = job.get(attention.SUMMARY_BY_CLASS_ARRAY)
    record: dict[str, Any] = {
        "label": label,
        "pad_tokens": int(
            (np.asarray(job["classes"]) == attention_analysis.PAD_CLASS).sum()
        ),
        "is_summary": job["kind"] == "summary",
        "is_v1": job["kind"] == "mass" and job.get("prompt_entropy") is None,
        "has_split": by_class is not None,
        "has_answer": "prompt_entropy_answer" in by_layer,
    }

    # Rows are never pooled across jobs: each job is reduced to its own means
    # here, whichever kind it is, before the average over jobs.
    for stat, tail in _POOLED_STATS.items():
        # A class split is divided by the defined-row count of the entropy it
        # splits, so the three classes add up to that job's value.
        count_key = stat.replace("_by_class", "") + "_count"
        count = by_layer.get(count_key, np.zeros(n_layers, dtype=np.int64))
        mean = by_layer.get(stat, np.full((n_layers, *tail), np.nan))
        total = mean * (count[:, None] if tail else count)
        if stat == "prompt_entropy_by_class" and by_class is not None:
            # The stored sums themselves: mean * count can differ from them in
            # the last bit.
            total = np.asarray(by_class, dtype=np.float64).sum(axis=1)
        record[f"{stat}_layer"] = mean
        for name, select in layers.items():
            record[stat + name] = _pool(total, count, select)

    layer_mass = _job_layer_mass(job)
    # Here every layer of a job without a stored window counts as global.
    for name, select in (
        ("", every),
        ("_global", ~no_layer if window is None else layers["_global"]),
    ):
        chosen, n_rows = layer_mass[select], int(counts[select].sum())
        record["mass" + name] = (
            chosen.mean(axis=0) if chosen.shape[0] else np.full(4, np.nan)
        )
        record["ratio" + name] = (
            sums[select].sum() / n_rows if n_rows else np.nan
        )
    return record


def _arm_stats(
    records: Sequence[Mapping[str, Any]],
    totals: Sequence[np.ndarray],
    n_skipped: int,
) -> dict[str, Any]:
    """Return the ``read_captures`` entry of an arm, for both studies.

    Args:
        records: The ``_job_stats`` record of every job read, at least one.
        totals: The ``[L, H]`` pad-ratio sums and defined-row counts, each added
            over those jobs.
        n_skipped: Number of jobs skipped because no manifest verified them.
    """

    def column(name: str) -> list[Any]:
        return [record[name] for record in records]

    sums, counts = totals
    total = int(counts.sum())
    out: dict[str, Any] = {
        "jobs": len(records),
        "pad_tokens_mean": sum(column("pad_tokens")) / len(records),
        # nan, not 0, where no query had a defined baseline (no pad token
        # anywhere).
        "ratio_mean": float(sums.sum() / total) if total else float("nan"),
        "ratio_layer_head": attention_analysis.safe_divide(sums, counts),
        "skipped_unverified": n_skipped,
        "prompt_entropy_v1_jobs": sum(column("is_v1")),
        "summary_jobs": sum(column("is_summary")),
        # One label per job, in the order of the ``<stat>_per_job`` lists below.
        "job_labels": column("label"),
    }

    # Every job counts once: mean over a job's positions, heads and layers
    # first, then over jobs (the footnote's "mean per response"), not over
    # pooled rows.
    # The class split and the answer statistics appear only for an arm with at
    # least one job that carries them; an arm of earlier captures keeps its key
    # set.
    n_split, n_answer = sum(column("has_split")), sum(column("has_answer"))
    answer = ("prompt_entropy_answer",) if n_answer else ()
    for stat in _ENTROPY_STATS + answer:
        out[f"{stat}_mean"], out[f"{stat}_jobs"], sd = _mean_sd_over_jobs(
            column(stat)
        )
        out[f"{stat}_global_mean"] = _mean_sd_over_jobs(
            column(f"{stat}_global")
        )[0]
        if stat in _ENTROPY_STATS:
            out[f"{stat}_sd"] = sd
            out[f"{stat}_window_mean"] = _mean_sd_over_jobs(
                column(f"{stat}_window")
            )[0]
            out[f"{stat}_layer"] = _nanmean_columns(column(f"{stat}_layer"))
    # Per key class: each job's own mean first, then the mean over the jobs
    # defined there.
    splits = [
        ("prompt_entropy_by_class", n_split),
        ("prompt_entropy_by_class_answer", n_answer),
    ]
    for name in ("", "_global"):
        out[f"mass{name}_mean"] = _nanmean_columns(column("mass" + name))
        # The per-job values (NaN where undefined), for resampling (see
        # ``entropy_ci``).
        for stat in (*_ENTROPY_STATS, "ratio", *answer):
            out[f"{stat}{name}_per_job"] = [
                float(v) for v in column(stat + name)
            ]
        for stat, n_jobs in splits:
            if n_jobs:
                values = column(stat + name)
                out[f"{stat}{name}_mean"] = _nanmean_columns(values)
                out[f"{stat}{name}_per_job"] = [
                    [float(v) for v in row] for row in values
                ]
    if n_split:
        out["prompt_entropy_by_class_jobs"] = n_split
    return out


def _job_layer_mass(job: Mapping[str, Any]) -> np.ndarray:
    """Return one job's mean attention mass per key class and layer.

    The result is ``[L, 4]`` float64. The mean is over ``(row, head)`` pairs, so
    a plain mean over layers is the job's pooled mean. It is NaN when the job
    has no response rows (or no heads in mass mode).
    """
    if job["kind"] == "summary":
        sum_mass = np.asarray(job["sum_mass"], dtype=np.float64)
        if job["rows"] == 0:
            return np.full((sum_mass.shape[0], sum_mass.shape[-1]), np.nan)
        return (sum_mass / job["rows"]).mean(axis=1)
    mass = np.asarray(job["mass"])
    if 0 in mass.shape[1:3]:
        return np.full((mass.shape[0], mass.shape[3]), np.nan)
    # float64 accumulation without a float64 copy of the whole array.
    return mass.mean(axis=(1, 2), dtype=np.float64)


#: The seed in a job label: ``.../seed=<s>/<arm>--<stamp>/q<i>`` (induction) or
#: ``.../<arm>/s<seed>.rep<rep>`` (deduction).
_LABEL_SEED = re.compile(r"/seed=(\d+)/[^/]+/[^/]+$|/s(\d+)\.rep\d+$")


def job_seed(label: str) -> int:
    """Return the seed of a job from its ``job_labels`` entry.

    Args:
        label: ``<folder>/<stem>`` as reported by ``read_captures``.

    Returns:
        Induction seed or deduction theory seed.

    Raises:
        ValueError: If `label` matches neither expected path pattern.
    """
    match = _LABEL_SEED.search(label)
    if match is None:
        raise ValueError(f"no seed in job label {label!r}")
    return int(match.group(1) if match.group(1) is not None else match.group(2))


def entropy_ci(
    stats: Mapping[str, Any],
    *,
    stat: str = "prompt_entropy",
    layers: str = "all",
    n_boot: int = 10_000,
    level: float = 0.95,
    seed: int = 0,
) -> tuple[float, float, float, int, int]:
    """Bootstrap a percentile confidence interval for one arm's mean entropy.

    The bootstrap resamples seeds. The point estimate is the mean over responses
    (``<stat>_mean`` of ``read_captures``). Because responses sharing a seed
    share context (induction: the 9 questions of a replicate; deduction: the
    replicates of a theory), each bootstrap draw resamples whole seeds with
    replacement and computes the mean over the drawn seeds' responses.

    Args:
        stats: One arm's entry from ``read_captures`` or ``read_entropy_table``.
        stat: ``"prompt_entropy"`` or ``"entropy"``.
        layers: ``"all"`` for every attention layer, or ``"global"`` for
            global-attention layers.
        n_boot: Number of bootstrap draws.
        level: Interval coverage strictly between 0 and 1.
        seed: RNG seed for reproducible resampling.

    Returns:
        ``(mean, lower, upper, n_responses, n_seeds)``. The first three values
        are NaN when no response has a defined value.

    Raises:
        ValueError: If `stat` or `layers` is unknown, ``n_boot < 1``, or `level`
            is not strictly between 0 and 1.
    """
    if stat not in _ENTROPY_STATS:
        raise ValueError(f"stat={stat!r}: expected one of {_ENTROPY_STATS}")
    if layers not in ("all", "global"):
        raise ValueError(f"layers={layers!r}: expected 'all' or 'global'")
    if n_boot < 1 or not 0.0 < level < 1.0:
        raise ValueError(
            f"n_boot={n_boot}, level={level}: "
            "need n_boot >= 1 and 0 < level < 1"
        )
    values = np.asarray(
        stats[
            f"{stat}_per_job" if layers == "all" else f"{stat}_global_per_job"
        ],
        dtype=np.float64,
    )
    seeds = np.asarray(
        [job_seed(label) for label in stats["job_labels"]], dtype=np.int64
    )
    keep = ~np.isnan(values)
    values, seeds = values[keep], seeds[keep]
    if values.size == 0:
        return float("nan"), float("nan"), float("nan"), 0, 0
    # Per seed: the sum and the number of its responses. A draw of seeds then
    # has the mean sum(sums) / sum(counts), the mean over the responses it
    # holds.
    _, index = np.unique(seeds, return_inverse=True)
    sums = np.bincount(index, weights=values)
    counts = np.bincount(index).astype(np.float64)
    draws = np.random.default_rng(seed).integers(
        0, sums.size, size=(n_boot, sums.size)
    )
    means = sums[draws].sum(axis=1) / counts[draws].sum(axis=1)
    tail = (1.0 - level) / 2.0
    lower, upper = np.quantile(means, [tail, 1.0 - tail])
    return (
        float(values.mean()),
        float(lower),
        float(upper),
        int(values.size),
        int(sums.size),
    )


def _earliest_run_dirs(base: Path, arm: str) -> Iterator[Path]:
    """Yield the earliest ``<arm>--<stamp>`` folder for each seed under `base`.

    ``base`` is ``<mirror>/induction/<model>``. When multiple folders exist for
    one seed, only the lexicographically smallest stamp is yielded and later
    ones are logged at INFO. Mirror trees lack ``.superseded`` markers, so that
    rule from ``find_runs`` does not apply.
    """
    prefix = f"{arm}--"
    found = (d for d in base.glob(f"seed=*/{prefix}*") if d.is_dir())
    run_dirs = sorted(found, key=lambda d: (d.parent, d.name[len(prefix) :]))
    for seed_dir, group in itertools.groupby(run_dirs, key=lambda d: d.parent):
        earliest, *later_runs = group
        for later in later_runs:
            logging.info(
                "attention_replay: ignoring %s: an earlier %s run of %s "
                "exists (%s)",
                later,
                arm,
                seed_dir.name,
                earliest.name,
            )
        yield earliest


def _read_folder(
    records: list[dict[str, Any]],
    totals: list[np.ndarray],
    mirror_root: Path,
    run_dir: Path,
    study: str,
    require_verified: bool,
    expected_heads: int,
) -> int:
    """Add every verified job in `run_dir` to its arm's `records` and `totals`.

    See ``_arm_stats``.

    When `require_verified` is True, a job must appear with
    ``status == "verified"`` in at least one ``manifest--*.json`` in `run_dir`;
    unverified jobs are skipped and reported with one WARNING per folder.

    Returns:
        Number of skipped jobs.

    Raises:
        ValueError: If a manifest is invalid JSON, lacks expected entries or
            verifies a job of another folder, a job's rank files are not exactly
            ``0..tp-1``, its head count is not `expected_heads` (a rank is
            missing), or its ``(layers, heads)`` shape differs from the arm's
            earlier jobs.
    """
    files = _STUDY_FILES[study]
    ranks: dict[tuple[int, ...], tuple[str, set]] = (
        {}
    )  # the numbers of a stem -> (stem, its ranks)
    for path in run_dir.iterdir():
        match = files.capture_file.match(path.name)
        if match:
            stem, *stem_numbers, rank = match.groups()
            ranks.setdefault(tuple(map(int, stem_numbers)), (stem, set()))[
                1
            ].add(int(rank))
    verified: set = set()
    if require_verified:
        for path in sorted(run_dir.glob("manifest--*.json")):
            try:
                entries = json.loads(path.read_text())["jobs"]
                verified |= {
                    files.stem_of(e, run_dir)
                    for e in entries
                    if e["status"] == "verified"
                }
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(
                    f"{path}: unreadable manifest: {exc!r}"
                ) from exc
    units = [ranks[stem_numbers] for stem_numbers in sorted(ranks)]
    unverified = [
        stem for stem, _ in units if require_verified and stem not in verified
    ]
    if unverified:
        logging.warning(
            "attention_replay: %s: skipping %s job(s) no manifest records as "
            "verified: %s",
            run_dir,
            len(unverified),
            ", ".join(unverified),
        )
    rel = run_dir.relative_to(mirror_root).as_posix() + "/"
    for stem, rank_set in units:
        if stem in unverified:
            continue
        tp = len(rank_set)
        if rank_set != set(range(tp)):
            raise ValueError(
                f"{run_dir}/{stem}: ranks {sorted(rank_set)} are not exactly "
                f"0..{tp - 1}"
            )
        job = attention_analysis.load_capture(
            lambda key: (mirror_root / key).read_bytes(), rel, stem, tp
        )
        heads_read = (
            np.shape(job["sum_entropy"])[1]
            if job["kind"] == "summary"
            else job["mass"].shape[2]
        )
        if heads_read != expected_heads:
            raise ValueError(
                f"{run_dir}/{stem}: the {tp} rank(s) hold {heads_read} heads "
                f"in total, the config has {expected_heads}; a rank is missing"
            )
        sums, counts = attention_analysis.pad_ratio_sums(job)
        if not totals:
            totals += np.zeros_like(sums), np.zeros_like(counts)
        elif totals[0].shape != sums.shape:
            raise ValueError(
                f"{run_dir}/{stem}: shape (L={sums.shape[0]}, "
                f"H={sums.shape[1]}) differs from the arm's {totals[0].shape}"
            )
        totals[0] += sums
        totals[1] += counts
        records.append(_job_stats(job, f"{run_dir}/{stem}", sums, counts))
    return len(unverified)


def read_captures(
    model_key: str,
    mirror_root: Path,
    *,
    study: str = "induction",
    arms: Optional[Sequence[str]] = None,
    rung: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
    require_verified: bool = True,
) -> dict[str, dict[str, Any]]:
    """Compute pad-mass ratios and attention entropies per arm.

    Works from a local mirror, offline (no AWS). Reads the tree created by
    ``pull_captures``::

        <mirror_root>/induction/<model>/seed=<s>/<arm>--<stamp>/
            q<idx>.r<rank>.npz
        <mirror_root>/deduction/horn/<model>/<rung>/<arm>/
            s<seed>.rep<rep>.r<rank>.npz

    Files are grouped per run folder and stem; ``tp`` is the rank count, which
    must be exactly ``0..tp-1``. The joined head count must equal the config's
    so a missing top rank is caught. Mass and summary jobs may be mixed within
    one arm.

    For induction, when multiple ``<arm>--<stamp>`` folders exist under one
    ``seed=<s>``, only the lexicographically smallest stamp is read (later ones
    are logged at INFO); ``.superseded`` markers do not exist in the mirror and
    are not checked.

    Args:
        model_key: Roster key.
        mirror_root: Root of the local mirror.
        study: ``"induction"`` or ``"horn"``.
        arms: Arms to read (deduction names must match ``[A-Za-z0-9._-]+``).
            ``None`` reads ``ARMS`` for induction, or every arm folder found for
            deduction (``bt.HORN_ARMS`` order first, then remaining folders
            sorted).
        rung: Deduction rung folder (e.g. ``"m64"``). ``None`` selects the sole
            rung folder, or returns ``{}`` when none exists.
        config: Parsed ``config.json`` for the expected head count. Defaults to
            ``load_model_config(model_key)[0]``, which may download when
            unvendored.
        require_verified: Whether to read a job only if some
            ``manifest--<stamp>.json`` in its folder lists it as ``"verified"``
            (matched by ``mark_index`` for induction, ``job_id`` for deduction).
            Skipped jobs are counted and reported with one WARNING per folder.

    Returns:
        Mapping of arm name to statistics dict (arms with no read jobs are
        omitted). Every statistic is reduced per job first ("mean per
        response"), pooling its defined rows over the selected layers; jobs
        where it is undefined are NaN and left out of the mean over jobs. Its
        keys are ``<stat><layers><reduction>``:

        * ``<layers>``: ``""`` (all layers), ``_global``
          (``sliding_window == 0``) or ``_window`` (``sliding_window > 0``).
        * ``<reduction>``: ``_mean`` (over jobs), ``_per_job`` (one value per
          job in ``job_labels`` order, for resampling as in ``entropy_ci``), and
          over all layers only ``_jobs`` (jobs with a defined value), ``_sd``
          (sample sd over jobs, NaN for fewer than 2) and ``_layer`` (``[L]``
          mean over jobs).

        The statistics:

        * ``prompt_entropy`` (over renormalised prompt keys excluding sink) and
          ``entropy`` (over the whole row): every key above, except
          ``_window_per_job``.
        * ``mass``: ``[4]`` attention mass by key class (0 informative prompt, 1
          pad, 2 template/whitespace, 3 response); ``_mean`` only, all and
          global layers.
        * ``ratio``: Pad-mass ratio; ``_per_job`` for all and global layers.
          ``ratio_mean`` and ``ratio_layer_head`` (``[L, H]``) instead pool all
          defined rows of the arm (longer completions weigh more; NaN when no
          pad token exists, such as default deduction classes without
          ``label_added_lines``).
        * ``prompt_entropy_answer``: Prompt entropy of the answer rows (class
          4); ``_mean`` and ``_per_job`` for all and global layers, and
          ``_jobs``. Only if a job has answer rows (a version-4 summary with
          ``rows_answer > 0``, or mass with class 4 in ``classes``).
        * ``prompt_entropy_by_class`` and ``prompt_entropy_by_class_answer``:
          ``[3]`` split of the two by prompt key class; ``_mean`` and
          ``_per_job`` for all and global layers. The first appears only if a
          job is a version-4 summary, with ``_jobs`` counting those; the second
          appears with ``prompt_entropy_answer`` and is NaN for mass jobs.

        A missing ``sliding_window`` counts all layers as global for ``mass``
        and ``ratio``, and gives NaN for the global and window values of the
        others.

        Per arm: ``jobs`` (read), ``pad_tokens_mean`` (class-1 tokens per job),
        ``skipped_unverified``, ``prompt_entropy_v1_jobs`` (version-1 mass jobs:
        no ``prompt_entropy``, but they count for ``entropy``), ``summary_jobs``
        and ``job_labels`` (``<folder>/<stem>``).

    Raises:
        ValueError: If ranks are not ``0..tp-1``, head count differs from
            config, layer/head counts differ across jobs in an arm, `config`
            lacks a readable attention shape, `study` is unknown, `arms` is a
            string or has invalid deduction folder names, `rung` is passed for
            induction or invalid, or deduction has multiple rungs with
            ``rung=None``.
    """
    _check_study(study)
    mirror = Path(mirror_root)
    if study == "induction" and rung is not None:
        raise ValueError("rung applies only to study='horn'")
    if rung is not None and not _horn_name_ok(rung):
        raise ValueError(
            f"rung {rung!r} is not a folder name made of [A-Za-z0-9._-]"
        )
    if study == "horn" and arms is not None:
        # An arm name becomes a path component below, so a name that could climb
        # out is refused.
        bad_arms = [arm for arm in arms if not _horn_name_ok(arm)]
        if bad_arms:
            raise ValueError(
                f"arms {bad_arms!r} are not folder names made of [A-Za-z0-9._-]"
            )
    if config is None:
        config = load_model_config(model_key)[0]
    expected_heads = attention_shape(config)[1]

    if isinstance(arms, str):
        raise ValueError(
            f"arms must be a sequence of arm names, got the string {arms!r}"
        )

    # Phase 1: find what to read. Only the discovery differs by study; the
    # reduction below is shared.
    base = mirror.joinpath(*_STUDY_FILES[study].dirs, model_key)
    if study == "induction":
        run_dirs = {
            arm: list(_earliest_run_dirs(base, arm))
            for arm in (ARMS if arms is None else arms)
        }
    else:
        if rung is None:
            rungs = (
                sorted(
                    (d.name for d in base.iterdir() if d.is_dir()),
                    key=_natural_key,
                )
                if base.is_dir()
                else []
            )
            if len(rungs) > 1:
                raise ValueError(
                    f"{base} holds several rung folders {rungs}; pass rung= to "
                    "choose one"
                )
            rung = rungs[0] if rungs else None
        if rung is None or not (base / rung).is_dir():
            return {}
        rung_dir = base / rung
        if arms is None:
            found = {d.name for d in rung_dir.iterdir() if d.is_dir()}
            arms = [a for a in bt.HORN_ARMS if a in found] + sorted(
                found - set(bt.HORN_ARMS)
            )
        run_dirs = {
            arm: [rung_dir / arm] for arm in arms if (rung_dir / arm).is_dir()
        }

    # Phase 2: reduce every arm's verified jobs.
    out: dict[str, dict[str, Any]] = {}
    for arm, folders in run_dirs.items():
        records: list[dict[str, Any]] = []
        totals: list[np.ndarray] = []
        n_skipped = 0
        for run_dir in folders:
            n_skipped += _read_folder(
                records,
                totals,
                mirror,
                run_dir,
                study,
                require_verified,
                expected_heads,
            )
        if records:  # any skips were already logged per folder
            out[arm] = _arm_stats(records, totals, n_skipped)
    return out


def read_entropy_table(
    model_key: str,
    mirror_root: Path,
    *,
    config: Optional[Mapping[str, Any]] = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return per-arm statistics for both studies in one dict.

    The dict is keyed ``(study, arm)``. Combines
    ``read_captures(study="induction")`` and ``read_captures(study="horn")``
    over the same mirror, with induction entries first. A study with no mirror
    tree or no verified jobs contributes no entries.

    Args:
        model_key: Roster key.
        mirror_root: Root of the local mirror (see ``pull_captures``).
        config: Parsed ``config.json``; loaded once via ``load_model_config``
            when ``None``.

    Returns:
        Mapping of ``(study, arm)`` to the dict returned by ``read_captures``.

    Raises:
        ValueError: As for ``read_captures``. A mirror with several deduction
            rungs is refused here; read one of them with
            ``read_captures(rung=)``.
    """
    if config is None:
        config = load_model_config(model_key)[0]  # once, not once per study
    return {
        (study, arm): stats
        for study in STUDIES
        for arm, stats in read_captures(
            model_key, mirror_root, study=study, config=config
        ).items()
    }
