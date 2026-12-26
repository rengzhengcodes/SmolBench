"""Test ``InductionExperiment`` offline: no AWS, no network."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import contextlib
import dataclasses
import os
import subprocess
import sys

import pytest

from smolbench.experiments.replicates import ReplicateHarness
from smolbench.common.paths import repo_root
from smolbench.io.result_files import read_marks
from smolbench.io.results_store import LocalResultsStore
from smolbench.induction.experiment import InductionExperiment
from smolbench.induction.periodic import CONDITIONS
from smolbench.serving import provider
from tests.fakes import make_quizzes, stub_study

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
    """A small periodic experiment.

    It starts with no provider in the environment.
    """
    monkeypatch.delenv("INFERENCE_PROVIDER", raising=False)
    return InductionExperiment(
        notebook_dir="periodic", n_replicates=3, **stub_study()
    )


def test_configuration_reaches_the_harness(exp):
    notebooks = repo_root() / "notebooks"
    custom = InductionExperiment(
        notebook_dir="divisor",
        archetype_tags={"m": "decode"},
        make_quizzes=make_quizzes,
        n_replicates=4,
        base_seed=100,
        prefix="one_hop_",
        force_seeds=frozenset({100}),
    )
    for experiment, results, tags, seeds, info_types, prefix, force_seeds in (
        (
            exp,
            "periodic",
            {"stub-model": "decode"},
            (0, 1, 2),
            ("intens", "extens"),
            "",
            None,
        ),
        (
            custom,
            "divisor",
            {"m": "decode"},
            (100, 101, 102, 103),
            tuple(CONDITIONS),
            "one_hop_",
            frozenset({100}),
        ),
    ):
        harness = experiment.harness
        assert experiment.shard is None
        assert (
            harness.results_dir
            == experiment.results_dir
            == notebooks / results / "results"
        )
        assert harness.seeds == experiment.seeds == seeds
        assert harness.make_quizzes is make_quizzes
        assert (harness.archetype_tags, harness.info_types) == (
            tags,
            info_types,
        )
        assert (harness.prefix, harness.force_seeds) == (prefix, force_seeds)


@pytest.mark.parametrize(
    "state_file, expected",
    [
        (".ec2_state_divisor.json", ".ec2_state_divisor.json"),
        (
            None,
            ".ec2_state_induction-scaling.json",
        ),  # derived from the experiment tag
    ],
)
def test_the_state_file_replaces_another_experiments(
    monkeypatch, exp, state_file, expected
):
    monkeypatch.setenv(
        "EC2_STATE_FILE", "/tmp/some_other_experiments_state.json"
    )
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
    assert (
        subprocess.run(
            [sys.executable, "-c", code], cwd=repo_root(), check=False
        ).returncode
        == 0
    )


def test_replicates_are_built_per_seed_and_stored_per_arm(
    exp, evaluated, tmp_path
):
    del evaluated  # Unused: the fixture is asked for its fake ``evaluate``.
    calls = []
    exp = dataclasses.replace(
        exp,
        make_quizzes=lambda seed, model: calls.append((seed, model))
        or make_quizzes(seed, model),
    )
    exp.harness.__dict__["store"] = LocalResultsStore(
        tmp_path
    )  # a frozen dataclass's cached property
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
    "kwargs, expected",
    [({}, NO_KWARGS), (SOME_KWARGS, {**NO_KWARGS, **SOME_KWARGS})],
)
def test_run_serves_then_runs_replicates_then_exits(
    monkeypatch, exp, kwargs, expected
):
    events, captured = [], {}

    @contextlib.contextmanager
    def fake_serve_model(model):
        events.append(("enter", model))
        yield model
        events.append(("exit", model))

    def fake_run(unused_self, model, **kw):
        events.append(("run", model))
        captured.update(kw)

    monkeypatch.setattr(provider, "serve_model", fake_serve_model)
    monkeypatch.setattr(
        ReplicateHarness, "has_outstanding", lambda self, model: True
    )
    monkeypatch.setattr(ReplicateHarness, "run_replicates", fake_run)
    exp.run("stub-model", **kwargs)
    assert events == [(step, "stub-model") for step in ("enter", "run", "exit")]
    assert isinstance(captured.pop("server_config"), dict)
    assert captured == expected
    assert os.environ["INFERENCE_PROVIDER"] == "ec2"


def test_run_skips_serving_when_nothing_is_outstanding(monkeypatch, exp):
    monkeypatch.setattr(
        provider,
        "serve_model",
        lambda m: pytest.fail("must not serve with no work"),
    )
    monkeypatch.setattr(
        ReplicateHarness, "has_outstanding", lambda self, model: False
    )
    monkeypatch.setattr(
        ReplicateHarness,
        "run_replicates",
        lambda *a, **k: pytest.fail("must not run"),
    )
    exp.run("stub-model")


def test_summarize_delegates_to_the_harness(monkeypatch, exp):
    summarized = []
    monkeypatch.setattr(
        ReplicateHarness,
        "summarize",
        lambda self, model: summarized.append(model),
    )
    exp.summarize("stub-model")
    assert summarized == ["stub-model"]


def test_provision_asks_for_no_machine_without_a_results_store(
    monkeypatch, exp, tmp_path
):
    monkeypatch.setattr(
        provider,
        "provision_spot_instance",
        lambda: pytest.fail("must not launch"),
    )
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
    """Apply environment before the provider call.

    ``provision`` also prints its receipt.
    """
    calls = []
    monkeypatch.setattr(
        provider, ec2_fn, lambda: calls.append(ec2_fn) or returns
    )
    assert getattr(exp, method)() is returns
    assert calls == [ec2_fn]
    assert os.environ["INFERENCE_PROVIDER"] == "ec2"
    if method == "provision":
        assert RECEIPT in capsys.readouterr().out
