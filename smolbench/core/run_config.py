"""Load one named run of a YAML run file into the dataclass its driver declares.

A run file holds ``runs`` (name to parameters) and optional ``defaults`` under every run. The
dataclass is the whole schema: its annotations give the types the file may hold, a field without a
default is required, and ``metadata={"parse": f}`` validates or converts a value of the right type.
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
from pathlib import Path
from types import UnionType
from typing import Any, Callable, Optional, Sequence, Union, get_args, get_origin, get_type_hints

import yaml


class _NoDuplicateKeys(yaml.SafeLoader):
    """Refuse a mapping that repeats a key; plain YAML keeps the last one silently."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        if repeated := [key for key in keys if keys.count(key) > 1]:
            raise yaml.YAMLError(f"key {repeated[0]!r} appears twice (line {node.start_mark.line + 1})")
        return super().construct_mapping(node, deep)


def checked(accept: Callable[[Any], Any], rule: str) -> dict[str, Callable[[Any], Any]]:
    """Return field metadata that refuses a value failing ``accept``, stating ``rule``."""

    def parse(value: Any) -> Any:
        if not accept(value):
            raise ValueError(f"{value!r} {rule}")
        return value

    return {"parse": parse}


def _fits(value: Any, hint: Any) -> bool:
    """Whether ``value`` has type ``hint``; a bool is not a number, an int is a valid float."""
    if get_origin(hint) in (Union, UnionType):
        return any(_fits(value, option) for option in get_args(hint))
    if get_origin(hint) is list:
        return isinstance(value, list) and all(_fits(item, get_args(hint)[0]) for item in value)
    if isinstance(value, bool):
        return hint is bool
    return isinstance(value, (int, float) if hint is float else hint)


def _build[T](schema: type[T], values: dict[str, Any]) -> T:
    """Check ``values`` against ``schema`` and construct it; errors name the key."""
    fields, hints = {f.name: f for f in dataclasses.fields(schema)}, get_type_hints(schema)
    if unknown := [key for key in values if key not in fields]:
        raise ValueError(f"unknown key {unknown[0]!r}; the keys are {', '.join(fields)}")
    for key, field in fields.items():
        if key not in values:
            if field.default is field.default_factory is dataclasses.MISSING:
                raise ValueError(f"missing required key {key!r}")
        elif not _fits(values[key], hints[key]):
            raise ValueError(f"{key}: {values[key]!r} is not of type {field.type}")
        elif "parse" in field.metadata and values[key] is not None:
            try:
                values[key] = field.metadata["parse"](values[key])
            except (ValueError, argparse.ArgumentTypeError) as err:
                raise ValueError(f"{key}: {err}") from err
    return schema(**values)


def load_run[T](path: Path | str, name: Optional[str], schema: type[T]) -> T:
    """Return run ``name`` of the run file ``path``, its keys laid over ``defaults``.

    Raises:
        ValueError: On any problem; the message names the file, the run and the key.
    """
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_NoDuplicateKeys)  # noqa: S506
    except (yaml.YAMLError, ValueError) as err:
        raise ValueError(f"{path}: {err}") from err
    if not isinstance(data, dict) or not set(data) <= {"defaults", "runs"} or not isinstance(data.get("runs"), dict):
        raise ValueError(f"{path}: must hold a 'runs' mapping, optionally 'defaults', and nothing else")
    if name not in data["runs"]:
        problem = "no run name given" if name is None else f"no run {name!r}"
        raise ValueError("\n  ".join([f"{path}: {problem}; the runs are:", *map(str, data["runs"])]))
    try:
        return _build(schema, {**(data.get("defaults") or {}), **data["runs"][name]})
    except (TypeError, ValueError) as err:
        raise ValueError(f"{path}: run {name!r}: {err}") from err


def run_from_argv[T](schema: type[T], argv: Optional[Sequence[str]] = None) -> T:
    """Load the run that ``<config.yaml> <run-name>`` names; any error exits with code 1."""
    args = sys.argv[1:] if argv is None else argv
    if not 1 <= len(args) <= 2:
        sys.exit(f"usage: {Path(sys.argv[0]).name} <config.yaml> <run-name>")
    try:
        return load_run(args[0], args[1] if len(args) == 2 else None, schema)
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")
