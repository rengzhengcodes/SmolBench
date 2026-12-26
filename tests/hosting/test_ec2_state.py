"""The EC2 state file.

It holds an API key and a control token, and names the box to terminate.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import os

import pytest

from smolbench.hosting import lifecycle as ec2
from tests._paths import REPO_ROOT

STATE = {
    "instance_id": "i-0123456789abcdef0",
    "public_ip": "203.0.113.10",
    "region": "us-east-1",
    "vllm_api_key": "vk-stub-secret",
    "control_token": "ct-stub-secret",
}


@pytest.fixture(name="state_file")
def fixture_state_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setenv("EC2_STATE_FILE", str(path))
    return path


def _mode(path):
    return path.stat().st_mode & 0o777


def test_save_load_round_trip_and_mode_0600(state_file):
    ec2._save_state(STATE)
    assert _mode(state_file) == 0o600
    assert ec2._load_state() == ec2._require_state() == STATE
    state_file.chmod(
        0o666
    )  # a file an older version left loose is re-tightened
    ec2._save_state(STATE)
    assert _mode(state_file) == 0o600


def test_the_state_mode_comes_from_creation_not_a_later_chmod(
    state_file, monkeypatch
):
    """The token and the API key are never world-readable, not even briefly."""
    monkeypatch.setattr(
        ec2.os, "fchmod", lambda fd, mode: None
    )  # neutralize the re-assert
    umask = os.umask(0)  # the most permissive default a caller could have
    try:
        ec2._save_state(STATE)
    finally:
        os.umask(umask)
    assert _mode(state_file) == 0o600


def test_the_state_file_is_read_from_the_environment_at_call_time(
    tmp_path, monkeypatch
):
    for name in ("a.json", "b.json"):
        monkeypatch.setenv("EC2_STATE_FILE", str(tmp_path / name))
        assert ec2.state_path() == tmp_path / name
    # The default is the repository's own file, wherever the caller's
    # working directory is.
    monkeypatch.delenv("EC2_STATE_FILE")
    monkeypatch.chdir(tmp_path)
    assert (
        ec2.state_path().resolve()
        == ec2._DEFAULT_STATE_FILE
        == (REPO_ROOT / ".ec2_state.json").resolve()
    )


def test_missing_or_corrupt_state_degrades_to_none(state_file):
    assert ec2._load_state() is None
    with pytest.raises(RuntimeError, match="provision_spot_instance"):
        ec2._require_state()
    state_file.write_text("{not json")
    assert ec2._load_state() is None


@pytest.mark.parametrize(
    "saved_id,clear_arg,survives",
    [
        ("i-newbox", "i-oldbox", True),
        ("i-mine", "i-mine", False),
        ("i-mine", None, False),
    ],
)
def test_clear_state_is_ownership_scoped(
    state_file, saved_id, clear_arg, survives
):
    # Unused: requested so that EC2_STATE_FILE names a temporary file.
    del state_file
    ec2._save_state({"instance_id": saved_id})
    assert ec2._require_state() == {"instance_id": saved_id}
    ec2._clear_state(clear_arg)
    assert ec2._load_state() == (
        {"instance_id": saved_id} if survives else None
    )
    ec2._clear_state()  # no-op when already cleared
