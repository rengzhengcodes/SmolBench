"""Extract the scored proof from a model's answer text.

Two scoring modes differ only in how the final proof block is found:

- `iclr`: The last contiguous run of step lines. Any non-step line ends it, dropping earlier steps
  separated by prose (echoed instructions, quoted rules, comments). This is the rule used for the
  ICLR 2027 submission's Horn table.
- `default`: Same block, but skips prose lines between step lines because the checker already
  ignores them. A separator still ends the block so drafts above it are not scored: a code fence,
  a reasoning close tag (`</think>`, `[/THINK]`), a horizontal rule (`--` or longer, `***`,
  `___`), or a markdown heading.

In both modes, trailing prose after the last step is skipped. In `iclr` mode, two consecutive
fences (closing one block and opening another) end the block so a fenced draft above a fenced
final proof is not scored.
"""

from __future__ import annotations

import re
from dataclasses import asdict

from .checker import _STEP_RE, verify
from .render import Rendered
from .theory import Theory

#: Scoring modes, see the module docstring.
SCORING_MODES = ("iclr", "default")
DEFAULT_SCORING = "default"

_THINK_BLOCK_RE = re.compile(
    r"<think>.*?</think>|\[THINK\].*?\[/THINK\]", re.DOTALL | re.IGNORECASE
)
_FENCE_RE = re.compile(r"^\s*```")
_LINE_DECOR_RE = re.compile(r"^[\s>*`_-]+|[\s*`_]+$")
#: Lines that end a ``default`` block: reasoning close tags, horizontal rules, headings.
_SEPARATOR_RE = re.compile(
    r"^(?:.*(?:</think>|\[/THINK\]).*|(?:-\s*){2,}|(?:\*\s*){3,}|(?:_\s*){3,}|#{1,6}\s.*)$",
    re.IGNORECASE,
)


def strip_reasoning(text: str) -> str:
    """Remove inline reasoning blocks (`<think>` and Ministral's `[THINK]`)."""
    return _THINK_BLOCK_RE.sub("", text)


def step_text(line: str) -> str | None:
    """Return the step in `line` with list markers, quotes, and backticks removed, or None."""
    s = _LINE_DECOR_RE.sub("", line.strip())
    return s if _STEP_RE.match(s) else None


def final_proof_block(text: str, scoring: str = DEFAULT_SCORING) -> str:
    """Return the final block of proof-step lines in `text` under `scoring`.

    Returns `""` (verdict `no_answer`) when no step line is present.

    Raises:
        ValueError: If `scoring` is not in `SCORING_MODES`.
    """
    if scoring not in SCORING_MODES:
        raise ValueError(f"unknown scoring mode {scoring!r}; expected one of {SCORING_MODES}")
    lines = text.rstrip().splitlines()
    block: list[str] = []
    fences = 0
    for line in reversed(lines):
        s = line.strip()
        if not s:
            continue
        if _FENCE_RE.match(s):
            fences += 1
            if block and (fences >= 2 or scoring == "default"):
                break
            continue
        step = step_text(s)
        if step is None:
            if block and (scoring == "iclr" or _SEPARATOR_RE.match(s)):
                break
            continue
        fences = 0
        block.append(step)
    if not block:
        return ""
    return "\n".join(reversed(block)) + "\n"


def extract_answer(content: str, scoring: str = DEFAULT_SCORING) -> str:
    """Return the proof block of `content` after inline reasoning is removed."""
    return final_proof_block(strip_reasoning(content or ""), scoring)


def verdict_fields(
    theory: Theory,
    rendered: Rendered,
    content: str,
    finish_reason: str,
    scoring: str = DEFAULT_SCORING,
) -> dict:
    """Return the verdict fields a result row stores for a finished response.

    Args:
        finish_reason: `length` scores as `length`. An empty or missing value, as in a stored
            row without one, counts as `stop`.
    """
    answer = extract_answer(content, scoring)
    fields = asdict(verify(theory, rendered, answer, finish_reason or "stop"))
    del fields["step_lines"]
    return {"answer": answer} | fields | {"scoring": scoring}
