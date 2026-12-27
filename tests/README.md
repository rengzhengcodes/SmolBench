# tests/

## Running

```
uv sync --all-extras          # the suite imports the notebook extra (dotenv, pandas, scipy, statsmodels)
.venv/bin/python -m pytest tests/ -q
```

A bare `pytest` from the repo root also works: `pyproject.toml` sets
`pythonpath = ["."]` so `tests._paths` and `conftest` import cleanly
without a `tests/__init__.py`.

## Grouping

Tests are grouped by subsystem under test:

- `analysis/` -- the induction analysis chain (report rendering, statistics,
  run_all driver) over synthetic result trees from `_trees.py`, and the shared
  LaTeX tables and entropy figure.
- `tooling/` -- the import rules between layers, fleet and bucket provisioning,
  result audits and snapshots, architecture tooling, and notebook/statistics
  integration.
- `common/` -- answer parsing and the study roster.
- `storage/` -- the S3 bucket template, the raw run log, and the weights cache bucket.
- `io/` -- result files and the results store.
- `serving/` -- the OpenAI-compatible client, the provider, the Bedrock
  adapter, vLLM model roster, tokenizers, and attention-capture polling.
- `hosting/` -- EC2 lifecycle, instance payloads, and shared AWS helpers.
- `experiments/` -- run files, the replicate runner, and attention capture jobs
  and analysis.
- `induction/` -- the induction benchmark (periodic quizzes,
  golden fixtures).
- `deduction/` -- the Horn-rule benchmark (generator, checker, scoring
  modes, sweep drivers, reproduction CLI, tables and figures).

## Path conventions

- `tests/conftest.py` and `tests/fixtures/` stay at the `tests/` root:
  pytest resolves `conftest.py` by directory ancestry, so its fixtures reach
  every group.
- Import repo anchors from `tests/_paths.py` instead of hand-counting
  `parents[N]`; see that file for why.

## Shared fakes

`tests/fakes.py` holds every fake and helper that more than one test file uses:
`FakeAws` (S3 over a dict, other AWS operations from scripted replies),
`CaptureBox` (the attention-capture instance), `CharTokenizer`, synthetic
captures, stored runs and Horn cells. Fixtures that several files request are in
`tests/conftest.py`. A new shared helper belongs here, not in a test file.

## No `__init__.py` in subdirectories

Test module basenames must stay globally unique across all subdirectories
(pytest's rootdir-relative test IDs assume this when there's no package
marker). Do not add `__init__.py` or `conftest.py` inside `analysis/`,
`tooling/`, `common/`, `storage/`, `io/`, `serving/`, `hosting/`, `experiments/`,
`induction/` or `deduction/`.
