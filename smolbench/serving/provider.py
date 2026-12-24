"""The one door to model serving: ask a model, run its EC2 instance, and submit jobs to the fleet.

``complete`` and ``evaluate`` go to the backend named by INFERENCE_PROVIDER, set in keys.env
(default "ec2"). "aws" (alias "bedrock") selects Bedrock (AWS_INFERENCE_BASE_URL overrides the
URL); "ec2" selects a self-provisioned vLLM spot instance whose endpoint is resolved at call time
from the state file written by ``provision_spot_instance``.

Every other function is about EC2, whatever INFERENCE_PROVIDER says, and only delegates to
``smolbench.hosting``. The instance functions add what that layer may not import: the model's
deploy spec and the chat client. The fleet functions pass a caller's job payloads on. Code outside
``serving`` and ``hosting`` calls these.

Dispatch happens at call time: the env var is read and the backend imported on each call, so a
notebook only needs its env configured before the first call. Importing this module imports
neither backend nor the lifecycle, whose EC2_* settings freeze when it is imported. To mix
providers per model in one process, import the backend module (``smolbench.serving.bedrock`` or
``smolbench.serving.ec2``) directly.
"""

import importlib
import os
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, ContextManager, Dict, Optional, Sequence, Tuple

from smolbench.hosting import instances
from smolbench.hosting.fleet import jobs as _jobs
from smolbench.hosting.fleet import lanes, shards, status, teardown
from smolbench.serving import vllm

# What callers need to build a job payload; they must not import hosting.
LaneJob = _jobs.LaneJob
ShardJob = _jobs.ShardJob
#: Interpreter of the repository's virtual environment, for a job's command.
VENV_PYTHON: Path = _jobs.VENV_PYTHON

#: Provider name -> module implementing complete/evaluate.
_PROVIDER_MODULES: dict[str, str] = {
    "aws": "smolbench.serving.bedrock",
    "bedrock": "smolbench.serving.bedrock",
    "ec2": "smolbench.serving.ec2",
}


def provider_module() -> ModuleType:
    """Resolve the provider module named by INFERENCE_PROVIDER (default "ec2").

    Raises:
        ValueError: If INFERENCE_PROVIDER is not a recognized provider name.
    """
    name = os.getenv("INFERENCE_PROVIDER", "ec2").lower()
    if name not in _PROVIDER_MODULES:
        raise ValueError(
            f"Unknown INFERENCE_PROVIDER={name!r}. Valid options: 'aws'/'bedrock', 'ec2'."
        )
    return importlib.import_module(_PROVIDER_MODULES[name])


def complete(*args, **kwargs):
    """Query the active provider and return the full ChatResult.

    Returns usage, server-reported model, and finish_reason; see ChatClient.complete.
    """
    return provider_module().complete(*args, **kwargs)


def evaluate(*args, **kwargs):
    """Evaluate a quiz on the active provider. See ChatClient.evaluate."""
    return provider_module().evaluate(*args, **kwargs)


# ---------------------------------------------------------------------------
# The EC2 instance
# ---------------------------------------------------------------------------


def _ec2() -> ModuleType:
    """Return ``serving.ec2``, imported on first use.

    Its import also imports the lifecycle, so both freeze their EC2_* settings at the same
    moment. The functions below reach the lifecycle through its attribute there, and each
    lifecycle function as an attribute of that module, so a test that replaces one catches
    every call.
    """
    return importlib.import_module("smolbench.serving.ec2")


def provision_spot_instance(
    instance_types: Optional[Tuple[str, ...]] = None,
    regions: Optional[Tuple[str, ...]] = None,
    volume_gb: Optional[int] = None,
    idle_timeout_min: Optional[int] = None,
    max_lifetime_min: Optional[int] = None,
) -> Dict[str, Any]:
    """Provision or reattach to the experiment's instance; see ``lifecycle.provision_spot_instance``."""
    return _ec2().lifecycle.provision_spot_instance(
        instance_types, regions, volume_gb, idle_timeout_min, max_lifetime_min
    )


def serve_model(
    model: str,
    timeout_min: Optional[int] = None,
    force: bool = False,
    capture: bool = False,
    max_model_len: Optional[int] = None,
    *,
    execute_model_timeout_s: Optional[int] = None,
    gate_tol: Optional[float] = None,
    fill: bool = False,
    gpu_memory_utilization: Optional[float] = None,
) -> ContextManager[str]:
    """Serve the roster entry ``model`` for a ``with`` body; see ``lifecycle.serve_model``."""
    ec2 = _ec2()
    return ec2.lifecycle.serve_model(
        model,
        vllm.EC2_DEPLOY_SPECS.get(model),
        vllm.MODEL_ATTENTION_HEADS.get(model),
        ec2.list_models,
        timeout_min,
        force,
        capture,
        max_model_len,
        execute_model_timeout_s=execute_model_timeout_s,
        gate_tol=gate_tol,
        fill=fill,
        gpu_memory_utilization=gpu_memory_utilization,
    )


def server_config(model: str) -> Optional[Dict[str, Any]]:
    """Return a serving-stack snapshot for ``model``, never raising; see ``lifecycle.server_config``."""
    ec2 = _ec2()
    return ec2.lifecycle.server_config(
        model, vllm.EC2_DEPLOY_SPECS.get(model, {}), ec2.default_max_parallel, ec2.streams
    )


def shutdown_instance(wait: bool = True) -> None:
    """Terminate the experiment's instance and clear its state; see ``lifecycle.shutdown_instance``."""
    _ec2().lifecycle.shutdown_instance(wait)


def agent_status() -> Dict[str, Any]:
    """Return the control agent's view of the instance; see ``lifecycle.agent_status``."""
    return _ec2().lifecycle.agent_status()


def attn_start(state: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Hand the instance one batch of capture jobs; see ``lifecycle.attn_start``."""
    return _ec2().lifecycle.attn_start(state, payload)


def attn_status(state: Dict[str, Any]) -> Dict[str, Any]:
    """Return the instance's capture progress; see ``lifecycle.attn_status``."""
    return _ec2().lifecycle.attn_status(state)


def attn_full_status(state: Dict[str, Any]) -> Dict[str, Any]:
    """Return the agent's complete ``/status`` reply; see ``lifecycle.attn_full_status``."""
    return _ec2().lifecycle.attn_full_status(state)


def check_capture_settings(
    execute_model_timeout_s: Optional[int] = None,
    gate_tol: Optional[float] = None,
    fill: bool = False,
    gpu_memory_utilization: Optional[float] = None,
) -> None:
    """Raise ``ValueError`` for a setting a capture serve would refuse; see ``lifecycle.CaptureSettings``."""
    _ec2().lifecycle.CaptureSettings(
        execute_model_timeout_s, gate_tol, fill, gpu_memory_utilization
    )


def default_capture_execute_timeout_s() -> int:
    """Return the step bound, in seconds, of a capture serve that is given none."""
    return _ec2().lifecycle.DEFAULT_CAPTURE_EXECUTE_TIMEOUT_S


def get_model_context_length(model: str) -> int:
    """Return the context window ``model`` is served with; see ``ec2.get_model_context_length``."""
    return _ec2().get_model_context_length(model)


def derive_tp(model: str, instance_type: str, spec: Mapping[str, Any]) -> int:
    """Return the tensor-parallel degree of ``model`` on ``instance_type``; see ``vllm.derive_tp``."""
    return vllm.derive_tp(model, instance_type, spec)


def experiment_tag() -> str:
    """Return the EC2_EXPERIMENT_TAG that names this process's instance."""
    return _ec2().lifecycle.experiment_tag()


def state_path() -> Path:
    """Return the file that records the instance (EC2_STATE_FILE)."""
    return _ec2().lifecycle.state_path()


def instance_types() -> Tuple[str, ...]:
    """Return the instance types hunted by default (EC2_INSTANCE_TYPES)."""
    return _ec2().lifecycle.EC2_INSTANCE_TYPES


def regions() -> Tuple[str, ...]:
    """Return the regions hunted by default (EC2_REGIONS)."""
    return _ec2().lifecycle.EC2_REGIONS


def model_cache_uri() -> str:
    """Return the ``s3://`` URI of the weights cache (EC2_S3_MODEL_CACHE); empty means there is none."""
    return _ec2().lifecycle.EC2_S3_MODEL_CACHE


# ---------------------------------------------------------------------------
# The fleet
# ---------------------------------------------------------------------------


def fleet_image() -> str:
    """Return the default vLLM image of the fleet's instances.

    Loads the lifecycle, which freezes its ``EC2_*`` settings, so call it after setting them.
    """
    return _ec2().lifecycle.EC2_VLLM_IMAGE


def gpu_info(instance_type: str) -> Optional[tuple[str, int]]:
    """Return the GPU name and count of an instance type. See `instances.gpu_info`."""
    return instances.gpu_info(instance_type)


def submit_lanes(
    name: str,
    jobs: Sequence[LaneJob],
    log_dir: Path,
    *,
    first_tiers: Sequence[str],
    gated_tiers: Sequence[str],
    gate_keys: Sequence[str],
    gate: bool,
    check: Optional[lanes.OutputCheck] = None,
) -> dict[str, str]:
    """Run one box per lane until every lane completes or halts, and return the halt reasons.

    See `lanes.LaneFleet` for the arguments; ``gate=False`` launches the gated tiers at once.
    """
    fleet = lanes.LaneFleet(
        name,
        jobs,
        log_dir,
        first_tiers=first_tiers,
        gated_tiers=gated_tiers,
        gate_keys=gate_keys,
        check=check,
    )
    return fleet.run(gate=gate)


def submit_shards(name: str, jobs: Sequence[ShardJob], log_dir: Path) -> dict[str, str]:
    """Run one box per shard until every shard completes or halts. See `shards.run_shards`."""
    return shards.run_shards(name, jobs, log_dir)


def fleet_status() -> list[dict]:
    """List the fleet's live instances. See `status.fleet_rows`."""
    return status.fleet_rows()


def format_fleet_status(rows: Sequence[dict]) -> str:
    """Render the rows of `fleet_status` as a table. See `status.format_fleet_table`."""
    return status.format_fleet_table(rows)


def teardown_fleet(rows: list[dict]) -> list[dict]:
    """Terminate the fleet instances among `rows`. See `teardown.terminate_fleet`."""
    return teardown.terminate_fleet(rows)
