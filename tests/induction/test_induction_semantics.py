"""Induction generators: recomputed answers and lengths, and refusals.

The refusals are of malformed configurations.

Answers are recomputed from the rendered question, so wrong but self-consistent
generation fails.
"""

import re
import string
from math import lcm, prod

import numpy as np
import pytest
from conftest import StubTokenizer
from tests.induction._periodic import TOF_PROMPTER, build_quizzes

from smolbench.common import Numeric, ToF
from smolbench.induction.periodic import (
    CONDITIONS,
    MAX_QUERIES_PER_POLARITY,
    Condition,
    PeriodicConfig,
    Prompter,
    get_periodic_prompts,
    numeric_count_query_gen,
    quizzes_from_prompts,
    random_labels,
)

NUM_TMPL = string.Template(
    "$positive_info\nHow many of positions 1..$seq_len include '$label'?"
)
RANGE_FREE_TMPL = string.Template(
    "$positive_info\nHow many positions include '$label'?"
)
FOUR_LABELS = ["a", "bb", "ccc", "dddd"]
#: The study's nine harmonics plus divisors of their lcm, 2520, which keep the
# sequence length.
DIVISORS = (*range(1, 10), 2520, 1260, 840, 630, 504)


@pytest.mark.parametrize(
    "n, labels, trues",
    [
        # 12 positions x 3 rules: 13 true and 23 false pairs, both capped at 10
        (
            4,
            FOUR_LABELS,
            10,
        ),
        (3, 3, 5),  # 6 positions x 2 rules: 5 true and 7 false pairs
        (2, 2, 1),
        (1, 1, 0),  # the period-1 rule holds everywhere, so it is never asked
    ],
)
def test_true_false_answers_match_the_divisibility_rule(n, labels, trues):
    cfg = PeriodicConfig(n=n, labels=labels, seed=7)
    label_to_period = {
        label: period for period, label in cfg.generate_sequence()[0].items()
    }
    quizzes = build_quizzes(cfg, StubTokenizer(), TOF_PROMPTER)
    intens = quizzes["intens"]
    assert MAX_QUERIES_PER_POLARITY == 10
    assert [q.answer for q in intens] == [True] * trues + [False] * trues
    assert len({q.prompt for q in intens}) == 2 * trues, "no question repeats"
    for q in intens:
        assert isinstance(q, ToF)
        pos, label = re.search(
            r"Does position (\d+) include '(\w+)'\?", q.prompt
        ).groups()
        assert label_to_period[label] != 1
        assert q.answer is (int(pos) % label_to_period[label] == 0)
    for arm in ("extens", "noise_intens"):
        assert [q.answer for q in quizzes[arm]] == [q.answer for q in intens]


@pytest.mark.parametrize(
    "n, labels, periods, expect_seq_len, seq_len",
    [
        (
            4,
            FOUR_LABELS,
            None,
            None,
            12,
        ),  # default periods 1..n: their lcm, not their product
        (
            6,
            [*FOUR_LABELS, "eeeee", "ffffff"],
            (1, 2, 3, 7, 11, 13),
            None,
            prod((2, 3, 7, 11, 13)),
        ),
        (14, 14, DIVISORS, 2520, 2520),
    ],
)
def test_numeric_answers_count_the_positions_a_label_occupies(
    n, labels, periods, expect_seq_len, seq_len
):
    cfg = PeriodicConfig(
        n=n,
        labels=labels,
        seed=11,
        periods=periods,
        expect_seq_len=expect_seq_len,
    )
    period_to_label, pos_to_compound = cfg.generate_sequence()
    assert list(period_to_label) == sorted(periods or range(1, n + 1))
    assert (
        max(pos_to_compound)
        == len(pos_to_compound)
        == seq_len
        == lcm(*period_to_label)
    )
    label_to_period = {
        label: period for period, label in period_to_label.items()
    }
    quiz = build_quizzes(cfg, StubTokenizer())["intens"]
    assert len(quiz) == n
    for q in quiz:
        stated, label = re.search(
            r"positions 1\.\.(\d+) include '(\w+)'", q.prompt
        ).groups()
        assert int(stated) == seq_len
        assert q.answer == sum(
            pos % label_to_period[label] == 0 for pos in range(1, seq_len + 1)
        )
        assert q.answer == sum(
            label in compound.split("|")
            for compound in pos_to_compound.values()
        )


def test_labels_follow_ascending_periods_whatever_order_the_caller_wrote():
    ordered, shuffled = (
        PeriodicConfig(
            n=4, labels=FOUR_LABELS, seed=13, periods=p
        ).generate_sequence()
        for p in ((1, 2, 7, 11), (11, 1, 7, 2))
    )
    assert ordered == shuffled


def test_labels_beyond_the_int64_sample_space_are_refused():
    assert {
        len(x)
        for x in random_labels(2, 0, string.ascii_lowercase, min_length=13)
    } == {13}
    with pytest.raises(
        ValueError, match=r"26\*\*14 exceeds the int64 sample space"
    ):
        random_labels(2, 0, string.ascii_lowercase, min_length=14)


@pytest.mark.parametrize(
    "kwargs, match",
    [
        # gcd(2, 4) = 2 would silently shrink the sequence to lcm 20, not the
        # product 40.
        ({"n": 4, "labels": 4, "periods": (1, 2, 4, 5)}, "pairwise coprime"),
        ({"n": 4, "labels": 4, "periods": (1, 2, 3)}, "must equal n"),
        ({"n": 3, "labels": ("dup", "dup", "zzz")}, "Labels must be distinct"),
        ({"n": 4, "labels": 4, "periods": (1, 3, 3, 5)}, "distinct"),
        # A digit in a label would collide with _verify_no_range_leak's scan for
        # the sequence length.
        ({"n": 4, "labels": ("a", "b", "x12", "d")}, "contains a digit"),
        (
            {
                "n": 10,
                "labels": 10,
                "periods": (*range(1, 10), 11),
                "expect_seq_len": 2520,
            },
            r"lcm\(periods\) is 27720",
        ),
        (
            {"n": 3, "labels": 3, "periods": (1, 2, 4), "expect_seq_len": 2520},
            "not the declared expect_seq_len",
        ),
        (
            {"n": 4, "labels": 4, "expect_seq_len": 60},
            "only means something alongside",
        ),
    ],
)
def test_period_validation(kwargs, match):
    with pytest.raises(ValueError, match=match):
        PeriodicConfig(seed=3, **kwargs)


@pytest.mark.parametrize("periods", [(2.9, 5.2), (2, 5.0), (np.array(2.9), 5)])
def test_periods_that_are_not_integers_are_refused(periods):
    with pytest.raises(
        ValueError, match=re.escape(f"Periods must be integers, got {periods}.")
    ):
        PeriodicConfig(n=2, labels=2, seed=3, periods=periods)


def _render(
    range_free_template=RANGE_FREE_TMPL,
    cfg=PeriodicConfig(n=4, labels=4, seed=3),
    **kwargs,
):
    prompter = Prompter(
        NUM_TMPL,
        numeric_count_query_gen,
        range_free_template=range_free_template,
    )
    return list(
        get_periodic_prompts(cfg, prompter, tokenizer=StubTokenizer(), **kwargs)
    )


def test_every_arm_is_rendered_in_mapping_order_with_its_token_count():
    rendered = _render()
    assert len(rendered) == 4
    for q in rendered:
        assert list(q.prompts) == list(q.token_counts) == list(CONDITIONS)
        assert dict(q.token_counts) == {
            arm: StubTokenizer().count(prompt)
            for arm, prompt in q.prompts.items()
        }
        assert q.token_counts["noise_intens"] == q.token_counts["extens"]
    quizzes = quizzes_from_prompts(rendered, Numeric, CONDITIONS)
    assert list(quizzes) == ["intens", "extens", "noise_intens", "zero"]
    assert {len(quiz) for quiz in quizzes.values()} == {4}
    # ``conditions`` alone decides which arms are rendered.
    only = _render(
        range_free_template=None, conditions={"intens": CONDITIONS["intens"]}
    )
    assert [list(q.prompts) for q in only] == [["intens"]] * 4


def test_the_zero_arm_states_no_range_and_leaks_no_answer():
    cfg = PeriodicConfig(n=6, labels=6, seed=5)
    rendered = _render(cfg=cfg)
    seq_len = max(cfg.generate_sequence()[1])
    assert seq_len in [
        q.answer for q in rendered
    ], "the range must be an answer for the leak check to mean anything"
    for q in rendered:
        assert not {seq_len, q.answer} & {
            int(x) for x in re.findall(r"\d+", q.prompts["zero"])
        }


def test_a_single_digit_range_does_not_refuse_a_range_free_template():
    """Numbering prose that shares a digit with a tiny range is not a leak.

    The numbering prose is ordinary.
    """
    counting = string.Template(
        "$positive_info\nPositions are counted starting from 1. "
        "How many positions include '$label'?"
    )
    [q] = _render(
        counting,
        cfg=PeriodicConfig(n=1, labels=1, seed=3),
        conditions={"zero": CONDITIONS["zero"]},
    )
    assert "counted starting from 1" in q.prompts["zero"]


@pytest.mark.parametrize(
    "template, match",
    ((NUM_TMPL, "seq_len"), (None, "range_free_template is None")),
)
def test_a_range_free_template_that_is_missing_or_states_the_range_is_refused(
    template, match
):
    with pytest.raises(ValueError, match=match):
        _render(range_free_template=template)


def test_a_query_without_the_range_is_refused_under_the_zero_arm():
    prompter = Prompter(
        NUM_TMPL,
        lambda *_: [({"label": "ab"}, 1)],
        range_free_template=RANGE_FREE_TMPL,
    )
    with pytest.raises(KeyError, match="seq_len"):
        list(
            get_periodic_prompts(
                PeriodicConfig(n=4, labels=4, seed=3),
                prompter,
                tokenizer=StubTokenizer(),
                conditions={"zero": CONDITIONS["zero"]},
            )
        )


@pytest.mark.parametrize(
    "question, error, match",
    [
        ("How many include '$lable'?", KeyError, "lable"),
        # A literal dollar is written $$.
        (
            "How many $5 labels include '$label'?",
            ValueError,
            "Invalid placeholder",
        ),
    ],
)
def test_a_placeholder_that_the_query_cannot_fill_is_refused(
    question, error, match
):
    with pytest.raises(error, match=match):
        _render(
            range_free_template=string.Template("$positive_info\n" + question)
        )


@pytest.mark.parametrize(
    "target", ("nope", "noise_intens")
)  # absent from the mapping, or itself padded
def test_a_bad_token_target_is_refused(target):
    padded = Condition(
        context=CONDITIONS["noise_intens"].context, match_tokens_to=target
    )
    with pytest.raises(ValueError, match=target):
        _render(conditions=dict(CONDITIONS, noise_intens=padded))
