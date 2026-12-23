"""Load one named run of a YAML run file through the pydantic schema its driver declares.

A run file holds ``runs`` (name to parameters) and optional ``defaults`` under every run. The
driver's models, subclasses of ``RunModel``, are the whole schema; this module only reads the file,
picks the run and words the errors.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional, Sequence

import yaml
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError


class RunModel(BaseModel):
    """Base of run schemas: no type coercion (but an int is a valid float), no unknown keys, read-only."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class RunFile(RunModel):
    """The layout of a run file."""

    defaults: Optional[dict[str, Any]] = None
    runs: dict[str, dict[str, Any]]


class _NoDuplicateKeys(yaml.SafeLoader):
    """Refuse a mapping that repeats a key; plain YAML keeps the last one silently."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        if repeated := [key for key in keys if keys.count(key) > 1]:
            raise yaml.YAMLError(f"key {repeated[0]!r} appears twice (line {node.start_mark.line + 1})")
        return super().construct_mapping(node, deep)


def _validate(schema: Any, data: Any, where: str) -> Any:
    """Validate ``data``; the error has one line per problem, ``<key>: <problem>``, under ``where``."""
    try:
        return TypeAdapter(schema).validate_python(data)
    except ValidationError as err:
        lines = [where + ":"]
        for error in err.errors():
            got = "" if isinstance(error["input"], dict) else f", got {error['input']!r}"
            lines.append(": ".join(filter(None, [".".join(map(str, error["loc"])), error["msg"] + got])))
        raise ValueError("\n  ".join(lines)) from err


def load_run(path: Path | str, name: Optional[str], schema: Any) -> Any:
    """Return run ``name`` of the run file ``path``, its keys laid over ``defaults``.

    Args:
        path: The run file.
        name: A key of ``runs``.
        schema: A ``RunModel`` subclass, or a discriminated union of them. Pydantic starts the keys
            it reports for a union with the value of the discriminator (``horn.reps``).

    Raises:
        ValueError: On any problem; the message names the file, the run and every offending key.
    """
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_NoDuplicateKeys)  # noqa: S506
    except (yaml.YAMLError, ValueError) as err:
        raise ValueError(f"{path}: {err}") from err
    file = _validate(RunFile, data, str(path))
    if name not in file.runs:
        problem = "no run name given" if name is None else f"no run {name!r}"
        raise ValueError("\n  ".join([f"{path}: {problem}; the runs are:", *file.runs]))
    return _validate(schema, {**(file.defaults or {}), **file.runs[name]}, f"{path}: run {name!r}")


def run_from_argv(schema: Any, argv: Optional[Sequence[str]] = None) -> Any:
    """Load the run that ``<config.yaml> <run-name>`` names; any error exits with code 1."""
    args = sys.argv[1:] if argv is None else argv
    if not 1 <= len(args) <= 2:
        sys.exit(f"usage: {Path(sys.argv[0]).name} <config.yaml> <run-name>")
    try:
        return load_run(args[0], args[1] if len(args) == 2 else None, schema)
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")
