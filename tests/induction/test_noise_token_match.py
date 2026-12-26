"""Test whitespace-padded, token-matched induction noise prompts."""

import difflib

import pytest
from conftest import (
    MergeEverythingTokenizer,
    StubTokenizer,
    TruncatingTokenizer,
)
from tests.induction._periodic import PERIODIC_TMPL, build_quizzes

from smolbench.serving.tokenization import (
    WHITESPACE_UNITS,
    TiktokenTokenizer,
    Tokenizer,
    choose_whitespace_unit,
    token_matched_noise_prompt,
)
from smolbench.induction.periodic import PeriodicConfig


def render(context: str) -> str:
    return PERIODIC_TMPL.substitute(
        positive_info=context, seq_len="60", label="gerbil"
    )


def load_tokenizer(name: str) -> Tokenizer:
    """The stub, or a tiktoken encoding.

    An encoding is skipped when it is unavailable offline.
    """
    if name == "stub":
        return StubTokenizer()
    try:
        return TiktokenTokenizer(name)
    # Any failure to load the encoding (ImportError, network, cache miss, a
    # tiktoken plugin's own error) means that it is unavailable, so skip.
    except Exception as exc:  # pylint: disable=broad-exception-caught
        pytest.skip(f"tiktoken {name} unavailable offline: {exc}")


@pytest.fixture(name="tokenizer", params=["stub", "cl100k_base", "o200k_base"])
def fixture_tokenizer(request: pytest.FixtureRequest) -> Tokenizer:
    return load_tokenizer(request.param)


# Even the tiny configs pad: extens carries the rules too, so it always exceeds
# intens.
@pytest.mark.parametrize("n, seed", ((1, 0), (2, 0), (5, 99), (6, 1776)))
def test_the_noise_arm_is_intens_plus_whitespace_at_the_extens_token_count(
    tokenizer: Tokenizer, n: int, seed: int
) -> None:
    quizzes = build_quizzes(PeriodicConfig(n=n, labels=n, seed=seed), tokenizer)
    assert {arm: len(quiz) for arm, quiz in quizzes.items()} == dict.fromkeys(
        ("intens", "extens", "noise_intens"), n
    )
    for intens, extens, noise in zip(
        *(
            ([q.prompt for q in quizzes[a]])
            for a in ("intens", "extens", "noise_intens")
        )
    ):
        assert extens.startswith(intens.split("\nQ:")[0])
        assert (
            tokenizer.count(noise)
            == tokenizer.count(extens)
            > tokenizer.count(intens)
        )
        # The diff is one inserted whitespace run, so nothing of the intens
        # prompt moved.
        matcher = difflib.SequenceMatcher(None, intens, noise, autojunk=False)
        [(tag, i1, i2, j1, j2)] = [
            op for op in matcher.get_opcodes() if op[0] != "equal"
        ]
        assert tag == "insert" and i1 == i2
        assert noise[j1:j2].isspace()
        assert noise[:j1] + noise[j2:] == intens


def test_only_the_noise_arm_depends_on_the_tokenizer() -> None:
    cfg = PeriodicConfig(n=5, labels=5, seed=7)
    stub, other = (
        build_quizzes(cfg, load_tokenizer(name))
        for name in ("stub", "cl100k_base")
    )
    assert [arm for arm in stub if stub[arm] != other[arm]] == ["noise_intens"]


def test_choose_whitespace_unit_picks_a_linear_atom(
    tokenizer: Tokenizer,
) -> None:
    unit = choose_whitespace_unit(tokenizer)
    assert unit in WHITESPACE_UNITS and unit.isspace()
    assert tokenizer.count(unit * 256) >= 128  # repeats do not merge away
    assert tokenizer.count(" " * 512) < 64  # as plain spaces do


@pytest.mark.parametrize("target", (40, 137, 4097))
def test_padding_hits_an_arbitrary_target(
    tokenizer: Tokenizer, target: int
) -> None:
    prompt = token_matched_noise_prompt(
        render, "Every 3 positions write gerbil.\n", target, tokenizer
    )
    assert tokenizer.count(prompt) == target


@pytest.mark.parametrize(
    "bad",
    (TruncatingTokenizer(cap=512), MergeEverythingTokenizer()),
    ids=["truncating", "merges_all"],
)
def test_choose_whitespace_unit_rejects_bad_tokenizers(bad: Tokenizer) -> None:
    with pytest.raises(ValueError):
        choose_whitespace_unit(bad)


def test_a_target_below_the_unpadded_prompt_raises(
    tokenizer: Tokenizer,
) -> None:
    """A target the unpadded prompt already exceeds is unreachable.

    This is because padding only appends.
    """
    context = "Every 3 positions write gerbil.\n"
    base = tokenizer.count(render(context))
    assert base > 1
    with pytest.raises(ValueError, match="already") as over_long:
        token_matched_noise_prompt(render, context, 1, tokenizer)
    # Naming the counts keeps a length failure distinct from a search failure.
    assert str(base) in str(over_long.value)


def test_a_target_the_pad_unit_cannot_step_to_raises() -> None:
    """No repetition count reaches the target.

    This is because every pad length costs one token here.
    """
    with pytest.raises(ValueError, match="could not pad"):
        token_matched_noise_prompt(
            render, "Rule.\n", 5_000, MergeEverythingTokenizer(), unit=" \t"
        )
