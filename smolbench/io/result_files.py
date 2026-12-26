"""Result files, each one ``Marks`` as a YAML mapping, and their codec.

The codec holds those files to their bytes.
"""

import os
import re
from collections import OrderedDict
from dataclasses import asdict
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.emitter import Emitter, Indents
from ruamel.yaml.representer import SafeRepresenter
from ruamel.yaml.resolver import VersionedResolver, implicit_resolvers

from smolbench.common.quiz import Mark, Marks

# Result files are an append-only record that PyYAML wrote and older checkouts
# still read with it, so the classes below hold ruamel.yaml to PyYAML 6's scalar
# types and to its exact bytes.


class _Resolver(VersionedResolver):
    """PyYAML's implicit scalar types.

    They are those of YAML 1.1, except that ``y``, ``n`` and ``1e3`` are text.
    """

    processing_version = (1, 1)
    versioned_resolver: dict[str, list] = {}


_PYYAML_SCALARS = {
    "bool": (
        r"(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE"
        r"|on|On|ON|off|Off|OFF)$"
    ),
    "float": (
        r"(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?"
        r"|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?"
        r"|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
    ),
    "int": (
        r"(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)"
        r"|[-+]?0x[0-9a-fA-F_]+"
        r"|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$"
    ),
}
for _versions, _tag, _pattern, _first_chars in implicit_resolvers:
    if (1, 1) in _versions:
        _name = _tag.rpartition(":")[2]
        rule = (
            _tag,
            (
                re.compile(_PYYAML_SCALARS[_name])
                if _name in _PYYAML_SCALARS
                else _pattern
            ),
        )
        for _char in _first_chars:
            _Resolver.versioned_resolver.setdefault(_char, []).append(rule)


class _Constructor(SafeConstructor):
    """Timestamps as PyYAML builds them."""

    def construct_yaml_timestamp(self, node: Any, values: Any = None) -> Any:
        """Truncate past microseconds and leave the time zone unnamed.

        Where this truncates, ruamel.yaml rounds.
        """
        node.value = re.sub(r"(\.[0-9]{6})[0-9]+", r"\1", node.value)
        value = super().construct_yaml_timestamp(node, values)
        if isinstance(value, datetime) and value.tzinfo is not None:
            value = value.replace(tzinfo=timezone(value.utcoffset()))
        return value


_Constructor.add_default_constructor("timestamp")


class _Representer(SafeRepresenter):
    """Floats as PyYAML writes them."""

    def represent_float(self, data: float) -> Any:
        """Write ``1e-05`` as ``1.0e-05``.

        The reason is that YAML 1.1 reads the former as text.
        """
        node = super().represent_float(data)
        if "." not in node.value:
            node.value = node.value.replace("e", ".0e", 1)
        return node


_Representer.add_representer(float, _Representer.represent_float)
# PyYAML refuses it; ruamel.yaml would write an ``!!omap``.
_Representer.add_representer(OrderedDict, _Representer.represent_undefined)


class _AlwaysEscapeFold(str):
    """Text whose folds in double quotes all get a backslash.

    ``Emitter.write_double_quoted`` leaves the backslash out when ``index``
    finds a space ahead that makes it redundant; PyYAML always writes it.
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
        return (
            super().check_simple_key()
            and getattr(self.event, "value", None) != ""
        )

    def choose_scalar_style(self) -> str:
        """Write text that is not plain in single or double quotes.

        It goes in single quotes where they can hold it, else in double ones.
        """
        if self.event.style:  # binary data, in a literal block
            return super().choose_scalar_style()
        if self.analysis is None:
            self.analysis = self.analyze_scalar(self.event.value)
        analysis = self.analysis
        in_key = self.simple_key_context
        if self.event.implicit[0] and not (
            in_key and (analysis.empty or analysis.multiline)
        ):
            if (
                analysis.allow_flow_plain
                if self.flow_level
                else analysis.allow_block_plain
            ):
                return ""
        return (
            "'"
            if analysis.allow_single_quoted
            and not (in_key and analysis.multiline)
            else '"'
        )

    def process_scalar(self) -> None:
        """Write a list item one space after its dash, not at the indent."""
        self.sequence_context = False
        super().process_scalar()

    def write_double_quoted(self, text: str, split: bool = True) -> None:
        """Fold as PyYAML does; see ``_AlwaysEscapeFold``."""
        super().write_double_quoted(_AlwaysEscapeFold(text), split)

    def write_plain(self, text: str, split: bool = True) -> None:
        """Fold at the first single space past the width.

        ruamel.yaml folds before a word that would pass it.
        """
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
    """Load a result file to the objects PyYAML's safe loader gives.

    A repeated key is an error.
    """
    return _yaml().load(text)


def yaml_dumps(data: Any) -> str:
    """Return the text of ``yaml.safe_dump`` in PyYAML for ``data``.

    The call is ``yaml.safe_dump(data, default_flow_style=False, indent=4)``.
    """
    out = StringIO()
    _yaml().dump(data, out)
    return out.getvalue()


# Plain YAML mappings avoid Python-object tags and unsafe loaders.


def marks_to_yaml(marks: Marks) -> str:
    """Return ``marks`` as a safe-loadable YAML mapping."""
    return yaml_dumps(asdict(marks))


def marks_from_yaml(text: str) -> Marks:
    """Load a YAML document written by ``marks_to_yaml``."""
    data = yaml_loads(text)
    return Marks(
        model=data["model"],
        marks=tuple(Mark(**m) for m in data["marks"]),
        date=data["date"],
        server_config=data["server_config"],
        regraded_from=data["regraded_from"],
    )


def write_marks(marks: Marks, path: Path) -> None:
    """Write ``marks`` as YAML atomically to ``path``.

    Resume skips require intact existing files.
    """
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        file.write(marks_to_yaml(marks))
    os.replace(tmp, path)


def read_marks(path: Path) -> Marks:
    """Load the ``Marks`` of the result file ``path``."""
    with open(path, encoding="utf-8") as file:
        text = file.read()
    return marks_from_yaml(text)
