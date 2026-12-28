# Induction: family-ladder scaling study

The INDUCTION side of the family-ladder scaling study (periodic quizzes).
`smolbench/induction/README.md` has the task design and the shared experiment
API these scripts drive; `notebooks/README.md` has the path anchors that hold
across both studies.

```
induction/
  run_study.py            the driver          <- launched by literal path
  keys.env                the driver's own sibling (untracked)
  results/                S3-mirrored replicate YAMLs; not in the tree
  analysis/               the published table
```

## Layout

`run_study.py` and `keys.env` stay at this study root, and `results/` stays
directly beneath it, for the two reasons `notebooks/README.md` gives. `keys.env` carries the driver's AWS credentials
plus any `EC2_*` / `INDUCTION_*` overrides (catalogued in `run_study.py`'s
module docstring); it is untracked with no committed example, because
credential-shaped files never enter the tree.

See the root [README's AWS setup](../../README.md#set-up-aws) for the credentials,
network, quota and results-bucket setup.

Everything else is free to be grouped, and is: nothing under `analysis/` writes
to the store, so a script's depth affects only where it reads from.

## Study driver

- `run_study.py` -- headless driver for the study; derives the roster
  (`MODELS`, `COT_ARGS`) from `smolbench/common/study_config.toml` and owns
  the sweep config.

`run_study.EXPERIMENT.sync_down()` fills `results/` from S3, for every model of the study;
[`smolbench/README.md`](../../smolbench/README.md#syncing-down-for-analysis) has the one-line command.

### Another pattern

By default a run asks about the published pattern: periods 1 to 9, new random labels for
each seed, and `|` between the labels of one position. The `pattern` key of a run file of
`scripts/fleet/run_shards.py` or `scripts/fleet/run_fleet.py` changes that:

```yaml
runs:
  divisors:
    model: gemma-4-12b
    count: 3
    types: g6e.12xlarge
    regions: "us-east-2,us-west-2"
    pattern:
      experiment: induction-divisors
      periods: [1, 2, 3, 5, 8, 9, 16, 45, 720]
      expect_seq_len: 720
```

| Key | Meaning |
|---|---|
| `experiment` | Name for the results: `induction-` and a word of your own, but not `induction-scaling`, the EC2 tag of the published study. Required with any key below, and refused without one. |
| `periods` | Nine distinct positive integers. |
| `expect_seq_len` | The least common multiple of `periods`, which is the number of positions the evidence lists. Required with `periods`: nine pairwise coprime periods give at least 9,699,690 positions, which fits no model's context. |
| `labels` | Nine labels, for the periods in ascending order. No label may hold a digit or the separator, or be part of another. |
| `sep` | Text between the labels of one position; not empty, and not part of any label of any seed. |

`PatternOptions` in `smolbench/induction/pattern_options.py` checks all of this when the run
file is read, before any instance is requested. A run of `run_study.py` by hand takes the same
keys as JSON in `keys.env`, and checks them when it starts:

```
INDUCTION_PATTERN='{"experiment": "induction-semicolons", "sep": ";"}'
```

A launcher sets this variable for every process it starts, so its run file wins over `keys.env`.

A result's key does not hold the pattern, so another pattern must have a name of its own:

- Its results go to `notebooks/<experiment>/results/`, or to `<experiment>/` in the bucket,
  and its fleet logs and supervisor state go with them. They cannot be taken for the published
  study's.
- **Use one name for one pattern.** Nothing compares the pattern with the results already
  stored under its name, so a second pattern under the same name would be mixed with the first.
- Its EC2 instances have tags and state files of their own, unless you set
  `EC2_EXPERIMENT_TAG` or a state file yourself. Run `run_study.py --teardown` with the same
  `INDUCTION_PATTERN` as the run, or it looks for another run's instance.
- `sync_down()` fetches the results if `INDUCTION_PATTERN` is still set.
  `scripts/results/audit_run_completeness.py`, `smolbench.induction.repro` and `analysis/`
  read the published study only.

The random labels are all that a seed changes in a prompt. With `labels` set, every replicate
has the same prompts and differs in the decoding seed alone.

## analysis/ -- the published table

`induction_results.py` writes the paper's accuracy table from a results folder that the
`fetch` run of `smolbench.induction.repro` downloads, not from `results/`. The root
`README.md` explains how to run it.

## What determined the procedure

The commits below predate `main`'s squashed history, so they are reachable only
from the older development branches.

1. **R = 30 replicates** came from the power analysis of the original three-model
   periodic study (commit `51bfc2d4`, rationale corrected in `e8b756ae`). It
   sized 15 clearly separated contrasts as harmonic-stratified CMH difference
   tests; each reaches 80% power with R <= 14. It sized the three near-ties as
   TOST equivalence tests within +/-0.15 accuracy; they need up to R = 29. Both
   used per-test thresholds stricter than 0.05. One replicate of headroom gives
   30. The script's own headline of 59 is the requirement when every contrast is
   a difference test, and was not used.
2. **The 21-model ladder kept that R.** `power_analysis.py` was its
   pre-registration sizing check (commit `90ded367`). The same commit fixed the
   three contrast tiers.
3. **The error-rate plan** came from a simulation study, `multiplicity_sim.py`
   (commit `270f7600`). It kept stricter per-test thresholds for the 210 primary
   contrasts and the 7 family gates. It also found that the design is matched on
   item, which favours a paired test over the planned unpaired CMH.

The stricter thresholds and the simulation study were removed on 2026-12-27 at the
owner's ruling; commit `299e4af8` is the last with them. The power analysis itself
(`power_analysis.py`, `study_design.py`, `posterior_power.py` and
`notebooks/statistical_analyses.ipynb`) was removed at the owner's decision too; commit
`32f0767c` has it, but at the uncorrected alpha of 0.05, which does not reproduce the
sizing above.

The reports that applied this plan to the collected data (`paired_analysis.py`,
`significance_report.py`, `extens_vs_noise.py`) did not determine the procedure
and were removed; commit `48db7963` on `main` has them.
