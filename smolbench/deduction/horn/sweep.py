"""Run Horn-bench rungs against an OpenAI-compatible endpoint.

Each cell is ``(rung, arm, theory seed, replicate)``. The request sends the
arm's ``system.md`` as the system message (after any provider system prompt the
deployment spec needs, such as Ministral's ``[THINK]`` instructions) and
``prompt.md`` as the user message, once, with the model's thinking arguments, a
sampling temperature, and an output cap. No tools or file reading are exposed.
Responses stream by default so long generations do not hit an idle timeout.

The answer is the final proof block after any reasoning block is removed
(``smolbench.deduction.horn.extract``, mode set by ``scoring``), scored with
``smolbench.deduction.horn.checker.verify``. A response cut at the output cap
(``finish_reason == "length"``) scores as ``length``. A failed request, or a
finish reason other than ``stop`` or ``length``, is written with verdict
``exception`` and retried on the next run.

Rows append to a JSONL file keyed by ``(model, rung, arm, seed, replicate)``.
Rerunning skips already-scored cells so a stopped sweep resumes. The file is
locked while a sweep runs. The exit status is 1 when any cell is missing or
failed, or the run file is wrong.

``EndpointRun`` lists the keys of a run and their defaults. ``--dry-run`` lists
cells and the request settings and sends nothing. The endpoint's API key is read
from ``HORN_API_KEY``.

Example:
    python -m smolbench.deduction.horn.sweep <config.yaml> \\
        qwen3.5-27b [--dry-run]

    runs:
      qwen3.5-27b: {endpoint: "http://127.0.0.1:8000/v1", model: qwen3.5-27b,
                    rung_dir: <rung>, out: results/qwen3.5-27b.jsonl}
"""

from __future__ import annotations

import collections
import fcntl
import hashlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Any, Literal, Optional

from pydantic import Field

from smolbench.common.study_config import roster_keys, thinking_toggle
from smolbench.deduction.horn.extract import (
    DEFAULT_SCORING,
    SCORING_MODES,
    verdict_fields,
)
from smolbench.deduction.horn.render import ARMS, Rendered, load_arm
from smolbench.deduction.horn.stats import (
    KEY_FIELDS,
    parse_rows,
    row_key,
    row_lines,
)
from smolbench.deduction.horn.theory import Theory
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.serving.client import ChatClient, ChatResult
from smolbench.experiments.run_config import RunModel, Seeds, run_from_argv

_FINAL_REASONS = ("stop", "length")


def thinking_args(spec_key: str, mode: str) -> dict[str, Any]:
    """Return the request arguments that set a model's thinking.

    Args:
        mode: ``"auto"`` applies the roster rule (``thinking_toggle``), ``"on"``
            forces ``enable_thinking``, and ``"off"`` returns an empty dict.

    Raises:
        SystemExit: If ``mode`` is ``"auto"`` and ``spec_key`` is not a roster
            key, so a model never runs with thinking silently disabled.
    """
    if mode == "off":
        return {}
    if mode == "on":
        return {"chat_template_kwargs": {"enable_thinking": True}}
    if spec_key not in roster_keys():
        raise SystemExit(
            f"spec_key {spec_key!r} is not a roster key; "
            "set thinking to on or off explicitly"
        )
    return thinking_toggle(spec_key)


def provider_system_prompt(spec_key: str) -> str | None:
    """Return the deployment spec's own system prompt for ``spec_key``.

    Ministral's ``[THINK]`` protocol lives there because the chat template drops
    its default system message once any system message is sent, so the EC2
    provider injects it.
    """
    return EC2_DEPLOY_SPECS.get(spec_key, {}).get("system_prompt")


@dataclass
class Cell:
    """One request: an arm of one theory, one replicate."""

    rung: str
    arm: str
    seed: int
    rep: int
    prompt_path: Path

    @property
    def key(self) -> tuple:
        """Resume key (without the model; the row adds it)."""
        return (self.rung, self.arm, self.seed, self.rep)


def cells_in(
    rung_dir: Path, arms: list[str], seeds: list[int] | None, reps: int
) -> list[Cell]:
    """Return every ``(arm, seed, replicate)`` of the seeds in ``rung_dir``.

    Ordered replicate-major: every seed's requested arms at replicate 0, then
    replicate 1, and so on. A run cut short therefore leaves one paired
    observation per seed rather than multiple replicates of a few seeds.

    Raises:
        FileNotFoundError: If a seed folder lacks the prompt of a requested arm.
    """
    rung = rung_dir.resolve().name
    out: list[Cell] = []
    for r in range(reps):
        for sd in sorted(rung_dir.glob("s[0-9][0-9][0-9][0-9]")):
            seed = int(sd.name[1:])
            if seeds is not None and seed not in seeds:
                continue
            for arm in arms:
                p = sd / arm / "prompt.md"
                if not p.exists():
                    raise FileNotFoundError(p)
                out.append(Cell(rung, arm, seed, r, p))
    return out


def lock_rows(out: Path) -> IO[str] | None:
    """Open ``out`` for appending under an exclusive lock.

    A torn last line is dropped. The torn-line repair runs only after the lock
    is held, so it cannot cut a row that another running sweep is writing.

    Returns:
        An open file handle, or None when another sweep holds the lock.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    fh = out.open("a", encoding="utf-8")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    data = out.read_bytes()
    if data and not data.endswith(b"\n"):
        cut = data.rfind(b"\n") + 1
        os.ftruncate(fh.fileno(), cut)
        logging.warning(
            "%s: dropped a torn last line (%d bytes)", out, len(data) - cut
        )
    return fh


def done_keys(out: Path) -> set[tuple]:
    """Return keys of rows already scored in ``out``.

    ``exception`` rows are excluded.
    """
    keys: set[tuple] = set()
    if not out.exists():
        return keys
    for row in parse_rows(row_lines(out.read_text(encoding="utf-8"))):
        if row.get("verdict") != "exception" and row.keys() >= set(KEY_FIELDS):
            keys.add(row_key(row))
    return keys


def _skip_key(key: tuple) -> tuple:
    """Return a rung-agnostic cell key ``(model, arm, seed, rep)``.

    A skip file may name the same rung differently from ``rung_dir``.
    """
    return (key[0],) + tuple(key[2:])


class SkipSet:
    """Cells found in other row files for the same rung.

    Cells are compared without the rung name. Files are re-read when their
    modification time changes, at most once per ``min_interval_s`` seconds
    (default 60). Every file must exist at the start; one that vanishes later is
    passed over, as an error would end the running sweep.
    """

    def __init__(self, paths: list[str], min_interval_s: float = 60.0):
        self.paths = [Path(x) for x in paths]
        self.min_interval_s = min_interval_s
        self._stamps: dict[Path, float] = {}
        self._keys: set[tuple] = set()
        self._checked = float("-inf")
        self._lock = threading.Lock()
        for pth in self.paths:
            pth.stat()  # raises for a missing file, which refresh() passes over
        self.refresh()

    def refresh(self) -> None:
        now = time.monotonic()
        with self._lock:
            if now - self._checked < self.min_interval_s:
                return
            self._checked = now
            changed = False
            for pth in self.paths:
                try:
                    st = pth.stat().st_mtime
                except OSError:
                    continue
                if self._stamps.get(pth) != st:
                    self._stamps[pth] = st
                    changed = True
            if changed:
                keys: set[tuple] = set()
                for pth in self.paths:
                    if pth.exists():
                        keys |= {_skip_key(k) for k in done_keys(pth)}
                self._keys = keys

    def __contains__(self, key: tuple) -> bool:
        self.refresh()
        return _skip_key(key) in self._keys

    def __len__(self) -> int:
        return len(self._keys)


@dataclass(frozen=True)
class Settings:
    """Request settings shared by every cell of a sweep."""

    model: str
    spec_key: str
    extra_args: dict
    context_length: int
    timeout: int
    max_retries: int
    system_prompt: str | None
    scoring: str = DEFAULT_SCORING


def cell_fields(cell: Cell, st: Settings) -> dict:
    """Return the fields that identify a row's cell."""
    return {
        "model": st.model,
        "spec_key": st.spec_key,
        "rung": cell.rung,
        "arm": cell.arm,
        "seed": cell.seed,
        "rep": cell.rep,
    }


def _base_row(cell: Cell, st: Settings, rendered: Rendered | None) -> dict:
    return cell_fields(cell, st) | {
        "prompt_sha256": hashlib.sha256(
            cell.prompt_path.read_bytes()
        ).hexdigest()[:16],
        "sampling": st.extra_args,
        "provider_system_prompt": bool(st.system_prompt),
        "n_prompt_tokens_rendered": rendered.n_tokens if rendered else None,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def output_cap(st: Settings, prompt_tokens: int) -> int:
    """Return ``max_tokens`` clamped to fit the served context.

    Uses a 50% tokenizer margin on ``prompt_tokens`` (cl100k count) plus a
    1024-token reserve. vLLM rejects a request whose prompt plus ``max_tokens``
    exceeds the context length.

    Raises:
        ValueError: If the prompt leaves fewer than 1024 tokens for the answer.
    """
    room = st.context_length - int(1.5 * prompt_tokens) - 1024
    if room < 1024:
        raise ValueError(
            f"a prompt of {prompt_tokens} tokens leaves {room} of "
            f"context_length {st.context_length} for the answer; "
            "at least 1024 are needed"
        )
    return min(int(st.extra_args.get("max_tokens", room)), room)


def score(
    theory: Theory, rendered: Rendered, result: ChatResult, scoring: str
) -> dict:
    """Return the verdict fields of one response.

    A finish reason other than ``stop`` or ``length``, or none, is an
    infrastructure failure and scores ``exception`` so the cell is retried.
    """
    if result.finish_reason in _FINAL_REASONS:
        return verdict_fields(
            theory, rendered, result.content, result.finish_reason, scoring
        )
    return {
        "answer": "",
        "verdict": "exception",
        "steps": 0,
        "route": "",
        "reason": f"finish_reason={result.finish_reason!r}",
        "ignored_lines": 0,
        "scoring": scoring,
    }


def run_cell(
    client: Any,
    cell: Cell,
    st: Settings,
    base_row: Callable[[Cell, Settings, Rendered | None], dict] = _base_row,
) -> dict:
    """Send one request and return the scored row.

    Args:
        client: Object implementing ``ChatClient.complete``'s signature.
        base_row: Builds the row's initial fields; receives None instead of a
            ``Rendered`` when the arm fails to load.

    Returns:
        Scored row dictionary. A failed request returns an ``exception`` row
        instead of raising.
    """
    t0 = time.time()
    rendered: Rendered | None = None
    try:
        theory, rendered = load_arm(cell.prompt_path.parent)
        cap = output_cap(st, rendered.n_tokens)
        result = client.complete(
            rendered.prompt,
            st.model,
            cell.rep,
            system=rendered.system,
            context_length=st.context_length,
            extra_args=st.extra_args | {"max_tokens": cap},
            request_timeout=st.timeout,
            max_retries=st.max_retries,
        )
    # Any failure becomes an ``exception`` row, so the other cells go on and a
    # rerun retries this one.
    except Exception as err:  # pylint: disable=broad-exception-caught
        return base_row(cell, st, rendered) | {
            "verdict": "exception",
            "reason": f"{type(err).__name__}: {str(err)[:500]}",
            "elapsed_s": round(time.time() - t0, 1),
        }
    return (
        base_row(cell, st, rendered)
        | {
            "max_tokens_sent": cap,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "finish_reason": result.finish_reason,
            "reasoning_chars": len(result.reasoning or ""),
            "elapsed_s": round(time.time() - t0, 1),
            "content": result.content,
            "reasoning": result.reasoning,
        }
        | score(theory, rendered, result, st.scoring)
    )


def summarize(rows: list[dict]) -> str:
    """Format the result rows as per-arm figures.

    The figures are pass rate, cap hits, exceptions, and mean completion tokens.
    """
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["arm"], []).append(r)
    lines = [
        f"{"arm":8s} {"n":>4s} {"pass":>6s} {"length":>6s} {"exc":>4s} "
        f"{"mean out tok":>12s} verdicts"
    ]
    for arm, rs in sorted(by.items()):
        ok = sum(r["verdict"] == "success" for r in rs)
        length = sum(r.get("finish_reason") == "length" for r in rs)
        exc = sum(r["verdict"] == "exception" for r in rs)
        scored = [r for r in rs if r["verdict"] != "exception"]
        tok = sum(r["completion_tokens"] for r in scored) / max(1, len(scored))
        verdicts = dict(collections.Counter(r["verdict"] for r in rs))
        lines.append(
            f"{arm:8s} {len(rs):4d} {100 * ok / len(rs):5.1f}% {length:6d} "
            f"{exc:4d} {tok:12.0f} {verdicts}"
        )
    return "\n".join(lines)


class SweepRun(RunModel):
    """The keys of every transport, read by ``run_sweep``.

    A subclass adds its own.
    """

    #: Served model name or provider model id.
    model: str
    #: Roster key recorded in the rows; null means ``model``.
    spec_key: Optional[str] = None
    rung_dir: str
    arms: list[Literal[ARMS]] = Field(list(ARMS), min_length=1)
    #: Null means every seed in the rung.
    seeds: Optional[Seeds] = None
    replicates: int = 3
    max_tokens: int = 32768
    temperature: float = 0.7
    #: Prompt and output must fit this; the output cap is cut per cell to make
    #: room.
    context_length: int = 131072
    #: Read timeout in seconds (between chunks when streaming).
    timeout: int = 1800
    #: Attempts per cell on retryable errors.
    max_retries: int
    concurrency: int
    #: ``reverse`` runs the last replicate and highest seeds first, so a filler
    #: box can work toward a forward-running box on the same rung.
    order: Literal["forward", "reverse"] = "forward"
    #: Other rows files (e.g. pulled from a box running the same rung): cells
    #: already in them are skipped, and the files are re-read every minute. Each
    #: must exist at the start.
    skip_from: list[str] = []
    #: Proof extraction rule (``smolbench/deduction/horn/extract.py``); ``iclr``
    #: reproduces the ICLR 2027 submission.
    scoring: Literal[SCORING_MODES] = DEFAULT_SCORING
    #: JSONL results file (appended; resumes).
    out: str

    def settings(
        self, own_args: dict[str, Any], system_prompt: str | None = None
    ) -> Settings:
        """Return the run's request settings.

        ``own_args`` are the transport's sampling arguments.
        """
        return Settings(
            model=self.model,
            spec_key=self.spec_key or self.model,
            extra_args={
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            }
            | own_args,
            context_length=self.context_length,
            timeout=self.timeout,
            max_retries=self.max_retries,
            system_prompt=system_prompt,
            scoring=self.scoring,
        )


class EndpointRun(SweepRun):
    """The keys of a sweep over an OpenAI-compatible endpoint."""

    #: Base URL, e.g. ``http://127.0.0.1:8000/v1``.
    endpoint: str
    #: ``auto``: the thinking arguments and provider system prompt of
    #: ``spec_key``.
    thinking: Literal["auto", "on", "off"] = "auto"
    stream: bool = True
    max_retries: int = 3
    concurrency: int = 8


def run_sweep(
    a: SweepRun,
    st: Settings,
    make_client: Callable[[], Any],
    run_one: Callable[[Any, Cell, Settings], dict] = run_cell,
    dry_run: bool = False,
) -> int:
    """Run outstanding cells and append their rows to the output JSONL file.

    Args:
        make_client: Called once, after the dry-run check.
        dry_run: List cells and send nothing.

    Returns:
        1 when another sweep holds the rows file or any cell failed, else 0.
    """
    out = Path(a.out)
    fh = None if dry_run else lock_rows(out)
    if fh is None and not dry_run:
        logging.error(
            "%s is locked by another sweep; refusing to run twice", out
        )
        return 1
    all_cells = cells_in(Path(a.rung_dir), a.arms, a.seeds, a.replicates)
    done = done_keys(out)
    todo = [c for c in all_cells if (st.model,) + c.key not in done]
    if a.order == "reverse":
        todo.reverse()
    skip = SkipSet(a.skip_from or [])
    todo = [c for c in todo if (st.model,) + c.key not in skip]
    if a.skip_from:
        logging.info(
            "%s: %d cells found in skip_from files at start",
            st.model,
            len(skip),
        )
    n_done_before = len(all_cells) - len(todo)
    logging.info(
        (
            "%s: %d cells, %d done, %d to run "
            "(settings %s, provider system prompt: %s)"
        ),
        st.model,
        len(all_cells),
        n_done_before,
        len(todo),
        st.extra_args,
        bool(st.system_prompt),
    )
    if dry_run:
        for c in todo[:5]:
            print(asdict(c) | {"prompt_path": str(c.prompt_path)})
        return 0

    client = make_client()

    def _run(cell: Cell) -> dict | None:
        if (st.model,) + cell.key in skip:
            return None
        return run_one(client, cell, st)

    rows: list[dict] = []
    assert fh is not None
    with fh, ThreadPoolExecutor(a.concurrency) as pool:
        for fut in as_completed([pool.submit(_run, c) for c in todo]):
            row = fut.result()
            if row is None:
                continue
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            rows.append(row)
            logging.info(
                "%s %s s%d r%d %s (%s, %s out tok, %ss)",
                *row_key(row)[1:],  # rung, arm, seed, rep
                row["verdict"],
                row.get("finish_reason"),
                row.get("completion_tokens", "-"),
                row["elapsed_s"],
            )
    if rows:
        print(summarize(rows))
    failed = sum(r["verdict"] == "exception" for r in rows)
    # Each cell of todo gave a row or was skipped (an error in a worker has
    # raised).
    skipped = len(todo) - len(rows)
    if skipped:
        print(f"skipped {skipped} cells found in skip_from files while running")
    print(
        f"cells {len(all_cells)}: done before {n_done_before}, "
        f"scored now {len(rows) - failed}, failed {failed}, missing 0"
    )
    return 1 if failed else 0


def run(a: EndpointRun, dry_run: bool = False) -> int:
    """Run one endpoint sweep and return the exit code of ``run_sweep``.

    The API key comes from ``HORN_API_KEY``, never from a run file.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    api_key = os.getenv("HORN_API_KEY", "EMPTY")
    os.environ["HORN_STREAM_COMPLETIONS"] = "1" if a.stream else "0"
    spec_key = a.spec_key or a.model
    st = a.settings(
        thinking_args(spec_key, a.thinking),
        system_prompt=(
            provider_system_prompt(spec_key) if a.thinking != "off" else None
        ),
    )
    endpoint = a.endpoint.rstrip("/")
    return run_sweep(
        a,
        st,
        lambda: ChatClient(
            name="horn",
            env_prefix="HORN",
            connection=lambda _: (f"{endpoint}/chat/completions", api_key),
            context_length=lambda _: a.context_length,
            system_prompt=lambda _: st.system_prompt,
            retry_backoff_s=15,
            read_timeout_s=a.timeout,
        ),
        dry_run=dry_run,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the sweep a run file describes.

    Return 1 when any cell is missing or failed, else 0.
    """
    a, given = run_from_argv(EndpointRun, argv, switches=("--dry-run",))
    return run(a, dry_run="--dry-run" in given)


if __name__ == "__main__":
    sys.exit(main())
