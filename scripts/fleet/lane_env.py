"""Define the induction study's fleet lanes: tiers, environments, and jobs.

Loads the induction driver before `lifecycle` so its dotenv setup precedes
`lifecycle`'s environment-derived constants. `lane_env` returns a fresh
allowlisted environment, keeping dry-run offline and lanes isolated.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

from study_paths import DRIVER

from smolbench.common.study_config import load_study_config, roster_keys
from smolbench.induction.pattern_options import (
    PATTERN_ENV,
    PUBLISHED,
    PatternOptions,
)
from smolbench.serving import provider
from smolbench.serving.vllm import EC2_DEPLOY_SPECS

# Load the induction driver by path: notebooks/ is not a package. It sets up
# logging, and its dotenv file supplies the allowlisted AWS and cache variables.
_spec = importlib.util.spec_from_file_location("induction_run_study", DRIVER)
run_study = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = run_study
_spec.loader.exec_module(run_study)

STUDY = load_study_config()
#: Every tier hunts the configured fleet regions, in order. Tier D has no
#: literal of its own because B200 placement is shifting.
DEFAULT_REGIONS = ",".join(STUDY.fleet.regions)
# Alias the provider's resolved image so fleet and provider cannot pin different
# digests. fleet_image() imports lifecycle, which freezes its EC2_* settings, so
# this call must follow run_study's dotenv setup.
FLEET_IMAGE = provider.fleet_image()
# V4 runs digest-pinned v0.27.1 because its SM90 serving path uses Marlin MXFP4
# plus FLASHMLA_SPARSE_DSV4; see the DeepSeek block in EC2_DEPLOY_SPECS.
LANE_IMAGE_OVERRIDES = {
    "deepseek-v4-flash": (
        "vllm/vllm-openai@sha256:"
        "0e1ee52750c67718a596ba63176034aa18b439c4a69896ac5a0a8393919aa4df"
    ),
    "deepseek-v4-pro": (
        "vllm/vllm-openai@sha256:"
        "0e1ee52750c67718a596ba63176034aa18b439c4a69896ac5a0a8393919aa4df"
    ),
}
MAX_LIFETIME_MIN = "2160"  # 36h absolute backstop, as a string (env value)
REQUEST_TIMEOUT_SECONDS = (
    "3600"  # long CoT generations, as a string (env value)
)
# Eager Pro can take >1h for 87k tokens, so 14400s avoids retry loops. The box
# watchdog keys on vLLM metrics, so long generations cannot trip it; every other
# lane fits 3600s at in-flight count 1.
LANE_REQUEST_TIMEOUT_OVERRIDES = {
    "deepseek-v4-pro": "14400",
}


@dataclass(frozen=True)
class Tier:
    """One hardware tier and the checkpoints it serves.

    Every type in `instance_types` has one GPU count, preserving
    `vllm.derive_tp` = gcd(attention heads, GPU count) across reclaims.

    Attributes:
        budget_hours: Expected wall clock hours; the monitor alerts past twice
            that.
    """

    name: str
    instance_types: str
    budget_hours: int
    members: tuple[str, ...]


TIERS = (
    # A tier-A reclaim may wait for 1-GPU g6e capacity.
    Tier(
        "A",
        "g6e.4xlarge,g6e.8xlarge",
        9,
        ("nemotron-3-nano-4b", "gemma-4-e2b", "ministral-3-3b"),
    ),
    # gemma-4-12b needs tier B's four GPUs for tp=4.
    Tier(
        "B",
        "g6e.12xlarge,g6e.24xlarge",
        9,
        (
            "qwen3.5-27b",
            "nemotron-3-nano-30b-a3b",
            "gemma-4-12b",
            "gemma-4-31b",
            "glm-4.7-flash",
            "ministral-3-8b",
            "ministral-3-14b",
            "exaone-4.0-32b",
            "exaone-4.5-33b",
        ),
    ),
    # H100 and H200 both qualify, so the pin blocks TP changes but cannot catch
    # numeric-changing silicon substitutions.
    Tier(
        "C",
        "p5.48xlarge,p5e.48xlarge",
        10,
        (
            "qwen3.5-122b-a10b",
            "qwen3.5-397b-a17b",
            "nemotron-3-super-120b-a12b",
            "glm-4.5-air",
            "k-exaone-236b-a23b",
        ),
    ),
    # The DeepSeek-V4 native-SM100 recipes must run on B200, not p5e/p5en.
    Tier(
        "D",
        "p6-b200.48xlarge",
        14,
        ("glm-4.7", "deepseek-v3.1", "deepseek-v4-pro", "deepseek-v4-flash"),
    ),
)


@dataclass(frozen=True)
class Lane:
    """A checkpoint's spec key, analysis tag, and hardware tier.

    Attributes:
        key: Spec key, also passed as vLLM's `--served-model-name`.
        pattern: What the lane asks about. A named experiment gets a box of its
            own, so that its fleet cannot shut down the published study's.
    """

    key: str
    tag: str
    tier: Tier
    pattern: PatternOptions = PUBLISHED

    @property
    def _box(self) -> str:
        """Return the lane's part of its box's tag and state file names."""
        experiment = self.pattern.experiment
        return f"{self.key}-{experiment}" if experiment else self.key

    @property
    def experiment_tag(self) -> str:
        """Return the shared `smolbench:experiment` tag."""
        return f"{STUDY.fleet.tag_prefix}{self._box}"

    @property
    def state_file(self) -> str:
        """Return the state basename used by this lane's EC2 instance.

        The tag's `scaling-` and this file's `scaling_` prefixes are independent
        by construction.
        """

        return f".ec2_state_scaling_{self._box}.json"


def _gpu_pin(tier: Tier) -> str:
    """Return the tier's `EC2_REQUIRE_GPU` pin, `"<name>:<count>"`.

    The GPU table of hosting/instances.py gives it. The name is empty, which
    accepts any silicon, unless every type of the tier shares it. Raises
    SystemExit instead of asserting because `python -O` strips assertions.
    """
    types = tier.instance_types.split(",")
    gpus = {itype: provider.gpu_info(itype) for itype in types}
    unmapped = [itype for itype, gpu in gpus.items() if gpu is None]
    if unmapped:
        raise SystemExit(
            f"run_fleet: tier {tier.name!r} hunts instance type(s) "
            f"{unmapped} that hosting/instances.py's _INSTANCE_GPUS cannot "
            "map, so it cannot be pinned. Add them "
            "there, or drop them from TIERS in lane_env.py."
        )
    counts = {count for _, count in gpus.values()}
    if len(counts) != 1:
        raise SystemExit(
            f"run_fleet: tier {tier.name!r}'s hunt list {types} spans "
            f"GPU counts {sorted(counts)}, so a capacity reclaim would "
            "change tp. Narrow it "
            "in lane_env.py until every type shares one GPU count."
        )
    names = {name.split()[0] for name, _ in gpus.values()}
    return f"{names.pop() if len(names) == 1 else ""}:{counts.pop()}"


def _drift_guard() -> None:
    """Reject tier overlap or drift from the config and deployment roster.

    Raises SystemExit instead of asserting because `python -O` strips
    assertions.
    """
    members = sorted(key for tier in TIERS for key in tier.members)
    for source, keys in (
        ("study_config.toml's [roster]", set(roster_keys())),
        (
            "EC2_DEPLOY_SPECS (minus qwen2.5-1.5b)",
            {*EC2_DEPLOY_SPECS} - {"qwen2.5-1.5b"},
        ),
    ):
        if members != sorted(keys):
            differing = sorted(keys.symmetric_difference(members))
            raise SystemExit(
                f"run_fleet: lane roster drift: TIERS vs {source} differ by "
                f"{differing or "a key listed twice in TIERS"}. A rung "
                "missing from TIERS would silently never run. Fix TIERS in "
                "lane_env.py."
            )


# Pin and validate the tiers before building LANES from the roster tags.
#: Tier name to the GPU pin of its lanes.
GPU_PINS: dict[str, str] = {tier.name: _gpu_pin(tier) for tier in TIERS}
_drift_guard()

#: Spec key to validated lane.
LANES: dict[str, Lane] = {
    key: Lane(key=key, tag=STUDY.roster.tags[key], tier=tier)
    for tier in TIERS
    for key in tier.members
}


# Allowlist prevents stale per-lane exports from overriding computed settings.
# EC2_VLLM_IMAGE remains operator-overridable unless a lane pin wins.
PASSTHROUGH_ENV: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "AWS_PROFILE",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE",
    "HF_TOKEN",
    "SMOLBENCH_RESULTS_S3",
    "SMOLBENCH_RESULTS_S3_REGION",
    "EC2_S3_MODEL_CACHE",
    "EC2_S3_CACHE_REGION",
    "EC2_VLLM_IMAGE",
)
#: Credentials of PASSTHROUGH_ENV, whose values the dry run does not print.
CREDENTIAL_ENV: tuple[str, ...] = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "HF_TOKEN",
)


def lane_env(
    lane: Lane, base_env: Optional[Mapping[str, str]] = None
) -> dict[str, str]:
    """Return an isolated lane subprocess environment.

    Lane image pins override operator exports, which override `ec2`'s default.
    Always returns a new dict and never mutates `base_env`: across 21 lanes,
    lane N+1 could otherwise inherit lane N's tag and state file and reattach to
    the wrong instance.

    Args:
        base_env: Source environment; None reads `os.environ`.
    """
    if base_env is None:
        base_env = os.environ

    env = {key: base_env[key] for key in PASSTHROUGH_ENV if key in base_env}
    env |= {
        "INFERENCE_PROVIDER": "ec2",
        "EC2_EXPERIMENT_TAG": lane.experiment_tag,
        # A private state file prevents cross-lane reattachment.
        "INDUCTION_STATE_FILE": lane.state_file,
        "INDUCTION_MODELS": lane.key,
        # Set for the published pattern too, or the driver would take the
        # variable from its dotenv file.
        PATTERN_ENV: lane.pattern.to_env(),
        "EC2_INSTANCE_TYPES": lane.tier.instance_types,
        "EC2_REGIONS": DEFAULT_REGIONS,
        "EC2_REQUIRE_GPU": GPU_PINS[lane.tier.name],
        # vLLM serves one sequence, so client fan-out only increases latency.
        "EC2_MAX_PARALLEL_REQUESTS": "1",
        "EC2_MAX_LIFETIME_MIN": MAX_LIFETIME_MIN,
        "EC2_REQUEST_TIMEOUT_SECONDS": LANE_REQUEST_TIMEOUT_OVERRIDES.get(
            lane.key, REQUEST_TIMEOUT_SECONDS
        ),
    }
    if lane.key in LANE_IMAGE_OVERRIDES:
        # V4's known-good image must override a fleet-wide export.
        env["EC2_VLLM_IMAGE"] = LANE_IMAGE_OVERRIDES[lane.key]
    return env


def lane_job(lane: Lane) -> provider.LaneJob:
    """Return the fleet's payload for a lane, with the environment as it is now.

    The driver takes no run file: `lane_env` selects the lane's model and
    pattern.
    """
    return provider.LaneJob(
        key=lane.key,
        command=(str(provider.VENV_PYTHON), str(DRIVER)),
        env=lane_env(lane),
        label="induction",
        tier=lane.tier.name,
        budget_hours=lane.tier.budget_hours,
        state_file_env="INDUCTION_STATE_FILE",
    )
