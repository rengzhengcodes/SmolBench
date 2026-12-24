# scripts/

`scripts/arch/` documents roster architecture in its [README](arch/README.md).

`scripts/` uses implicit namespace packages; fleet scripts load siblings by
path to avoid collisions with test-loader module names.

## scripts/fleet/ -- launching and babysitting the family-ladder EC2 fleet

| File | What it's for |
| --- | --- |
| `run_fleet.py` | Fleet entry point: run file, lane selection, dry-run plan, preflight, gate lanes, and the check that a lane thinks. |
| `lane_env.py` | Tiers and lanes, the job payload of each lane (command, environment, budget), and required `EC2_*` import order. |
| `run_shards.py` | Launches direct induction shard fleets: one job payload per seed stride. |
| `study_paths.py` | The induction driver path and fleet log folder that both entry points use. |
| `status.py` | Read-only listing of the fleet's live instances. |
| `teardown.py` | Lists the instances left by `run_fleet.py`; `--terminate` terminates them, after a prompt that `--yes` skips. |

Keep these files together: they import each other as siblings. `status.py` and `teardown.py` run
without a run file; `fleet/configs/` holds one for each.

These scripts choose what to run and pass it as job payloads to `smolbench/serving/provider.py`
(`submit_lanes`, `submit_shards`, `fleet_status`, `teardown_fleet`). The code behind the provider
does not know which study it runs. It is in `smolbench/hosting/fleet/`:

| Module | What it's for |
| --- | --- |
| `jobs.py` | The payload: `LaneJob` and `ShardJob`, each a command, an optional run file and an environment. |
| `lanes.py` | Lane fleets: family gate, output check, instance sweep, status lines, and resumable state. |
| `shards.py` | Shard fleets: adoption of live processes, and termination of a finished shard's box. |
| `supervisor.py` | Shared supervision of lanes and shards: launch, poll, restarts, halt, and shutdown. |
| `policy.py` | Shared reclaim/crash classification, relaunch caps, and backoff. |
| `status.py` | Live-instance listing. |
| `teardown.py` | Termination of listed instances that carry the fleet's tag prefix. |

## scripts/deduction/horn/ -- Horn sweep and calibration drivers

The Horn sweep and calibration drivers live in [`scripts/deduction/horn/`](deduction/horn/); see the [Horn benchmark documentation](../smolbench/deduction/horn/README.md).

## scripts/cloud/ -- Claude Code cloud sessions

`setup.sh` and `session_start.sh` prepare a Claude Code cloud environment for
development on this repository; see the [runbook](cloud/README.md).

## scripts/results/ -- results-store admin, grading, and audit tooling

| File | What it's for |
| --- | --- |
| `provision_results_bucket.py` | ADMIN-credentialed, one-time idempotent runbook that provisions the S3-backed results bucket. A [run file](../README.md#run-files) with `bucket` and `policy_name` provisions another private bucket of the same shape (`results/configs/provision_results_bucket.yaml`, used for `smolbench-rebuttals-414266451290`). |
| `sync_results.py` | Copies the earliest surviving S3 runs into the local results layout, outside a notebook. Run as `sync_results.py <config.yaml> <run-name>`; `results/configs/sync_results.yaml` is an example. |
| `audit_run_completeness.py` | Finds data faults that row/key counts miss. |
| `snapshot_analysis_data.py` | Publishes current data with its repair audit trail. |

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
