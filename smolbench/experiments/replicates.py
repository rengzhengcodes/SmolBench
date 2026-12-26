"""Run persisted evaluation replicates.

Pool a seed's arms to saturate the GPU while preserving their result order.
"""

import functools
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Optional

from smolbench.common import Marks, Quiz
from smolbench.io import results_store
from smolbench.serving import provider
from smolbench.io.results_store import (
    ReplicateAddress,
    ResultsStore,
    S3ResultsStore,
    resolve_store,
    utcnow,
)


@dataclass(frozen=True)
class ReplicateHarness:
    """Store-backed replication setup and quiz factory."""

    #: Package-anchored store path, never cwd-relative.
    results_dir: Path
    #: Model names mapped to result-directory tags.
    archetype_tags: Mapping[str, str]
    #: Quiz factory; model-specific padding changes prompts.
    make_quizzes: Callable[[int, str], dict[str, Quiz]]
    #: Replicate seeds; each doubles as the per-request decoding seed.
    seeds: Sequence[int]
    #: Required information types in serialization order.
    info_types: Sequence[str]
    #: Optional result-directory namespace.
    prefix: str = ""
    #: Seeds to recollect across all arms, superseding prior runs first.
    force_seeds: Optional[AbstractSet[int]] = None

    @functools.cached_property
    def store(self) -> ResultsStore:
        """Return the cached store for consistent environment resolution."""
        return resolve_store(self.results_dir, self.prefix)

    def _outstanding(self, model: str, seed: int) -> Iterator[str]:
        """Yield `seed`'s information types still to run.

        A forced seed yields all.
        """
        forced = seed in (self.force_seeds or ())
        tag: str = self.archetype_tags[model]
        for info in self.info_types:
            if forced or not self.store.exists(
                ReplicateAddress(tag=tag, info=info, seed=seed, model=model)
            ):
                yield info

    def has_outstanding(self, model: str) -> bool:
        """Return whether ``model`` has outstanding work.

        Forced seeds remain outstanding to replace stored runs.
        """
        # A forced seed anywhere settles it before any store listing.
        return any(
            seed in (self.force_seeds or ()) for seed in self.seeds
        ) or any(
            next(self._outstanding(model, seed), None) is not None
            for seed in self.seeds
        )

    def run_replicates(
        self,
        model: str,
        extra_args: Optional[dict] = None,
        max_parallel: Optional[int] = None,
        request_timeout: Optional[int] = None,
        server_config: Optional[Mapping] = None,
    ) -> None:
        """Run ``model``'s outstanding replicates.

        Forced seeds write their replacement before retiring the run it
        supersedes (on S3; local stores supersede before collecting).

        Args:
            extra_args: Extra arguments forwarded to ``evaluate()``.
            max_parallel: Maximum parallel requests forwarded to ``evaluate()``.
            request_timeout: Per-request read timeout forwarded to
                ``evaluate()``.
            server_config: Server configuration persisted with each replicate.
        """
        tag: str = self.archetype_tags[model]
        logging.info("run_replicates: %s -> %s", model, self.store.describe())
        forced = self.force_seeds or frozenset()
        for seed in self.seeds:
            outstanding = list(self._outstanding(model, seed))
            if not outstanding:
                continue
            reason = f"force_seeds: re-collecting seed={seed}"
            retiring: dict[str, list] = {}
            if seed in forced:
                for info in outstanding:
                    addr = ReplicateAddress(
                        tag=tag, info=info, seed=seed, model=model
                    )
                    if isinstance(self.store, S3ResultsStore):
                        # S3 runs are immutable and ``exists`` is
                        # marker-blind, so retiring before a failed recollect
                        # would strand the seed: the survivors retire only after
                        # their replacement lands.
                        retiring[info] = self.store.list_runs(addr)
                    else:
                        # Local ``exists`` is file-based, so a failed recollect
                        # stays outstanding; the audit marker can move first.
                        self.store.supersede_all(addr, reason)
            # Timestamp collection start, not serialization completion.
            run_ts = utcnow()
            quizzes = self.make_quizzes(seed, model)
            combined: list = [q for info in outstanding for q in quizzes[info]]
            pooled: Marks = provider.evaluate(
                combined,
                model,
                seed,
                extra_args=extra_args,
                max_parallel=max_parallel,
                request_timeout=request_timeout,
            )
            start: int = 0
            for info in outstanding:
                n: int = len(quizzes[info])
                marks = Marks(
                    model=model,
                    marks=tuple(pooled.marks[start : start + n]),
                    # Copy so later caller mutations cannot alter stored
                    # provenance.
                    server_config=(
                        dict(server_config) if server_config else None
                    ),
                )
                start += n
                addr = ReplicateAddress(
                    tag=tag, info=info, seed=seed, model=model
                )
                self.store.dump_marks(marks, addr, run_ts)
                for stamp in retiring.get(info, ()):  # S3 only
                    self.store.supersede(addr, stamp, reason)
                logging.info(
                    "%s/%s seed=%s: %s/%s correct",
                    tag,
                    info,
                    seed,
                    marks.correct,
                    len(marks.marks),
                )

    def summarize(self, model: str) -> None:
        """Print totals over stored seeds.

        S3 totals use each seed's earliest run.
        """
        tag: str = self.archetype_tags[model]
        for info in self.info_types:
            correct = incorrect = invalid = 0
            owned = set(self.seeds)
            seeds = [
                s for s in self.store.list_seeds(model, tag, info) if s in owned
            ]
            for seed in seeds:
                marks = self.store.load_marks(
                    ReplicateAddress(tag=tag, info=info, seed=seed, model=model)
                )
                correct += marks.correct
                incorrect += marks.incorrect
                invalid += marks.invalid
            total = correct + incorrect + invalid
            acc = f"{correct / total:.3f}" if total else "n/a"
            print(
                f"{tag}/{info}: {len(seeds)}/{len(self.seeds)} replicates -- "
                f"correct={correct} incorrect={incorrect} invalid={invalid} "
                f"acc={acc}"
            )

    def sync_down(self) -> int:
        """Sync the S3 log into the local layout.

        Raises:
            RuntimeError: For a non-S3 store.
            ValueError: For an escaping path.
        """
        return results_store.sync_down(
            self.results_dir, self.archetype_tags, self.prefix
        )
