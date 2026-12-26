"""Contracts for the family-ladder induction driver."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from __future__ import annotations

import itertools
import string
from types import ModuleType

import pytest
from conftest import StubTokenizer, import_run_study

from smolbench.common import study_config
from smolbench.serving.provider import get_model_context_length
from smolbench.experiments.replicates import ReplicateHarness
from smolbench.io.results_store import experiment_name
from smolbench.induction.experiment import InductionExperiment
from smolbench.induction.periodic import CONDITIONS, RenderedQuery
from tests._paths import NOTEBOOKS

MODEL = "gemma-4-e2b"
THINKING, ENABLE_THINKING = (
    {"chat_template_kwargs": {name: True}}
    for name in ("thinking", "enable_thinking")
)


def test_the_roster_and_cot_toggles_cover_the_study_config(
    run_study: ModuleType,
) -> None:
    roster = study_config.roster_keys()
    # Tuples, because the roster's order is the lane order.
    assert tuple(run_study.MODELS.items()) == tuple(
        (key, study_config.tag_for(key)) for key in roster
    )
    assert len(set(run_study.MODELS.values())) == len(roster)
    special = dict.fromkeys(
        ("ministral-3-3b", "ministral-3-8b", "ministral-3-14b"), {}
    )
    special |= dict.fromkeys(
        ("deepseek-v4-flash", "deepseek-v3.1", "deepseek-v4-pro"), THINKING
    )
    assert special.keys() < set(roster)
    assert tuple(run_study.COT_ARGS.items()) == tuple(
        (key, special.get(key, ENABLE_THINKING)) for key in roster
    )


def test_the_experiment_collects_at_the_study_parameters(
    run_study: ModuleType,
) -> None:
    study, experiment = (
        study_config.load_study_config().study,
        run_study.EXPERIMENT,
    )
    assert (run_study.BASE_SEED, run_study.N_HARMONICS) == (
        study.base_seed,
        study.n_harmonics,
    )
    assert (experiment.base_seed, experiment.n_replicates) == (
        study.base_seed,
        study.n_replicates,
    )
    assert experiment.seeds == tuple(
        range(study.base_seed, study.base_seed + study.n_replicates)
    )
    assert run_study.INFO_TYPES == experiment.info_types == tuple(CONDITIONS)
    assert (
        experiment.notebook_dir
        == experiment_name(experiment.results_dir)
        == "induction"
    )
    assert experiment.results_dir == NOTEBOOKS / "induction" / "results"
    assert experiment.archetype_tags == run_study.MODELS
    assert run_study.CONTEXT_LIMIT == 131_072
    assert {get_model_context_length(key) for key in run_study.MODELS} == {
        131_072
    }


def test_the_standalone_tag_comes_from_the_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EC2_EXPERIMENT_TAG", raising=False)
    env = {"INDUCTION_SHARD": "", "INDUCTION_MODELS": ""}
    module, exc, _ = import_run_study("induction_run_study_standalone", env)
    assert exc is None, exc
    assert (
        module.EXPERIMENT.experiment_tag
        == study_config.load_study_config().fleet.standalone_tag
    )


def test_completion_budget_reserves_the_template_and_reuses_generations_counts(
    run_study: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokenizer, seeds = StubTokenizer(), range(0, 30)
    monkeypatch.setattr(run_study, "for_model", lambda model: tokenizer)
    quizzes = [
        run_study.make_quizzes(seed, MODEL)
        for seed in run_study.probe_seeds(seeds)
    ]
    assert {
        arm: len(quiz) for arm, quiz in quizzes[0].items()
    } == dict.fromkeys(run_study.INFO_TYPES, 9)
    generation_calls, tokenizer.calls = tokenizer.calls, 0
    budget = run_study.completion_budget(MODEL, seeds)
    assert (
        tokenizer.calls == generation_calls > 0
    ), "budgeting must not tokenize the prompts again"
    worst = max(
        tokenizer.count(q.prompt)
        for by_arm in quizzes
        for q in itertools.chain(*by_arm.values())
    )
    assert run_study.TEMPLATE_RESERVE == 8_000
    assert budget == 131_072 - worst - 8_000


@pytest.mark.parametrize("length", (1, 2, 5, 6, 7, 30, 119))
def test_probe_seeds_span_the_range_sorted_and_deduplicated(
    run_study: ModuleType, length: int
) -> None:
    seeds, probes = range(length), run_study.probe_seeds(range(length))
    assert probes == sorted(set(probes))
    assert run_study.PROBE_SEEDS == 6 and len(probes) == min(length, 6)
    assert {seeds[0], seeds[-1]} <= set(probes) <= set(seeds)


def test_the_request_timeout_scales_with_the_budget_above_a_floor(
    run_study: ModuleType,
) -> None:
    """A short timeout would censor long CoT responses."""
    assert (
        run_study.REQUEST_TIMEOUT_FLOOR_SECONDS,
        run_study.MIN_DECODE_TOK_S,
    ) == (600, 10)
    budgets = (1, 6_000, 6_001, 100_000, 1_000_000)
    assert [run_study.request_timeout_seconds(b) for b in budgets] == [
        600,
        600,
        601,
        10_000,
        100_000,
    ]


def test_completion_budget_exits_below_the_viability_floor(
    run_study: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = RenderedQuery(
        prompts={"intens": "word"}, token_counts={"intens": 200_000}, answer=1
    )
    monkeypatch.setattr(
        run_study, "rendered_queries", lambda seed, model: [query]
    )
    assert run_study.MIN_VIABLE_BUDGET == 48_000
    with pytest.raises(SystemExit):
        run_study.completion_budget(MODEL, range(0, 1))


def test_the_zero_arm_template_is_the_study_template_without_its_range_clause(
    run_study: ModuleType,
) -> None:
    assert run_study.RANGE_CLAUSE == " 1 through $seq_len"
    zero = run_study._zero_template(run_study.template).template
    assert zero == run_study.template.template.replace(
        " 1 through $seq_len", ""
    )
    assert "$seq_len" not in zero
    assert zero.endswith("How many of the positions include '$label'?")
    with pytest.raises(ValueError, match="RANGE_CLAUSE"):
        run_study._zero_template(string.Template("How many include '$label'?"))


def test_selected_models(
    run_study: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("INDUCTION_MODELS", raising=False)
    assert sorted(run_study.selected_models()) == sorted(
        study_config.roster_keys()
    )
    monkeypatch.setenv("INDUCTION_MODELS", "glm-4.7-flash,gemma-4-e2b")
    assert set(run_study.selected_models()) == {"glm-4.7-flash", "gemma-4-e2b"}
    monkeypatch.setenv("INDUCTION_MODELS", "gemma-4-e2b,not-a-model")
    with pytest.raises(SystemExit):
        run_study.selected_models()


def test_a_non_uniform_roster_context_raises(run_study: ModuleType) -> None:
    with pytest.raises((RuntimeError, SystemExit)) as err:
        run_study.find_shared_context_limit({"a": 131_072, "b": 32_768})
    assert "32" in str(err.value) or "32768" in str(err.value)
    assert (
        run_study.find_shared_context_limit({"a": 131_072, "b": 131_072})
        == 131_072
    )


def test_main_provisions_only_outstanding_work_and_passes_the_derived_timeout(
    run_study: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    outstanding, seen = False, {}
    monkeypatch.setenv("INDUCTION_MODELS", MODEL)
    monkeypatch.setattr(run_study, "for_model", lambda model: StubTokenizer())
    monkeypatch.setattr(
        run_study, "completion_budget", lambda model, seeds: 96_000
    )
    monkeypatch.setattr(
        ReplicateHarness, "has_outstanding", lambda self, model: outstanding
    )
    for name in ("provision", "run"):
        monkeypatch.setattr(
            InductionExperiment,
            name,
            lambda *a, **k: pytest.fail("no outstanding work"),
        )
    with caplog.at_level("INFO"):
        run_study.main([])
    assert any("outstanding" in r.getMessage() for r in caplog.records)

    outstanding = True
    monkeypatch.setattr(InductionExperiment, "provision", lambda self: {})
    monkeypatch.setattr(
        InductionExperiment, "summarize", lambda self, model: None
    )
    monkeypatch.setattr(
        InductionExperiment, "run", lambda self, model, **kw: seen.update(kw)
    )
    run_study.main([])
    assert seen["request_timeout"] == run_study.request_timeout_seconds(96_000)
    assert seen["extra_args"]["max_completion_tokens"] == 96_000

    seen.clear()
    monkeypatch.setattr(
        InductionExperiment, "teardown", lambda self: seen.update(teardown=True)
    )
    run_study.main(["--teardown"])
    assert seen == {"teardown": True}, "nothing runs"


def test_main_reports_the_run_complete_at_its_two_clean_ends_only(
    run_study: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A supervisor that adopted the process judges it by this line alone.
    done = "INDUCTION STUDY RUN COMPLETE"
    models = list(run_study.MODELS)[:2]
    stages = ("provision", "run", "summarize")
    monkeypatch.setattr(run_study, "for_model", lambda model: StubTokenizer())
    monkeypatch.setattr(
        run_study, "completion_budget", lambda model, seeds: 96_000
    )
    monkeypatch.setattr(
        ReplicateHarness,
        "has_outstanding",
        lambda self, model: model in outstanding,
    )
    monkeypatch.setattr(InductionExperiment, "teardown", lambda self: None)

    def passes(*_args: object, **_kwargs: object) -> None:
        """Stand in for a stage that works."""

    def fails_last(_: object, model: str = "", **_kwargs: object) -> None:
        # provision gets no model and fails outright.
        if model in ("", chosen[-1]):
            raise RuntimeError("a stage failed")

    # A fleet child runs one model; a run by hand can name more.
    for chosen in (models, models[:1]):
        monkeypatch.setenv("INDUCTION_MODELS", ",".join(chosen))
        # One outstanding model makes it a run. The first model is done when a
        # stage of the last one fails: the line would then report a half-run
        # shard as complete.
        for outstanding, broken in itertools.product(
            (chosen, chosen[:1]), stages
        ):
            for stage in stages:
                stand_in = fails_last if stage == broken else passes
                monkeypatch.setattr(InductionExperiment, stage, stand_in)
            with pytest.raises(RuntimeError, match="a stage failed"):
                run_study.main([])
            assert done not in capsys.readouterr().out

        monkeypatch.setattr(InductionExperiment, "summarize", passes)
        for outstanding in (chosen, ()):
            run_study.main([])
            assert done in capsys.readouterr().out

    run_study.main(["--teardown"])
    assert done not in capsys.readouterr().out


def test_a_bare_fleet_prefix_is_rejected_even_with_a_lane() -> None:
    """The base is validated first.

    This is because the lane suffix would make ``scaling--...`` a valid tag.
    """
    env = {
        "EC2_EXPERIMENT_TAG": "scaling-",
        "INDUCTION_SHARD": "0/2",
        "INDUCTION_MODELS": MODEL,
    }
    module, exc, _ = import_run_study("induction_run_study_bare_prefix", env)
    assert module is None
    assert isinstance(exc, SystemExit)
    assert "bare fleet prefix" in str(exc)


def test_the_shard_lane_tag_is_canonical_order_independent() -> None:
    lanes = []
    for models in ("qwen3.5-27b,gemma-4-e2b", "gemma-4-e2b,qwen3.5-27b"):
        env = {"INDUCTION_SHARD": "0/2", "INDUCTION_MODELS": models}
        module, exc, _ = import_run_study(
            f"induction_run_study_lane_{len(lanes)}", env
        )
        assert exc is None, exc
        lanes.append(module.EXPERIMENT)
    forward, reverse = lanes[0], lanes[1]
    assert forward.experiment_tag == reverse.experiment_tag
    assert forward.experiment_tag.startswith("induction-scaling-")
    assert forward.experiment_tag.endswith("-s0of2")
    assert forward.state_file == reverse.state_file
