import importlib

import pytest

from smolbench.evals import provider


@pytest.mark.parametrize("env_value,expected", [
    ("ec2", "ec2"), (None, "ec2"), ("aws", "aws"), ("bedrock", "aws"), ("nonsense", ValueError)])
def test_provider_module_resolution(monkeypatch, env_value, expected):
    monkeypatch.delenv("INFERENCE_PROVIDER", raising=False)
    if env_value is not None:
        monkeypatch.setenv("INFERENCE_PROVIDER", env_value)
    if expected is ValueError:
        with pytest.raises(ValueError, match=env_value):
            provider.provider_module()
    else:
        module = importlib.import_module(f"smolbench.evals.providers.{expected}")
        assert provider.provider_module() is module
