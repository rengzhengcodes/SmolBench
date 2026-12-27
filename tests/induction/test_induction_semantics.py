"""Induction generators: answers and lengths, and malformed configurations.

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
SIX_LABELS = [*FOUR_LABELS, "eeeee", "ffffff"]
ZERO_ONLY = {"zero": CONDITIONS["zero"]}
#: The study's nine harmonics plus divisors of their lcm, 2520, which keep the
# sequence length.
DIVISORS = (*range(1, 10), 2520, 1260, 840, 630, 504)


@pytest.mark.parametrize(
    "n, labels, trues",
    [
        # 12 positions x 3 rules: 13 true and 23 false pairs, both capped at 10
        (4, FOUR_LABELS, 10),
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
        # default periods 1..n: their lcm, not their product
        (4, FOUR_LABELS, None, None, 12),
        (6, SIX_LABELS, (1, 2, 3, 7, 11, 13), None, prod((2, 3, 7, 11, 13))),
        (14, 14, DIVISORS, 2520, 2520),
    ],
)
def test_numeric_answers_count_the_positions_a_label_occupies(
    n, labels, periods, expect_seq_len, seq_len
):
    given = {"periods": periods, "expect_seq_len": expect_seq_len}
    cfg = PeriodicConfig(n=n, labels=labels, seed=11, **given)
    period_to_label, pos_to_compound = cfg.generate_sequence()
    assert list(period_to_label) == sorted(periods or range(1, n + 1))
    assert max(pos_to_compound) == len(pos_to_compound) == seq_len
    assert seq_len == lcm(*period_to_label)
    label_to_period = {name: k for k, name in period_to_label.items()}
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
        listed = [names.split("|") for names in pos_to_compound.values()]
        assert q.answer == sum(label in names for names in listed)


def test_labels_follow_ascending_periods_whatever_order_the_caller_wrote():
    ordered, shuffled = (
        PeriodicConfig(n=4, labels=FOUR_LABELS, seed=13, periods=p)
        for p in ((1, 2, 7, 11), (11, 1, 7, 2))
    )
    assert ordered.generate_sequence() == shuffled.generate_sequence()


def test_labels_beyond_the_int64_sample_space_are_refused():
    charset, message = string.ascii_lowercase, r"26\*\*14 exceeds the int64"
    longest = random_labels(2, 0, charset, min_length=13)
    assert {len(label) for label in longest} == {13}
    with pytest.raises(ValueError, match=message + " sample space"):
        random_labels(2, 0, charset, min_length=14)


@pytest.mark.parametrize(
    "n, periods, expect_seq_len, match",
    [
        # gcd(2, 4) = 2 would silently shrink the sequence to lcm 20, not the
        # product 40.
        (4, (1, 2, 4, 5), None, "pairwise coprime"),
        (4, (1, 2, 3), None, "must equal n"),
        (4, (1, 3, 3, 5), None, "distinct"),
        (10, (*range(1, 10), 11), 2520, r"lcm\(periods\) is 27720"),
        (3, (1, 2, 4), 2520, "not the declared expect_seq_len"),
        (4, None, 60, "only means something alongside"),
        *(
            (2, p, None, re.escape(f"Periods must be integers, got {p}."))
            for p in [(2.9, 5.2), (2, 5.0), (np.array(2.9), 5)]
        ),
    ],
)
def test_period_validation(n, periods, expect_seq_len, match):
    given = {"periods": periods, "expect_seq_len": expect_seq_len}
    with pytest.raises(ValueError, match=match):
        PeriodicConfig(n=n, labels=n, seed=3, **given)


def test_label_validation():
    with pytest.raises(ValueError, match="Labels must be distinct"):
        PeriodicConfig(n=3, labels=("dup", "dup", "zzz"), seed=3)
    # It would collide with _verify_no_range_leak's scan for the length.
    with pytest.raises(ValueError, match="contains a digit"):
        PeriodicConfig(n=4, labels=("a", "b", "x12", "d"), seed=3)


def _render(
    range_free=RANGE_FREE_TMPL,
    cfg=PeriodicConfig(n=4, labels=4, seed=3),
    query_gen=numeric_count_query_gen,
    **kwargs,
):
    prompter = Prompter(NUM_TMPL, query_gen, range_free)
    return list(
        get_periodic_prompts(cfg, prompter, tokenizer=StubTokenizer(), **kwargs)
    )


def test_every_arm_is_rendered_in_mapping_order_with_its_token_count():
    rendered = _render()
    assert len(rendered) == 4
    for q in rendered:
        assert list(q.prompts) == list(q.token_counts) == list(CONDITIONS)
        counts = map(StubTokenizer().count, q.prompts.values())
        assert list(q.token_counts.values()) == list(counts)
        assert q.token_counts["noise_intens"] == q.token_counts["extens"]
    quizzes = quizzes_from_prompts(rendered, Numeric, CONDITIONS)
    assert list(quizzes) == ["intens", "extens", "noise_intens", "zero"]
    assert {len(quiz) for quiz in quizzes.values()} == {4}
    # ``conditions`` alone decides which arms are rendered.
    only = _render(None, conditions={"intens": CONDITIONS["intens"]})
    assert [list(q.prompts) for q in only] == [["intens"]] * 4


def test_the_zero_arm_states_no_range_and_leaks_no_answer():
    cfg = PeriodicConfig(n=6, labels=6, seed=5)
    rendered = _render(cfg=cfg)
    seq_len = max(cfg.generate_sequence()[1])
    # The range must be an answer for the leak check to mean anything.
    assert seq_len in [q.answer for q in rendered]
    for q in rendered:
        stated = set(map(int, re.findall(r"\d+", q.prompts["zero"])))
        assert not {seq_len, q.answer} & stated


def test_a_single_digit_range_does_not_refuse_a_range_free_template():
    """Ordinary numbering prose may share a digit with a tiny range."""
    counting = string.Template(
        "$positive_info\nPositions are counted starting from 1. "
        "How many positions include '$label'?"
    )
    cfg = PeriodicConfig(n=1, labels=1, seed=3)
    [q] = _render(counting, cfg, conditions=ZERO_ONLY)
    assert "counted starting from 1" in q.prompts["zero"]


def _how_many(text):
    return {"range_free": string.Template("$positive_info\nHow many " + text)}


def _no_range_query(*_):
    return [({"label": "ab"}, 1)]


def _padded_to(target):
    context = CONDITIONS["noise_intens"].context
    padded = Condition(context=context, match_tokens_to=target)
    return {"conditions": dict(CONDITIONS, noise_intens=padded)}


@pytest.mark.parametrize(
    "kwargs, error, match",
    [
        # A range-free template that states the range, or is missing.
        ({"range_free": NUM_TMPL}, ValueError, "seq_len"),
        ({"range_free": None}, ValueError, "range_free_template is None"),
        # A query without the range, under the zero arm.
        (
            {"query_gen": _no_range_query, "conditions": ZERO_ONLY},
            KeyError,
            "seq_len",
        ),
        # A placeholder that the query cannot fill; a literal dollar is $$.
        (_how_many("include '$lable'?"), KeyError, "lable"),
        (
            _how_many("$5 labels include '$label'?"),
            ValueError,
            "Invalid placeholder",
        ),
        # A token target absent from the mapping, or itself padded.
        (_padded_to("nope"), ValueError, "nope"),
        (_padded_to("noise_intens"), ValueError, "noise_intens"),
    ],
)
def test_a_prompt_that_cannot_be_rendered_is_refused(kwargs, error, match):
    with pytest.raises(error, match=match):
        _render(**kwargs)
