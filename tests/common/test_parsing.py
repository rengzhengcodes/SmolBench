"""Test answer extraction and violation labels."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import pytest

from smolbench.common import Numeric, ToF, parsing
from smolbench.serving import client as openai_compat
from smolbench.common.parsing import (
    DEGENERATE,
    EMPTY,
    EXPRESSION,
    MARKUP,
    MULTIPLE_VALUES,
    PREFIXED,
    TRUNCATED,
    UNPARSEABLE,
    VERBOSE,
    WRONG_LEXICON,
    is_degenerate,
    parse_for,
    parse_numeric,
    parse_tof,
)
from smolbench.common.quiz import COMPLIANT
from tests.fakes import raiser

RAMBLE = "Is 191 less than 1019? No, wait -- let me recount the intervals. "


@pytest.mark.parametrize(
    "parse, text, value, violation",
    [
        (parse_tof, "True", True, None),
        (parse_tof, "False", False, None),
        (parse_tof, "true", True, None),
        (parse_tof, "  False  ", False, None),
        (parse_tof, "Answer: False", False, PREFIXED),
        (parse_tof, "Answer:\nFalse", False, PREFIXED),
        (parse_tof, "**False**", False, MARKUP),
        (parse_tof, '"True".', True, MARKUP),
        (parse_tof, "Yes", True, WRONG_LEXICON),
        (parse_tof, "No", False, WRONG_LEXICON),
        (
            parse_tof,
            "x" * 400 + "\n\nno entry says so.\n\nAnswer: False",
            False,
            VERBOSE,
        ),
        (parse_tof, "True, no wait, False", False, MULTIPLE_VALUES),
        (parse_tof, "   ", None, EMPTY),
        (parse_tof, "maybe?", None, UNPARSEABLE),
        (parse_tof, RAMBLE * 6, None, TRUNCATED),
        (parse_numeric, "2520", 2520, None),
        (parse_numeric, "-7", -7, None),
        (parse_numeric, " 42 ", 42, None),
        (parse_numeric, "Answer: 315", 315, PREFIXED),
        (parse_numeric, "**42**", 42, MARKUP),
        (parse_numeric, "\\boxed{280}", 280, MARKUP),
        # The terminal result wins: the first integer is an operand.
        (parse_numeric, "2520 // 8 = 315\n\n315", 315, MULTIPLE_VALUES),
        (
            parse_numeric,
            "The answer is computed as 2520 / 8 = 315",
            315,
            MULTIPLE_VALUES,
        ),
        (parse_numeric, "2520/2", 1260, EXPRESSION),
        (parse_numeric, "2520//2", 1260, EXPRESSION),
        (parse_numeric, "1260 + 0", 1260, EXPRESSION),
        (parse_numeric, "2520 - 5 * 2", 2510, EXPRESSION),
        # Varying digits are invalid, not repetition collapse.
        (parse_numeric, "1234567890" * 5, None, UNPARSEABLE),
        (parse_numeric, "", None, EMPTY),
        (parse_numeric, "no number here", None, UNPARSEABLE),
    ],
)
def test_extraction(parse, text, value, violation) -> None:
    result = parse(text)
    assert (type(result.value), result.value) == (type(value), value)
    assert result.violation == violation


def test_numeric_refuses_unsafe_or_ill_formed_expressions() -> None:
    for text in ("9**9**9", "2520/0", "2520/7.5abc"):
        assert parse_numeric(text).violation not in (EXPRESSION, None), text
    # A validated AST walk: nothing in a response is ever executed.
    for text in ("__import__('os').system('echo hi')", "open('/etc/passwd')"):
        assert parsing._eval_arithmetic(text) is None


def test_an_absurdly_long_integer_yields_no_answer() -> None:
    """Past 4,300 digits ``int`` raises, and that crashed grading once."""
    for text in ("The count is " + "0" * 20379 + " items", "1234567890" * 2038):
        result = parse_numeric(text)
        assert result.value is None and result.violation is not None


def test_agrees_with_strict_parsers() -> None:
    for text in ("True", "False", "FALSE", "  true "):
        assert parse_tof(text).value == ToF.condition(text)
    for text in ("2520", "-7", "0"):
        assert parse_numeric(text).value == Numeric.condition(text)


@pytest.mark.parametrize(
    "text",
    [
        "0" * 24576,
        "Okay, let me work through the intervals carefully. " * 5 + "‐" * 16000,
        "## Step 1\n\n" * 300,
        "## Step 1\n\n" * 400
        + " ".join(f"unrelated token {i}" for i in range(20))
        + "\n\nThe final answer is: 1",
    ],
)
def test_degenerate(text: str) -> None:
    """Repetition collapse yields no answer to avoid false recovery."""
    for result in (parse_numeric(text), parse_tof(text)):
        assert result.value is None
        assert result.violation == DEGENERATE


@pytest.mark.parametrize(
    "text",
    [
        " ".join(
            f"consider interval {i} where colour {i % 7} held the role"
            f" until year {i * 3}"
            for i in range(300)
        ),
        " ".join(
            f"in year {i} the role passed to colour {i % 5}" for i in range(40)
        )
        + "\n\nFalse",
        "-" * 60 + "\nTrue",
        "True" + "\n" * 40,
    ],
)
def test_not_degenerate(text: str) -> None:
    """Genuine long reasoning and formatting runs are not collapse."""
    assert not is_degenerate(text)
    assert parse_tof(text).violation != DEGENERATE


def test_grade_records_scores_and_compliance() -> None:
    """Each question type gets its own parser.

    A recovered answer stays noncompliant.
    """
    assert parse_for(ToF(prompt="p", answer=True), "Answer: True").value is True
    assert parse_for(Numeric(prompt="p", answer=1), "Answer: 315").value == 315
    quiz = (
        *(ToF(prompt="q", answer=a) for a in (False, True, True, True)),
        Numeric(prompt="n", answer=315),
    )
    texts = (
        "False",
        "Answer: True",
        "0" * 600,
        "Answer: False",
        "2520 // 8 = 315",
    )
    marks = openai_compat.grade(
        quiz, [(text, None) for text in texts], "stub-model"
    )
    assert [m.score for m in marks.marks] == [1, 1, None, 0, 1]
    assert [m.compliance for m in marks.marks] == [
        COMPLIANT,
        PREFIXED,
        DEGENERATE,
        PREFIXED,
        MULTIPLE_VALUES,
    ]
    assert (
        marks.correct,
        marks.incorrect,
        marks.invalid,
        marks.noncompliant,
    ) == (3, 1, 1, 4)


@pytest.mark.parametrize("n_responses", [1, 3])
def test_grade_refuses_a_response_count_that_differs_from_the_quiz(
    n_responses: int,
) -> None:
    quiz = (ToF(prompt="q", answer=True), ToF(prompt="q", answer=False))
    with pytest.raises(
        ValueError, match="argument 2 is (shorter|longer) than argument 1"
    ):
        openai_compat.grade(quiz, [("True", None)] * n_responses, "stub-model")


def test_grade_survives_a_parser_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        parsing, "parse_for", raiser(RuntimeError("simulated parser bug"))
    )
    marks = openai_compat.grade(
        (ToF(prompt="q", answer=True),), [("True", None)], "stub-model"
    )
    assert marks.marks[0].score is None
    assert marks.marks[0].compliance == "parser-error"
    assert marks.marks[0].response == "True"
