"""Provisioning, server_config and live probes of hosting/lifecycle.py."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import base64
import gzip
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec

import pytest
import requests
from botocore.exceptions import ClientError, WaiterError

from smolbench.hosting.payloads import pack_user_data
from smolbench.hosting import lifecycle as ec2
from smolbench.hosting.fleet import policy
from smolbench.serving import ec2 as client, provider
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.storage import s3 as _s3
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
    # Import-time globals: never read the ambient env.
    monkeypatch.setattr(ec2, "EC2_MARKET", "spot")
    monkeypatch.setattr(ec2, "EC2_KEY_NAME", "")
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


_IN = {"capacity_reservation_id": "cr-0abc"}
_IN_KEYS = {_IMO: _BLOCK, _CRS: _TARGET, _SHUTDOWN: "terminate"}
_PRICE = {"max_price": "25.19"}
_CAPPED = {"MarketType": "spot", "SpotOptions": _SPOT | {"MaxPrice": "25.19"}}


@pytest.mark.parametrize(
    "market,overrides,expected",
    [
        ("spot", {"iam_profile": "r"}, {"IamInstanceProfile": {"Name": "r"}}),
        ("spot", _IN, _IN_KEYS),
        ("spot", _PRICE, {_IMO: _CAPPED}),
        ("spot", _IN | _PRICE, _IN_KEYS),
        ("on-demand", _IN, _IN_KEYS),
    ],
)
def test_run_instances_kwargs_variants(
    monkeypatch, market, overrides, expected
):
    monkeypatch.setattr(ec2, "EC2_MARKET", market)
    monkeypatch.setattr(ec2, "EC2_KEY_NAME", "k")
    kwargs = _base_kwargs(**overrides)
    assert kwargs == kwargs | expected | {
        "KeyName": "k",
        "MinCount": 1,
        "MaxCount": 1,
    }


def test_experiment_tag_reads_the_environment_at_call_time(monkeypatch):
    for tag in ("first-tag", "second-tag"):
        monkeypatch.setenv("EC2_EXPERIMENT_TAG", tag)
        assert ec2.experiment_tag() == tag


_GROUP = {"SecurityGroups": [{"GroupId": "sg-1"}]}


def _launch_replies(az="us-east-2b", block_state="active"):
    """The AWS of a region whose default VPC has one subnet, in ``az``."""
    return {
        "describe_capacity_reservations": {
            "CapacityReservations": [
                {
                    "State": block_state,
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
    """Launch into capacity block cr-0abc, in us-east-2b; no agent call."""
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
    fake_s3.replies.update(_launch_replies())
    state = block_launch()
    (request,) = fake_s3.sent("run_instances")
    (interface,) = request["NetworkInterfaces"]
    assert request["InstanceType"] == "p5.48xlarge"
    assert (request[_IMO], request[_CRS]) == (_BLOCK, _TARGET)
    assert (interface["SubnetId"], interface["Groups"]) == (
        "subnet-1",
        ["sg-1"],
    )
    assert request["ImageId"] == "ami-1"
    # The raw render exceeds EC2's 16 KB cap, so the compression is
    # load-bearing.
    packed = request["UserData"]
    script = gzip.decompress(packed).decode()
    assert packed[:2] == b"\x1f\x8b" and len(packed) < 16384 < len(script)
    assert state["control_token"] in script and state["vllm_api_key"] in script
    assert ec2._load_state() == state
    assert state == state | {
        "instance_id": "i-new",
        "capacity_reservation_id": "cr-0abc",
        "region": "us-east-2",
        "availability_zone": "us-east-2b",
    }
    # No Spot hunt.
    assert {c["region"] for c in fake_s3.sent("fresh_client")} == {"us-east-2"}


_PROFILE = {"InstanceProfile": {"Roles": [{"RoleName": "the-role"}]}}
_NO_LOOK = client_error("403", "HeadBucket")


@pytest.fixture(name="cache_launch")
def fixture_cache_launch(block_launch, monkeypatch):
    """Launch with a weights cache; the AWS clients of it, one per service.

    A client answers any call, so an unwanted one shows up in its ``calls``.
    """
    clients = {
        service: FakeAws(
            replies=_launch_replies(), default=lambda _op, **_kw: {}
        )
        for service in ("ec2", "ssm", "s3", "iam", "sts")
    }
    clients["iam"].replies["get_instance_profile"] = _PROFILE
    clients["sts"].replies["get_caller_identity"] = {"Account": "414266451290"}
    monkeypatch.setattr(
        _s3,
        "fresh_client",
        lambda service, region=None: clients[service].fresh(service, region),
    )
    uri = "s3://cache-414266451290/hf"
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", uri)
    monkeypatch.setattr(ec2, "EC2_S3_CACHE_REGION", "us-west-2")
    monkeypatch.setattr(ec2, "EC2_INSTANCE_ROLE_NAME", "the-role")
    monkeypatch.setattr(ec2, "_my_public_ip", lambda: "203.0.113.7")
    monkeypatch.setattr(ec2, "_adopt_existing", lambda _ip: None)
    del block_launch  # Unused: requested for its environment.
    return ec2.provision_spot_instance, clients


def _operations(aws):
    return [name for name, _ in aws.calls if name != "fresh_client"]


@pytest.mark.parametrize(
    "head,profile",
    [
        ({}, _PROFILE),
        (_NO_LOOK, client_error("AccessDenied", "GetInstanceProfile")),
    ],
    ids=["allowed", "scoped-key"],
)
def test_a_launch_only_looks_at_its_weights_cache(
    cache_launch, caplog, head, profile
):
    """No IAM or S3 call but the two looks; the scoped key may do neither."""
    launch, clients = cache_launch
    clients["s3"].replies["head_bucket"] = head
    clients["iam"].replies["get_instance_profile"] = profile
    with caplog.at_level("INFO"):
        state = launch()
    region = {"service": "s3", "region": "us-west-2"}
    assert clients["s3"].calls == [
        ("fresh_client", region),
        ("head_bucket", {"Bucket": "cache-414266451290"}),
    ]
    assert clients["iam"].calls == [
        ("fresh_client", {"service": "iam", "region": None}),
        ("get_instance_profile", {"InstanceProfileName": "the-role"}),
    ]
    scoped = head is _NO_LOOK
    assert _operations(clients["sts"]) == ["get_caller_identity"] * scoped
    assert ("iam:GetInstanceProfile denied" in caplog.text) == scoped
    (request,) = clients["ec2"].sent("run_instances")
    assert request["IamInstanceProfile"] == {"Name": "the-role"}
    assert state["s3_cache"] == "s3://cache-414266451290/hf"
    script = gzip.decompress(request["UserData"]).decode()
    assert "S3_CACHE_URI=s3://cache-414266451290/hf\n" in script


@pytest.mark.parametrize(
    "service,operation,reply,words",
    [
        (
            "s3",
            "head_bucket",
            client_error("404", "HeadBucket"),
            "'cache-414266451290' of EC2_S3_MODEL_CACHE does not exist",
        ),
        (
            "s3",
            "head_bucket",
            client_error("301", "HeadBucket"),
            "is not accessible",
        ),
        (
            "iam",
            "get_instance_profile",
            client_error("NoSuchEntity", "GetInstanceProfile"),
            "'the-role' (EC2_INSTANCE_ROLE_NAME) does not exist",
        ),
        (
            "iam",
            "get_instance_profile",
            {"InstanceProfile": {"Roles": []}},
            "'the-role' (EC2_INSTANCE_ROLE_NAME) has no role",
        ),
    ],
    ids=["no-bucket", "foreign-bucket", "no-profile", "no-role"],
)
def test_a_launch_without_its_set_up_names_the_script_and_requests_no_machine(
    cache_launch, service, operation, reply, words
):
    launch, clients = cache_launch
    clients[service].replies[operation] = reply
    with pytest.raises(RuntimeError) as raised:
        launch()
    message = str(raised.value)
    assert words in message
    assert _s3.WEIGHTS_CACHE_SETUP in message
    assert "EC2_S3_MODEL_CACHE" in message
    # The supervisor must not wait for capacity that is not the problem.
    assert policy.classify_exit(message, None) == "crash"
    assert _operations(clients["ec2"]) == []
    assert set(_operations(clients["s3"])) == {"head_bucket"}
    assert set(_operations(clients["iam"])) <= {"get_instance_profile"}


def test_a_failed_look_at_the_profile_is_not_taken_for_a_denied_one(
    cache_launch,
):
    launch, clients = cache_launch
    clients["iam"].replies["get_instance_profile"] = client_error("Throttling")
    with pytest.raises(ClientError, match="Throttling"):
        launch()
    assert _operations(clients["ec2"]) == []


def test_a_cache_uri_that_is_not_s3_names_its_variable(
    cache_launch, monkeypatch
):
    launch, clients = cache_launch
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "smolbench-model-cache/hf")
    with pytest.raises(ValueError, match="^EC2_S3_MODEL_CACHE: "):
        launch()
    assert not any(aws.calls for aws in clients.values())


@pytest.mark.parametrize(
    "az,block_state,error,asked",
    [
        # The region has a subnet, the block's AZ none.
        (
            "us-east-2a",
            "active",
            "no default-VPC subnet in us-east-2b for capacity block cr-0abc$",
            ["describe_vpcs", "describe_subnets"],
        ),
        # The supervisor retries on this wording, at its slow no-capacity
        # cadence.
        (
            "us-east-2b",
            "scheduled",
            "InsufficientInstanceCapacity "
            r"\(capacity block cr-0abc is 'scheduled'",
            [],
        ),
    ],
    ids=["no-subnet", "not-active-yet"],
)
def test_a_block_that_cannot_launch_fails_before_any_other_lookup_or_creation(
    fake_s3, block_launch, az, block_state, error, asked
):
    fake_s3.replies.update(_launch_replies(az, block_state))
    with pytest.raises(RuntimeError, match=f"^{error}"):
        block_launch()
    calls = [name for name, _ in fake_s3.calls if name != "fresh_client"]
    assert calls == ["describe_capacity_reservations", *asked]


@pytest.mark.parametrize(
    "code", ["InvalidParameterCombination", "UnsupportedOperation"]
)
def test_a_refused_terminate_on_shutdown_fails_the_launch(
    fake_s3, monkeypatch, code
):
    """Without it a halted box could stay billed, so it is never dropped."""
    monkeypatch.delenv("EC2_CAPACITY_RESERVATION", raising=False)
    monkeypatch.setattr(ec2, "EC2_S3_MODEL_CACHE", "")
    fake_s3.replies.update(
        _launch_replies(),
        describe_spot_price_history={"SpotPriceHistory": []},
        describe_instance_type_offerings={"InstanceTypeOfferings": [{}]},
        run_instances=client_error(code),
    )
    with pytest.raises(ClientError, match=code):
        ec2._launch_fresh(
            ("g6.xlarge",), ("us-east-2",), 300, 30, 1440, "203.0.113.7"
        )
    (request,) = fake_s3.sent("run_instances")
    assert request[_SHUTDOWN] == "terminate"


@pytest.mark.parametrize("visible", [True, False])
def test_a_security_group_lost_to_a_racing_run_is_found_again_or_fails(
    fake_s3, visible
):
    """An invisible group must fail: ``None`` must never reach the ingress."""
    nothing = {"SecurityGroups": []}
    listings = [nothing, _GROUP if visible else nothing]
    fake_s3.replies.update(
        describe_security_groups=Mock(side_effect=listings),
        authorize_security_group_ingress=None,
        create_security_group=client_error("InvalidGroup.Duplicate"),
    )
    with (
        nullcontext()
        if visible
        else pytest.raises(ClientError, match="InvalidGroup.Duplicate")
    ):
        group = ec2._ensure_security_group("us-east-2", "vpc-1", "203.0.113.7")
        assert group == "sg-1"
    ingress = [
        (kw["GroupId"], kw["IpPermissions"][0]["FromPort"])
        for kw in fake_s3.sent("authorize_security_group_ingress")
    ]
    assert ingress == ([("sg-1", 8000), ("sg-1", 9000)] if visible else [])


@pytest.mark.parametrize(
    "pack, recovered",
    [
        (pack_user_data, True),
        (str.encode, False),  # uncompressed
        (lambda _script: b"\xff\xfe\x00\x01not-gzip-not-utf8", False),
    ],
)
def test_lost_state_is_recovered_from_packed_user_data_only(
    fake_s3, caplog, pack, recovered
):
    """``None`` makes the caller refuse the box, not launch a second one."""
    script = f"{_SCRIPT}CONTROL_TOKEN=ct\nVLLM_API_KEY=vk\n"
    value = base64.b64encode(pack(script)).decode()
    fake_s3.replies["describe_instance_attribute"] = {
        "UserData": {"Value": value}
    }
    box = _GROUP | {"InstanceId": "i-live"}
    state = ec2._recover_state_from_instance("us-west-2", box)
    if recovered:
        assert (state["control_token"], state["vllm_api_key"]) == ("ct", "vk")
    else:
        assert state is None
        assert "could not read instance user-data" in caplog.text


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
_FRESH = {"instance_id": "i-fresh"}
_DEAD = _LIVE | {"State": {"Name": "terminated"}}


@pytest.mark.parametrize(
    "reservation,saved,described,recovered,adopted,replaced",
    [
        (None, _BOX, _LIVE, None, _BOX, 0),
        # A stale state file, but a live tagged box.
        (None, _BOX, _DEAD, _BOX, _BOX, 0),
        (None, _BOX, _DEAD, None, None, 0),
        ("cr-block1", _IN_BLOCK, _LIVE, None, _IN_BLOCK, 0),
        ("cr-block1", _BOX, _LIVE, None, None, 1),
        ("cr-block1", None, None, _BOX, None, 1),
    ],
)
def test_provision_reuses_a_live_box_and_obeys_a_reservation(
    monkeypatch, reservation, saved, described, recovered, adopted, replaced
):
    """A reservation reuses only in-block boxes; without one, any live box."""
    monkeypatch.delenv("EC2_CAPACITY_RESERVATION", raising=False)
    if reservation:
        monkeypatch.setenv("EC2_CAPACITY_RESERVATION", reservation)
    found = recovered and ("us-west-2", _LIVE)
    replies = {
        "_my_public_ip": "203.0.113.7",
        "_load_state": saved and dict(saved),
        "_describe_instance": described,
        "_find_tagged_instance": found,
        "_recover_state_from_instance": recovered and dict(recovered),
        "_authorize_ingress": None,
        "_save_state": None,
        "_clear_state": None,
        "_wait_agent": None,
        "shutdown_instance": None,
        "_launch_fresh": dict(_FRESH),
    }
    for name, reply in replies.items():
        stub = create_autospec(getattr(ec2, name), return_value=reply)
        monkeypatch.setattr(ec2, name, stub)
    state = ec2.provision_spot_instance()
    # A replaced box must not block on the p5-class teardown.
    stops = ec2.shutdown_instance.call_args_list
    assert stops == [call(wait=False)] * replaced
    if adopted:
        ec2._launch_fresh.assert_not_called()
        ec2._authorize_ingress.assert_called_once_with(
            "us-west-2", "sg-1", "203.0.113.7"
        )
        assert state == adopted | {"public_ip": "1.2.3.4"}
        assert ec2._save_state.call_args == call(state)
    else:
        assert state == _FRESH
        ec2._launch_fresh.assert_called_once_with(
            instance_types=tuple(ec2.EC2_INSTANCE_TYPES),
            regions=tuple(ec2.EC2_REGIONS),
            volume_gb=ec2.EC2_ROOT_VOLUME_GB,
            idle_timeout_min=ec2.EC2_IDLE_TIMEOUT_MIN,
            max_lifetime_min=ec2.EC2_MAX_LIFETIME_MIN,
            my_ip="203.0.113.7",
        )


def test_an_unreadable_tagged_box_is_never_relaunched_over(monkeypatch):
    for name, reply in {
        "_load_state": None,
        "_find_tagged_instance": ("us-west-2", _LIVE),
        "_recover_state_from_instance": None,
    }.items():
        stub = create_autospec(getattr(ec2, name), return_value=reply)
        monkeypatch.setattr(ec2, name, stub)
    with pytest.raises(RuntimeError, match="shutdown_instance"):
        ec2._adopt_existing("203.0.113.7")


def test_shutdown_instance_survives_waiter_timeout(monkeypatch):
    """TerminateInstances already succeeded when the waiter expires."""
    waiter = Mock(spec=["wait"])
    waiter.wait.side_effect = WaiterError("InstanceTerminated", "expired", {})
    aws = Mock(spec=["terminate_instances", "get_waiter"])
    aws.get_waiter.return_value = waiter
    clear = create_autospec(ec2._clear_state)
    state = {"instance_id": "i-slow", "region": "us-west-2"}
    monkeypatch.setattr(ec2, "_load_state", lambda: state)
    monkeypatch.setattr(ec2, "_agent", lambda *a, **k: {})
    monkeypatch.setattr(ec2._aws, "ec2_client", lambda region: aws)
    monkeypatch.setattr(ec2, "_clear_state", clear)
    ec2.shutdown_instance(wait=True)
    aws.get_waiter.assert_called_once_with("instance_terminated")
    for ask in (aws.terminate_instances, waiter.wait):
        ask.assert_called_once_with(InstanceIds=["i-slow"])
    # Cleared as the owner of i-slow, not blindly.
    clear.assert_called_once_with("i-slow")


def test_spot_price_map(monkeypatch):
    """The newest price per (type, AZ) wins; a client failure gives none."""
    kind, a, b = "p5.48xlarge", "us-east-1a", "us-east-1b"
    rows = [
        {"InstanceType": kind, "AvailabilityZone": az, "SpotPrice": price}
        for az, price in [(a, "20.00"), (a, "99.00"), (b, "21.50")]
    ]
    replies = {"describe_spot_price_history": {"SpotPriceHistory": rows}}
    aws = FakeAws(replies=replies)
    monkeypatch.setattr(ec2._aws, "ec2_client", lambda region: aws)
    prices = ec2._spot_price_map("us-east-1", [kind])
    assert prices == {(kind, a): 20.00, (kind, b): 21.50}
    refused = raiser(RuntimeError("no credentials"))
    monkeypatch.setattr(ec2._aws, "ec2_client", refused)
    # An empty dict exactly: ``None`` would also be falsy.
    prices = ec2._spot_price_map("us-east-1", [kind])
    assert isinstance(prices, dict) and not prices


_RUNNING = {"State": {"Name": "running"}, "PublicIpAddress": "1.2.3.4"}
_LIMIT = ec2._ABSENT_STREAK_LIMIT


def test_instance_state_of_a_running_box(monkeypatch):
    """Read as absent, a live box would end the wait for its agent."""
    describe = create_autospec(ec2._describe_instance, return_value=_RUNNING)
    monkeypatch.setattr(ec2, "_describe_instance", describe)
    assert ec2._instance_state("eu-west-1", "i-abc") == "running"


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
    describe = create_autospec(ec2._describe_instance, side_effect=polls)
    monkeypatch.setattr(ec2, "_describe_instance", describe)
    with nullcontext() if expected_ip else pytest.raises(RuntimeError):
        assert ec2._wait_public_ip("us-east-2", "i-abc") == expected_ip
    assert describe.call_count == polls_used


@pytest.mark.parametrize(
    "wait,args",
    [
        (ec2._wait_public_ip, ("us-east-2", "i-1")),
        (ec2._wait_agent, ({"public_ip": "1.2.3.4"},)),
        (ec2._wait_model_ready, ({}, "m")),
    ],
)
def test_a_wait_that_runs_out_raises(monkeypatch, wait, args):
    """A box or model that never got ready must not be taken for ready."""
    clock = SimpleNamespace(time=Mock(side_effect=[0.0, 1e9]), sleep=None)
    monkeypatch.setattr(ec2._aws, "time", clock)
    monkeypatch.setattr(ec2, "_describe_instance", lambda *_a: {})
    probe = Mock(return_value={"container": "running"})
    if wait is ec2._wait_agent:
        probe = raiser(RuntimeError("down"))
    monkeypatch.setattr(ec2, "_probe_status", probe)
    with pytest.raises(TimeoutError):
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
    lost = [error("lost") for _ in range(failures)]
    answer = SimpleNamespace(ok=True, json=lambda: {"healthy": True})
    request, sleep = Mock(side_effect=[*lost, answer]), Mock()
    monkeypatch.setattr(ec2.requests, "request", request)
    monkeypatch.setattr(ec2.time, "sleep", sleep)
    state = {"public_ip": "1.2.3.4", "control_token": "t"}
    with (
        nullcontext() if failures <= retries else pytest.raises(error)
    ) as excinfo:
        reply = ec2._agent(state, "GET", "/status", connect_retries=retries)
        assert reply == {"healthy": True}
    assert excinfo is None or excinfo.value is lost[len(sleeps)]
    assert sleep.call_args_list == [call(s) for s in sleeps]
    assert request.call_count == len(sleeps) + 1


_VER = "0.27.2rc1.dev122+g8efa13b70"
_CACHE = ['vllm:cache_config_info{num_gpu_blocks="12345"} 1.0']
_DIGEST = "vllm/vllm-openai@sha256:cec2df507519abc"
_FP = {"image_repo_digests": [_DIGEST], "weights_digest": "abc123def456"}
_MODEL = "ministral-3-14b"
#: The box, as the state file and the config both name it.
_PLACE = {
    "instance_type": "g7.24xlarge",
    "region": "us-east-2",
    "availability_zone": "us-east-2c",
    "instance_id": "i-abc123",
}
#: What the last serve launched, in both too.
_SERVED = {
    "tp": 4,
    "max_model_len": 131072,
    "vllm_args": ["--seed", "0"],
    "served_at": "2026-08-18T00:00:00+00:00",
}
_LAST_SERVE = {"model": _MODEL, "image": "vllm/vllm-openai@sha256:deadbeef"}
_STATE = {
    **_PLACE,
    "public_ip": "203.0.113.10",
    "vllm_api_key": "vk-stub-secret",
    "control_token": "ct-stub-secret",
    "last_serve": _LAST_SERVE | _SERVED,
}
_PROBED = {"vllm_version": _VER, "agent_fingerprint": _FP}
_HAPPY = {
    **_PLACE,
    **_SERVED,
    **_PROBED,
    "gpu": "4x RTX PRO 4500 32GB",
    "hf_model_id": EC2_DEPLOY_SPECS[_MODEL]["hf_model_id"],
    "vllm_image": ec2.EC2_VLLM_IMAGE,
    "vllm_image_digest": _DIGEST,
    "vllm_cache_config": _CACHE,
    "attention_backend_log": ["INFO backend."],
    "max_parallel_requests": 3,
    "stream": True,
}
# No box: box-derived fields are blank, but the env-only client config survives.
_NO_BOX = dict.fromkeys(
    "instance_type gpu vllm_args max_model_len served_at vllm_version "
    "vllm_cache_config agent_fingerprint vllm_image_digest".split()
) | {"max_parallel_requests": 8, "stream": False}
_OTHER = {"last_serve": _STATE["last_serve"] | {"model": "gemma-4-12b"}}
_FLAGS = {"EC2_MAX_PARALLEL_REQUESTS": "3", "EC2_STREAM_COMPLETIONS": "1"}
_BAD_FLAG = {"EC2_STREAM_COMPLETIONS": "maybe"}


@pytest.mark.parametrize(
    "state,model,env,expected",
    [
        (_STATE, _MODEL, _FLAGS, _HAPPY),
        # No snapshot can be built at all.
        (RuntimeError("corrupt state"), _MODEL, {}, None),
        (None, "gemma-4-12b", {}, _NO_BOX),
        # Another model is served: its last_serve fields are not attributed to
        # this one; live probes survive.
        (_STATE | _OTHER, _MODEL, {}, dict.fromkeys(_SERVED) | _PROBED),
        # env_flag rejects "maybe", which must degrade only the stream field.
        (_STATE, _MODEL, _BAD_FLAG, _SERVED | _PROBED | {"stream": None}),
    ],
    ids=["served", "unreadable-state", "no-box", "other-model", "bad-flag"],
)
def test_server_config(monkeypatch, state, model, env, expected):
    for name in _FLAGS:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    load = create_autospec(ec2._load_state, side_effect=[state])
    monkeypatch.setattr(ec2, "_load_state", load)
    version, cache = Mock(return_value=_VER), Mock(return_value=_CACHE)
    agent = Mock(return_value=(_FP, ["INFO backend."]))
    monkeypatch.setattr(ec2, "_fetch_vllm_version", version)
    monkeypatch.setattr(ec2, "_fetch_vllm_cache_config", cache)
    monkeypatch.setattr(ec2, "_fetch_agent_fingerprint", agent)
    cfg = provider.server_config(model)
    if expected is None:
        assert cfg is None
        return
    assert cfg == cfg | expected
    # Readers rely on the full schema being present.
    assert set(cfg) == set(_HAPPY)
    probed = [call("203.0.113.10", "vk-stub-secret")] if state else []
    assert version.call_args_list == cache.call_args_list == probed
    assert agent.call_args_list == [call(state)] * len(probed)


_IDLE = "vllm:num_requests_running{} 0.0\n"
_METRICS = f"# HELP vllm:cache_config_info info\n{_CACHE[0]}\n{_IDLE}"
_PRINT = {"nvidia_smi": "stub"}
_BACKEND = "INFO Using Flash Attention backend on V1 engine."
_LOG = f"INFO boot\n{_BACKEND}\nINFO ready"


def _page(ok=True, text="", version=_VER):
    return SimpleNamespace(ok=ok, text=text, json=lambda: {"version": version})


@pytest.mark.parametrize(
    "probe,reply,expected",
    [
        ("vllm_version", _page(), _VER),
        ("vllm_version", _page(ok=False), None),
        ("vllm_version", requests.exceptions.ConnectionError("dead box"), None),
        ("vllm_cache_config", _page(text=_METRICS), _CACHE),
        ("vllm_cache_config", _page(text=_IDLE), None),
        # A status without a log_tail.
        (
            "agent_fingerprint",
            {"healthy": True, "fingerprint": _PRINT},
            (_PRINT, None),
        ),
        (
            "agent_fingerprint",
            {"fingerprint": _PRINT, "log_tail": _LOG},
            (_PRINT, [_BACKEND]),
        ),
        ("agent_fingerprint", RuntimeError("agent unreachable"), (None, None)),
    ],
)
def test_a_live_probe_returns_its_payload_or_none_and_never_raises(
    monkeypatch, probe, reply, expected
):
    get = create_autospec(requests.get, side_effect=[reply])
    monkeypatch.setattr(ec2.requests, "get", get)
    monkeypatch.setattr(ec2, "_agent", Mock(side_effect=[reply]))
    about_agent = probe == "agent_fingerprint"
    args = [_STATE] if about_agent else ["203.0.113.10", "vk"]
    assert getattr(ec2, f"_fetch_{probe}")(*args) == expected
    if not about_agent:
        assert set(get.call_args.kwargs) == {"headers", "timeout"}


def test_serve_model_records_the_launched_argv_in_last_serve(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("EC2_STATE_FILE", str(tmp_path / "state.json"))
    ec2._save_state(
        {k: v for k, v in _STATE.items() if k != "last_serve"}
        | {"instance_type": "g7.12xlarge"}
    )
    # Not already serving: take the real swap.
    agent = create_autospec(ec2._agent, return_value={"healthy": False})
    monkeypatch.setattr(ec2, "EC2_REQUIRE_GPU", "")
    monkeypatch.setattr(ec2, "_agent", agent)
    monkeypatch.setattr(ec2, "_wait_model_ready", lambda *a, **k: None)
    monkeypatch.setattr(client, "list_models", lambda: [_MODEL])
    with provider.serve_model(_MODEL) as served:
        assert served == _MODEL
    posted = [asked.args[1:3] for asked in agent.call_args_list]
    assert posted == [("GET", "/status"), ("POST", "/serve")]
    state = ec2._load_state()
    last = state["last_serve"]
    datetime.fromisoformat(last.pop("served_at"))
    assert last == {
        "model": _MODEL,
        "max_model_len": 131072,
        "image": ec2.EC2_VLLM_IMAGE,
        "hf_model_id": "mistralai/Ministral-3-14B-Reasoning-2512",
        "tp": 2,  # derived from g7.12xlarge's two GPUs, not the spec's static 4
        "vllm_args": EC2_DEPLOY_SPECS[_MODEL]["vllm_args"],
    }
    assert state["serving"]["served_model_name"] == _MODEL
