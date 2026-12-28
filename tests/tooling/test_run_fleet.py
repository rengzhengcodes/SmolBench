"""Offline contracts for fleet scripts."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import json
import logging
import os
import runpy
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from conftest import import_run_study

from smolbench.hosting import instances
from smolbench.hosting import lifecycle as ec2
from smolbench.hosting.aws import LAUNCH_ID_ENV
from smolbench.hosting.fleet import (
    jobs,
    lanes as laneruns,
    policy,
    shards as shardruns,
    status,
)
from smolbench.hosting.fleet import supervisor as sup
from smolbench.induction.pattern_options import PUBLISHED, PatternOptions
from smolbench.serving import provider, vllm as specs
from smolbench.storage import s3
from smolbench.common.paths import repo_root
from smolbench.common.study_config import load_study_config
from tests._paths import NOTEBOOKS, REPO_ROOT, SCRIPTS, load_by_path
from tests.fakes import FakeAws, _argv, client_error, compliant_marks, raiser

fleet, shards = (
    load_by_path(
        SCRIPTS / "fleet" / f"{stem}.py",
        f"_scaling_{stem}",
        snapshot_env=True,
        on_path=True,
    )
    for stem in ("run_fleet", "run_shards")
)
teardown_cli = load_by_path(
    SCRIPTS / "fleet" / "teardown.py", "_fleet_teardown_cli"
)
# Reached through its consumer to preserve module identity.
laneenv = fleet.lane_env

_CREDS = {
    "AWS_PROFILE": "rengz",
    "AWS_ACCESS_KEY_ID": "AKIA-test",
    "AWS_SECRET_ACCESS_KEY": "secret",
    "AWS_SESSION_TOKEN": "token",
    "SMOLBENCH_RESULTS_S3": "s3://bucket",
    "SMOLBENCH_RESULTS_S3_REGION": "us-west-2",
}
_SHARDS = {
    "model": "gemma-4-12b",
    "count": 3,
    "types": "g6e.12xlarge",
    "regions": "us-east-2",
}
#: Another pattern, as the ``pattern`` of a run file.
_OTHER = {"experiment": "induction-other", "sep": ";"}
_OTHER_JSON = '{"experiment":"induction-other","sep":";"}'
_UP = "INFO:root:serve_model: '{}' is up at http://1.2.3.4:8000/v1"
_DONE = "INDUCTION STUDY RUN COMPLETE\n"
_CRASH = "Traceback (most recent call last):\n  KeyError: 'boom'\n"
# tier -> instance types, GPU pin, budget hours, then that tier's lane keys
_TIERS = {
    "A": "g6e.4xlarge,g6e.8xlarge L40S:1 9 nemotron-3-nano-4b"
    " gemma-4-e2b ministral-3-3b",
    "B": "g6e.12xlarge,g6e.24xlarge L40S:4 9 qwen3.5-27b"
    " nemotron-3-nano-30b-a3b gemma-4-12b gemma-4-31b"
    " glm-4.7-flash ministral-3-8b ministral-3-14b exaone-4.0-32b"
    " exaone-4.5-33b",
    "C": "p5.48xlarge,p5e.48xlarge :8 10 qwen3.5-122b-a10b"
    " qwen3.5-397b-a17b nemotron-3-super-120b-a12b"
    " glm-4.5-air k-exaone-236b-a23b",
    "D": "p6-b200.48xlarge B200:8 14 glm-4.7 deepseek-v3.1"
    " deepseek-v4-pro deepseek-v4-flash",
}


def _proc(rc: int | None) -> SimpleNamespace:
    return SimpleNamespace(
        pid=1, returncode=rc, poll=lambda: rc, terminate=lambda: None
    )


def _lane_fleet(log_dir: Path, *keys: str) -> Any:
    return laneruns.LaneFleet(
        "run_fleet",
        [laneenv.lane_job(laneenv.LANES[key]) for key in keys],
        log_dir,
        first_tiers=fleet.FIRST_TIERS,
        gated_tiers=fleet.GATED_TIERS,
        gate_keys=fleet.GATE_MODELS,
        check=fleet.check_cot,
    )


def _child(log_dir: Path, *command: str) -> Any:
    job = jobs.Job(key="any", command=command, env={})
    return sup.ChildRun(job=job, log_dir=log_dir)


def _lane_run(log_dir: Path, key: str, **state: Any) -> Any:
    return laneruns.LaneRun(
        job=laneenv.lane_job(laneenv.LANES[key]), log_dir=log_dir, **state
    )


def _plan(**keys: Any) -> Any:
    return shards.ShardPlan(**_SHARDS | keys)


def _shard_fleet(log_dir: Path, **state: Any) -> tuple[Any, Any]:
    job = shards.shard_job(_plan(model="m", count=1), 0)
    shard = shardruns.ShardRun(job=job, log_dir=log_dir, **state)
    return shard, shardruns.ShardFleet(
        "run_shards", {shard.key: shard}, poll_seconds=30, stagger_seconds=5
    )


@pytest.fixture(autouse=True)
def _own_state_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the lanes away from the state files of real boxes in the repo."""
    monkeypatch.setattr(jobs, "REPO_ROOT", tmp_path)


@pytest.fixture(name="clock")
def _clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A clock that only sleeping advances.

    An endless loop fails instead of hanging. `now` is the wall clock; the
    monotonic clock starts at `origin` on it, and `jump` steps only the wall
    clock.
    """
    clock = SimpleNamespace(
        now=1_000_000.0,
        origin=999_000.0,
        slept=[],
        strftime=time.strftime,
        time=lambda: clock.now,
        monotonic=lambda: clock.now - clock.origin,
    )

    def jump(seconds: float) -> None:
        clock.now += seconds
        clock.origin += seconds

    def sleep(seconds: float) -> None:
        clock.slept.append(seconds)
        clock.now += seconds
        assert len(clock.slept) < 2000, "the supervisor did not terminate"

    clock.sleep, clock.jump = sleep, jump
    monkeypatch.setattr(sup, "time", clock)
    monkeypatch.setattr(laneruns, "time", clock)
    return clock


def _save_box(state_file: Path, env: Mapping[str, str]) -> None:
    """Save a box as a child with `env` does, on a clock that stands still."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("EC2_STATE_FILE", str(state_file))
        patch.setenv(LAUNCH_ID_ENV, env[LAUNCH_ID_ENV])
        ec2._save_state(_BOX)
    os.utime(state_file, ns=(0, 0))


def _fake_launches(
    monkeypatch: pytest.MonkeyPatch,
    rc: int | None,
    log_text: str = "",
    scripts: dict[str, list[tuple[int, str]]] | None = None,
    state_file: Path | None = None,
) -> list[str]:
    """Replace each child process by one that logs `log_text` and exits `rc`.

    List the models. `scripts` gives a model its own (rc, log text) per launch;
    the last one repeats. Each child saves its box in `state_file`, if given.
    """
    launches: list[str] = []

    def popen(
        unused_cmd: Any,
        *,
        stdout: Any,
        stderr: int,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> SimpleNamespace:
        assert stderr == subprocess.STDOUT, "errors belong in the log"
        model = env["INDUCTION_MODELS"]
        script = (scripts or {}).get(model, [(rc, log_text)])
        code, text = script[min(launches.count(model), len(script) - 1)]
        launches.append(model)
        stdout.write(text.encode())
        if state_file is not None:
            _save_box(state_file, env)
        return _proc(code)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return launches


def _fake_fleet(
    monkeypatch: pytest.MonkeyPatch, **launches: Any
) -> tuple[list, list]:
    """Fake the launches, instance sweep, results store and shutdown command."""
    shutdowns: list[Any] = []
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, env, **_k: shutdowns.append((cmd, env))
    )
    monkeypatch.setattr(status, "fleet_rows", lambda **_kwargs: ([], []))
    monkeypatch.setattr(
        fleet,
        "build_results_store",
        lambda _pattern: SimpleNamespace(exists=lambda _addr: False),
    )
    return _fake_launches(monkeypatch, **launches), shutdowns


def _write_state(log_dir: Path, key: str, **changes: Any) -> dict[str, Any]:
    """Store one lane as the first supervisor version did; return its entry."""
    entry = {
        "phase_index": 0,
        "gate_scan_offset": 4096,
        "crash_relaunches": 0,
        "reclaim_relaunches": 0,
        "cot_checked": True,
        "gate_passed": True,
        "halted": False,
        "halt_reason": "",
        "done": False,
        "lane_started_at_epoch": 1_000_000.0 - 7200,
        "pending_relaunch_at_epoch": None,
        **changes,
    }
    state = json.dumps({"lanes": {key: entry}})
    (log_dir / "fleet_state.json").write_text(state)
    return entry


def _stored(log_dir: Path) -> dict[str, dict]:
    """The lanes of the state file."""
    return json.loads((log_dir / "fleet_state.json").read_text())["lanes"]


def test_lane_env_and_commands() -> None:
    env = laneenv.lane_env(
        laneenv.LANES["gemma-4-e2b"],
        base_env={**_CREDS, "IRRELEVANT": "dropped"},
    )
    # Exact equality: image resolution stays in hosting/lifecycle.py, so stale
    # fleet copies cannot shadow it.
    assert env == {
        **_CREDS,
        "INFERENCE_PROVIDER": "ec2",
        "EC2_EXPERIMENT_TAG": "scaling-gemma-4-e2b",
        "INDUCTION_STATE_FILE": ".ec2_state_scaling_gemma-4-e2b.json",
        "INDUCTION_MODELS": "gemma-4-e2b",
        "INDUCTION_PATTERN": "",
        "EC2_REGIONS": "us-east-1,us-east-2,us-west-2",
        "EC2_INSTANCE_TYPES": "g6e.4xlarge,g6e.8xlarge",
        "EC2_REQUIRE_GPU": "L40S:1",
        "EC2_MAX_PARALLEL_REQUESTS": "1",
        "EC2_MAX_LIFETIME_MIN": "2160",
        "EC2_REQUEST_TIMEOUT_SECONDS": "3600",
    }
    before = dict(os.environ)
    result = laneenv.lane_env(laneenv.LANES["deepseek-v4-pro"])
    assert dict(os.environ) == before
    assert result is not os.environ
    result["EC2_EXPERIMENT_TAG"] = "tampered"
    assert os.environ.get("EC2_EXPERIMENT_TAG") != "tampered"
    envs = [
        laneenv.lane_env(lane, base_env={}) for lane in laneenv.LANES.values()
    ]
    assert {e["EC2_REGIONS"] for e in envs} == {"us-east-1,us-east-2,us-west-2"}
    tags = {e["EC2_EXPERIMENT_TAG"] for e in envs}
    states = {e["INDUCTION_STATE_FILE"] for e in envs}
    assert {key: lane.tag for key, lane in laneenv.LANES.items()} == dict(
        laneenv.run_study.MODELS
    )
    assert len(tags) == len(states) == 21
    # The key is all that tells an operator which lane a listed box serves.
    assert tags == {f"scaling-{key}" for key in laneenv.LANES}
    assert all(
        s.startswith(".ec2_state_scaling_") and s.endswith(".json")
        for s in states
    )
    job = laneenv.lane_job(laneenv.LANES["gemma-4-e2b"])
    assert job.env == laneenv.lane_env(laneenv.LANES["gemma-4-e2b"])
    assert (job.key, job.label) == ("gemma-4-e2b", "induction")
    assert (job.tier, job.budget_hours) == ("A", 9)
    assert job.command == (
        str(REPO_ROOT / ".venv" / "bin" / "python"),
        str(NOTEBOOKS / "induction" / "run_study.py"),
    )
    assert job.shutdown_command[1] == "-c"
    assert "shutdown_instance" in job.shutdown_command[2]
    assert laneruns.SERVE_HEALTHY_RE.search(_UP.format("gemma-4-e2b"))
    assert not laneruns.SERVE_HEALTHY_RE.search(
        "INFO:root:serve_model: requesting 'gemma-4-e2b' ..."
    )


def test_a_job_launches_its_command_in_its_own_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ran = []
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **kwargs: ran.append((cmd, kwargs["env"])) or _proc(0),
    )
    job = jobs.Job(
        key="any",
        command=("python", "study.py"),
        env={"SECRET": "s3cr3t"},
    )
    run = sup.ChildRun(job=job, log_dir=tmp_path)
    ids = set()
    for _ in range(2):
        run.launch()
        ids.add(run.launch_id)
        env = {"SECRET": "s3cr3t", LAUNCH_ID_ENV: run.launch_id}
        assert ran.pop() == (("python", "study.py"), env)
    assert len(ids) == 2, "each launch has an id of its own"
    assert "s3cr3t" not in repr(job), "the environment holds credentials"


def test_a_lane_whose_tier_would_never_launch_is_refused(
    tmp_path: Path,
) -> None:
    job = laneenv.lane_job(laneenv.LANES["glm-4.7"])
    for first, gated in ((("A",), ("B",)), (("D",), ("D",))):
        with pytest.raises(ValueError, match="'glm-4.7' has tier 'D'"):
            laneruns.LaneFleet(
                "any",
                [job],
                tmp_path,
                first_tiers=first,
                gated_tiers=gated,
                gate_keys=(),
            )


@pytest.mark.parametrize("name", _TIERS)
def test_tier_table(name: str) -> None:
    types, pin, budget, *members = _TIERS[name].split()
    tier = next(tier for tier in laneenv.TIERS if tier.name == name)
    assert (tier.instance_types, laneenv.GPU_PINS[name]) == (types, pin)
    assert tier.budget_hours == int(budget)
    assert sorted(tier.members) == sorted(members)
    for key in members:
        assert laneenv.LANES[key].tier is tier
        env = laneenv.lane_env(laneenv.LANES[key], base_env={})
        assert env["EC2_REQUIRE_GPU"] == pin
        # A capacity reclaim moves the lane along the hunt list, which must
        # not change its tp.
        tps = {
            specs.derive_tp(key, itype, specs.EC2_DEPLOY_SPECS[key])
            for itype in types.split(",")
        }
        assert len(tps) == 1, (key, tps)


@pytest.mark.parametrize(
    "itype,gpu,message",
    [
        (
            "p5e.48xlarge",
            None,
            r"'C' hunts instance type\(s\) \['p5e.48xlarge'\]",
        ),
        ("g6e.8xlarge", ("L40S 48GB", 4), r"'A'.* spans GPU counts \[1, 4\]"),
    ],
)
def test_a_tier_that_disagrees_with_ec2s_hardware_table_fails_at_import(
    monkeypatch: pytest.MonkeyPatch,
    itype: str,
    gpu: tuple[str, int] | None,
    message: str,
) -> None:
    gpu_info = instances.gpu_info  # the provider looks it up there
    monkeypatch.setattr(
        instances, "gpu_info", lambda t: gpu if t == itype else gpu_info(t)
    )
    for module in ("induction_run_study", "_scaling_lane_env_bad"):
        # Restored after the reload.
        monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(SystemExit, match=message):
        load_by_path(
            SCRIPTS / "fleet" / "lane_env.py",
            "_scaling_lane_env_bad",
            snapshot_env=True,
        )


def test_lane_overrides_and_image_precedence() -> None:
    images = laneenv.LANE_IMAGE_OVERRIDES
    timeouts = laneenv.LANE_REQUEST_TIMEOUT_OVERRIDES
    v4_image = (
        "vllm/vllm-openai@sha256:"
        "0e1ee52750c67718a596ba63176034aa18b439c4a69896ac5a0a8393919aa4df"
    )
    v4 = ("deepseek-v4-flash", "deepseek-v4-pro")
    assert images == dict.fromkeys(v4, v4_image)
    assert timeouts == {"deepseek-v4-pro": "14400"}
    assert laneenv.FLEET_IMAGE is ec2.EC2_VLLM_IMAGE
    for key, lane in laneenv.LANES.items():
        env = laneenv.lane_env(lane, base_env={})
        assert env["EC2_REQUEST_TIMEOUT_SECONDS"] == timeouts.get(key, "3600")
        assert env["EC2_MAX_PARALLEL_REQUESTS"] == "1"
        # Lane pin over operator export over ec2's own default, which is left
        # unset here.
        assert env.get("EC2_VLLM_IMAGE") == images.get(key)
        env = laneenv.lane_env(lane, base_env={"EC2_VLLM_IMAGE": "op/img"})
        assert env["EC2_VLLM_IMAGE"] == images.get(key, "op/img")


def test_the_reclaim_patterns_match_what_ec2_and_the_driver_log() -> None:
    produced = "No spot capacity for any (instance type, region) combination:"
    assert produced in Path(ec2.__file__).read_text(encoding="utf-8")
    for tail in (
        f"ERROR:root:{produced}\n  g6e.12xlarge in us-east-2 -- no capacity",
        "botocore ... InsufficientInstanceCapacity for p5e.48xlarge\n",
    ):
        assert policy.classify_exit(tail, None) == "reclaim"
        # A box that runs is billed, whatever its launch hunt logged before.
        assert policy.classify_exit(tail, True) == "crash"
    for tail in (_CRASH, ""):
        assert policy.classify_exit(tail, None) == "crash"
    gone = policy.classify_exit("nothing interesting here\n", False)
    assert gone == "reclaim"


_BOX = {"region": "us-east-2", "instance_id": "i-1"}
# For _launch_fresh: types, regions, volume, idle, lifetime, caller address.
_HUNT = (("g6.xlarge",), ("us-east-2",), 300, 30, 1440, "203.0.113.7")
# Each case names words of its own message. In brackets the code is the refusal
# itself: the list of a hunt that went on to other zones has it without them.
_LOSSES = {
    "spot-reclaimed-ip": (
        "right after launch",
        ec2._wait_public_ip,
        "us-east-2",
        "i-1",
    ),
    "spot-reclaimed-agent": ("waiting for its agent", ec2._wait_agent, _BOX),
    "vcpu-limit": ("(VcpuLimitExceeded)", ec2._launch_fresh, *_HUNT),
}


@pytest.mark.parametrize("loss", _LOSSES.values(), ids=_LOSSES)
def test_the_drivers_own_words_for_a_lost_or_refused_box_read_as_a_reclaim(
    monkeypatch: pytest.MonkeyPatch,
    clock: SimpleNamespace,
    fake_s3: FakeAws,
    loss: tuple[Any, ...],
) -> None:
    words, dies, *args = loss
    gone = {"Instances": [{"State": {"Name": "terminated"}}]}
    fake_s3.replies.update(
        describe_instances={"Reservations": [gone]},
        describe_instance_type_offerings={"InstanceTypeOfferings": [{}]},
        run_instances=client_error("VcpuLimitExceeded"),
    )
    pool = ec2._RegionResources([("subnet-1", "az")], "ami", "sda", "sg")
    monkeypatch.setattr(ec2, "_region_resources", lambda *_a: pool)
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "")
    monkeypatch.delenv("EC2_CAPACITY_RESERVATION", raising=False)
    monkeypatch.setattr(ec2, "_probe_status", raiser(RuntimeError("down")))
    monkeypatch.setattr(ec2._aws, "time", clock)
    with pytest.raises((RuntimeError, ClientError)) as raised:
        dies(*args)
    assert words in str(raised.value)
    assert policy.classify_exit(str(raised.value), None) == "reclaim"


def test_a_quota_refusal_that_a_launch_got_past_is_no_reclaim(
    monkeypatch: pytest.MonkeyPatch,
    clock: SimpleNamespace,
    fake_s3: FakeAws,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The box of the second region bills before the driver saves it."""
    refusals = [client_error("MaxSpotInstanceCountExceeded")]

    def run_instances(**_kwargs: Any) -> Any:
        if refusals:
            raise refusals.pop()
        return {"Instances": [{"InstanceId": "i-1"}]}

    pending = {"Instances": [{"State": {"Name": "pending"}}]}
    fake_s3.replies.update(
        describe_instances={"Reservations": [pending]},
        describe_instance_type_offerings={"InstanceTypeOfferings": [{}]},
        run_instances=run_instances,
    )
    pool = ec2._RegionResources([("subnet-1", "az")], "ami", "sda", "sg")
    monkeypatch.setattr(ec2, "_region_resources", lambda *_a: pool)
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "")
    monkeypatch.delenv("EC2_CAPACITY_RESERVATION", raising=False)
    monkeypatch.setattr(ec2._aws, "time", clock)
    types, _, *rest = _HUNT
    with caplog.at_level(logging.INFO), pytest.raises(TimeoutError) as raised:
        ec2._launch_fresh(types, ("us-east-1", "us-east-2"), *rest)
    log = f"{caplog.text}{raised.value}"
    assert "spot quota exhausted" in log and "no public IP" in log
    assert policy.classify_exit(log, None) == "crash"


@pytest.mark.parametrize(
    "words, dies, args",
    [
        ("agent unreachable", ec2._wait_model_ready, (_BOX, "m")),
        (
            "endpoint unreachable",
            ec2.raise_endpoint_unreachable,
            (OSError("refused"),),
        ),
    ],
    ids=["agent", "endpoint"],
)
def test_an_unreachable_box_is_a_crash_while_aws_lists_it(
    monkeypatch: pytest.MonkeyPatch,
    clock: SimpleNamespace,
    words: str,
    dies: Any,
    args: tuple[Any, ...],
) -> None:
    # AWS is not asked here, so the box may still run: as a reclaim it could
    # stay billed through twelve relaunches.
    monkeypatch.setattr(ec2, "_probe_status", raiser(RuntimeError("down")))
    monkeypatch.setattr(ec2, "_load_state", lambda: _BOX)
    monkeypatch.setattr(ec2._aws, "time", clock)
    with pytest.raises(RuntimeError, match=words) as raised:
        dies(*args)
    assert policy.classify_exit(str(raised.value), True) == "crash"
    assert policy.classify_exit(str(raised.value), False) == "reclaim"


_LISTED = {
    "Reservations": [
        {
            "Instances": [
                {
                    "InstanceId": "i-1",
                    "Tags": [
                        {
                            "Key": "smolbench:experiment",
                            "Value": "scaling-glm-4.7",
                        }
                    ],
                }
            ]
        }
    ]
}


def _dying_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rc: int | None = 1
) -> tuple[Any, Any]:
    """A launched lane with a box, whose child logs a crash and exits `rc`."""
    state_file = tmp_path / ".ec2_state_scaling_glm-4.7.json"
    _fake_launches(monkeypatch, rc=rc, log_text=_CRASH, state_file=state_file)
    monkeypatch.setattr(
        fleet, "build_results_store", raiser(RuntimeError("no store"))
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    (run,) = lanes.runs.values()
    lanes.launch([run.key])
    return lanes, run


@pytest.mark.usefixtures("clock")
def test_a_box_lost_between_two_sweeps_is_a_reclaim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws
) -> None:
    fake_s3.replies["describe_instances"] = _LISTED
    lanes, run = _dying_lane(monkeypatch, tmp_path)
    lanes.tick()
    assert (run.crash_relaunches, run.reclaim_relaunches) == (1, 0)
    fake_s3.replies["describe_instances"] = {"Reservations": []}
    lanes.tick()
    assert lanes.ticks % laneruns.DESCRIBE_EVERY_N_TICKS, "it did not sweep"
    assert (run.crash_relaunches, run.reclaim_relaunches) == (1, 1)


@pytest.mark.usefixtures("clock")
def test_a_box_lost_before_the_first_sweep_is_a_reclaim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws
) -> None:
    fake_s3.replies["describe_instances"] = {"Reservations": []}
    lanes, run = _dying_lane(monkeypatch, tmp_path)
    lanes.tick()
    assert (run.crash_relaunches, run.reclaim_relaunches) == (0, 1)


@pytest.mark.usefixtures("clock")
def test_a_crash_while_aws_does_not_answer_is_not_a_reclaim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws
) -> None:
    fake_s3.replies["describe_instances"] = _LISTED
    lanes, run = _dying_lane(monkeypatch, tmp_path)
    lanes.tick()
    fake_s3.replies["describe_instances"] = client_error("RequestExpired")
    lanes.ticks = laneruns.DESCRIBE_EVERY_N_TICKS - 1  # the next tick sweeps
    while not run.halted:
        lanes.tick()
    # The box may still be billed, so it does not get the reclaim relaunches.
    assert run.reclaim_relaunches == 0
    assert run.crash_relaunches == policy.MAX_CRASH_RELAUNCHES + 1


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("kind", ["lane", "shard"])
def test_a_child_that_never_had_a_box_did_not_lose_the_one_of_an_earlier_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws, kind: str
) -> None:
    """A teardown leaves the state file, and a broken child never clears it."""
    monkeypatch.setattr(shards, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        fleet, "build_results_store", raiser(RuntimeError("no store"))
    )
    fake_s3.replies["describe_instances"] = {"Reservations": []}
    launches = _fake_launches(monkeypatch, rc=1, log_text=_CRASH)
    if kind == "lane":
        supervisor = _lane_fleet(tmp_path, "glm-4.7")
    else:
        _, supervisor = _shard_fleet(tmp_path)
    (run,) = supervisor.runs.values()
    run.job.state_file.write_text(json.dumps(_BOX), encoding="utf-8")
    supervisor.launch([run.key])
    supervisor.supervise()
    assert (run.crash_relaunches, run.reclaim_relaunches) == (3, 0)
    assert len(launches) == 1 + policy.MAX_CRASH_RELAUNCHES


@pytest.mark.parametrize("own", [True, False], ids=["own-box", "leftover"])
def test_an_adopted_shard_lost_only_a_box_that_its_own_launch_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws, own: bool
) -> None:
    monkeypatch.setattr(shards, "REPO_ROOT", tmp_path)
    fake_s3.replies["describe_instances"] = {"Reservations": []}
    shard, supervisor = _shard_fleet(tmp_path)
    env = {**os.environ, **shard.job.env, LAUNCH_ID_ENV: "adopted"}
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "bufsize": 0}
    with subprocess.Popen(["cat"], env=env, **pipes) as proc:
        # /proc shows no environment until the program has started.
        proc.stdin.write(b"up")
        assert proc.stdout.read(2) == b"up"
        with monkeypatch.context() as patch:
            pgrep = SimpleNamespace(stdout=f"{proc.pid}\n")
            patch.setattr(subprocess, "run", lambda *_a, **_k: pgrep)
            assert shard.adopt()
        assert shard.adopted_pid == proc.pid
    _fake_launches(monkeypatch, rc=None)
    _save_box(
        shard.job.state_file, {LAUNCH_ID_ENV: "adopted" if own else "earlier"}
    )
    supervisor.step()
    want = (0, 1) if own else (1, 0)
    assert (shard.crash_relaunches, shard.reclaim_relaunches) == want


def test_a_shard_that_ends_during_its_adoption_keeps_its_launch_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without the id, the loss of its box would count as a crash."""
    shard, _ = _shard_fleet(tmp_path)
    env = {**shard.job.process_env, LAUNCH_ID_ENV: "adopted"}
    # /proc shows the process once, and then it is gone.
    monkeypatch.setattr(shardruns, "_environ", Mock(side_effect=[env, {}]))
    monkeypatch.setattr(
        subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout="7\n")
    )
    assert shard.adopt()
    assert (shard.adopted_pid, shard.launch_id) == (7, "adopted")


@pytest.mark.parametrize("state", ["", "{}", "null", "[]", "1", '["region"]'])
def test_an_unreadable_state_file_counts_as_a_box_that_may_run(
    tmp_path: Path, fake_s3: FakeAws, state: str
) -> None:
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    path = tmp_path / ".ec2_state_scaling_glm-4.7.json"
    path.write_text(state, encoding="utf-8")
    assert lanes.present("glm-4.7") is True
    assert not fake_s3.calls


_DROUGHT = "RuntimeError: No spot capacity for any (instance type, region)\n"


@pytest.mark.parametrize(
    "log_text",
    ["endpoint unreachable\n", _DROUGHT],
    ids=["no-marker", "marker"],
)
@pytest.mark.parametrize(
    "answer, verdict",
    [
        ({"Reservations": [{"Instances": [{"InstanceId": "i-1"}]}]}, "crash"),
        ({"Reservations": []}, "reclaim"),
        (client_error("RequestExpired"), "crash"),  # unknown: it may be billed
        # Credentials from a program that is missing: also no answer.
        (FileNotFoundError("credential_process"), "crash"),
        # No state file: only here do the words of the log decide.
        (None, None),
    ],
    ids=["live", "gone", "no-answer", "no-credentials", "no-state-file"],
)
@pytest.mark.parametrize("kind", ["lane", "shard"])
def test_a_dead_runs_box_is_looked_up_before_the_verdict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_s3: FakeAws,
    kind: str,
    answer: Any,
    verdict: str | None,
    log_text: str,
) -> None:
    monkeypatch.setattr(shards, "REPO_ROOT", tmp_path)
    fake_s3.replies["describe_instances"] = answer
    if kind == "lane":
        supervisor = _lane_fleet(tmp_path, "glm-4.7")
    else:
        _, supervisor = _shard_fleet(tmp_path)
    (run,) = supervisor.runs.values()
    _fake_launches(
        monkeypatch,
        rc=1,
        log_text=log_text,
        state_file=None if answer is None else run.job.state_file,
    )
    supervisor.launch([run.key])
    supervisor.step()
    verdict = verdict or ("reclaim" if log_text is _DROUGHT else "crash")
    want = (1, 0) if verdict == "reclaim" else (0, 1)
    assert (run.reclaim_relaunches, run.crash_relaunches) == want
    asked = [{"Name": "instance-id", "Values": ["i-1"]}]
    asked += [{"Name": "instance-state-name", "Values": ["pending", "running"]}]
    assert fake_s3.sent("describe_instances") == (
        [] if answer is None else [{"Filters": asked}]
    )


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize(
    "answer, saves, relaunches",
    [
        (_LISTED, True, policy.MAX_CRASH_RELAUNCHES),
        (client_error("RequestExpired"), True, policy.MAX_CRASH_RELAUNCHES),
        ({"Reservations": []}, True, policy.MAX_RECLAIM_RELAUNCHES),
        # Only the box of an earlier launch is on record: this one got none,
        # but the earlier one may still be billed.
        (_LISTED, False, policy.MAX_CRASH_RELAUNCHES),
        (client_error("RequestExpired"), False, policy.MAX_CRASH_RELAUNCHES),
        ({"Reservations": []}, False, policy.MAX_RECLAIM_RELAUNCHES),
    ],
    ids=[
        "live",
        "no-answer",
        "gone",
        "live-leftover",
        "no-answer-leftover",
        "gone-leftover",
    ],
)
def test_no_word_in_the_log_gives_a_box_that_may_run_the_long_relaunches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_s3: FakeAws,
    answer: Any,
    saves: bool,
    relaunches: int,
) -> None:
    monkeypatch.setattr(shards, "REPO_ROOT", tmp_path)
    fake_s3.replies["describe_instances"] = answer
    shard, supervisor = _shard_fleet(tmp_path)
    box = shard.job.state_file
    _save_box(box, {LAUNCH_ID_ENV: "earlier"})
    launches = _fake_launches(
        monkeypatch, 1, log_text=_DROUGHT, state_file=box if saves else None
    )
    supervisor.launch([shard.key])
    supervisor.supervise()
    assert len(launches) == 1 + relaunches


def test_a_slow_lookup_delays_no_shutdown_and_shortens_no_backoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_s3: FakeAws,
    clock: SimpleNamespace,
) -> None:
    """A finished box bills until its shutdown, wherever its run is listed."""
    events = []

    def describe(**_kwargs: Any) -> dict[str, Any]:
        events.append("lookup")
        clock.now += 300
        return {"Reservations": []}

    fake_s3.replies["describe_instances"] = describe
    monkeypatch.setattr(
        laneruns.LaneRun, "shutdown", lambda run: events.append(run.key)
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7", "gemma-4-e2b", "gemma-4-12b")
    lost, done, also_lost = lanes.runs.values()
    scripts = {done.key: [(0, "")]}
    launches = _fake_launches(monkeypatch, rc=1, scripts=scripts)
    lanes.launch(list(lanes.runs))
    for run in (lost, also_lost):
        _save_box(run.job.state_file, {LAUNCH_ID_ENV: run.launch_id})
    started = clock.monotonic()
    lanes.step()
    assert events == [done.key, "lookup", "lookup"] and done.done
    assert lost.pending_relaunch_at == started + 300 + 60
    assert also_lost.pending_relaunch_at == started + 600 + 60
    assert len(launches) == 3


_NO_TRACE = (None, "1")
_PROSE = "Alright, let's tackle this step by step. " * 12


@pytest.mark.parametrize(
    "contents,expected",
    [
        ({}, None),
        ({"intens": [("let me count...", "1"), ("thinking", "1")]}, 1.0),
        ({"intens": [(t, "1") for t in ("thought", None, "", "thought")]}, 0.5),
        ({"intens": [("a", "1"), ("b", "1")], "extens": [_NO_TRACE] * 2}, 1.0),
        ({"intens": [(None, _PROSE), (None, "1260")]}, 0.5),
    ],
)
def test_reasoning_fraction(
    contents: dict[str, list[tuple[str | None, str]]], expected: float | None
) -> None:
    landed = {
        info: compliant_marks(
            "gemma-4-e2b",
            (("q", 1, response, 1, trace) for trace, response in pairs),
        )
        for info, pairs in contents.items()
    }
    store = SimpleNamespace(
        exists=lambda addr: addr.info in landed,
        load_marks=lambda addr: landed[addr.info],
    )
    lane = laneenv.LANES["gemma-4-e2b"]
    assert fleet.reasoning_fraction(store, lane) == expected


# One row of `status.fleet_rows`.
_ROW = {
    "region": "us-east-2",
    "instance_id": "i-ours",
    "lane": "glm-4.7",
    "instance_type": "p5e.48xlarge",
    "availability_zone": "us-east-2b",
    "state": "running",
    "age_hours": 3.5,
    "experiment_tag": "scaling-glm-4.7",
}


def test_fleet_rows_reads_every_region_and_filters_on_the_scaling_prefix() -> (
    None
):
    boxes = [
        {
            "InstanceId": i,
            "InstanceType": "p5e.48xlarge",
            "State": {"Name": "running"},
            "Placement": {"AvailabilityZone": "us-east-2b"},
            "LaunchTime": datetime.now(UTC) - timedelta(hours=2.0),
            "Tags": [{"Key": "smolbench:experiment", "Value": tag}],
        }
        for i, tag in [
            ("i-1", "scaling-glm-4.7"),
            ("i-theirs", "periodic-induction"),
        ]
    ]
    page = {"Reservations": [{"Instances": boxes}]}
    regions = ("us-east-1", "us-east-2", "us-west-2")
    clients = defaultdict(lambda: FakeAws(replies={"describe_instances": page}))
    rows, unanswered = status.fleet_rows(
        regions=regions, client_factory=clients.__getitem__
    )
    assert not unanswered
    assert sorted(clients) == list(regions)
    assert all(client.sent("describe_instances") for client in clients.values())
    assert len(rows) == 3
    assert {r["lane"] for r in rows} == {"glm-4.7"}
    assert {r["instance_id"] for r in rows} == {"i-1"}
    assert rows[0]["age_hours"] == pytest.approx(2.0, abs=0.05)
    sent = clients["us-east-1"].sent("describe_instances")[-1]
    filters = {f["Name"]: sorted(f["Values"]) for f in sent["Filters"]}
    assert filters["tag:smolbench:experiment"] == ["scaling-*"]
    assert filters["instance-state-name"] == ["pending", "running"]
    text = status.format_fleet_table([_ROW], [])
    # The lane itself leads its line, not the tag that ends in its name.
    assert "\nglm-4.7 " in text and "i-ours" in text and "p5e.48xlarge" in text
    assert "found in any region" in status.format_fleet_table([], [])
    # Without one answer, no region is known to be empty.
    silent = status.format_fleet_table([], regions)
    assert "found in" not in silent and "NO ANSWER from us-east-1" in silent


def test_shard_env_and_state_file(monkeypatch: pytest.MonkeyPatch) -> None:
    given = {
        "force_rerun": "1",
        "types": "g7.12xlarge",
        "regions": "us-east-2,us-west-2",
        "request_timeout": 10800,
    }
    plan = _plan(**given)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATEST")
    expected = {
        "INDUCTION_MODELS": "gemma-4-12b",
        "INDUCTION_SHARD": "1/3",
        "INDUCTION_FORCE_RERUN": "1",
        "EC2_EXPERIMENT_TAG": "induction-scaling",
        "EC2_INSTANCE_TYPES": "g7.12xlarge",
        "EC2_REQUEST_TIMEOUT_SECONDS": "10800",
        "AWS_ACCESS_KEY_ID": "AKIATEST",
    }
    assert shards.shard_env(plan, 1).items() >= expected.items()
    unsharded = {"no_shard": True, "count": 1, "force_rerun": "0-11"}
    solo = _plan(**given | unsharded, state_file=".ec2_state_x.json")
    no_shard = shards.shard_env(solo, 0)
    assert "INDUCTION_SHARD" not in no_shard
    assert no_shard["INDUCTION_STATE_FILE"] == ".ec2_state_x.json"
    assert no_shard["INDUCTION_FORCE_RERUN"] == "0-11"
    name = shards.state_file_for(plan, 2).name
    assert name == ".ec2_state_induction-scaling-gemma-4-12b-s2of3.json"
    assert name != laneenv.LANES["gemma-4-12b"].state_file
    assert not name.startswith(".ec2_state_scaling_")
    assert shards.state_file_for(solo, 0).name == ".ec2_state_x.json"


def test_a_shards_driver_records_its_box_where_the_supervisor_looks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under another name, a finished shard's box would keep billing."""
    monkeypatch.setattr(
        os, "environ", {**os.environ, "INDUCTION_STATE_FILE": "inherited.json"}
    )
    plan = _plan()
    driver, exc, _ = import_run_study(
        "induction_run_study_shard", shards.shard_env(plan, 2)
    )
    assert exc is None, exc
    driver.EXPERIMENT._apply_env()
    tag = "induction-scaling-gemma-4-12b-s2of3"
    assert os.environ["EC2_EXPERIMENT_TAG"] == tag
    assert os.environ["EC2_STATE_FILE"] == str(shards.state_file_for(plan, 2))


def test_a_shard_of_another_pattern_shares_nothing_with_the_published_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published, other = _plan(), _plan(pattern=PatternOptions(**_OTHER))
    # A value that a sourced keys.env exported reaches neither shard. Unset, the
    # driver would read its keys.env, so the published pattern is set as well.
    monkeypatch.setenv("INDUCTION_PATTERN", '{"inherited": true}')
    payloads = [shards.shard_job(plan, 1) for plan in (published, other)]
    patterns = [job.env["INDUCTION_PATTERN"] for job in payloads]
    assert patterns == ["", _OTHER_JSON]
    assert [job.process_env["INDUCTION_PATTERN"] for job in payloads] == [
        None,
        _OTHER_JSON,
    ]
    assert other.tag == "induction-other"
    assert payloads[0].state_file != payloads[1].state_file
    assert _plan(pattern=other.pattern, tag="mine").tag == "mine"
    # An empty tag is the default one, to the driver and to the supervisor.
    for plan in (other, _plan(pattern=other.pattern, tag="")):
        driver, exc, _ = import_run_study(
            "induction_run_study_other_shard", shards.shard_env(plan, 1)
        )
        assert exc is None, exc
        assert driver.PATTERN == other.pattern
        assert driver.EXPERIMENT.results_dir.parent.name == "induction-other"
        with monkeypatch.context() as patched:
            patched.setattr(os, "environ", dict(os.environ))
            driver.EXPERIMENT._apply_env()
            box = os.environ["EC2_STATE_FILE"]
        assert box == str(shards.state_file_for(plan, 1))


def test_run_shards_logs_and_submits_another_pattern_under_its_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    submit = Mock(return_value={})
    monkeypatch.setattr(shards.provider, "submit_shards", submit)
    for keys in ({}, {"pattern": _OTHER}):
        assert shards.main(_argv(tmp_path, **_SHARDS, **keys)) == 0
    submitted = [call.args for call in submit.mock_calls]
    folders = [logs for _, _, logs in submitted]
    assert folders == [
        NOTEBOOKS / name / "results" / "fleet_logs"
        for name in ("induction", "induction-other")
    ]
    assert [
        {job.env["INDUCTION_PATTERN"] for job in payloads}
        for _, payloads, _ in submitted
    ] == [{""}, {_OTHER_JSON}]


def test_a_fleet_of_another_pattern_shares_nothing_with_the_published_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    budgeted, stores, fleets = [], [], []
    monkeypatch.setattr(
        laneenv.run_study,
        "completion_budget",
        lambda model, seeds, *, pattern: budgeted.append((model, pattern)),
    )
    monkeypatch.setattr(
        fleet,
        "resolve_store",
        lambda folder: stores.append(folder)
        or SimpleNamespace(exists=lambda _addr: False),
    )
    monkeypatch.setattr(
        laneruns.LaneFleet,
        "run",
        lambda self, *, gate: fleets.append((self, gate)),
    )
    for keys in ({}, {"pattern": _OTHER}):
        assert fleet.main(_argv(tmp_path, lanes=["glm-4.7"], **keys)) == 0
        fleets[-1][0].check_output()
    patterns = [PUBLISHED, PatternOptions(**_OTHER)]
    assert budgeted == [("glm-4.7", pattern) for pattern in patterns]
    folders = [
        NOTEBOOKS / name / "results"
        for name in ("induction", "induction-other")
    ]
    # The check reads the marks that the lanes write.
    assert stores == folders
    # Another experiment's state would mark these lanes as finished.
    assert [f.state_path.parent for f, _ in fleets] == [
        folder / "fleet_logs" for folder in folders
    ]
    first, second = (f.runs["glm-4.7"].job for f, _ in fleets)
    assert first.env["EC2_EXPERIMENT_TAG"] == "scaling-glm-4.7"
    assert second.env == first.env | {
        "INDUCTION_PATTERN": _OTHER_JSON,
        # The fleet's prefix stays, so that teardown.py finds the box.
        "EC2_EXPERIMENT_TAG": "scaling-glm-4.7-induction-other",
        "INDUCTION_STATE_FILE": (
            ".ec2_state_scaling_glm-4.7-induction-other.json"
        ),
    }


def test_shard_tag_defaults_outside_the_fleet_teardown_blast_radius() -> None:
    plan = _plan()
    assert plan.tag == laneenv.STUDY.fleet.standalone_tag
    assert plan.tag == load_study_config().fleet.standalone_tag
    assert plan.tag == "induction-scaling"
    # The derived tag, rather than the base tag, reaches the instance.
    assert not f"{plan.tag}-gemma-4-12b-s0of3".startswith(
        status.FLEET.tag_prefix
    )
    shards.refuse_fleet_prefix_tag(plan, allow=False)  # accepted: no raise
    assert "scaling-gemma-4-12b-s0of3".startswith(status.FLEET.tag_prefix)
    for bad in ("scaling", "scaling-gemma"):
        inside = _plan(tag=bad)
        with pytest.raises(SystemExit, match="blast radius"):
            shards.refuse_fleet_prefix_tag(inside, allow=False)
        shards.refuse_fleet_prefix_tag(inside, allow=True)
    shards.refuse_fleet_prefix_tag(_plan(tag="scalingful"), allow=False)


@pytest.mark.parametrize(
    "keys,message",
    [
        ({"tag": "scaling"}, "blast radius"),
        ({"allow_fleet_prefix": True}, "allow_fleet_prefix: Extra inputs"),
        ({"no_shard": True, "count": 1}, "no_shard requires"),
        ({"no_shard": True, "state_file": "x"}, "no_shard requires"),
        ({"only_shards": [0, 3]}, r"only_shards: \[3\] outside 0\.\.2"),
        ({"only_shards": []}, "only_shards: "),
        ({"pattern": {"sep": ";"}}, "pattern: .*experiment must name"),
        (
            {"pattern": {"sep": ";", "experiment": "induction"}},
            "pattern.experiment: String should match pattern",
        ),
        ({"pattern": _OTHER | {"sep": ""}}, "pattern: .*separator"),
        ({"pattern": _OTHER | {"labels": ["a"]}}, "pattern: .*must equal n"),
        ({"pattern": {"periods": [0]}}, "pattern: "),
        ({"sep": ";"}, "sep: Extra inputs"),
        ({"pattern": _OTHER, "tag": "induction-scaling"}, "study's boxes"),
        (
            {"pattern": _OTHER, "tag": "induction-scaling-gemma-4-12b-s0of3"},
            "study's boxes",
        ),
    ],
)
def test_run_shards_refuses_a_bad_plan_before_any_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    keys: dict[str, Any],
    message: str,
) -> None:
    launches = _fake_launches(monkeypatch, rc=0)
    with pytest.raises(SystemExit, match=message):
        shards.main(_argv(tmp_path, **_SHARDS | keys))
    assert not launches


def test_allowed_fleet_prefix_tag_launches_every_shard_not_already_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    launches = _fake_launches(monkeypatch, rc=0)
    # A process that ends before the first poll.
    found = {"1/3": (2**30, None)}
    monkeypatch.setattr(
        shardruns,
        "find_adoptable",
        lambda pattern, env: found.get(env["INDUCTION_SHARD"]),
    )
    (tmp_path / "gemma-4-12b-s1of3.log").write_text(_DONE)
    monkeypatch.setattr(shards, "log_dir", lambda _experiment: tmp_path)
    monkeypatch.setattr(shardruns.ShardRun, "shutdown", lambda self: None)
    argv = _argv(tmp_path, **_SHARDS, tag="scaling")
    assert shards.main([*argv, "--allow-fleet-prefix"]) == 0
    assert clock.slept and len(launches) == 2


@pytest.mark.parametrize("given,gate", [([], True), (["--no-gate"], False)])
def test_run_fleet_launches_the_named_lanes_and_gates_unless_told_not_to(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    given: list[str],
    gate: bool,
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(
        fleet,
        "preflight",
        lambda lanes: seen.append([lane.key for lane in lanes]),
    )
    monkeypatch.setattr(
        laneruns.LaneFleet,
        "run",
        lambda self, *, gate: seen.append((self, gate)),
    )
    named, logs = ["glm-4.7", "gemma-4-e2b"], tmp_path / "logs"
    argv = _argv(tmp_path, lanes=named, log_dir=logs)
    assert fleet.main([*argv, *given]) == 0
    roster_order = [key for key in laneenv.LANES if key in named]
    lanes, gated = seen[1]
    # The supervisor gets only the selected lanes: one more would bill a box
    # nobody asked for.
    assert seen[0] == list(lanes.runs) == roster_order
    assert (lanes.state_path, gated) == (logs / "fleet_state.json", gate)
    assert (lanes.first_tiers, lanes.gated_tiers) == (("D", "A"), ("B", "C"))
    assert lanes.gate_keys == fleet.GATE_MODELS
    assert lanes.check.func == fleet.check_cot
    assert lanes.check.keywords == {"pattern": PUBLISHED}
    for bad in (
        {"pattern": {"sep": ";"}},
        {"pattern": _OTHER | {"sep": ""}},
        {"lanes": ["glm-9"]},
        {"lanes": []},
        {"no_gate": True},
        {"dry_run": True},
    ):
        with pytest.raises(SystemExit, match=next(iter(bad))):
            fleet.main(_argv(tmp_path, **bad))
    assert len(seen) == 2


# Either step by step through all twelve backoffs, or supervised from the start.
@pytest.mark.parametrize("stepped", [12, 0], ids=["stepped", "supervised"])
@pytest.mark.parametrize(
    "kind,log_text",
    [
        (
            "lane",
            "botocore ... InsufficientInstanceCapacity for p6-b200.48xlarge\n",
        ),
        (
            "shard",
            "ERROR:root:No spot capacity for any (instance type, region)\n",
        ),
    ],
    ids=["lane", "shard"],
)
def test_a_reclaim_backs_off_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    kind: str,
    log_text: str,
    stepped: int,
) -> None:
    schedule = [60, 120, 240, 480, 960] + [1800] * 7
    launches = _fake_launches(monkeypatch, rc=1, log_text=log_text)
    launched_at, popen = [], subprocess.Popen
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *a, **k: launched_at.append(clock.now) or popen(*a, **k),
    )
    if kind == "lane":
        owner = _lane_fleet(tmp_path, "glm-4.7")
    else:
        _, owner = _shard_fleet(tmp_path)
    (run,) = owner.runs.values()
    owner.launch([run.key])
    for expected, delay in enumerate(schedule[:stepped], start=1):
        owner.step()
        assert run.reclaim_relaunches == expected
        assert run.pending_relaunch_at == clock.monotonic() + delay
        before = len(launches)
        clock.jump(7200)  # a wall-clock step must not end the backoff
        clock.now += delay - 1
        owner.step()
        assert len(launches) == before, "relaunched before the backoff elapsed"
        clock.now += 1
        owner.step()
        assert len(launches) == before + 1 and run.pending_relaunch_at is None
    monkeypatch.setattr(owner, "observe", lambda: None)  # no instance sweep
    assert "MAX_RECLAIM_RELAUNCHES=12" in owner.supervise()[run.key]
    # One poll finds each exit, then the backoff elapses.
    gaps = [
        later - earlier - owner.poll_seconds
        for earlier, later in zip(launched_at, launched_at[1:])
    ]
    assert gaps[stepped:] == schedule[stepped:]
    assert run.halted and run.reclaim_relaunches == 13 == len(launches)


@pytest.mark.usefixtures("clock")
def test_only_a_sweep_of_every_region_can_say_that_a_box_is_gone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _fake_launches(monkeypatch, rc=None)
    lanes = _lane_fleet(tmp_path, "glm-4.7", "gemma-4-e2b")
    lanes.launch(list(lanes.runs))
    # The sweep lists the box of another experiment on the same model too.
    other = _ROW | {"experiment_tag": "scaling-gemma-4-e2b-induction-other"}
    glm, gemma = (
        [_ROW | {"experiment_tag": f"scaling-{key}"}, other]
        for key in ("glm-4.7", "gemma-4-e2b")
    )
    down = ["us-east-2"]
    sweeps = [
        (([], []), []),  # no box yet: nothing is lost
        ((gemma, []), []),  # the other lane still waits for its box
        (([], down), []),
        ((glm, down), []),
        (([], down), []),
        (RuntimeError("throttled"), []),
        ((glm, []), ["gemma-4-e2b"]),
        (([], down), []),  # its new box may be in the silent region
        ((gemma, down), []),
        (([], []), ["gemma-4-e2b", "glm-4.7"]),
    ]
    monkeypatch.setattr(
        status, "fleet_rows", Mock(side_effect=[s for s, _ in sweeps])
    )
    alerts = []
    for _ in sweeps:
        lanes.sweep()
        lanes.print_status()
        out = capsys.readouterr().out
        alerts.append(
            [k for k in sorted(lanes.runs) if f"ALERT [{k}]: subprocess" in out]
        )
    assert alerts == [want for _, want in sweeps]


@pytest.mark.usefixtures("clock")
def test_a_failed_lookup_does_not_make_a_running_box_look_gone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_s3: FakeAws,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_s3.replies["describe_instances"] = _LISTED
    lanes, _ = _dying_lane(monkeypatch, tmp_path, rc=None)
    lanes.tick()
    fake_s3.replies["describe_instances"] = client_error("RequestExpired")
    lanes.ticks = laneruns.DESCRIBE_EVERY_N_TICKS - 1  # the next tick sweeps
    lanes.tick()
    assert "instance is gone" not in capsys.readouterr().out


def test_the_sweep_asks_every_region_with_the_short_time_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It runs before finished boxes are shut down, which it must not delay."""
    quick = defaultdict(
        lambda: FakeAws(replies={"describe_instances": _LISTED})
    )
    monkeypatch.setattr(laneruns._aws, "quick_ec2_client", quick.__getitem__)
    monkeypatch.setattr(
        laneruns._aws, "ec2_client", raiser(RuntimeError("default limits"))
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    lanes.sweep()
    assert sorted(quick) == sorted(status.FLEET.regions)
    assert all(len(c.sent("describe_instances")) == 1 for c in quick.values())
    assert lanes.sighted == {"glm-4.7"}


@pytest.mark.usefixtures("clock")
def test_a_sweep_without_an_answer_does_not_keep_a_finished_box_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_s3: FakeAws
) -> None:
    fake_s3.replies["describe_instances"] = ReadTimeoutError(
        endpoint_url="https://ec2.us-east-2.amazonaws.com/"
    )
    lanes, run = _dying_lane(monkeypatch, tmp_path, rc=0)
    shutdowns: list[Any] = []
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_kwargs: shutdowns.append(cmd)
    )
    lanes.tick()
    swept = fake_s3.sent("describe_instances")
    assert len(swept) == len(status.FLEET.regions), "the first tick sweeps"
    assert shutdowns == [run.job.shutdown_command]
    assert run.done and lanes.ticks == 1


def test_a_region_without_an_answer_is_reported_by_listing_and_teardown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its boxes may still bill, so neither may look like a full success."""
    down, *up = status.FLEET.regions
    page: dict[str, Any] = {"Reservations": []}
    clients = {r: FakeAws(replies={"describe_instances": page}) for r in up}
    clients[down] = FakeAws(
        replies={"describe_instances": client_error("RequestExpired")}
    )
    monkeypatch.setattr(status._aws, "ec2_client", clients.__getitem__)
    for argv in ([], ["--terminate", "--yes"]):
        assert teardown_cli.main(argv) == 1
        out = capsys.readouterr().out
        assert f"NO ANSWER from {down}" in out
        assert "any region" not in out
    # What the other regions list is still terminated.
    clients[up[0]].replies.update(
        describe_instances=_LISTED, terminate_instances=None
    )
    assert teardown_cli.main(["--terminate", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "Terminated 1 instance(s)" in out and f"NO ANSWER from {down}" in out
    assert clients[up[0]].sent("terminate_instances") == [
        {"InstanceIds": ["i-1"]}
    ]


def test_the_budget_alert_uses_a_clock_a_relaunch_cannot_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _fake_launches(monkeypatch, rc=None, log_text="still going\n")
    lanes = _lane_fleet(tmp_path, "gemma-4-e2b")
    lanes.launch(["gemma-4-e2b"])
    clock.jump(3600 * 1000)
    lanes.print_status()
    # A wall-clock step is not lane age.
    assert "exceeds 2x budget" not in capsys.readouterr().out
    clock.now += 3600 * 2 * laneenv.LANES["gemma-4-e2b"].tier.budget_hours + 60
    lanes.launch(["gemma-4-e2b"])
    lanes.print_status()
    assert "exceeds 2x budget" in capsys.readouterr().out


def test_tail_log_finds_a_reclaim_marker_in_a_large_log(tmp_path: Path) -> None:
    log = tmp_path / "glm-4.7.log"
    log.write_text(
        ("x" * 200 + "\n") * 5000
        + "botocore ... InsufficientInstanceCapacity for p5e.48xlarge\n"
    )
    assert log.stat().st_size > 1_000_000
    tail = _lane_run(tmp_path, "glm-4.7").tail()
    assert policy.classify_exit(tail, None) == "reclaim"
    assert len(tail.splitlines()) <= 40
    # Not the whole file is read.
    assert len(tail) < log.stat().st_size // 4
    assert _lane_run(tmp_path, "gemma-4-e2b").tail() == ""


def test_the_gate_scan_is_sticky_and_finds_a_line_behind_later_output(
    tmp_path: Path,
) -> None:
    run = _lane_run(tmp_path, "gemma-4-e2b")
    assert run.serve_healthy() is False, "no log yet"
    log = tmp_path / "gemma-4-e2b.log"
    log.write_text("provisioning\n")
    assert run.serve_healthy() is False
    up = _UP.format("gemma-4-e2b")
    split = up.index("http")
    with log.open("a") as fh:
        fh.write(up[:split])
    assert run.serve_healthy() is False, "a partial line must not match"
    with log.open("a") as fh:
        fh.write(up[split:] + "\n" + "A" * (sup.TAIL_MAX_BYTES + 1) + "\n")
    assert run.serve_healthy() is True
    assert run.gate_passed is True
    log.write_text("gigabytes of later chatter\n")
    assert run.serve_healthy() is True


def test_a_failed_family_gate_halts_the_never_launched_lanes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    launches, _ = _fake_fleet(monkeypatch, rc=1, log_text=_CRASH)
    gate = ("gemma-4-e2b", "nemotron-3-nano-4b", "ministral-3-3b")
    # The last two lanes are of tiers B and D.
    lanes = _lane_fleet(tmp_path, *gate, "qwen3.5-27b", "glm-4.7")
    with caplog.at_level(logging.ERROR):  # must TERMINATE, not spin
        halted = lanes.run(gate=True)
    assert clock.slept
    # Tier B must not launch behind a failed gate.
    assert "qwen3.5-27b" not in launches
    assert set(launches) >= set(fleet.GATE_MODELS) | {"glm-4.7"}
    assert "FAMILY GATE FAILED" in caplog.text
    assert "never launched" in halted["qwen3.5-27b"]
    assert "qwen3.5-27b" in caplog.text and "never launched" in caplog.text
    assert "fleet finished with" in caplog.text
    assert _stored(tmp_path)["qwen3.5-27b"]["halted"] is True
    # No lane ever had a box, so none was lost: crashes stay crashes.
    reason = "crashed 3 time(s) (last rc=1); exceeded MAX_CRASH_RELAUNCHES=2"
    assert halted["glm-4.7"] == reason
    assert launches.count("glm-4.7") == 1 + policy.MAX_CRASH_RELAUNCHES == 3
    assert lanes.runs["glm-4.7"].reclaim_relaunches == 0


_SERVES = (0, _UP.format("m") + "\n")
# A clean exit that never served.
_NOTHING_LEFT = (0, "no outstanding replicates\n")


@pytest.mark.parametrize(
    "gemma,others,opens",
    [
        ([(1, _CRASH), _SERVES], _SERVES, True),
        ([(1, _CRASH)], _SERVES, False),
        ([(1, _CRASH)], (1, _CRASH), False),
        ([_NOTHING_LEFT], _SERVES, False),
        ([_NOTHING_LEFT], (1, _CRASH), False),
    ],
)
def test_tiers_b_and_c_launch_once_and_only_after_every_gate_lane_served(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    gemma: list[tuple[int, str]],
    others: tuple[int, str],
    opens: bool,
) -> None:
    # The tier B lane resumes with a relaunch that is already due when the gate
    # starts waiting.
    due = {"reclaim_relaunches": 1, "pending_relaunch_at_epoch": clock.now - 5}
    _write_state(tmp_path, "qwen3.5-27b", **due)
    gate = {
        "gemma-4-e2b": gemma,
        "nemotron-3-nano-4b": [others],
        "ministral-3-3b": [others],
    }
    launches, _ = _fake_fleet(monkeypatch, rc=0, scripts=gate)
    behind = ["qwen3.5-27b", "glm-4.5-air"]
    halted = _lane_fleet(tmp_path, *gate, *behind).run(gate=True)
    assert clock.slept
    launched = [m for m in launches if m in behind]
    assert launched == (sorted(behind) if opens else [])
    if opens:
        assert not halted and set(launches[-2:]) == set(behind)
    else:
        assert all(
            halted[key].startswith("never launched: family gate failed")
            for key in behind
        )
        assert all(_stored(tmp_path)[key]["halted"] for key in behind)


def test_the_gate_fails_when_every_lane_that_served_was_halted_since(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lanes = _lane_fleet(tmp_path, *fleet.GATE_MODELS)

    def tick() -> None:
        for run in lanes.runs.values():
            run.log.write_text(_UP.format(run.key) + "\n")
            lanes.halt(run, "CoT-ON check failed")

    monkeypatch.setattr(lanes, "tick", tick)
    assert lanes.wait_for_gate() is False


def test_a_store_outage_leaves_the_lane_unchecked_instead_of_halting_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = FakeAws(replies={"build_store": RuntimeError("no credentials")})
    monkeypatch.setattr(
        fleet, "build_results_store", lambda _pattern: store.build_store()
    )
    lanes = _lane_fleet(tmp_path, "gemma-4-e2b")
    lanes.check_output()
    run = lanes.runs["gemma-4-e2b"]
    assert store.sent("build_store") and not run.halted and not run.cot_checked


def test_a_lane_that_does_not_think_is_halted_and_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        fleet,
        "build_results_store",
        lambda _pattern: SimpleNamespace(
            exists=lambda _addr: True,
            load_marks=lambda _addr: compliant_marks(
                "gemma-4-e2b", [("q", 1, "1", 1, None)]
            ),
        ),
    )
    lanes = _lane_fleet(tmp_path, "gemma-4-e2b")
    stopped = []
    run = lanes.runs["gemma-4-e2b"]
    run.proc = SimpleNamespace(
        poll=lambda: None, terminate=lambda: stopped.append(True)
    )
    lanes.check_output()
    assert run.halted and run.cot_checked and stopped == [True]
    assert run.halt_reason == "CoT-ON check failed: 0.0% < 50%"


@pytest.mark.parametrize(
    "log_text,relaunches",
    [
        ("INDUCTION STUDY RUN COMPLETE\n", 0),
        ("killed\n", 1),
        # The completion line counts within the last 4,000 characters, however
        # many lines follow it.
        ("INDUCTION STUDY RUN COMPLETE" + "\n" * 3972, 0),
        ("INDUCTION STUDY RUN COMPLETE" + "\n" * 3973, 1),
    ],
    ids=["complete", "killed", "4000-chars", "4001-chars"],
)
def test_an_adopted_shard_infers_its_exit_from_the_log_and_terminates_its_box(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    log_text: str,
    relaunches: int,
) -> None:
    terminated: list[Any] = []

    def shutdown(self: Any) -> None:
        terminated.append(self)

    monkeypatch.setattr(shardruns.ShardRun, "shutdown", shutdown)
    launches = _fake_launches(monkeypatch, rc=0)
    # No such process.
    monkeypatch.setattr(shardruns, "find_adoptable", lambda *_a: (2**30, None))
    shard, supervisor = _shard_fleet(tmp_path)
    shard.log.write_text(log_text)
    assert shard.adopt()
    assert not supervisor.supervise()
    assert clock.slept
    assert shard.done and terminated == [shard]
    assert shard.crash_relaunches == len(launches) == relaunches
    assert (shard.adopted_pid is None) == bool(relaunches)


_RECLAIM = "botocore ... InsufficientInstanceCapacity for g6e.12xlarge\n"


def _verdict(run: Any) -> str:
    return policy.classify_exit(run.exit_evidence(), instance_present=None)


def test_no_fleet_source_names_the_results_bucket() -> None:
    """The bucket comes from the environment, so a redirected run stays so."""
    sources = [
        *(SCRIPTS / "fleet").glob("*.py"),
        *Path(status.__file__).parent.glob("*.py"),
    ]
    assert sources and not [
        s.name for s in sources if "smolbench-results-" in s.read_text()
    ]


def test_how_far_back_a_reclaim_marker_counts(tmp_path: Path) -> None:
    """In a lane's last 40 lines, or in a shard's last 2,000 characters."""
    for run, inside, outside in (
        (_lane_run(tmp_path, "glm-4.7"), "\n" * 39 + "x", "\n" * 40 + "x"),
        # One long line: the shard window counts characters, not lines.
        (_shard_fleet(tmp_path)[0], "x" * 1972, "x" * 1973),
    ):
        for later, verdict in ((inside, "reclaim"), (outside, "crash")):
            run.log.write_text("InsufficientInstanceCapacity" + later)
            assert _verdict(run) == verdict, run.key


@pytest.mark.parametrize("output", [_CRASH, ""], ids=["crash", "no-output"])
def test_a_reclaim_marker_of_an_earlier_launch_does_not_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, output: str
) -> None:
    script = [(1, "killed in mid-line"), (1, _RECLAIM), (1, output)]
    _fake_launches(monkeypatch, rc=1, scripts={"m": script, "glm-4.7": script})
    for run in (_shard_fleet(tmp_path)[0], _lane_run(tmp_path, "glm-4.7")):
        run.log.write_text(_RECLAIM)
        verdicts = []
        for _ in script:
            run.launch()
            verdicts.append(_verdict(run))
        assert verdicts == ["crash", "reclaim", "crash"], run.key


def test_a_separator_after_a_line_cut_in_the_middle_still_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A killed child can leave its reclaim marker without a newline.
    script = [(1, _RECLAIM.rstrip("\n")), (1, _CRASH)]
    _fake_launches(monkeypatch, rc=1, scripts={"m": script, "glm-4.7": script})
    for run in (_shard_fleet(tmp_path)[0], _lane_run(tmp_path, "glm-4.7")):
        verdicts = []
        for _ in script:
            run.launch()
            verdicts.append(_verdict(run))
        assert verdicts == ["reclaim", "crash"], run.key


def test_a_done_marker_of_an_earlier_launch_does_not_complete_a_shard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = [(1, _CRASH), (0, _DONE), (1, _CRASH)]
    _fake_launches(monkeypatch, rc=1, scripts={"m": script})
    first, _ = _shard_fleet(tmp_path)
    first.log.write_text(_DONE)
    # A replacement supervisor adopts the shard; no such process is left.
    adopted, _ = _shard_fleet(tmp_path, adopted_pid=2**30)
    statuses = []
    for _ in script:
        first.launch()
        statuses.append(adopted.poll())
    assert statuses == [1, 0, 1]


def test_a_log_without_a_separator_is_judged_by_its_whole_window(
    tmp_path: Path,
) -> None:
    shard, _ = _shard_fleet(tmp_path, adopted_pid=2**30)
    for run in (shard, _lane_run(tmp_path, "glm-4.7")):
        run.log.write_text(_RECLAIM + _CRASH)
        assert _verdict(run) == "reclaim", run.key
    shard.log.write_text(_DONE + _CRASH)
    assert shard.poll() == 0


def test_the_gate_finds_the_healthy_line_of_an_earlier_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = [(1, _UP.format("glm-4.7") + "\n"), (1, _CRASH)]
    _fake_launches(monkeypatch, rc=1, scripts={"glm-4.7": script})
    run = _lane_run(tmp_path, "glm-4.7")
    for _ in script:
        run.launch()
    assert run.serve_healthy() is True


def test_no_reader_of_the_log_takes_the_separator_for_child_output(
    tmp_path: Path,
) -> None:
    shard, _ = _shard_fleet(tmp_path)
    lanes = [_lane_run(tmp_path, key) for key in laneenv.LANES]
    for run in (shard, *lanes):
        assert run.key in run.separator and "\n" not in run.separator
        assert not policy.RECLAIM_RE.search(run.separator)
        assert not laneruns.SERVE_HEALTHY_RE.search(run.separator)
        assert shard.job.done_marker not in run.separator


def test_a_launch_logs_the_separator_before_the_child_starts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _child(tmp_path, sys.executable, "-c", "print('x')")
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            run.launch()
            assert run.proc.wait(timeout=60) == 0
    assert run.log.read_text() == f"{run.separator}\nx\n" * 2
    assert "separator" not in caplog.text

    # On disk already when the child starts, not only when the log is closed.
    on_disk = []
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_k: on_disk.append(run.log.read_text()) or _proc(0),
    )
    run.log.unlink()
    run.launch()
    assert on_disk == [f"{run.separator}\n"]


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_a_launch_that_cannot_log_the_separator_still_starts_the_child(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _child(tmp_path, sys.executable, "-c", "pass")
    # Every write to this log fails as on a full disk.
    run.log.symlink_to("/dev/full")
    with caplog.at_level(logging.WARNING):
        run.launch()
    assert run.proc.wait(timeout=60) == 0
    assert "any: no launch separator" in caplog.text


def test_a_separator_that_the_log_takes_only_in_part_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    run = _child(tmp_path, "unused")
    with caplog.at_level(logging.WARNING):
        run._mark_launch(SimpleNamespace(write=lambda line: len(line) - 1))
    assert "any: launch separator cut short" in caplog.text


def test_run_shards_launches_the_selected_shards_and_reports_a_halt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    calls, asked = [], []

    def popen(cmd: tuple[str, ...], **kwargs: Any) -> SimpleNamespace:
        shard = kwargs["env"]["INDUCTION_SHARD"]
        calls.append((cmd, shard, kwargs["cwd"], kwargs["start_new_session"]))
        return _proc(1)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(shardruns, "find_adoptable", lambda pattern, env: None)
    monkeypatch.setattr(
        shardruns.ShardFleet,
        "present",
        lambda _, key: asked.append(key) or True,
    )
    monkeypatch.setattr(shards, "log_dir", lambda _experiment: tmp_path)
    config = tmp_path / "config"
    config.mkdir()
    assert shards.main(_argv(config, **_SHARDS, only_shards=[2, 0, 2])) == 1
    assert clock.slept[0] == shardruns.LAUNCH_STAGGER_SECONDS
    python, driver = laneenv.lane_job(laneenv.LANES["gemma-4-12b"]).command
    cmd = (python, "-u", driver)
    assert calls[:2] == [(cmd, f"{i}/3", str(REPO_ROOT), True) for i in (0, 2)]
    assert len(calls) == 2 * (1 + policy.MAX_CRASH_RELAUNCHES)
    assert len(asked) == len(calls), "each exit asks whether the box runs"
    assert sorted(p.name for p in tmp_path.glob("*.log")) == [
        "gemma-4-12b-s0of3.log",
        "gemma-4-12b-s2of3.log",
    ]


@pytest.mark.parametrize(
    "lanes, given",
    [
        (["glm-4.7"], True),
        (["glm-4.7", "gemma-4-e2b"], True),
        (["glm-4.7"], False),  # a dry run needs no credentials
    ],
)
def test_the_dry_run_plan_shows_each_lane_and_hides_the_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    lanes: list[str],
    given: bool,
) -> None:
    names = (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "HF_TOKEN",
    )
    for name in names:
        monkeypatch.delenv(name, raising=False)
        if given:
            monkeypatch.setenv(name, f"marker-{name.lower()}")
    assert fleet.main(["--dry-run", *_argv(tmp_path, lanes=lanes)]) == 0
    out = capsys.readouterr().out
    for shown in (
        "DRY RUN",
        "WIRING preview only",
        "glm-4.7 (tier D",
        "EC2_EXPERIMENT_TAG=scaling-glm-4.7",
        "[induction] command:",
        "[shutdown] command (after a successful induction exit):",
    ):
        assert shown in out
    assert "marker-" not in out
    lane_env = laneenv.lane_job(laneenv.LANES["glm-4.7"]).env
    for name in names:
        shown = out.count(f" {name}=<set, not shown>\n")
        assert shown == (len(lanes) if given else 0)
        # The lane itself still gets the value.
        value = f"marker-{name.lower()}" if given else None
        assert lane_env.get(name) == value


def test_a_resumed_supervisor_continues_with_the_persisted_counters(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    # No state file is a first run.
    assert _lane_fleet(tmp_path, "glm-4.7").load() == 0
    saved = _lane_fleet(tmp_path, "glm-4.7", "gemma-4-e2b")
    state = {
        "crash_relaunches": 1,
        "reclaim_relaunches": 4,
        "cot_checked": True,
        "gate_passed": True,
        "lane_started_at": clock.monotonic() - 7200,
        "pending_relaunch_at": clock.monotonic() + 600,
    }
    vars(saved.runs["glm-4.7"]).update(state)
    reason = "crashed 3 time(s) (last rc=1); exceeded MAX_CRASH_RELAUNCHES=2"
    vars(saved.runs["gemma-4-e2b"]).update(halted=True, halt_reason=reason)
    saved.save()
    # The temporary file must be gone.
    assert [p.name for p in tmp_path.iterdir()] == ["fleet_state.json"]
    stored = _stored(tmp_path)
    assert sorted(stored) == ["gemma-4-e2b", "glm-4.7"]
    assert stored["glm-4.7"]["lane_started_at_epoch"] == clock.now - 7200
    assert stored["glm-4.7"]["pending_relaunch_at_epoch"] == clock.now + 600
    assert stored["gemma-4-e2b"]["pending_relaunch_at_epoch"] is None
    clock.origin -= 10_000  # a new process has its own monotonic origin
    resumed = _lane_fleet(tmp_path, "glm-4.7", "gemma-4-e2b")
    assert resumed.load() == 2
    run = resumed.runs["glm-4.7"]
    assert clock.monotonic() - run.lane_started_at == 7200
    assert run.pending_relaunch_at - clock.monotonic() == 600
    for name in laneruns.PERSISTED_CLOCKS:
        setattr(run, name, state[name])
    # Process handles cannot be persisted; resume skip prevents rebilling.
    assert resumed.runs == saved.runs
    assert resumed.runs["glm-4.7"].proc is None


@pytest.mark.parametrize(
    "state,launch_times",
    [
        ({"done": True, "phase_index": 1}, []),
        ({"halted": True, "halt_reason": "crashed 3 time(s)"}, []),
        # The remaining backoff is kept: ten 60 s ticks, then one launch.
        (
            {"reclaim_relaunches": 4, "pending_relaunch_at_epoch": 1_000_600.0},
            [1_000_600.0],
        ),
        ({}, [1_000_000.0]),
    ],
)
def test_a_resumed_lane_is_launched_at_most_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    state: dict[str, Any],
    launch_times: list[float],
) -> None:
    entry = _write_state(tmp_path, "glm-4.7", **state)
    launches, shutdowns = _fake_fleet(monkeypatch, rc=0)
    real_launch, launched_at = laneruns.LaneRun.launch, []
    monkeypatch.setattr(
        laneruns.LaneRun,
        "launch",
        lambda self: (launched_at.append(clock.now), real_launch(self)),
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    halted = lanes.run(gate=True)
    assert launched_at == launch_times
    assert len(launches) == len(shutdowns) == len(launch_times)
    assert halted == (
        {"glm-4.7": state["halt_reason"]} if state.get("halted") else {}
    )
    started_at = lanes.runs["glm-4.7"].lane_started_at + clock.origin
    assert started_at == entry["lane_started_at_epoch"]


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        "{}",
        '{"lanes": []}',
        '{"lanes": {"glm-4.7": null}}',
        '{"lanes": {"glm-4.7": {"done": false}}}',
    ],
)
def test_a_corrupt_state_file_is_refused_loudly(
    tmp_path: Path, text: str
) -> None:
    # Failing beats silently resetting 21 boxes' relaunch budgets.
    (tmp_path / "fleet_state.json").write_text(text)
    with pytest.raises(
        ValueError, match=r"fleet_state\.json.*Delete it to start fresh"
    ):
        _lane_fleet(tmp_path, "glm-4.7").load()


def test_a_completed_induction_lane_shuts_down_its_box(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    # One crash first, so that the state is seen to be rewritten on both ticks.
    _, shutdowns = _fake_fleet(
        monkeypatch, rc=None, scripts={"glm-4.7": [(1, _CRASH), (0, "")]}
    )
    saved, replace = [], os.replace
    monkeypatch.setattr(
        laneruns.os,
        "replace",
        lambda src, dst: (
            saved.append(json.loads(src.read_text())["lanes"]["glm-4.7"]),
            replace(src, dst),
        ),
    )
    assert not _lane_fleet(tmp_path, "glm-4.7").run(gate=False)
    assert clock.slept == [laneruns.MONITOR_INTERVAL_SECONDS] * 2
    assert [(entry["crash_relaunches"], entry["done"]) for entry in saved] == [
        (1, False),
        (1, True),
    ]
    job = laneenv.lane_job(laneenv.LANES["glm-4.7"])
    # The shutdown must find the lane's own box.
    assert shutdowns == [(job.shutdown_command, job.env)]
    assert _stored(tmp_path)["glm-4.7"]["done"] is True


def test_teardown_terminates_by_tag() -> None:
    theirs = {
        "region": "us-east-1",
        "instance_id": "i-theirs",
        "lane": "x",
        "experiment_tag": "induction-scaling-gemma-4-12b-s0of3",
    }
    clients = {
        r: FakeAws(replies={"terminate_instances": None})
        for r in ("us-east-1", "us-east-2")
    }
    terminated = status.terminate_fleet(
        [_ROW, theirs], client_factory=clients.__getitem__
    )
    assert terminated == [_ROW]
    assert clients["us-east-2"].calls == [
        ("terminate_instances", {"InstanceIds": ["i-ours"]})
    ]
    assert not clients["us-east-1"].calls


def test_the_teardown_command_builds_an_ec2_client_per_region(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default client factory.

    A wrong one would list nothing while the boxes bill.
    """
    box = {
        "InstanceId": "i-ours",
        "Tags": [{"Key": "smolbench:experiment", "Value": "scaling-glm-4.7"}],
    }
    aws = FakeAws(
        replies={
            "describe_instances": {"Reservations": [{"Instances": [box]}]},
            "terminate_instances": None,
        }
    )
    monkeypatch.setattr(s3, "fresh_client", aws.fresh)
    regions = list(status.FLEET.regions)
    assert teardown_cli.main([]) == 0
    assert capsys.readouterr().out.count("i-ours") == len(regions) > 1
    assert teardown_cli.main(["--terminate", "--yes"]) == 0
    assert f"Terminated {len(regions)} instance(s)" in capsys.readouterr().out
    # Listed, listed again to terminate, then terminated in each row's own
    # region.
    assert aws.sent("fresh_client") == [
        {"service": "ec2", "region": r} for r in regions * 3
    ]
    assert aws.sent("terminate_instances") == [
        {"InstanceIds": ["i-ours"]}
    ] * len(regions)


def test_the_teardown_script_acts_through_provider_only_when_told_to(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ec2_client = FakeAws(replies={"terminate_instances": None})
    monkeypatch.setattr(status, "fleet_rows", lambda: ([_ROW], []))
    monkeypatch.setattr(status._aws, "ec2_client", lambda region: ec2_client)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert teardown_cli.main(["--yes"]) == teardown_cli.main([]) == 0
    assert capsys.readouterr().out.count("i-ours") == 2
    assert teardown_cli.main(["--terminate"]) == 1
    assert "Terminated" not in capsys.readouterr().out
    run_file = tmp_path / "run.yaml"
    run_file.write_text("runs:\n  one: {}\n", encoding="utf-8")
    for argv in (
        ["--terminat"],
        ["--terminate", "--yes", "glm-4.7"],
        [str(run_file), "one"],  # it takes no run file
    ):
        with pytest.raises(SystemExit, match=r"^usage: teardown\.py \[--term"):
            teardown_cli.main(argv)
    assert not capsys.readouterr().out and not ec2_client.calls
    assert teardown_cli.main(["--terminate", "--yes"]) == 0
    assert "Terminated 1 instance(s)" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _prompt: "Y")
    assert teardown_cli.main(["--terminate"]) == 0
    call = ("terminate_instances", {"InstanceIds": ["i-ours"]})
    assert ec2_client.calls == [call] * 2


@pytest.mark.parametrize(
    "environ,found",
    [
        ({"INDUCTION_MODELS": "m", "INDUCTION_SHARD": "0/2"}, True),
        ({"INDUCTION_MODELS": "m", "INDUCTION_SHARD": "1/2"}, False),
        ({"INDUCTION_MODELS": "m"}, False),
        ({"INDUCTION_MODELS": "other", "INDUCTION_SHARD": "0/2"}, False),
        (
            {
                "INDUCTION_MODELS": "m",
                "INDUCTION_SHARD": "0/2",
                "INDUCTION_PATTERN": "",
            },
            True,
        ),
        (
            {
                "INDUCTION_MODELS": "m",
                "INDUCTION_SHARD": "0/2",
                "INDUCTION_PATTERN": _OTHER_JSON,
            },
            False,
        ),
    ],
)
def test_only_a_live_driver_of_the_same_shard_is_adopted(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], found: bool
) -> None:
    asked = []
    with subprocess.Popen(
        ["cat"],
        env={**environ, "PATH": os.environ["PATH"]},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            # /proc/<pid>/environ is complete only once the child runs,
            # which its echo proves.
            proc.stdin.write(b"x\n")
            proc.stdin.flush()
            assert proc.stdout.readline() == b"x\n"
            monkeypatch.setattr(
                subprocess,
                "run",
                lambda cmd, **_k: asked.append(cmd)
                or SimpleNamespace(stdout=f"{proc.pid}\n"),
            )
            matches = []
            for plan in (
                _plan(model="m", count=2),
                _plan(model="m", count=1, no_shard=True, state_file="x"),
            ):
                job = shards.shard_job(plan, 0)
                adopted = shardruns.find_adoptable(
                    job.process_pattern, job.process_env
                )
                matches.append(adopted == (proc.pid, None))
        finally:
            proc.kill()
    # An unsharded run is the one with no shard variable at all.
    assert matches == [found, environ == {"INDUCTION_MODELS": "m"}]
    assert asked == [["pgrep", "-f", "notebooks/induction/run_study.py"]] * 2


# The two shutdown paths below fail in silence, and then a billed instance keeps
# running. `ShardRun.shutdown` logs and swallows every error, and the lane
# snippet runs in a child process, so a stale import or name in either would
# show up only on the bill.
def test_a_shard_terminates_the_instance_of_its_state_file(
    monkeypatch, tmp_path
):
    client = FakeAws(replies={"terminate_instances": None})
    monkeypatch.setattr(s3, "fresh_client", client.fresh)
    plan = _plan(model="m", count=1, types="t", regions="r")
    monkeypatch.setattr(shards, "REPO_ROOT", tmp_path)
    state = tmp_path / ".ec2_state_induction-scaling-m-s0of1.json"
    state.write_text(
        json.dumps({"instance_id": "i-ours", "region": "us-east-2"})
    )
    shardruns.ShardRun(
        job=shards.shard_job(plan, 0), log_dir=tmp_path
    ).shutdown()
    assert client.calls == [
        ("fresh_client", {"service": "ec2", "region": "us-east-2"}),
        ("terminate_instances", {"InstanceIds": ["i-ours"]}),
    ]
    assert not state.exists()


def test_the_lane_shutdown_snippet_runs_and_names_the_lanes_state_file(
    monkeypatch, tmp_path
):
    seen = []
    monkeypatch.setattr(
        ec2,
        "shutdown_instance",
        lambda: seen.append(os.environ["EC2_STATE_FILE"]),
    )
    # Loaded on its own, not by run_fleet; the driver it loads stays private.
    for module in ("induction_run_study", "_shutdown_lane_env"):
        monkeypatch.setitem(sys.modules, module, None)
    alone = load_by_path(
        SCRIPTS / "fleet/lane_env.py",
        "_shutdown_lane_env",
        snapshot_env=True,
        on_path=True,
    )
    job = alone.lane_job(alone.LANES["glm-4.7"])
    monkeypatch.setenv("INDUCTION_STATE_FILE", job.env["INDUCTION_STATE_FILE"])
    monkeypatch.setenv("EC2_STATE_FILE", "overwritten by the snippet")
    python, flag, snippet = job.shutdown_command
    assert python == str(jobs.VENV_PYTHON) == str(provider.VENV_PYTHON)
    assert flag == "-c"
    script = tmp_path / "snippet.py"
    script.write_text(snippet, encoding="utf-8")
    runpy.run_path(str(script), run_name="__main__")
    state = ".ec2_state_scaling_glm-4.7.json"
    assert seen == [str(REPO_ROOT / state)] == [str(repo_root() / state)]


def test_a_lane_job_without_its_experiment_tag_is_refused_before_a_launch():
    """The sweep finds a lane's box by that tag on every tick."""
    with pytest.raises(ValueError, match="no EC2_EXPERIMENT_TAG"):
        provider.LaneJob(
            key="m",
            command=("true",),
            env={},
            label="m",
            tier="a",
            budget_hours=1,
            state_file_env="EC2_STATE_FILE",
        )
