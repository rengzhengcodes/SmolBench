"""Client half of the vLLM-prefill attention-capture contract, independent of any results store.

The on-box half is `ec2/payloads/attention_capture_plugin.py.txt`; the wire contract is
`ec2/payloads/ATTENTION_CAPTURE_CONTRACT.md`. This module provides:

1. `Job` and `mass_job`: one capture request carrying exact prompt and completion token ids,
   self-consistency gate positions, per-token key classes (`token_classes`), and the stem key
   its arrays are uploaded under (`rank_keys` names the per-rank objects).
2. `presign_put`: mints presigned PUT URLs so the box uploads directly to the bucket without
   holding credentials.
3. `run_capture_batches`: drives the box's `/attn` endpoint in batches, polls `/status` (which
   also feeds the box's idle watchdog), and gates each job on both the box's report and the
   bucket contents (`verify_capture_uploads`).

Nothing here knows how a caller stores or names its results. The caller supplies token
sequences, keys, an S3 client factory, and any manifest. The bucket is treated as append-only:
a presigned PUT silently replaces an existing object, so `run_capture_batches` lists every
job's keys first and never sends a job that already has one (`job_keys_present`). This module
never writes to the bucket itself (the box uploads) and never deletes.

With `fill=True`, a stem left partially uploaded by an interrupted run is completed instead of
skipped when `fill_refusal` finds existing objects compatible with this run (same mode,
capture version, and tensor-parallel degree, with no rank outside `0 .. tp - 1`). Existing
objects receive S3's 412 on `If-None-Match: *` and are reported as "already stored", so
nothing is replaced and complete stems are still skipped.

Three capture modes match the plugin:

* `mode="rows"`: stores full softmax rows at chosen positions. Supported only through data
  structures and verification; `run_capture_batches` defaults to `"mass"`.
* `mode="mass"`: avoids `T x T` rows (~1.8 GB per layer-head at 40k tokens) by labeling every
  token with one of four key classes in the job. The plugin reduces each response row on the
  box and uploads `mass` `[L, P, H_local, 4]` and row `entropy`, with
  `P = n_tokens - query_start`, plus full rows at a few gate positions for the `rows @ V`
  self-consistency check.
* `mode="summary"`: takes the same `query_start` and `classes` as mass mode, sums the per-row
  statistics over the `P` response rows on the box, and uploads `[L, H_local]` sums
  (`sum_mass` is `[L, H_local, 4]`), counts where prompt entropy and pad ratio are defined
  (`SUMMARY_ARRAYS`), and the mass-mode geometry arrays. Capture version 4 adds
  `SUMMARY_BY_CLASS_ARRAY` (`[L, H_local, 3]`) and `SUMMARY_ANSWER_ARRAYS`. Per-row values
  cannot be recovered afterwards.

Intentionally omitted: the HF-transformers replay path, building jobs from stored marks
(`answer_positions`, `build_jobs`), and index or resume bookkeeping tied to one results layout.
Their replacement is the caller's manifest plus the append-only skip above.
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
from urllib.parse import parse_qs, urlsplit
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "CAPTURE_MARKER",
    "CAPTURE_MODES",
    "CAPTURE_VERSIONS",
    "CaptureResult",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_BATCH_TIMEOUT_S",
    "DEFAULT_POLL_S",
    "DEFAULT_URL_TTL_S",
    "ENGINE_GONE_MARKERS",
    "Job",
    "MASS_GATE_FRACTIONS",
    "MIN_PAD_RUN_CHARS",
    "N_TOKEN_CLASSES",
    "ANSWER_CLASS",
    "N_PROMPT_CLASSES",
    "SUMMARY_ANSWER_ARRAYS",
    "SUMMARY_ARRAYS",
    "SUMMARY_BY_CLASS_ARRAY",
    "SUMMARY_V4_ARRAYS",
    "capture_job_failure",
    "fill_refusal",
    "job_keys_present",
    "mass_gate_positions",
    "mass_job",
    "presign_put",
    "rank_keys",
    "run_capture_batches",
    "token_classes",
    "verify_capture_uploads",
]

#: Per-batch ceiling; a batch's presigned URLs must outlive it.
DEFAULT_BATCH_TIMEOUT_S: int = 6 * 3600
#: Default presigned-URL lifetime: the batch ceiling plus an hour. URLs are
#: minted right before each batch. They also die with the credential that
#: signed them, so a batch must not outlive an STS session either.
DEFAULT_URL_TTL_S: int = DEFAULT_BATCH_TIMEOUT_S + 3600
#: Jobs per ``/attn`` call. Every call carries each job's token ids and its int
#: classes inline as JSON, and the ablations' sequences are at most ~40k tokens,
#: so 16 jobs stay in the tens of MB (the source's 64-job batch assumed the same
#: size per job but amortised a checkpoint load that one serve no longer repeats).
DEFAULT_BATCH_SIZE: int = 16
#: ``/status`` poll cadence; each poll touches the box's ``last_active``, so
#: it must stay well under the idle watchdog's window.
DEFAULT_POLL_S: int = 30

#: The only capture modes the plugin knows (its ``_read_job`` raises on any
#: other value, and a mode absent from the job file means ``"rows"``).
CAPTURE_MODES: Tuple[str, ...] = ("rows", "mass", "summary")
#: Every array a summary-mode ``.npz`` must hold beyond the geometry arrays it
#: shares with mass mode (``classes``, ``query_start``, ``positions``,
#: ``layers``, ``has_sink``, ``sliding_window``, ``kv_shared_from``). ``rows``
#: is the 0-d response-row count ``P``; the ``sum_*`` arrays are sums of the
#: mass-mode per-row statistics over those rows and ``n_*`` count the rows
#: where the statistic is defined.
SUMMARY_ARRAYS: Tuple[str, ...] = (
    "rows",
    "sum_entropy",
    "sum_prompt_entropy",
    "n_prompt_entropy",
    "sum_mass",
    "sum_sink",
    "sum_pad_ratio",
    "n_pad_ratio",
    "sum_m_hp",
    "sum_chain_hi",
    "sum_chain_lo",
)
#: The summary array a version-4 capture adds: per layer and local head, the sum
#: over the rows of the prompt entropy's contribution from each prompt key class
#: (0, 1, 2), ``[L, H_local, N_PROMPT_CLASSES]`` float64. Kept out of
#: ``SUMMARY_ARRAYS`` on purpose: version-3 captures (stored, still valid) lack it,
#: and the consumers of ``SUMMARY_ARRAYS`` treat every name there as required.
SUMMARY_BY_CLASS_ARRAY: str = "sum_prompt_entropy_by_class"
#: The other arrays a version-4 summary capture adds: the same sums over the ANSWER rows
#: only (rows whose own token is class ``ANSWER_CLASS``), with their trailing shape after
#: ``[L, H_local]``, and ``rows_answer`` (0-d int64, the number of answer rows). All zero for
#: a job without an answer token. Kept out of ``SUMMARY_ARRAYS`` for the same reason.
SUMMARY_ANSWER_ARRAYS: Dict[str, Tuple[int, ...]] = {
    "sum_prompt_entropy_answer": (),
    "n_prompt_entropy_answer": (),
    "sum_prompt_entropy_by_class_answer": (3,),
    "sum_entropy_answer": (),
    "sum_mass_answer": (4,),
}
#: Every per-(layer, head) array a version-4 summary npz must hold beyond
#: ``SUMMARY_ARRAYS``, with its trailing shape after ``[L, H_local]``; plus the 0-d
#: ``rows_answer``.
SUMMARY_V4_ARRAYS: Dict[str, Tuple[int, ...]] = {SUMMARY_BY_CLASS_ARRAY: (3,), **SUMMARY_ANSWER_ARRAYS}
#: Number of key classes in mass mode; the plugin's ``N_CLASSES`` and the last
#: axis of its ``mass`` array. Kept as a name so the verification check reads
#: as "the contract's class count", not as a bare 4.
N_TOKEN_CLASSES: int = 4
#: Number of prompt key classes (0, 1, 2; class 3 is the response): the last
#: axis of ``SUMMARY_BY_CLASS_ARRAY`` and the plugin's ``N_PROMPT_CLASSES``.
N_PROMPT_CLASSES: int = 3
#: Label of an answer token: a completion token from the stored response (after the
#: reasoning block). Not a key class: the plugin counts it as class 3 in every key
#: statistic (``mass`` keeps ``N_TOKEN_CLASSES`` columns) and sums the answer rows apart
#: in summary mode (``SUMMARY_ANSWER_ARRAYS``).
ANSWER_CLASS: int = 4
#: Shortest whitespace run (in CHARACTERS) that can be the noise arm's pad.
#: The arm appends ``pad_unit * n`` to the prompt, which is always far longer
#: than this; the floor is what keeps an ordinary indent or a blank line out of
#: the pad class when a mark has no padding at all.
MIN_PAD_RUN_CHARS: int = 32
#: Where a mass job's full-row gate probes sit inside the completion, as
#: ``(numerator, denominator)`` of its length. The final token is always a gate
#: too, and duplicates collapse, so a short completion yields fewer than three.
MASS_GATE_FRACTIONS: Tuple[Tuple[int, int], ...] = ((1, 3), (2, 3))

#: Marker a caller may record in its own capture manifest to say the arrays
#: came from the vLLM-prefill plugin and not from an HF-transformers replay
#: (which stores different layouts under the same sort of key).
CAPTURE_MARKER: str = "vllm-prefill-plugin"

#: Substrings of the agent's per-job ``{"error": str(exc)}`` that mean the vLLM
#: server did not answer as a live engine. When the engine dies (a model step
#: outlasted vLLM's step timeout) the in-flight request gets ``HTTP Error 500``
#: and every later request of the batch gets a reset, a broken pipe or a refused
#: connection. A rank-collection timeout (``<job>: 3/8 ranks done``) matches
#: none of these on purpose: the engine was alive, only a rank was slow.
ENGINE_GONE_MARKERS: Tuple[str, ...] = (
    "HTTP Error 500",
    "Errno 104",
    "Connection reset",
    "Errno 111",
    "Connection refused",
    "Errno 32",
    "Broken pipe",
)
#: Capture-format version each mode's plugin writes into its metas, mirrored
#: from the plugin's ``CAPTURE_VERSION`` (rows, mass) and
#: ``SUMMARY_CAPTURE_VERSION`` (summary; 4 since the prompt entropy is also split
#: by class, 3 before). Fill mode completes a stem only when the stored meta
#: carries the version this run's plugin would write, so a version-3 stem is never
#: completed with version-4 objects.
CAPTURE_VERSIONS: Dict[str, int] = {"rows": 2, "mass": 2, "summary": 4}

#: A job id doubles as the box's done-file stem (``<job_id>.r<rank>.json``) and
#: as the agent's results key, so it is restricted to characters that are safe
#: in a filename and in a JSON key.
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._=+-]+$")


def _check_mode(mode: str) -> str:
    """Return `mode` if it is in `CAPTURE_MODES`, otherwise raise `ValueError`.

    Used by `run_capture_batches` and `verify_capture_uploads` so an unknown mode fails on the
    client instead of in the plugin's `_read_job` after a paid serve has started.

    Raises:
        ValueError: If `mode` is not in `CAPTURE_MODES`.
    """
    if mode not in CAPTURE_MODES:
        raise ValueError(f"mode must be one of {CAPTURE_MODES}, got {mode!r}")
    return mode


@dataclass(frozen=True)
class Job:
    """One capture request: a token sequence, its gate or answer positions and its upload key."""

    job_id: str
    prompt_token_ids: Tuple[int, ...]
    completion_token_ids: Tuple[int, ...]
    #: Indices into ``prompt + completion``: the graded answer's token(s) in
    #: rows mode, the self-consistency GATE positions in mass mode (where the
    #: queries actually reduced are all of ``query_start .. n_tokens - 1``).
    positions: Tuple[int, ...]
    #: Bucket key of the ``.npz``, treated as a STEM only: the box writes
    #: ``rank_keys(key, rank)`` per tensor-parallel rank. The key is
    #: mode-independent, so one key stem holds one mode's arrays at a time; the
    #: caller's own manifest is where the mode that wrote them is recorded.
    key: str
    #: The mass fields come LAST and default, so a rows job can be built with
    #: the four leading fields alone.
    mode: str = "rows"
    #: First completion index (``len(prompt_token_ids)``); mass mode only.
    query_start: Optional[int] = None
    #: Per-token key class over ``prompt + completion``; mass mode only. See
    #: ``token_classes`` for the four labels.
    classes: Optional[Tuple[int, ...]] = None

    @property
    def n_tokens(self) -> int:
        """Return the full sequence length."""
        return len(self.prompt_token_ids) + len(self.completion_token_ids)

    def mass_keys(self) -> Dict[str, Any]:
        """Return the mass/summary-mode additions to a wire job, or `{}` in rows mode.

        Shared by mass and summary mode so `run_capture_batches` and the plugin's `_read_job`
        cannot drift. The unguarded `int()` and `list()` conversions ensure a malformed
        non-rows job fails on the client rather than after a serve has started.

        Returns:
            `{}` when `mode == "rows"`; otherwise `mode`, `query_start`, and `classes` as a
            JSON-serializable list.

        Raises:
            TypeError: If a non-rows job has `query_start` or `classes` set to `None`.
        """
        if self.mode == "rows":
            return {}
        return {
            "mode": self.mode,
            "query_start": int(self.query_start),  # type: ignore[arg-type]
            "classes": list(self.classes),  # type: ignore[arg-type]
        }


def _longest_whitespace_run(text: str) -> Tuple[int, int]:
    """Return `(start, length)` of the longest whitespace run in `text`.

    Ties break to the leftmost run (strict `>`) so pad labels stay deterministic across
    tokenizers. Returns `(0, 0)` when `text` contains no whitespace. Time O(len(text)),
    space O(1).
    """
    best_start, best_len = 0, 0
    i, n = 0, len(text)
    while i < n:
        if not text[i].isspace():
            i += 1
            continue
        j = i
        while j + 1 < n and text[j + 1].isspace():
            j += 1
        if j - i + 1 > best_len:  # strict: the leftmost of equal runs is kept
            best_start, best_len = i, j - i + 1
        i = j + 1
    return best_start, best_len


def token_classes(
    prompt_token_ids: Sequence[int],
    completion_token_ids: Sequence[int],
    decode_tokens: Callable[[Sequence[int]], Sequence[str]],
    *,
    pad_span: Optional[Tuple[int, int]] = None,
    pad_spans: Optional[Sequence[Tuple[int, int]]] = None,
    answer_start: Optional[int] = None,
) -> List[int]:
    """Label every token of `prompt + completion` with its mass-mode class.

    Classes per token (four key classes `0..3`, plus optional `ANSWER_CLASS` = 4):

    * `0`: prompt token with at least one non-whitespace character (e.g. `" answer"`).
    * `1`: prompt pad token. Without `pad_span`/`pad_spans`, a whitespace-only piece inside
      the prompt's longest whitespace run when that run is at least `MIN_PAD_RUN_CHARS`
      characters long (a whitespace-only token cannot straddle a maximal run boundary). With
      `pad_span` or `pad_spans`, a non-empty piece whose range lies entirely inside the span
      or union of spans; a token straddling a boundary takes class `0` or `2`.
    * `2`: other prompt whitespace-only piece or empty piece (such as chat-template specials).
    * `3`: completion token, not decoded.
    * `4` (`ANSWER_CLASS`, only with `answer_start`): completion token at index
      `answer_start` or later. Counted as class `3` in key statistics and summed apart.

    Pure and makes one `decode_tokens` call. Time O(len(prompt text)), plus
    O(S log S + len(prompt) log S) for `S` spans in `pad_spans`; space O(len(prompt) + S).

    Args:
        prompt_token_ids: Exact prompt token ids, in order. May be empty.
        completion_token_ids: Exact completion token ids; only their count is used.
        decode_tokens: Returns one decoded piece per input id in the same order. Pieces are
            concatenated to recover the prompt text and cumulative lengths give `[start, end)`
            character spans.
        pad_span: Optional half-open `[start, end)` pad range in the decoded prompt text,
            replacing the whitespace-run rule. Empty span labels nothing. Must satisfy
            `0 <= start <= end <= len(prompt text)`. Mutually exclusive with `pad_spans`.
        pad_spans: Optional sequence of half-open ranges in the same coordinates, in any order;
            may touch or overlap. Replaces the whitespace-run rule and classifies tokens inside
            their union. Empty sequence labels nothing. Mutually exclusive with `pad_span`.
        answer_start: Optional index into `completion_token_ids` of the first answer token
            (`answer_start ..` get class `4`). Must satisfy
            `0 <= answer_start <= len(completion_token_ids)`.

    Returns:
        Class labels of length `len(prompt_token_ids) + len(completion_token_ids)`, in `0..3`
        (or `0..4` with `answer_start`).

    Raises:
        ValueError: If `decode_tokens` returns the wrong number of pieces, both `pad_span` and
            `pad_spans` are provided, any span violates `0 <= start <= end <= len(prompt text)`,
            or `answer_start` is outside `0..len(completion_token_ids)`.

    Examples:
        >>> table = {0: "", 1: "Hi", 2: ".", 3: " " * 40, 9: " ok"}
        >>> token_classes([0, 1, 2, 3], [9], lambda ids: [table[i] for i in ids])
        [2, 0, 0, 1, 3]
        >>> pieces = {1: "ab", 2: " ", 3: "cd"}
        >>> token_classes([1, 2, 3], [], lambda ids: [pieces[i] for i in ids], pad_span=(2, 3))
        [0, 1, 0]
        >>> lines = {1: "a\\n", 2: "pad\\n", 3: "b\\n", 4: "pad\\n"}
        >>> token_classes([1, 2, 3, 4], [], lambda ids: [lines[i] for i in ids], pad_spans=[(2, 6), (8, 12)])
        [0, 1, 0, 1]
    """
    if pad_span is not None and pad_spans is not None:
        raise ValueError("pass pad_span or pad_spans, not both")
    n_completion = len(completion_token_ids)
    if answer_start is not None and not 0 <= answer_start <= n_completion:
        raise ValueError(
            f"answer_start {answer_start} must satisfy 0 <= answer_start <= {n_completion} "
            "(the number of completion tokens)"
        )
    prompt_ids = list(prompt_token_ids)
    pieces = list(decode_tokens(prompt_ids))
    if len(pieces) != len(prompt_ids):
        raise ValueError(
            f"decode_tokens returned {len(pieces)} pieces for {len(prompt_ids)} prompt ids; "
            "token classes need one piece per token"
        )

    # Phase 1: prompt text plus each token's character span, from the
    # cumulative piece lengths (the decoder is lossless per token, so the
    # concatenation IS the prompt text the model saw).
    spans: List[Tuple[int, int]] = []
    cursor = 0
    for piece in pieces:
        spans.append((cursor, cursor + len(piece)))
        cursor += len(piece)
    text = "".join(pieces)

    # Phase 2: the span that may hold pad tokens. A caller-given span replaces the
    # rule; otherwise it is the longest whitespace run, and below the floor there
    # is no pad at all (every whitespace token falls to class 2).
    if pad_span is not None:
        if not 0 <= pad_span[0] <= pad_span[1] <= len(text):
            raise ValueError(
                f"pad_span {tuple(pad_span)} must satisfy 0 <= start <= end <= {len(text)} "
                "(the length of the prompt text)"
            )
        pad_start, pad_end = int(pad_span[0]), int(pad_span[1])
        union: List[Tuple[int, int]] = [(pad_start, pad_end)] if pad_start < pad_end else []
    elif pad_spans is not None:
        union = _union_of_spans(pad_spans, len(text))
    else:
        run_start, run_len = _longest_whitespace_run(text)
        union = [(run_start, run_start + run_len)] if run_len >= MIN_PAD_RUN_CHARS else []

    # Phase 3: classify the prompt, then append the completion wholesale. By rule
    # only whitespace-only pieces may be pad; by construction the span decides.
    by_construction = pad_span is not None or pad_spans is not None
    classes: List[int] = []
    for piece, (start, end) in zip(pieces, spans):
        whitespace_only = bool(piece) and all(ch.isspace() for ch in piece)
        in_span = _inside_union(union, start, end)
        if piece and in_span and (whitespace_only or by_construction):
            classes.append(1)
        elif whitespace_only or not piece:
            classes.append(2)
        else:
            classes.append(0)
    if answer_start is None:
        classes.extend([3] * n_completion)
    else:
        classes.extend([3] * answer_start + [ANSWER_CLASS] * (n_completion - answer_start))
    return classes


def _union_of_spans(pad_spans: Sequence[Tuple[int, int]], text_len: int) -> List[Tuple[int, int]]:
    """Return sorted, disjoint, non-touching `[start, end)` ranges for `pad_spans`.

    Drops empty spans and merges touching spans (`a_end == b_start`) so a token crossing their
    shared edge lies inside one range.

    Raises:
        ValueError: If any span violates `0 <= start <= end <= text_len`.
    """
    ordered: List[Tuple[int, int]] = []
    for item in pad_spans:
        start, end = int(item[0]), int(item[1])
        if not 0 <= start <= end <= text_len:
            raise ValueError(
                f"pad_spans element {tuple(item)} must satisfy 0 <= start <= end <= {text_len} "
                "(the length of the prompt text)"
            )
        if start < end:
            ordered.append((start, end))
    ordered.sort()
    union: List[Tuple[int, int]] = []
    for start, end in ordered:
        if union and start <= union[-1][1]:
            union[-1] = (union[-1][0], max(union[-1][1], end))
        else:
            union.append((start, end))
    return union


def _inside_union(union: Sequence[Tuple[int, int]], start: int, end: int) -> bool:
    """Return whether `[start, end)` lies inside one range of the sorted, disjoint `union`."""
    lo, hi = 0, len(union)
    while lo < hi:
        mid = (lo + hi) // 2
        if union[mid][0] <= start:
            lo = mid + 1
        else:
            hi = mid
    return lo > 0 and end <= union[lo - 1][1]


def mass_gate_positions(query_start: int, n_completion: int) -> Tuple[int, ...]:
    """Return completion positions whose full rows a mass job still captures.

    Selects the last token plus `MASS_GATE_FRACTIONS` (1/3 and 2/3) of the completion, keeping
    the `rows @ V` self-consistency gate cheap while probing across long generations.

    Args:
        query_start: First completion index (`len(prompt_token_ids)`).
        n_completion: Number of completion tokens; must be at least 1.

    Returns:
        Deduplicated, ascending positions in `query_start .. query_start + n_completion - 1`.
        Short completions collapse duplicates and yield fewer than three positions.

    Raises:
        ValueError: If `n_completion < 1`.

    Examples:
        >>> mass_gate_positions(10, 9)
        (13, 16, 18)
        >>> mass_gate_positions(10, 1)
        (10,)
    """
    if n_completion < 1:
        raise ValueError(f"n_completion must be >= 1, got {n_completion}")
    last = query_start + n_completion - 1
    # Floor division keeps every fraction inside the completion: for every
    # C >= 1 the largest offset, 2C // 3, is at most C - 1.
    fractions = (query_start + (num * n_completion) // den for num, den in MASS_GATE_FRACTIONS)
    return tuple(sorted({last, *fractions}))


def mass_job(
    job_id: str,
    prompt_token_ids: Sequence[int],
    completion_token_ids: Sequence[int],
    classes: Sequence[int],
    key: str,
    *,
    mode: str = "mass",
) -> Job:
    """Build a validated mass- or summary-mode `Job` from a sequence and its key classes.

    Runs the same checks as the plugin's `_read_job` so malformed jobs fail on the client
    before a serve starts. `positions` comes from `mass_gate_positions` and `query_start` is
    `len(prompt_token_ids)`.

    Args:
        job_id: Unique id matching `^[A-Za-z0-9._=+-]+$`. Doubles as the done-file stem
            (`<job_id>.r<rank>.json`) and the agent's results key.
        prompt_token_ids: Exact prompt ids; may be empty.
        completion_token_ids: Exact completion ids; must be non-empty.
        classes: One class per token of `prompt + completion` (`token_classes`): prompt in
            `0..2`, completion `3` optionally followed by answer tokens `4`.
        key: Bucket key stem for the job's `.npz`; must end in `.npz`.
        mode: `"mass"` or `"summary"`. `"rows"` is rejected.

    Returns:
        Frozen `Job` with tuple token-id and class sequences.

    Raises:
        ValueError: If `mode` is not `"mass"` or `"summary"`, `job_id` has disallowed
            characters, `key` does not end in `.npz`, `completion_token_ids` is empty,
            `len(classes)` mismatches the sequence length, a class is outside
            `0..ANSWER_CLASS`, a prompt token has class `3` or `4`, a completion token has a
            class other than `3` or `4`, or a class-`3` token follows a class-`4` token.

    Examples:
        >>> job = mass_job("q0", [5, 6], [7, 8, 9], [0, 2, 3, 3, 3], "p/q0.npz")
        >>> job.query_start, job.positions, job.n_tokens
        (2, (3, 4), 5)
    """
    if mode not in ("mass", "summary"):
        raise ValueError(f"mode must be 'mass' or 'summary', got {mode!r}")
    if not _JOB_ID_RE.match(job_id):
        raise ValueError(f"job_id {job_id!r} must match {_JOB_ID_RE.pattern}")
    if not key.endswith(".npz"):
        raise ValueError(f"key {key!r} must end in '.npz'")
    prompt = tuple(int(t) for t in prompt_token_ids)
    completion = tuple(int(t) for t in completion_token_ids)
    if not completion:
        raise ValueError(f"job {job_id}: empty completion; a mass job needs a response row to capture")
    cls = tuple(int(c) for c in classes)
    n_tokens = len(prompt) + len(completion)
    if len(cls) != n_tokens:
        raise ValueError(f"job {job_id}: {len(cls)} classes for {n_tokens} tokens")
    bad = sorted({c for c in cls if not 0 <= c <= ANSWER_CLASS})
    if bad:
        raise ValueError(f"job {job_id}: classes {bad} outside 0..{ANSWER_CLASS}")
    # Classes 3 and 4 are exactly "completion token" in the contract: a prompt token
    # carrying one would be reduced as a response key, and a completion token
    # without one would be mislabelled in the uniform baseline.
    if any(c in (3, ANSWER_CLASS) for c in cls[: len(prompt)]):
        raise ValueError(f"job {job_id}: a prompt token has class 3 or 4 (reserved for completion tokens)")
    tail = cls[len(prompt):]
    if any(c not in (3, ANSWER_CLASS) for c in tail):
        raise ValueError(f"job {job_id}: a completion token has a class other than 3 or 4")
    # The answer is the end of the completion: once a token is class 4, every later one is.
    if ANSWER_CLASS in tail and 3 in tail[tail.index(ANSWER_CLASS):]:
        raise ValueError(f"job {job_id}: a class-3 completion token follows a class-4 one")
    return Job(
        job_id=job_id,
        prompt_token_ids=prompt,
        completion_token_ids=completion,
        positions=mass_gate_positions(len(prompt), len(completion)),
        key=key,
        mode=mode,
        query_start=len(prompt),
        classes=cls,
    )


def rank_keys(key: str, rank: int) -> Tuple[str, str]:
    """Return one tensor-parallel rank's `(.npz, .json)` keys for a job stem.

    Each rank holds its own slice of heads and uploads `<stem>.r<rank>.npz` and
    `<stem>.r<rank>.json`.

    Args:
        key: Job `.npz` stem key (`Job.key`).
        rank: Tensor-parallel rank in `0 .. tp - 1`.

    Examples:
        >>> rank_keys("p/attn/i--ts/q3.npz", 1)
        ('p/attn/i--ts/q3.r1.npz', 'p/attn/i--ts/q3.r1.json')
    """
    stem = key[: -len(".npz")]
    return f"{stem}.r{rank}.npz", f"{stem}.r{rank}.json"


def presign_put(client: Any, bucket: str, key: str, content_type: str, ttl_s: int) -> str:
    """Return a presigned PUT URL for `key` in `bucket` that refuses to overwrite.

    Signs `Content-Type` and `If-None-Match: *`, so S3 rejects uploads with a different type
    or header and returns 412 when the key already exists.

    Args:
        client: boto3 S3 client built with SigV4 (`Config(signature_version="s3v4")`). SigV2
            silently drops `IfNoneMatch`, allowing overwrites. The URL dies with the signing
            credentials.
        bucket: Destination bucket name.
        key: Destination object key.
        content_type: Required `Content-Type` header for the upload.
        ttl_s: URL lifetime in seconds.

    Returns:
        Presigned URL whose `X-Amz-SignedHeaders` includes `if-none-match`.

    Raises:
        ValueError: If the minted URL does not sign `if-none-match`.
    """
    url = client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": bucket,
            "Key": key,
            "ContentType": content_type,
            "IfNoneMatch": "*",
        },
        ExpiresIn=ttl_s,
    )
    # Check the URL itself, not the client's config: a client of any type is
    # accepted, and only the minted URL shows whether the header got signed.
    signed = parse_qs(urlsplit(url).query).get("X-Amz-SignedHeaders", [""])[0]
    if "if-none-match" not in signed.split(";"):
        raise ValueError(
            "presigned PUT URL does not sign If-None-Match, so it could replace an "
            "existing object; build the S3 client with "
            'botocore.config.Config(signature_version="s3v4")'
        )
    return url


def _check_url_ttl(url_ttl_s: int, batch_timeout_s: int) -> None:
    """Raise `ValueError` unless `url_ttl_s` strictly exceeds `batch_timeout_s`.

    URLs are minted right before a batch, so a batch running longer than their lifetime would
    upload into 403s.
    """
    if url_ttl_s <= batch_timeout_s:
        raise ValueError(
            f"url_ttl_s={url_ttl_s} must exceed batch_timeout_s={batch_timeout_s}: a batch "
            "that outlives its presigned URLs uploads into 403s"
        )


def _check_rows_arrays(arrays: Any, job: Job) -> None:
    """Raise unless a sampled rows-mode `.npz` matches `job`.

    The plugin stores `[L, P, H_local, T]` (not the HF replay path's `(L, H, P, T)`), with a
    per-rank local head axis, so only rank count, sequence length, and `positions` are checked.

    Args:
        arrays: Loaded `NpzFile` mapping.
        job: Job those arrays claim to answer.

    Raises:
        ValueError: If `rows` is not 4-D, its last axis differs from `job.n_tokens`, or stored
            `positions` differ from `job.positions`.
        KeyError: If `rows` or `positions` is absent (e.g. a mass-mode upload checked as rows).
    """
    rows = arrays["rows"]
    if rows.ndim != 4:
        raise ValueError(f"rows.ndim {rows.ndim} != 4 (expected [L, P, H_local, T])")
    if rows.shape[-1] != job.n_tokens:
        raise ValueError(f"rows last axis {rows.shape[-1]} != n_tokens {job.n_tokens}")
    if list(arrays["positions"]) != list(job.positions):
        raise ValueError("stored positions differ from the job's")


def _check_mass_arrays(arrays: Any, job: Job) -> None:
    """Raise unless a sampled mass-mode `.npz` matches `job`.

    Checks `mass` is `[L, P, H_local, N_TOKEN_CLASSES]` with `P = n_tokens - query_start`,
    `entropy` matches `mass.shape[:3]`, and `classes` covers every token so the uniform
    baseline `n_c(p) / (p + 1)` is computable offline. `positions` is not checked: in mass
    mode those are only self-consistency gate probes, not the query index.

    Args:
        arrays: Loaded `NpzFile` mapping.
        job: Job those arrays claim to answer; must carry `query_start`.

    Raises:
        ValueError: If `job.query_start` is `None` or any shape check fails.
        KeyError: If `mass`, `entropy`, or `classes` is absent (e.g. a rows-mode upload).
    """
    if job.query_start is None:
        raise ValueError(f"job {job.job_id} has no query_start; it is not a mass job")
    mass = arrays["mass"]
    expected_p = job.n_tokens - int(job.query_start)
    if mass.ndim != 4:
        raise ValueError(f"mass.ndim {mass.ndim} != 4 (expected [L, P, H_local, C])")
    if mass.shape[1] != expected_p:
        raise ValueError(
            f"mass query axis {mass.shape[1]} != n_tokens - query_start "
            f"({job.n_tokens} - {job.query_start} = {expected_p})"
        )
    if mass.shape[-1] != N_TOKEN_CLASSES:
        raise ValueError(f"mass class axis {mass.shape[-1]} != {N_TOKEN_CLASSES}")
    entropy = arrays["entropy"]
    if entropy.shape != mass.shape[:3]:
        raise ValueError(f"entropy shape {entropy.shape} != mass[L, P, H] {mass.shape[:3]}")
    classes = arrays["classes"]
    if len(classes) != job.n_tokens:
        raise ValueError(f"classes covers {len(classes)} of {job.n_tokens} tokens")


def _check_summary_arrays(arrays: Any, job: Job) -> None:
    """Raise unless a sampled summary-mode `.npz` matches `job`.

    Checks `rows == n_tokens - query_start`, `sum_entropy` has shape `[L, H_local]`, every
    other per-(layer, head) entry of `SUMMARY_ARRAYS` matches it (`sum_mass` adds a trailing
    `N_TOKEN_CLASSES` axis), and `classes` covers every token. When 0-d `capture_version` is
    `>= 4` (absent defaults to `3`), every `SUMMARY_V4_ARRAYS` entry must be present with
    shape `[L, H_local] + tail` alongside a 0-d `rows_answer` in `0..rows`; older files are
    checked for those keys only if present. `positions` is not checked.

    Args:
        arrays: Loaded `NpzFile` mapping.
        job: Job those arrays claim to answer; must carry `query_start`.

    Raises:
        ValueError: If `job.query_start` is `None`, any `rows`, `rows_answer`, or shape check
            fails, or a version-4+ npz lacks a `SUMMARY_V4_ARRAYS` entry or `rows_answer`.
        KeyError: If any `SUMMARY_ARRAYS` entry or `classes` is absent (e.g. a mass-mode
            upload).
    """
    if job.query_start is None:
        raise ValueError(f"job {job.job_id} has no query_start; it is not a summary job")
    expected_p = job.n_tokens - int(job.query_start)
    rows = int(arrays["rows"])
    if rows != expected_p:
        raise ValueError(
            f"rows {rows} != n_tokens - query_start "
            f"({job.n_tokens} - {job.query_start} = {expected_p})"
        )
    shape = arrays["sum_entropy"].shape
    if len(shape) != 2:
        raise ValueError(f"sum_entropy.ndim {len(shape)} != 2 (expected [L, H_local])")
    for name in SUMMARY_ARRAYS:
        if name in ("rows", "sum_entropy"):
            continue
        got = arrays[name].shape
        want = shape + (N_TOKEN_CLASSES,) if name == "sum_mass" else shape
        if got != want:
            raise ValueError(f"{name} shape {got} != {want}")
    files = set(getattr(arrays, "files", None) or arrays)
    version = int(arrays["capture_version"]) if "capture_version" in files else 3
    for name, tail in SUMMARY_V4_ARRAYS.items():
        if name in files:
            got = arrays[name].shape
            if got != shape + tail:
                raise ValueError(f"{name} shape {got} != {shape + tail}")
        elif version >= 4:
            raise ValueError(f"capture_version {version} npz has no {name}")
    if "rows_answer" in files:
        rows_answer = arrays["rows_answer"]
        if rows_answer.shape != () or not 0 <= int(rows_answer) <= rows:
            raise ValueError(f"rows_answer {rows_answer.tolist()!r} is not a count in 0..rows={rows}")
    elif version >= 4:
        raise ValueError(f"capture_version {version} npz has no rows_answer")
    classes = arrays["classes"]
    if len(classes) != job.n_tokens:
        raise ValueError(f"classes covers {len(classes)} of {job.n_tokens} tokens")


def verify_capture_uploads(
    client: Any,
    bucket: str,
    jobs: Sequence[Job],
    tp: int,
    *,
    sample: int = 1,
    mode: str = "rows",
) -> Tuple[List[str], List[str]]:
    """HEAD every rank's objects and shape-check a sample of the captured arrays.

    Every rank of every job is HEADed against the size its meta claims and checked against
    `job.n_tokens`; for the first `sample` jobs, rank 0's `.npz` is downloaded and validated
    according to `mode`. A job passes only when all `tp` ranks pass, since analysis
    concatenates ranks along the head axis.

    Makes one HEAD and one meta GET per job per rank, plus `sample` `.npz` downloads.
    Read-only. When a rank's meta has `npz_put == "existing"` (from a fill run completing an
    earlier stem), `ContentLength == meta["bytes"]` is skipped because `meta["bytes"]` is the
    size built by the new run; HEAD existence, `n_tokens`, and sampled array checks still run.

    Args:
        client: boto3 S3 client with `head_object` and `get_object`.
        bucket: Bucket holding the uploads.
        jobs: Jobs reported as captured (`Job.key` is the stem; objects are
            `rank_keys(key, rank)`). Mass and summary modes measure query axes against
            `query_start`.
        tp: Tensor-parallel degree (ranks uploaded per job).
        sample: Number of leading jobs whose rank-0 array is downloaded and inspected.
        mode: Expected array layout (`"rows"`, `"mass"`, or `"summary"`). Passing the wrong
            mode fails every sampled job.

    Returns:
        `(verified_ids, failed_ids)` from `Job.job_id`, each in input order. Per-job failures
        (including missing keys inside the `.npz`) are logged, never raised.

    Raises:
        ValueError: If `mode` is not in `CAPTURE_MODES`.
    """
    import numpy as np

    _check_mode(mode)
    ok: List[str] = []
    bad: List[str] = []
    for n, job in enumerate(jobs):
        try:
            # Phase 1: every rank must exist and agree with its own meta.
            for rank in range(tp):
                npz_key, meta_key = rank_keys(job.key, rank)
                head = client.head_object(Bucket=bucket, Key=npz_key)
                meta = json.loads(
                    client.get_object(Bucket=bucket, Key=meta_key)["Body"].read().decode()
                )
                # ``bytes`` / ``n_tokens`` are the PLUGIN's meta key names; the
                # HF replay path writes ``npz_bytes`` / ``shape`` instead.
                # Design: skip ONLY the size comparison for a stored-earlier
                # npz (see the docstring); skipping the whole rank would also
                # drop the n_tokens check, which is still meaningful.
                if meta.get("npz_put") != "existing" and int(head["ContentLength"]) != int(meta["bytes"]):
                    raise ValueError(
                        f"rank {rank} size {head['ContentLength']} != meta bytes {meta['bytes']}"
                    )
                if int(meta["n_tokens"]) != job.n_tokens:
                    raise ValueError(
                        f"rank {rank} meta n_tokens {meta['n_tokens']} != job's {job.n_tokens}"
                    )
            # Phase 2: for the sampled jobs, open rank 0's array itself.
            if n < sample:
                npz_key, _ = rank_keys(job.key, 0)
                body = client.get_object(Bucket=bucket, Key=npz_key)["Body"].read()
                arrays = np.load(io.BytesIO(body))
                if mode == "mass":
                    _check_mass_arrays(arrays, job)
                elif mode == "summary":
                    _check_summary_arrays(arrays, job)
                else:
                    _check_rows_arrays(arrays, job)
            ok.append(job.job_id)
        except Exception as exc:  # noqa: BLE001 -- every failure is reported, none hidden
            logging.warning(f"attention: {job.key} failed capture verification: {exc!r}")
            bad.append(job.job_id)
    return ok, bad


def _capture_rank_records(entry: Any) -> Dict[str, Mapping[str, Any]]:
    """Return per-rank done-file bodies from one `status["attn"]["results"]` entry.

    Drops the agent's top-level `"error"` key and non-mapping values; returns `{}` if `entry`
    is not a mapping.
    """
    if not isinstance(entry, Mapping):
        return {}
    return {k: v for k, v in entry.items() if k != "error" and isinstance(v, Mapping)}


def capture_job_failure(entry: Any, tp: int) -> Optional[str]:
    """Return why a reported job failed, or `None` when every rank succeeded.

    Analysis concatenates ranks along the head axis, so any missing or failing rank invalidates
    the job.

    Args:
        entry: Job entry from `status["attn"]["results"]`, or `None` if unreported.
        tp: Tensor-parallel degree (ranks that must report).

    Returns:
        Human-readable failure reason, or `None` if all ranks succeeded.
    """
    if entry is None:
        return "the box never reported the job"
    if isinstance(entry, Mapping) and "error" in entry:
        # The agent's shape for a job whose prefill (or done-file wait) raised.
        return f"the agent reported an error: {entry['error']!r}"
    ranks = _capture_rank_records(entry)
    missing = [str(r) for r in range(tp) if str(r) not in ranks]
    if missing:
        return f"ranks {missing} of {tp} did not report"
    failed = sorted(r for r, rec in ranks.items() if not rec.get("ok"))
    if failed:
        reasons = "; ".join(f"r{r}: {ranks[r].get('error')!r}" for r in failed)
        return f"ranks {failed} reported ok=false ({reasons})"
    return None


def _poll_attn(
    ec2: Any,
    state: Dict[str, Any],
    *,
    poll_s: int,
    timeout_s: int,
    label: str,
) -> Dict[str, Any]:
    """Poll `/status["attn"]` until `running` is false and return the final status block.

    The agent sets `running` synchronously before replying to `attn_start`, so no startup
    grace period is needed.

    Args:
        ec2: Provider object with `attn_status(state)`.
        state: Provisioned-instance state.
        poll_s: Seconds between polls. Each poll updates the box's `last_active`, so keep this
            well under the idle watchdog window.
        timeout_s: Batch ceiling in seconds, measured on `time.monotonic()`.
        label: Batch description included in the timeout message.

    Returns:
        Final `attn` status block with `running` false.

    Raises:
        TimeoutError: If `timeout_s` elapses while the batch is still running.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        status = ec2.attn_status(state)
        if not status.get("running"):
            return status
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"attention capture batch ({label}) did not finish within {timeout_s}s"
            )
        time.sleep(poll_s)


def job_keys_present(client: Any, bucket: str, job: Job) -> List[str]:
    """Return every key already in `bucket` that belongs to `job`.

    Lists prefix `<stem>.` (dot included, so `q3.` never matches `q30.r0.npz`), including
    leftovers from other `tp` degrees. Follows `ContinuationToken` while `IsTruncated`.
    Read-only.

    Args:
        client: boto3 S3 client (`list_objects_v2` only).
        bucket: Bucket to list.
        job: Job whose `.npz` stem is listed.

    Returns:
        Existing keys in listing order, or `[]` if none exist.
    """
    prefix = job.key[: -len(".npz")] + "."
    found: List[str] = []
    token: Optional[str] = None
    while True:
        kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
        if token is not None:
            kwargs["ContinuationToken"] = token
        listing = client.list_objects_v2(**kwargs)
        found.extend(o["Key"] for o in listing.get("Contents") or [])
        if not listing.get("IsTruncated"):
            return found
        token = listing["NextContinuationToken"]


def fill_refusal(
    client: Any,
    bucket: str,
    job: Job,
    tp: int,
    mode: str,
    present: Sequence[str],
) -> Optional[str]:
    """Return why a stem holding `present` must not be completed, or `None` if compatible.

    Used by `run_capture_batches(fill=True)` to guard completing a partial stem from an
    earlier run. Checks in order:

    1. Any key outside `rank_keys(job.key, rank)` for ranks `0 .. tp - 1` (`unexpected`).
    2. No `.json` meta among the expected present keys (`meta`).
    3. The lowest-rank present meta is not valid JSON or not a JSON object (`meta`).
    4. That meta's `mode` differs from `mode` (absent means `"mass"`), its `capture_version`
       differs from `CAPTURE_VERSIONS[mode]` (absent means `1`), or its `tp` differs from `tp`
       (absent is refused).

    Reads only the lowest-rank present meta object. Read-only. Every refusal starts with
    `"fill refused: "`.

    Args:
        client: boto3 S3 client (`get_object` only).
        bucket: Bucket holding the stem.
        job: Job to complete (`job.key` names the stem).
        tp: Tensor-parallel degree of this run (at least 1).
        mode: Capture mode, one of `CAPTURE_MODES`.
        present: Existing keys under the stem (e.g. from `job_keys_present`). An empty
            sequence is refused as having no meta.

    Returns:
        Refusal reason, or `None` when the stem may be completed.

    Raises:
        ValueError: If `mode` is not in `CAPTURE_MODES`.
    """
    _check_mode(mode)
    # Design: the expected set is built from rank_keys, the one place that
    # knows the object names, so this check cannot drift from the uploader.
    expected = {rank: rank_keys(job.key, rank) for rank in range(tp)}
    expected_keys = {key for pair in expected.values() for key in pair}
    unexpected = sorted(k for k in present if k not in expected_keys)
    if unexpected:
        return (
            f"fill refused: unexpected key(s) {unexpected} outside ranks 0..{tp - 1} "
            "(a capture with another tensor-parallel degree)"
        )
    present_set = set(present)
    meta_key = next(
        (expected[rank][1] for rank in range(tp) if expected[rank][1] in present_set), None
    )
    if meta_key is None:
        return "fill refused: no meta (.json) among the existing objects, so the capture mode cannot be read"
    try:
        meta = json.loads(client.get_object(Bucket=bucket, Key=meta_key)["Body"].read().decode())
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError are both ValueErrors
        return f"fill refused: meta {meta_key} is not valid JSON ({exc})"
    if not isinstance(meta, dict):
        return f"fill refused: meta {meta_key} is not a JSON object"
    stored_mode = meta.get("mode", "mass")
    if stored_mode != mode:
        return f"fill refused: mode of the existing capture is {stored_mode!r}, this run is {mode!r}"
    stored_version = meta.get("capture_version", 1)
    if stored_version != CAPTURE_VERSIONS[mode]:
        return (
            f"fill refused: capture_version of the existing capture is {stored_version!r}, "
            f"this run writes {CAPTURE_VERSIONS[mode]}"
        )
    if meta.get("tp") != tp:
        return f"fill refused: tp of the existing capture is {meta.get('tp')!r}, this run is {tp}"
    return None


def _engine_gone_error(entry: Any) -> Optional[str]:
    """Return the top-level `"error"` if it matches `ENGINE_GONE_MARKERS`, else `None`.

    Ignores per-rank errors inside rank records.
    """
    if not isinstance(entry, Mapping):
        return None
    error = entry.get("error")
    if isinstance(error, str) and any(marker in error for marker in ENGINE_GONE_MARKERS):
        return error
    return None


def _trailing_engine_errors(
    sent: Mapping[str, Job], results: Mapping[str, Any]
) -> List[Tuple[str, str]]:
    """Return `(job_id, error)` for the longest suffix of `sent` with engine-gone errors.

    Walks `sent` in send order rather than `results`, which omits unreported jobs.

    Args:
        sent: Batch jobs in send order (the order of the `/attn` lines).
        results: Agent results mapping.

    Returns:
        Matching trailing run in send order, or `[]` if the last sent job lacks an
        engine-gone error (including when unreported).
    """
    run: List[Tuple[str, str]] = []
    for job_id in reversed(list(sent)):
        error = _engine_gone_error(results.get(job_id))
        if error is None:
            break
        run.append((job_id, error))
    run.reverse()
    return run


@dataclass
class CaptureResult:
    """Outcome of `run_capture_batches`, keyed by `Job.job_id`.

    Every job id lands in exactly one of `verified`, `failed`, `skipped_existing`, and
    `not_sent`.
    """

    #: Jobs that passed both gates (the box's report and the upload check).
    verified: List[str] = field(default_factory=list)
    #: job_id -> why the job failed. Includes jobs that fill mode refused to
    #: complete (never sent) and jobs the agent attempted while the engine died.
    failed: Dict[str, str] = field(default_factory=dict)
    #: job_id -> the keys already in the bucket; such a job was NOT sent.
    skipped_existing: Dict[str, List[str]] = field(default_factory=dict)
    #: Jobs never handed to the agent because the engine had died in an earlier
    #: batch, in run order. Nothing was listed or presigned for them, so they
    #: can be sent again unchanged on a fresh box.
    not_sent: List[str] = field(default_factory=list)
    #: ``"<job_id>: <error>"`` for the job in flight when the engine died, or
    #: ``None`` when it did not die during this run.
    engine_died: Optional[str] = None
    #: job_id -> rank string -> the box's ``gate_max_rel`` (``None`` if the rank
    #: reported none). Recorded for failed jobs too: a near-miss is told from a
    #: broken capture by this number.
    gates: Dict[str, Dict[str, Optional[float]]] = field(default_factory=dict)


def run_capture_batches(
    ec2: Any,
    state: Dict[str, Any],
    served_model_name: str,
    jobs: Sequence[Job],
    tp: int,
    s3_client_factory: Callable[[], Any],
    bucket: str,
    *,
    mode: str = "mass",
    batch_size: int = DEFAULT_BATCH_SIZE,
    url_ttl_s: int = DEFAULT_URL_TTL_S,
    poll_s: int = DEFAULT_POLL_S,
    batch_timeout_s: int = DEFAULT_BATCH_TIMEOUT_S,
    fill: bool = False,
    on_engine_death: Optional[Callable[[Mapping[str, Any]], None]] = None,
) -> CaptureResult:
    """Send `jobs` to a serving capture box in batches and verify what lands in `bucket`.

    Each batch is one `/attn` call against an already-serving box, ordered longest sequence
    first (stable sort) so an OOM prefill fails before cheaper work. Uses a fresh S3 client
    before each batch (presigning) and after (verification); writes nothing to S3 itself and
    never deletes. Memory is O(batch) token ids on top of `jobs`.

    After each batch, checks the trailing run of engine-gone errors (`ENGINE_GONE_MARKERS`) in
    send order. A non-empty run is corroborated with one `ec2.attn_full_status(state)` call;
    the engine is declared dead if that call raises, `healthy` is not `True`, or `container`
    is not `"running"`. When dead, the first job in the run fails with
    `"engine died during this job: "`, the rest with `"engine already dead: "`, and all later
    batches go to `not_sent` without listing keys or minting URLs. Otherwise every job is
    gated on `capture_job_failure` and then `verify_capture_uploads`.

    Args:
        ec2: Provider object with `attn_start(state, payload)`, `attn_status(state)`, and
            (on trailing engine errors) `attn_full_status(state)`.
        state: Provisioned-instance state, passed to `ec2` unchanged.
        served_model_name: Name the box serves the model under.
        jobs: Jobs to capture (unique ids, each matching `mode`). Not mutated.
        tp: Tensor-parallel degree (ranks uploaded per job); at least 1.
        s3_client_factory: Returns a new SigV4 boto3 S3 client on each call so presigned URLs
            sign `If-None-Match` (`presign_put` raises otherwise).
        bucket: Destination bucket.
        mode: `"mass"`, `"summary"`, or `"rows"`.
        batch_size: Jobs per `/attn` call.
        url_ttl_s: Presigned-URL lifetime in seconds; must exceed `batch_timeout_s`.
        poll_s: `/status` poll interval in seconds.
        batch_timeout_s: Per-batch ceiling in seconds.
        fill: If `True`, complete compatible partial stems instead of skipping them. Checks
            existing keys with `fill_refusal`; refused stems go to `failed` unsent, complete
            stems go to `skipped_existing`, and incomplete stems are sent with presigned URLs
            for every rank (requires `SMOLBENCH_ATTN_FILL=1` on the box so existing objects
            are reported as already stored).
        on_engine_death: Optional hook called once when the engine is declared dead, before
            upload verification, with `ec2.attn_full_status(state)` or an `{"error": ...}`
            dict if the call raised or returned a non-mapping. Exceptions raised by the hook
            are logged and swallowed.

    Returns:
        `CaptureResult` partitioning all job ids across `verified`, `failed`,
        `skipped_existing`, and `not_sent`, with reported `gates` and `engine_died`.

    Raises:
        ValueError: Before touching `ec2` or S3, if `mode` is unknown, `url_ttl_s` does not
            exceed `batch_timeout_s`, `tp` or `batch_size` is below 1, a job id repeats, or a
            job's mode differs from `mode`.
        TimeoutError: If a batch outlives `batch_timeout_s`.
    """
    # Phase 1: argument checks, before anything touches the box or the bucket.
    _check_mode(mode)
    _check_url_ttl(url_ttl_s, batch_timeout_s)
    if tp < 1:
        raise ValueError(f"tp must be >= 1, got {tp}")
    if batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")
    seen: set = set()
    for job in jobs:
        if job.job_id in seen:
            raise ValueError(f"duplicate job id {job.job_id!r}")
        seen.add(job.job_id)
        if job.mode != mode:
            raise ValueError(f"job {job.job_id!r} has mode {job.mode!r}, run is {mode!r}")

    result = CaptureResult()
    # Phase 2: longest first. The sort is stable, so equal lengths keep the
    # caller's order.
    ordered = sorted(jobs, key=lambda j: j.n_tokens, reverse=True)

    for start in range(0, len(ordered), batch_size):
        batch = ordered[start:start + batch_size]
        label = f"jobs {start}..{start + len(batch) - 1} of {len(ordered)}"
        # A fresh client per batch: credentials rotate, and a long run must not
        # sign its later URLs with an expired session. Never reused across batches.
        client = s3_client_factory()

        # Phase 3: append-only skip, then mint URLs for the rest. The skip is
        # decided BEFORE any URL exists: each URL carries If-None-Match: *, so S3
        # answers 412 for a key that already exists, and the pre-check avoids
        # sending a job with any key present at all. Fill mode relaxes this for
        # a stem that is compatible but incomplete: it is sent, and the
        # If-None-Match on every URL still guarantees nothing is replaced.
        sent: Dict[str, Job] = {}
        lines: List[Dict[str, Any]] = []
        for job in batch:
            present = job_keys_present(client, bucket, job)
            if present and fill:
                # Refusals come first: a stem with a stray rank is refused even
                # when every expected object is also there.
                refusal = fill_refusal(client, bucket, job, tp, mode, present)
                if refusal is not None:
                    logging.warning(f"attention: {job.job_id} not sent: {refusal}")
                    result.failed[job.job_id] = refusal
                    continue
                expected_keys = {k for rank in range(tp) for k in rank_keys(job.key, rank)}
                if expected_keys.issubset(present):
                    logging.warning(f"attention: {job.job_id} not sent, all {len(present)} object(s) already exist")
                    result.skipped_existing[job.job_id] = present
                    continue
                logging.warning(
                    f"attention: {job.job_id} has {len(present)} of {len(expected_keys)} "
                    "object(s); sending it to complete the stem"
                )
            elif present:
                logging.warning(f"attention: {job.job_id} not sent, {len(present)} key(s) already exist")
                result.skipped_existing[job.job_id] = present
                continue
            put_urls: List[str] = []
            meta_put_urls: List[str] = []
            for rank in range(tp):
                npz_key, meta_key = rank_keys(job.key, rank)
                put_urls.append(presign_put(client, bucket, npz_key, "application/octet-stream", url_ttl_s))
                meta_put_urls.append(presign_put(client, bucket, meta_key, "application/json", url_ttl_s))
            # The wire id IS the job id: ids are unique across the whole run
            # (checked above), so no address-qualified alias is needed, and the
            # box's done files and the agent's results line up with the caller's
            # ids directly.
            sent[job.job_id] = job
            lines.append({
                "job_id": job.job_id,
                "prompt_token_ids": list(job.prompt_token_ids),
                "completion_token_ids": list(job.completion_token_ids),
                "positions": list(job.positions),
                "put_urls": put_urls,
                "meta_put_urls": meta_put_urls,
                # The agent copies these into ``current.json`` verbatim and the
                # plugin validates them against ``n_tokens``.
                **job.mass_keys(),
            })
        if not lines:
            # Everything in this batch already exists: no ``/attn`` call to pay for.
            continue

        # Phase 4: run the batch on the box.
        ec2.attn_start(state, {"served_model_name": served_model_name, "tp": tp, "jobs": lines})
        status = _poll_attn(ec2, state, poll_s=poll_s, timeout_s=batch_timeout_s, label=label)
        if status.get("error"):
            # The capture thread itself died; every job below will be absent
            # from ``results``, but the cause must not be lost.
            logging.warning(f"attention: capture batch ({label}) reported: {status['error']!r}")
        results = status.get("results") or {}

        # Phase 5a: engine death. Only a non-empty trailing run of engine-gone
        # errors makes ``attn_full_status`` worth asking about (and fakes
        # without it keep working); see the Notes for why a suffix and why the
        # corroboration.
        dead_run: List[Tuple[str, str]] = []
        trailing = _trailing_engine_errors(sent, results)
        if trailing:
            full_status: Mapping[str, Any]
            try:
                reply = ec2.attn_full_status(state)
                full_status = reply if isinstance(reply, Mapping) else {"error": f"unreadable status: {reply!r}"}
                dead = full_status.get("healthy") is not True or full_status.get("container") != "running"
            except Exception as exc:  # noqa: BLE001 -- an unreadable box is treated as a dead one
                full_status = {"error": f"{type(exc).__name__}: {exc}"}
                dead = True
            if dead:
                dead_run = trailing
                first_id, first_error = trailing[0]
                result.engine_died = f"{first_id}: {first_error}"
                logging.warning(f"attention: engine died ({result.engine_died}); no further batch is sent")
                if on_engine_death is not None:
                    try:
                        on_engine_death(full_status)
                    except Exception as exc:  # noqa: BLE001 -- a hook must never lose the result
                        logging.warning(f"attention: on_engine_death hook raised {exc!r}; ignored")
        dead_ids = {job_id for job_id, _ in dead_run}

        # Phase 5, gate 1: what the box itself reported, per rank.
        ok_jobs: List[Job] = []
        for job_id, job in sent.items():
            if job_id in dead_ids:
                # The agent attempted these jobs, so they failed (they are not
                # "not sent"); the first one is the job in flight at the death.
                error = results[job_id]["error"]
                prefix = "engine died during this job: " if job_id == dead_run[0][0] else "engine already dead: "
                result.failed[job_id] = f"{prefix}{error!r}"
                logging.warning(f"attention: {job.key} ({job_id}) failed: {result.failed[job_id]}")
                continue
            entry = results.get(job_id)
            reported = _capture_rank_records(entry)
            if reported:
                # A failed rank's gate number is evidence too.
                result.gates[job_id] = {r: rec.get("gate_max_rel") for r, rec in reported.items()}
            reason = capture_job_failure(entry, tp)
            if reason is None:
                ok_jobs.append(job)
            else:
                logging.warning(f"attention: {job.key} ({job_id}) failed: {reason}")
                result.failed[job_id] = reason

        # Phase 6, gate 2: what actually landed in the bucket. A second fresh
        # client: the batch may have run for hours since the first one was built.
        if ok_jobs:
            verified, failed = verify_capture_uploads(
                s3_client_factory(), bucket, ok_jobs, tp, mode=mode
            )
            result.verified.extend(verified)
            for job_id in failed:
                result.failed[job_id] = "upload verification failed"

        # Phase 7: a dead engine ends the run. Later batches are recorded, not
        # sent: no key listing, no presigned URL, so they can be re-sent as is.
        if dead_run:
            remaining = [j.job_id for j in ordered[start + batch_size:]]
            result.not_sent.extend(remaining)
            logging.warning(
                f"attention: engine dead: {len(dead_run)} job(s) failed in this batch, "
                f"{len(remaining)} job(s) not sent"
            )
            break
    return result
