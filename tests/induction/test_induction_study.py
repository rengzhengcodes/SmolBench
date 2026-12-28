"""Contracts for the family-ladder induction driver."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import itertools
import string
from unittest.mock import Mock, call

import pytest
from conftest import StubTokenizer, import_run_study

from smolbench.common import study_config
from smolbench.serving.provider import get_model_context_length
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.experiments.replicates import ReplicateHarness
from smolbench.io.results_store import experiment_name
from smolbench.experiments.experiment import Experiment
from smolbench.induction.pattern_options import PATTERN_ENV, PatternOptions
from smolbench.induction.periodic import CONDITIONS, RenderedQuery
from tests._paths import NOTEBOOKS

MODEL = "gemma-4-e2b"
THINKING, ENABLE_THINKING = (
    {"chat_template_kwargs": {name: True}}
    for name in ("thinking", "enable_thinking")
)


def test_the_roster_and_cot_toggles_cover_the_study_config(run_study):
    roster = study_config.roster_keys()
    # Tuples, because the roster's order is the lane order.
    assert tuple(run_study.MODELS.items()) == tuple(
        (key, study_config.tag_for(key)) for key in roster
    )
    assert len(set(run_study.MODELS.values())) == len(roster)
    ministral = ("ministral-3-3b", "ministral-3-8b", "ministral-3-14b")
    deepseek = ("deepseek-v4-flash", "deepseek-v3.1", "deepseek-v4-pro")
    special = dict.fromkeys(ministral, {}) | dict.fromkeys(deepseek, THINKING)
    assert special.keys() < set(roster)
    assert tuple(run_study.COT_ARGS.items()) == tuple(
        (key, special.get(key, ENABLE_THINKING)) for key in roster
    )


def test_the_experiment_collects_at_the_study_parameters(run_study):
    study = study_config.load_study_config().study
    experiment, base = run_study.EXPERIMENT, study.base_seed
    assert run_study.BASE_SEED == experiment.base_seed == base
    assert run_study.N_HARMONICS == study.n_harmonics
    assert experiment.n_replicates == study.n_replicates
    assert experiment.seeds == tuple(range(base, base + study.n_replicates))
    assert run_study.INFO_TYPES == experiment.info_types == tuple(CONDITIONS)
    assert experiment.notebook_dir == "induction"
    assert experiment_name(experiment.results_dir) == "induction"
    assert experiment.results_dir == NOTEBOOKS / "induction" / "results"
    assert experiment.archetype_tags == run_study.MODELS
    assert run_study.CONTEXT_LIMIT == 131_072
    contexts = set(map(get_model_context_length, run_study.MODELS))
    assert contexts == {131_072}


def test_the_standalone_tag_comes_from_the_config(monkeypatch):
    monkeypatch.delenv("EC2_EXPERIMENT_TAG", raising=False)
    env = {"INDUCTION_SHARD": "", "INDUCTION_MODELS": ""}
    module, exc, _ = import_run_study("induction_run_study_standalone", env)
    assert exc is None, exc
    standalone = study_config.load_study_config().fleet.standalone_tag
    assert module.EXPERIMENT.experiment_tag == standalone


def test_completion_budget_reserves_the_template_and_reuses_generations_counts(
    run_study, monkeypatch
):
    tokenizer, seeds = StubTokenizer(), range(0, 30)
    monkeypatch.setattr(run_study, "for_model", lambda model: tokenizer)
    quizzes = [
        run_study.make_quizzes(seed, MODEL)
        for seed in run_study.probe_seeds(seeds)
    ]
    sizes = {arm: len(quiz) for arm, quiz in quizzes[0].items()}
    assert sizes == dict.fromkeys(run_study.INFO_TYPES, 9)
    generation_calls, tokenizer.calls = tokenizer.calls, 0
    budget = run_study.completion_budget(MODEL, seeds)
    # Budgeting must not tokenize the prompts again.
    assert tokenizer.calls == generation_calls > 0
    worst = max(
        tokenizer.count(q.prompt)
        for by_arm in quizzes
        for q in itertools.chain(*by_arm.values())
    )
    assert run_study.TEMPLATE_RESERVE == 8_000
    assert budget == 131_072 - worst - 8_000


@pytest.mark.parametrize("length", (1, 2, 5, 6, 7, 30, 119))
def test_probe_seeds_span_the_range_sorted_and_deduplicated(run_study, length):
    seeds, probes = range(length), run_study.probe_seeds(range(length))
    assert probes == sorted(set(probes))
    assert run_study.PROBE_SEEDS == 6 and len(probes) == min(length, 6)
    assert {seeds[0], seeds[-1]} <= set(probes) <= set(seeds)
    if length == 30:
        assert probes == [0, 5, 11, 17, 23, 29]


def test_the_request_timeout_scales_with_the_budget_above_a_floor(run_study):
    """A short timeout would censor long CoT responses."""
    assert run_study.REQUEST_TIMEOUT_FLOOR_SECONDS == 600
    assert run_study.MIN_DECODE_TOK_S == 10
    budgets = (1, 6_000, 6_001, 100_000, 1_000_000)
    timeouts = [600, 600, 601, 10_000, 100_000]
    assert [*map(run_study.request_timeout_seconds, budgets)] == timeouts


def test_completion_budget_exits_below_the_viability_floor(
    run_study, monkeypatch
):
    query = RenderedQuery(
        prompts={"intens": "word"}, token_counts={"intens": 200_000}, answer=1
    )
    monkeypatch.setattr(
        run_study, "rendered_queries", lambda seed, model, pattern: [query]
    )
    assert run_study.MIN_VIABLE_BUDGET == 48_000
    with pytest.raises(SystemExit):
        run_study.completion_budget(MODEL, range(0, 1))


def test_the_zero_arm_template_is_the_study_template_without_its_range_clause(
    run_study,
):
    assert run_study.RANGE_CLAUSE == " 1 through $seq_len"
    zero = run_study._zero_template(run_study.template).template
    assert zero == run_study.template.template.replace(
        " 1 through $seq_len", ""
    )
    assert "$seq_len" not in zero
    assert zero.endswith("How many of the positions include '$label'?")
    with pytest.raises(ValueError, match="RANGE_CLAUSE"):
        run_study._zero_template(string.Template("How many include '$label'?"))
    for rest in ("$seq_len", "${seq_len}"):
        twice = string.Template(f"of 1 through $seq_len, up to {rest}?")
        with pytest.raises(ValueError, match="still names"):
            run_study._zero_template(twice)


def test_selected_models(run_study, monkeypatch):
    monkeypatch.delenv("INDUCTION_MODELS", raising=False)
    assert sorted(run_study.selected_models()) == sorted(
        study_config.roster_keys()
    )
    monkeypatch.setenv("INDUCTION_MODELS", "glm-4.7-flash,gemma-4-e2b")
    assert set(run_study.selected_models()) == {"glm-4.7-flash", "gemma-4-e2b"}
    monkeypatch.setenv("INDUCTION_MODELS", "gemma-4-e2b,not-a-model")
    with pytest.raises(SystemExit):
        run_study.selected_models()


def test_a_roster_with_mixed_context_lengths_is_refused(monkeypatch):
    shorter = EC2_DEPLOY_SPECS[MODEL] | {"max_model_len": 65_536}
    monkeypatch.setitem(EC2_DEPLOY_SPECS, MODEL, shorter)
    module, exc, _ = import_run_study("induction_run_study_mixed")
    assert module is None and isinstance(exc, ValueError), exc
    assert "too many values to unpack" in str(exc)


STAGES = ("provision", "run", "summarize", "teardown")


@pytest.fixture(name="driver")
def fixture_driver(run_study, monkeypatch):
    """The driver's stages as one mock; ``outstanding`` lists the models."""
    driver = Mock(outstanding=())
    monkeypatch.setattr(run_study, "for_model", lambda model: StubTokenizer())
    monkeypatch.setattr(
        run_study, "completion_budget", lambda model, seeds, pattern: 96_000
    )
    monkeypatch.setattr(
        ReplicateHarness,
        "has_outstanding",
        lambda self, model: model in driver.outstanding,
    )
    for name in STAGES:
        monkeypatch.setattr(Experiment, name, getattr(driver, name))
    return driver


def test_main_provisions_only_outstanding_work_and_passes_the_derived_timeout(
    run_study, driver, monkeypatch, caplog
):
    monkeypatch.setenv("INDUCTION_MODELS", MODEL)
    with caplog.at_level("INFO"):
        run_study.main([])
    assert any("outstanding" in r.getMessage() for r in caplog.records)
    assert not driver.mock_calls

    driver.outstanding = (MODEL,)
    run_study.main([])
    budget = {"max_completion_tokens": 96_000, **run_study.COT_ARGS[MODEL]}
    timeout = run_study.request_timeout_seconds(96_000)
    assert driver.mock_calls == [
        call.provision(),
        call.run(MODEL, extra_args=budget, request_timeout=timeout),
        call.summarize(MODEL),
    ]

    driver.reset_mock()
    run_study.main(["--teardown"])
    assert driver.mock_calls == [call.teardown()], "nothing runs"


def test_main_reports_the_run_complete_at_its_two_clean_ends_only(
    run_study, driver, monkeypatch, capsys
):
    # A supervisor that adopted the process judges it by this line alone.
    done = "INDUCTION STUDY RUN COMPLETE"
    models = list(run_study.MODELS)[:2]

    def fails_last(model="", **_kwargs):
        # provision gets no model and fails outright.
        if model in ("", chosen[-1]):
            raise RuntimeError("a stage failed")

    # A fleet child runs one model; a run by hand can name more.
    for chosen in (models, models[:1]):
        monkeypatch.setenv("INDUCTION_MODELS", ",".join(chosen))
        # One outstanding model makes it a run. The first model is done when a
        # stage of the last one fails: the line would then report a half-run
        # shard as complete.
        for some, name in itertools.product((chosen, chosen[:1]), STAGES[:3]):
            driver.outstanding, broken = some, getattr(driver, name)
            broken.side_effect = fails_last
            with pytest.raises(RuntimeError, match="a stage failed"):
                run_study.main([])
            assert done not in capsys.readouterr().out
            broken.side_effect = None

        for driver.outstanding in (chosen, ()):
            run_study.main([])
            assert done in capsys.readouterr().out

    run_study.main(["--teardown"])
    assert done not in capsys.readouterr().out


def test_the_driver_refuses_a_shard_outside_its_bounds(run_study, monkeypatch):
    for raw in ("0/0", "2/2", "-1/1", "3/3", "-1/2", "5/3"):
        monkeypatch.setenv("INDUCTION_SHARD", raw)
        with pytest.raises(SystemExit, match="need count >= 1"):
            run_study._parse_shard("INDUCTION_SHARD")
    monkeypatch.setenv("INDUCTION_SHARD", "2/3")
    assert run_study._parse_shard("INDUCTION_SHARD") == (2, 3)


def test_another_pattern_reaches_the_prompts_under_a_name_of_its_own(
    run_study, monkeypatch
):
    pattern = PatternOptions(
        experiment="induction-other",
        periods=[1, 2, 3, 5, 8, 9, 16, 45, 720],
        expect_seq_len=720,
        labels=list("abcdefghi"),
        sep="; ",
    )
    monkeypatch.delenv("EC2_EXPERIMENT_TAG", raising=False)
    env = {PATTERN_ENV: pattern.to_env()}
    module, exc, _ = import_run_study("induction_run_study_pattern", env)
    assert exc is None, exc
    experiment = module.EXPERIMENT
    assert experiment.results_dir == NOTEBOOKS / "induction-other" / "results"
    assert experiment_name(experiment.results_dir) == "induction-other"
    assert experiment.experiment_tag == "induction-other"
    for driver in (module, run_study):
        monkeypatch.setattr(driver, "for_model", lambda model: StubTokenizer())
    quizzes = experiment.harness.make_quizzes(0, MODEL)
    assert tuple(quizzes) == tuple(CONDITIONS)
    prompt = quizzes["extens"][0].prompt
    assert "Every 45 positions write h.\n" in prompt
    assert "Position 720: a; b; c; d; e; f; g; h; i.\n" in prompt
    assert "positions 1 through 720 include 'a'?" in prompt
    answers = [720, 360, 240, 144, 90, 80, 45, 16, 1]
    assert [q.answer for q in quizzes["intens"]] == answers
    # The fleet and the ablations call the factory, which must not follow the
    # environment of their process.
    published = run_study.make_quizzes(0, MODEL)
    assert module.make_quizzes(0, MODEL) == published != quizzes

    monkeypatch.setenv("INDUCTION_MODELS", MODEL)
    budget = Mock(return_value=96_000)
    monkeypatch.setattr(module, "completion_budget", budget)
    monkeypatch.setattr(
        ReplicateHarness, "has_outstanding", lambda self, model: False
    )
    module.main([])
    seeds = module.STUDY.all_seeds
    assert budget.mock_calls == [call(MODEL, seeds, pattern=pattern)]


def test_another_patterns_prompts_set_its_budget(run_study, monkeypatch):
    monkeypatch.setattr(run_study, "for_model", lambda model: StubTokenizer())
    longer = PatternOptions(experiment="induction-other", sep=" and also ")
    published, other = (
        run_study.completion_budget(MODEL, range(1), **given)
        for given in ({}, {"pattern": longer})
    )
    assert other < published


def test_the_driver_refuses_another_pattern_without_a_name():
    env = {PATTERN_ENV: '{"sep": ";"}'}
    module, exc, _ = import_run_study("induction_run_study_unnamed", env)
    assert module is None and isinstance(exc, SystemExit)
    assert "experiment must name" in str(exc)


def test_a_bare_fleet_prefix_is_rejected_even_with_a_lane():
    """With the lane suffix, ``scaling--...`` would be a valid tag."""
    env = {
        "EC2_EXPERIMENT_TAG": "scaling-",
        "INDUCTION_SHARD": "0/2",
        "INDUCTION_MODELS": MODEL,
    }
    module, exc, _ = import_run_study("induction_run_study_bare_prefix", env)
    assert module is None
    assert isinstance(exc, SystemExit)
    assert "bare fleet prefix" in str(exc)


def test_the_shard_lane_tag_is_canonical_order_independent():
    def lane(models):
        env = {"INDUCTION_SHARD": "0/2", "INDUCTION_MODELS": models}
        module, exc, _ = import_run_study("induction_run_study_lane", env)
        assert exc is None, exc
        return module.EXPERIMENT

    forward = lane("qwen3.5-27b,gemma-4-e2b")
    reverse = lane("gemma-4-e2b,qwen3.5-27b")
    assert forward.experiment_tag == reverse.experiment_tag
    assert forward.experiment_tag.startswith("induction-scaling-")
    assert forward.experiment_tag.endswith("-s0of2")
    assert forward.state_file == reverse.state_file
