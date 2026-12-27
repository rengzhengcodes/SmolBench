"""Test ``InductionExperiment`` offline: no AWS, no network."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import dataclasses
import os
import subprocess
import sys
from unittest.mock import ANY, MagicMock, Mock, call, patch

import pytest

from smolbench.experiments.replicates import ReplicateHarness
from smolbench.common.paths import repo_root
from smolbench.io.result_files import read_marks
from smolbench.io.results_store import LocalResultsStore
from smolbench.induction.experiment import InductionExperiment
from smolbench.induction.periodic import CONDITIONS
from smolbench.serving import provider
from tests.fakes import make_quizzes, raiser, stub_study

NO_KWARGS = {"extra_args": None, "max_parallel": None, "request_timeout": None}
SOME_KWARGS = {"extra_args": {"max_completion_tokens": 64}, "max_parallel": 8}
STATE = {
    "instance_id": "i-0123456789abcdef0",
    "instance_type": "p5.48xlarge",
    "availability_zone": "us-east-1a",
    "public_ip": "203.0.113.5",
}
RECEIPT = (
    "instance i-0123456789abcdef0 (p5.48xlarge) in us-east-1a at 203.0.113.5"
)


@pytest.fixture(name="exp")
def fixture_exp(monkeypatch) -> InductionExperiment:
    """A small periodic experiment, with no provider in the environment."""
    monkeypatch.delenv("INFERENCE_PROVIDER", raising=False)
    return InductionExperiment(
        notebook_dir="periodic", n_replicates=3, **stub_study()
    )


def test_configuration_reaches_the_harness(exp):
    custom = InductionExperiment(
        notebook_dir="divisor",
        archetype_tags={"m": "decode"},
        make_quizzes=make_quizzes,
        n_replicates=4,
        base_seed=100,
        prefix="one_hop_",
        force_seeds=frozenset({100}),
    )
    fields = ("archetype_tags", "seeds", "info_types", "prefix", "force_seeds")
    default = ({"stub-model": "decode"}, (0, 1, 2), ("intens", "extens"))
    chosen = ({"m": "decode"}, (100, 101, 102, 103), tuple(CONDITIONS))
    for experiment, notebook, values in (
        (exp, "periodic", (*default, "", None)),
        (custom, "divisor", (*chosen, "one_hop_", frozenset({100}))),
    ):
        results = repo_root() / "notebooks" / notebook / "results"
        assert (experiment.shard, experiment.results_dir) == (None, results)
        assert vars(experiment.harness) == {
            "results_dir": results,
            "make_quizzes": make_quizzes,
            **dict(zip(fields, values, strict=True)),
        }
        assert experiment.seeds == experiment.harness.seeds


@pytest.mark.parametrize(
    "state_file, expected",
    [
        (".ec2_state_divisor.json", ".ec2_state_divisor.json"),
        (None, ".ec2_state_induction-scaling.json"),  # from the experiment tag
    ],
)
def test_the_state_file_replaces_another_experiments(
    monkeypatch, exp, state_file, expected
):
    monkeypatch.setenv("EC2_STATE_FILE", "/tmp/another_experiments_state.json")
    dataclasses.replace(exp, state_file=state_file)._apply_env()
    assert os.environ["INFERENCE_PROVIDER"] == "ec2"
    assert os.environ["EC2_STATE_FILE"] == str(repo_root() / expected)


def test_importing_experiment_does_not_import_the_lifecycle_or_boto3():
    code = (
        "import sys, smolbench.induction.experiment; "
        "assert 'smolbench.serving.provider' in sys.modules; "
        "sys.exit(any(m in sys.modules for m in "
        "('smolbench.hosting.lifecycle', 'smolbench.serving.ec2', 'boto3')))"
    )
    command = [sys.executable, "-c", code]
    subprocess.run(command, cwd=repo_root(), check=True)


def test_replicates_are_built_per_seed_and_stored_per_arm(
    exp, evaluated, tmp_path
):
    del evaluated  # Only its fake ``evaluate`` is needed.
    calls = []
    exp = dataclasses.replace(
        exp,
        make_quizzes=lambda seed, model: calls.append((seed, model))
        or make_quizzes(seed, model),
    )
    # A frozen dataclass's cached property.
    exp.harness.__dict__["store"] = LocalResultsStore(tmp_path)
    exp.harness.run_replicates("stub-model")
    assert calls == [(seed, "stub-model") for seed in (0, 1, 2)]
    stored = {
        str(p.relative_to(tmp_path)): [m.query for m in read_marks(p).marks]
        for p in tmp_path.rglob("*.yaml")
    }
    assert stored == {
        f"decode_{arm}/rep_{seed}.yaml": [
            q.prompt for q in make_quizzes(seed, "stub-model")[arm]
        ]
        for arm in ("intens", "extens")
        for seed in (0, 1, 2)
    }


@pytest.mark.parametrize(
    "kwargs, outstanding", [({}, True), (SOME_KWARGS, True), ({}, False)]
)
def test_run_serves_then_runs_replicates_then_exits_only_with_work(
    monkeypatch, exp, kwargs, outstanding
):
    steps = MagicMock()
    monkeypatch.setattr(provider, "serve_model", steps.serve)
    monkeypatch.setattr(
        ReplicateHarness, "has_outstanding", lambda self, model: outstanding
    )
    monkeypatch.setattr(ReplicateHarness, "run_replicates", steps.run)
    exp.run("stub-model", **kwargs)
    assert steps.mock_calls == outstanding * [
        call.serve("stub-model"),
        ("serve().__enter__", (), {}),
        call.run("stub-model", server_config=ANY, **NO_KWARGS | kwargs),
        ("serve().__exit__", (None, None, None), {}),
    ]
    if outstanding:
        assert os.environ["INFERENCE_PROVIDER"] == "ec2"
        assert isinstance(steps.run.call_args.kwargs["server_config"], dict)


def test_summarize_delegates_to_the_harness(exp):
    with patch.object(ReplicateHarness, "summarize") as summarize:
        exp.summarize("stub-model")
    summarize.assert_called_once_with("stub-model")


def test_provision_asks_for_no_machine_without_a_results_store(
    monkeypatch, exp, tmp_path
):
    launch = raiser(AssertionError("must not launch"))
    monkeypatch.setattr(provider, "provision_spot_instance", launch)
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://some-bucket")
    monkeypatch.setattr(InductionExperiment, "results_dir", tmp_path)
    with pytest.raises(ValueError, match=str(tmp_path)):
        dataclasses.replace(exp, force_seeds=frozenset({0})).provision()


@pytest.mark.parametrize(
    "method, ec2_fn, returns",
    [
        ("provision", "provision_spot_instance", STATE),
        ("agent_status", "agent_status", {"healthy": True}),
        ("teardown", "shutdown_instance", None),
    ],
)
def test_the_provider_is_called(
    monkeypatch, exp, capsys, method, ec2_fn, returns
):
    """The environment is set; ``provision`` also prints its receipt."""
    fake = Mock(return_value=returns)
    monkeypatch.setattr(provider, ec2_fn, fake)
    assert getattr(exp, method)() is returns
    fake.assert_called_once_with()
    assert os.environ["INFERENCE_PROVIDER"] == "ec2"
    if method == "provision":
        assert RECEIPT in capsys.readouterr().out
