"""Run the family-ladder scaling induction study.

Tag, shard suffix and state file are resolved by the ``Experiment`` facade;
this driver only appends the model-lane suffix so concurrent lanes never
reattach to each other's instance. Completion budgets reserve template
overhead and timeouts scale with them to avoid censoring long CoT responses.

Environment knobs (``keys.env`` or the fleet's per-lane export):

- ``INDUCTION_MODELS``: comma-separated spec keys; unset runs the roster.
- ``INDUCTION_SHARD``: ``index/count`` seed stride for one of several processes.
- ``INDUCTION_STATE_FILE``: EC2 state-file override; defaults from the tag.
- ``INDUCTION_FORCE_RERUN``: ``all`` or ``a-b`` seeds to re-collect.
- ``EC2_EXPERIMENT_TAG``: fleet-exported base tag; defaults to the study's
  ``standalone_tag``.

The only command-line word is ``--teardown``, which terminates this experiment's EC2
instance and exits. It is for standalone use: under the fleet the supervisor owns lifecycle.

Replacing these knobs with a config file logged per replication is issue #62.
"""

import logging
import os
import string
from math import ceil
from pathlib import Path
from typing import Mapping, Optional

from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO)

# EC2 reads environment constants at import time, so mutations precede its import.
# Not ``override=True``: the fleet exports a per-lane environment that
# ``keys.env`` must not clobber.
load_dotenv(Path(__file__).resolve().parent / "keys.env", verbose=True)


def _parse_shard(var: str) -> Optional[tuple[int, int]]:
    """Read a shard pair from the environment variable named `var`.

    The value is ``"index/count"`` (e.g. ``INDUCTION_SHARD=0/3`` is process 0 of 3);
    only the pair is parsed here. The ``-s<index>of<count>`` tag suffix and the
    per-shard state file are derived from it by the ``Experiment`` facade.

    Returns:
        Shard index and process count, or ``None`` when unset or empty.

    Raises:
        SystemExit: On an unparseable value, or when ``count < 1`` or ``index`` is
            outside ``0..count - 1``.
    """
    raw = os.environ.get(var, "").strip()
    if not raw:
        return None
    try:
        index, count = (int(part) for part in raw.split("/", 1))
    except ValueError as exc:
        raise SystemExit(
            f"{var}={raw!r}: expected 'index/count', e.g. {var}=0/3"
        ) from exc
    if count < 1 or not 0 <= index < count:
        raise SystemExit(f"{var}={raw!r}: need count >= 1 and 0 <= index < count")
    return index, count


#: Sentinel for every seed; a word, so it cannot be mistaken for a seed number.
FORCE_RERUN_ALL: str = "all"


def _parse_force_seeds(raw: str, full_range: range) -> Optional[frozenset[int]]:
    """Parse ``INDUCTION_FORCE_RERUN`` into the set of seeds to re-collect.

    Returns:
        Seeds to re-collect, or ``None`` when reruns are disabled.

    Raises:
        SystemExit: On an unparseable value or an out-of-range subrange, never a
            silent no-op.
    """
    raw = raw.strip()
    if not raw:
        return None
    if raw == FORCE_RERUN_ALL:
        return frozenset(full_range)
    try:
        lo, hi = (int(part) for part in raw.split("-", 1))
    except ValueError as exc:
        raise SystemExit(
            f"INDUCTION_FORCE_RERUN={raw!r}: expected {FORCE_RERUN_ALL!r} or "
            "'a-b' (e.g. '0-11')"
        ) from exc
    if lo > hi or lo < full_range.start or hi >= full_range.stop:
        raise SystemExit(
            f"INDUCTION_FORCE_RERUN={raw!r}: subrange must lie inside "
            f"{full_range.start}..{full_range.stop - 1}"
        )
    return frozenset(range(lo, hi + 1))


SHARD = _parse_shard("INDUCTION_SHARD")

# The provider freezes EC2_* constants at its first EC2 call, so imports follow load_dotenv.
# pylint: disable=wrong-import-position
from smolbench.common import Numeric
from smolbench.experiments.experiment import validate_experiment_tag
from smolbench.serving import provider
from smolbench.experiments.run_config import RunModel, run_from_argv
from smolbench.common.study_config import (
    StudyParams,
    load_study_config,
    roster_keys,
    tag_for,
)
from smolbench.serving.tokenization import for_model
from smolbench.induction.experiment import InductionExperiment
from smolbench.induction.periodic import (
    CONDITIONS,
    Condition,
    PeriodicConfig,
    Prompter,
    RenderedQuery,
    get_periodic_prompts,
    numeric_count_query_gen,
    quizzes_from_prompts,
)

# pylint: enable=wrong-import-position

# Use the canonical roster to prevent duplicate-map drift.
MODELS: dict[str, str] = {key: tag_for(key) for key in roster_keys()}

# Shards need distinct tags and state files to prevent model swaps.
_LANE = ""
if SHARD is not None:
    # Canonical order makes equivalent model selections share a lane.
    _requested = [
        key.strip()
        for key in os.environ.get("INDUCTION_MODELS", "").split(",")
        if key.strip()
    ]
    # Unknown keys are rejected by ``selected_models`` before anything runs.
    _chosen = set(_requested)
    _lane_models = [model for model in MODELS if model in _chosen]
    _LANE = "-" + "-".join(_lane_models) if _lane_models else ""


def base_experiment_tag() -> str:
    """Resolve and validate the base experiment tag before appending a lane suffix.

    The facade validates the full tag, but a fleet supervisor that exports only its
    ``scaling-`` prefix would pass once the lane suffix is appended, so the base
    is validated on its own before the suffix can hide it.

    Returns:
        ``EC2_EXPERIMENT_TAG`` if set, else the study's ``standalone_tag``.

    Raises:
        SystemExit: If the base tag is not itself a valid experiment tag.
    """
    tag = (
        os.environ.get("EC2_EXPERIMENT_TAG") or load_study_config().fleet.standalone_tag
    )
    try:
        validate_experiment_tag(tag, None)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return tag


def find_shared_context_limit(lengths: dict[str, int]) -> int:
    """Return the single context window shared by every model in `lengths`.

    Args:
        lengths: Mapping of model keys to served context-window lengths.

    Returns:
        The shared context-window length.

    Raises:
        SystemExit: If `lengths` is empty or holds more than one distinct value.
    """
    if not lengths:
        raise SystemExit(
            "find_shared_context_limit: empty {model: context_length} mapping"
        )
    distinct = sorted(set(lengths.values()))
    if len(distinct) > 1:
        # A family's ceiling must differ from its siblings' by parameter
        # count, not by the vendor's served context budget.
        detail = "; ".join(
            f"{length} -> {sorted(k for k, v in lengths.items() if v == length)}"
            for length in distinct
        )
        raise SystemExit(
            f"roster is served with {len(distinct)} different context lengths "
            f"({detail}); align EC2_DEPLOY_SPECS max_model_len or drop the outlier."
        )
    return distinct[0]


#: Derived from specs so model context cannot confound scaling.
CONTEXT_LIMIT: int = find_shared_context_limit(
    {key: provider.get_model_context_length(key) for key in MODELS}
)

#: The ``[study]`` section of study_config.toml, shared with the analysis chain
#: (``study_design.py``) so the driver and the reports cannot restate it differently.
STUDY: StudyParams = load_study_config().study
BASE_SEED: int = STUDY.base_seed
N_REPLICATES: int = STUDY.n_replicates
N_HARMONICS: int = STUDY.n_harmonics

#: Derived from the canonical condition mapping.
INFO_TYPES: tuple[str, ...] = tuple(CONDITIONS)

#: Covers special tokens and cross-seed prompt variation missed by probes.
TEMPLATE_RESERVE: int = 8_000

#: Endpoints plus four interior seeds: 6 tokenizer passes instead of N_REPLICATES. Must be >= 2.
PROBE_SEEDS: int = 6

#: Avoids CoT truncation that yields unscorable responses; qwen3.5 needed a
#: 65,536-token budget on a comparable listing, so under
#: ~48k is deep truncation territory.
MIN_VIABLE_BUDGET: int = 48_000

#: Conservative per-request decode rate under shared-box fan-out.
MIN_DECODE_TOK_S: int = 10

#: Avoids an EC2 environment override below its default timeout.
REQUEST_TIMEOUT_FLOOR_SECONDS: int = 600

template = string.Template(
    "You are a precise integer counter.\n"
    "\n"
    "Task: answer the question below with a single integer and nothing else.\n"
    "\n"
    "Output format:\n"
    "Return exactly one integer and nothing else.\n"
    "Do not output any explanation, punctuation, quotes, or extra whitespace.\n"
    "Stop immediately after writing the integer.\n"
    "\n"
    "Context:\n"
    "There is a counting game. Positions are counted starting from 1. "
    "At each position, words are written according to the following rules:\n"
    "$positive_info\n"
    "Question:\n"
    "How many of the positions 1 through $seq_len include '$label'?"
)

#: Kept separate so a changed template cannot silently leak its range.
RANGE_CLAUSE: str = " 1 through $seq_len"


def _zero_template(base: string.Template) -> string.Template:
    """Derive the zero condition's range-free question template from `base`.

    Uses one source template so the range-free form cannot drift.

    Raises:
        ValueError: If `base` lacks ``RANGE_CLAUSE``, since ``replace`` would
            silently retain the range.
    """
    if RANGE_CLAUSE not in base.template:
        raise ValueError(f"RANGE_CLAUSE {RANGE_CLAUSE!r} not found in template.")
    return string.Template(base.template.replace(RANGE_CLAUSE, ""))


# Derived from the roster so omissions cannot reach a billing box. Detecting
# the toggle from each model's Hugging Face chat template instead is issue #65.
# Ministral needs no toggle; DeepSeek spells it ``thinking``; the rest take
# ``enable_thinking`` -- Gemma-4-* and EXAONE default thinking OFF, so their
# True is load-bearing.
COT_ARGS: dict[str, dict] = {
    key: (
        {}
        if key.startswith("ministral")
        else {
            "chat_template_kwargs": {
                "thinking" if key.startswith("deepseek") else "enable_thinking": True
            }
        }
    )
    for key in roster_keys()
}


def rendered_queries(
    seed: int, model: str, conditions: Optional[Mapping[str, Condition]] = None
) -> list[RenderedQuery]:
    """Render one replicate's queries across every arm of `conditions`.

    The quiz is fixed so the model is the independent variable.

    Args:
        model: Needed because ``noise_intens`` (and the ablation arm) are padded under
            this model's tokenizer.
        conditions: Arms to render. ``None`` reads module-level ``CONDITIONS`` at
            call time; pass ``{**CONDITIONS, **ABLATION_CONDITIONS}`` to add the
            ablation arm.

    Returns:
        Queries for every arm of `conditions` (the four ``CONDITIONS`` arms by
        default).
    """
    # Resolved here, not as a default argument, so a patched ``CONDITIONS`` is honoured.
    conditions = CONDITIONS if conditions is None else conditions
    # ``labels`` must equal ``n`` when given as a count (one label per harmonic).
    cfg = PeriodicConfig(n=N_HARMONICS, labels=N_HARMONICS, seed=seed)
    prompter = Prompter(
        template, numeric_count_query_gen, range_free_template=_zero_template(template)
    )
    return list(
        get_periodic_prompts(
            cfg, prompter, tokenizer=for_model(model), conditions=conditions
        )
    )


def make_quizzes(
    seed: int, model: str, conditions: Optional[Mapping[str, Condition]] = None
) -> dict[str, tuple]:
    """Generate one replicate's quizzes, one per arm of `conditions`.

    Args:
        conditions: Arms to build. ``None`` reads module-level ``CONDITIONS`` at call
            time; the same mapping goes to rendering and to quiz assembly.

    Returns:
        Quizzes keyed by arm name (the four ``INFO_TYPES`` in that order by default).
    """
    # Resolved here, not as a default argument, so a patched ``CONDITIONS`` is honoured.
    conditions = CONDITIONS if conditions is None else conditions
    return quizzes_from_prompts(
        rendered_queries(seed, model, conditions), Numeric, conditions
    )


def probe_seeds(seeds: range) -> list[int]:
    """Return ``PROBE_SEEDS`` evenly spaced seeds to probe, sorted and deduplicated.

    Includes both endpoints; ``PROBE_SEEDS`` must be at least 2.

    Args:
        seeds: Non-empty range to sample from.
    """
    return sorted(
        {seeds[i * (len(seeds) - 1) // (PROBE_SEEDS - 1)] for i in range(PROBE_SEEDS)}
    )


def completion_budget(model: str, seeds: range) -> int:
    """Derive the largest completion budget that cannot overflow `model`'s context.

    ``TEMPLATE_RESERVE`` covers label variation between seed probes.

    Args:
        seeds: Range from which prompt-length probes are selected.

    Raises:
        SystemExit: If the budget falls below ``MIN_VIABLE_BUDGET``, which would
            truncate CoT and collect empties.
    """
    worst = 0
    for seed in probe_seeds(seeds):
        # ``CONDITIONS`` only: the ablation arm has ``extens``'s token count, so it can
        # never be the worst prompt.
        for query in rendered_queries(seed, model):
            worst = max(worst, *query.token_counts.values())
    budget = CONTEXT_LIMIT - worst - TEMPLATE_RESERVE
    if budget < MIN_VIABLE_BUDGET:
        raise SystemExit(
            f"{model}: worst prompt {worst:,} tokens leaves {budget:,} for "
            f"completion against a {CONTEXT_LIMIT:,} context -- below the "
            f"{MIN_VIABLE_BUDGET:,} floor."
        )
    logging.info(
        f"{model}: worst prompt {worst:,} tok (+{TEMPLATE_RESERVE:,} reserve) "
        f"-> completion budget {budget:,}"
    )
    return budget


def request_timeout_seconds(budget: int) -> int:
    """Return the per-request read timeout in seconds for a `budget`-token completion.

    Acts as a floor, not a cap, because short retries censor long CoT responses.
    """
    return max(REQUEST_TIMEOUT_FLOOR_SECONDS, ceil(budget / MIN_DECODE_TOK_S))


# Separates this study's result-store keys from sibling studies.
EXPERIMENT = InductionExperiment(
    notebook_dir="induction",
    archetype_tags=MODELS,
    make_quizzes=make_quizzes,
    info_types=INFO_TYPES,
    n_replicates=N_REPLICATES,
    base_seed=BASE_SEED,
    state_file=os.environ.get("INDUCTION_STATE_FILE") or None,
    experiment_tag=base_experiment_tag() + _LANE,
    shard=SHARD,
    # Sharding limits forced reruns to owned seeds.
    force_seeds=_parse_force_seeds(
        os.environ.get("INDUCTION_FORCE_RERUN", ""),
        range(BASE_SEED, BASE_SEED + N_REPLICATES),
    ),
)


def selected_models() -> tuple[str, ...]:
    """Return the spec keys to run: ``INDUCTION_MODELS``, or all of ``MODELS``.

    Preserves canonical ``MODELS`` order so lane selection stays deterministic.

    Raises:
        SystemExit: If ``INDUCTION_MODELS`` names no keys or includes unknown keys.
    """
    wanted = os.environ.get("INDUCTION_MODELS", "").strip()
    if not wanted:
        return tuple(MODELS)
    keys = [k.strip() for k in wanted.split(",") if k.strip()]
    if not keys:
        raise SystemExit(
            f"INDUCTION_MODELS={wanted!r}: named no models; leave unset to "
            "select all."
        )
    unknown = [k for k in keys if k not in MODELS]
    if unknown:
        raise SystemExit(
            f"INDUCTION_MODELS: unknown key(s) {unknown}; pick from {sorted(MODELS)}"
        )
    chosen = set(keys)
    return tuple(m for m in MODELS if m in chosen)


def main(argv: Optional[list[str]] = None) -> None:
    """Warm tokenizers, derive budgets, provision, run, and summarize.

    Provisions only when selected models have outstanding replicates.

    Args:
        argv: Command-line words, exposed so tests or notebooks can call without a
            subprocess.
    """
    # The run itself has no keys: the environment describes it (see the module docstring).
    _, given = run_from_argv(RunModel, argv, switches=("--teardown",))
    if given:
        EXPERIMENT.teardown()
        return

    models = selected_models()
    logging.info(f"running models: {list(models)}")

    # Fail before provisioning if tokenizer or budget setup fails.
    seeds = range(BASE_SEED, BASE_SEED + EXPERIMENT.n_replicates)
    budgets: dict[str, int] = {}
    for model in models:
        logging.info(f"warming tokenizer for {model}: {for_model(model).name}")
        budgets[model] = completion_budget(model, seeds)

    # Avoid provisioning an idle billing instance.
    outstanding = [m for m in models if EXPERIMENT.harness.has_outstanding(m)]
    if not outstanding:
        logging.info(
            f"no outstanding replicates for {list(models)}; nothing provisioned "
            "and nothing to run"
        )
        return

    EXPERIMENT.provision()
    for model in models:
        EXPERIMENT.run(
            model,
            extra_args={"max_completion_tokens": budgets[model], **COT_ARGS[model]},
            request_timeout=request_timeout_seconds(budgets[model]),
        )
        EXPERIMENT.summarize(model)
    # The fleet owns teardown.
    print(
        f"INDUCTION STUDY RUN COMPLETE: {list(models)} (no teardown -- fleet-owned)",
        flush=True,
    )


if __name__ == "__main__":
    main()
