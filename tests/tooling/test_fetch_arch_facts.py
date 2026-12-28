"""Offline contract for fetch_arch_facts: injected fetches, no network."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import json
from pathlib import Path

import pytest
from huggingface_hub.errors import LocalEntryNotFoundError

from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from tests._paths import SCRIPTS, load_by_path

faf = load_by_path(SCRIPTS / "arch" / "fetch_arch_facts.py", "fetch_arch_facts")
CONFIG = {
    "architectures": ["FakeForCausalLM"],
    "model_type": "fake",
    "num_hidden_layers": 4,
    "hidden_size": 512,
    "num_attention_heads": 8,
    "num_key_value_heads": 2,
    "max_position_embeddings": 131072,
}


@pytest.fixture(name="outputs")
def fixture_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Point the raw and the facts output at files that do not exist yet."""
    paths = tmp_path / "arch_configs_raw.json", tmp_path / "arch_facts.json"
    monkeypatch.setattr(faf, "_RAW_PATH", paths[0])
    monkeypatch.setattr(faf, "_FACTS_PATH", paths[1])
    return paths


def _fake_fetch(calls: list, resolved: str | None = None):
    """A recording fetch stub; ``resolved=None`` means the pin held."""

    def fetch(repo: str, filename: str, revision: str):
        calls.append((repo, filename, revision))
        return dict(CONFIG), resolved or revision, None

    return fetch


def test_every_fetch_uses_the_spec_pinned_sha_not_main() -> None:
    calls = []
    bundle = faf.collect(fetch=_fake_fetch(calls))
    roster = {k: v for k, v in EC2_DEPLOY_SPECS.items() if k != faf._SMOKE_KEY}
    assert len(bundle["facts"]) == len(roster) == 21
    assert calls, "collect() fetched nothing"
    assert not any(revision == "main" for _, _, revision in calls)
    for key, spec in roster.items():
        pinned = faf.spec_revision(spec)
        fetched = {
            (name, rev)
            for repo, name, rev in calls
            if repo == spec["hf_model_id"]
        }
        assert fetched == {
            ("config.json", pinned),
            ("generation_config.json", pinned),
        }
        assert bundle["facts"][key]["pinned_revision"] == pinned
        assert bundle["raw"][key]["pinned_revision"] == pinned
        assert bundle["facts"][key]["revision"] == pinned
        assert {
            name: group
            for name, group in bundle["facts"][key]["derived"].items()
            if group
        } == {
            "shape": {
                "model_type": "fake",
                "num_hidden_layers": 4,
                "hidden_size": 512,
            },
            "attention": {"num_attention_heads": 8, "num_key_value_heads": 2},
            "positional": {"max_position_embeddings": 131072},
        }


def test_fetch_reports_a_cache_miss_without_a_network_as_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline(**_kwargs):
        raise LocalEntryNotFoundError("Please check your connection")

    monkeypatch.setattr(faf, "hf_hub_download", offline)
    assert faf._fetch("org/repo", "config.json", "a" * 40) == (
        None,
        None,
        "LocalEntryNotFoundError: Please check your connection",
    )


def test_spec_revision_refuses_an_unpinned_spec() -> None:
    # A flag stands before the pin, so its place in the list matters.
    args = ["--tp", "8", "--revision", "abc123"]
    pinned = {"hf_model_id": "r", "vllm_args": args}
    assert faf.spec_revision(pinned) == "abc123"
    for unpinned in (["--tp", "8"], ["--revision"]):
        with pytest.raises(ValueError):
            faf.spec_revision({"hf_model_id": "r", "vllm_args": unpinned})


def test_cross_check_reports_a_moved_pin(outputs: tuple[Path, Path]) -> None:
    bundle = faf.collect(fetch=_fake_fetch([], resolved="f" * 40))
    outputs[0].write_text(json.dumps(bundle["raw"]))
    problems = faf.cross_check(bundle["facts"])
    assert len(problems) == len(bundle["facts"]) == 21
    for key, problem in zip(sorted(bundle["facts"]), problems, strict=True):
        assert problem.startswith(f"{key}: pinned revision ")
        assert "pin moved or was deleted upstream" in problem
    held = faf.collect(fetch=_fake_fetch([]))["facts"]
    held["glm-4.7"]["revision"] = None
    (problem,) = faf.cross_check(held)
    assert problem.startswith("glm-4.7: missing revision ")


@pytest.mark.parametrize(
    "field",
    [
        "num_attention_heads",
        "num_key_value_heads",
        "max_position_embeddings",
        "linear_num_key_heads",
        "linear_num_value_heads",
    ],
)
def test_no_tracked_config_states_a_compared_field_twice(field: str) -> None:
    """``_hoist`` and ``kv_budget._text_config`` differ on a collision.

    The top level wins in the first and ``text_config`` in the second, so two
    values of a field would pass ``cross_check`` and the deploy-spec tests on
    different numbers.
    """
    tracked = json.loads(faf._RAW_PATH.read_text())
    configs = {key: record["config"] for key, record in tracked.items()}
    wrapped = {k: c for k, c in configs.items() if "text_config" in c}
    assert wrapped, "premise: some checkpoints nest their text config"
    for key, config in wrapped.items():
        inner = config["text_config"]
        if field in config and field in inner:
            assert config[field] == inner[field], key


def test_cross_check_reports_a_field_that_differs_from_the_tracked_config(
    outputs: tuple[Path, Path],
) -> None:
    bundle = faf.collect(fetch=_fake_fetch([]))
    outputs[0].write_text(json.dumps(bundle["raw"]))
    assert faf.cross_check(bundle["facts"]) == []
    bundle["raw"]["glm-4.7"]["config"]["num_attention_heads"] = 16
    outputs[0].write_text(json.dumps(bundle["raw"]))
    assert faf.cross_check(bundle["facts"]) == [
        "glm-4.7.num_attention_heads: tracked=16 fetched=8"
    ]


def test_cross_check_refuses_a_tracked_config_without_a_compared_field(
    outputs: tuple[Path, Path],
) -> None:
    bundle = faf.collect(fetch=_fake_fetch([]))
    facts, tracked = bundle["facts"], bundle["raw"]
    for record in tracked.values():
        del record["config"]["num_key_value_heads"]
    outputs[0].write_text(json.dumps(tracked))
    for record in facts.values():
        del record["derived"]["attention"]["num_key_value_heads"]
    with pytest.raises(KeyError, match="num_key_value_heads"):
        faf.cross_check(facts)


def test_a_failed_fetch_leaves_the_outputs_as_they_were(
    outputs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw, facts = outputs
    raw.write_text("prior raw")
    facts.write_text("prior facts")
    lost, good = EC2_DEPLOY_SPECS["glm-4.7"]["hf_model_id"], _fake_fetch([])
    monkeypatch.setattr(
        faf,
        "_fetch",
        lambda repo, *rest: (
            (None, None, "OSError: down") if repo == lost else good(repo, *rest)
        ),
    )
    assert faf.main([]) == 1
    assert "FAILED to fetch: ['glm-4.7']" in capsys.readouterr().out
    assert (raw.read_text(), facts.read_text()) == ("prior raw", "prior facts")


def test_check_runs_before_the_outputs_are_written(
    outputs: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    raw, facts = outputs
    monkeypatch.setattr(faf, "_fetch", _fake_fetch([], resolved="f" * 40))
    config = SCRIPTS / "arch" / "configs" / "fetch_arch_facts.yaml"
    assert faf.main([str(config), "check"]) == 1
    assert "CROSS-CHECK MISMATCHES" in capsys.readouterr().out
    assert not raw.exists() and not facts.exists()

    monkeypatch.setattr(faf, "_fetch", _fake_fetch([]))
    assert faf.main([]) == 0
    assert json.loads(facts.read_text())["models"]
    assert json.loads(raw.read_text())
