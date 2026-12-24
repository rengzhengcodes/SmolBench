"""Probe whether a Bedrock endpoint honours an output cap above the model-card cap.

The published Horn cells of DeepSeek V3.1 and Nemotron Super ran through the Converse API
in us-east-2 with a 131,072-token cap, and most of them used more output than the caps on
the model cards (8K and 32K). This script
runs a few Horn cells with a larger cap through one transport and reports, per cell, the
completion tokens and the finish reason. A completion longer than the model-card cap
shows that the endpoint honours the larger one.

Rows go to ``results/cap_probe/<label>.jsonl`` (a rerun skips the cells already there).
With ``push: true`` the file is also uploaded once, as
``probes/cap-probe--<label>--<stamp>.jsonl`` under ``bedrock_trio.RESULTS_S3``.

usage::

    python notebooks/ablations/cap_probe.py notebooks/ablations/configs/cap_probe.yaml <run-name>

``ProbeRun`` lists the keys of a run.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bedrock_trio as bt  # noqa: E402  pylint: disable=wrong-import-position

# pylint: disable=wrong-import-position
from smolbench.io.results_store import format_run_ts, utcnow  # noqa: E402
from smolbench.experiments.run_config import RunModel, run_from_argv  # noqa: E402
from smolbench.deduction.horn.cli import Seeds  # noqa: E402

PROBE_DIR = bt.RESULTS_DIR / "cap_probe"
# Rungs of the probe are kept apart from the rungs of the study runs.
PROBE_RUNGS = bt.RUNGS_DIR / "cap_probe"
REASONING = {"reasoning_effort": "high"}
# Output caps listed on the Bedrock model cards.
CARD_CAPS = {"deepseek-v3.1": 8192, "nemotron-3-super-120b-a12b": 32768}
# Ids on the Converse API (bedrock-runtime), from the published cells.
CONVERSE_IDS = {
    "deepseek-v3.1": "deepseek.v3-v1:0",
    "nemotron-3-super-120b-a12b": "nvidia.nemotron-super-3-120b",
}


class ProbeRun(RunModel):
    """The keys of a probe."""

    transport: Literal["mantle", "converse"]
    region: str
    model: Literal[tuple(sorted(CONVERSE_IDS))]
    arm: str
    #: Output cap to probe.
    max_tokens: int
    seeds: Seeds = [100, 101]
    #: Upload the rows file to the bucket.
    push: bool = False
    #: Render the rung and stop.
    render_only: bool = False


def run_probe(a: ProbeRun) -> list[dict]:
    """Run outstanding probe cells and return every row of the label's file.

    Clears AWS_BEARER_TOKEN_BEDROCK and mints a fresh token for the target region.
    Writes rows to results/cap_probe/<label>.jsonl and uploads to S3 when ``push`` is set.
    """
    # The digest check needs the four paper arms, so they are rendered with the probe's arm.
    arms = tuple(dict.fromkeys(bt.HORN_PAPER_ARMS + (a.arm,)))
    rung = bt.render_horn_rung(bt.horn_m(a.model), a.seeds, rungs_dir=PROBE_RUNGS, arms=arms)
    if a.render_only:
        return []
    label = f"{a.transport}--{a.region}--{a.model}--{a.arm}--cap{a.max_tokens}"
    out = PROBE_DIR / f"{label}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    # A token is minted for the probe's own region; one left in the environment may be
    # for another region or expired.
    os.environ.pop("AWS_BEARER_TOKEN_BEDROCK", None)
    bt.mint_token(a.region)
    if a.transport == "mantle":
        bt.run_horn(
            bt.TRIO[a.model], a.region, REASONING, rung, a.seeds, 1, concurrency=4, out=out, arms=(a.arm,),
            max_tokens=a.max_tokens,
        )  # fmt: skip
    else:
        path = bt.REPO_ROOT / "scripts" / "deduction" / "horn" / "bedrock_sweep.py"
        bedrock_sweep = bt._load_script("smolbench_horn_bedrock_sweep", path)
        bedrock_sweep.run(bedrock_sweep.BedrockRun(
            model=CONVERSE_IDS[a.model], spec_key=a.model, region=a.region, rung_dir=str(rung), arms=[a.arm],
            seeds=a.seeds, replicates=1, max_tokens=a.max_tokens, context_length=bt.HORN_CONTEXT_LENGTH,
            extra_fields=REASONING, out=str(out),
        ))  # fmt: skip
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    if a.push and rows:
        key = bt.push_file(out, bt.RESULTS_S3, f"probes/cap-probe--{label}--{format_run_ts(utcnow())}.jsonl")
        print(f"pushed {key}")
    return rows


def main(argv: list[str] | None = None) -> int:
    """Run the probe a run file describes and print one line per cell."""
    a = run_from_argv(ProbeRun, argv)
    card_cap = CARD_CAPS[a.model]
    for r in run_probe(a):
        toks = r.get("completion_tokens")
        over = "-" if toks is None else str(toks > card_cap)
        print(
            f"{a.transport} {a.region} {a.model} {a.arm} s{r['seed']} cap={a.max_tokens} "
            f"verdict={r['verdict']} finish={r.get('finish_reason')} completion_tokens={toks} "
            f"over_card_cap({card_cap})={over} error={str(r.get('error') or r.get('reason') or '')[:300]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
