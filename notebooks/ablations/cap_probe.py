"""Probe if a Bedrock endpoint honours an output cap above the model-card cap.

The published Horn cells of DeepSeek V3.1 and Nemotron Super ran through the
Converse API in us-east-2 with a 131,072-token cap, and most of them used more
output than the caps on the model cards (8K and 32K). This script runs a few
Horn cells with a larger cap through one transport and reports, per cell, the
completion tokens and the finish reason. A completion longer than the
model-card cap shows that the endpoint honours the larger one.

Rows go to ``results/cap_probe/<label>.jsonl`` and to the bucket the run file
names, as ``<s3_uri>/cap-probe--<label>/deduction/horn/<model>/rows--*.jsonl``.
The label folder keeps the rows of two probes, and those of the protocol runs,
apart: they are rows of the same cells at different caps. A rerun skips the
cells in the local file, and over mantle also those in the bucket. The probes of
2026-11-13 are single files, ``probes/cap-probe--<label>--<stamp>.jsonl``.

usage::

    python notebooks/ablations/cap_probe.py \\
        notebooks/ablations/configs/cap_probe.yaml <run-name>

``ProbeRun`` lists the keys of a run.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Literal

import bedrock_trio as bt

from smolbench.experiments.run_config import RunModel, Seeds, run_from_argv
from smolbench.deduction.horn import bedrock_sweep, repro
from smolbench.deduction.horn.stats import row_lines

PROBE_DIR = bt.RESULTS_DIR / "cap_probe"
# Rungs of the probe are kept apart from the rungs of the study runs.
PROBE_RUNGS = bt.RUNGS_DIR / "cap_probe"
REASONING = {"reasoning_effort": "high"}
# Output caps listed on the Bedrock model cards, for the models a probe may
# name.
CARD_CAPS = {"deepseek-v3.1": 8192, "nemotron-3-super-120b-a12b": 32768}


class ProbeRun(RunModel):
    """The keys of a probe."""

    transport: Literal["mantle", "converse"]
    #: Bedrock region.
    region: str
    #: ``s3://bucket[/prefix]`` that gets the rows.
    s3_uri: str
    model: Literal[tuple(CARD_CAPS)]
    arm: str
    #: Output cap to probe.
    max_tokens: int
    seeds: Seeds = [100, 101]
    #: Render the rung and stop; nothing is sent or stored.
    render_only: bool = False


def run_probe(a: ProbeRun) -> list[dict]:
    """Run outstanding probe cells and return every row of the label's file.

    The file is ``results/cap_probe/<label>.jsonl``. Replaces
    ``AWS_BEARER_TOKEN_BEDROCK`` by a fresh token for the probe's region.

    Raises:
        RuntimeError: If the bucket cannot be listed; nothing is sent.
    """
    # The digest check needs the four paper arms, so they are rendered with the
    # probe's arm.
    arms = tuple(dict.fromkeys(bt.HORN_PAPER_ARMS + (a.arm,)))
    rung = bt.render_horn_rung(
        bt.horn_m(a.model), a.seeds, rungs_dir=PROBE_RUNGS, arms=arms
    )
    if a.render_only:
        return []
    label = f"{a.transport}--{a.region}--{a.model}--{a.arm}--cap{a.max_tokens}"
    out = PROBE_DIR / f"{label}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    s3_uri = f"{a.s3_uri.rstrip("/")}/cap-probe--{label}"
    bt.check_bucket(s3_uri)
    # A token is minted for the probe's own region; one left in the environment
    # may be for another region or expired.
    os.environ.pop("AWS_BEARER_TOKEN_BEDROCK", None)
    bt.mint_token(a.region)
    if a.transport == "mantle":
        bt.run_horn(
            bt.TRIO[a.model], a.region, REASONING, rung, a.seeds, 1, s3_uri,
            concurrency=4, out=out, arms=(a.arm,), max_tokens=a.max_tokens,
        )  # fmt: skip
    else:
        # The id of the published Converse cells, which can differ from the
        # bedrock-mantle id in ``bt.TRIO``.
        bedrock_sweep.run(bedrock_sweep.BedrockRun(
            model=repro.model_entry(a.model)["bedrock_model_id"],
            spec_key=a.model, region=a.region, rung_dir=str(rung),
            arms=[a.arm], seeds=a.seeds, replicates=1,
            max_tokens=a.max_tokens, context_length=bt.HORN_CONTEXT_LENGTH,
            extra_fields=REASONING, out=str(out),
        ))  # fmt: skip
        # ``run_horn`` pushes its rows itself; the Converse sweep is local.
        bt.push_horn_rows(a.model, s3_uri, out=out)
    print(f"rows are in {out} and below {s3_uri}")
    return [
        json.loads(line) for line in row_lines(out.read_text(encoding="utf-8"))
    ]


def main(argv: list[str] | None = None) -> int:
    """Run the probe a run file describes and print one line per cell."""
    a = run_from_argv(ProbeRun, argv)
    card_cap = CARD_CAPS[a.model]
    for r in run_probe(a):
        toks = r.get("completion_tokens")
        over = "-" if toks is None else str(toks > card_cap)
        print(
            f"{a.transport} {a.region} {a.model} {a.arm} "
            f"s{r["seed"]} cap={a.max_tokens} "
            f"verdict={r["verdict"]} finish={r.get("finish_reason")} "
            f"completion_tokens={toks} "
            f"over_card_cap({card_cap})={over} "
            f"error={str(r.get("error") or r.get("reason") or "")[:300]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
