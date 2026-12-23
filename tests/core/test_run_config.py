"""Tests for ``smolbench/core/run_config.py``: a run file is refused rather than half-read."""
from dataclasses import dataclass, field

import pytest

from smolbench.core.run_config import checked, load_run, run_from_argv


@dataclass
class Schema:
    model: str
    reps: int = field(default=3, metadata=checked(lambda n: n > 0, "must be positive"))
    minutes: float = 1.5
    arms: list[str] | None = None


@pytest.fixture
def config(tmp_path):
    def write(text):
        (tmp_path / "c.yaml").write_text(text)
        return tmp_path / "c.yaml"

    return write


def test_defaults_lie_under_the_keys_of_the_run(config):
    path = config("defaults: {model: m, reps: 5}\nruns: {a: {reps: 1, minutes: 2}, b: {arms: [x]}}")
    assert load_run(path, "a", Schema) == Schema("m", 1, 2) and load_run(path, "b", Schema) == Schema("m", 5, 1.5, ["x"])


@pytest.mark.parametrize("text, message", [
    ("runs: {a: {model: m, rep: 1}}", "run 'a': unknown key 'rep'"),
    ("defaults: {rep: 1}\nruns: {a: {model: m}}", "run 'a': unknown key 'rep'"),
    ("runs: {a: {reps: 1}}", "run 'a': missing required key 'model'"),
    ("runs: {a: {model: m, reps: '1'}}", "run 'a': reps: '1' is not of type"),
    ("runs: {a: {model: m, reps: true}}", "run 'a': reps: True is not of type"),
    ("runs: {a: {model: m, arms: [1]}}", r"run 'a': arms: \[1\] is not of type"),
    ("runs: {a: {model: m, reps: 0}}", "run 'a': reps: 0 must be positive"),
    ("runs:\n  a: {model: m}\n  a: {model: n}", "key 'a' appears twice"),
    ("runs: {a: {model: m, reps: 1, reps: 2}}", "key 'reps' appears twice"),
    ("runs: {a: }", "run 'a': "), ("runs: {b: {model: m}}", "no run 'a'; the runs are:\n  b"),
    ("default: {reps: 1}\nruns: {a: {model: m}}", "must hold a 'runs' mapping"), ("runs: [", "")])
def test_a_bad_file_is_an_error_naming_the_file_the_run_and_the_key(config, text, message):
    with pytest.raises(ValueError, match=r"c\.yaml: " + message):
        load_run(config(text), "a", Schema)


@pytest.mark.parametrize("extra, message", [([], "the runs are:\n  a"), (["a", "--reps"], "usage: "), (["b"], "no run 'b'")])
def test_the_command_line_is_a_file_and_a_run_name(config, extra, message):
    path = str(config("runs: {a: {model: m}}"))
    assert run_from_argv(Schema, [path, "a"]) == Schema("m")
    with pytest.raises(SystemExit, match=message):
        run_from_argv(Schema, [path, *extra])
