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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import import_run_study

from smolbench.hosting import instances
from smolbench.hosting import lifecycle as ec2
from smolbench.hosting.fleet import (
    jobs,
    lanes as laneruns,
    policy,
    shards as shardruns,
    status,
    teardown,
)
from smolbench.hosting.fleet import supervisor as sup
from smolbench.serving import vllm as specs
from smolbench.storage import s3
from smolbench.common.study_config import (
    load_study_config,
    roster_keys,
    tag_for,
)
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
status_cli, teardown_cli = (
    load_by_path(SCRIPTS / "fleet" / f"{stem}.py", f"_fleet_{stem}_cli")
    for stem in ("status", "teardown")
)
laneenv = (
    fleet.lane_env
)  # reached through its consumer to preserve module identity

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
_UP = "INFO:root:serve_model: '{}' is up at http://1.2.3.4:8000/v1"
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


def _lane_run(log_dir: Path, key: str, **state: Any) -> Any:
    return laneruns.LaneRun(
        job=laneenv.lane_job(laneenv.LANES[key]), log_dir=log_dir, **state
    )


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


def _fake_launches(
    monkeypatch: pytest.MonkeyPatch,
    rc: int | None,
    log_text: str = "",
    scripts: dict[str, list[tuple[int, str]]] | None = None,
) -> list[str]:
    """Replace each child process by one that logs `log_text` and exits `rc`.

    List the models. `scripts` gives a model its own (rc, log text) per launch;
    the last one repeats.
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
        return _proc(code)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return launches


def _fake_fleet(
    monkeypatch: pytest.MonkeyPatch,
    rc: int | None,
    log_text: str = "",
    scripts: dict[str, list[tuple[int, str]]] | None = None,
) -> tuple[list, list]:
    """Fake the launches, instance sweep, results store and shutdown command."""
    shutdowns: list[Any] = []
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, env, **_k: shutdowns.append((cmd, env))
    )
    monkeypatch.setattr(status, "fleet_rows", lambda: [])
    monkeypatch.setattr(
        fleet,
        "build_results_store",
        lambda: SimpleNamespace(exists=lambda _addr: False),
    )
    return _fake_launches(monkeypatch, rc, log_text, scripts), shutdowns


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
    assert all(t.startswith("scaling-") for t in tags)
    assert all(
        s.startswith(".ec2_state_scaling_") and s.endswith(".json")
        for s in states
    )
    job = laneenv.lane_job(laneenv.LANES["gemma-4-e2b"])
    assert job.env == laneenv.lane_env(laneenv.LANES["gemma-4-e2b"])
    assert (job.key, job.label, job.tier, job.budget_hours) == (
        "gemma-4-e2b",
        "induction",
        "A",
        9,
    )
    assert job.argv == [
        str(REPO_ROOT / ".venv" / "bin" / "python"),
        str(NOTEBOOKS / "induction" / "run_study.py"),
    ]
    assert (
        job.shutdown_command[1] == "-c"
        and "shutdown_instance" in job.shutdown_command[2]
    )
    assert laneruns.SERVE_HEALTHY_RE.search(_UP.format("gemma-4-e2b"))
    assert not laneruns.SERVE_HEALTHY_RE.search(
        "INFO:root:serve_model: requesting 'gemma-4-e2b' ..."
    )


def test_a_job_with_a_run_file_launches_with_it(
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
        run_file="c.yaml",
        run_name="one",
    )
    sup.ChildRun(job=job, log_dir=tmp_path).launch()
    assert ran == [
        (["python", "study.py", "c.yaml", "one"], {"SECRET": "s3cr3t"})
    ]
    assert "s3cr3t" not in repr(job), "the environment holds credentials"
    with pytest.raises(ValueError, match="needs a run_file"):
        jobs.Job(key="any", command=("python",), env={}, run_name="one")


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


def test_fleet_settings_come_from_the_study_config_and_name_no_bucket() -> None:
    study = load_study_config()
    assert status.FLEET is shards.FLEET is laneenv.STUDY.fleet is study.fleet
    assert study.fleet.tag_prefix == "scaling-"
    assert laneenv.DEFAULT_REGIONS == ",".join(study.fleet.regions)
    assert {key: lane.tag for key, lane in laneenv.LANES.items()} == {
        k: tag_for(k) for k in roster_keys()
    }
    assert (
        shardruns.Supervisor is laneruns.Supervisor is sup.Supervisor
    ), "both share one restart policy"
    sources = [
        *(SCRIPTS / "fleet").glob("*.py"),
        *Path(status.__file__).parent.glob("*.py"),
    ]
    assert sources and not [
        s.name
        for s in sources
        if "smolbench-results-414266451290" in s.read_text()
    ]


@pytest.mark.parametrize("name", _TIERS)
def test_tier_table(name: str) -> None:
    types, pin, budget, *members = _TIERS[name].split()
    tier = next(tier for tier in laneenv.TIERS if tier.name == name)
    assert (tier.instance_types, tier.require_gpu, tier.budget_hours) == (
        types,
        pin,
        int(budget),
    )
    assert sorted(tier.members) == sorted(members)
    for key in members:
        assert laneenv.LANES[key].tier is tier
        assert (
            laneenv.lane_env(laneenv.LANES[key], base_env={})["EC2_REQUIRE_GPU"]
            == pin
        )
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
        (
            "p6-b200.48xlarge",
            ("H100 80GB", 8),
            "'D' pins 'B200:8', but .* carry 'H100:8'",
        ),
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
        monkeypatch.setitem(
            laneenv.sys.modules, module, None
        )  # restored after the reload
    with pytest.raises(SystemExit, match=message):
        load_by_path(
            SCRIPTS / "fleet" / "lane_env.py",
            "_scaling_lane_env_bad",
            snapshot_env=True,
        )


def test_lane_overrides_and_image_precedence() -> None:
    images, timeouts = (
        laneenv.LANE_IMAGE_OVERRIDES,
        laneenv.LANE_REQUEST_TIMEOUT_OVERRIDES,
    )
    v4_image = (
        "vllm/vllm-openai@sha256:"
        "0e1ee52750c67718a596ba63176034aa18b439c4a69896ac5a0a8393919aa4df"
    )
    assert images == {
        "deepseek-v4-flash": v4_image,
        "deepseek-v4-pro": v4_image,
    }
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
        "RuntimeError: endpoint unreachable after 10 connection failures\n",
    ):
        assert policy.classify_exit(tail, True) == "reclaim"
    assert (
        policy.classify_exit(_CRASH, True)
        == policy.classify_exit("", True)
        == "crash"
    )
    assert (
        policy.classify_exit("nothing interesting here\n", False) == "reclaim"
    )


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
    assert policy.classify_exit(str(raised.value), True) == "reclaim"


def test_an_unreachable_agent_stays_a_crash_for_a_listed_box(
    monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace
) -> None:
    # AWS is not asked here, so the box may still run: as a reclaim it could
    # stay billed through twelve relaunches.
    monkeypatch.setattr(ec2, "_probe_status", raiser(RuntimeError("down")))
    monkeypatch.setattr(ec2._aws, "time", clock)
    with pytest.raises(RuntimeError, match="agent unreachable") as raised:
        ec2._wait_model_ready(_BOX, "m")
    assert policy.classify_exit(str(raised.value), True) == "crash"


@pytest.mark.parametrize(
    "contents,expected",
    [
        ({}, None),
        ({"intens": [("let me count...", "1"), ("thinking", "1")]}, 1.0),
        (
            {
                "intens": [
                    ("thought", "1"),
                    (None, "1"),
                    ("", "1"),
                    ("thought", "1"),
                ]
            },
            0.5,
        ),
        (
            {
                "intens": [("a", "1"), ("b", "1")],
                "extens": [(None, "1"), (None, "1")],
            },
            1.0,
        ),
        (
            {
                "intens": [
                    (None, "Alright, let's tackle this step by step. " * 12),
                    (None, "1260"),
                ]
            },
            0.5,
        ),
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
    assert (
        fleet.reasoning_fraction(store, laneenv.LANES["gemma-4-e2b"])
        == expected
    )


def test_fleet_rows_reads_every_region_and_filters_on_the_scaling_prefix() -> (
    None
):
    base = {
        "InstanceType": "p5e.48xlarge",
        "State": {"Name": "running"},
        "Placement": {"AvailabilityZone": "us-east-2b"},
        "LaunchTime": datetime.now(UTC) - timedelta(hours=2.0),
    }
    boxes = [
        {
            **base,
            "InstanceId": i,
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
    rows = status.fleet_rows(
        regions=regions, client_factory=clients.__getitem__
    )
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
    row = {
        "lane": "glm-4.7",
        "region": "us-east-2",
        "instance_id": "i-abc",
        "state": "running",
        "instance_type": "p5e.48xlarge",
        "availability_zone": "us-east-2b",
        "age_hours": 3.5,
    }
    text = status.format_fleet_table([row])
    assert "glm-4.7" in text and "i-abc" in text and "p5e.48xlarge" in text
    assert status.format_fleet_table([]).strip() != ""


def test_shard_env_and_state_file(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = shards.ShardPlan(
        model="gemma-4-12b",
        count=3,
        force_rerun="1",
        types="g7.12xlarge",
        regions="us-east-2,us-west-2",
        request_timeout=10800,
    )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATEST")
    assert (
        shards.shard_env(plan, 1).items()
        >= {
            "INDUCTION_MODELS": "gemma-4-12b",
            "INDUCTION_SHARD": "1/3",
            "INDUCTION_FORCE_RERUN": "1",
            "EC2_EXPERIMENT_TAG": "induction-scaling",
            "EC2_INSTANCE_TYPES": "g7.12xlarge",
            "EC2_REQUEST_TIMEOUT_SECONDS": "10800",
            "AWS_ACCESS_KEY_ID": "AKIATEST",
        }.items()
    )
    solo = shards.ShardPlan(
        **{
            **dict(plan),
            "no_shard": True,
            "count": 1,
            "state_file": ".ec2_state_x.json",
            "force_rerun": "0-11",
        }
    )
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
    plan = shards.ShardPlan(**_SHARDS)
    driver, exc, _ = import_run_study(
        "induction_run_study_shard", shards.shard_env(plan, 2)
    )
    assert exc is None, exc
    driver.EXPERIMENT._apply_env()
    assert (
        os.environ["EC2_EXPERIMENT_TAG"]
        == "induction-scaling-gemma-4-12b-s2of3"
    )
    assert os.environ["EC2_STATE_FILE"] == str(shards.state_file_for(plan, 2))


def test_shard_tag_defaults_outside_the_fleet_teardown_blast_radius() -> None:
    plan = shards.ShardPlan(**_SHARDS)
    assert plan.tag == laneenv.STUDY.fleet.standalone_tag
    assert (
        plan.tag
        == load_study_config().fleet.standalone_tag
        == "induction-scaling"
    )
    # The derived tag, rather than the base tag, reaches the instance.
    assert not f"{plan.tag}-gemma-4-12b-s0of3".startswith(
        status.FLEET.tag_prefix
    )
    shards.refuse_fleet_prefix_tag(plan, allow=False)  # accepted: no raise
    assert "scaling-gemma-4-12b-s0of3".startswith(status.FLEET.tag_prefix)
    for bad in ("scaling", "scaling-gemma"):
        inside = shards.ShardPlan(**_SHARDS, tag=bad)
        with pytest.raises(SystemExit, match="blast radius"):
            shards.refuse_fleet_prefix_tag(inside, allow=False)
        shards.refuse_fleet_prefix_tag(inside, allow=True)
    shards.refuse_fleet_prefix_tag(
        shards.ShardPlan(**_SHARDS, tag="scalingful"), allow=False
    )


@pytest.mark.parametrize(
    "keys,message",
    [
        ({"tag": "scaling"}, "blast radius"),
        ({"allow_fleet_prefix": True}, "allow_fleet_prefix: Extra inputs"),
        ({"no_shard": True, "count": 1}, "no_shard requires"),
        ({"no_shard": True, "state_file": "x"}, "no_shard requires"),
        ({"only_shards": [0, 3]}, r"only_shards: \[3\] outside 0\.\.2"),
        ({"only_shards": []}, "only_shards: "),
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
    monkeypatch.setattr(
        shardruns,
        "find_adoptable",
        lambda pattern, env: (
            2**30 if env["INDUCTION_SHARD"] == "1/3" else None
        ),
    )  # a process that ends before the first poll
    (tmp_path / "gemma-4-12b-s1of3.log").write_text(
        "INDUCTION STUDY RUN COMPLETE\n"
    )
    monkeypatch.setattr(shards, "LOG_DIR", tmp_path)
    monkeypatch.setattr(shardruns.ShardRun, "shutdown", lambda self: None)
    assert (
        shards.main(
            [*_argv(tmp_path, **_SHARDS, tag="scaling"), "--allow-fleet-prefix"]
        )
        == 0
    )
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
        lambda self, *, gate: seen.append(
            (
                list(self.runs),
                self.state_path,
                gate,
                self.first_tiers,
                self.gated_tiers,
                self.gate_keys,
                self.check,
            )
        ),
    )
    argv = _argv(
        tmp_path,
        lanes=["glm-4.7", "gemma-4-e2b"],
        log_dir=str(tmp_path / "logs"),
    )
    assert fleet.main([*argv, *given]) == 0
    roster_order = [
        key for key in laneenv.LANES if key in ("glm-4.7", "gemma-4-e2b")
    ]
    # The supervisor gets only the selected lanes: one more would bill a box
    # nobody asked for.
    assert seen == [
        roster_order,
        (
            roster_order,
            tmp_path / "logs" / "fleet_state.json",
            gate,
            ("D", "A"),
            ("B", "C"),
            fleet.GATE_MODELS,
            fleet.check_cot,
        ),
    ]
    for bad in (
        {"lanes": ["glm-9"]},
        {"lanes": []},
        {"no_gate": True},
        {"dry_run": True},
    ):
        with pytest.raises(SystemExit, match=next(iter(bad))):
            fleet.main(_argv(tmp_path, **bad))
    assert len(seen) == 2


@pytest.mark.parametrize(
    "tail,counter,delays,verb,cap",
    [
        (
            "InsufficientInstanceCapacity",
            "reclaim_relaunches",
            [60, 120, 240, 480, 960] + [1800] * 7,
            "reclaimed",
            "MAX_RECLAIM_RELAUNCHES=12",
        ),
        (
            "KeyError: 'boom'",
            "crash_relaunches",
            [0, 0],
            "crashed",
            "MAX_CRASH_RELAUNCHES=2",
        ),
    ],
)
def test_each_verdict_has_its_own_schedule_and_cap(
    tail: str, counter: str, delays: list[int], verb: str, cap: str
) -> None:
    counters = SimpleNamespace(crash_relaunches=0, reclaim_relaunches=0)
    decisions = [
        policy.count_and_decide(counters, tail, True, 1)
        for _ in range(len(delays) + 1)
    ]
    assert [d.delay_seconds for d in decisions] == [*delays, None]
    assert f"-- relaunch 1/{len(delays)}" in decisions[0].reason
    assert (
        decisions[-1].reason
        == f"{verb} {len(delays) + 1} time(s) (last rc=1); exceeded {cap}"
    )
    assert vars(counters) == {
        "crash_relaunches": 0,
        "reclaim_relaunches": 0,
        counter: len(delays) + 1,
    }


def test_a_reclaim_backs_off_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    launches = _fake_launches(
        monkeypatch,
        rc=1,
        log_text=(
            "botocore ... InsufficientInstanceCapacity for "
            "p6-b200.48xlarge\n"
        ),
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    run = lanes.runs["glm-4.7"]
    lanes.seen = {"glm-4.7"}  # present: the verdict comes from the log tail
    lanes.launch(["glm-4.7"])
    delays = []
    for expected in range(1, policy.MAX_RECLAIM_RELAUNCHES + 2):
        lanes.step()
        if run.halted:
            break
        assert run.reclaim_relaunches == expected
        assert run.pending_relaunch_at is not None
        delays.append(run.pending_relaunch_at - clock.monotonic())
        before = len(launches)
        clock.jump(7200)  # a wall-clock step must not end the backoff
        clock.now += delays[-1] - 1
        lanes.step()
        assert len(launches) == before, "relaunched before the backoff elapsed"
        clock.now += 1
        lanes.step()
        assert len(launches) == before + 1 and run.pending_relaunch_at is None
    assert run.halted and str(policy.MAX_RECLAIM_RELAUNCHES) in run.halt_reason
    assert len(launches) == 1 + policy.MAX_RECLAIM_RELAUNCHES
    assert delays[:2] == [
        policy.RECLAIM_BACKOFF_BASE_SECONDS,
        2 * policy.RECLAIM_BACKOFF_BASE_SECONDS,
    ]
    assert max(delays) == policy.RECLAIM_BACKOFF_CAP_SECONDS


def test_an_empty_first_sweep_is_unknown_and_a_later_one_means_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    sweeps = iter(
        [
            [],
            RuntimeError("throttled"),
            [{"lane": "glm-4.7"}],
            RuntimeError("throttled"),
            [],
        ]
    )

    def fleet_rows() -> list[dict]:
        rows = next(sweeps)
        if isinstance(rows, Exception):
            raise rows
        return rows

    monkeypatch.setattr(status, "fleet_rows", fleet_rows)
    seen = []
    for _ in range(5):
        lanes.sweep()
        seen.append((lanes.seen, lanes.present("glm-4.7")))
    assert seen == [
        (None, True),
        (None, True),
        ({"glm-4.7"}, True),
        ({"glm-4.7"}, True),
        (set(), False),
    ]
    assert policy.classify_exit("", instance_present=False) == "reclaim"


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
    assert (
        "exceeds 2x budget" not in capsys.readouterr().out
    ), "a wall-clock step is not lane age"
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
    assert policy.classify_exit(tail, True) == "reclaim"
    assert len(tail.splitlines()) <= 40
    assert (
        len(tail) < log.stat().st_size // 4
    ), "the whole file is still being read"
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
    other = _lane_run(tmp_path, "ministral-3-3b")
    other.log.write_text("A" * 5000 + "\n")
    assert other.serve_healthy() is False
    other.log.write_text(_UP.format("ministral-3-3b") + "\n")
    assert (
        other.serve_healthy() is True
    ), "a replaced, shorter log must be read from its start"


def test_a_failed_family_gate_halts_the_never_launched_lanes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    launches, _ = _fake_fleet(monkeypatch, rc=1, log_text=_CRASH)
    lanes = _lane_fleet(
        tmp_path,
        "gemma-4-e2b",
        "nemotron-3-nano-4b",
        "ministral-3-3b",  # the gate lanes
        "qwen3.5-27b",
        "glm-4.7",
    )  # tiers B and D
    with caplog.at_level(logging.ERROR):  # must TERMINATE, not spin
        halted = lanes.run(gate=True)
    assert clock.slept
    assert (
        "qwen3.5-27b" not in launches
    ), "tier B must not launch behind a failed gate"
    assert set(launches) >= set(fleet.GATE_MODELS) | {"glm-4.7"}
    assert "FAMILY GATE FAILED" in caplog.text
    assert "never launched" in halted["qwen3.5-27b"]
    assert "qwen3.5-27b" in caplog.text and "never launched" in caplog.text
    assert "fleet finished with" in caplog.text
    state = json.loads((tmp_path / "fleet_state.json").read_text())
    assert state["lanes"]["qwen3.5-27b"]["halted"] is True
    # Every sweep was empty, which is unknown rather than gone: crashes stay
    # crashes.
    assert (
        halted["glm-4.7"]
        == "crashed 3 time(s) (last rc=1); exceeded MAX_CRASH_RELAUNCHES=2"
    )
    assert launches.count("glm-4.7") == 1 + policy.MAX_CRASH_RELAUNCHES == 3
    assert lanes.runs["glm-4.7"].reclaim_relaunches == 0


_SERVES = (0, _UP.format("m") + "\n")
_NOTHING_LEFT = (
    0,
    "no outstanding replicates\n",
)  # a clean exit that never served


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
    entry = _state_entry(
        reclaim_relaunches=1, pending_relaunch_at_epoch=clock.now - 5
    )
    (tmp_path / "fleet_state.json").write_text(
        json.dumps({"lanes": {"qwen3.5-27b": entry}})
    )
    gate = {
        "gemma-4-e2b": gemma,
        "nemotron-3-nano-4b": [others],
        "ministral-3-3b": [others],
    }
    launches, _ = _fake_fleet(monkeypatch, rc=0, scripts=gate)
    behind = ["qwen3.5-27b", "glm-4.5-air"]
    halted = _lane_fleet(tmp_path, *gate, *behind).run(gate=True)
    assert clock.slept
    assert [m for m in launches if m in behind] == (
        sorted(behind) if opens else []
    )
    if opens:
        assert not halted and set(launches[-2:]) == set(behind)
    else:
        assert all(
            halted[key].startswith("never launched: family gate failed")
            for key in behind
        )
        state = json.loads((tmp_path / "fleet_state.json").read_text())["lanes"]
        assert all(state[key]["halted"] for key in behind)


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
    monkeypatch.setattr(fleet, "build_results_store", store.build_store)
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
        lambda: SimpleNamespace(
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


def _shard_fleet(tmp_path: Path, **state: Any) -> tuple[Any, Any]:
    plan = shards.ShardPlan(
        model="m", count=1, types="g6e.12xlarge", regions="us-east-2"
    )
    shard = shardruns.ShardRun(
        job=shards.shard_job(plan, 0), log_dir=tmp_path, **state
    )
    return shard, sup.Supervisor(
        "run_shards", {shard.key: shard}, poll_seconds=30, stagger_seconds=5
    )


def test_a_shard_reclaim_is_capped_and_backed_off_like_a_fleet_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    launched_at = []
    launches = _fake_launches(
        monkeypatch,
        rc=1,
        log_text=(
            "ERROR:root:No spot capacity for any (instance type, region)\n"
        ),
    )
    real_launch = shardruns.ShardRun.launch
    monkeypatch.setattr(
        shardruns.ShardRun,
        "launch",
        lambda self: (launched_at.append(clock.now), real_launch(self)),
    )
    shard, supervisor = _shard_fleet(tmp_path)
    supervisor.launch([shard.key])
    assert "MAX_RECLAIM_RELAUNCHES" in supervisor.supervise()[shard.key]
    assert shard.halted
    assert shard.reclaim_relaunches == policy.MAX_RECLAIM_RELAUNCHES + 1
    assert len(launches) == 1 + policy.MAX_RECLAIM_RELAUNCHES
    # One 30 s poll finds the exit, then the backoff elapses.
    gaps = [
        later - earlier - 30
        for earlier, later in zip(launched_at, launched_at[1:])
    ]
    assert gaps == [60, 120, 240, 480, 960] + [1800] * 7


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
    monkeypatch.setattr(
        shardruns, "find_adoptable", lambda pattern, env: 2**30
    )  # no such process
    shard, supervisor = _shard_fleet(tmp_path)
    shard.log.write_text(log_text)
    assert shard.adopt()
    assert not supervisor.supervise()
    assert clock.slept
    assert shard.done and terminated == [shard]
    assert shard.crash_relaunches == len(launches) == relaunches
    assert (shard.adopted_pid is None) == bool(relaunches)


@pytest.mark.parametrize(
    "later,shard_verdict,lane_verdict",
    [
        ("\n" * 39, "reclaim", "reclaim"),
        ("\n" * 40 + "x", "reclaim", "crash"),  # a lane reads its last 40 lines
        (
            "\n" * 1972,
            "reclaim",
            "crash",
        ),  # a shard reads its last 2,000 characters
        ("\n" * 1973, "crash", "crash"),
        ("x" * 1973, "crash", "reclaim"),
    ],
    ids=[
        "40-lines",
        "41-lines",
        "2000-chars",
        "2001-chars",
        "2001-chars-1-line",
    ],
)
def test_how_far_back_a_reclaim_marker_counts(
    tmp_path: Path, later: str, shard_verdict: str, lane_verdict: str
) -> None:
    shard, supervisor = _shard_fleet(tmp_path)
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    for owner, run, verdict in [
        (supervisor, shard, shard_verdict),
        (lanes, lanes.runs["glm-4.7"], lane_verdict),
    ]:
        run.log.write_text("InsufficientInstanceCapacity" + later)
        run.proc = _proc(1)
        run.launch = lambda: None
        owner.step()
        assert (run.reclaim_relaunches, run.crash_relaunches) == (
            (1, 0) if verdict == "reclaim" else (0, 1)
        ), run.key


_RECLAIM = "botocore ... InsufficientInstanceCapacity for g6e.12xlarge\n"
_DONE = "INDUCTION STUDY RUN COMPLETE\n"


def _verdict(run: Any) -> str:
    return policy.classify_exit(run.exit_evidence(), instance_present=True)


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
    job = jobs.Job(
        key="any", command=(sys.executable, "-c", "print('x')"), env={}
    )
    run = sup.ChildRun(job=job, log_dir=tmp_path)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            run.launch()
            assert run.proc.wait(timeout=60) == 0
    assert run.log.read_text() == f"{run.separator}\nx\n" * 2
    assert "separator" not in caplog.text

    # On disk already when the child starts, not only when the log is closed.
    on_disk = []

    def popen(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        on_disk.append(run.log.read_text())
        return _proc(0)

    monkeypatch.setattr(subprocess, "Popen", popen)
    run.log.unlink()
    run.launch()
    assert on_disk == [f"{run.separator}\n"]


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_a_launch_that_cannot_log_the_separator_still_starts_the_child(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    job = jobs.Job(key="any", command=(sys.executable, "-c", "pass"), env={})
    run = sup.ChildRun(job=job, log_dir=tmp_path)
    # Every write to this log fails as on a full disk.
    run.log.symlink_to("/dev/full")
    with caplog.at_level(logging.WARNING):
        run.launch()
    assert run.proc.wait(timeout=60) == 0
    assert "any: no launch separator" in caplog.text


def test_a_separator_that_the_log_takes_only_in_part_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    job = jobs.Job(key="any", command=("unused",), env={})
    run = sup.ChildRun(job=job, log_dir=tmp_path)
    with caplog.at_level(logging.WARNING):
        run._mark_launch(SimpleNamespace(write=lambda line: len(line) - 1))
    assert "any: launch separator cut short" in caplog.text


def test_run_shards_launches_the_selected_shards_and_reports_a_halt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: SimpleNamespace
) -> None:
    calls = []

    def popen(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(
            (
                cmd,
                kwargs["env"]["INDUCTION_SHARD"],
                kwargs["cwd"],
                kwargs["start_new_session"],
            )
        )
        return _proc(1)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(shardruns, "find_adoptable", lambda pattern, env: None)
    monkeypatch.setattr(shards, "LOG_DIR", tmp_path)
    config = tmp_path / "config"
    config.mkdir()
    assert shards.main(_argv(config, **_SHARDS, only_shards=[2, 0, 2])) == 1
    assert clock.slept[0] == shardruns.LAUNCH_STAGGER_SECONDS
    python, driver = laneenv.lane_job(laneenv.LANES["gemma-4-12b"]).argv
    cmd = [python, "-u", driver]
    assert calls[:2] == [(cmd, f"{i}/3", str(REPO_ROOT), True) for i in (0, 2)]
    assert len(calls) == 2 * (1 + policy.MAX_CRASH_RELAUNCHES)
    assert sorted(p.name for p in tmp_path.glob("*.log")) == [
        "gemma-4-12b-s0of3.log",
        "gemma-4-12b-s2of3.log",
    ]


def test_the_dry_run_plan_renders_induction_and_shutdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert fleet.main(["--dry-run", *_argv(tmp_path, lanes=["glm-4.7"])]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "glm-4.7 (tier D" in out
    assert "EC2_EXPERIMENT_TAG=scaling-glm-4.7" in out
    assert "[induction] command:" in out
    assert "[shutdown] command (after a successful induction exit):" in out
    assert "WIRING preview only" in out


def test_the_dry_run_plan_names_the_credentials_and_hides_their_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    names = (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "HF_TOKEN",
    )
    for name in names:
        monkeypatch.setenv(name, f"marker-{name.lower()}")
    assert (
        fleet.main(
            ["--dry-run", *_argv(tmp_path, lanes=["glm-4.7", "gemma-4-e2b"])]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "marker-" not in out
    for name in names:
        assert out.count(f" {name}=<set, not shown>\n") == 2
        # The lane itself still gets the value.
        assert (
            laneenv.lane_job(laneenv.LANES["glm-4.7"]).env[name]
            == f"marker-{name.lower()}"
        )


def _state_entry(**changes: Any) -> dict[str, Any]:
    """One lane as the first supervisor version stored it."""
    return {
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


def test_a_resumed_supervisor_continues_with_the_persisted_counters(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    assert (
        _lane_fleet(tmp_path, "glm-4.7").load() == 0
    ), "no state file is a first run"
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
    assert [p.name for p in tmp_path.iterdir()] == [
        "fleet_state.json"
    ], "the temporary file must be gone"
    stored = json.loads((tmp_path / "fleet_state.json").read_text())["lanes"]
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


def test_the_first_state_file_format_still_loads(
    tmp_path: Path, clock: SimpleNamespace
) -> None:
    entry = _state_entry(
        reclaim_relaunches=4, pending_relaunch_at_epoch=1_000_600.0
    )
    (tmp_path / "fleet_state.json").write_text(
        json.dumps({"lanes": {"glm-4.7": entry}})
    )
    lanes = _lane_fleet(tmp_path, "glm-4.7")
    assert lanes.load() == 1
    run = lanes.runs["glm-4.7"]
    assert {name: getattr(run, name) for name in laneruns.PERSISTED} == {
        name: entry[name] for name in laneruns.PERSISTED
    }
    assert (
        run.lane_started_at + clock.origin,
        run.pending_relaunch_at + clock.origin,
    ) == (entry["lane_started_at_epoch"], entry["pending_relaunch_at_epoch"])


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
    entry = _state_entry(**state)
    (tmp_path / "fleet_state.json").write_text(
        json.dumps({"lanes": {"glm-4.7": entry}})
    )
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
    assert (
        lanes.runs["glm-4.7"].lane_started_at + clock.origin
        == entry["lane_started_at_epoch"]
    )


def test_a_lane_absent_from_the_state_file_starts_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _lane_fleet(tmp_path, "glm-4.7").save()
    resumed = _lane_fleet(tmp_path, "glm-4.7", "qwen3.5-27b")
    with caplog.at_level(logging.INFO):
        assert resumed.load() == 1
    assert resumed.runs["qwen3.5-27b"] == _lane_run(tmp_path, "qwen3.5-27b")
    assert (
        "qwen3.5-27b" in caplog.text
    ), "a lane starting clean must be reported"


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
    assert shutdowns == [
        (job.shutdown_command, job.env)
    ], "the shutdown must find the lane's own box"
    state = json.loads((tmp_path / "fleet_state.json").read_text())
    assert state["lanes"]["glm-4.7"]["done"] is True


def test_teardown_terminates_by_tag() -> None:
    rows = [
        {
            "region": "us-east-2",
            "instance_id": "i-ours",
            "lane": "glm-4.7",
            "experiment_tag": "scaling-glm-4.7",
        },
        {
            "region": "us-east-1",
            "instance_id": "i-theirs",
            "lane": "x",
            "experiment_tag": "induction-scaling-gemma-4-12b-s0of3",
        },
    ]
    clients = {
        r: FakeAws(replies={"terminate_instances": None})
        for r in ("us-east-1", "us-east-2")
    }
    terminated = teardown.terminate_fleet(
        rows, client_factory=clients.__getitem__
    )
    assert [r["instance_id"] for r in terminated] == ["i-ours"]
    assert clients["us-east-2"].calls == [
        ("terminate_instances", {"InstanceIds": ["i-ours"]})
    ]
    assert not clients["us-east-1"].calls


def test_the_status_and_teardown_commands_build_an_ec2_client_per_region(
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
    assert (
        status_cli.main([]) == 0
        and capsys.readouterr().out.count("i-ours") == len(regions) > 1
    )
    assert teardown_cli.main(["--terminate", "--yes"]) == 0
    assert f"Terminated {len(regions)} instance(s)" in capsys.readouterr().out
    # Listed by status, listed again by teardown, then terminated in each row's
    # own region.
    assert aws.sent("fresh_client") == [
        {"service": "ec2", "region": r} for r in regions * 3
    ]
    assert aws.sent("terminate_instances") == [
        {"InstanceIds": ["i-ours"]}
    ] * len(regions)


def test_status_and_teardown_scripts_act_through_provider_only_when_told_to(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {
        "region": "us-east-2",
        "instance_id": "i-ours",
        "lane": "glm-4.7",
        "instance_type": "p5e.48xlarge",
        "availability_zone": "us-east-2b",
        "state": "running",
        "age_hours": 3.5,
        "experiment_tag": "scaling-glm-4.7",
    }
    ec2_client = FakeAws(replies={"terminate_instances": None})
    monkeypatch.setattr(status, "fleet_rows", lambda: [row])
    monkeypatch.setattr(status._aws, "ec2_client", lambda region: ec2_client)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    configs = SCRIPTS / "fleet" / "configs"
    assert (
        status_cli.main([])
        == status_cli.main([str(configs / "status.yaml"), "fleet"])
        == 0
    )
    assert capsys.readouterr().out.count("i-ours") == 2
    assert teardown_cli.main([str(configs / "teardown.yaml"), "fleet"]) == 0
    assert teardown_cli.main(["--yes"]) == teardown_cli.main([]) == 0
    assert teardown_cli.main(["--terminate"]) == 1
    for argv in (["--terminat"], ["--terminate", "--yes", "glm-4.7"]):
        with pytest.raises(SystemExit):
            teardown_cli.main(argv)
    assert "Terminated" not in capsys.readouterr().out and not ec2_client.calls
    assert teardown_cli.main(["--terminate", "--yes"]) == 0
    assert "Terminated 1 instance(s)" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _prompt: "Y")
    assert teardown_cli.main(["--terminate"]) == 0
    assert (
        ec2_client.calls
        == [("terminate_instances", {"InstanceIds": ["i-ours"]})] * 2
    )


@pytest.mark.parametrize(
    "environ,found",
    [
        ({"INDUCTION_MODELS": "m", "INDUCTION_SHARD": "0/2"}, True),
        ({"INDUCTION_MODELS": "m", "INDUCTION_SHARD": "1/2"}, False),
        ({"INDUCTION_MODELS": "m"}, False),
        ({"INDUCTION_MODELS": "other", "INDUCTION_SHARD": "0/2"}, False),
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
                shardruns,
                "subprocess",
                SimpleNamespace(
                    run=lambda cmd, **_k: asked.append(cmd)
                    or SimpleNamespace(stdout=f"{proc.pid}\n")
                ),
            )
            job = shards.shard_job(
                shards.ShardPlan(**_SHARDS | {"model": "m", "count": 2}), 0
            )
            solo = shards.shard_job(
                shards.ShardPlan(
                    **_SHARDS
                    | {
                        "model": "m",
                        "count": 1,
                        "no_shard": True,
                        "state_file": "x",
                    }
                ),
                0,
            )
            matches = [
                shardruns.find_adoptable(j.process_pattern, j.process_env)
                == proc.pid
                for j in (job, solo)
            ]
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
    plan = shards.ShardPlan(model="m", count=1, types="t", regions="r")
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
    job = laneenv.lane_job(laneenv.LANES["glm-4.7"])
    monkeypatch.setenv("INDUCTION_STATE_FILE", job.env["INDUCTION_STATE_FILE"])
    monkeypatch.setenv("EC2_STATE_FILE", "overwritten by the snippet")
    python, flag, snippet = job.shutdown_command
    assert (python, flag) == (str(jobs.VENV_PYTHON), "-c")
    script = tmp_path / "snippet.py"
    script.write_text(snippet, encoding="utf-8")
    runpy.run_path(str(script), run_name="__main__")
    assert seen == [str(REPO_ROOT / ".ec2_state_scaling_glm-4.7.json")]
