# Induction: family-ladder scaling study

The INDUCTION side of the family-ladder scaling study (periodic quizzes).
`smolbench/induction/README.md` has the task design and the shared experiment
API these scripts drive; `notebooks/README.md` has the path anchors that hold
across both studies.

```
induction/
  run_study.py            the driver          <- launched by literal path
  induction_eval.ipynb    the exploration notebook
  keys.env                the driver's own sibling (untracked)
  results/                S3-mirrored replicate YAMLs; not in the tree
  analysis/               the published table and analysis chain
```

## Layout

`run_study.py`, `induction_eval.ipynb` and `keys.env` stay at this study root,
and `results/` stays directly beneath it, for the two reasons
`notebooks/README.md` gives. `keys.env` carries the driver's AWS credentials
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
  the sweep config. The analysis scripts do NOT use `run_study.py` -- they
  take their own `MODELS` from `analysis/study_design.py`.
- `induction_eval.ipynb` -- the notebook for exploring and
  validating the study; framing cells document the as-served roster and the
  earliest-wins selection rule.

## analysis/ -- the published table and analysis chain

Each script puts `analysis/` on `sys.path` for its sibling imports, so it runs and
loads by path from any directory. Marks are read through
`LocalResultsStore.load_marks`, never scraped. A lane with no replicates (for `power_analysis.py`,
no pilot replicate) exits with a `sync_down()` hint, and an incomplete lane is
compared on its common seeds.

`run_all.py` prints a banner before each script so a long combined log says
whose numbers are whose, and keeps `multiplicity_sim` behind the key `with_sim`
(`run_all.py notebooks/induction/analysis/configs/run_all.yaml with-sim`)
because it is a slow Monte Carlo study.

| File | What it's for |
| --- | --- |
| `study_design.py` | The study design as read from `smolbench/common/study_config.toml` (roster, `[study]` parameters, `[analysis]` constants), the contrast tiers, the correction thresholds and the multiplicity corrections. Also the CMH/McNemar/GCMH/sign-flip kernels and the marks loader. Owns `MODELS`, `INFOS` and `RESULTS_DIR` for the whole `analysis/` chain. |
| `power_analysis.py` | Sizing scans and the power report for the family-ladder scaling study. |
| `multiplicity_sim.py` | Monte Carlo study of TEST and CORRECTION choice for this study. Reads the tree only for PART 2's measured design effect and writes its checkpoint into it as `multiplicity_sim_results.json`. |
| `posterior_power.py` | Posterior verdicts and paired bootstrap intervals for `notebooks/statistical_analyses.ipynb`. |
| `run_all.py` | The driver: runs `power_analysis.py`, then `multiplicity_sim.py` with `with_sim: true`. |

`induction_results.py` stands outside the chain: it writes the paper's accuracy table
from a results folder that the `fetch` run of `smolbench.induction.repro` downloads, not
from `results/`. The root `README.md` explains how to run it.

## What determined the procedure

The commits below predate `main`'s squashed history, so they are reachable only
from the older development branches.

1. **R = 30 replicates** came from the power analysis of the original three-model
   periodic study (commit `51bfc2d4`, rationale corrected in `e8b756ae`). It
   sized 15 clearly separated contrasts as harmonic-stratified CMH difference
   tests at Bonferroni alpha = 0.05/18; each reaches 80% power with R <= 14. It
   sized the three near-ties as TOST equivalence tests within +/-0.15 accuracy at
   alpha = 0.05/3; they need up to R = 29. One replicate of headroom gives 30. The
   script's own headline of 59 is the requirement when every contrast is a
   difference test, and was not used. The chromatic study (`4db8c838`) took its
   R = 30 from the periodic one.
2. **The 21-model ladder kept that R.** `power_analysis.py` is its
   pre-registration sizing check (commit `90ded367`). The same commit fixed the
   three contrast tiers.
3. **The multiplicity and error-rate plan** came from `multiplicity_sim.py`
   (commit `270f7600`). It kept the three-tier scheme: Bonferroni over the 210
   primary contrasts, Benjamini-Hochberg over the 63 secondary ones and
   Bonferroni over the 7 family gates. It also found that the design is matched
   on item, which favours a paired test over the planned unpaired CMH.

The reports that applied this plan to the collected data (`paired_analysis.py`,
`significance_report.py`, `extens_vs_noise.py`) did not determine the procedure
and were removed; commit `48db7963` on `main` has them.
