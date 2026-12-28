"""Separate "wrong" from "wrongly formatted" when extracting an answer.

The eval prompts carry an explicit output contract ("exactly one integer and
nothing else"). A strict grader conflates a wrong answer with a right answer in
the wrong format: accepting only a bare integer rejects ``"Answer: 315"``, while
taking the FIRST integer silently scores ``"2520 // 8 = 315\\n\\n315"`` as 2520.

This module extracts the answer robustly and reports the contract violation
SEPARATELY (see the label constants below), so "how often was the model right?"
and "how often did it obey the instructions?" can be asked independently. That
split is load-bearing for the induction benchmarks: the ``noise_intens`` arm's
token-matched whitespace pad, meant to control only for LENGTH, measurably
degrades instruction following too.

A concluding integer wins over earlier ones, and a long response without any
integer gets `TRUNCATED`. Repetition collapse gets its own `DEGENERATE` label --
calling it a parse failure would misattribute the finding.
"""

import ast
import operator
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Optional

from smolbench.common import Answer, Numeric, QnA

# --- Violation labels -------------------------------------------------------
# None means the response obeyed the contract exactly; every other label names
# one specific way it did not, so the failure modes are counted separately
# instead of collapsing into "invalid".

#: Answer behind a lead-in, e.g. ``"Answer: 315"``. Violates "nothing else".
PREFIXED = "prefixed"
#: The answer is embedded in prose or reasoning rather than returned alone.
VERBOSE = "verbose"
#: Wrapped in markup/punctuation, e.g. ``\boxed{280}`` or ``**42**``.
MARKUP = "markup"
#: Several candidate answers that disagree; the last one is taken.
MULTIPLE_VALUES = "multiple-values"
#: Repetition collapse -- a long response built from a handful of characters.
DEGENERATE = "degenerate-repetition"
#: A long response without any integer (chain cut off mid-thought).
TRUNCATED = "truncated"
#: Nothing at all came back.
EMPTY = "empty"
#: Non-empty, but no answer could be extracted.
UNPARSEABLE = "unparseable"
#: An arithmetic expression instead of the integer it evaluates to, e.g.
#: ``"2520/2"`` where 1260 was wanted. Its own label because BOTH naive rules
#: get it wrong: first-integer scores the numerator, last-integer the divisor,
#: while the model actually answered correctly.
EXPRESSION = "unevaluated-expression"

# Beyond this length a response is prose/reasoning, not an answer: it is
# labelled `VERBOSE` or `TRUNCATED` rather than `PREFIXED` or `UNPARSEABLE`.
_LONG_RESPONSE = 200
#: How much of the tail counts as "the concluding statement".
_TAIL_WINDOW = 60
# Collapse is detected by these alphabet/vocabulary thresholds, NOT by a
# repeated-substring regex like (.+?)\1{9,}: a backreference only sees EXACT
# repeats, so it false-positives on benign formatting runs ("-" rules, "\n"
# pads -- shapes test_not_degenerate pins) yet misses vocabulary collapse that
# never repeats verbatim, and on long genuine prose (the common case) its
# backtracking measured ~100x slower than these set-size counts.
#: A long response built from this few distinct characters is collapse.
_DEGENERATE_ALPHABET = 3
_DEGENERATE_MIN_LEN = 500
#: Tail examined for a collapse that starts partway through a response: long
#: enough that ordinary repetition (a rule of dashes, a run of newlines) does
#: not trip it, short enough to catch a model that broke down near the end.
_DEGENERATE_TAIL = 400
#: Word-level collapse: how many trailing words to examine, and how few
#: distinct words among them mean the model is looping on a phrase. 60
#: consecutive words of genuine prose carry far more than 8 distinct tokens.
_DEGENERATE_MIN_WORDS = 60
_DEGENERATE_WORD_ALPHABET = 8
#: Whole-response vocabulary collapse. Llama-4-Maverick looped "## Step 1" for
#: thousands of words, then drifted into hallucinated text: neither its tail nor
#: its character alphabet looks wrong, yet it used 67 distinct words across
#: 4,746 (1.4%). Genuine reasoning of that length runs an order of magnitude
#: richer, so a ratio this low means the model stopped composing.
_DEGENERATE_RATIO_MIN_WORDS = 200
_DEGENERATE_WORD_RATIO = 0.05

#: Longest integer this module will convert. Python raises ValueError above
#: 4,300 digits (the int/str conversion limit) and a degenerating model does
#: emit numbers that long: one 20,379-digit run crashed grading and took a live
#: run down. The eval's answers are counts bounded by lcm(1..9) = 2520, so more
#: digits than this is not an answer under any reading.
_MAX_ANSWER_DIGITS = 40

_INT = re.compile(r"(-?\d+)")
_ANSWER_LEAD = re.compile(r"answer\s*[:\-=]*\s*\**\s*", re.IGNORECASE)


def _terminal(core: str) -> re.Pattern[str]:
    """Match ``core`` at the end of a text.

    A lead-in and closing punctuation are allowed.
    """
    return re.compile(
        r"(?:answer\s*[:\-=]*\s*)?\**\s*" + core + r"\s*[.!*\"'`]*\s*$",
        re.IGNORECASE,
    )


_TERMINAL_INT = _terminal(r"\\?boxed\{?\s*(-?\d+)\s*\}?\**")
#: The multi-integer tail check: like ``_TERMINAL_INT`` but the ``boxed``
#: markup itself is optional, so a plain concluding integer ("... = 315")
#: also counts as the stated result. ``_TERMINAL_INT`` keeps ``boxed``
#: mandatory because its fullmatch branch labels the whole response MARKUP.
_TERMINAL_ANSWER_INT = _terminal(r"(?:\\?boxed\{?\s*)?(-?\d+)\s*\}?\**")


@dataclass(frozen=True)
class ParseResult:
    """Extracted answer and contract compliance for one response.

    Attributes:
        value: Extracted answer, or None when nothing could be extracted.
        violation: Module violation label, or None when the response obeyed the
            contract exactly.
    """

    value: Optional[Answer]
    violation: Optional[str]


def is_degenerate(text: str) -> bool:
    """Return whether ``text`` is repetition collapse rather than an answer.

    Uses structural alphabet and vocabulary checks rather than exact-repeat
    regexes. Covers character-level collapse (from the start or after a genuine
    prefix via the tail check) and phrase-level collapse despite a broad
    character alphabet (the word checks). Misclassifying these would attribute a
    condition failure to ``TRUNCATED`` or ``MULTIPLE_VALUES``.
    """
    stripped = text.strip()
    # A long response collapsed from the start necessarily has a collapsed tail.
    if (
        len(stripped) >= _DEGENERATE_MIN_LEN
        and len(set(stripped[-_DEGENERATE_TAIL:])) <= _DEGENERATE_ALPHABET
    ):
        return True
    # Phrase-level looping: a long stretch drawing on a handful of words.
    words = stripped.split()
    if len(words) < _DEGENERATE_MIN_WORDS:
        return False
    word_tail = words[-_DEGENERATE_MIN_WORDS:]
    if len(set(word_tail)) <= _DEGENERATE_WORD_ALPHABET:
        return True
    # Whole-response vocabulary collapse, for a model that loops and then
    # wanders instead of looping all the way to the end.
    return (
        len(words) >= _DEGENERATE_RATIO_MIN_WORDS
        and len(set(words)) / len(words) <= _DEGENERATE_WORD_RATIO
    )


#: Characters a bare arithmetic expression may contain.
_ARITHMETIC_ONLY = re.compile(r"[\d\s+\-*/().]+")
#: Operators `_eval_arithmetic` will apply. Pow is deliberately excluded --
#: ``9**9**9`` is a denial-of-service, not an answer.
_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _eval_arithmetic(text: str) -> Optional[int]:
    """Evaluate a bare arithmetic expression, or return None.

    For example, ``"2520/2"`` -> 1260. Walks a validated AST instead of calling
    ``eval``, honoring only numeric literals, ``_BINARY_OPS``, and
    ``_UNARY_OPS`` so a hostile response cannot run code. Avoids third-party
    evaluators (``simpleeval``, ``asteval``) because they accept a wider surface
    (pow, names, comprehensions) than needed and runtime dependencies stay
    minimal.

    Returns:
        Integer value, or None for a malformed expression, division by zero, or
            a non-integral result (``2520/2 = 1260.0`` counts as integral).
    """
    if not _ARITHMETIC_ONLY.fullmatch(text) or not any(map(str.isdigit, text)):
        return None
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError, MemoryError):
        return None

    def evaluate(node):
        if isinstance(node, ast.Constant) and isinstance(
            node.value, (int, float)
        ):
            return node.value
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](evaluate(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
            left, right = evaluate(node.left), evaluate(node.right)
            return _BINARY_OPS[type(node.op)](left, right)
        raise ValueError("unsupported expression")

    try:
        value = evaluate(tree.body)
    except (ValueError, ZeroDivisionError, OverflowError, TypeError):
        return None
    return int(value) if value.is_integer() else None


def _safe_int(digits: str) -> Optional[int]:
    """Convert ``digits`` to int, or return None past ``_MAX_ANSWER_DIGITS``.

    Python raises ``ValueError`` on int/str conversion beyond 4,300 digits; the
    length guard prevents crashing grading.
    """
    return (
        int(digits) if len(digits.lstrip("-")) <= _MAX_ANSWER_DIGITS else None
    )


def _preamble(text: str) -> Optional[str]:
    """Classify a response that carries extra material around its answer."""
    return VERBOSE if len(text.strip()) > _LONG_RESPONSE else PREFIXED


def parse_numeric(text: str) -> ParseResult:
    """Extract an integer answer and classify contract compliance.

    The contract demands one integer and nothing else, so prose, markup, or a
    worked calculation around the number are violations. Worked calculations are
    dangerous because the first integer is an operand.
    """
    if not text or not text.strip():
        return ParseResult(None, EMPTY)
    if is_degenerate(text):
        return ParseResult(None, DEGENERATE)

    stripped = text.strip()

    if re.fullmatch(r"-?\d+", stripped):
        value = _safe_int(stripped)
        # Over-long is UNPARSEABLE, not DEGENERATE: is_degenerate already
        # judged the text above, and a varied out-of-range integer is not a
        # repetition collapse -- labeling it one would inflate the census.
        return ParseResult(value, None if value is not None else UNPARSEABLE)

    # A bare integer wearing markup or punctuation, e.g. "**42**" or '"42".'
    # Only the number is present, so only the "no punctuation" clause broke.
    # Then the same in answer markup, e.g. "\boxed{280}".
    wrapped = re.fullmatch(r"[\s*_`\"'.]*(-?\d+)[\s*_`\"'.]*", stripped)
    wrapped = wrapped or _TERMINAL_INT.fullmatch(stripped)
    if wrapped:
        return ParseResult(_safe_int(wrapped.group(1)), MARKUP)

    # A calculation rather than its result, e.g. "2520/2". Before any
    # integer-picking rule, each of which would score an operand instead.
    arithmetic = _eval_arithmetic(stripped)
    if arithmetic is not None:
        return ParseResult(arithmetic, EXPRESSION)

    ints = _INT.findall(stripped)
    if not ints:
        return ParseResult(
            None, TRUNCATED if len(stripped) > _LONG_RESPONSE else UNPARSEABLE
        )

    if len(ints) == 1:
        return ParseResult(_safe_int(ints[0]), _preamble(stripped))

    # Several integers: a concluding "Answer: N" or a terminal integer is the
    # result, the earlier ones are working. FIRST would score the working.
    terminal = _TERMINAL_ANSWER_INT.search(stripped[-_TAIL_WINDOW:])
    lead = _ANSWER_LEAD.search(stripped)
    stated = terminal or (lead and _INT.search(stripped, lead.end()))
    digits = stated.group(1) if stated else ints[-1]
    return ParseResult(_safe_int(digits), MULTIPLE_VALUES)


def parser_for(question: QnA) -> Callable[[str], ParseResult]:
    """Return the extractor matching ``question``'s answer type.

    Raises:
        TypeError: If this module has no extractor for ``question``'s type.
    """
    if isinstance(question, Numeric):
        return parse_numeric
    raise TypeError(f"no answer parser for {type(question).__name__}")


def parse_for(question: QnA, text: str) -> ParseResult:
    """Parse ``text`` with the extractor matching ``question``'s answer type.

    Raises:
        TypeError: If this module has no extractor for ``question``'s type.
    """
    return parser_for(question)(text)
