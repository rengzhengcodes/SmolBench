# SmolBench

SmolBench measures how the way information is presented in a prompt affects a language
model's reasoning. It holds two studies:

- **Induction.** Models infer periodic patterns from either a compact rule or a list of
  examples. See `smolbench/induction/README.md`.
- **Horn-rule deduction.** Models prove a goal from a library of Horn rules. The library
  is shown compactly (high density), with every lemma's full derivation tree (low
  density), with length-matched irrelevant text, or with dead trees that can't be used. See
  `smolbench/deduction/horn/README.md`.

This page explains how to install the code, rebuild the Horn and induction tables from the
released results, and run the benchmarks yourself.

## Before you begin

You need the following:

- Linux with Python 3.12.
- [uv](https://docs.astral.sh/uv/) to install the dependencies.
- The released Horn results folder, `smolbench-horn-data-v1` (2.1 GB), to rebuild the
  tables and figures without running any model.
- To run models yourself: a GPU server with [vLLM](https://docs.vllm.ai/) for
  self-hosted models, or AWS credentials with Amazon Bedrock access for Bedrock-hosted
  models (see [Set up AWS](#set-up-aws)).
- The released induction results (1.1 GB), to rebuild the induction table. They are in
  the public bucket `s3://smolbench-public-release`, which needs no AWS credentials.
- To run the induction study: AWS credentials that can launch GPU spot instances on EC2
  and write to an S3 bucket you own (see [Set up AWS](#set-up-aws)).

## Install

1. Clone the repository and change into it.
1. Install the dependencies:

   ```
   uv sync
   ```

   To run Bedrock-hosted models, add the `aws` extra. To run tests, install all extras;
   the suite imports the notebook extra:

   ```
   uv sync --all-extras
   ```

The commands on this page assume the virtual environment is active
(`source .venv/bin/activate`), or that you prefix them with `uv run`.

## Run files

Every script that takes parameters reads them from a YAML file, and the command line names
one run of it:

```
python <script> <config.yaml> <run-name>
```

```yaml
defaults: {command: render, seeds: 100-199}   # optional, laid under every run
runs:
  m12: {m: 12, out: rungs/m12}                # a run is a name and its keys
  m24: {m: 24, out: rungs/m24}
```

- Leave out the run name to list the runs of a file. A script whose keys all have defaults
  also runs with no file.
- The pydantic model in each script (a subclass of `RunModel`) lists its keys and their
  defaults. Every run in the file is checked before one starts, and an unknown key, a
  repeated key or a bad value is an error that names the key.
- The `configs/` folder next to a script holds the run files this repository uses. Copy one
  for a new experiment.
- Words that authorize or withhold an action for one launch stay on the command line, such as
  `--approved`, `--terminate` and `--dry-run`. They are refused as keys, so a copied file
  can't carry them.
- Secrets stay in the environment (for example `HORN_API_KEY` or `AWS_BEARER_TOKEN_BEDROCK`),
  never in a run file.

Run the commands on this page from the repository root; the paths in the run files are
relative to it.

## Set up AWS

Two scripts in `scripts/setup/` create the buckets, the IAM policy and the IAM role, once.
A launch creates none of these. Run the scripts with administrator credentials, from
the repository root; every step is idempotent.

| Script | Creates | Needed for |
|---|---|---|
| `scripts/setup/provision_results_bucket.py` | The results bucket, its policy, and the policy's attachment to the operator group (step 4) | The S3 results store |
| `scripts/setup/provision_weights_cache.py` | The cache bucket, and the role and instance profile that let an instance use it (step 5) | Launches with `EC2_S3_MODEL_CACHE` set |

A launch does two things in your account before it requests a machine:

- In a launch region, `smolbench-inference` (`EC2_SECURITY_GROUP_NAME`) gets TCP
  ingress on ports 8000 and 9000 from the caller's current public IPv4 `/32`. Existing
  rules on a pre-existing group are not removed.
- Only when `EC2_S3_MODEL_CACHE` is set, it checks that the cache bucket exists and that
  the instance profile `smolbench-ec2-role` (`EC2_INSTANCE_ROLE_NAME`) exists with a role.
  If not, it stops with an error that names `scripts/setup/provision_weights_cache.py`.

The AMI is resolved from the public Deep Learning AMI SSM parameter configured by
`EC2_AMI_SSM_PARAM`.

What you set up yourself:

1. **Credentials and IAM.** For EC2 and the results store, boto3's standard credential
   chain is used with fresh sessions/clients, so updated credentials files apply on the
   next operation. The operator who launches needs no right to create a bucket, role or
   policy. Allow these EC2 actions:
   `ec2:DescribeInstances`, `ec2:DescribeSecurityGroups`, `ec2:DescribeVpcs`,
   `ec2:DescribeSubnets`, `ec2:DescribeSpotPriceHistory`,
   `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeInstanceAttribute`,
   `ec2:DescribeImages`, `ec2:DescribeCapacityReservations`, `ec2:RunInstances`,
   `ec2:TerminateInstances`, `ec2:CreateSecurityGroup`,
   `ec2:AuthorizeSecurityGroupIngress`, and `ec2:CreateTags` (`run_instances` uses
   `TagSpecifications`). Also allow `ssm:GetParameter`. With the model cache enabled,
   allow `iam:PassRole` on the role `EC2_INSTANCE_ROLE_NAME`, and for the two checks
   `s3:ListBucket` on the cache bucket and `iam:GetInstanceProfile` on the instance
   profile. A launch also works without the last two. A refused bucket check passes if
   the bucket's name ends with your account id (`sts:GetCallerIdentity`, which needs no
   permission). A refused profile check is logged and the profile is assumed to exist;
   if it does not, EC2 refuses the launch. Results storage needs `s3:ListBucket`,
   `s3:GetObject`, and `s3:PutObject` on your results bucket (`ListBucket` on the bucket,
   `GetObject` and `PutObject` on its objects).
2. **Networking.** Keep a default VPC with at least one subnet in every region you
   hunt. The provisioner looks up only the default VPC and its subnets; a region without
   either is skipped.
3. **GPU quota.** The default `EC2_INSTANCE_TYPES` are `p5e.48xlarge` and
   `p5.48xlarge`, each using 192 vCPUs. In each hunted region request a Spot P-instance
   vCPU quota of at least 192, or the On-Demand quota when `EC2_MARKET=on-demand`.
   The default regions come from `[fleet].regions` in
   `smolbench/common/study_config.toml` with `AWS_REGION` prepended; override them with
   `EC2_REGIONS`.
4. **Results bucket.** Create your own S3 bucket with Block Public Access enabled and
   versioning enabled, or run
   `.venv/bin/python scripts/setup/provision_results_bucket.py`.
   With no arguments the script resolves the bucket from `SMOLBENCH_RESULTS_S3` or
   `[results].bucket`, creates it in `us-west-2` (tolerating an existing bucket), enables
   all four public-access blocks and versioning. It creates or reuses the
   `SmolbenchResultsBucketRW` policy (`ListBucket`, `GetObject`, `PutObject`, and
   `DeleteObject`) and attaches it to the existing `smolbench-ec2-operators` IAM group.
   A [run file](#run-files) with `bucket` and `policy_name`, such as
   `scripts/setup/configs/provision_results_bucket.yaml`, provisions another private
   bucket of the same shape; the ablations bucket `smolbench-rebuttals-414266451290`
   (policy `SmolbenchRebuttalsBucketRW`) was created this way.
   Before running the script, have an IAM administrator create that group and add your
   operator IAM user; the script does not create the group and fails if it cannot attach
   the policy. It needs administrator-scoped credentials. To run the script, allow
   `s3:CreateBucket`,
   `s3:PutBucketPublicAccessBlock`, `s3:PutBucketVersioning`, `iam:CreatePolicy`,
   `iam:ListPolicies`, and `iam:AttachGroupPolicy`. Alternatively, provision the bucket
   yourself. Point the store at it with `SMOLBENCH_RESULTS_S3=s3://<your-bucket>` and
   `SMOLBENCH_RESULTS_S3_REGION`, or set `[results].bucket` and `[results].region` in
   `smolbench/common/study_config.toml`.
5. **Weights cache (optional).** `EC2_S3_MODEL_CACHE` is an `s3://` URI for the
   model-weight cache, `EC2_S3_CACHE_REGION` its region (default `AWS_REGION`). Set it up
   once, with the values that your launches will use:

   ```
   EC2_S3_MODEL_CACHE=s3://<your-bucket>/hf EC2_S3_CACHE_REGION=us-west-2 \
       .venv/bin/python scripts/setup/provision_weights_cache.py
   ```

   The script takes the bucket, the region and the role name (`EC2_INSTANCE_ROLE_NAME`)
   from the environment, by the same code as a launch, so it has no run-file keys. It does
   not load a `keys.env`. The lanes of `run_fleet.py` take the bucket and region from the
   shell, but a role name other than the default only from `notebooks/induction/keys.env`.
   The script creates the bucket if absent, and creates or updates the role
   and instance profile: list/read/write access to that one bucket (no delete) and
   `AmazonSSMManagedInstanceCore`. It needs `s3:ListBucket`, `s3:CreateBucket`,
   `iam:CreateRole`, `iam:PutRolePolicy`, `iam:AttachRolePolicy`,
   `iam:CreateInstanceProfile`, `iam:AddRoleToInstanceProfile`, and `iam:PassRole` on the
   role.

   Run the script again whenever you change `EC2_S3_MODEL_CACHE` to another bucket or
   change `EC2_INSTANCE_ROLE_NAME`. The role reaches only the bucket of the last run, and
   a launch does not notice a role that points at another bucket: its instance then can't
   use the cache and downloads the weights from Hugging Face.
6. **Optional settings.** `EC2_KEY_NAME` names an existing key pair for SSH;
   `HF_TOKEN` is needed only for gated models.
7. **Bedrock.** The current roster uses `us-east-2` for Bedrock models
   (`bedrock_region` in `smolbench/deduction/horn/iclr.json`). Enable access in the
   Bedrock console for those model IDs in that region. The sweep
   `python -m smolbench.deduction.horn.bedrock_sweep` loads
   `AWS_BEARER_TOKEN_BEDROCK` (a Bedrock API key) from the repository-root `.env`, or
   uses boto3's standard chain, which needs Bedrock `InvokeModelWithResponseStream`
   access for its `converse_stream` call. For the `smolbench.serving` client, set
   `INFERENCE_PROVIDER=aws` and provide `AWS_BEARER_TOKEN_BEDROCK` or
   `AWS_INFERENCE_API_KEY`; that client authenticates with a bearer key, not IAM
   access keys.

## Rebuild the Horn tables and figures

The results folder holds every prompt, model output, and verdict behind the paper's Horn
table: 16 models, 4 arms, 100 theories, and 3 replicates, with full generations. It also
holds the calibration runs that chose each model's chain length. The folder's
`README.md` describes its layout and fields.

The run files below expect the folder at `smolbench-horn-data-v1` in the repository root.
If it is elsewhere, change `data` in them.

1. Check the folder against its manifest of checksums:

   ```
   python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml check-data
   ```

   The command prints `OK` when every file matches.

1. Build the tables and figures:

   ```
   python notebooks/deduction/analysis/make_figures.py \
       notebooks/deduction/analysis/configs/iclr.yaml figures
   ```

   This takes about four minutes. It writes the outputs twice, once per scoring mode:

   - `results/iclr/`: scored as in the submission.
   - `results/default/`: scored with the default proof extractor, which also reads
     proofs that have prose between their steps.

The main outputs in each directory are:

| File | Contents |
|---|---|
| `horn_table.tex` | The paper table: pass rates per arm and the deltas against low density |
| `horn_table_full.tex`, `horn_table.md` | The full table, grouped by family, with every arm |
| `horn_summary.json` | Every number in the tables |
| `horn_ladder_arms.pdf`, `horn_ladder_deltas.pdf` | Pass rates and deltas per model family |
| `horn_routes.pdf`, `horn_route_outcomes5*.pdf` | How proofs used the derivation trees |
| `reasoning_length_increase.pdf` | Output length relative to the high-density arm |

The outputs match the submitted ones byte for byte, except for the creation date
embedded in each PDF.

## Check the pipeline without a model

The demo runs the whole Horn pipeline on your machine in a few seconds. It renders a
small benchmark, answers every prompt with a correct proof from a local stub server, runs
the sweep driver under both scoring modes, and prints the results:

```
python scripts/deduction/horn/demo.py scripts/deduction/horn/configs/demo.yaml clean
```

Every cell passes. To see how the two scoring modes differ, write a line of prose between
proof steps:

```
python scripts/deduction/horn/demo.py scripts/deduction/horn/configs/demo.yaml interleaved
```

The answers then fail under `iclr` scoring and pass under `default` scoring.

## Run the Horn benchmark on a model

`smolbench/deduction/horn/iclr.json` records the protocol of the submission's runs: the
seeds, replicates, sampling settings, each model's chain length and serving settings,
and the published pass rates. The `repro` commands read it. Their runs are in
`smolbench/deduction/horn/configs/repro.yaml`; edit `model`, `rung`, `out` and `rows` there
for your model.

1. List the models and their chain lengths:

   ```
   python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml models
   ```

1. Get the model's prompts. The results folder holds the served prompts in
   `horn/prompts/m<m>/`, where `m` is the chain length. To regenerate them from their
   seeds instead, render them; the command checks every file against the prompts the
   model was served:

   ```
   python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml render
   ```

1. Print the commands that run the model with the submission's settings:

   ```
   python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml command
   ```

   For a self-hosted model, the output has two steps. The first serves the pinned
   checkpoint with vLLM; the second writes the sweep's run file and runs the sweep against
   it. For a Bedrock model, the output is the sweep step alone (see
   [Set up AWS](#set-up-aws)).

1. Run the printed commands. The sweep writes one JSONL row per cell. If it stops,
   rerun the same command to resume.

1. Compare your results with the published values:

   ```
   python -m smolbench.deduction.horn.repro smolbench/deduction/horn/configs/repro.yaml report
   ```

Sampling runs at temperature 0.7, so a rerun matches the published numbers up to
sampling noise, not row for row.

### Run a model outside the roster

Render a rung at any chain length, then point the sweep driver at any
OpenAI-compatible endpoint:

```
python -m smolbench.deduction.horn.cli smolbench/deduction/horn/configs/cli.yaml m12
python -m smolbench.deduction.horn.sweep scripts/deduction/horn/configs/sweep.yaml my-model
```

`scripts/deduction/horn/README.md` describes the sweep driver's main keys.

## Rebuild the induction table

The results folder holds every result file behind the paper's induction table: 16
models, 3 arms, and 30 seeds, one YAML file of 9 graded answers per replicate. Install
the dependencies with `uv sync --extra notebook` first. The run files below keep the folder
at `smolbench-induction-data` in the repository root.

1. Download the folder from the public bucket:

   ```
   python -m smolbench.induction.repro smolbench/induction/configs/iclr.yaml fetch
   ```

   This downloads 1,440 files (about 1.1 GB). If it stops, rerun the same command.

1. Check the folder against the published runs:

   ```
   python -m smolbench.induction.repro smolbench/induction/configs/iclr.yaml check-data
   ```

   The command prints `OK` when every replicate matches.

1. Build the table:

   ```
   python notebooks/induction/analysis/induction_results.py \
       notebooks/induction/analysis/configs/iclr.yaml table
   ```

   This takes about ten seconds. It checks the folder again, writes the outputs, and
   prints how many cells match the published table.

| File | Contents |
|---|---|
| `induction_table.tex` | The paper table (accuracy per arm and the deltas against low density) under each ± |
| `induction_table.md` | The same tables in markdown, with the seeds per model |
| `induction_summary.json` | Every number in the tables |

`induction_table.tex` and `induction_table.md` hold the table three times, with the ± as
one sample standard deviation across seeds, two standard deviations, and the half-width
of the 95% t confidence interval for the mean. The submission's table was improperly
captioned: its ± is one sample standard deviation, as in the first table, and the
outputs open with a note saying so. The three LaTeX tables match the ones the earlier
table notebook printed, byte for byte.

## Run the induction study on a model

`smolbench/induction/iclr.json` records the protocol of the submission's runs: the
seeds, arms, each model's pinned checkpoint, a digest of each seed's published runs, and
the published accuracies. The `repro` commands read it.

The driver, `notebooks/induction/run_study.py`, runs only on EC2. It launches a GPU spot
instance (`p5e.48xlarge` or `p5.48xlarge` by default), serves each model on it with vLLM,
and writes one result file per model, seed, and arm to S3. It runs the `zero` arm too,
which the table leaves out.

1. List the models and their checkpoints:

   ```
   python -m smolbench.induction.repro smolbench/induction/configs/iclr.yaml models
   ```

1. Create an S3 bucket for the results (see [Set up AWS](#set-up-aws)), then write
   `notebooks/induction/keys.env`. Keep it out of git. To run one model:

   ```
   AWS_ACCESS_KEY_ID=...
   AWS_SECRET_ACCESS_KEY=...
   AWS_REGION=us-west-2
   SMOLBENCH_RESULTS_S3=s3://<your-bucket>
   INDUCTION_MODELS=glm-4.7
   ```

   `INDUCTION_MODELS` takes a comma-separated list. Leave it out to run the whole roster
   in `smolbench/common/study_config.toml`, which also holds models outside the table.
   The module docstring of `run_study.py` lists the other settings.
   [Another pattern](notebooks/induction/README.md#another-pattern) explains how to change the
   periods, labels or separator.

1. Run the study, then terminate the instance:

   ```
   python notebooks/induction/run_study.py
   python notebooks/induction/run_study.py --teardown
   ```

   If the study stops, rerun the first command. It runs only the replicates that have no
   result yet. `scripts/fleet/run_fleet.py` runs the full roster as a supervised fleet
   instead (see `scripts/README.md`).

1. Write a run file for your results, here `myrun.yaml`. If `SMOLBENCH_RESULTS_S3` has a
   path, add it to `fetch` as `prefix`:

   ```yaml
   runs:
     fetch: {command: fetch, bucket: <your-bucket>, out: myrun}
     report: {command: report, data: myrun}
   ```

1. Download your results:

   ```
   python -m smolbench.induction.repro myrun.yaml fetch
   ```

   Reads from your bucket use your AWS credentials.

1. Compare your results with the published values:

   ```
   python -m smolbench.induction.repro myrun.yaml report
   ```

   To build the table from them, give `induction_results.py` a file of its own with the run
   `table: {data: myrun, out: results/myrun, skip_check: true}`.

vLLM does not guarantee identical outputs across runs, so a rerun matches the published
numbers up to sampling noise, not replicate for replicate.

## Ablations

The ablations vary one thing about the two studies and reuse their run code. They are not part
of the published tables. [`notebooks/ablations/README.md`](notebooks/ablations/README.md)
lists them and gives the results, caveats and run commands;
`notebooks/deduction/ablations/README.md` covers the added Horn arms.

## Run the tests

```
uv sync --extra dev
python -m pytest tests/
```

The tests use stub model servers and need no credentials. They need two files:
tiktoken's `cl100k_base` encoding and DeepSeek-V4's `encoding_dsv4.py` from the
Hugging Face hub. Each is downloaded at first use and read from its cache
afterwards (`TIKTOKEN_CACHE_DIR` and `HF_HOME` name the cache folders), so the
tests run offline once both are cached.

## Repository layout

| Path | Contents |
|---|---|
| `smolbench/` | The Python package; [its README](smolbench/README.md) says what each part holds and may import |
| `scripts/deduction/horn/` | Chain-length calibration and the demo |
| `notebooks/induction/` | The induction study driver and the induction table |
| `scripts/fleet/` | Launch, supervise, list and terminate the induction study's EC2 fleet |
| `scripts/setup/` | One-time AWS set-up |
| `scripts/results/` | Completeness audit of the results store |
| `scripts/arch/` | The model-architecture facts pipeline |
| `notebooks/deduction/analysis/` | Horn tables and figures |
| `notebooks/ablations/` | Ablations over both studies: Bedrock serving, attention entropy, output cap |
| `notebooks/deduction/ablations/` | Cells and tables of the added Horn arms |
| `tests/` | The test suite |
