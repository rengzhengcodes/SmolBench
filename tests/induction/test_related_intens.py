"""The ``related_intens`` arm: rules, irrelevant rule lines and whitespace.

The rules are the intensional ones; the whitespace goes up to ``extens``.
"""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import hashlib
import itertools
import math
import re

import pytest
from conftest import StubTokenizer
from tests.induction._periodic import NUMERIC_PROMPTER, POSITIVE_ARMS

from smolbench.induction import periodic
from smolbench.induction.periodic import (
    CONDITIONS,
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
    """The stub with three characters per word token instead of four.

    So other line counts fit.
    """

    word_chars = 3


class NewlineMergeTokenizer(StubTokenizer):
    """Whitespace with a newline plus other characters costs one extra.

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


def added_text(q) -> tuple[str, str]:
    """The text that ``related_intens`` adds to ``intens``.

    The rule lines come first, then the whitespace.
    """
    intens, related = q.prompts["intens"], q.prompts["related_intens"]
    rules_end, question = intens.index("\nQ:"), related.rindex("\nQ:")
    assert related.startswith(
        intens[:rules_end]
    ), "related must start with the intens rules"
    assert (
        related[question:] == intens[rules_end:]
    ), "the question text must be identical"
    added = related[rules_end:question]
    pad = re.sub(rf"\A(?:{RULE})*", "", added)
    assert not pad.strip(), (
        "only rule lines and then whitespace may sit between the rules and "
        "the question"
    )
    return added.removesuffix(pad), pad


def test_stream_is_seeded_and_exhausts_the_shortest_unrelated_labels_first():
    period_to_label, _ = PeriodicConfig(
        n=9, labels=9, seed=3
    ).generate_sequence()
    real = tuple(period_to_label.values())
    assert {len(label) for label in real} == {2}
    pool = (26**2 - 9) * 9  # every permitted two-letter label at every period
    lines, again, other = (
        list(
            itertools.islice(
                related_rule_lines(period_to_label, seed), pool + 500
            )
        )
        for seed in (3, 3, 4)
    )
    assert lines == again != other
    assert len(set(lines)) == len(lines)
    pairs = [(int(k), label) for k, label in re.findall(RULE, "".join(lines))]
    # The same renderer as the real rules, so the form cannot drift.
    assert lines == [
        periodic._render_intensional({k: label}) for k, label in pairs
    ]
    assert {k for k, _ in pairs} == set(period_to_label)
    assert not [
        label
        for _, label in pairs
        if any(r in label or label in r for r in real)
    ]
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


def test_the_review_arm_is_opt_in():
    assert tuple(CONDITIONS) == HEAD_ARMS and tuple(ABLATION_CONDITIONS) == (
        "related_intens",
    )
    arm = ABLATION_CONDITIONS["related_intens"]
    assert (arm.match_tokens_to, arm.filler, arm.omit_range) == (
        "extens",
        related_rule_lines,
        False,
    )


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
            assert (
                tok.count(q.prompts["related_intens"])
                == tok.count(q.prompts["extens"])
                == q.token_counts["related_intens"]
                == q.token_counts["extens"]
            )
        added = [added_text(q)[0] for q in queries]
        line_counts.append([text.count("\n") for text in added])
        assert all(line_counts[-1]) and added == [
            "".join(stream[:n]) for n in line_counts[-1]
        ]
    assert line_counts[0] != line_counts[1]


def test_a_rendered_prompt_continues_with_longer_labels():
    # One-letter labels: 23 permitted labels x 3 periods = 69 lines, far short
    # of the 1001-line listing.
    cfg = PeriodicConfig(
        n=3, labels=("a", "b", "c"), periods=(7, 11, 13), seed=4
    )
    tok = StubTokenizer()
    for q in render(cfg, tok):
        assert tok.count(q.prompts["related_intens"]) == tok.count(
            q.prompts["extens"]
        )
        labels = [label for _, label in re.findall(RULE, added_text(q)[0])]
        assert [len(label) for label in labels] == [1] * 69 + [2] * (
            len(labels) - 69
        ) and len(labels) > 69
        assert not set("abc") & set("".join(labels))


def test_the_filler_search_starts_from_the_previous_querys_line_count():
    """The calls for one replicate of nine questions are pinned.

    This is because each call tokenizes a whole prompt.
    """
    tok = StubTokenizer()
    render(PeriodicConfig(n=9, labels=9, seed=0), tok)
    assert tok.calls == 99


@pytest.mark.parametrize(
    "last_fit, fit, probes",
    [
        (None, 100, [64, 128, 96, 112, 104, 100, 102, 101]),
        (100, 100, [100, 101]),
        (160, 160, [160, 161]),
    ],
)
def test_the_filler_search_finds_the_crossing_nearest_its_start(
    last_fit, fit, probes
):
    """This count crosses the target of 100 at 100, at 160 and at 700.

    It does so however many lines are cached.
    """
    state, asked = periodic._FillerState(iter(["line"] * 2000)), []
    state.ensure(1024)
    state.last_fit = last_fit

    def count(n):
        asked.append(n)
        return (
            n
            if n <= 130
            else 90 if n <= 160 else 500 if n < 650 else 90 if n <= 700 else 600
        )

    assert periodic._largest_fitting_count("arm", count, 100, state) == fit
    assert asked == [*probes, fit, fit + 1]  # the last two check the bracket


@pytest.mark.parametrize(
    "available, fit", ((0, 0), (40, 40), (70, 70), (200, 100))
)
def test_a_stream_that_ends_first_gives_all_its_lines(available, fit):
    state = periodic._FillerState(iter(["line"] * available))
    assert (
        periodic._largest_fitting_count("arm", lambda n: n, 100, state) == fit
    )


def test_filler_failures_name_the_condition():
    tok, state = NewlineMergeTokenizer(), periodic._FillerState(iter(()))

    def fill(target):
        return periodic._render_with_filler(
            "arm",
            ABLATION_CONDITIONS["related_intens"],
            lambda text: text + "\nQ:",
            "Every 2 positions write ab.\n",
            target,
            tok,
            " \t",
            state,
        )

    base = tok.count("Every 2 positions write ab.\n\nQ:")
    assert fill(base) == "Every 2 positions write ab.\n\nQ:"
    with pytest.raises(
        ValueError,
        match=rf"condition 'arm': the rules alone are {base} tokens, "
        rf"over the 'extens' target of {base - 1}\.",
    ):
        fill(base - 1)
    with pytest.raises(
        ValueError,
        match=rf"condition 'arm': no prompt of 0 filler lines or up to 3 fewer "
        rf"could be padded to the target of {base + 1} tokens",
    ):
        fill(base + 1)
    # A count that changes between calls is the only way to break the bracketed
    # search.
    drifting = itertools.chain((0, 200), itertools.repeat(0))
    state = periodic._FillerState(iter("abc"))
    state.last_fit = 1
    with pytest.raises(
        ValueError, match="condition 'arm': token count is not monotone"
    ):
        periodic._largest_fitting_count(
            "arm", lambda n: next(drifting), 100, state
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
        related, extens = q.prompts["related_intens"], q.prompts["extens"]
        assert tok.count(related) == tok.count(extens)
        added, pad = added_text(q)
        assert pad, "after the drop-back the remainder is whitespace"
        # One more stream line would have fitted under the target: the arm
        # dropped back.
        next_line = next(
            itertools.islice(
                related_rule_lines(cfg.generate_sequence()[0], 0),
                added.count("\n"),
                None,
            )
        )
        assert tok.count(
            related.replace(added + pad, added + next_line, 1)
        ) <= tok.count(extens)
    assert unreachable, "the case must exercise an unreachable remainder"


#: Rows of seed, arm and sha256 over (prompt, NUL, repr(answer), NUL) at HEAD
#: c2ce6a6c, before the ablation arm existed.
_HEAD_ROWS = """\
0 intens cd2e591868fd53b3007d38b18d602d154df854f267e484f66e1d354322b8146a
0 extens 022295b01cfad23488c4f5994f43e0f47045a182286c7a14c8984e73b69f6421
0 noise_intens 293a5b55f037d20abcc5804f1e853c8a9ff926e9a00ae9172b4946a4f7a2dbf5
0 zero cfce4214e9e2c06a158d955955e0a8f76a20e44ec0f08f0e040edc4b8088f38b
1 intens 01560a61d6e4664c0ac015860130851e994fbe107ed6a9a06d4d03c3e3f33a53
1 extens 7f39a2e12fce5a889c64c0c4aaf0e2edea1ce23541aa0ae3683ff0ec03f50941
1 noise_intens 391085cdbdd7cc0161243ba0a0e6086566bd3e896a433076f27340d80fae6c18
1 zero b83ef5415ce792f95b84d4f66b52c2ae7de7abfbd9e144589f3282ec5e1fe1de
2 intens 4f25c78963a04b62f5aa14c11c07d1a16538bb738a72471bc708572c41387417
2 extens 398ddcc5e9eef495c8314a6b9bb8cb581176819822f50ff9c601f4f05b26712d
2 noise_intens 5d79b44b8bbc8beef2610db02d52626574d291cb45116b77fc0f1bac8e8b5be9
2 zero 91803a1fc505d28abe24f888157b07c1366b5d91417c0a289f6df0c9dd58a14d
29 intens 57cfc336762461b85adca0b07b3d5c15e20dbec5397242253a56664e9157238f
29 extens 4fd438c33dc1b23ebee40f4ba7e8f1def5071fc53f1760b0a8622b508721c064
29 noise_intens a370f726fe69e6245b10eea4778e3170548b071455d937b67aa80cb02a12ebfe
29 zero 7fd3e14b21a40af1f63530927250083c1c38b79f3300a4f6e81ba167fe6ee4cf
"""
HEAD_PINS = {
    (int(seed), arm): digest
    for seed, arm, digest in map(str.split, _HEAD_ROWS.splitlines())
}
HEAD_ARMS = ("intens", "extens", "noise_intens", "zero")


def _arm_hash(quiz) -> str:
    joined = b"".join(
        q.prompt.encode() + b"\0" + repr(q.answer).encode() + b"\0"
        for q in quiz
    )
    return hashlib.sha256(joined).hexdigest()


@pytest.fixture(name="run_study", scope="module")
def fixture_run_study(run_study):
    """The shared driver under the offline tokenizer."""
    run_study.for_model = lambda _model: StubTokenizer()
    return run_study


@pytest.mark.parametrize("seed", (0, 1, 2, 29))
def test_existing_arms_are_byte_identical_to_head(run_study, seed):
    default = run_study.make_quizzes(seed, "deepseek-v3.1")
    assert tuple(default) == HEAD_ARMS
    conditions = {**run_study.CONDITIONS, **ABLATION_CONDITIONS}
    merged = run_study.make_quizzes(
        seed, "deepseek-v3.1", conditions=conditions
    )
    assert tuple(merged) == (*HEAD_ARMS, "related_intens")
    for arm in HEAD_ARMS:  # opting into the ablation arm leaves these untouched
        assert (
            _arm_hash(default[arm])
            == _arm_hash(merged[arm])
            == HEAD_PINS[(seed, arm)]
        ), arm
    assert [q.answer for q in merged["related_intens"]] == [
        q.answer for q in merged["intens"]
    ]


def test_driver_defaults_and_budget_are_unchanged(run_study):
    assert run_study.INFO_TYPES == HEAD_ARMS
    assert tuple(run_study.EXPERIMENT.info_types) == run_study.INFO_TYPES
    assert (
        run_study.completion_budget("deepseek-v3.1", range(0, 30)) == 99741
    )  # HEAD's value
