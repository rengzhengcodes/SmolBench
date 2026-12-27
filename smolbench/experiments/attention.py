"""Client half of attention capture, independent of any results store.

The on-box half is `hosting/payloads/attention_capture_plugin.py.txt`. The wire
contract, `hosting/payloads/ATTENTION_CAPTURE_CONTRACT.md`, defines the capture
modes, the key classes, the stored arrays and fill mode.

`mass_job` builds a validated capture request (`Job`). `run_capture_batches`
sends jobs to the box in batches, waits for each batch (`serving/capture.py`),
and gates each job on both the box's report and the bucket contents
(`verify_capture_uploads`). The box uploads directly to the bucket through
presigned PUT URLs, so it holds no credentials.

Nothing here knows how a caller stores or names its results. The caller supplies
token sequences, keys, an S3 client factory, and any manifest. The bucket is
treated as append-only: this module never writes to it itself and never deletes.

Intentionally omitted: the HF-transformers replay path, building jobs from
stored marks (`answer_positions`, `build_jobs`), and index or resume bookkeeping
tied to one results layout. Their replacement is the caller's manifest plus the
skip of jobs that already have an object (`job_keys_present`).
"""

from __future__ import annotations

import io
import json
import logging
import re
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional

from smolbench.io import objects
from smolbench.serving import capture

#: Per-batch ceiling; a batch's presigned URLs must outlive it.
DEFAULT_BATCH_TIMEOUT_S: int = 6 * 3600
#: Default presigned-URL lifetime: the batch ceiling plus an hour. URLs are
#: minted right before each batch. They also die with the credential that
#: signed them, so a batch must not outlive an STS session either.
DEFAULT_URL_TTL_S: int = DEFAULT_BATCH_TIMEOUT_S + 3600
#: Jobs per ``/attn`` call. Every call carries each job's token ids and its int
#: classes inline as JSON, and the ablations' sequences are at most ~40k tokens,
#: so 16 jobs stay in the tens of MB (the source's 64-job batch assumed the same
#: size per job but amortised a checkpoint load that one serve no longer
#: repeats).
DEFAULT_BATCH_SIZE: int = 16
#: ``/status`` poll cadence; each poll touches the box's ``last_active``, so
#: it must stay well under the idle watchdog's window.
DEFAULT_POLL_S: int = 30

#: The only capture modes the plugin knows (its ``_read_job`` raises on any
#: other value, and a mode absent from the job file means ``"rows"``). No
#: function here builds a rows job (``mass_job`` refuses the mode); sending and
#: verifying accept one.
CAPTURE_MODES: tuple[str, ...] = ("rows", "mass", "summary")
#: The per-(layer, head) arrays every summary npz holds, whatever its version,
#: with their trailing shape after ``[L, H_local]``. The ``sum_*`` arrays are
#: sums of the mass-mode per-row statistics over the response rows and ``n_*``
#: count the rows where the statistic is defined. Per-row values cannot be
#: recovered afterwards.
SUMMARY_V3_ARRAYS: dict[str, tuple[int, ...]] = {
    "sum_entropy": (),
    "sum_prompt_entropy": (),
    "n_prompt_entropy": (),
    "sum_mass": (4,),
    "sum_sink": (),
    "sum_pad_ratio": (),
    "n_pad_ratio": (),
    "sum_m_hp": (),
    "sum_chain_hi": (),
    "sum_chain_lo": (),
}
#: Every array a summary-mode ``.npz`` must hold beyond the geometry arrays it
#: shares with mass mode. ``rows`` is the 0-d response-row count ``P``.
SUMMARY_ARRAYS: tuple[str, ...] = ("rows", *SUMMARY_V3_ARRAYS)
#: The sum over the rows of each prompt key class's part of the prompt entropy.
SUMMARY_BY_CLASS_ARRAY: str = "sum_prompt_entropy_by_class"
#: The other version-4 arrays: the sums over the ANSWER rows only (rows whose
#: own token is class ``ANSWER_CLASS``), with their trailing shape after
#: ``[L, H_local]``.
SUMMARY_ANSWER_ARRAYS: dict[str, tuple[int, ...]] = {
    "sum_prompt_entropy_answer": (),
    "n_prompt_entropy_answer": (),
    "sum_prompt_entropy_by_class_answer": (3,),
    "sum_entropy_answer": (),
    "sum_mass_answer": (4,),
}
#: Every per-(layer, head) array a version-4 summary npz must hold beyond
#: ``SUMMARY_ARRAYS``, with its trailing shape after ``[L, H_local]``; plus the
#: 0-d ``rows_answer``. Kept out of ``SUMMARY_ARRAYS`` on purpose: version-3
#: captures (stored, still valid) lack them, and the consumers of
#: ``SUMMARY_ARRAYS`` treat every name there as required.
SUMMARY_V4_ARRAYS: dict[str, tuple[int, ...]] = {
    SUMMARY_BY_CLASS_ARRAY: (3,),
    **SUMMARY_ANSWER_ARRAYS,
}
#: Number of key classes in mass mode; the plugin's ``N_CLASSES`` and the last
#: axis of its ``mass`` array. Kept as a name so the verification check reads
#: as "the contract's class count", not as a bare 4.
N_TOKEN_CLASSES: int = 4
#: Number of prompt key classes (0, 1, 2; class 3 is the response): the last
#: axis of ``SUMMARY_BY_CLASS_ARRAY`` and the plugin's ``N_PROMPT_CLASSES``.
N_PROMPT_CLASSES: int = 3
#: Label of an answer token: a completion token from the stored response (after
#: the reasoning block). Not a key class: the plugin counts it as class 3 in
#: every key statistic (``mass`` keeps ``N_TOKEN_CLASSES`` columns) and sums the
#: answer rows apart in summary mode (``SUMMARY_ANSWER_ARRAYS``).
ANSWER_CLASS: int = 4
#: Shortest whitespace run (in CHARACTERS) that can be the noise arm's pad.
#: The arm appends ``pad_unit * n`` to the prompt, which is always far longer
#: than this; the floor is what keeps an ordinary indent or a blank line out of
#: the pad class when a mark has no padding at all.
MIN_PAD_RUN_CHARS: int = 32

#: Marker a caller may record in its own capture manifest to say the arrays
#: came from the vLLM-prefill plugin and not from an HF-transformers replay
#: (which stores different layouts under the same sort of key).
CAPTURE_MARKER: str = "vllm-prefill-plugin"

#: Capture-format version each mode's plugin writes into its metas, mirrored
#: from the plugin's ``CAPTURE_VERSION`` (rows, mass) and
#: ``SUMMARY_CAPTURE_VERSION`` (summary; 3 before ``SUMMARY_V4_ARRAYS``).
#: ``fill_refusal`` compares it with the stored meta's, so a version-3 stem is
#: never completed with version-4 objects.
CAPTURE_VERSIONS: dict[str, int] = {"rows": 2, "mass": 2, "summary": 4}

#: A job id doubles as the box's done-file stem (``<job_id>.r<rank>.json``) and
#: as the agent's results key, so it is restricted to characters that are safe
#: in a filename and in a JSON key.
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._=+-]+$")


def _check_mode(mode: str) -> None:
    """Raise `ValueError` unless `mode` is in `CAPTURE_MODES`.

    An unknown mode thus fails on the client instead of in the plugin's
    `_read_job` after a paid serve has started.
    """
    if mode not in CAPTURE_MODES:
        raise ValueError(f"mode must be one of {CAPTURE_MODES}, got {mode!r}")


@dataclass(frozen=True)
class Job:
    """One capture request: a token sequence, its positions and its upload key.

    The positions are its gate or answer positions.
    """

    job_id: str
    prompt_token_ids: tuple[int, ...]
    completion_token_ids: tuple[int, ...]
    #: Indices into ``prompt + completion``: the graded answer's token(s) in
    #: rows mode, the self-consistency GATE positions in mass mode (where the
    #: queries actually reduced are all of ``query_start .. n_tokens - 1``).
    positions: tuple[int, ...]
    #: Bucket key of the ``.npz``, treated as a STEM only: the box writes
    #: ``rank_keys(key, rank)`` per tensor-parallel rank. The key is
    #: mode-independent, so one key stem holds one mode's arrays at a time; the
    #: caller's own manifest is where the mode that wrote them is recorded.
    key: str
    #: The mass fields come LAST and default, so a rows job can be built with
    #: the four leading fields alone.
    mode: str = "rows"
    #: Per-token key class over ``prompt + completion``; mass mode only. See
    #: ``token_classes`` for the four labels.
    classes: Optional[tuple[int, ...]] = None

    @property
    def query_start(self) -> Optional[int]:
        """Return the first completion index, or `None` for a rows job.

        A job without `classes` also has none: no upload can answer it as a mass
        or summary job.
        """
        if self.mode == "rows" or self.classes is None:
            return None
        return len(self.prompt_token_ids)

    @property
    def n_tokens(self) -> int:
        """Return the full sequence length."""
        return len(self.prompt_token_ids) + len(self.completion_token_ids)

    def mass_keys(self) -> dict[str, Any]:
        """Return the mass/summary-mode additions to a wire job.

        Return `{}` in rows mode. Shared by mass and summary mode so
        `run_capture_batches` and the plugin's `_read_job` cannot drift.

        Raises:
            TypeError: If a non-rows job has no `classes`, so that it fails here
                and not on the box.
        """
        if self.mode == "rows":
            return {}
        return {
            "mode": self.mode,
            "query_start": int(self.query_start),  # type: ignore[arg-type]
            "classes": list(self.classes),  # type: ignore[arg-type]
        }


def token_classes(
    prompt_token_ids: Sequence[int],
    completion_token_ids: Sequence[int],
    decode_tokens: Callable[[Sequence[int]], Sequence[str]],
    *,
    pad_span: Optional[tuple[int, int]] = None,
    pad_spans: Optional[Sequence[tuple[int, int]]] = None,
    answer_start: Optional[int] = None,
) -> list[int]:
    """Label every token of `prompt + completion` with its mass-mode class.

    * `0`: prompt token with a non-whitespace character (e.g. `" answer"`).
    * `1`: prompt pad token. With `pad_span` or `pad_spans`, a non-empty piece
      that lies entirely inside the span or the union of spans; a token
      straddling a boundary takes class `0` or `2`. Without them, a
      whitespace-only piece inside the prompt's longest whitespace run when that
      run is at least `MIN_PAD_RUN_CHARS` characters long (a whitespace-only
      token cannot straddle a maximal run boundary).
    * `2`: other prompt whitespace-only piece or empty piece (such as
      chat-template specials).
    * `3`: completion token, not decoded.
    * `4` (`ANSWER_CLASS`): completion token at index `answer_start` or later.

    Pure. Time O(len(prompt text)), plus O(S log S + len(prompt) log S) for `S`
    spans in `pad_spans`; space O(len(prompt) + S).

    Args:
        prompt_token_ids: Exact prompt token ids, in order. May be empty.
        completion_token_ids: Exact completion token ids; only their count is
            used.
        decode_tokens: Returns one decoded piece per input id in the same order;
            joined, the pieces are the prompt text.
        pad_span: Half-open `[start, end)` character range of the decoded prompt
            text, with `0 <= start <= end <= len(prompt text)`. An empty range
            labels nothing.
        pad_spans: Several such ranges in place of `pad_span`, in any order;
            they may touch or overlap. An empty sequence labels nothing.
        answer_start: Index into `completion_token_ids` of the first answer
            token, `0 <= answer_start <= len(completion_token_ids)`.

    Returns:
        One class label per token of `prompt + completion`.

    Raises:
        ValueError: If `decode_tokens` returns the wrong number of pieces, both
            `pad_span` and `pad_spans` are provided, or a span or `answer_start`
            is out of range.

    Examples:
        >>> table = {0: "", 1: "Hi", 2: ".", 3: " " * 40, 9: " ok"}
        >>> token_classes(
        ...     [0, 1, 2, 3], [9], lambda ids: [table[i] for i in ids]
        ... )
        [2, 0, 0, 1, 3]
        >>> pieces = {1: "ab", 2: " ", 3: "cd"}
        >>> token_classes(
        ...     [1, 2, 3],
        ...     [],
        ...     lambda ids: [pieces[i] for i in ids],
        ...     pad_span=(2, 3),
        ... )
        [0, 1, 0]
        >>> lines = {1: "a\\n", 2: "pad\\n", 3: "b\\n", 4: "pad\\n"}
        >>> token_classes(
        ...     [1, 2, 3, 4],
        ...     [],
        ...     lambda ids: [lines[i] for i in ids],
        ...     pad_spans=[(2, 6), (8, 12)],
        ... )
        [0, 1, 0, 1]
    """
    if pad_span is not None and pad_spans is not None:
        raise ValueError("pass pad_span or pad_spans, not both")
    n_completion = len(completion_token_ids)
    if answer_start is not None and not 0 <= answer_start <= n_completion:
        raise ValueError(
            f"answer_start {answer_start} must satisfy "
            f"0 <= answer_start <= {n_completion} "
            "(the number of completion tokens)"
        )
    prompt_ids = list(prompt_token_ids)
    pieces = list(decode_tokens(prompt_ids))
    if len(pieces) != len(prompt_ids):
        raise ValueError(
            f"decode_tokens returned {len(pieces)} pieces for "
            f"{len(prompt_ids)} prompt ids; "
            "token classes need one piece per token"
        )

    # Phase 1: prompt text plus each token's character span, from the
    # cumulative piece lengths (the decoder is lossless per token, so the
    # concatenation IS the prompt text the model saw).
    spans: list[tuple[int, int]] = []
    cursor = 0
    for piece in pieces:
        spans.append((cursor, cursor + len(piece)))
        cursor += len(piece)
    text = "".join(pieces)

    # Phase 2: the span that may hold pad tokens. A caller-given span replaces
    # the rule; otherwise it is the longest whitespace run, and below the floor
    # there is no pad at all (every whitespace token falls to class 2).
    if pad_span is not None:
        if not 0 <= pad_span[0] <= pad_span[1] <= len(text):
            raise ValueError(
                f"pad_span {tuple(pad_span)} must satisfy "
                f"0 <= start <= end <= {len(text)} "
                "(the length of the prompt text)"
            )
        pad_start, pad_end = int(pad_span[0]), int(pad_span[1])
        union: list[tuple[int, int]] = (
            [(pad_start, pad_end)] if pad_start < pad_end else []
        )
    elif pad_spans is not None:
        union = union_of_spans(pad_spans, len(text))
    else:
        # ``max`` keeps the leftmost of equal runs, so the labels do not depend
        # on the tokenizer.
        run = max(
            re.finditer(r"\s+", text), key=lambda m: len(m[0]), default=None
        )
        union = (
            [run.span()]
            if run is not None and len(run[0]) >= MIN_PAD_RUN_CHARS
            else []
        )

    # Phase 3: classify the prompt, then append the completion wholesale. By
    # rule only whitespace-only pieces may be pad; by construction the span
    # decides.
    by_construction = pad_span is not None or pad_spans is not None
    classes: list[int] = []
    for piece, (start, end) in zip(pieces, spans):
        whitespace_only = bool(piece) and all(ch.isspace() for ch in piece)
        at = bisect_right(
            union, start, key=lambda span: span[0]
        )  # union[at - 1] may hold the token
        in_span = at > 0 and end <= union[at - 1][1]
        if piece and in_span and (whitespace_only or by_construction):
            classes.append(1)
        elif whitespace_only or not piece:
            classes.append(2)
        else:
            classes.append(0)
    if answer_start is None:
        classes.extend([3] * n_completion)
    else:
        classes.extend(
            [3] * answer_start + [ANSWER_CLASS] * (n_completion - answer_start)
        )
    return classes


def union_of_spans(
    pad_spans: Sequence[tuple[int, int]], text_len: int
) -> list[tuple[int, int]]:
    """Return sorted, disjoint, non-touching ranges for `pad_spans`.

    The ranges are `[start, end)`. Drops empty spans and merges touching spans
    (`a_end == b_start`) so a token crossing their shared edge lies inside one
    range.

    Raises:
        ValueError: If any span violates `0 <= start <= end <= text_len`.
    """
    ordered: list[tuple[int, int]] = []
    for item in pad_spans:
        start, end = int(item[0]), int(item[1])
        if not 0 <= start <= end <= text_len:
            raise ValueError(
                f"pad_spans element {tuple(item)} must satisfy "
                f"0 <= start <= end <= {text_len} "
                "(the length of the prompt text)"
            )
        if start < end:
            ordered.append((start, end))
    ordered.sort()
    union: list[tuple[int, int]] = []
    for start, end in ordered:
        if union and start <= union[-1][1]:
            union[-1] = (union[-1][0], max(union[-1][1], end))
        else:
            union.append((start, end))
    return union


def mass_gate_positions(query_start: int, n_completion: int) -> tuple[int, ...]:
    """Return completion positions whose full rows a mass job still captures.

    Selects the tokens 1/3 and 2/3 into the completion and the last one, keeping
    the `rows @ V` self-consistency gate cheap while probing across long
    generations.

    Args:
        query_start: First completion index (`len(prompt_token_ids)`).
        n_completion: Number of completion tokens; must be at least 1.

    Returns:
        Deduplicated, ascending positions in
        `query_start .. query_start + n_completion - 1`. Short completions
        collapse duplicates and yield fewer than three positions.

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
    # Floor division keeps every offset inside the completion: for every
    # C >= 1, 2C // 3 is at most C - 1.
    fractions = (query_start + num * n_completion // 3 for num in (1, 2))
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
    """Build a validated mass- or summary-mode `Job` from token classes.

    The plugin does not repeat these checks, so malformed jobs must fail here,
    on the client, before a serve starts.

    Args:
        job_id: Unique id in the characters of `_JOB_ID_RE`.
        prompt_token_ids: Exact prompt ids; may be empty.
        completion_token_ids: Exact completion ids; must be non-empty.
        classes: One class per token of `prompt + completion` (`token_classes`):
            prompt in `0..2`, completion `3` optionally followed by answer
            tokens `4`.
        key: Bucket key stem for the job's `.npz`; must end in `.npz`.
        mode: `"mass"` or `"summary"`. `"rows"` is rejected.

    Returns:
        Frozen `Job` with tuple token-id and class sequences.

    Raises:
        ValueError: If an argument is not as described above. That `job_id` is
            unique is checked by `run_capture_batches`, not here.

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
        raise ValueError(
            f"job {job_id}: empty completion; a mass job needs "
            "a response row to capture"
        )
    cls = tuple(int(c) for c in classes)
    n_tokens = len(prompt) + len(completion)
    if len(cls) != n_tokens:
        raise ValueError(
            f"job {job_id}: {len(cls)} classes for {n_tokens} tokens"
        )
    bad = sorted({c for c in cls if not 0 <= c <= ANSWER_CLASS})
    if bad:
        raise ValueError(
            f"job {job_id}: classes {bad} outside 0..{ANSWER_CLASS}"
        )
    # Classes 3 and 4 are exactly "completion token" in the contract: a prompt
    # token carrying one would be reduced as a response key, and a completion
    # token without one would be mislabelled in the uniform baseline.
    if any(c in (3, ANSWER_CLASS) for c in cls[: len(prompt)]):
        raise ValueError(
            f"job {job_id}: a prompt token has class 3 or 4 "
            "(reserved for completion tokens)"
        )
    tail = cls[len(prompt) :]
    if any(c not in (3, ANSWER_CLASS) for c in tail):
        raise ValueError(
            f"job {job_id}: a completion token has a class other than 3 or 4"
        )
    # The answer is the end of the completion: once a token is class 4, every
    # later one is.
    if ANSWER_CLASS in tail and 3 in tail[tail.index(ANSWER_CLASS) :]:
        raise ValueError(
            f"job {job_id}: a class-3 completion token follows a class-4 one"
        )
    return Job(
        job_id=job_id,
        prompt_token_ids=prompt,
        completion_token_ids=completion,
        positions=mass_gate_positions(len(prompt), len(completion)),
        key=key,
        mode=mode,
        classes=cls,
    )


def rank_keys(key: str, rank: int) -> tuple[str, str]:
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


def _check_arrays(arrays: Any, job: Job, mode: str) -> None:
    """Raise unless a sampled `.npz` has the layout of `mode` and fits `job`.

    `arrays` is the loaded `NpzFile`. `L` and `H_local` are the file's own: no
    model config is known here. With `T = n_tokens` and `P` response rows:

    * rows: `rows` is `[L, positions, H_local, T]` (not the HF replay path's
      `(L, H, P, T)`) and `positions` are the job's. The other modes keep only
      self-consistency gate probes there, so theirs are not checked.
    * mass: `mass` is `[L, P, H_local, N_TOKEN_CLASSES]`, and `entropy` is the
      same without the class axis.
    * summary: `rows` is `P` and every `SUMMARY_V3_ARRAYS` entry is
      `[L, H_local] + tail`. From `capture_version` 4 on so is every
      `SUMMARY_V4_ARRAYS` entry, with a 0-d `rows_answer` in `0..P`; an older
      file is checked for those only if it holds them.

    In mass and summary mode `classes` must cover every token, so that the
    uniform baseline `n_c(p) / (p + 1)` is computable offline.

    Raises:
        ValueError: If a shape or a value differs, or `job.query_start` is
            `None` in mass or summary mode.
        KeyError: If an array is absent (e.g. an upload of another mode, or a
            summary without `capture_version`).
    """

    def shape(name: str, *want: Optional[int]) -> tuple[int, ...]:
        """Return the shape of `name`, which must be `want` (`None`: any)."""
        got = arrays[name].shape
        if len(got) != len(want) or any(
            w not in (None, g) for g, w in zip(got, want)
        ):
            raise ValueError(f"{name} shape {got} is not {want}")
        return got

    if mode == "rows":
        last_axis = shape("rows", None, None, None, None)[-1]
        if last_axis != job.n_tokens:
            raise ValueError(
                f"rows last axis {last_axis} != n_tokens {job.n_tokens}"
            )
        if list(arrays["positions"]) != list(job.positions):
            raise ValueError("stored positions differ from the job's")
        return
    if job.query_start is None:
        raise ValueError(
            f"job {job.job_id} has no query_start; it is not a {mode} job"
        )
    n_classes = len(arrays["classes"])
    if n_classes != job.n_tokens:
        raise ValueError(f"classes covers {n_classes} of {job.n_tokens} tokens")
    n_rows = job.n_tokens - int(job.query_start)
    if mode == "mass":
        mass = shape("mass", None, n_rows, None, N_TOKEN_CLASSES)
        shape("entropy", *mass[:3])
        return
    if int(arrays["rows"]) != n_rows:
        raise ValueError(f"rows {arrays["rows"]} != the job's {n_rows} rows")
    heads = shape("sum_entropy", None, None)
    v4 = int(arrays["capture_version"]) >= 4
    for name, tail in {**SUMMARY_V3_ARRAYS, **SUMMARY_V4_ARRAYS}.items():
        if v4 or name in SUMMARY_V3_ARRAYS or name in arrays:
            shape(name, *heads, *tail)
    if v4 or "rows_answer" in arrays:
        shape("rows_answer")
        n_answer = int(arrays["rows_answer"])
        if not 0 <= n_answer <= n_rows:
            raise ValueError(f"rows_answer {n_answer} is not in 0..{n_rows}")


def verify_capture_uploads(
    client: Any,
    bucket: str,
    jobs: Sequence[Job],
    tp: int,
    *,
    sample: int = 1,
    mode: str = "rows",
) -> tuple[list[str], list[str]]:
    """Check every rank's uploads and shape-check a sample of the arrays.

    Every rank's `.npz` is HEADed against the size its meta claims, and the
    meta's `n_tokens` is checked against the job. A job passes only when all
    `tp` ranks pass. A rank whose meta has `npz_put == "existing"` skips only
    the size comparison (the contract's "Fill mode" says why).

    Args:
        client: boto3 S3 client with `head_object` and `get_object`.
        bucket: Bucket holding the uploads.
        jobs: Jobs reported as captured.
        tp: Tensor-parallel degree (ranks uploaded per job).
        sample: Number of leading jobs whose rank-0 `.npz` is downloaded and
            shape-checked.
        mode: Expected array layout, one of `CAPTURE_MODES`. Passing the wrong
            mode fails every sampled job.

    Returns:
        `(verified_ids, failed_ids)` from `Job.job_id`, each in input order.
        Per-job failures (including missing keys inside the `.npz`) are logged,
        never raised.

    Raises:
        ValueError: If `mode` is not in `CAPTURE_MODES`.
    """
    # Late on purpose: importing this module, and sending jobs up to the upload
    # check, must not load numpy.
    import numpy as np  # pylint: disable=import-outside-toplevel

    _check_mode(mode)
    # A numpy array that holds a mode name passes `_check_mode`. The lookup
    # refuses it before the first request.
    mode = {name: name for name in CAPTURE_MODES}[mode]
    ok: list[str] = []
    bad: list[str] = []
    for n, job in enumerate(jobs):
        try:
            # Phase 1: every rank must exist and agree with its own meta.
            for rank in range(tp):
                npz_key, meta_key = rank_keys(job.key, rank)
                head = client.head_object(Bucket=bucket, Key=npz_key)
                meta = json.loads(
                    client.get_object(Bucket=bucket, Key=meta_key)["Body"]
                    .read()
                    .decode()
                )
                # ``bytes`` / ``n_tokens`` are the PLUGIN's meta key names; the
                # HF replay path writes ``npz_bytes`` / ``shape`` instead.
                if meta.get("npz_put") != "existing" and int(
                    head["ContentLength"]
                ) != int(meta["bytes"]):
                    raise ValueError(
                        f"rank {rank} size {head["ContentLength"]} "
                        f"!= meta bytes {meta["bytes"]}"
                    )
                if int(meta["n_tokens"]) != job.n_tokens:
                    raise ValueError(
                        f"rank {rank} meta n_tokens {meta["n_tokens"]} "
                        f"!= job's {job.n_tokens}"
                    )
            # Phase 2: for the sampled jobs, open rank 0's array itself.
            if n < sample:
                npz_key, _ = rank_keys(job.key, 0)
                body = client.get_object(Bucket=bucket, Key=npz_key)[
                    "Body"
                ].read()
                _check_arrays(np.load(io.BytesIO(body)), job, mode)
            ok.append(job.job_id)
        # Every failure is logged and its job reported as failed; the other jobs
        # must still be verified.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logging.warning(
                "attention: %s failed capture verification: %r", job.key, exc
            )
            bad.append(job.job_id)
    return ok, bad


def job_keys_present(client: Any, bucket: str, job: Job) -> list[str]:
    """Return `job`'s keys that `bucket` already holds, in listing order.

    Args:
        client: boto3 S3 client (`list_objects_v2` only).
        bucket: Bucket to list.
        job: Job whose `.npz` stem is listed.
    """
    # The dot keeps ``q3`` from matching ``q30.r0.npz``. Leftovers from other
    # ``tp`` degrees are listed too.
    return objects.list_keys(client, bucket, job.key[: -len(".npz")] + ".")


def missing_keys(job: Job, tp: int, present: Sequence[str]) -> list[str]:
    """Return the `rank_keys` of ranks `0 .. tp - 1` absent from `present`.

    The keys are in rank order.
    """
    return [
        key
        for rank in range(tp)
        for key in rank_keys(job.key, rank)
        if key not in present
    ]


def fill_refusal(
    client: Any,
    bucket: str,
    job: Job,
    tp: int,
    mode: str,
    present: Sequence[str],
) -> Optional[str]:
    """Return why the stem of `job` must not be completed, or `None` if it may.

    Checks, in this order, that `present` holds no key outside ranks
    `0 .. tp - 1`, that it holds a meta, and that its lowest-rank meta is a JSON
    object with this run's `mode`, capture version (`CAPTURE_VERSIONS`) and
    `tp` (an absent mode means mass, an absent version 1; an absent `tp` is
    refused). Every refusal starts with `"fill refused: "`.

    Args:
        client: boto3 S3 client (`get_object` only).
        bucket: Bucket holding the stem.
        job: Job to complete (`job.key` names the stem).
        tp: Tensor-parallel degree of this run (at least 1).
        mode: Capture mode, one of `CAPTURE_MODES`.
        present: Existing keys under the stem (e.g. from `job_keys_present`). An
            empty sequence is refused as having no meta.

    Raises:
        ValueError: If `mode` is not in `CAPTURE_MODES`.
    """
    _check_mode(mode)
    # Design: the expected set is built from rank_keys, the one place that
    # knows the object names, so this check cannot drift from the uploader.
    expected = [rank_keys(job.key, rank) for rank in range(tp)]
    unexpected = sorted(
        k for k in present if not any(k in pair for pair in expected)
    )
    if unexpected:
        return (
            f"fill refused: unexpected key(s) {unexpected} "
            f"outside ranks 0..{tp - 1} "
            "(a capture with another tensor-parallel degree)"
        )
    meta_key = next((key for _, key in expected if key in present), None)
    if meta_key is None:
        return (
            "fill refused: no meta (.json) among the existing objects, so the "
            "capture mode cannot be read"
        )
    try:
        meta = json.loads(
            client.get_object(Bucket=bucket, Key=meta_key)["Body"]
            .read()
            .decode()
        )
    except (
        ValueError
    ) as exc:  # JSONDecodeError and UnicodeDecodeError are both ValueErrors
        return f"fill refused: meta {meta_key} is not valid JSON ({exc})"
    if not isinstance(meta, dict):
        return f"fill refused: meta {meta_key} is not a JSON object"
    stored_mode = meta.get("mode", "mass")
    if stored_mode != mode:
        return (
            f"fill refused: mode of the existing capture is {stored_mode!r}, "
            f"this run is {mode!r}"
        )
    stored_version = meta.get("capture_version", 1)
    if stored_version != CAPTURE_VERSIONS[mode]:
        return (
            "fill refused: capture_version of the existing capture is "
            f"{stored_version!r}, "
            f"this run writes {CAPTURE_VERSIONS[mode]}"
        )
    if meta.get("tp") != tp:
        return (
            f"fill refused: tp of the existing capture is {meta.get("tp")!r}, "
            f"this run is {tp}"
        )
    return None


@dataclass
class CaptureResult:
    """Outcome of `run_capture_batches`, keyed by `Job.job_id`.

    Every job id lands in exactly one of `verified`, `failed`,
    `skipped_existing`, and `not_sent`.
    """

    #: Jobs that passed both gates (the box's report and the upload check).
    verified: list[str] = field(default_factory=list)
    #: job_id -> why the job failed. Includes jobs that fill mode refused to
    #: complete (never sent) and jobs the agent attempted while the engine died.
    failed: dict[str, str] = field(default_factory=dict)
    #: job_id -> the keys already in the bucket; such a job was NOT sent.
    skipped_existing: dict[str, list[str]] = field(default_factory=dict)
    #: Jobs never handed to the agent because the engine had died in an earlier
    #: batch, in run order. Nothing was listed or presigned for them, so they
    #: can be sent again unchanged on a fresh box.
    not_sent: list[str] = field(default_factory=list)
    #: ``"<job_id>: <error>"`` for the job in flight when the engine died, or
    #: ``None`` when it did not die during this run.
    engine_died: Optional[str] = None
    #: job_id -> rank string -> the box's ``gate_max_rel`` (``None`` if the rank
    #: reported none). Recorded for failed jobs too: a near-miss is told from a
    #: broken capture by this number.
    gates: dict[str, dict[str, Optional[float]]] = field(default_factory=dict)


def run_capture_batches(
    ec2: Any,
    state: dict[str, Any],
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
    """Send `jobs` to a serving capture box in batches and verify what lands.

    Each batch is one `/attn` call against an already-serving box, ordered
    longest sequence first so an OOM prefill fails before cheaper work. Memory
    is O(batch) token ids on top of `jobs`.

    When a batch ends in engine-gone errors (`capture.trailing_engine_errors`),
    one `ec2.attn_full_status(state)` call corroborates them: the engine is
    declared dead if that call raises, `healthy` is not `True`, or `container`
    is not `"running"`. The first of the jobs with those errors then fails with
    `"engine died during this job: "`, the rest with `"engine already dead: "`,
    and all later batches go to `not_sent`.

    Args:
        ec2: Provider object with `attn_start(state, payload)`,
            `attn_status(state)`, and (called only on trailing engine errors)
            `attn_full_status(state)`.
        state: Provisioned-instance state, passed to `ec2` unchanged.
        served_model_name: Name the box serves the model under.
        jobs: Jobs to capture (unique ids, each matching `mode`). Not mutated.
        tp: Tensor-parallel degree (ranks uploaded per job); at least 1.
        s3_client_factory: Returns a new boto3 S3 client on each call, built
            with SigV4 as `objects.presign_put` requires.
        bucket: Destination bucket.
        mode: One of `CAPTURE_MODES`.
        batch_size: Jobs per `/attn` call; at least 1.
        url_ttl_s: Presigned-URL lifetime in seconds; must exceed
            `batch_timeout_s`.
        poll_s: `/status` poll interval in seconds.
        batch_timeout_s: Per-batch ceiling in seconds.
        fill: If `True`, complete partial stems instead of skipping them: stems
            that `fill_refusal` refuses go to `failed` unsent, complete stems go
            to `skipped_existing`, and incomplete stems are sent with URLs for
            every rank (requires `SMOLBENCH_ATTN_FILL=1` on the box).
        on_engine_death: Optional hook called once when the engine is declared
            dead, before upload verification, with the `attn_full_status` reply
            or an `{"error": ...}` dict if the call raised or returned a
            non-mapping. Exceptions raised by the hook are logged and swallowed.

    Returns:
        The outcome of every job, with the reported `gates` and `engine_died`.

    Raises:
        ValueError: Before touching `ec2` or S3, if `mode`, `url_ttl_s`, `tp`,
            `batch_size` or `jobs` is not as described above. Later, from
            `objects.presign_put`, if a URL does not sign `If-None-Match`.
        TimeoutError: If a batch outlives `batch_timeout_s`.
    """
    # Phase 1: argument checks, before anything touches the box or the bucket.
    _check_mode(mode)
    if url_ttl_s <= batch_timeout_s:
        raise ValueError(
            f"url_ttl_s={url_ttl_s} must exceed "
            f"batch_timeout_s={batch_timeout_s}: a batch that outlives its "
            "presigned URLs uploads into 403s"
        )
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
            raise ValueError(
                f"job {job.job_id!r} has mode {job.mode!r}, run is {mode!r}"
            )

    result = CaptureResult()
    # Phase 2: longest first. The sort is stable, so equal lengths keep the
    # caller's order.
    ordered = sorted(jobs, key=lambda j: j.n_tokens, reverse=True)

    for start in range(0, len(ordered), batch_size):
        batch = ordered[start : start + batch_size]
        label = f"jobs {start}..{start + len(batch) - 1} of {len(ordered)}"
        # A fresh client per batch: credentials rotate, and a long run must not
        # sign its later URLs with an expired session. Never reused across
        # batches.
        client = s3_client_factory()

        # Phase 3: append-only skip, then mint URLs for the rest. The skip is
        # decided BEFORE any URL exists: each URL carries If-None-Match: *, so
        # S3 answers 412 for a key that already exists, and the pre-check avoids
        # sending a job with any key present at all. Fill mode relaxes this for
        # a stem that is compatible but incomplete: it is sent, and the
        # If-None-Match on every URL still guarantees nothing is replaced.
        sent: dict[str, Job] = {}
        lines: list[dict[str, Any]] = []
        for job in batch:
            present = job_keys_present(client, bucket, job)
            if present and fill:
                # Refusals come first: a stem with a stray rank is refused even
                # when every expected object is also there.
                refusal = fill_refusal(client, bucket, job, tp, mode, present)
                if refusal is not None:
                    logging.warning(
                        "attention: %s not sent: %s", job.job_id, refusal
                    )
                    result.failed[job.job_id] = refusal
                    continue
            if present and not (fill and missing_keys(job, tp, present)):
                what = (
                    f"all {len(present)} object(s)"
                    if fill
                    else f"{len(present)} key(s)"
                )
                logging.warning(
                    "attention: %s not sent, %s already exist", job.job_id, what
                )
                result.skipped_existing[job.job_id] = present
                continue
            if present:
                logging.warning(
                    "attention: %s has %s of %s object(s); sending it to "
                    "complete the stem",
                    job.job_id,
                    len(present),
                    2 * tp,
                )
            # One ``[npz, meta]`` pair of URLs for each rank.
            types = ("application/octet-stream", "application/json")
            urls = [
                [
                    objects.presign_put(client, bucket, key, type_, url_ttl_s)
                    for key, type_ in zip(rank_keys(job.key, rank), types)
                ]
                for rank in range(tp)
            ]
            # The wire id IS the job id: ids are unique across the whole run
            # (checked above), so no address-qualified alias is needed, and the
            # box's done files and the agent's results line up with the caller's
            # ids directly.
            sent[job.job_id] = job
            lines.append(
                {
                    "job_id": job.job_id,
                    "prompt_token_ids": list(job.prompt_token_ids),
                    "completion_token_ids": list(job.completion_token_ids),
                    "positions": list(job.positions),
                    "put_urls": [npz for npz, _ in urls],
                    "meta_put_urls": [meta for _, meta in urls],
                    # The agent copies these into ``current.json`` verbatim and
                    # the plugin validates them against ``n_tokens``.
                    **job.mass_keys(),
                }
            )
        if not lines:
            # Everything in this batch already exists: no ``/attn`` call to pay
            # for.
            continue

        # Phase 4: run the batch on the box.
        ec2.attn_start(
            state,
            {"served_model_name": served_model_name, "tp": tp, "jobs": lines},
        )
        status = capture.poll_attn(
            ec2, state, poll_s=poll_s, timeout_s=batch_timeout_s, label=label
        )
        if status.get("error"):
            # The capture thread itself died; every job below will be absent
            # from ``results``, but the cause must not be lost.
            logging.warning(
                "attention: capture batch (%s) reported: %r",
                label,
                status["error"],
            )
        results = status.get("results") or {}

        # Phase 5a: engine death. Only a non-empty trailing run of engine-gone
        # errors makes ``attn_full_status`` worth asking about (and fakes
        # without it keep working). A suffix, because a dead engine cannot serve
        # a later job; corroborated, because a live engine can also end a batch
        # on a transient connection error. ``dead`` holds the job ids of that
        # run; it stays empty while the engine lives.
        dead: list[str] = []
        trailing = capture.trailing_engine_errors(sent, results)
        if trailing:
            try:
                full_status = ec2.attn_full_status(state)
                if not isinstance(full_status, Mapping):
                    full_status = {
                        "error": f"unreadable status: {full_status!r}"
                    }
                gone = (
                    full_status.get("healthy") is not True
                    or full_status.get("container") != "running"
                )
            # An unreadable box is treated as a dead one: the error is recorded,
            # and the run must still return the outcome of every job.
            except Exception as exc:  # pylint: disable=broad-exception-caught
                full_status = {"error": f"{type(exc).__name__}: {exc}"}
                gone = True
            if gone:
                dead = [job_id for job_id, _ in trailing]
                first_id, first_error = trailing[0]
                result.engine_died = f"{first_id}: {first_error}"
                logging.warning(
                    "attention: engine died (%s); no further batch is sent",
                    result.engine_died,
                )
                if on_engine_death is not None:
                    try:
                        on_engine_death(full_status)
                    # A hook must never lose the result: its error is logged,
                    # and the upload verification below must go on.
                    except (
                        Exception  # pylint: disable=broad-exception-caught
                    ) as exc:
                        logging.warning(
                            "attention: on_engine_death hook raised %r; "
                            "ignored",
                            exc,
                        )

        # Phase 5, gate 1: what the box itself reported, per rank.
        ok_jobs: list[Job] = []
        for job_id, job in sent.items():
            if job_id in dead:
                # The agent attempted these jobs, so they failed (they are not
                # "not sent"); the first one is the job in flight at the death.
                when = (
                    "died during this job"
                    if job_id == dead[0]
                    else "already dead"
                )
                reason = f"engine {when}: {results[job_id]["error"]!r}"
            else:
                entry = results.get(job_id)
                reported = capture.capture_rank_records(entry)
                if reported:
                    # A failed rank's gate number is evidence too.
                    result.gates[job_id] = {
                        r: rec.get("gate_max_rel")
                        for r, rec in reported.items()
                    }
                reason = capture.capture_job_failure(entry, tp)
            if reason is None:
                ok_jobs.append(job)
            else:
                logging.warning(
                    "attention: %s (%s) failed: %s", job.key, job_id, reason
                )
                result.failed[job_id] = reason

        # Phase 6, gate 2: what actually landed in the bucket. A second fresh
        # client: the batch may have run for hours since the first one was
        # built.
        if ok_jobs:
            verified, failed = verify_capture_uploads(
                s3_client_factory(), bucket, ok_jobs, tp, mode=mode
            )
            result.verified.extend(verified)
            for job_id in failed:
                result.failed[job_id] = "upload verification failed"

        # Phase 7: a dead engine ends the run. Later batches are recorded, not
        # sent: no key listing, no presigned URL, so they can be re-sent as is.
        if dead:
            remaining = [j.job_id for j in ordered[start + batch_size :]]
            result.not_sent.extend(remaining)
            logging.warning(
                "attention: engine dead: %s job(s) failed in this batch, "
                "%s job(s) not sent",
                len(dead),
                len(remaining),
            )
            break
    return result
