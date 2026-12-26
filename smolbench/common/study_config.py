"""Load the committed study configuration.

Consumers resolve environment overrides at different times.
"""

from __future__ import annotations

import functools
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

#: Resolved relative to this module's own file, not the caller's cwd.
_DEFAULT_CONFIG_PATH = Path(__file__).resolve().with_name("study_config.toml")


def _check(ok: bool, rule: str, value: Any) -> None:
    """Raise a ``ValueError`` naming the broken config `rule` unless `ok`."""
    if not ok:
        raise ValueError(f"study_config.toml {rule}, got {value!r}")


def _check_int(name: str, value: Any, floor: int) -> None:
    """Require an integer of at least `floor`."""
    # ``bool`` is a subclass of ``int``: ``seed = true`` is a typo, not a seed.
    _check(
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= floor,
        f"{name} must be an integer >= {floor}",
        value,
    )


@dataclass(frozen=True)
class ResultsConfig:
    """Results bucket configuration; its region applies only to that bucket."""

    bucket: str
    region: str
    base_prefix: str


@dataclass(frozen=True)
class FleetConfig:
    """EC2 fleet configuration; standalone tags protect standalone boxes."""

    regions: "tuple[str, ...]"
    tag_prefix: str
    standalone_tag: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "regions", tuple(self.regions))


@dataclass(frozen=True)
class RosterConfig:
    """Read-only roster and tags to protect cached configuration."""

    families: "Mapping[str, tuple[str, ...]]"
    tags: "Mapping[str, str]"

    def __post_init__(self) -> None:
        # TOML declaration order is ladder order.
        families = {name: tuple(rungs) for name, rungs in self.families.items()}
        tags = dict(self.tags)
        members = [key for rungs in families.values() for key in rungs]
        if sorted(members) != sorted(tags):
            raise ValueError(
                "study_config.toml [roster]: [roster.tags] must name each "
                "[roster.families] member exactly once, and no checkpoint may "
                "be in more than one family; families list "
                f"{sorted(members)}, tags name {sorted(tags)}"
            )
        # Unique tags prevent silent merging of two result lanes.
        _check(
            len(set(tags.values())) == len(tags),
            "[roster.tags] must be unique, or two checkpoints share one "
            "analysis directory",
            tags,
        )
        # One rung count for the whole ladder: the contrast tiers assume it, and
        # a ladder contrast needs two rungs to compare.
        counts = {name: len(rungs) for name, rungs in families.items()}
        _check(
            len(set(counts.values())) == 1 and min(counts.values()) >= 2,
            "[roster.families] declares no family or unequal rung counts; "
            "every family needs the same number, at least two rungs",
            counts,
        )
        object.__setattr__(self, "families", MappingProxyType(families))
        object.__setattr__(self, "tags", MappingProxyType(tags))

    @property
    def n_rungs(self) -> int:
        """Rungs per family.

        Every family lists this many, so it is one number.
        """
        return len(next(iter(self.families.values())))


@dataclass(frozen=True)
class StudyParams:
    """Collection parameters the driver and the analysis chain share."""

    n_replicates: int
    base_seed: int
    n_harmonics: int

    def __post_init__(self) -> None:
        _check_int("[study] n_replicates", self.n_replicates, 1)
        _check_int("[study] base_seed", self.base_seed, 0)
        _check_int("[study] n_harmonics", self.n_harmonics, 1)

    @property
    def all_seeds(self) -> range:
        """Every replicate seed of the study, before any sharding."""
        return range(self.base_seed, self.base_seed + self.n_replicates)


@dataclass(frozen=True)
class AnalysisParams:
    """Analysis-wide statistical knobs."""

    seed: int
    alpha: float
    power_targets: "tuple[float, ...]"
    equivalence_deltas: "tuple[float, ...]"

    def __post_init__(self) -> None:
        _check_int("[analysis] seed", self.seed, 0)
        _check(
            0 < self.alpha < 1, "[analysis] alpha must be in (0, 1)", self.alpha
        )
        for name in ("power_targets", "equivalence_deltas"):
            values = tuple(float(v) for v in getattr(self, name))
            _check(
                bool(values)
                and all(0 < v < 1 for v in values)
                and list(values) == sorted(set(values)),
                f"[analysis] {name} must be a non-empty ascending list of "
                "values in (0, 1)",
                list(values),
            )
            object.__setattr__(self, name, values)
        # power_analysis._print_sizing_table hard-codes two R columns
        # (POWER_TARGETS[0], POWER_TARGETS[1]).
        _check(
            len(self.power_targets) == 2,
            "[analysis] power_targets must list exactly two levels",
            list(self.power_targets),
        )


@dataclass(frozen=True)
class StudyConfig:
    """The whole committed study config.

    It holds the results bucket, fleet, roster, study, analysis.
    """

    results: ResultsConfig
    fleet: FleetConfig
    roster: RosterConfig
    study: StudyParams
    analysis: AnalysisParams


def load_study_config(path: Optional[Path] = None) -> StudyConfig:
    """Load and validate the study configuration.

    Cached configurations remain immutable because they are shared.

    Args:
        path: Config path; ``None`` is the committed file. Equivalent paths
            share one load.

    Raises:
        ValueError: If an entry is missing, unexpected, or invalid.
    """
    return _load_cached(
        (_DEFAULT_CONFIG_PATH if path is None else path).resolve()
    )


@functools.lru_cache(maxsize=None)
def _load_cached(resolved_path: Path) -> StudyConfig:
    """Parse and validate the TOML at an already resolved path."""
    with resolved_path.open("rb") as fh:
        data = tomllib.load(fh)
    try:
        return StudyConfig(
            results=ResultsConfig(**data["results"]),
            fleet=FleetConfig(**data["fleet"]),
            roster=RosterConfig(**data["roster"]),
            study=StudyParams(**data["study"]),
            analysis=AnalysisParams(**data["analysis"]),
        )
    except (KeyError, TypeError) as err:
        raise ValueError(
            f"study_config.toml: missing or unexpected entry: {err}"
        ) from err


def roster_keys() -> "tuple[str, ...]":
    """Return checkpoint keys in ladder order."""
    return tuple(
        key
        for rungs in load_study_config().roster.families.values()
        for key in rungs
    )


def tag_for(key: str) -> str:
    """Return ``key``'s short analysis tag.

    Args:
        key: Roster checkpoint spec key.

    Raises:
        KeyError: If ``key`` is not in the roster.
    """
    return load_study_config().roster.tags[key]


def thinking_toggle(key: str) -> dict[str, Any]:
    """Return the request arguments that switch on a checkpoint's thinking.

    The checkpoint is ``key``. Ministral needs no toggle, because the system
    prompt in its deploy spec turns thinking on; DeepSeek spells it
    ``thinking``; the rest take ``enable_thinking``. Gemma-4 and EXAONE default
    thinking off, so their ``True`` is load-bearing. Detecting the toggle from
    each model's Hugging Face chat template instead is issue #65.

    Args:
        key: Roster checkpoint spec key; membership is the caller's to check.
    """
    if key.startswith("ministral"):
        return {}
    flag = "thinking" if key.startswith("deepseek") else "enable_thinking"
    return {"chat_template_kwargs": {flag: True}}
