"""SHA-256 pins, under a stub tokenizer, of prompts, padding and answers."""

import hashlib
import json

import pytest
from conftest import StubTokenizer
from tests._paths import FIXTURES
from tests.induction._periodic import (
    NUMERIC_PROMPTER,
    TOF_PROMPTER,
    build_quizzes,
    load_tokenizer,
)

from smolbench.induction.periodic import PeriodicConfig

GOLDEN = json.loads((FIXTURES / "golden_quizzes.json").read_text())
TOKENIZER = StubTokenizer()  # sizes the noise arm offline
PRODUCTION_ARMS = ("intens", "extens", "noise_intens", "zero")
PRODUCTION_MODEL = "gemma-4-e2b"  # any roster key: the tokenizer is stubbed


def quiz_hashes(quizzes):
    """Hash each arm's quiz prompts, answers and concrete types."""
    hashes = {}
    for arm, quiz in quizzes.items():
        digest = hashlib.sha256()
        for question in quiz:
            digest.update(question.prompt.encode())
            digest.update(repr(question.answer).encode())
            digest.update(type(question).__name__.encode())
        hashes[arm] = digest.hexdigest()
    return hashes


def production_hashes(run_study, seed):
    quizzes = run_study.make_quizzes(seed, PRODUCTION_MODEL)
    assert tuple(quizzes) == PRODUCTION_ARMS, tuple(quizzes)
    return quiz_hashes(quizzes)


@pytest.mark.parametrize("seed", (1776, 1777))
def test_periodic_golden(seed):
    cfg = PeriodicConfig(n=9, labels=9, seed=seed)
    for kind, arg in (("numeric", NUMERIC_PROMPTER), ("tof", TOF_PROMPTER)):
        key = f"periodic_{kind}_{seed}"
        hashes = quiz_hashes(build_quizzes(cfg, TOKENIZER, arg))
        assert hashes == GOLDEN[key], f"generation drifted from golden {key}"


def test_production_golden(run_study, monkeypatch):
    monkeypatch.setattr(run_study, "for_model", lambda model: TOKENIZER)
    assert run_study.BASE_SEED == 0
    assert run_study.INFO_TYPES == PRODUCTION_ARMS
    zero, one = production_hashes(run_study, 0), production_hashes(run_study, 1)
    assert zero == GOLDEN["production_seed_0"]
    assert one == GOLDEN["production_seed_1"]
    # The pins are seed sensitive, and production has its own template and seed.
    assert not zero.items() & one.items()
    assert not {*zero.values()} & {*GOLDEN["periodic_numeric_1776"].values()}


def test_production_arms_that_ignore_the_tokenizer(run_study, monkeypatch):
    hashes = []
    for tokenizer in (TOKENIZER, load_tokenizer("cl100k_base")):
        monkeypatch.setattr(run_study, "for_model", lambda _, t=tokenizer: t)
        hashes.append(production_hashes(run_study, 0))
    stub, real = hashes
    assert [a for a in stub if stub[a] != real[a]] == ["noise_intens"]
