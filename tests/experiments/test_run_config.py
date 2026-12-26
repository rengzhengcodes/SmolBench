"""Tests for ``smolbench/experiments/run_config.py``.

A run file is refused rather than half-read.
"""

import pytest

from smolbench.experiments.run_config import RunModel, load_run, run_from_argv


class Schema(RunModel):
    model: str
    reps: int = 3
    minutes: float = 1.5
    arms: list[str] | None = None


@pytest.fixture(name="config")
def fixture_config(tmp_path):
    def write(text):
        (tmp_path / "c.yaml").write_text(text)
        return tmp_path / "c.yaml"

    return write


def test_defaults_lie_under_the_keys_of_the_run(config):
    path = config(
        "defaults: {model: m, reps: 5}\nruns: {a: {reps: 1, minutes: 2}, "
        "b: {arms: [x]}}"
    )
    assert load_run(path, "a", Schema) == Schema(model="m", reps=1, minutes=2)
    assert load_run(path, "b", Schema) == Schema(model="m", reps=5, arms=["x"])


@pytest.mark.parametrize(
    "text, message",
    [
        (
            "runs: {a: {model: m, rep: 1}}",
            "\n  runs.a.rep: Extra inputs are not permitted",
        ),
        (
            "defaults: {rep: 1}\nruns: {a: {model: m}}",
            "\n  runs.a.rep: Extra inputs",
        ),
        (
            "runs: {a: {rep: 1}}",
            "\n  runs.a.model: Field required\n  runs.a.rep: Extra inputs",
        ),
        (
            "runs: {a: {model: m, reps: '1'}}",
            "\n  runs.a.reps: Input should be a valid integer",
        ),
        (
            "runs: {a: {model: m, reps: true, minutes: true}}",
            "\n  runs.a.reps: .*\n  runs.a.minutes: ",
        ),
        (
            "runs:\n  a: {model: m}\n  a: {model: n}",
            '(?s:.*)found duplicate key "a"',
        ),
        (
            "runs: {a: {model: m, reps: 1, reps: 2}}",
            '(?s:.*)found duplicate key "reps"',
        ),
        ("runs: {a: }", "\n  runs.a: "),
        ("runs: {b: {model: m}}", "no run 'a'; the runs are:\n  b"),
        (
            "default: {reps: 1}\nruns: {a: {model: m}}",
            "\n  default: Extra inputs",
        ),
        ("", "\n  : Input should be"),
        ("runs: [", ""),
    ],
)
def test_a_bad_file_is_an_error_naming_the_file_the_run_and_the_key(
    config, text, message
):
    with pytest.raises(ValueError, match=r"c\.yaml: ?" + message):
        load_run(config(text), "a", Schema)


@pytest.mark.parametrize(
    "extra, message",
    [
        ([], "the runs are:\n  a"),
        (["a", "--reps"], "usage: "),
        (["b"], "no run 'b'"),
    ],
)
def test_the_command_line_is_a_file_and_a_run_name(config, extra, message):
    path = str(config("runs: {a: {model: m}}"))
    assert run_from_argv(Schema, [path, "a"]) == Schema(model="m")
    with pytest.raises(SystemExit, match=message):
        run_from_argv(Schema, [path, *extra])


def test_no_file_means_the_defaults_and_switches_are_the_only_options(config):
    class Defaults(RunModel):
        reps: int = 3

    assert run_from_argv(Defaults, []) == Defaults()
    assert run_from_argv(
        Defaults, ["--approved"], switches=("--approved", "--dry-run")
    ) == (Defaults(), {"--approved"})
    run, given = run_from_argv(
        Schema,
        ["--dry-run", str(config("runs: {a: {model: m}}")), "a"],
        switches=("--dry-run",),
    )
    assert run == Schema(model="m") and given == {"--dry-run"}
    for argv, message in [
        ([], "defaults are not a run:\n  model: Field required"),
        (["--approved"], "usage: "),
    ]:
        with pytest.raises(SystemExit, match=message):
            run_from_argv(Schema, argv)
