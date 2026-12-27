"""Test `smolbench.serving.tokenization`: alias -> HF repo resolution."""

import sys
from collections.abc import Iterator
from unittest.mock import Mock, call

import pytest

from smolbench.serving import tokenization
from smolbench.serving.vllm import EC2_DEPLOY_SPECS


@pytest.fixture(name="seen")
def fixture_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, str | None]]]:
    """Record each (repo, revision) `for_model` loads.

    Its cache is empty before and after.
    """
    calls: list[tuple[str, str | None]] = []

    def fake_from_repo(repo_id: str, revision: str | None = None) -> str:
        calls.append((repo_id, revision))
        return f"tokenizer<{repo_id}>"

    monkeypatch.setattr(tokenization.HFTokenizer, "from_repo", fake_from_repo)
    tokenization.for_model.cache_clear()
    yield calls
    tokenization.for_model.cache_clear()


def test_hf_tokenizer_counts_without_special_tokens() -> None:
    loaded = Mock(spec=["encode"])
    loaded.encode.return_value = Mock(spec=["ids"], ids=(1, 2, 3))
    assert tokenization.HFTokenizer("fake/repo", loaded).count("hello") == 3
    assert loaded.mock_calls == [call.encode("hello", add_special_tokens=False)]


def test_from_repo_disables_truncation_and_padding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``truncation`` stanza in tokenizer.json must not cap ``count``."""
    # A spec refuses any other name, as the real modules would.
    hub = Mock(spec=["hf_hub_download"])
    hub.hf_hub_download.return_value = "t.json"
    tokenizers = Mock(spec=["Tokenizer"])
    tokenizers.Tokenizer = Mock(spec=["from_file"])
    tokenizers.Tokenizer.from_file.return_value = Mock(
        spec=["no_truncation", "no_padding"]
    )
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "tokenizers", tokenizers)
    assert (
        tokenization.HFTokenizer.from_repo("fake/repo", revision="abc").name
        == "fake/repo"
    )
    assert hub.mock_calls == [
        call.hf_hub_download(
            repo_id="fake/repo", filename="tokenizer.json", revision="abc"
        )
    ]
    assert tokenizers.mock_calls == [
        call.Tokenizer.from_file("t.json"),
        call.Tokenizer.from_file().no_truncation(),
        call.Tokenizer.from_file().no_padding(),
    ]


def test_the_first_pad_unit_is_pinned() -> None:
    """The first qualifying unit pads the noise arm.

    So its place decides rendered prompts.
    """
    assert isinstance(tokenization.WHITESPACE_UNITS, tuple)
    assert tokenization.WHITESPACE_UNITS[0] == " \t"


def test_for_model_resolution(
    seen: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alias resolves at its pinned revision and is cached, or it raises."""
    specs = {
        "plain-model": {
            "hf_model_id": "Org/M",
            "vllm_args": ["--tokenizer-revision", "abc"],
        },
        "weights-only-model": {
            "hf_model_id": "someone/FP8",
            "tokenizer_hf_id": "someone/Override",
            "vllm_args": ["--tokenizer-revision", "ignored"],
        },
        "no-revision-model": {"hf_model_id": "someone/Base"},
        "equals-model": {
            "hf_model_id": "Org/E",
            "vllm_args": ["--tokenizer-revision=def"],
        },
        "bare-flag-model": {
            "hf_model_id": "Org/B",
            "vllm_args": ["--tokenizer-revision"],
        },
    }
    for alias, spec in specs.items():
        monkeypatch.setitem(EC2_DEPLOY_SPECS, alias, spec)
    assert tokenization.for_model("plain-model") == "tokenizer<Org/M>"
    # The pin belongs to the weights repository, never to tokenizer_hf_id's.
    for alias, repo in (
        ("weights-only-model", "someone/Override"),
        ("no-revision-model", "someone/Base"),
    ):
        with pytest.raises(
            ValueError,
            match=(f"'{alias}' pins no tokenizer revision for {repo}"),
        ):
            tokenization.for_model(alias)
    with pytest.raises(KeyError):
        tokenization.for_model("model-that-does-not-exist")
    tokenization.for_model("plain-model")  # cached: loads nothing
    tokenization.for_model("equals-model")
    with pytest.raises(
        ValueError, match="--tokenizer-revision has no value"
    ):  # never HEAD unasked
        tokenization.for_model("bare-flag-model")
    assert seen == [("Org/M", "abc"), ("Org/E", "def")]
