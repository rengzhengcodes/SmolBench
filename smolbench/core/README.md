# Evaluations

Evaluation infrastructure for OpenAI-compatible providers, AWS Bedrock, and EC2 vLLM.
Select the call-time provider with `INFERENCE_PROVIDER`; import `complete`/`evaluate` from `llm_compat/provider.py`.

## Layout

```
smolbench/core/
  __init__.py       re-exports quiz.py's datamodel
  quiz.py           QnA / ToF / Numeric / Quiz / Mark / Marks
  llm_compat/       client.py (shared HTTP and parsing engine), bedrock.py,
                    provider.py (call-time provider registry)
  ec2/              specs.py (model roster, vLLM flags, GPU table; no side effects),
                    lifecycle.py (provision, serve, shut down), payloads/ (byte-exact EC2 assets),
                    fleet/ (supervisor.py and policy.py supervise child runs; status.py lists
                    and teardown.py terminates the tagged fleet)
  _aws.py           shared AWS primitives
  plotting.py       figure saving and the Agg backend for the plotting scripts
  parsing.py  tokenization.py  replicates.py  results_store.py
  study_config.py   loads study_config.toml
  run_config.py     loads one named run of a YAML run file through a driver's pydantic schema
  study_config.toml committed results bucket/fleet/roster/study/analysis config
```

`llm_compat/provider.py` imports one backend at call time, so importing the package cannot freeze EC2 environment settings. `ec2/payloads/` and `study_config.toml` paths are package-data anchors; `.gitattributes` pins `ec2/payloads/` to LF bytes.

## EC2 lifecycle

| Step | EC2 |
|---|---|
| Provision | `provision_spot_instance` launches, reattaches, or recovers one experiment box. |
| Serve/swap | `serve_model` swaps vLLM models on the shared box. |
| Status check | Agent and vLLM readiness polls cover the box and served model. |
| Teardown and idempotency | `shutdown_instance` is explicit; provision is idempotent through reattach and recovery. |

## Results store

`results_store.py` writes replicate YAMLs locally by default or to S3 when `SMOLBENCH_RESULTS_S3` is set. It reads this setting at call time because notebooks load environment files after imports. S3 falls back to local outside `repo_root()` to keep `tmp_path` tests hermetic.

Create your own bucket; see the root [README's AWS setup](../../README.md#set-up-aws).

- `SMOLBENCH_RESULTS_S3=s3://<bucket>[/<base-prefix>]` selects the S3 store.
- `SMOLBENCH_RESULTS_S3_REGION` is the first-choice S3 client region.
- `AWS_REGION` is the fallback, followed by the configured project-bucket region and boto3's resolution chain.

Sync writes each selected S3 log entry to `{prefix}{tag}_{info}/rep_{seed}.yaml`.

```
<base-prefix>/<experiment>/<model>/seed=<seed>/<info>--<run_ts>.yaml
induction/gemma-4-12b/seed=0/extens--20260810T193000.000000Z.yaml
```

`run_ts` is shared by one seed collection and sorts chronologically, enabling earliest-wins reads.

### Syncing down for analysis

`ReplicateHarness.sync_down()` translates S3 records to the local analysis layout. Outside a notebook, supply model tags in a [run file](../../README.md#run-files):

```
python -m smolbench.core.results_store <config.yaml> <run-name>
```

```yaml
runs:
  induction: {results_dir: notebooks/induction/results, tags: {gpt-oss-120b: moe}}
```

`tags` maps each model to its tag; `prefix: one_hop_` supplies a harness prefix. Run this before analysis: analysis scripts read local trees. Sync is one-way and overwrites matching local paths.

## Provisioning the bucket

`scripts/results/provision_results_bucket.py` requires administrator-scoped credentials
and the pre-existing `smolbench-ec2-operators` IAM group; it attaches
`SmolbenchResultsBucketRW` to that group. A run file with `bucket` and `policy_name` provisions
another private bucket of the same shape; the ablations bucket
`smolbench-rebuttals-414266451290` (policy `SmolbenchRebuttalsBucketRW`) was created
this way (`scripts/results/configs/provision_results_bucket.yaml`). EC2 model-cache setup may
also create IAM roles, so grant the required IAM permissions or pre-create the role
named by `EC2_INSTANCE_ROLE_NAME`. See the root
[README's AWS setup](../../README.md#set-up-aws).
