# Induction

This study compares intensional pattern rules alone with the same rules
followed by their extensional evidence list.

`noise_intens` pads the intensional prompt to the extensional token count under
the tested model's tokenizer, separating length from the added evidence. `zero`
uses an empty context and omits `$seq_len`, which would reveal the period-1
answer.

Conditions (`intens`, `extens`, `noise_intens`, `zero`) come from
`periodic.CONDITIONS` and remain ordered dictionary keys.

## Periodic patterns

A periodic pattern combines labels from rules firing at multiples of each period.

Intensional: "Every 2 positions write fizz. Every 3 positions write buzz."
Extensional: the intensional rules, then "Position 2: fizz. Position 3: buzz.
... Position 6: fizz|buzz."

Queries ask how many positions carry a label.

`pattern_options.py` holds the run-file keys that change the periods, labels or separator of a
run, and the rule that such a run needs an experiment name of its own; see
[Another pattern](../../notebooks/induction/README.md#another-pattern).

## The experiment API

`smolbench.experiments.experiment.Experiment` is the shared harness.
The driver is `notebooks/induction/run_study.py`.

### keys.env first, then import

Load `keys.env` before imports that read `EC2_*`: `ec2` captures them at import.

### Seed conventions

A replicate regenerates the same quiz with a new seed. Shards partition the
seed tuple by `r % count` and need separate EC2 state files and tags.

Each seed drives quiz and decoding randomness. Recreate prompts with
`make_quizzes(seed, model)`; the model controls noise-arm padding. For a run on another
pattern, pass its `PatternOptions` as `pattern` too: the default is the published one.

### Offline vs. billed methods

`summarize()` reads stored marks. Provisioning, running, and teardown use
billed EC2 instances.

## Reproducing the ICLR 2027 results

The root README walks through both paths:
[from the released results](../../README.md#rebuild-the-induction-table), and
[from a new run](../../README.md#run-the-induction-study-on-a-model) of
`notebooks/induction/run_study.py`. `configs/iclr.yaml` holds the `models`, `fetch`,
`check-data` and `report` runs on the released results; `repro.py` documents them and the
protocol record, `iclr.json`. For example:

```
python -m smolbench.induction.repro smolbench/induction/configs/iclr.yaml report
```
