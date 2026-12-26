"""Test the neutral experiment lifecycle and tag guard."""

import functools
import os

import pytest

from smolbench.experiments.experiment import Experiment, validate_experiment_tag
from smolbench.common.paths import repo_root
from tests.fakes import make_quizzes, stub_study

build = functools.partial(Experiment, notebook_dir="somewhere", **stub_study())


@pytest.mark.parametrize(
    "tag, lane",
    [  # a bare fleet prefix could terminate every lane
        ("scaling-", None),
        ("scaling", None),
        ("scaling--s0of2", "-s0of2"),
        ("", None),
        ("   ", None),
    ],
)
def test_an_unsafe_tag_is_refused(tag: str, lane: str | None) -> None:
    with pytest.raises(ValueError) as exc:
        validate_experiment_tag(tag, lane)
    assert repr(tag) in str(exc.value) or tag.strip() in str(exc.value)


@pytest.mark.parametrize(
    "kw, match",
    [
        *(({"state_file": name}, "state_file") for name in ("", "  ")),
        *(
            ({"shard": shard, "state_file": "s.json"}, "shard")
            for shard in ((0, 0), (2, 2), (-1, 1), (3, 3), (-1, 2), (5, 3))
        ),
        *(
            ({"experiment_tag": tag}, "EC2_EXPERIMENT_TAG")
            for tag in ("", "team/run", "../x", "a b", "..", "x" * 129)
        ),
    ],
)
def test_bad_settings_are_refused_at_construction(kw: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        build(**kw)


def test_safe_tags_are_accepted() -> None:
    for tag, lane in (
        ("induction-scaling", None),
        ("scaling-glm-4.7", None),
        ("induction-scaling-s0of3", "-s0of3"),
        ("x" * 128, None),
    ):
        assert validate_experiment_tag(tag, lane) is None


def test_the_info_arms_have_no_shared_default() -> None:
    without_info_types = {
        "notebook_dir": "somewhere",
        "archetype_tags": {},
        "make_quizzes": make_quizzes,
    }
    with pytest.raises(TypeError):
        Experiment(**without_info_types)


def test_the_archetype_tags_are_a_snapshot() -> None:
    tags = {"stub-model": "decode"}
    exp = build(archetype_tags=tags)
    tags["stub-model"] = "changed"
    assert exp.archetype_tags == {"stub-model": "decode"}


def test_each_experiment_exports_its_own_tag_and_state_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two shards sharing a tag or a state file would clobber each other's box."""
    monkeypatch.setattr(
        os, "environ", {**os.environ, "EC2_EXPERIMENT_TAG": "scaling-driver"}
    )
    monkeypatch.setattr(
        "smolbench.hosting.lifecycle.agent_status", lambda: dict(os.environ)
    )
    built = [
        (build(**kw), tag)
        for kw, tag in (
            ({}, "scaling-driver"),
            ({"experiment_tag": "scaling-a"}, "scaling-a"),
            ({"shard": (0, 2)}, "scaling-driver-s0of2"),
            ({"shard": (1, 2)}, "scaling-driver-s1of2"),
            (
                {"experiment_tag": "scaling-model-s0of2", "shard": (0, 2)},
                "scaling-model-s0of2",
            ),
        )
    ]
    # Exported before every call, whichever experiment ran last.
    for exp, tag in (*built, *built):
        env = exp.agent_status()
        assert exp.experiment_tag == env["EC2_EXPERIMENT_TAG"] == tag
        assert env["EC2_STATE_FILE"] == str(
            repo_root() / f".ec2_state_{tag}.json"
        )
        assert env["INFERENCE_PROVIDER"] == "ec2"
    del os.environ["EC2_EXPERIMENT_TAG"]
    assert (
        build().experiment_tag == "induction-scaling"
    )  # the study's standalone tag


def test_sync_down_delegates_to_the_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exp = build()
    monkeypatch.setattr(type(exp.harness), "sync_down", lambda self: 7)
    assert exp.sync_down() == 7


def test_shards_partition_the_seeds() -> None:
    assert build(n_replicates=5, shard=(1, 2), state_file="s.json").seeds == (
        1,
        3,
    )
    assert build(n_replicates=5, shard=(0, 2), state_file="s.json").seeds == (
        0,
        2,
        4,
    )
    assert build(n_replicates=5).seeds == (0, 1, 2, 3, 4)

    unsharded = build().seeds
    for count in (1, 2, 3, 4, 7, 30):
        shards = [
            build(shard=(index, count), state_file="s.json").seeds
            for index in range(count)
        ]
        collected = [seed for shard in shards for seed in shard]
        assert sorted(collected) == sorted(unsharded)
        assert len(collected) == len(set(collected))
        sizes = [len(shard) for shard in shards]
        assert max(sizes) - min(sizes) <= 1
        for index, shard in enumerate(shards):
            assert all(seed % count == index for seed in shard)
