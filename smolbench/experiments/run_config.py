"""Load one named run of a YAML run file through the pydantic schema its driver declares.

A run file holds ``runs`` (name to parameters) and optional ``defaults`` under every run. The
driver's models, subclasses of ``RunModel``, are the schema, and the whole file is validated
into ``RunFile`` before any run is used.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from ruamel.yaml import YAML, YAMLError


class RunModel(BaseModel):
    """Base of run schemas: no type coercion (but an int is a valid float), no unknown keys, read-only."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class RunFile[Run](RunModel):
    """A run file: every named run, already laid over ``defaults``."""

    defaults: dict[str, Any] = {}
    runs: dict[str, Run]

    @model_validator(mode="before")
    @classmethod
    def _lay_runs_over_defaults(cls, data: Any) -> Any:
        try:
            return {**data, "runs": {name: {**data.get("defaults", {}), **run} for name, run in data["runs"].items()}}
        except (AttributeError, KeyError, TypeError):
            return data  # not the layout; the field checks say what is wrong


def load_run(path: Path | str, name: Optional[str], schema: Any) -> Any:
    """Return run ``name`` of the run file ``path``.

    Args:
        path: The run file.
        name: A key of ``runs``.
        schema: A ``RunModel`` subclass, or a discriminated union of them.

    Raises:
        ValueError: On any problem in the file, with one line per offending key
            (``runs.<name>.<key>: <problem>``), or when ``name`` is not a run of it.
    """
    try:
        # ruamel.yaml refuses a repeated key; PyYAML and pydantic would keep the last one silently.
        data = YAML(typ="safe").load(Path(path).read_text(encoding="utf-8"))
        runs = RunFile[schema].model_validate(data).runs
    except ValidationError as err:
        lines = (f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in err.errors())
        raise ValueError("\n  ".join([f"{path}:", *lines])) from err
    except (YAMLError, ValueError) as err:
        raise ValueError(f"{path}: {err}") from err
    if name not in runs:
        problem = "no run name given" if name is None else f"no run {name!r}"
        raise ValueError("\n  ".join([f"{path}: {problem}; the runs are:", *runs]))
    return runs[name]


def run_from_argv(schema: Any, argv: Optional[Sequence[str]] = None, switches: Sequence[str] = ()) -> Any:
    """Load the run that the command line names; any error exits with code 1.

    The command line is ``[<config.yaml> [<run-name>]]`` and nothing else: with no file the run is
    the schema's defaults. ``switches`` are the only options a driver may take (``--approved``,
    ``--dry-run``, ``--terminate``): words that authorize or withhold an action for this launch
    alone, which a copied run file must not carry.

    Returns:
        The run, or ``(run, switches given)`` when the driver declares switches.
    """
    words = list(sys.argv[1:] if argv is None else argv)
    given = frozenset(word for word in words if word in switches)
    words = [word for word in words if word not in switches]
    if len(words) > 2 or any(word.startswith("-") for word in words):
        sys.exit(f"usage: {Path(sys.argv[0]).name} [<config.yaml> [<run-name>]] {' '.join(f'[{s}]' for s in switches)}".rstrip())
    try:
        if words:
            run = load_run(words[0], words[1] if len(words) == 2 else None, schema)
        else:
            run = RunFile[schema].model_validate({"runs": {"defaults": {}}}).runs["defaults"]
    except ValidationError as err:
        sys.exit("error: no run file given, and the defaults are not a run:\n  " + "\n  ".join(
            f"{'.'.join(map(str, e['loc'][2:]))}: {e['msg']}" for e in err.errors()))
    except (OSError, ValueError) as err:
        sys.exit(f"error: {err}")
    return (run, given) if switches else run
