"""Run Horn-bench rungs against an OpenAI-compatible endpoint.

Each cell is ``(rung, arm, theory seed, replicate)``. The request sends the arm's
``system.md`` as the system message (after any provider system prompt the deployment
spec needs, such as Ministral's ``[THINK]`` instructions) and ``prompt.md`` as the user
message, once, with the model's thinking arguments, a sampling temperature, and an
output cap. No tools or file reading are exposed. Responses stream by default so long
generations do not hit an idle timeout.

The answer is the final proof block after any reasoning block is removed
(``smolbench.deduction.horn.extract``, mode set by ``--scoring``), scored with
``smolbench.deduction.horn.checker.verify``. A response cut at the output cap
(``finish_reason == "length"``) scores as ``length``. A failed request, or a finish
reason other than ``stop`` or ``length``, is written with verdict ``exception`` and
retried on the next run.

Rows append to a JSONL file keyed by ``(model, rung, arm, seed, replicate)``. Rerunning
skips already-scored cells so a stopped sweep resumes. The file is locked while a sweep
runs. The exit status is 1 when any cell is missing or failed.

Example:
    python scripts/deduction/horn/sweep.py --endpoint http://127.0.0.1:8000/v1 \\
        --model qwen3.5-27b --rung-dir <rung> --replicates 3 \\
        --out results/qwen3.5-27b.jsonl
"""

from __future__ import annotations

import argparse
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
from typing import IO, Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# pylint: disable=wrong-import-position
from smolbench.deduction.horn.extract import (  # noqa: E402
    DEFAULT_SCORING,
    SCORING_MODES,
    verdict_fields,
)
from smolbench.deduction.horn.cli import parse_seeds  # noqa: E402
from smolbench.deduction.horn.render import ARMS, Rendered, load_arm  # noqa: E402
from smolbench.deduction.horn.theory import Theory  # noqa: E402
from smolbench.core.llm_compat.client import ChatClient, ChatResult  # noqa: E402

_FINAL_REASONS = ("stop", "length")


def thinking_args(spec_key: str, mode: str) -> dict[str, Any]:
    """Return chat-template arguments that enable a roster model's thinking.

    Mirrors ``COT_ARGS`` in ``notebooks/induction/run_study.py``: Ministral needs no
    toggle because its thinking comes from ``provider_system_prompt``; DeepSeek spells
    the flag ``thinking``; the remaining roster models take ``enable_thinking``
    (Gemma-4 and EXAONE default it off, so ``True`` is load-bearing).

    Args:
        mode: ``"auto"`` applies the roster rule, ``"on"`` forces ``enable_thinking``,
            and ``"off"`` returns an empty dict.

    Raises:
        SystemExit: If ``mode`` is ``"auto"`` and ``spec_key`` is not a roster key, so
            a model never runs with thinking silently disabled.
    """
    if mode == "off":
        return {}
    if mode == "on":
        return {"chat_template_kwargs": {"enable_thinking": True}}
    from smolbench.core.study_config import (  # pylint: disable=import-outside-toplevel
        roster_keys,
    )

    if spec_key not in roster_keys():
        raise SystemExit(
            f"--spec-key {spec_key!r} is not a roster key; pass --thinking on|off explicitly"
        )
    if spec_key.startswith("ministral"):
        return {}
    flag = "thinking" if spec_key.startswith("deepseek") else "enable_thinking"
    return {"chat_template_kwargs": {flag: True}}


def provider_system_prompt(spec_key: str) -> str | None:
    """Return the deployment spec's own system prompt for ``spec_key``.

    Ministral's ``[THINK]`` protocol lives there because the chat template drops its
    default system message once any system message is sent, so the EC2 provider injects
    it.
    """
    from smolbench.core.ec2 import lifecycle as ec2  # pylint: disable=import-outside-toplevel

    return ec2.EC2_DEPLOY_SPECS.get(spec_key, {}).get("system_prompt")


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
    """Return every ``(arm, seed, replicate)`` in ``rung_dir`` with a rendered prompt.

    Ordered replicate-major: every seed's requested arms at replicate 0, then
    replicate 1, and so on. A run cut short therefore leaves one paired observation per
    seed rather than multiple replicates of a few seeds.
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
                if p.exists():
                    out.append(Cell(rung, arm, seed, r, p))
    return out


def _row_key(row: dict) -> tuple:
    return (row["model"], row["rung"], row["arm"], row["seed"], row["rep"])


def lock_rows(out: Path) -> IO[str] | None:
    """Open ``out`` for appending under an exclusive lock and drop a torn last line.

    The torn-line repair runs only after the lock is held, so it cannot cut a row that
    another running sweep is writing.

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
        logging.warning("%s: dropped a torn last line (%d bytes)", out, len(data) - cut)
    return fh


def done_keys(out: Path) -> set[tuple]:
    """Return keys of rows already scored in ``out``; ``exception`` rows are excluded."""
    keys: set[tuple] = set()
    if not out.exists():
        return keys
    for line in out.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
            if row.get("verdict") != "exception":
                keys.add(_row_key(row))
        except (json.JSONDecodeError, KeyError):
            continue
    return keys


def _skip_key(key: tuple) -> tuple:
    """Return a rung-agnostic cell key ``(model, arm, seed, rep)``.

    A skip file may name the same rung differently from ``--rung-dir``.
    """
    return (key[0],) + tuple(key[2:])


class SkipSet:
    """Cells found in other row files for the same rung, compared without the rung name.

    Files are re-read when their modification time changes, at most once per
    ``min_interval_s`` seconds (default 60).
    """

    def __init__(self, paths: list[str], min_interval_s: float = 60.0):
        self.paths = [Path(x) for x in paths]
        self.min_interval_s = min_interval_s
        self._stamps: dict[Path, float] = {}
        self._keys: set[tuple] = set()
        self._checked = 0.0
        self._lock = threading.Lock()
        self.refresh(force=True)

    def refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not force and now - self._checked < self.min_interval_s:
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
        "prompt_sha256": hashlib.sha256(cell.prompt_path.read_bytes()).hexdigest()[:16],
        "sampling": st.extra_args,
        "provider_system_prompt": bool(st.system_prompt),
        "n_prompt_tokens_rendered": rendered.n_tokens if rendered else None,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def output_cap(st: Settings, prompt_tokens: int) -> int:
    """Return ``max_tokens`` clamped to fit the served context.

    Uses a 50% tokenizer margin on ``prompt_tokens`` (cl100k count) plus a 1024-token
    reserve, with a floor of 1024. vLLM rejects a request whose prompt plus
    ``max_tokens`` exceeds the context length.
    """
    room = st.context_length - int(1.5 * prompt_tokens) - 1024
    return max(1024, min(int(st.extra_args.get("max_tokens", room)), room))


def score(theory: Theory, rendered: Rendered, result: ChatResult, scoring: str) -> dict:
    """Return the verdict fields of one response.

    A finish reason other than ``stop`` or ``length``, or none, is an infrastructure
    failure and scores ``exception`` so the cell is retried.
    """
    if result.finish_reason in _FINAL_REASONS:
        return verdict_fields(theory, rendered, result.content, result.finish_reason, scoring)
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
        Scored row dictionary. A failed request returns an ``exception`` row instead of
        raising.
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
    except Exception as err:  # noqa: BLE001  # pylint: disable=broad-exception-caught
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
    """Format per-arm pass rate, cap hits, exceptions, and mean completion tokens."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["arm"], []).append(r)
    lines = [
        f"{'arm':8s} {'n':>4s} {'pass':>6s} {'length':>6s} {'exc':>4s} "
        f"{'mean out tok':>12s} verdicts"
    ]
    for arm, rs in sorted(by.items()):
        ok = sum(r["verdict"] == "success" for r in rs)
        length = sum(r.get("finish_reason") == "length" for r in rs)
        exc = sum(r["verdict"] == "exception" for r in rs)
        scored = [r for r in rs if r["verdict"] != "exception"]
        tok = sum(r["completion_tokens"] for r in scored) / max(1, len(scored))
        verdicts: dict[str, int] = {}
        for r in rs:
            verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1
        lines.append(
            f"{arm:8s} {len(rs):4d} {100 * ok / len(rs):5.1f}% {length:6d} {exc:4d} "
            f"{tok:12.0f} {verdicts}"
        )
    return "\n".join(lines)


def seed_list(spec: str | None) -> list[int] | None:
    """Parse ``--seeds`` with ``cli.parse_seeds``, or return None for every seed."""
    return parse_seeds(spec) if spec else None


def add_common_args(ap: argparse.ArgumentParser, *, max_retries: int, concurrency: int) -> None:
    """Add the CLI options shared by every transport and read by ``run_sweep``."""
    ap.add_argument("--model", required=True, help="served model name or provider model id")
    ap.add_argument(
        "--spec-key", default=None, help="roster key recorded in the rows (default: --model)"
    )
    ap.add_argument("--rung-dir", required=True)
    ap.add_argument("--arms", nargs="+", default=list(ARMS), choices=list(ARMS))
    ap.add_argument(
        "--seeds",
        type=seed_list,
        default=None,
        help="comma list or a-b range; default: every seed in the rung",
    )
    ap.add_argument("--replicates", type=int, default=3)
    ap.add_argument("--max-tokens", type=int, default=32768)
    ap.add_argument("--temperature", type=float, default=0.7)
    ap.add_argument(
        "--context-length",
        type=int,
        default=131072,
        help="prompt + output must fit this; the output cap is cut per cell to make room",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=1800,
        help="read timeout, seconds (between chunks when streaming)",
    )
    ap.add_argument(
        "--max-retries",
        type=int,
        default=max_retries,
        help="attempts per cell on retryable errors",
    )
    ap.add_argument("--concurrency", type=int, default=concurrency)
    ap.add_argument(
        "--order",
        choices=["forward", "reverse"],
        default="forward",
        help="reverse runs the last replicate and highest seeds first, so a filler "
        "box can work toward a forward-running box on the same rung",
    )
    ap.add_argument(
        "--skip-from",
        nargs="*",
        default=[],
        help="other row files (e.g. pulled from a box running the same rung); cells "
        "already in them are skipped, and the files are re-read every minute",
    )
    ap.add_argument(
        "--scoring",
        choices=list(SCORING_MODES),
        default=DEFAULT_SCORING,
        help="proof extraction rule (see smolbench/deduction/horn/extract.py); "
        "iclr reproduces the ICLR 2027 submission",
    )
    ap.add_argument(
        "--out", required=True, help="JSONL results file (appended; resumes)"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="list cells and the request settings, send nothing",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    ap = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n", maxsplit=1)[0]
    )
    ap.add_argument(
        "--endpoint", required=True, help="base URL, e.g. http://127.0.0.1:8000/v1"
    )
    ap.add_argument("--api-key", default=os.getenv("HORN_API_KEY", "EMPTY"))
    ap.add_argument(
        "--thinking",
        choices=["auto", "on", "off"],
        default="auto",
        help="auto: the thinking args and provider system prompt of --spec-key",
    )
    ap.add_argument("--stream", dest="stream", action="store_true", default=True)
    ap.add_argument("--no-stream", dest="stream", action="store_false")
    add_common_args(ap, max_retries=3, concurrency=8)
    return ap


def run_sweep(  # pylint: disable=too-many-locals
    a: argparse.Namespace,
    st: Settings,
    make_client: Callable[[], Any],
    run_one: Callable[[Any, Cell, Settings], dict] = run_cell,
) -> int:
    """Run outstanding cells and append their rows to the output JSONL file.

    Args:
        a: Parsed arguments from ``add_common_args``.
        make_client: Called once, after the dry-run check.

    Returns:
        1 when another sweep holds the rows file or any cell is missing or failed,
        else 0.
    """
    out = Path(a.out)
    fh = None
    if not a.dry_run:
        fh = lock_rows(out)
        if fh is None:
            logging.error("%s is locked by another sweep; refusing to run twice", out)
            return 1
    all_cells = cells_in(Path(a.rung_dir), a.arms, a.seeds, a.replicates)
    done = done_keys(out)
    todo = [c for c in all_cells if (st.model,) + c.key not in done]
    if a.order == "reverse":
        todo.reverse()
    skip = SkipSet(a.skip_from) if a.skip_from else None
    if skip is not None:
        todo = [c for c in todo if (st.model,) + c.key not in skip]
        logging.info("%s: %d cells found in --skip-from files at start", st.model, len(skip))
    n_done_before = len(all_cells) - len(todo)
    logging.info(
        "%s: %d cells, %d done, %d to run (settings %s, provider system prompt: %s)",
        st.model,
        len(all_cells),
        n_done_before,
        len(todo),
        st.extra_args,
        bool(st.system_prompt),
    )
    if a.dry_run:
        for c in todo[:5]:
            print(asdict(c) | {"prompt_path": str(c.prompt_path)})
        return 0

    client = make_client()

    def _run(cell: Cell) -> dict | None:
        if skip is not None and (st.model,) + cell.key in skip:
            return None
        return run_one(client, cell, st)

    rows: list[dict] = []
    skipped = 0
    assert fh is not None
    with fh, ThreadPoolExecutor(a.concurrency) as pool:
        futs = {pool.submit(_run, c): c for c in todo}
        for fut in as_completed(futs):
            c = futs[fut]
            row = fut.result()
            if row is None:
                skipped += 1
                continue
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            rows.append(row)
            logging.info(
                "%s %s s%d r%d %s (%s, %s out tok, %ss)",
                c.rung,
                c.arm,
                c.seed,
                c.rep,
                row["verdict"],
                row.get("finish_reason"),
                row.get("completion_tokens", "-"),
                row["elapsed_s"],
            )
    if rows:
        print(summarize(rows))
    failed = sum(r["verdict"] == "exception" for r in rows)
    missing = len(todo) - len(rows) - skipped
    if skipped:
        print(f"skipped {skipped} cells found in --skip-from files while running")
    print(
        f"cells {len(all_cells)}: done before {n_done_before}, scored now {len(rows) - failed}, "
        f"failed {failed}, missing {missing}"
    )
    return 1 if failed or missing else 0


def main(argv: list[str] | None = None) -> int:
    """Run the CLI sweep and return 1 when any cell is missing or failed, else 0."""
    a = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    os.environ["HORN_STREAM_COMPLETIONS"] = "1" if a.stream else "0"
    spec_key = a.spec_key or a.model
    st = Settings(
        model=a.model,
        spec_key=spec_key,
        extra_args={"max_tokens": a.max_tokens, "temperature": a.temperature}
        | thinking_args(spec_key, a.thinking),
        context_length=a.context_length,
        timeout=a.timeout,
        max_retries=a.max_retries,
        system_prompt=provider_system_prompt(spec_key) if a.thinking != "off" else None,
        scoring=a.scoring,
    )
    endpoint = a.endpoint.rstrip("/")
    return run_sweep(
        a,
        st,
        lambda: ChatClient(
            name="horn",
            env_prefix="HORN",
            connection=lambda _: (f"{endpoint}/chat/completions", a.api_key),
            context_length=lambda _: a.context_length,
            system_prompt=lambda _: st.system_prompt,
            retry_backoff_s=15,
            read_timeout_s=a.timeout,
        ),
    )


if __name__ == "__main__":
    sys.exit(main())
