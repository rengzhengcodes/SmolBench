# smolbench

A top-down pipeline of packages. `tests/tooling/test_layers.py` enforces which may import which. `notebooks/`
and `scripts/` follow the rule of the last row. Only `storage/`, `hosting/` and `serving/bedrock.py` import
`boto3`, and only `io/` imports `matplotlib`.

| Package | Holds | May import |
|---|---|---|
| `common/` | `Quiz` and `Marks` types, answer parsing, the study roster (`study_config.toml`), the repository root and `s3://` URI parsing | `common` |
| `storage/` | `s3.py`: clients, listing, mirroring, append-only writes, presigned PUTs for objects an instance uploads, bucket setup. `results.py`: the raw S3 run log. `weights.py`: the model-weights cache's bucket | `common` |
| `io/` | Result-file YAML (`result_files.py`), the results store, S3 access for experiment code (`objects.py`), LaTeX tables (`tables.py`), figures (`figures.py`) | `common`, `storage` |
| `hosting/` | EC2 lifecycle, the instance GPU table (`instances.py`), EC2 and IAM helpers, instance payloads, the fleet | `common`, `storage` |
| `serving/` | The provider (`provider.py`: the only way to `hosting`, its instances and its fleet, from the layers below), OpenAI-compatible client, EC2 chat client (`ec2.py`), Bedrock adapter (`bedrock.py`), vLLM model roster (`vllm.py`), tokenizers, attention-capture polling (`capture.py`) | `common`, `hosting` |
| `experiments/`, `induction/`, `deduction/` | Run files, the replicate runner, attention capture jobs and analysis, the studies | `common`, `serving`, `io` |

Select the call-time provider with `INFERENCE_PROVIDER`; import `complete`/`evaluate` from `serving/provider.py`,
which imports one backend at call time, so importing it cannot freeze EC2 environment settings.
Its other functions start, inspect and stop the EC2 instance, or submit, list and terminate fleet jobs. They
delegate to `hosting/lifecycle.py` and `hosting/fleet/`, and pass in the model's deploy spec, which `hosting`
may not import.
`hosting/payloads/` and `common/study_config.toml` are package data; `.gitattributes` pins the payloads to LF bytes.

## EC2 lifecycle

Call these functions on `smolbench.serving.provider`.

| Step | EC2 |
|---|---|
| Provision | `provision_spot_instance` launches, reattaches, or recovers one experiment box. |
| Serve/swap | `serve_model` swaps vLLM models on the shared box. |
| Status check | Agent and vLLM readiness polls cover the box and served model. |
| Teardown and idempotency | `shutdown_instance` is explicit; provision is idempotent through reattach and recovery. |

## Results store

`io/results_store.py` writes replicate YAMLs locally by default or to S3 when `SMOLBENCH_RESULTS_S3` is set. It reads this setting at call time because notebooks load environment files after imports. S3 falls back to local outside `repo_root()` to keep `tmp_path` tests hermetic.

Create your own bucket; see the root [README's AWS setup](../README.md#set-up-aws).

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

`ReplicateHarness.sync_down()` translates S3 records to the local analysis layout. Outside a notebook, supply model tags in a [run file](../README.md#run-files)
such as `scripts/results/configs/sync_results.yaml`:

```
.venv/bin/python scripts/results/sync_results.py <config.yaml> <run-name>
```

```yaml
runs:
  induction: {results_dir: notebooks/induction/results, tags: {gemma-4-12b: gemma4_12b}}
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
[README's AWS setup](../README.md#set-up-aws).
