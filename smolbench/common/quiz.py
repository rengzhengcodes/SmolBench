"""Question and grading types for evaluations."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, TypeAlias

Answer: TypeAlias = bool | int | str


@dataclass(frozen=True)
class QnA:
    """A quiz question and its ground truth answer."""

    #: Model prompt.
    prompt: str
    #: Expected answer.
    answer: Answer

    @staticmethod
    def condition(ans: str) -> Answer:
        """Convert a raw response."""
        return ans

    def score(self, ans: Answer) -> bool:
        """Return whether `ans` is correct."""
        return ans == self.answer


@dataclass(frozen=True)
class ToF(QnA):
    """A true/false question."""

    def __post_init__(self) -> None:
        if not isinstance(self.answer, bool):
            raise ValueError(
                f"self.answer = {self.answer} of type {type(self.answer)} "
                "not bool"
            )

    @staticmethod
    def condition(ans: str) -> bool:
        """Convert a raw response to a boolean.

        Strips non-letters and accepts only ``true`` or ``false``.
        """
        # `isalpha` retains Unicode letters without a maintained charset.
        cleaned_ans = "".join([char for char in ans if char.isalpha()])
        match cleaned_ans.lower():
            case "false":
                return False
            case "true":
                return True
            case _:
                raise ValueError(f"'{ans}' is not a bool.")


@dataclass(frozen=True)
class Numeric(QnA):
    """An integer-answer question."""

    def __post_init__(self) -> None:
        if not isinstance(self.answer, int):
            raise ValueError(f"self.answer = {self.answer} is not int")

    @staticmethod
    def condition(ans: str) -> int:
        """Extract the first integer from ``ans``.

        First-match handles responses that include working.
        """
        m = re.search(r"-?\d+", ans)
        if m is None:
            raise ValueError(f"No integer found in '{ans}'")
        return int(m.group())


Quiz: TypeAlias = Sequence[QnA]


#: Compliance label, explicit to prevent truthiness inversions.
COMPLIANT = "compliant"


@dataclass(frozen=True)
class Mark:
    """One question's grading result."""

    #: Model prompt.
    query: str
    #: Expected answer.
    answer: Answer
    #: Raw response content.
    response: str
    #: `1` correct, `0` incorrect, or `None` invalid.
    score: Optional[int]
    #: Format label, independent of correctness.
    compliance: str
    #: Returned reasoning, if any.
    reasoning: Optional[str] = None


@dataclass(frozen=True)
class Marks:
    """One model's grading result across a full quiz."""

    #: Evaluated model.
    model: str
    #: Per-question results.
    marks: tuple[Mark, ...]
    #: Run date.
    date: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    #: Serving-stack snapshot.
    server_config: Optional[dict] = None
    #: Source run timestamp; S3 logs are append-only.
    regraded_from: Optional[str] = None

    @property
    def correct(self) -> int:
        """Return the number of correct marks."""
        return sum(1 for m in self.marks if m.score == 1)

    @property
    def incorrect(self) -> int:
        """Return the number of incorrect marks."""
        return sum(1 for m in self.marks if m.score == 0)

    @property
    def invalid(self) -> int:
        """Return the number of invalid marks."""
        return sum(1 for m in self.marks if m.score is None)

    @property
    def noncompliant(self) -> int:
        """Count format violations independent of correctness."""
        return sum(1 for m in self.marks if m.compliance != COMPLIANT)
