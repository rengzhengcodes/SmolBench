"""The answer extraction and scoring modes of the Horn benchmark."""

import pytest

from smolbench.deduction.horn.checker import designed_proof
from smolbench.deduction.horn.extract import (
    SCORING_MODES,
    extract_answer,
    final_proof_block,
    strip_reasoning,
    verdict_fields,
)
from smolbench.deduction.horn.render import render
from smolbench.deduction.horn.theory import generate

A, G, H, Z = (
    "derive a(c) from f(c)\n",
    "derive g(c) from a(c)\n",
    "derive h(c) from g(c)\n",
    "derive z(c) from f(c)\n",
)
ECHO = "A step applies one library rule with x set to one constant.\n"

#: text -> the block under (iclr, default)
BLOCKS = {
    "prose between steps": (A + ECHO + G + ECHO + H, H, A + G + H),
    "trailing prose, markers": (
        "- `derive a(c) from f(c)`\n\nThis completes the proof.",
        A,
        A,
    ),
    "marker on every line": (f"- `{A.strip()}`\n- `{G.strip()}`", A + G, A + G),
    "give up after the proof": (A + "give up", A, A),
    "no step": ("no steps here", "", ""),
    "fenced final proof": (
        f"Draft:\n{A}bad\nFinal:\n```\n{A}{G}```\n",
        A + G,
        A + G,
    ),
    "two fenced blocks": (f"```\n{Z}```\n```\n{A}```", A, A),
    **{
        f"separator {sep}": (f"{Z}{sep}\n{A}", Z + A if sep == "```" else A, A)
        for sep in (
            "</think>",
            "[/THINK]",
            "---",
            "--",
            "***",
            "___",
            "## Final proof",
            "```",
        )
    },
}


@pytest.mark.parametrize("text,iclr,default", BLOCKS.values(), ids=BLOCKS)
def test_final_proof_block(text, iclr, default):
    assert SCORING_MODES == ("iclr", "default")
    assert final_proof_block(text, "iclr") == iclr
    assert (
        final_proof_block(text, "default") == final_proof_block(text) == default
    )


def test_an_unknown_mode_raises():
    with pytest.raises(ValueError, match="strict"):
        final_proof_block(A, "strict")


@pytest.mark.parametrize("mode", SCORING_MODES)
def test_extract_answer_removes_reasoning_blocks(mode):
    assert strip_reasoning("<think>x</think>a[THINK]y[/THINK]b") == "ab"
    for text in (f"<think>{Z}</think>\n{A}", f"[THINK]{Z}[/THINK]\n{A}"):
        assert extract_answer(text, mode) == A
    assert extract_answer(None, mode) == ""


@pytest.mark.parametrize(
    "finish_reason,verdict",
    [
        ("stop", "success"),
        ("", "success"),
        (None, "success"),
        ("length", "length"),
    ],
)
def test_a_missing_finish_reason_is_scored_as_stop(finish_reason, verdict):
    """Stored rows without a finish reason keep the score of their answer."""
    theory = generate(1, m=3)
    proof = "\n".join(designed_proof(theory)) + "\n"
    fields = verdict_fields(theory, render(theory, "lem"), proof, finish_reason)
    assert list(fields) == [
        "answer",
        "verdict",
        "steps",
        "route",
        "reason",
        "ignored_lines",
        "scoring",
    ]
    assert (fields["answer"], fields["verdict"], fields["scoring"]) == (
        proof,
        verdict,
        "default",
    )
