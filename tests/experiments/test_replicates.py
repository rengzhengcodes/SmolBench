"""Pooling, resumption and forcing of replicates on the local store."""

import dataclasses
from datetime import datetime, timezone

import pytest

from smolbench.serving import provider
from smolbench.experiments.replicates import ReplicateHarness
from smolbench.io.result_files import read_marks
from smolbench.io.results_store import LocalResultsStore, ReplicateAddress
from tests.fakes import graded_marks, make_quizzes, raiser, stub_study


@pytest.fixture(name="harness")
def fixture_harness(tmp_path):
    return ReplicateHarness(results_dir=tmp_path, seeds=(1, 2), **stub_study())


def test_a_run_pools_the_arms_and_stores_each_one(
    harness, evaluated, tmp_path, monkeypatch
):
    """The factory gets the model and each arm its own marks.

    The factory gets the model because the noise arm is token-matched.
    """
    args = {"max_completion_tokens": 64}
    config = {"instance_type": "g7.12xlarge", "tp": 2}
    harness.run_replicates("stub-model", extra_args=args)
    assert evaluated == [
        (1, 3, {"extra_args": args}),
        (2, 3, {"extra_args": args}),
    ]
    for seed in (1, 2):
        for info, names in (("intens", ("i1", "i2")), ("extens", ("e1",))):
            stored = read_marks(
                tmp_path / f"decode_{info}" / f"rep_{seed}.yaml"
            )
            assert [m.query for m in stored.marks] == [
                f"{name}/{seed}/stub-model" for name in names
            ]
            assert stored.server_config is None
    with pytest.raises(KeyError):
        harness.run_replicates("some-unconfigured-model")
    dumped = []
    monkeypatch.setattr(
        LocalResultsStore,
        "dump_marks",
        lambda _self, marks, *_: dumped.append(marks),
    )
    dataclasses.replace(harness, force_seeds=frozenset({1})).run_replicates(
        "stub-model", server_config=config
    )
    config["tp"] = (
        99  # a later caller mutation must not reach the stored provenance
    )
    assert [m.server_config for m in dumped] == [
        {"instance_type": "g7.12xlarge", "tp": 2}
    ] * 2


def test_a_run_resumes_per_arm_and_forcing_ignores_what_is_stored(
    harness, evaluated, tmp_path
):
    assert harness.has_outstanding("stub-model")
    harness.run_replicates("stub-model")
    evaluated.clear()
    harness.run_replicates("stub-model")
    assert evaluated == [] and not harness.has_outstanding("stub-model")
    (tmp_path / "decode_extens" / "rep_2.yaml").unlink()
    assert harness.has_outstanding("stub-model")
    harness.run_replicates("stub-model")
    assert evaluated == [(2, 1, {})]  # only the missing arm
    evaluated.clear()
    for forced, calls in (
        ({1, 2}, [(1, 3, {}), (2, 3, {})]),
        ({1}, [(1, 3, {})]),
        ({999}, []),
    ):
        forcing = dataclasses.replace(harness, force_seeds=frozenset(forced))
        assert forcing.has_outstanding("stub-model") is bool(calls)
        forcing.run_replicates("stub-model")
        assert evaluated == calls
        evaluated.clear()


def test_a_forced_seed_is_outstanding_without_a_store_probe(
    harness, monkeypatch
):
    monkeypatch.setattr(
        LocalResultsStore, "exists", raiser(AssertionError("probed the store"))
    )
    assert dataclasses.replace(
        harness, force_seeds=frozenset({2})
    ).has_outstanding("stub-model")


def test_the_store_is_cached_and_prefixed(harness, monkeypatch, tmp_path):
    store = harness.store
    assert isinstance(store, LocalResultsStore) and store.root == tmp_path
    monkeypatch.setenv(
        "SMOLBENCH_RESULTS_S3", "s3://smolbench-results-414266451290"
    )
    assert harness.store is store
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")
    assert (
        dataclasses.replace(harness, prefix="one_hop_").store.prefix
        == "one_hop_"
    )


def test_summarize_counts_only_owned_seeds(harness, capsys):
    """A shard's totals leave out stored replicates of another shard's seeds."""
    for seed in (1, 2):
        harness.store.dump_marks(
            graded_marks(
                make_quizzes(seed, "stub-model")["extens"],
                "stub-model",
                right=seed == 1,
            ),
            ReplicateAddress(
                tag="decode", info="extens", seed=seed, model="stub-model"
            ),
            datetime(2026, 8, 10, tzinfo=timezone.utc),
        )
    dataclasses.replace(harness, seeds=(1,)).summarize("stub-model")
    out = capsys.readouterr().out
    assert (
        "decode/extens: 1/1 replicates -- "
        "correct=1 incorrect=0 invalid=0 acc=1.000" in out
    )


def test_forcing_a_seed_supersedes_its_stored_run_first(
    harness, evaluated, tmp_path, monkeypatch
):
    del evaluated  # Unused: requested because the fixture fakes evaluate.
    harness.run_replicates("stub-model")
    intens = tmp_path / "decode_intens"
    original = (intens / "rep_1.yaml").read_bytes()
    # Different scores make the reader's selected run observable.
    monkeypatch.setattr(
        provider,
        "evaluate",
        lambda quiz, model, seed, **kw: graded_marks(quiz, model, right=False),
    )
    dataclasses.replace(harness, force_seeds=frozenset({1})).run_replicates(
        "stub-model"
    )
    assert read_marks(intens / "rep_1.yaml").marks[0].score == 0
    retired = list(intens.glob("rep_1.SUPERSEDED-*.yaml"))
    assert len(retired) == 1 and retired[0].read_bytes() == original
    assert not list(intens.glob("rep_2.SUPERSEDED-*.yaml"))
    assert harness.store.list_seeds(None, "decode", "intens") == [1, 2]
