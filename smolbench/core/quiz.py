"""Question, grading, and YAML result types for evaluations."""

import os
import re
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any, Optional, Sequence, TypeAlias

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.emitter import Emitter, Indents
from ruamel.yaml.representer import SafeRepresenter
from ruamel.yaml.resolver import VersionedResolver, implicit_resolvers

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
                f"self.answer = {self.answer} of type {type(self.answer)} not bool"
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


# Result files are an append-only record that PyYAML wrote and older checkouts still read with it,
# so the classes below hold ruamel.yaml to PyYAML 6's scalar types and to its exact bytes.


class _Resolver(VersionedResolver):
    """PyYAML's implicit scalar types: YAML 1.1, except that ``y``, ``n`` and ``1e3`` are text."""

    processing_version = (1, 1)
    versioned_resolver: dict[str, list] = {}


_PYYAML_SCALARS = {
    "bool": r"(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$",
    "float": r"(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?"
             r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$",
    "int": r"(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+"
           r"|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$",
}
for _versions, _tag, _pattern, _first_chars in implicit_resolvers:
    if (1, 1) in _versions:
        _name = _tag.rpartition(":")[2]
        _rule = (_tag, re.compile(_PYYAML_SCALARS[_name]) if _name in _PYYAML_SCALARS else _pattern)
        for _char in _first_chars:
            _Resolver.versioned_resolver.setdefault(_char, []).append(_rule)


class _Constructor(SafeConstructor):
    """Timestamps as PyYAML builds them."""

    def construct_yaml_timestamp(self, node: Any, values: Any = None) -> Any:
        """Truncate past microseconds, where ruamel.yaml rounds, and leave the time zone unnamed."""
        node.value = re.sub(r"(\.[0-9]{6})[0-9]+", r"\1", node.value)
        value = super().construct_yaml_timestamp(node, values)
        if isinstance(value, datetime) and value.tzinfo is not None:
            value = value.replace(tzinfo=timezone(value.utcoffset()))
        return value


_Constructor.add_default_constructor("timestamp")


class _Representer(SafeRepresenter):
    """Floats as PyYAML writes them."""

    def represent_float(self, data: float) -> Any:
        """Write ``1e-05`` as ``1.0e-05``, since YAML 1.1 reads the former as text."""
        node = super().represent_float(data)
        if "." not in node.value:
            node.value = node.value.replace("e", ".0e", 1)
        return node


_Representer.add_representer(float, _Representer.represent_float)
# PyYAML refuses it; ruamel.yaml would write an ``!!omap``.
_Representer.add_representer(OrderedDict, _Representer.represent_undefined)


class _AlwaysEscapeFold(str):
    """Text whose folds in double quotes all get a backslash.

    ``Emitter.write_double_quoted`` leaves the backslash out when ``index`` finds a space ahead
    that makes it redundant; PyYAML always writes it.
    """

    def index(self, *_args: Any) -> int:
        raise ValueError


class _Indents(Indents):
    """Indents that put ``[]`` and ``{}`` one space after a list dash."""

    def seq_flow_align(self, *_args: Any) -> int:
        return 0


class _Emitter(Emitter):
    """PyYAML's quoting, spacing and line folding."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.indents = _Indents()

    def check_simple_key(self) -> bool:
        """Write an empty key after ``?``."""
        return super().check_simple_key() and getattr(self.event, "value", None) != ""

    def choose_scalar_style(self) -> str:
        """Write text that is not plain in single quotes where they can hold it, else in double ones."""
        if self.event.style:  # binary data, in a literal block
            return super().choose_scalar_style()
        if self.analysis is None:
            self.analysis = self.analyze_scalar(self.event.value)
        analysis = self.analysis
        in_key = self.simple_key_context
        if self.event.implicit[0] and not (in_key and (analysis.empty or analysis.multiline)):
            if analysis.allow_flow_plain if self.flow_level else analysis.allow_block_plain:
                return ""
        return "'" if analysis.allow_single_quoted and not (in_key and analysis.multiline) else '"'

    def process_scalar(self) -> None:
        """Write a list item one space after its dash, not at the indent."""
        self.sequence_context = False
        super().process_scalar()

    def write_double_quoted(self, text: str, split: bool = True) -> None:
        """Fold as PyYAML does; see ``_AlwaysEscapeFold``."""
        super().write_double_quoted(_AlwaysEscapeFold(text), split)

    def write_plain(self, text: str, split: bool = True) -> None:
        """Fold at the first single space past the width; ruamel.yaml folds before a word that would pass it."""
        if text and not self.whitespace:
            self.stream.write(" ")
            self.column += 1
        self.whitespace = self.indention = False
        for part in re.findall(" +|[^ ]+", text):
            if part == " " and self.column > self.best_width and split:
                self.write_indent()
                self.whitespace = self.indention = False
            else:
                self.stream.write(part)
                self.column += len(part)


def _yaml() -> YAML:
    yaml = YAML(typ="safe", pure=True)
    yaml.Resolver, yaml.Constructor = _Resolver, _Constructor
    yaml.Representer, yaml.Emitter = _Representer, _Emitter
    yaml.default_flow_style = yaml.allow_unicode = False
    yaml.indent = 4
    return yaml


def yaml_loads(text: str | bytes) -> Any:
    """Load a result file to the objects PyYAML's safe loader gives; a repeated key is an error."""
    return _yaml().load(text)


def yaml_dumps(data: Any) -> str:
    """Return the text of ``yaml.safe_dump(data, default_flow_style=False, indent=4)`` in PyYAML."""
    out = StringIO()
    _yaml().dump(data, out)
    return out.getvalue()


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

    # Plain YAML mappings avoid Python-object tags and unsafe loaders.

    def dumps(self) -> str:
        """Return a safe-loadable YAML mapping."""
        return yaml_dumps(asdict(self))

    def dump(self, path: Path) -> None:
        """Write YAML atomically to ``path``.

        Resume skips require intact existing files.
        """
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as file:
            file.write(self.dumps())
        os.replace(tmp, path)

    @classmethod
    def loads(cls, text: str) -> "Marks":
        """Load a YAML document written by this class."""
        data = yaml_loads(text)
        return cls(
            model=data["model"],
            marks=tuple(Mark(**m) for m in data["marks"]),
            date=data["date"],
            server_config=data["server_config"],
            regraded_from=data["regraded_from"],
        )

    @classmethod
    def load(cls, path: Path) -> "Marks":
        """Load YAML from `path`."""
        with open(path, encoding="utf-8") as file:
            text = file.read()
        return cls.loads(text)
