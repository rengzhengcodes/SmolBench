# notebooks/

One directory per study, each holding that study's driver and its analysis
code grouped by job. Result trees
(`notebooks/<study>/results/`) are gitignored; the induction tree mirrors the
S3 results store. Each study's own README covers its task design, run
instructions and contracts.

```
notebooks/
  induction/                  family-ladder induction study
    run_study.py                the driver           <- fleet launches this by path
    README.md                   task design, layout, how R was chosen
    results/                    S3-mirrored replicate YAMLs; gitignored  <- S3 key anchor
    analysis/                   the study's accuracy table
      induction_results.py        the accuracy table, from a fetched or local results folder
  deduction/                  Horn-rule deduction benchmark
    analysis/                   tables and figures from the released results
                                (make_figures.py; see smolbench/deduction/horn/README.md)
    ablations/                  cells and tables of the added Horn arms
  ablations/                  ablations over both studies: Bedrock serving, attention
                              entropy, output cap (see its README)
```

## What may not move

Neither rule below raises when broken; a bad move shows up as wrong data.

**`notebooks/<study>/results` is an S3 key.** `results_store.experiment_name`
mints the short S3 experiment prefix only from a repo-relative path of
exactly three components shaped `notebooks/<study>/results`; anything else
takes the full-path fallback and a different prefix. Scripts may sit at any
depth: `<study>` comes from the `notebook_dir` passed to `Experiment`, never from a
`__file__`. It is `induction`, or the experiment name of a run on
[another pattern](induction/README.md#another-pattern), whose folder holds only `results/`.

**`notebooks/induction/run_study.py` is loaded and launched by literal path.**
`scripts/fleet/study_paths.py` holds the path as `DRIVER`.
`scripts/fleet/lane_env.py` (imported by `scripts/fleet/run_fleet.py`) loads
it as a module and builds each lane's command from that path.
`scripts/fleet/run_shards.py` does the same for shards, and has the
supervisor match running shards with `pgrep -f notebooks/induction/run_study.py`.
`notebooks/induction/keys.env` must stay the driver's sibling: the driver
loads it from its own directory.

## Sibling imports inside a study

Analysis scripts import siblings by bare module name: run them by path, or put
their own directory on `sys.path` first.

## Tests

`tests/analysis/` checks that the induction analysis scripts load by path;
`tests/induction/test_induction_repro.py` covers the accuracy table.
