"""Settings that make an induction run ask about another periodic pattern.

``PatternOptions`` is the ``pattern`` key of the fleet and shard run files and
the value of ``INDUCTION_PATTERN``, through which they reach the driver. The
default is the published pattern, and any other needs an experiment name.
"""

from __future__ import annotations

import os
from typing import Optional

from pydantic import Field, model_validator

from smolbench.common.study_config import load_study_config
from smolbench.experiments.run_config import RunModel
from smolbench.induction.periodic import PeriodicConfig

#: Variable that carries the settings to the driver, as JSON.
PATTERN_ENV = "INDUCTION_PATTERN"
#: Experiment name of the published study: its folder under ``notebooks/`` and
#: the first segment of its keys in the results bucket.
PUBLISHED_EXPERIMENT = "induction"


class PatternOptions(RunModel):
    """The pattern that a run asks about, and the name its results go under.

    A result's key holds the experiment, model, seed and arm, but not the
    pattern. So another pattern under the published name would count as the
    published study's replicates, in an append-only bucket.
    """

    #: Experiment name of the results. Required with any key below, and refused
    #: without one. The form keeps it apart from every folder of ``notebooks/``.
    experiment: Optional[str] = Field(
        None, pattern=r"^induction-[A-Za-z0-9][A-Za-z0-9._-]*$", max_length=64
    )
    #: One period per harmonic of the study; null is 1, 2, ... Needs
    #: ``expect_seq_len``.
    periods: Optional[list[int]] = None
    #: Least common multiple of ``periods``: the number of positions listed.
    expect_seq_len: Optional[int] = None
    #: One label per harmonic, for the periods in ascending order; null draws
    #: new ones for each seed. The labels are all that a seed changes in a
    #: prompt, so with fixed ones every replicate has the same prompts.
    labels: Optional[list[str]] = None
    #: Text between the labels of one position.
    sep: str = PeriodicConfig.sep

    @model_validator(mode="after")
    def _check_the_pattern_and_its_name(self) -> PatternOptions:
        # Nine coprime periods repeat after 9,699,690 positions at the least,
        # which fits no context, so the length must be a decision.
        if self.periods is not None and self.expect_seq_len is None:
            raise ValueError(
                "periods needs expect_seq_len, their least common multiple"
            )
        study = load_study_config().study
        # Every seed: a separator can occur in the random labels of one alone,
        # which would stop the run on a billed box.
        for seed in study.all_seeds:
            self.config(study.n_harmonics, seed)
        changed = self.model_dump(exclude={"experiment"}, exclude_defaults=True)
        if changed and self.experiment is None:
            raise ValueError(
                f"{", ".join(changed)}: not the published pattern, so "
                "experiment must name where the results go, such as "
                "induction-<name>"
            )
        if self.experiment is not None and not changed:
            raise ValueError(
                f"experiment {self.experiment!r} names another pattern, but "
                "every other key has its published value"
            )
        # ``default_tag`` would name a published box: a run by hand would
        # reattach to it, and ``--teardown`` would terminate it.
        published = load_study_config().fleet.standalone_tag
        if f"{self.experiment}-".startswith(f"{published}-"):
            raise ValueError(
                f"experiment {self.experiment!r}: {published!r} names the "
                "published study's boxes; choose another name"
            )
        return self

    def config(self, n: int, seed: int) -> PeriodicConfig:
        """Return the generator's settings for one replicate.

        Args:
            n: Number of harmonics.

        Raises:
            ValueError: If the generator refuses the pattern.
        """
        return PeriodicConfig(
            n=n,
            labels=n if self.labels is None else self.labels,
            seed=seed,
            sep=self.sep,
            periods=None if self.periods is None else tuple(self.periods),
            expect_seq_len=self.expect_seq_len,
        )

    @property
    def results_name(self) -> str:
        """Experiment name that the results are stored under."""
        return self.experiment or PUBLISHED_EXPERIMENT

    @property
    def default_tag(self) -> str:
        """``EC2_EXPERIMENT_TAG`` of a run outside the fleet that names none.

        A named experiment gets boxes of its own.
        """
        return self.experiment or load_study_config().fleet.standalone_tag

    def to_env(self) -> str:
        """Return the value of ``INDUCTION_PATTERN``: JSON, or ``""``.

        The published pattern is ``""``. A launcher must set that too: the
        driver takes an unset variable from its ``keys.env``.
        """
        if self.experiment is None:
            return ""
        return self.model_dump_json(exclude_defaults=True)

    @classmethod
    def from_env(cls) -> PatternOptions:
        """Read ``INDUCTION_PATTERN``; unset or empty is the published pattern.

        Raises:
            SystemExit: If the value is not JSON or breaks a rule of a key.
        """
        raw = os.environ.get(PATTERN_ENV, "").strip()
        try:
            return cls.model_validate_json(raw) if raw else cls()
        except ValueError as exc:
            raise SystemExit(f"{PATTERN_ENV}={raw!r}: {exc}") from exc


#: The published pattern.
PUBLISHED = PatternOptions()
