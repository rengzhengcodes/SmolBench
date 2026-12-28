# smolbench

A top-down pipeline of packages. `tests/tooling/test_layers.py` enforces which may import which. `notebooks/`
and `scripts/` follow the rule of the last row. Only `storage/`, `hosting/` and `serving/bedrock.py` import
`boto3`, and only `io/` imports `matplotlib`.

| Package | Holds | May import |
|---|---|---|
| `common/` | `Quiz` and `Marks` types, answer parsing, the study roster (`study_config.toml`), the repository root and `s3://` URI parsing | `common` |
| `storage/` | `s3.py`: clients, listing, mirroring, append-only writes, presigned PUTs for objects an instance uploads, the look for the model-weights cache's bucket | `common` |
| `io/` | Result-file YAML (`result_files.py`), the results store with its S3 run log (`results_store.py`), S3 access for experiment code (`objects.py`), LaTeX tables (`tables.py`), figures (`figures.py`) | `common`, `storage` |
| `hosting/` | EC2 lifecycle, the instance GPU table (`instances.py`), shared EC2 helpers with the launch check of the weights cache, instance payloads, the fleet and its supervision | `common`, `storage` |
| `serving/` | The provider (`provider.py`: the only way to `hosting`, its instances and its fleet, from the layers below), OpenAI-compatible client, EC2 chat client (`ec2.py`), Bedrock adapter (`bedrock.py`), vLLM model roster (`vllm.py`), tokenizers, attention-capture polling (`capture.py`) | `common`, `hosting` |
| `experiments/`, `induction/`, `deduction/` | Run files, the replicate runner, attention capture jobs and analysis, the studies. `induction/`: the task generator, the run-file keys of its pattern (`pattern_options.py`), reproduction CLI and `iclr.json`. `deduction/horn/`: the Horn benchmark (theory generator, arms, checker, scoring modes, statistics), reproduction CLI and `iclr.json` | `common`, `serving`, `io` |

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
| Provision | `provision_spot_instance` launches, reattaches, or recovers one experiment box. A launch checks for the weights cache's bucket and instance profile, which `scripts/setup/` creates. |
| Serve/swap | `serve_model` swaps vLLM models on the shared box. |
| Status check | Agent and vLLM readiness polls cover the box and served model. |
| Teardown and idempotency | `shutdown_instance` is explicit; provision is idempotent through reattach and recovery. |

## Results store

`io/results_store.py` writes replicate YAMLs locally by default or to S3 when `SMOLBENCH_RESULTS_S3` is set. It reads this setting at call time because `run_study.py` loads `keys.env` after its imports. With the setting, a results directory outside `repo_root()` is refused.

Create your own bucket, by hand or with `scripts/setup/provision_results_bucket.py`; see the root [README's AWS setup](../README.md#set-up-aws).

- `SMOLBENCH_RESULTS_S3=s3://<bucket>[/<base-prefix>]` selects the S3 store.
- `SMOLBENCH_RESULTS_S3_REGION` is the first-choice S3 client region.
- `AWS_REGION` is the fallback, followed by the configured project-bucket region and boto3's resolution chain.

Sync writes each selected S3 log entry to `{tag}_{info}/rep_{seed}.yaml`.

```
<base-prefix>/<experiment>/<model>/seed=<seed>/<info>--<run_ts>.yaml
induction/gemma-4-12b/seed=0/extens--20260810T193000.000000Z.yaml
```

`run_ts` is shared by one seed collection and sorts chronologically, enabling earliest-wins reads.

### Syncing down for analysis

`Experiment.sync_down()` copies the earliest surviving S3 run of every model of the study into the local
layout. For the induction study, from the repository root:

```
PYTHONPATH=notebooks/induction python -c "import run_study; run_study.EXPERIMENT.sync_down()"
```

`run_study` loads `notebooks/induction/keys.env`, and `SMOLBENCH_RESULTS_S3` must be set there or in the
environment. The call reads S3 only and starts no instance. Sync is one-way and overwrites matching local paths.
