"""The pattern settings of a run: their rules, their transport, their name."""

import pytest
from pydantic import ValidationError

from smolbench.common.study_config import load_study_config
from smolbench.induction.pattern_options import (
    PATTERN_ENV,
    PUBLISHED,
    PatternOptions,
)
from smolbench.induction.periodic import PeriodicConfig

NAME = "induction-other"
LABELS = ["fizz", "buzz", "a,b", "c", "d d", "e", "g", "h", "ij"]
#: Nine divisors of 720, which is also their least common multiple.
PERIODS = [1, 2, 3, 5, 8, 9, 16, 45, 720]
LAST_SEED = load_study_config().study.all_seeds[-1]


def test_the_default_is_the_published_pattern():
    for seed in (0, 1, LAST_SEED):
        published = PeriodicConfig(n=9, labels=9, seed=seed)
        assert PUBLISHED.config(9, seed) == published
    assert PatternOptions(sep="|") == PUBLISHED, "spelling a default out"
    assert PUBLISHED.results_name == "induction"
    assert PUBLISHED.default_tag == "induction-scaling"
    assert PUBLISHED.to_env() == ""


def _refused(**keys) -> str:
    with pytest.raises(ValidationError) as caught:
        PatternOptions(**keys)
    return str(caught.value)


@pytest.mark.parametrize(
    "keys, message",
    [
        ({"periods": PERIODS}, "periods needs expect_seq_len"),
        ({"periods": [0, *PERIODS[1:]], "expect_seq_len": 720}, "positive"),
        ({"periods": [-1, *PERIODS[1:]], "expect_seq_len": 720}, "positive"),
        ({"periods": PERIODS[1:], "expect_seq_len": 720}, "must equal n"),
        ({"periods": PERIODS, "expect_seq_len": 721}, "not the declared"),
        ({"periods": [1.0, *PERIODS[1:]], "expect_seq_len": 720}, "integer"),
        ({"expect_seq_len": 2520}, "only means something alongside"),
        ({"labels": LABELS[1:]}, "must equal n"),
        ({"labels": [LABELS[1], *LABELS[1:]]}, "must be distinct"),
        ({"labels": ["fiz2", *LABELS[1:]]}, "contains a digit"),
        ({"labels": ["", *LABELS[1:]]}, "part of another label"),
        ({"labels": ["buz", *LABELS[1:]]}, "part of another label"),
        ({"labels": LABELS, "sep": ","}, "contains the separator"),
        ({"sep": ""}, "contains the separator"),
        ({"separator": ";"}, "Extra inputs"),
    ],
)
def test_a_bad_value_is_refused_whatever_the_name(keys, message):
    assert message in _refused(**keys, experiment=NAME)


def test_a_separator_inside_one_seeds_random_labels_is_refused():
    """Found by the last seed's quiz, it would stop a run on a billed box."""
    earlier = {
        label
        for seed in range(LAST_SEED)
        for label in PUBLISHED.config(9, seed).labels
    }
    sep = next(
        label
        for label in PUBLISHED.config(9, LAST_SEED).labels
        if label not in earlier
    )
    assert "contains the separator" in _refused(sep=sep, experiment=NAME)


@pytest.mark.parametrize(
    "keys",
    [
        {"periods": PERIODS, "expect_seq_len": 720},
        # The published periods, spelled out: refused by the same rule.
        {"periods": [*range(1, 10)], "expect_seq_len": 2520},
        {"labels": LABELS},
        {"sep": ";"},
    ],
)
def test_another_pattern_needs_a_name_of_its_own(keys):
    assert "experiment must name" in _refused(**keys)
    for name in (
        "induction",
        "induction-",
        "deduction",
        "induction-a/b",
        "induction-..",
        "induction-x\n",
        "Induction-x",
        "",
    ):
        assert "String should match pattern" in _refused(
            **keys, experiment=name
        )
    options = PatternOptions(**keys, experiment=NAME)
    assert options.results_name == options.default_tag == NAME


@pytest.mark.parametrize("suffix", ["", "-gemma-4-12b-s0of3"])
def test_a_name_that_tags_the_published_boxes_is_refused(suffix):
    """The name is the default EC2 tag, by which a run finds its box."""
    name = PUBLISHED.default_tag + suffix
    assert "published study's boxes" in _refused(experiment=name, sep=";")
    assert PatternOptions(experiment="induction-scaling2", sep=";")


def test_a_name_without_another_pattern_is_refused():
    """The published prompts would land among the other pattern's results."""
    assert "published value" in _refused(experiment=NAME)
    assert "published value" in _refused(experiment=NAME, sep="|")


def test_the_variable_carries_every_value_unchanged(monkeypatch):
    options = PatternOptions(
        experiment=NAME,
        periods=PERIODS,
        expect_seq_len=720,
        labels=[*LABELS[:-1], "ï'\"\\"],
        sep=" \n;",
    )
    monkeypatch.setenv(PATTERN_ENV, options.to_env())
    assert PatternOptions.from_env() == options
    for unset in ("", " "):
        monkeypatch.setenv(PATTERN_ENV, unset)
        assert PatternOptions.from_env() == PUBLISHED
    monkeypatch.delenv(PATTERN_ENV)
    assert PatternOptions.from_env() == PUBLISHED
    for bad in ("not json", '{"sep": ";"}', '{"seperator": ";"}', "[]"):
        monkeypatch.setenv(PATTERN_ENV, bad)
        with pytest.raises(SystemExit, match=f"^{PATTERN_ENV}="):
            PatternOptions.from_env()
