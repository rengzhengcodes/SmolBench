"""The two shutdown paths whose failure is silent.

Such a failure leaves a billed instance running. ``ShardRun.shutdown`` logs and
swallows every error, and the lane snippet runs in a child process, so a stale
import or name in either would show up only on the bill.
"""

import json
import os
import runpy
import tempfile
from pathlib import Path

from smolbench.common.paths import repo_root
from smolbench.hosting import lifecycle
from smolbench.hosting.fleet.shards import ShardRun
from smolbench.serving.provider import VENV_PYTHON
from smolbench.storage import s3
from tests._paths import SCRIPTS, load_by_path
from tests.fakes import FakeAws

laneenv, shards = (
    load_by_path(
        SCRIPTS / "fleet" / f"{stem}.py",
        f"_shutdown_{stem}",
        snapshot_env=True,
        on_path=True,
    )
    for stem in ("lane_env", "run_shards")
)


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
    ShardRun(job=shards.shard_job(plan, 0), log_dir=tmp_path).shutdown()
    assert client.calls == [
        ("fresh_client", {"service": "ec2", "region": "us-east-2"}),
        ("terminate_instances", {"InstanceIds": ["i-ours"]}),
    ]
    assert not state.exists()


def test_the_lane_shutdown_snippet_runs_and_names_the_lanes_state_file(
    monkeypatch,
):
    seen = []
    monkeypatch.setattr(
        lifecycle,
        "shutdown_instance",
        lambda: seen.append(os.environ["EC2_STATE_FILE"]),
    )
    job = laneenv.lane_job(laneenv.LANES["glm-4.7"])
    monkeypatch.setenv("INDUCTION_STATE_FILE", job.env["INDUCTION_STATE_FILE"])
    monkeypatch.setenv("EC2_STATE_FILE", "overwritten by the snippet")
    python, flag, snippet = job.shutdown_command
    assert (python, flag) == (str(VENV_PYTHON), "-c")
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "snippet.py"
        script.write_text(snippet, encoding="utf-8")
        runpy.run_path(str(script), run_name="__main__")
    assert seen == [str(repo_root() / ".ec2_state_scaling_glm-4.7.json")]
