"""Describe the instance hardware.

Covers the GPU table, tensor parallelism, and vLLM flag parsing.

Only data and pure functions, with no model roster: ``serving/vllm.py`` holds
that and passes in what is needed here. Importing this module reads no
environment variable and needs neither boto3 nor the network.
"""

import logging
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple, Optional


class VllmFlag(NamedTuple):
    """One flag of a vLLM argument list: its value and its place.

    The value is None for a bare switch.
    """

    value: Optional[str]
    span: slice


def parse_vllm_flags(args: Iterable[str]) -> dict[str, VllmFlag]:
    """Map each ``--flag`` in ``args`` to its value, read as vLLM reads it.

    ``--flag value`` and ``--flag=value`` are the same, underscores in a name
    are dashes, and the last of a repeated flag wins. argparse's abbreviated
    names are not expanded.
    """
    args = list(args)
    flags: dict[str, VllmFlag] = {}
    for i, arg in enumerate(args):
        if not arg.startswith("--"):
            continue
        name, sep, joined = arg.partition("=")
        value, end = (joined if sep else None), i + 1
        # The next element is the value unless it is a flag; "-1" is a number.
        if not sep and end < len(args) and not re.match(r"-(?!\d)", args[end]):
            value, end = args[end], end + 1
        flags[name.replace("_", "-")] = VllmFlag(value, slice(i, end))
    return flags


#: GPU name and memory, then GPU count per size, for each instance FAMILY this
#: provider hunts (the type prefix before the size dot; p6 families keep their
#: full hyphenated prefix). Map every size of a family or none: an unknown type
#: makes `derive_tp` fall back to the spec's static ``tp`` instead of guessing.
# fmt: off
_INSTANCE_GPUS: dict[str, tuple[str, dict[str, int]]] = {
    "g6e": ("L40S 48GB", {"xlarge": 1, "2xlarge": 1, "4xlarge": 1,
                          "8xlarge": 1, "16xlarge": 1,
                          "12xlarge": 4, "24xlarge": 4, "48xlarge": 8}),
    # Both g7 families are SM120, PCIe-only. Counts verified via
    # describe-instance-types: the 12xlarge sizes carry TWO GPUs, unlike g6e's
    # four.
    "g7": ("RTX PRO 4500 32GB", {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1,
                                 "12xlarge": 2, "24xlarge": 4, "48xlarge": 8}),
    "g7e": ("RTX PRO 6000 96GB", {"2xlarge": 1, "4xlarge": 1, "8xlarge": 1,
                                  "12xlarge": 2, "24xlarge": 4, "48xlarge": 8}),
    "p4d": ("A100 40GB", {"24xlarge": 8}),
    "p5": ("H100 80GB", {"4xlarge": 1, "48xlarge": 8}),
    "p5e": ("H200 141GB", {"48xlarge": 8}),
    "p5en": ("H200 141GB", {"48xlarge": 8}),
    "p6-b200": ("B200 180GB", {"48xlarge": 8}),
    "p6-b300": ("B300 288GB", {"48xlarge": 8}),
}
# fmt: on


def gpu_info(instance_type: str) -> Optional[tuple[str, int]]:
    """Return ``(GPU name, GPU count)`` for an instance type.

    Returns None when the type is not mapped.
    """
    family, _, size = instance_type.partition(".")
    name, sizes = _INSTANCE_GPUS.get(family, ("", {}))
    return (name, sizes[size]) if size in sizes else None


def derive_tp(
    model: str,
    instance_type: str,
    spec: Mapping[str, Any],
    heads: Optional[int],
) -> int:
    """Return the tensor-parallel degree (>= 1) for `model` on the landed box.

    Uses the largest common divisor of the model's attention-head count and the
    landed GPU count, falling back to ``spec["tp"]`` (default 1) when either is
    unknown.

    Args:
        spec: Deploy spec providing fallback tensor parallelism.
        heads: The model's attention-head count, None when unknown. Required,
            because a forgotten count would fall back to the static ``tp``
            without a warning.
    """
    gpu = gpu_info(instance_type)
    if heads is None or gpu is None:
        if heads is not None and instance_type:
            # The dangerous fallback: if a lane's hunt spans mapped AND
            # unmapped types, the spec tp used here differs from the derived
            # tp on the mapped box -- a silent mid-lane tp change, so warn
            # loudly and get the gap mapped.
            logging.warning(
                "derive_tp: instance type %r not in _INSTANCE_GPUS; "
                "falling back to spec tp=%s for %r -- add the type's GPU "
                "count to keep tp derivation consistent across a lane",
                instance_type,
                spec.get("tp", 1),
                model,
            )
        return spec.get("tp", 1)
    gpus = gpu[1]
    tp = max(1, math.gcd(heads, gpus))
    if tp < gpus:
        # Correct but wasteful: head divisibility strands GPUs (20 heads on an
        # 8-GPU box give tp=4, idling four). Warn loudly so a half-used
        # expensive box stays visible.
        logging.warning(
            "derive_tp: %r on %s uses tp=%s of %s GPUs (%s attention heads "
            "don't divide further) -- %s GPUs will sit idle",
            model,
            instance_type,
            tp,
            gpus,
            heads,
            gpus - tp,
        )
    return tp
