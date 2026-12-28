"""Test answer extraction and violation labels."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import pytest

from smolbench.common import Numeric, QnA, parsing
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
    is_degenerate,
    parse_for,
    parse_numeric,
)
from smolbench.common.quiz import COMPLIANT
from tests.fakes import raiser

RAMBLE = "Is that every position? No, wait -- let me recount the rules. "


@pytest.mark.parametrize(
    "text, value, violation",
    [
        ("2520", 2520, None),
        ("-7", -7, None),
        (" 42 ", 42, None),
        ("Answer: 315", 315, PREFIXED),
        ("Answer:\n315", 315, PREFIXED),
        (
            "x" * 400 + "\n\nthe listing says so.\n\nAnswer: 315",
            315,
            VERBOSE,
        ),
        ("**42**", 42, MARKUP),
        ('"42".', 42, MARKUP),
        ("\\boxed{280}", 280, MARKUP),
        # The terminal result wins: the first integer is an operand.
        ("2520 // 8 = 315\n\n315", 315, MULTIPLE_VALUES),
        (
            "The answer is computed as 2520 / 8 = 315",
            315,
            MULTIPLE_VALUES,
        ),
        ("2520/2", 1260, EXPRESSION),
        ("2520//2", 1260, EXPRESSION),
        ("1260 + 0", 1260, EXPRESSION),
        ("2520 - 5 * 2", 2510, EXPRESSION),
        # Varying digits are invalid, not repetition collapse.
        ("1234567890" * 5, None, UNPARSEABLE),
        ("", None, EMPTY),
        ("   ", None, EMPTY),
        ("no number here", None, UNPARSEABLE),
        (RAMBLE * 6, None, TRUNCATED),
    ],
)
def test_extraction(text, value, violation) -> None:
    result = parse_numeric(text)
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
    result = parse_numeric(text)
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
        + "\n\n42",
        "-" * 60 + "\n42",
        "42" + "\n" * 40,
    ],
)
def test_not_degenerate(text: str) -> None:
    """Genuine long reasoning and formatting runs are not collapse."""
    assert not is_degenerate(text)
    assert parse_numeric(text).violation != DEGENERATE


def test_grade_records_scores_and_compliance() -> None:
    """A recovered answer stays noncompliant; a falsy answer still scores."""
    assert parse_for(Numeric(prompt="p", answer=1), "Answer: 315").value == 315
    quiz = tuple(Numeric(prompt="q", answer=a) for a in (0, 7, 7, 7, 315))
    texts = (
        "0",
        "Answer: 7",
        "0" * 600,
        "Answer: 0",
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
    ) == (3, 1, 1)


def test_parse_for_refuses_a_question_type_without_a_parser() -> None:
    with pytest.raises(TypeError, match="no answer parser for QnA"):
        parse_for(QnA(prompt="q", answer="yes"), "yes")


@pytest.mark.parametrize("n_responses", [1, 3])
def test_grade_refuses_a_response_count_that_differs_from_the_quiz(
    n_responses: int,
) -> None:
    quiz = (Numeric(prompt="q", answer=1), Numeric(prompt="q", answer=0))
    with pytest.raises(
        ValueError, match="argument 2 is (shorter|longer) than argument 1"
    ):
        openai_compat.grade(quiz, [("1", None)] * n_responses, "stub-model")


def test_grade_survives_a_parser_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        parsing, "parse_for", raiser(RuntimeError("simulated parser bug"))
    )
    marks = openai_compat.grade(
        (Numeric(prompt="q", answer=1),), [("1", None)], "stub-model"
    )
    assert marks.marks[0].score is None
    assert marks.marks[0].compliance == "parser-error"
    assert marks.marks[0].response == "1"
