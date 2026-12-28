# scripts/

`scripts/arch/` documents roster architecture in its [README](arch/README.md).

`scripts/` uses implicit namespace packages; fleet and set-up scripts load siblings by
path to avoid collisions with test-loader module names.

## scripts/fleet/ -- launching and babysitting the family-ladder EC2 fleet

| File | What it's for |
| --- | --- |
| `run_fleet.py` | Fleet entry point: run file, lane selection, dry-run plan, preflight, gate lanes, and the check that a lane thinks. |
| `lane_env.py` | Tiers and lanes, the job payload of each lane (command, environment, budget), and required `EC2_*` import order. |
| `run_shards.py` | Launches direct induction shard fleets: one job payload per seed stride. |
| `study_paths.py` | The induction driver path, and the results and fleet log folders of an experiment, that both entry points use. |
| `teardown.py` | Lists the live instances of `run_fleet.py` and changes nothing; with `--terminate` it terminates them, after a prompt that `--yes` skips. Exits 1 if a region gave no answer, for a plain listing too, or if the prompt is declined. |

Keep these files together: they import each other as siblings. `teardown.py` takes no run file.

A run file of `run_fleet.py` or `run_shards.py` can change the periods, labels or separator of the
quizzes with its `pattern` key; see
[Another pattern](../notebooks/induction/README.md#another-pattern).

These scripts choose what to run and pass it as job payloads to `smolbench/serving/provider.py`
(`LaneFleet`, `submit_shards`, `fleet_status`, `teardown_fleet`). The code behind the provider
does not know which study it runs. It is in `smolbench/hosting/fleet/`:

| Module | What it's for |
| --- | --- |
| `jobs.py` | The payload: `LaneJob` and `ShardJob`, each a command and an environment. |
| `lanes.py` | Lane fleets: family gate, output check, instance sweep, status lines, and resumable state. |
| `shards.py` | Shard fleets: adoption of live processes, and termination of a finished shard's box. |
| `supervisor.py` | Shared supervision of lanes and shards: launch, poll, restarts, halt, and shutdown. |
| `policy.py` | Shared reclaim/crash classification, relaunch caps, and backoff. |
| `status.py` | Live-instance listing, and termination of listed instances that carry the fleet's tag prefix. |

## scripts/deduction/horn/ -- Horn calibration and demo

The Horn chain-length calibration and the demo live in [`scripts/deduction/horn/`](deduction/horn/); see the [Horn benchmark documentation](../smolbench/deduction/horn/README.md).

## scripts/setup/ -- one-time AWS set-up

Run these once, with administrator credentials; every step is idempotent. The root
[README's AWS setup](../README.md#set-up-aws) lists the permissions.

| File | What it's for |
| --- | --- |
| `provision_results_bucket.py` | Provisions the S3-backed results bucket, or another private bucket from a run file. |
| `provision_weights_cache.py` | Creates the model-weights cache bucket if absent, and creates or updates the role and instance profile that let instances use it. Takes the bucket, region and role from the `EC2_*` settings of a launch, not from a run file. Run it again after changing `EC2_S3_MODEL_CACHE` or `EC2_INSTANCE_ROLE_NAME`. |
| `aws_setup.py` | The calls that create buckets, policies and the role. Both scripts import it as a sibling. |

This folder holds the only code that creates a bucket, an IAM policy, a role or an instance
profile.
A launch checks that the cache bucket and the instance profile exist, and names
`provision_weights_cache.py` in its error if one does not.

## scripts/results/ -- results-store audit

| File | What it's for |
| --- | --- |
| `audit_run_completeness.py` | Finds data faults that row/key counts miss. |

## scripts/smoke/ -- live AWS smoke tests

These scripts spend real money and touch live AWS accounts. Never run without
explicit user opt-in: they provision EC2 or invoke Bedrock and are billed.

| File | What it's for |
| --- | --- |
| `bedrock_smoke.py` | Live smoke test of the Bedrock-mantle provider: `list_models` plus one seeded `evaluate` call. |
| `ec2_lifecycle_smoke.py` | Staged live smoke test of the smolbench EC2 provider's provision/serve/shutdown lifecycle. Run as `ec2_lifecycle_smoke.py scripts/smoke/configs/ec2_lifecycle_smoke.yaml <step>`. |

### Live smoke runbook

With fresh creds for profile `<your-profile>`:

```bash
export AWS_PROFILE='<your-profile>' AWS_REGION=us-east-1
export EC2_EXPERIMENT_TAG=smoke-test \
       EC2_STATE_FILE=/tmp/cleanup_smoke_state.json \
       EC2_INSTANCE_TYPES=g6.2xlarge,g5.2xlarge \
       EC2_REGIONS=us-east-1 EC2_ROOT_VOLUME_GB=100 EC2_IDLE_TIMEOUT_MIN=25
smoke_config=scripts/smoke/configs/ec2_lifecycle_smoke.yaml

# 1. EC2 lifecycle (~15 min, ~$0.30): each step must print "OK".
.venv/bin/python scripts/smoke/ec2_lifecycle_smoke.py $smoke_config provision   # fresh-launch branch, port threading, _wait_agent
.venv/bin/python scripts/smoke/bedrock_smoke.py                   # (while it boots) serving/bedrock.py: list_models, ctx default, seeded evaluate
.venv/bin/python scripts/smoke/ec2_lifecycle_smoke.py $smoke_config serve_eval  # vLLM port end-to-end; 4-question seeded evaluate
.venv/bin/python scripts/smoke/ec2_lifecycle_smoke.py $smoke_config reattach    # state-file branch (must return in seconds)
.venv/bin/python scripts/smoke/ec2_lifecycle_smoke.py $smoke_config recover     # deletes state file; tag-recovery branch must find the same instance
.venv/bin/python scripts/smoke/ec2_lifecycle_smoke.py $smoke_config shutdown

# 2. Confirm nothing is left running/billing:
aws ec2 describe-instances --region us-east-1 \
  --filters "Name=tag:smolbench:experiment,Values=smoke-test" \
  --query 'Reservations[].Instances[].[InstanceId,State.Name]' --output table
```

The 25-minute idle watchdog and max-lifetime backstop terminate a failed run.
For dry spot capacity, widen `EC2_INSTANCE_TYPES` and `EC2_REGIONS`.
