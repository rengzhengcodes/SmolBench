"""Test `smolbench.serving.tokenization`: alias -> HF repo resolution."""

import sys
from collections.abc import Iterator
from unittest.mock import Mock, call

import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Split
from tokenizers.processors import TemplateProcessing

from smolbench.serving import tokenization
from smolbench.serving.vllm import EC2_DEPLOY_SPECS


@pytest.fixture(name="seen")
def fixture_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, str | None]]]:
    """Each (repo, revision) that `for_model` loads, from an empty cache."""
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
    tokenizer = tokenization.HFTokenizer("fake/repo", loaded)
    assert tokenizer.count("hello") == 3
    assert tokenizer.encode("hello") is loaded.encode.return_value
    assert (
        loaded.mock_calls
        == [call.encode("hello", add_special_tokens=False)] * 2
    )


def test_encode_gives_ids_and_character_offsets_and_adds_no_token() -> None:
    vocab = {"<s>": 0, "é": 1, "漢": 2, "x": 3}
    loaded = Tokenizer(WordLevel(vocab, unk_token="x"))
    loaded.pre_tokenizer = Split("", "isolated")
    loaded.post_processor = TemplateProcessing(
        single="<s> $A", special_tokens=[("<s>", 0)]
    )
    assert loaded.encode("é漢x").ids == [0, 1, 2, 3]
    tokenizer = tokenization.HFTokenizer("fake/repo", loaded)
    encoding = tokenizer.encode("é漢x")
    assert encoding.ids == [1, 2, 3] and tokenizer.count("é漢x") == 3
    assert encoding.offsets == [(0, 1), (1, 2), (2, 3)]  # not bytes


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
    both = Mock()  # records the calls of the two in their one order
    both.attach_mock(hub, "hub")
    both.attach_mock(tokenizers, "tokenizers")
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "tokenizers", tokenizers)
    assert (
        tokenization.HFTokenizer.from_repo("fake/repo", revision="abc").name
        == "fake/repo"
    )
    from_file = call.tokenizers.Tokenizer.from_file
    assert both.mock_calls == [
        call.hub.hf_hub_download(
            repo_id="fake/repo", filename="tokenizer.json", revision="abc"
        ),
        from_file("t.json"),
        from_file().no_truncation(),
        from_file().no_padding(),
    ]


def test_the_first_pad_unit_is_pinned() -> None:
    """The first qualifying unit pads the noise arm, so it decides prompts."""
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
    # Never HEAD unasked.
    with pytest.raises(ValueError, match="--tokenizer-revision has no value"):
        tokenization.for_model("bare-flag-model")
    assert seen == [("Org/M", "abc"), ("Org/E", "def")]
