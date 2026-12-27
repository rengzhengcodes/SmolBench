"""Offline tests for hosting/lifecycle.py.

They cover its provisioning helpers, server_config and live probes.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import gzip
import inspect
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
import requests
from botocore.exceptions import ClientError, WaiterError

from smolbench.hosting.payloads import pack_user_data
from smolbench.hosting import lifecycle as ec2
from smolbench.serving import ec2 as client, provider
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests.fakes import FakeAws, client_error, raiser

_SPOT = {
    "SpotInstanceType": "one-time",
    "InstanceInterruptionBehavior": "terminate",
}
_BLOCK = {"MarketType": "capacity-block"}
_TARGET = {"CapacityReservationTarget": {"CapacityReservationId": "cr-0abc"}}
_IMO, _CRS = "InstanceMarketOptions", "CapacityReservationSpecification"
_SHUTDOWN = "InstanceInitiatedShutdownBehavior"
_SCRIPT = "#!/bin/bash\necho hi\n"


_RESOURCES = ec2._RegionResources(
    subnets=[("subnet-abc123", "us-east-2c")],
    ami="ami-0123456789abcdef0",
    root_device="/dev/sda1",
    group_id="sg-def456",
)


def _base_kwargs(**overrides):
    kwargs = dict(
        resources=_RESOURCES,
        instance_type="p5e.48xlarge",
        subnet_id="subnet-abc123",
        volume_gb=300,
        user_data=_SCRIPT.encode(),
        iam_profile=None,
    )
    return ec2._run_instances_kwargs(**(kwargs | overrides))


def test_run_instances_kwargs_matches_pinned_shape(monkeypatch):
    for name, value in (("EC2_MARKET", "spot"), ("EC2_KEY_NAME", "")):
        monkeypatch.setattr(
            ec2, name, value
        )  # import-time globals: never read the ambient env
    tag = ec2.experiment_tag()
    pinned = {
        "ImageId": "ami-0123456789abcdef0",
        "InstanceType": "p5e.48xlarge",
        "MinCount": 1,
        "MaxCount": 1,
        _IMO: {"MarketType": "spot", "SpotOptions": _SPOT},
        _SHUTDOWN: "terminate",
        "NetworkInterfaces": [
            {
                "DeviceIndex": 0,
                "SubnetId": "subnet-abc123",
                "Groups": ["sg-def456"],
                "AssociatePublicIpAddress": True,
                "DeleteOnTermination": True,
            }
        ],
        "BlockDeviceMappings": [
            {
                "DeviceName": "/dev/sda1",
                "Ebs": {
                    "VolumeSize": 300,
                    "VolumeType": "gp3",
                    "DeleteOnTermination": True,
                    "Throughput": ec2.EC2_ROOT_VOLUME_THROUGHPUT,
                    "Iops": ec2.EC2_ROOT_VOLUME_IOPS,
                },
            }
        ],
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "smolbench:experiment", "Value": tag},
                    {"Key": "Name", "Value": f"smolbench-{tag}"},
                ],
            }
        ],
        "UserData": _SCRIPT.encode(),
    }
    assert _base_kwargs() == pinned
    spot = _base_kwargs(max_price="12.34")
    # No MarketType="on-demand" exists: absence is how the API expresses it.
    monkeypatch.setattr(ec2, "EC2_MARKET", "on-demand")
    on_demand = _base_kwargs(max_price="12.34")
    assert on_demand == {k: v for k, v in pinned.items() if k != _IMO}
    assert on_demand == {k: v for k, v in spot.items() if k != _IMO}


@pytest.mark.parametrize(
    "market,overrides,expected",
    [
        (
            "spot",
            {"iam_profile": "role"},
            {"KeyName": "k", "IamInstanceProfile": {"Name": "role"}},
        ),
        (
            "spot",
            {"capacity_reservation_id": "cr-0abc"},
            {
                _IMO: _BLOCK,
                _CRS: _TARGET,
                _SHUTDOWN: "terminate",
                "MinCount": 1,
                "MaxCount": 1,
            },
        ),
        (
            "spot",
            {"max_price": "25.19"},
            {
                _IMO: {
                    "MarketType": "spot",
                    "SpotOptions": dict(_SPOT, MaxPrice="25.19"),
                }
            },
        ),
        (
            "spot",
            {"capacity_reservation_id": "cr-0abc", "max_price": "25.19"},
            {_IMO: _BLOCK},
        ),
        (
            "on-demand",
            {"capacity_reservation_id": "cr-0abc"},
            {_IMO: _BLOCK, _CRS: _TARGET},
        ),
    ],
)
def test_run_instances_kwargs_variants(
    monkeypatch, market, overrides, expected
):
    monkeypatch.setattr(ec2, "EC2_MARKET", market)
    monkeypatch.setattr(ec2, "EC2_KEY_NAME", "k")
    kwargs = _base_kwargs(**overrides)
    assert {k: kwargs[k] for k in expected} == expected


def test_experiment_tag_reads_the_environment_at_call_time(monkeypatch):
    for tag in ("first-tag", "second-tag"):
        monkeypatch.setenv("EC2_EXPERIMENT_TAG", tag)
        assert ec2.experiment_tag() == tag


_GROUP = {"SecurityGroups": [{"GroupId": "sg-1"}]}


def _launch_replies(az):
    """What a launch asks AWS, in a region whose default VPC has one subnet.

    The subnet is in ``az``.
    """
    return {
        "describe_capacity_reservations": {
            "CapacityReservations": [
                {
                    "State": "active",
                    "InstanceType": "p5.48xlarge",
                    "AvailabilityZone": "us-east-2b",
                }
            ]
        },
        "describe_vpcs": {"Vpcs": [{"VpcId": "vpc-1"}]},
        "describe_subnets": {
            "Subnets": [{"SubnetId": "subnet-1", "AvailabilityZone": az}]
        },
        "get_parameter": {"Parameter": {"Value": "ami-1"}},
        "describe_images": {"Images": [{"RootDeviceName": "/dev/sda1"}]},
        "describe_security_groups": _GROUP,
        "authorize_security_group_ingress": None,
        "run_instances": {"Instances": [{"InstanceId": "i-new"}]},
        "describe_instances": {"Reservations": [{"Instances": [_RUNNING]}]},
    }


@pytest.fixture(name="block_launch")
def fixture_block_launch(fake_s3, monkeypatch, tmp_path):
    """Launch into capacity block cr-0abc, in us-east-2b.

    The one agent call is stubbed.
    """
    del fake_s3  # Unused: requested so that every AWS call reaches the fake.
    env = {
        "EC2_CAPACITY_RESERVATION": "cr-0abc",
        "EC2_CAPACITY_RESERVATION_REGION": "us-east-2",
        "EC2_STATE_FILE": str(tmp_path / "state.json"),
        "HF_TOKEN": "hf-stub",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "")
    monkeypatch.setattr(ec2, "_wait_agent", lambda state: None)
    return lambda: ec2._launch_fresh(
        ("g6.xlarge",), ("us-west-2",), 300, 30, 1440, "203.0.113.7"
    )


def test_a_capacity_block_launch_fits_the_block_and_packs_its_user_data(
    fake_s3, block_launch
):
    fake_s3.replies.update(_launch_replies("us-east-2b"))
    state = block_launch()
    (request,) = fake_s3.sent("run_instances")
    assert (
        request["InstanceType"] == "p5.48xlarge"
        and request[_IMO] == _BLOCK
        and request[_CRS] == _TARGET
    )
    assert request["NetworkInterfaces"][0]["SubnetId"] == "subnet-1"
    assert request["ImageId"] == "ami-1" and request["NetworkInterfaces"][0][
        "Groups"
    ] == ["sg-1"]
    # The raw render exceeds EC2's 16 KB cap, so the compression is
    # load-bearing.
    assert (
        request["UserData"][:2] == b"\x1f\x8b"
        and len(request["UserData"]) < 16384
    )
    script = gzip.decompress(request["UserData"]).decode()
    assert (
        len(script) > 16384
        and state["control_token"] in script
        and state["vllm_api_key"] in script
    )
    assert ec2._load_state() == state
    assert (
        state["instance_id"] == "i-new"
        and state["capacity_reservation_id"] == "cr-0abc"
    )
    assert (state["region"], state["availability_zone"]) == (
        "us-east-2",
        "us-east-2b",
    )
    assert {kw["region"] for kw in fake_s3.sent("fresh_client")} == {
        "us-east-2"
    }  # no Spot hunt


def test_a_launch_with_a_weights_cache_prepares_its_bucket_and_profile(
    fake_s3, block_launch, monkeypatch
):
    fake_s3.replies.update(_launch_replies("us-east-2b"), head_bucket=None)
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "s3://cache-bucket/hf")
    monkeypatch.setattr(ec2, "EC2_S3_CACHE_REGION", "us-west-2")
    profiles = []
    monkeypatch.setattr(
        ec2._aws,
        "ensure_instance_profile",
        lambda *a: profiles.append(a) or "the-profile",
    )
    state = block_launch()
    assert fake_s3.sent("head_bucket") == [{"Bucket": "cache-bucket"}]
    assert {"service": "s3", "region": "us-west-2"} in fake_s3.sent(
        "fresh_client"
    )
    assert profiles == [(ec2.EC2_INSTANCE_ROLE_NAME, "cache-bucket", 12)]
    (request,) = fake_s3.sent("run_instances")
    assert (
        request["IamInstanceProfile"] == {"Name": "the-profile"}
        and state["s3_cache"] == "s3://cache-bucket/hf"
    )
    assert (
        "S3_CACHE_URI=s3://cache-bucket/hf\n"
        in gzip.decompress(request["UserData"]).decode()
    )


def test_a_block_without_a_subnet_fails_before_anything_is_looked_up_or_created(
    fake_s3, block_launch
):
    fake_s3.replies.update(
        _launch_replies("us-east-2a")
    )  # the region has a subnet, the block's AZ none
    with pytest.raises(
        RuntimeError,
        match=(
            "^no default-VPC subnet in us-east-2b"
            " for capacity block cr-0abc$"
        ),
    ):
        block_launch()
    asked = [name for name, _ in fake_s3.calls if name != "fresh_client"]
    assert asked == [
        "describe_capacity_reservations",
        "describe_vpcs",
        "describe_subnets",
    ]


def test_a_block_that_is_not_active_yet_reads_as_a_capacity_error(
    fake_s3, block_launch
):
    """The supervisor retries on this wording.

    It does so at its slow no-capacity cadence.
    """
    replies = _launch_replies("us-east-2b")
    replies["describe_capacity_reservations"]["CapacityReservations"][0][
        "State"
    ] = "scheduled"
    fake_s3.replies.update(replies)
    with pytest.raises(
        RuntimeError,
        match=(
            "^InsufficientInstanceCapacity"
            " .capacity block cr-0abc is 'scheduled'"
        ),
    ):
        block_launch()
    assert not fake_s3.sent("run_instances")


@pytest.mark.parametrize("visible", [True, False])
def test_a_security_group_lost_to_a_racing_run_is_found_again_or_fails(
    fake_s3, visible
):
    """The racer's group may not be visible yet.

    ``None`` must never reach the ingress call.
    """
    listings = iter(
        [{"SecurityGroups": []}, _GROUP if visible else {"SecurityGroups": []}]
    )
    fake_s3.replies.update(
        describe_security_groups=lambda **_kw: next(listings),
        authorize_security_group_ingress=None,
        create_security_group=client_error(
            "InvalidGroup.Duplicate", "CreateSecurityGroup"
        ),
    )
    with (
        nullcontext()
        if visible
        else pytest.raises(ClientError, match="InvalidGroup.Duplicate")
    ):
        assert (
            ec2._ensure_security_group("us-east-2", "vpc-1", "203.0.113.7")
            == "sg-1"
        )
    ingress = [
        (kw["GroupId"], kw["IpPermissions"][0]["FromPort"])
        for kw in fake_s3.sent("authorize_security_group_ingress")
    ]
    assert ingress == ([("sg-1", 8000), ("sg-1", 9000)] if visible else [])


def test_decode_user_data_round_trips():
    assert ec2._decode_user_data(pack_user_data(_SCRIPT)) == _SCRIPT
    assert ec2._decode_user_data(_SCRIPT.encode()) == _SCRIPT
    with pytest.raises(UnicodeDecodeError):
        ec2._decode_user_data(b"\xff\xfe\x00\x01not-gzip-not-utf8")


_LIVE = {
    "InstanceId": "i-live",
    "State": {"Name": "running"},
    "PublicIpAddress": "1.2.3.4",
}
_BOX = {
    "instance_id": "i-live",
    "region": "us-west-2",
    "instance_type": "p5.48xlarge",
    "security_group_id": "sg-1",
    "public_ip": "9.9.9.9",
}
_IN_BLOCK = _BOX | {"capacity_reservation_id": "cr-block1"}
_ADOPTED, _FRESH = object(), {"instance_id": "i-fresh"}
_DEAD = _LIVE | {"State": {"Name": "terminated"}}


@pytest.mark.parametrize(
    "reservation,saved,described,recovered,expected,replaced",
    [
        (None, _BOX, _LIVE, None, _ADOPTED, 0),
        (
            None,
            _BOX,
            _DEAD,
            _BOX,
            _ADOPTED,
            0,
        ),  # stale state file, live tagged box
        (None, _BOX, _DEAD, None, _FRESH, 0),
        ("cr-block1", _IN_BLOCK, _LIVE, None, _ADOPTED, 0),
        ("cr-block1", _BOX, _LIVE, None, _FRESH, 1),
        ("cr-block1", None, None, _BOX, _FRESH, 1),
    ],
)
def test_provision_reuses_a_live_box_and_obeys_a_reservation(
    monkeypatch, reservation, saved, described, recovered, expected, replaced
):
    """A reservation reuses only in-block boxes.

    Without a reservation, any live box is reused.
    """
    monkeypatch.delenv("EC2_CAPACITY_RESERVATION", raising=False)
    if reservation:
        monkeypatch.setenv("EC2_CAPACITY_RESERVATION", reservation)
    waits, launched, written, ingress = [], [], [], []
    fresh = inspect.signature(ec2._launch_fresh)
    stubs = {
        "_my_public_ip": lambda: "203.0.113.7",
        "_load_state": lambda: saved and dict(saved),
        "_describe_instance": lambda region, iid: described,
        "_find_tagged_instance": lambda: recovered and ("us-west-2", _LIVE),
        "_recover_state_from_instance": lambda region, instance: dict(
            recovered
        ),
        "_authorize_ingress": lambda *a: ingress.append(a),
        "_save_state": written.append,
        "_clear_state": lambda: None,
        "_wait_agent": lambda state: None,
        "shutdown_instance": lambda wait=True: waits.append(wait),
        "_launch_fresh": lambda *a, **k: launched.append(
            fresh.bind(*a, **k).arguments
        )
        or dict(_FRESH),
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(ec2, name, stub)
    state = ec2.provision_spot_instance()
    assert waits == [False] * replaced  # must not block on p5-class teardown
    assert launched == [
        {
            "instance_types": tuple(ec2.EC2_INSTANCE_TYPES),
            "regions": tuple(ec2.EC2_REGIONS),
            "volume_gb": ec2.EC2_ROOT_VOLUME_GB,
            "idle_timeout_min": ec2.EC2_IDLE_TIMEOUT_MIN,
            "max_lifetime_min": ec2.EC2_MAX_LIFETIME_MIN,
            "my_ip": "203.0.113.7",
        }
    ] * (expected is _FRESH)
    if expected is _ADOPTED:
        assert (
            state
            == (recovered or saved) | {"public_ip": "1.2.3.4"}
            == written[-1]
        )
        assert ingress == [("us-west-2", "sg-1", "203.0.113.7")]
    else:
        assert state == _FRESH


def test_an_unreadable_tagged_box_is_never_relaunched_over(monkeypatch):
    monkeypatch.setattr(ec2, "_load_state", lambda: None)
    monkeypatch.setattr(
        ec2, "_find_tagged_instance", lambda: ("us-west-2", _LIVE)
    )
    monkeypatch.setattr(
        ec2, "_recover_state_from_instance", lambda region, instance: None
    )
    with pytest.raises(RuntimeError, match="shutdown_instance"):
        ec2._adopt_existing("203.0.113.7")


def test_shutdown_instance_survives_waiter_timeout(monkeypatch):
    """An expired waiter must not raise.

    The reason: TerminateInstances already succeeded.
    """
    expired = SimpleNamespace(
        wait=raiser(WaiterError("InstanceTerminated", "expired", {}))
    )
    terminated, cleared = [], []

    # boto3 fixes the keyword name InstanceIds.
    def terminate_instances(InstanceIds):  # pylint: disable=invalid-name
        terminated.append(InstanceIds)

    ec2_client = SimpleNamespace(
        terminate_instances=terminate_instances,
        get_waiter=lambda name: expired,
    )
    monkeypatch.setattr(
        ec2,
        "_load_state",
        lambda: {"instance_id": "i-slow", "region": "us-west-2"},
    )
    monkeypatch.setattr(ec2, "_agent", lambda *a, **k: {})
    monkeypatch.setattr(ec2._aws, "ec2_client", lambda region: ec2_client)
    monkeypatch.setattr(
        ec2,
        "_clear_state",
        lambda instance_id=None: cleared.append(instance_id),
    )
    ec2.shutdown_instance(wait=True)
    assert terminated == [["i-slow"]]
    assert cleared == ["i-slow"]  # cleared as the owner of i-slow, not blindly


def test_spot_price_map(monkeypatch):
    """Newest observation per (type, AZ) wins.

    A client failure degrades to price-blind.
    """
    rows = [
        {
            "InstanceType": "p5.48xlarge",
            "AvailabilityZone": az,
            "SpotPrice": price,
        }
        for az, price in [
            ("us-east-1a", "20.00"),
            ("us-east-1a", "99.00"),
            ("us-east-1b", "21.50"),
        ]
    ]
    aws = FakeAws(
        replies={"describe_spot_price_history": {"SpotPriceHistory": rows}}
    )
    monkeypatch.setattr(ec2._aws, "ec2_client", lambda region: aws)
    assert ec2._spot_price_map("us-east-1", ["p5.48xlarge"]) == {
        ("p5.48xlarge", "us-east-1a"): 20.00,
        ("p5.48xlarge", "us-east-1b"): 21.50,
    }
    monkeypatch.setattr(
        ec2._aws, "ec2_client", raiser(RuntimeError("no credentials"))
    )
    # An empty dict exactly: ``None`` would also be falsy.
    prices = ec2._spot_price_map("us-east-1", ["p5.48xlarge"])
    assert isinstance(prices, dict) and not prices


_RUNNING = {"State": {"Name": "running"}, "PublicIpAddress": "1.2.3.4"}
_LIMIT = ec2._ABSENT_STREAK_LIMIT


@pytest.mark.parametrize(
    "described,expected",
    [(None, "absent"), ({}, "absent"), (_RUNNING, "running")],
)
def test_instance_state(monkeypatch, described, expected):
    monkeypatch.setattr(
        ec2, "_describe_instance", lambda region, iid: described
    )
    assert ec2._instance_state("eu-west-1", "i-abc") == expected


# DescribeInstances is eventually consistent: only a sustained absent streak or
# a death state aborts.
@pytest.mark.parametrize(
    "polls,expected_ip,polls_used",
    [
        ([None] * (_LIMIT - 1) + [_RUNNING], "1.2.3.4", _LIMIT),
        ([None] * (_LIMIT + 5), None, _LIMIT),
        ([{"State": {"Name": "terminated"}}] * 5, None, 1),
    ],
)
def test_wait_public_ip(monkeypatch, polls, expected_ip, polls_used):
    monkeypatch.setattr(ec2._aws.time, "sleep", lambda s: None)
    seen, remaining = [], iter(polls)
    monkeypatch.setattr(
        ec2,
        "_describe_instance",
        lambda region, iid: seen.append(iid) or next(remaining),
    )
    with nullcontext() if expected_ip else pytest.raises(RuntimeError):
        assert ec2._wait_public_ip("us-east-2", "i-abc") == expected_ip
    assert len(seen) == polls_used


@pytest.mark.parametrize(
    "wait,args,words",
    [
        (ec2._wait_public_ip, ("us-east-2", "i-1"), "i-1 got no public IP in"),
        (ec2._wait_agent, ({"public_ip": "1.2.3.4"},), "1.2.3.4:9000 not answ"),
        (
            ec2._wait_model_ready,
            ({}, "m"),
            r"min \(container=running\); .*\nLOG",
        ),
    ],
)
def test_a_wait_that_runs_out_says_what_it_waited_for(
    monkeypatch, wait, args, words
):
    clock = iter([0.0, 1e9])
    monkeypatch.setattr(
        ec2._aws, "time", SimpleNamespace(time=lambda: next(clock), sleep=None)
    )
    monkeypatch.setattr(ec2, "_describe_instance", lambda *_a: {})
    status = {"container": "running", "log_tail": "LOG"}
    monkeypatch.setattr(ec2, "_probe_status", lambda *_a, **_k: status)
    if wait is ec2._wait_agent:
        monkeypatch.setattr(ec2, "_probe_status", raiser(RuntimeError("down")))
    with pytest.raises(TimeoutError, match=words):
        wait(*args)


@pytest.mark.parametrize(
    "error,retries,failures,sleeps",
    [
        (requests.exceptions.ConnectionError, 4, 2, [15, 15]),  # then answers
        (requests.exceptions.ConnectionError, 2, 9, [15, 15]),  # runs out
        (requests.exceptions.ConnectionError, 0, 9, []),
        (requests.exceptions.ReadTimeout, 4, 9, []),  # connected: no retry
    ],
)
def test_agent_retries_only_a_lost_connection(
    monkeypatch, error, retries, failures, sleeps
):
    raised, slept = [], []

    def request(*_args, **_kwargs):
        if len(raised) < failures:
            raised.append(error("lost"))
            raise raised[-1]
        return SimpleNamespace(ok=True, json=lambda: {"healthy": True})

    monkeypatch.setattr(ec2.requests, "request", request)
    monkeypatch.setattr(ec2.time, "sleep", slept.append)
    state = {"public_ip": "1.2.3.4", "control_token": "t"}

    if failures <= retries:
        reply = ec2._agent(state, "GET", "/status", connect_retries=retries)
        assert reply == {"healthy": True}
    else:
        with pytest.raises(error) as excinfo:
            ec2._agent(state, "GET", "/status", connect_retries=retries)
        assert excinfo.value is raised[-1]
    assert slept == sleeps
    assert len(raised) == min(failures, len(sleeps) + 1)


_VER = "0.27.2rc1.dev122+g8efa13b70"
_CACHE = ['vllm:cache_config_info{num_gpu_blocks="12345"} 1.0']
_DIGEST = "vllm/vllm-openai@sha256:cec2df507519abc"
_FP = {"image_repo_digests": [_DIGEST], "weights_digest": "abc123def456"}
_SERVED_AT = "2026-08-18T00:00:00+00:00"
_LAST_SERVE = {
    "model": "ministral-3-14b",
    "tp": 4,
    "max_model_len": 131072,
    "vllm_args": ["--seed", "0"],
    "image": "vllm/vllm-openai@sha256:deadbeef",
    "served_at": _SERVED_AT,
}
_STATE = {
    "instance_type": "g7.24xlarge",
    "region": "us-east-2",
    "availability_zone": "us-east-2c",
    "instance_id": "i-abc123",
    "public_ip": "203.0.113.10",
    "vllm_api_key": "vk-stub-secret",
    "control_token": "ct-stub-secret",
    "last_serve": _LAST_SERVE,
}
_HAPPY = dict(
    instance_type="g7.24xlarge",
    gpu="4x RTX PRO 4500 32GB",
    instance_id="i-abc123",
    region="us-east-2",
    availability_zone="us-east-2c",
    tp=4,
    max_model_len=131072,
    served_at=_SERVED_AT,
    hf_model_id=EC2_DEPLOY_SPECS["ministral-3-14b"]["hf_model_id"],
    vllm_args=["--seed", "0"],
    vllm_image=ec2.EC2_VLLM_IMAGE,
    vllm_image_digest=_DIGEST,
    vllm_version=_VER,
    vllm_cache_config=_CACHE,
    agent_fingerprint=_FP,
    attention_backend_log=["INFO backend."],
    max_parallel_requests=3,
    stream=True,
)
# No box: box-derived fields are blank, but the env-only client config survives.
_NO_BOX = dict.fromkeys(
    "instance_type gpu vllm_args max_model_len served_at vllm_version "
    "vllm_cache_config agent_fingerprint vllm_image_digest".split()
)
_NO_BOX.update(max_parallel_requests=8, stream=False)
# Another model is served: last_serve fields are not attributed to this
# one; live probes survive.
_MISMATCH = {
    "vllm_args": None,
    "max_model_len": None,
    "served_at": None,
    "vllm_version": _VER,
    "agent_fingerprint": _FP,
}
_OTHER_STATE = _STATE | {"last_serve": _LAST_SERVE | {"model": "gemma-4-12b"}}
_RAISE = object()


@pytest.mark.parametrize(
    "state,model,env,expected",
    [
        (
            _STATE,
            "ministral-3-14b",
            {"EC2_MAX_PARALLEL_REQUESTS": "3", "EC2_STREAM_COMPLETIONS": "1"},
            _HAPPY,
        ),
        (
            _RAISE,
            "ministral-3-14b",
            {},
            None,
        ),  # no snapshot could be built at all
        (None, "gemma-4-12b", {}, _NO_BOX),
        (_OTHER_STATE, "ministral-3-14b", {}, _MISMATCH),
        # env_flag rejects "maybe", which must degrade only the stream field.
        (
            _STATE,
            "ministral-3-14b",
            {"EC2_STREAM_COMPLETIONS": "maybe"},
            {
                "stream": None,
                "vllm_args": ["--seed", "0"],
                "vllm_version": _VER,
            },
        ),
    ],
)
def test_server_config(monkeypatch, state, model, env, expected):
    for name in ("EC2_MAX_PARALLEL_REQUESTS", "EC2_STREAM_COMPLETIONS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    load = (
        raiser(RuntimeError("corrupt state"))
        if state is _RAISE
        else lambda: state
    )
    monkeypatch.setattr(ec2, "_load_state", load)
    version, cache, agent = [], [], []
    monkeypatch.setattr(
        ec2, "_fetch_vllm_version", lambda *a: version.append(a) or _VER
    )
    monkeypatch.setattr(
        ec2, "_fetch_vllm_cache_config", lambda *a: cache.append(a) or _CACHE
    )
    monkeypatch.setattr(
        ec2,
        "_fetch_agent_fingerprint",
        lambda *a: agent.append(a) or (_FP, ["INFO backend."]),
    )
    cfg = provider.server_config(model)
    if expected is None:
        assert cfg is None
        return
    assert {k: cfg[k] for k in expected} == expected
    assert set(cfg) == set(
        _HAPPY
    )  # readers rely on the full schema being present
    probed = [] if state is None else [("203.0.113.10", "vk-stub-secret")]
    assert (version, cache, len(agent)) == (probed, probed, len(probed))


_IDLE = "vllm:num_requests_running{} 0.0\n"
_METRICS = f"# HELP vllm:cache_config_info info\n{_CACHE[0]}\n{_IDLE}"


@pytest.mark.parametrize(
    "probe,resp,expected",
    [
        (
            "_fetch_vllm_version",
            SimpleNamespace(ok=True, json=lambda: {"version": _VER}),
            _VER,
        ),
        ("_fetch_vllm_version", SimpleNamespace(ok=False), None),
        (
            "_fetch_vllm_version",
            ec2.requests.exceptions.ConnectionError("dead box"),
            None,
        ),
        (
            "_fetch_vllm_cache_config",
            SimpleNamespace(ok=True, text=_METRICS),
            _CACHE,
        ),
        (
            "_fetch_vllm_cache_config",
            SimpleNamespace(ok=True, text=_IDLE),
            None,
        ),
    ],
)
def test_fetch_vllm_probes(monkeypatch, probe, resp, expected):
    """Both probes return their payload.

    Both degrade to None, never raising.
    """
    get = (
        raiser(resp)
        if isinstance(resp, Exception)
        else lambda url, headers, timeout: resp
    )
    monkeypatch.setattr(ec2.requests, "get", get)
    assert getattr(ec2, probe)("203.0.113.10", "vk") == expected


_PRINT = {"nvidia_smi": "stub"}
_BACKEND = "INFO Using Flash Attention backend on V1 engine."


@pytest.mark.parametrize(
    "status,expected",
    [
        (
            {"healthy": True, "fingerprint": _PRINT},
            (_PRINT, None),
        ),  # no log_tail in this status
        (
            {
                "fingerprint": _PRINT,
                "log_tail": f"INFO boot\n{_BACKEND}\nINFO ready",
            },
            (_PRINT, [_BACKEND]),
        ),
        (RuntimeError("agent unreachable"), (None, None)),
    ],
)
def test_fetch_agent_fingerprint(monkeypatch, status, expected):
    agent = (
        raiser(status)
        if isinstance(status, Exception)
        else lambda *a, **kw: status
    )
    monkeypatch.setattr(ec2, "_agent", agent)
    assert ec2._fetch_agent_fingerprint(_STATE) == expected


def test_serve_model_records_the_launched_argv_in_last_serve(
    monkeypatch, tmp_path
):
    model, posted = "ministral-3-14b", []
    monkeypatch.setenv("EC2_STATE_FILE", str(tmp_path / "state.json"))
    ec2._save_state(
        {k: v for k, v in _STATE.items() if k != "last_serve"}
        | {"instance_type": "g7.12xlarge"}
    )

    def fake_agent(state, method, path, payload=None, **_kw):
        del state, payload  # Unused: the signature mirrors lifecycle._agent.
        posted.append((method, path))
        return {"healthy": False}  # not already serving: take the real swap

    for name, stub in {
        "EC2_REQUIRE_GPU": "",
        "_agent": fake_agent,
        "_wait_model_ready": lambda *a, **k: None,
    }.items():
        monkeypatch.setattr(ec2, name, stub)
    monkeypatch.setattr(client, "list_models", lambda: [model])
    with provider.serve_model(model) as served:
        assert served == model
    assert posted == [("GET", "/status"), ("POST", "/serve")]
    state = ec2._load_state()
    last = state["last_serve"]
    datetime.fromisoformat(last.pop("served_at"))
    assert last == {
        "model": model,
        "max_model_len": 131072,
        "image": ec2.EC2_VLLM_IMAGE,
        "hf_model_id": "mistralai/Ministral-3-14B-Reasoning-2512",
        "tp": 2,  # derived from g7.12xlarge's two GPUs, not the spec's static 4
        "vllm_args": EC2_DEPLOY_SPECS[model]["vllm_args"],
    }
    assert state["serving"]["served_model_name"] == model
