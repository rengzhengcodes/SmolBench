"""Offline contract for fetch_arch_facts: injected fetches, no network."""
import json
import sys
from pathlib import Path

import pytest

from smolbench.core.ec2.specs import EC2_DEPLOY_SPECS
from tests._paths import SCRIPTS, load_by_path

faf = load_by_path(SCRIPTS / "arch" / "fetch_arch_facts.py", "fetch_arch_facts")
CONFIG = {"architectures": ["FakeForCausalLM"], "model_type": "fake", "num_hidden_layers": 4,
          "hidden_size": 512, "num_attention_heads": 8, "num_key_value_heads": 2, "max_position_embeddings": 131072}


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
    assert not any(revision == "main" for _repo, _filename, revision in calls)
    for key, spec in roster.items():
        pinned = faf.spec_revision(spec)
        fetched = {(name, rev) for repo, name, rev in calls if repo == spec["hf_model_id"]}
        assert fetched == {("config.json", pinned), ("generation_config.json", pinned)}
        assert bundle["facts"][key]["pinned_revision"] == pinned
        assert bundle["raw"][key]["pinned_revision"] == pinned
        assert bundle["facts"][key]["revision"] == pinned
        assert {name: group for name, group in bundle["facts"][key]["derived"].items() if group} == {
            "shape": {"model_type": "fake", "num_hidden_layers": 4, "hidden_size": 512},
            "attention": {"num_attention_heads": 8, "num_key_value_heads": 2},
            "positional": {"max_position_embeddings": 131072}}


def test_spec_revision_refuses_an_unpinned_spec() -> None:
    assert faf.spec_revision({"hf_model_id": "r", "vllm_args": ["--revision", "abc123"]}) == "abc123"
    for unpinned in (["--tp", "8"], ["--revision"]):
        with pytest.raises(ValueError):
            faf.spec_revision({"hf_model_id": "r", "vllm_args": unpinned})
    assert all(len(faf.spec_revision(spec)) == 40 for spec in EC2_DEPLOY_SPECS.values())


def test_cross_check_reports_a_moved_pin() -> None:
    moved = faf.collect(fetch=_fake_fetch([], resolved="f" * 40))["facts"]
    problems = faf.cross_check(moved)
    a_key = sorted(moved)[0]
    assert any("pin moved or was deleted upstream" in p for p in problems)
    assert any(p.startswith(f"{a_key}: pinned revision ") for p in problems)
    held = faf.collect(fetch=_fake_fetch([]))["facts"]
    held[a_key]["revision"] = None
    assert any("missing revision" in p for p in faf.cross_check(held))


def test_check_runs_before_the_outputs_are_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw, facts = tmp_path / "arch_configs_raw.json", tmp_path / "arch_facts.json"
    monkeypatch.setattr(faf, "_RAW_PATH", raw)
    monkeypatch.setattr(faf, "_FACTS_PATH", facts)
    monkeypatch.setattr(faf, "_fetch", _fake_fetch([], resolved="f" * 40))
    monkeypatch.setattr(sys, "argv", ["fetch_arch_facts.py", "--check"])
    assert faf.main() == 1
    assert "CROSS-CHECK MISMATCHES" in capsys.readouterr().out
    assert not raw.exists() and not facts.exists()

    monkeypatch.setattr(faf, "_fetch", _fake_fetch([]))
    monkeypatch.setattr(sys, "argv", ["fetch_arch_facts.py"])
    assert faf.main() == 0
    assert json.loads(facts.read_text())["models"]
    assert json.loads(raw.read_text())
