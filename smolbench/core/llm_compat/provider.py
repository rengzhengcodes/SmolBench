"""Dispatch to the active inference provider based on INFERENCE_PROVIDER.

Set INFERENCE_PROVIDER in keys.env to one of the keys below (default "ec2"), then import
complete or evaluate from here. "aws" (alias "bedrock") selects Bedrock
(AWS_INFERENCE_BASE_URL overrides the URL); "ec2" selects a self-provisioned vLLM spot
instance whose endpoint is resolved at call time from the state file written by
smolbench.core.ec2.lifecycle.provision_spot_instance.

Dispatch happens at call time: the env var is read and the module imported on each call,
so a notebook only needs its env configured before the first call. To mix providers per
model in one process, import the backend module (smolbench.core.llm_compat.bedrock or smolbench.core.ec2.lifecycle) directly.
"""

import importlib
import os
from types import ModuleType

#: Provider name -> module implementing complete/evaluate.
_PROVIDER_MODULES: dict[str, str] = {
    "aws": "smolbench.core.llm_compat.bedrock",
    "bedrock": "smolbench.core.llm_compat.bedrock",
    "ec2": "smolbench.core.ec2.lifecycle",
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
