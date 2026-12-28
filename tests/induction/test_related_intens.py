"""The ``related_intens`` arm: ``intens``, irrelevant rules, then whitespace."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import itertools
import math
import re

import pytest
from conftest import StubTokenizer
from tests.induction._periodic import NUMERIC_PROMPTER, POSITIVE_ARMS

from smolbench.induction import periodic
from smolbench.induction.periodic import (
    ABLATION_CONDITIONS,
    Condition,
    PeriodicConfig,
    get_periodic_prompts,
    numeric_count_query_gen,
    related_rule_lines,
)

RULE = r"Every (\d+) positions write ([a-z]+)\.\n"
ALL_ARMS = {**POSITIVE_ARMS, **ABLATION_CONDITIONS}


class WordyTokenizer(StubTokenizer):
    """Three characters per word token, not four, so other line counts fit."""

    word_chars = 3


class NewlineMergeTokenizer(StubTokenizer):
    """A newline run with other whitespace costs one extra.

    So some remainders are unreachable.
    """

    name = "newline-merge"

    def space_cost(self, run: str) -> int:
        return math.ceil(len(run) / 2) + ("\n" in run and set(run) != {"\n"})


def render(cfg, tokenizer, conditions=ALL_ARMS):
    return list(
        get_periodic_prompts(
            cfg, NUMERIC_PROMPTER, tokenizer=tokenizer, conditions=conditions
        )
    )


def lengths_match(tok, q):
    """Whether ``related_intens`` has the token count of ``extens``."""
    return tok.count(q.prompts["related_intens"]) == tok.count(
        q.prompts["extens"]
    )


def added_text(q):
    """The rule lines, then the whitespace, that the arm adds to ``intens``."""
    intens, related = q.prompts["intens"], q.prompts["related_intens"]
    rules_end, question = intens.index("\nQ:"), related.rindex("\nQ:")
    assert related.startswith(intens[:rules_end])
    assert related[question:] == intens[rules_end:]
    added = related[rules_end:question]
    pad = re.sub(rf"\A(?:{RULE})*", "", added)
    assert not pad.strip(), "only rule lines and whitespace may be added"
    return added.removesuffix(pad), pad


def test_stream_is_seeded_and_exhausts_the_shortest_unrelated_labels_first():
    cfg = PeriodicConfig(n=9, labels=9, seed=3)
    period_to_label, _ = cfg.generate_sequence()
    real = tuple(period_to_label.values())
    assert {len(label) for label in real} == {2}
    pool = (26**2 - 9) * 9  # every permitted two-letter label at every period
    streams = (related_rule_lines(period_to_label, seed) for seed in (3, 3, 4))
    lines, again, other = (
        list(itertools.islice(stream, pool + 500)) for stream in streams
    )
    assert lines == again != other
    assert len(set(lines)) == len(lines)
    pairs = [(int(k), label) for k, label in re.findall(RULE, "".join(lines))]
    # The same renderer as the real rules, so the form cannot drift.
    assert lines == [
        periodic._render_intensional({k: label}) for k, label in pairs
    ]
    assert {k for k, _ in pairs} == set(period_to_label)
    drawn = {label for _, label in pairs}
    assert not [(x, r) for x in drawn for r in real if r in x or x in r]
    assert [len(label) for _, label in pairs] == [2] * pool + [3] * 500


@pytest.mark.parametrize(
    "rules, match",
    [({}, None), ({2: "ab", 3: "abc"}, "length"), ({2: "aB", 3: "cd"}, None)],
)
def test_stream_rejects_rules_it_cannot_imitate(rules, match):
    with pytest.raises(ValueError, match=match):
        next(related_rule_lines(rules, 0))


def test_a_filler_needs_a_token_target():
    with pytest.raises(ValueError, match="match_tokens_to"):
        Condition(context=lambda c: c.intensional, filler=related_rule_lines)


@pytest.mark.parametrize("seed", (0, 5))
def test_every_tokenizer_takes_an_exact_prefix_of_one_stream(seed):
    cfg = PeriodicConfig(n=7, labels=7, seed=seed)
    sequence = cfg.generate_sequence()
    stream = list(itertools.islice(related_rule_lines(sequence[0], seed), 5000))
    line_counts = []
    for tok in (StubTokenizer(), WordyTokenizer()):
        queries = render(cfg, tok)
        assert [q.answer for q in queries] == [
            answer for _, answer in numeric_count_query_gen(*sequence, seed)
        ]
        for q in queries:
            counted = {q.token_counts[a] for a in ("related_intens", "extens")}
            assert lengths_match(tok, q)
            assert counted == {tok.count(q.prompts["extens"])}
        added = [added_text(q)[0] for q in queries]
        line_counts.append([text.count("\n") for text in added])
        assert all(line_counts[-1]) and added == [
            "".join(stream[:n]) for n in line_counts[-1]
        ]
    assert line_counts[0] != line_counts[1]


def test_a_rendered_prompt_continues_with_longer_labels():
    # One-letter labels: 23 permitted labels x 3 periods = 69 lines, far short
    # of the 1001-line listing.
    cfg = PeriodicConfig(n=3, labels=tuple("abc"), periods=(7, 11, 13), seed=4)
    tok = StubTokenizer()
    for q in render(cfg, tok):
        assert lengths_match(tok, q)
        labels = [label for _, label in re.findall(RULE, added_text(q)[0])]
        longer = len(labels) - 69
        assert longer > 0
        assert [len(label) for label in labels] == [1] * 69 + [2] * longer
        assert not set("abc") & set("".join(labels))


@pytest.mark.parametrize("lines, fit", [(200, 100), (40, 40)])
def test_filler_lines_that_reach_the_target_exactly_or_end_early_all_fit(
    lines, fit
):
    state = periodic._FillerState(iter(["line"] * lines))
    assert (
        periodic._largest_fitting_count("arm", lambda n: n, 100, state) == fit
    )


def test_filler_failures_name_the_condition():
    tok, state = NewlineMergeTokenizer(), periodic._FillerState(iter(()))
    arm = ABLATION_CONDITIONS["related_intens"]
    rule = "Every 2 positions write ab.\n"

    def fill(target):
        return periodic._render_with_filler(
            "arm", arm, "{}\nQ:".format, rule, target, tok, " \t", state
        )

    base = tok.count(rule + "\nQ:")
    assert fill(base) == rule + "\nQ:"
    for target, message in (
        (
            base - 1,
            f"the rules alone are {base} tokens, over the 'extens' target of "
            rf"{base - 1}\.",
        ),
        (
            base + 1,
            "no prompt of 0 filler lines or up to 3 fewer could be padded to "
            f"the target of {base + 1} tokens",
        ),
    ):
        with pytest.raises(ValueError, match=f"condition 'arm': {message}"):
            fill(target)
    # A count that changes between calls is the only way to break the bracketed
    # search.
    drifting = itertools.chain((0, 200), itertools.repeat(0))
    state = periodic._FillerState(iter("abc"))
    state.last_fit = 1
    message = "condition 'arm': token count is not monotone"
    with pytest.raises(ValueError, match=message):
        periodic._largest_fitting_count(
            "arm", lambda _: next(drifting), 100, state
        )


def test_drop_back_reaches_exact_count_when_one_token_remainder_is_unreachable(
    monkeypatch,
):
    unreachable = []
    real_pad = periodic.token_matched_noise_prompt

    def recording_pad(*args, **kwargs):
        try:
            return real_pad(*args, **kwargs)
        except ValueError as err:
            unreachable.append(err)
            raise

    monkeypatch.setattr(periodic, "token_matched_noise_prompt", recording_pad)
    tok = NewlineMergeTokenizer()
    # Rule lines cost 14 tokens here; with these periods the largest fitting
    # count leaves exactly one.
    cfg = PeriodicConfig(n=3, labels=3, seed=0, periods=(4, 5, 7))
    for q in render(cfg, tok):
        assert lengths_match(tok, q)
        added, pad = added_text(q)
        assert pad, "after the drop-back the remainder is whitespace"
        # One more stream line would have fitted under the target: the arm
        # dropped back.
        stream = related_rule_lines(cfg.generate_sequence()[0], 0)
        next_line = next(itertools.islice(stream, added.count("\n"), None))
        related = q.prompts["related_intens"]
        longer = related.replace(added + pad, added + next_line, 1)
        assert tok.count(longer) <= tok.count(q.prompts["extens"])
    assert unreachable, "the case must exercise an unreachable remainder"


PUBLISHED_ARMS = ("intens", "extens", "noise_intens", "zero")


@pytest.fixture(name="run_study", scope="module")
def fixture_run_study(run_study):
    """The shared driver under the offline tokenizer."""
    run_study.for_model = lambda _model: StubTokenizer()
    return run_study


@pytest.mark.parametrize("seed", (0, 1, 2, 29))
def test_opting_into_the_ablation_arm_changes_no_published_arm(run_study, seed):
    default = run_study.make_quizzes(seed, "deepseek-v3.1")
    assert tuple(default) == PUBLISHED_ARMS
    conditions = {**run_study.CONDITIONS, **ABLATION_CONDITIONS}
    merged = run_study.make_quizzes(
        seed, "deepseek-v3.1", conditions=conditions
    )
    assert tuple(merged) == (*PUBLISHED_ARMS, "related_intens")
    for arm in PUBLISHED_ARMS:
        assert merged[arm] == default[arm], arm
    assert [q.answer for q in merged["related_intens"]] == [
        q.answer for q in merged["intens"]
    ]
