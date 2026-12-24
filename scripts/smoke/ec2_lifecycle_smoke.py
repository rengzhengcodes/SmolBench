"""Run a staged live smoke test of the smolbench EC2 provider.

Invoke as ``ec2_lifecycle_smoke.py scripts/smoke/configs/ec2_lifecycle_smoke.yaml <step>``.
Most provisioning configuration is read once, at the provider's first EC2 call, so
EC2_INSTANCE_TYPES, EC2_REGIONS, EC2_ROOT_VOLUME_GB, and EC2_IDLE_TIMEOUT_MIN must be set in the
environment before the script starts.
EC2_EXPERIMENT_TAG and EC2_STATE_FILE are read at call time, but every step shares
one, so set them up front too.
"""
import json
import os
import sys
import time
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from smolbench.experiments.run_config import RunModel, run_from_argv  # noqa: E402


class SmokeStep(RunModel):
    """The one key of a run file."""

    step: Literal["provision", "serve_eval", "reattach", "recover", "shutdown"]


STEP = run_from_argv(SmokeStep).step
T0 = time.time()


def log(msg: str) -> None:
    """Print a timestamped smoke-test message."""
    print(f"[{time.time() - T0:7.1f}s] {msg}", flush=True)


from smolbench.serving import provider  # noqa: E402  (the shell already set env vars)

log(f"tag={provider.experiment_tag()} types={provider.instance_types()} "
    f"regions={provider.regions()} state_file={provider.state_path()}")

if STEP == "provision":
    state = provider.provision_spot_instance()
    log(f"provisioned: id={state['instance_id']} type={state['instance_type']} "
        f"region={state['region']} ip={state['public_ip']}")
elif STEP == "serve_eval":
    os.environ["INFERENCE_PROVIDER"] = "ec2"
    from smolbench.common import ToF
    quiz = (
        ToF(prompt="Is 7 a prime number? Answer True or False only.", answer=True),
        ToF(prompt="Is 8 a prime number? Answer True or False only.", answer=False),
        ToF(prompt="Is 11 a prime number? Answer True or False only.", answer=True),
        ToF(prompt="Is 15 a prime number? Answer True or False only.", answer=False),
    )
    with provider.serve_model("qwen2.5-1.5b"):
        log("model healthy; running 4-question seeded evaluate")
        marks = provider.evaluate(quiz, "qwen2.5-1.5b", seed=1776,
                                  max_parallel=2, show_progress=False)
    log(f"evaluate done: correct={marks.correct} incorrect={marks.incorrect} "
        f"invalid={marks.invalid} (model={marks.model})")
    assert marks.correct + marks.incorrect + marks.invalid == 4
elif STEP == "reattach":
    t = time.time()
    state = provider.provision_spot_instance()
    dt = time.time() - t
    log(f"reattach returned in {dt:.1f}s: id={state['instance_id']}")
    assert dt < 60, f"reattach took {dt:.1f}s -- state-file branch not hit?"
elif STEP == "recover":
    sf = provider.state_path()
    saved = json.loads(sf.read_text(encoding="utf-8"))
    sf.unlink()
    log(f"state file {sf} deleted; re-provisioning (tag-recovery branch)")
    state = provider.provision_spot_instance()
    log(f"recovered: id={state['instance_id']} (expected {saved['instance_id']})")
    assert state["instance_id"] == saved["instance_id"], "recovered a different instance!"
elif STEP == "shutdown":
    provider.shutdown_instance()
    log("shutdown_instance() returned")
log(f"step {STEP}: OK")
