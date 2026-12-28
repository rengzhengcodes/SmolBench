"""Question and grading types for evaluations."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, TypeAlias

Answer: TypeAlias = int | str


@dataclass(frozen=True)
class QnA:
    """A quiz question and its ground truth answer."""

    #: Model prompt.
    prompt: str
    #: Expected answer.
    answer: Answer

    def score(self, ans: Answer) -> bool:
        """Return whether `ans` is correct."""
        return ans == self.answer


@dataclass(frozen=True)
class Numeric(QnA):
    """An integer-answer question."""

    def __post_init__(self) -> None:
        if not isinstance(self.answer, int):
            raise ValueError(f"self.answer = {self.answer} is not int")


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
