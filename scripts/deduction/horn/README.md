# Horn bench scripts

`smolbench/deduction/horn/README.md` specifies the experiment; the root `README.md` walks
through reproducing the ICLR 2027 results.

| script | what it does |
|---|---|
| `demo.py` | End-to-end check with no model: renders a small rung, serves the designed proofs from a local stub server, runs the sweep under both scoring modes, prints the report. |
| `calibrate_m.py` | Searches the ladder of lem-only calibration rungs for the chain length where a model's pass rate reaches the target. |
| `calibration_pick.py` | Fits a logistic curve in log m to the calibration levels and reports the level nearest the target crossing. |

The sweeps are modules of `smolbench/deduction/horn/`, started with `python -m`:

| module | what it does |
|---|---|
| `smolbench.deduction.horn.sweep` | Sends every cell (arm x seed x replicate) of a rung to an OpenAI-compatible endpoint (vLLM) and scores the answer. Rows go to a JSONL file; rerunning resumes. |
| `smolbench.deduction.horn.bedrock_sweep` | The same over the AWS Bedrock Converse API, with the caller's AWS credentials (`uv sync --extra aws`). |

Each script and module takes a run file and a run name (see [Run files](../../../README.md#run-files));
`configs/` holds one for `demo.py` and one for the endpoint sweep.

The `command` run of `smolbench/deduction/horn/configs/repro.yaml` prints a model's sweep run
file and command with the ICLR settings.

Sweep keys worth knowing (`EndpointRun` in `smolbench/deduction/horn/sweep.py`
lists them all):

- `spec_key` selects the roster model's thinking arguments; `thinking: on` or `off`
  overrides them.
- `scoring: iclr` or `default` selects the proof extraction rule (default `default`).
- `order: reverse` and `skip_from: [<rows>, ...]` let a second worker fill a rung from the
  other end without repeating cells that another file already holds.
- `exception` rows (transport failures) are retried on the next run. A second sweep on
  the same output file is refused.
