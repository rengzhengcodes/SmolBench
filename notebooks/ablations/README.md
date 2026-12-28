# Ablations: SmolBench on Amazon Bedrock

This folder holds the ablations that reuse the two studies' run code:

| Ablation | Question | Where |
|---|---|---|
| Serving stack | Do both studies give the same picture on Amazon Bedrock, for three ladder models from three labs? | `notebooks/ablations/run_protocol.py`, `bedrock_trio.py` |
| Added induction arm | Does length-matched padding with irrelevant rules (`related_intens`), not whitespace, change accuracy? | `smolbench/induction/periodic.py` (`ABLATION_CONDITIONS`), run by `run_protocol.py` |
| Added Horn arms | Which part of the low-density prompt costs: line count (`rep`), rule structure (`tjunk`), leaf connection (`fwd`) or not knowing the lemmas (`marked-lemma`)? | `smolbench/deduction/horn/render.py` (`ABLATION_ARMS`), `notebooks/deduction/ablations/` |
| Attention entropy | How does the entropy of attention over the prompt differ between conditions? | `notebooks/ablations/attention_replay.py`, `run_attention.py`, `plot_entropy.py` |
| Output cap | Does an endpoint honour an output cap above the model-card cap? | `notebooks/ablations/cap_probe.py` |

The bucket `smolbench-rebuttals-414266451290`, its IAM policy `SmolbenchRebuttalsBucketRW` and
the EC2 tag `smolbench-rebuttal-attention` keep their names: stored objects and running
instances are keyed on them.

`run_protocol.py` runs both studies on Amazon Bedrock with reasoning switched on: periodic
induction (arms `intens`, `noise_intens`, `extens` and the ablation arm `related_intens`) and Horn-rule deduction (eight arms: the
paper arms `lem`, `pad`, `disc`, `both` and the ablation arms `fwd`, `tjunk`, `rep`,
`marked-lemma`). It runs them for three ladder models from three labs:

| roster key | Bedrock id | lab | parameters | Horn `m` |
|---|---|---|---|---|
| `gemma-4-31b` | `google.gemma-4-31b` (served under `/openai/v1`) | Google | 30.7B dense | 64 |
| `nemotron-3-super-120b-a12b` | `nvidia.nemotron-super-3-120b` | NVIDIA | 120B MoE, 12B active | 20 |
| `deepseek-v3.1` | `deepseek.v3.1` | DeepSeek | 685B MoE, 37B active | 64 |

The steps between them are 3.9x and 5.7x in total parameters. Bedrock hosts no other three
ladder models from different large labs: Qwen3.5 is only on SageMaker, and Gemma-4 E2B/12B and
Nemotron-3 Nano-4B are not hosted.

These runs differ from the ICLR runs in:

- **Serving stack.** They use bedrock-mantle. The published induction rows and the Gemma Horn
  rows came from self-hosted vLLM.
- **Induction temperature.** It is not sent, as at ICLR, but the server default here is
  Bedrock's, not the one of vLLM's `generation_config.json`.
- **Seeding.** Every request is seeded: the replicate seed for induction, the replicate index
  for Horn. The published DeepSeek and Nemotron Horn rows came from unseeded Converse calls.
- **Reasoning switch.** `reasoning_effort: high` is tried first for every model, where the ICLR
  induction runs sent `chat_template_kwargs`.
- **Arms.** On this branch `extens` and `noise_intens` differ from the published arms (see
  Caveats).

The output budgets follow the ICLR rule.

| File | Contents |
|---|---|
| `run_protocol.py` | The entry point: one study of one model per process (authenticate, force reasoning, check prompts, run), and a report over the bucket |
| `bedrock_trio.py` | Roster, endpoint switch, bucket transfers and reasoning checks over the existing run code |
| `configs/` | [Run files](../../README.md#run-files); `protocol.yaml` is the published protocol |
| `cap_probe.py` | Probes whether an endpoint honours an output cap above the model-card cap |
| `attention_replay.py` | Replays stored induction and Horn transcripts through self-hosted checkpoints to capture attention (see below) |
| `run_attention.py` | The replay from the command line: plan, launch (with `--approved`), audit |
| `plot_entropy.py` | The attention figure; its `recompute` run mirrors the captures and prints their statistics |
| `attention_state/` | EC2 state of a replay in progress (not committed) |
| `results/` | Local mirror of the bucket (not committed), described below |
| `rungs/` | Rendered Horn rungs (not committed) |

## Results

The private bucket `s3://smolbench-rebuttals-414266451290/bedrock-trio` (`us-west-2`) is the
store of record. Bedrock inference runs in `us-east-1` by default; `us-east-2` and
`us-west-2` serve the same three model ids, and the protocol runs of 2026-11-16 used all
three regions. Objects are append-only: nothing is
overwritten or deleted, and a rerun adds new stamped keys.

| Key below the prefix | Contents |
|---|---|
| `induction/<model>/seed=<s>/<arm>--<stamp>.yaml` | One induction replicate, in the released-results layout |
| `deduction/horn/<model>/rows--<stamp>.jsonl` | A part of Horn rows: the rows one push added |
| `probes/probes--<stamp>.json` | Model id and the reasoning fields it accepted, one file per run |
| `probes/cap-probe--<label>/deduction/horn/<model>/rows--<stamp>.jsonl` | Rows of one output-cap probe (`cap_probe.py`; its run file gives `probes` as `s3_uri`) |
| `probes/cap-probe--<label>--<stamp>.jsonl` | Rows of the probes of 2026-11-13, one file per probe |
| `attention-v2/induction/<model>/seed=<s>/<arm>--<stamp>/q<i>.r<rank>.{npz,json}` | Attention summary of one induction mark, one object pair per tensor-parallel rank |
| `attention-v2/induction/<model>/seed=<s>/<arm>--<stamp>/manifest--<ts>.json` | What one replay captured for that run |
| `attention-v2/deduction/horn/<model>/<rung>/<arm>/s<seed>.rep<rep>.r<rank>.{npz,json}` | Attention summary of one Horn cell, with manifests beside them |
| `attention-v2-check/` | One Gemma seed captured in both capture modes, to compare them |

`results/` is a mirror that the reports read: `results/induction/induction/<model>/seed=<s>/...`
(what `smolbench.induction.repro` reads), `results/horn/<model>.jsonl` (what
`smolbench.deduction.horn.repro report` reads) and `results/probes/`. A run mirrors its own model
when it ends. The `report` run of `run_protocol.py` mirrors both studies of all three models, so
a fresh checkout can report from the bucket alone.

A run resumes from the bucket, not from the local files: a Horn run pulls the bucket's rows
before it picks the cells to run, and induction asks the bucket whether a replicate exists.
A run on a second machine therefore continues where the first stopped, without re-billing
finished work. The exception is a cap probe over the Converse API (`cap_probe.py`): it stores
its rows in the bucket but skips only the cells in its local file, so a second machine bills
them again. Horn rows are pushed every 200 new rows and when the run ends; on an
interrupt the cells already running finish and their rows are kept and pushed.
There is no local-only run: without access to the bucket a run stops before it bills anything.

A smoke run (`smoke: true`) writes under `bedrock-trio/smoke-2/` with the same layout and
mirrors to `results/smoke-2/`, so the protocol prefix only ever holds protocol runs.
`bedrock-trio/smoke/` holds the first smoke (2026-11-13). Its scores are valid, but the
non-ASCII characters of its stored reasoning and responses are mis-decoded (UTF-8 read as
ISO-8859-1; the stream reader is fixed since). Nothing reads that prefix.

### Protocol runs of 2026-11-16

Seeded, on bedrock-mantle. Induction: 30 seeds per arm, accuracy over 270 questions, with
95% bootstrap intervals that resample seeds (10,000 draws).

| | high density (`intens`) | with whitespace (`noise_intens`) | with related rules (`related_intens`) | rules, then listing (`extens`) |
|---|---|---|---|---|
| Gemma 4 31B | 1.000 [1.000, 1.000] | 0.996 [0.989, 1.000] | 0.981 [0.959, 1.000] | 1.000 [1.000, 1.000] |
| Nemotron 3 Super | 0.993 [0.981, 1.000] | 0.993 [0.981, 1.000] | 0.919 [0.874, 0.956] | 0.956 [0.911, 0.989] |
| DeepSeek V3.1 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 0.967 [0.941, 0.989] | 1.000 [1.000, 1.000] |

An arm with 270 of 270 correct has no variance over seeds, so its bootstrap interval is a
point; the exact binomial interval for 270 of 270 is 0.986 to 1.000. That interval treats the
270 questions as independent. With the seed as the unit, as in the bootstrap, 30 of 30 seeds
gives 0.884 to 1.000.

Horn: 100 seeds × 3 replicates per arm (300 cells), pass rate in percent.

| | `lem` | `pad` | `disc` | `both` | `fwd` | `tjunk` | `rep` | `marked-lemma` |
|---|---|---|---|---|---|---|---|---|
| Gemma 4 31B (`m`=64) | 67.3 | 59.3 | 24.7 | 10.7 | 16.0 | 21.3 | 77.7 | 15.7 |
| Nemotron 3 Super (`m`=20) | 66.0 | 49.3 | 7.7 | 8.0 | 12.3 | 33.7 | 64.7 | 14.0 |
| DeepSeek V3.1 (`m`=64) | 65.0 | 45.0 | 12.3 | 12.3 | 29.0 | 32.7 | 72.7 | 33.3 |

`tjunk` minus `both`, seed-paired (`smolbench.deduction.horn.stats.contrast`): Gemma +10.7
points (95% interval +4.7 to +16.7, p = 0.0011), Nemotron +25.7 (+19.3 to +32.0, p < 5e-05),
DeepSeek +20.3 (+15.0 to +26.0, p < 5e-05).

Regions: Gemma 2,027 cells in `us-east-1` and 373 in `us-east-2`; Nemotron 990 in
`us-east-1`, 610 in `us-east-2` and 800 in `us-west-2`; DeepSeek all in `us-east-1`. A
replicate is 800 cells, so one replicate of Gemma and one of Nemotron were split between two
regions, and the arms of those replicates are not balanced by region by construction. Each
row records its region in `provider`.

## Caveats

- **Horn arms.** `horn_repro.report` gives contrasts for the four paper arms only; the four
  ablation arms appear in its per-arm pass rates and in the counts that `run_protocol.py` prints.
- **Output budgets.** Both studies send the ICLR budgets: for Horn a 131,072-token cap cut
  to fit a 131,072-token context, for induction `run_study.completion_budget`.
  bedrock-mantle honours them. `cap_probe.py` checked this on 2026-11-13 on mantle in
  `us-east-1` and `us-east-2` and on the Converse API in `us-east-2`: all three returned
  completions above the output caps on the model cards (8K for DeepSeek V3.1, 32K for
  Nemotron Super). The cap a cell sends is 131,072 less 1.5 times its prompt tokens and 1,024,
  so it is below 131,072 (`sweep.output_cap`). The probe covers DeepSeek V3.1 and Nemotron
  Super with Horn's `max_tokens` field; it does not cover Gemma 4 31B or the
  `max_completion_tokens` field that induction sends. Its rows are in the bucket as
  `probes/cap-probe--<label>--<stamp>.jsonl`. The first smoke sent the model-card caps, so
  most of its Horn answers were truncated; that is one more reason `bedrock-trio/smoke/`
  is not read.
- **Answers in the reasoning channel.** Bedrock sometimes returns an induction answer as
  the whole reasoning text with an empty response (seen for Nemotron Super on `extens`: 3 of
  18 marks in the smoke, each 4 completion tokens long and each the correct number). Such a
  mark is graded as wrong, as an empty answer was at ICLR, and `run_protocol.py` counts it as
  `empty_response`. It passes the reasoning check, which only tests for reasoning text.
- **Horn reference.** The published DeepSeek and Nemotron Horn rows ran through the Bedrock
  Converse API in `us-east-2` without a seed. The `report` run prints their pass rates and
  answer lengths (`bedrock_trio.horn_reference`, from
  `notebooks/deduction/ablations/bedrock_cells.csv`) below the counts of the seeded mantle runs.
- **`related_intens`.** The ablation arm for induction: the rules, then irrelevant rules of the
  same form (one of the replicate's periods with a fresh label that no question asks about),
  filled to the token count of `extens` under the model's tokenizer, with a few whitespace
  tokens to make the count exact (about 3,500 to 4,700 added lines). The added lines are
  one stream per seed, the same for every model. Adding the arm leaves the prompts of the
  other three arms unchanged. It is the induction counterpart of the Horn arm `tjunk`:
  padding that is irrelevant but has the structure of the relevant information. The
  placement differs: the added lines all follow the nine real rules, where the `tjunk` trees
  are interleaved with the lemmas.
- **Horn `pad` length.** The renderer matches the `pad` filler to `both` in tokens of
  tiktoken's `cl100k_base`, where the two prompts differ by one or two tokens. Under the
  models' own tokenizers they differ: for seeds 100 and 150, `pad` is 23% shorter than `both`
  for Gemma 4 31B (`m`=64), 15% longer for DeepSeek V3.1 (`m`=64) and 9% longer for Nemotron
  3 Super (`m`=20). `disc`, `fwd` and `tjunk` stay within 0.4% of `both`. A contrast against
  `pad` therefore includes a length difference whose sign depends on the model; `tjunk`
  minus `both` does not. The published rungs have the same property.
- **Horn truncation.** The Horn table gives pass rates only. In the published Converse rows
  (`notebooks/deduction/ablations/bedrock_cells.csv`), the cells of 300 that end at the output
  cap are, for Nemotron 3 Super, 31 (`lem`), 45 (`rep`), 69 (`pad`), 109 (`tjunk`), 191
  (`both`) and 216 (`disc`), and for DeepSeek V3.1 at most 4 in any arm. The rows of the
  runs reported here carry `finish_reason`, so the same count can be taken from the bucket.
- **`extens`.** On this branch the `extens` context is the intensional rules followed by the
  listing. The published `extens` and `noise_intens` values come from the earlier arm, which
  carried the listing only, so only `intens` is like-for-like with the published values. The
  prompt check of an induction run (`bedrock_trio.check_induction_prompts`) compares each arm
  with the released prompts in the way that matches this.

## Attention

Bedrock returns no attention weights. `attention_replay.py` replays each stored induction
mark or Horn cell (prompt, returned reasoning, answer) through the matching open-weights
checkpoint on a self-hosted vLLM server on EC2, teacher-forced, with a capture plugin. For
each token after the prompt (the reasoning, its delimiters and the answer), layer and head
it measures:

- the prompt entropy: the Shannon entropy, in nats, of the attention weights on the input
  prompt after they are renormalized to sum to 1;
- the entropy of the whole attention row;
- the attention mass on four classes of earlier tokens: the informative prompt, the
  padding (the whitespace of `noise_intens`, the added rule lines of `related_intens`),
  template tokens (with the prompt's other whitespace and, for Horn, the system turn), and
  the response so far.

There are two capture modes. `mass` stores one value per response token (float16 arrays,
about 35 MB per induction mark for Gemma 4 31B). `summary` stores, per layer and head, the
sums over the response tokens and the counts they need, which is all the tables below use
(8 bytes per layer, head and stored sum: about 30 kB per mark for Nemotron 3 Super, 200 kB
for Gemma 4 31B and 800 kB for DeepSeek V3.1 in version 3, and twice that in version 4,
plus the token classes). The two modes agree: on Gemma seed 0 the per-layer mean prompt entropy
differs by at most 2e-5 nats over 36 marks. Horn cells are captured in `summary` mode only,
because a Horn answer runs to tens of thousands of tokens.

`read_captures` averages the prompt entropy over one response and then over responses, and
reports global-attention and sliding-window layers apart. A response token with no prompt
token in reach (late tokens in a sliding-window layer) has no prompt entropy and is left
out. `read_entropy_table` gives the same statistic for each study and arm. `pull_captures`
mirrors the stored captures for them. Only captures that a manifest records as verified are
read.

The captures measure the open checkpoint reading Bedrock's text, not Bedrock's own serving.
`attention_replay.APPROXIMATIONS` lists the differences: token ids are encoded again from
text, the chat template is the open repository's, and newlines around the thinking
delimiters are not restored.

`run_attention.py` runs the replay of one model and study:

- Without a switch it plans the replay offline (jobs, tokens, errors, storage estimate). Planning
  makes no AWS call.
- `--approved` launches. `replay_model` provisions one billed EC2 spot GPU
  instance, serves the checkpoint, captures, terminates the instance and then audits every
  stored array against the model's shape. It refuses anything but the literal `True` before
  any AWS client is built.

The `recompute` run of `plot_entropy.py` reports the captures already stored.

Safeguards: a mark with mis-decoded text is listed as an error and never sent; jobs already
in the bucket are skipped; uploads use `If-None-Match: *`, so they cannot replace an
object; a job with only some of its rank objects is reported as partial.

The instance serves from the fleet's weight mirror (`EC2_S3_MODEL_CACHE`, which
`run_attention.py` sets; `scripts/setup/provision_weights_cache.py` creates it). `replay_model` refuses to launch without it: on 2026-11-16 an
instance without the mirror was billed for 15 minutes and vLLM failed at startup.

`deepseek-v3.1`: vLLM serves it with multi-head latent attention. The plugin captures that
layer by rebuilding per-head keys and values with the layer's own projection, as vLLM's
prefill path does. The pinned vLLM image starts this model only when the weight mirror holds
the repository's metadata archive (`meta.tar`, with `tokenizer.json`; added 2026-11-16).
Without the archive vLLM fails at startup on a billed instance. For capture it is served with
a 49,152-token context by default; `capture_max_model_len` raises it. The longest cell
captured is 121,265 tokens, with a 122,880-token context and a GPU memory share of 0.98; the
DeepSeek runs in `configs/attention.yaml` set both. vLLM's flash-attention backend for this layer treats a sequence of 512 tokens or fewer
as decode, a path the plugin refuses to capture, so the plugin sets that threshold to 1 when
it loads; short `intens` marks then take the captured prefill path.

### Captures of 2026-11-16 and 2026-11-17

Induction: all 30 seeds, four arms, 9 questions per replicate (270 responses per arm). Horn:
the arms `lem`, `pad`, `both` and `tjunk`, seeds 100 to 189, replicates 0 to 2 (270 responses
per arm, as for induction). Mean prompt entropy in nats; for Gemma
4 31B over its 10 global-attention layers (of 60), for the others over all attention layers:
the 8 attention layers among Nemotron 3 Super's 88 blocks, and DeepSeek V3.1's 61 layers.

Prompt entropy is at most the logarithm of the number of prompt tokens, and it is reported
here without that normalization. The arms differ in length: `intens` and `lem` are the
short arms, and `pad` differs from `both` in the models' own tokens (see Caveats). Only arms
of equal length compare directly: `noise_intens`, `extens` and `related_intens` within one
model, and `both` with `tjunk`.

| | Gemma 4 31B | Nemotron 3 Super | DeepSeek V3.1 |
|---|---|---|---|
| induction `intens` | 2.466 [2.462, 2.471] | 2.418 [2.395, 2.439] | 1.309 [1.299, 1.320] |
| induction `noise_intens` | 4.638 [4.625, 4.652] | 3.116 [3.107, 3.124] | 2.118 [2.105, 2.130] |
| induction `extens` | 5.863 [5.852, 5.876] | 3.998 [3.981, 4.015] | 2.584 [2.572, 2.595] |
| induction `related_intens` | 6.212 [6.174, 6.251] | 4.170 [4.064, 4.275] | 2.517 [2.505, 2.529] |
| Horn `lem` | 5.035 [5.030, 5.039] | 3.186 [3.165, 3.207] | 1.941 [1.928, 1.953] |
| Horn `pad` | 5.858 [5.854, 5.862] | 3.822 [3.798, 3.844] | 2.233 [2.216, 2.249] |
| Horn `both` | 6.358 [6.350, 6.367] | 3.789 [3.765, 3.814] | 2.088 [2.060, 2.117] |
| Horn `tjunk` | 6.272 [6.265, 6.279] | 3.694 [3.670, 3.717] | 2.262 [2.237, 2.287] |

The brackets are 95% bootstrap intervals (`attention_replay.entropy_ci`, 10,000 draws).
Responses of one seed share their context, so a draw resamples whole seeds (30 for induction, 90
for Horn) and takes the mean over the responses of the drawn seeds.

Every cell has all 270 responses. Twenty-four of them were captured in a second pass on
2026-11-18 (`run_attention.py` with `job_ids` and `fill: true`):

- DeepSeek V3.1, 6 Horn cells of about 87,000 tokens: the first attempt stopped the engine,
  because vLLM bounds one model step at 300 s. The capture serve now sets
  `VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS` to 3600.
- DeepSeek V3.1, 7 Horn cells and 3 induction marks of 101,000 to 121,000 tokens: captured
  with a 122,880-token context and `gpu_memory_utilization: 0.98`. A 131,072-token context
  does not start on 8 x H200 (no memory is left for the cache).
- Gemma 4 31B, 7 induction marks and 1 Horn cell: one rank had failed the self-check with a
  relative error of 0.031 to 0.040. They were recaptured with `gate_tol: 0.05`; the failing
  layers are sliding-window layers with small outputs, where the relative error is large for
  an ordinary absolute error. Their metas record the tolerance, and the audit refuses any
  tolerance above 0.05.

`plot_entropy.py` draws this table as `figures/entropy_ci.pdf`, from the intervals that its
`recompute` run writes:

```
python notebooks/ablations/plot_entropy.py notebooks/ablations/configs/plot_entropy.yaml recompute
```

`bedrock-trio/smoke-2/attention/` holds the Gemma pilot on the second smoke (54 jobs). It
predates the prompt entropy and the `related_intens` arm and is not read.

The offline tests are in `tests/ablations/test_attention_replay.py`,
`tests/experiments/test_attention*.py` and
`tests/hosting/test_attention_capture_plugin.py`. The capture plugin tests need torch,
which the `dev` extra installs (CPU build); they run in the default suite and fail
without it.

## Run

You need:
- AWS credentials that can call Bedrock in `us-east-1` and read and write the results
  bucket in `us-west-2`. `run_protocol.py` and `cap_probe.py` mint a short-term bearer token
  from them and ignore an `AWS_BEARER_TOKEN_BEDROCK` that is already set.
- Access to the three models.
- The Hugging Face tokenizers. `google/gemma-4-31B-it` is gated, so set `HF_TOKEN` unless
  it is already cached.

Install with `uv sync --all-extras`. A YAML file describes the experiment and each process takes
one entry of it. `smoke` runs 2 Horn seeds × 1 replicate of one model:

```
python notebooks/ablations/run_protocol.py notebooks/ablations/configs/protocol.yaml smoke
python notebooks/ablations/run_protocol.py notebooks/ablations/configs/protocol.yaml gemma-4-31b-induction
python notebooks/ablations/run_protocol.py notebooks/ablations/configs/protocol.yaml gemma-4-31b-horn
```

A rerun skips finished replicates and rows. A run ends in an error (exit code 1) if any stored
answer of its model came back without reasoning.

Leave out the run name to list the runs of a file. For a new experiment, copy
`configs/protocol.yaml`; keys left out keep the protocol values, and the pydantic
models `InductionRun` and `HornRun` in `run_protocol.py` list them all.

Mirror the bucket, print the counts of both studies next to the published Bedrock Horn cells, and
make the reasoning check over everything stored (this sends no request to a model):

```
python notebooks/ablations/run_protocol.py notebooks/ablations/configs/protocol.yaml report
```

The attention replay takes a run file too:

```
python notebooks/ablations/run_attention.py notebooks/ablations/configs/attention.yaml induction
python notebooks/ablations/run_attention.py notebooks/ablations/configs/attention.yaml horn
python notebooks/ablations/run_attention.py notebooks/ablations/configs/attention.yaml deepseek-induction
python notebooks/ablations/run_attention.py notebooks/ablations/configs/attention.yaml deepseek-horn
```

`run_attention.py` prints the plan and stops; it launches only with `--approved`.

The `report` run fills the local mirror but does not score it. To score it against the
published values, run these two commands separately. They read the mirror of the protocol
runs, not that of a smoke run:

```
python -m smolbench.induction.repro smolbench/induction/configs/iclr.yaml report-bedrock
python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml report-bedrock
```

The offline tests are in `tests/ablations/`.
