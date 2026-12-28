"""Offline tests of ``run_attention.py`` against the shared fakes."""

import inspect
import json
import os
import subprocess
import sys
import textwrap
from itertools import product
from unittest.mock import call, create_autospec

import pytest

from smolbench.experiments.run_config import load_run
from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import (
    DSV31,
    GEMMA,
    HORN_PROMPTS,
    S3_URI,
    CaptureBox,
    FakeAws,
    attention_replay,
    build_jobs,
    horn_row,
    raiser,
    set_meta,
    store_capture,
    stubs,
    write_results,
    write_rows,
    write_rung,
)

ar = attention_replay()
ABLATIONS = REPO_ROOT / "notebooks" / "ablations"
CLI_PATH = ABLATIONS / "run_attention.py"
HORN_CELLS = list(product((100, 101), HORN_PROMPTS, (0, 1)))
HORN_IDS = [f"horn.m20.{a}.s{s}.rep{r}" for s, a, r in HORN_CELLS]
RAN = AssertionError("the capture path was reached")


@pytest.fixture(name="cli")
def fixture_cli(monkeypatch):
    # The module shares ``ar`` with the fakes; ``snapshot_env`` stops its
    # ``EC2_*`` defaults from leaking.
    monkeypatch.setitem(sys.modules, "attention_replay", ar)
    return load_by_path(CLI_PATH, "run_attention_under_test", snapshot_env=True)


@pytest.fixture(name="main")
def fixture_main(cli, tmp_path):
    """Run one entry, for Gemma unless it names a model; check the exit code."""

    def main(*switches, code=0, **keys) -> None:
        config = tmp_path / "config.yaml"  # JSON is YAML
        runs = {"one": {"model": GEMMA} | keys}
        config.write_text(json.dumps({"runs": runs}, default=str))
        assert cli.main([str(config), "one", *switches]) == code

    return main


def _spy(monkeypatch, name, side_effect):
    """Replace ``ar.<name>`` by a spy with the real signature."""
    spy = create_autospec(getattr(ar, name), side_effect=side_effect)
    monkeypatch.setattr(ar, name, spy)
    return spy


def _wrap(monkeypatch, name, **fakes):
    """Run ``ar.<name>`` on stubs() and fakes; return the spy."""
    real = getattr(ar, name)
    return _spy(
        monkeypatch, name, lambda *a, **kw: real(*a, **kw, **stubs(), **fakes)
    )


def _boxed(monkeypatch, **box_kw):
    """Run ``replay_model`` on a new box; return (box, the spy)."""
    s3 = FakeAws()
    box = CaptureBox(s3, **box_kw)
    fakes = {"ec2": box, "s3_client_factory": lambda: s3, "poll_s": 0}
    return box, _wrap(monkeypatch, "replay_model", **fakes)


def _record(monkeypatch, name, report=None):
    """Replace ``ar.<name>`` by a spy that returns ``report``."""
    signature = inspect.signature(getattr(ar, name))

    def check(*args, **kw):
        # An unknown selection field is a TypeError here.
        ar.ReplaySelection(
            **signature.bind(*args, **kw).arguments.get("select", {})
        )
        return report or ar.ReplayReport(GEMMA)

    return _spy(monkeypatch, name, check)


def _root(tmp_path, model=GEMMA):
    write_results(tmp_path / "results" / "induction", model)
    return tmp_path / "results" / "induction"


def _horn(tmp_path, torn="") -> dict:
    """The keys of a deduction run; its eight rows sit at the default place."""
    rows = [horn_row(s, a, r) for s, a, r in HORN_CELLS]
    write_rows(tmp_path / f"results/horn/{GEMMA}.jsonl", rows, torn=torn)
    return {
        "study": "horn",
        "results_root": tmp_path / "results" / "induction",
        "rungs_dir": write_rung(tmp_path / "rungs"),
    }


def _saved(tmp_path, kind="report", folder="results") -> list:
    return sorted((tmp_path / folder).glob(f"attention_{kind}--*.json"))


def _report(tmp_path, kind="report", folder="results") -> dict:
    """The one saved report of its kind."""
    (path,) = _saved(tmp_path, kind, folder)
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    "env, want",
    [
        ({}, ["s3://smolbench-model-cache-414266451290/hf", "us-west-2", 240]),
        # What the caller exported wins; only the variable left unset takes the
        # default.
        (
            {
                "EC2_S3_MODEL_CACHE": "s3://mine/cache",
                "EC2_MAX_LIFETIME_MIN": "60",
            },
            ["s3://mine/cache", "us-west-2", 60],
        ),
    ],
)
def test_the_provider_defaults_are_set_before_the_provider_is_imported(
    env, want
) -> None:
    """Only a fresh process shows it: the provider reads its env on import.

    Network and AWS calls raise there: the module must import without either.
    """
    script = textwrap.dedent(
        f"""
        import json, socket, sys
        sys.path[:0] = [{str(REPO_ROOT)!r}]
        from tests._paths import load_by_path

        def refuse(*a, **k):
            raise AssertionError("network or AWS touched at import")

        socket.socket.connect = socket.getaddrinfo = refuse
        import botocore.client
        botocore.client.ClientCreator.create_client = refuse
        assert "smolbench.hosting.lifecycle" not in sys.modules
        load_by_path({str(CLI_PATH)!r}, "run_attention_probe")
        assert not {{"boto3", "smolbench.hosting.lifecycle","""
        """ "smolbench.serving.ec2"} & set(sys.modules)
        from smolbench.serving import provider
        cache = provider.model_cache_uri()  """
        """# the driver's own way to the lifecycle
        from smolbench.hosting import lifecycle as ec2
        print(json.dumps([cache, ec2.EC2_S3_CACHE_REGION, """
        """ec2.EC2_MAX_LIFETIME_MIN]))
    """
    )
    clean = {k: v for k, v in os.environ.items() if not k.startswith("EC2_")}
    done = subprocess.run(
        [sys.executable, "-I", "-c", script],
        env={**clean, **env},
        capture_output=True,
        text=True,
        cwd=REPO_ROOT.parent,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == want


def test_default_locations_are_those_of_the_study_runs(cli) -> None:
    bucket = "s3://smolbench-rebuttals-414266451290/bedrock-trio"
    assert cli.default_locations(False) == (
        ar.bt.RESULTS_DIR / "induction",
        f"{bucket}/attention-v2",
    )
    assert cli.default_locations(False)[1] == ar.DEFAULT_S3_URI
    smoke = ar.bt.SMOKE_PREFIX
    assert cli.default_locations(True) == (
        ar.bt.RESULTS_DIR / smoke / "induction",
        f"{bucket}/{smoke}/attention-v2",
    )


AUDIT = {"audit_only": True}


@pytest.mark.parametrize(
    "key, value, others",
    [
        *(("audit_workers", count, {}) for count in (0, -1, "x", 1.5)),
        ("seeds", "5-2", {}),
        ("reps", "a", {"study": "horn"}),
        ("arms", [], {"study": "horn"}),
        ("job_ids", [], {}),
        ("job_ids", "abc", {}),
        ("seeds", [True], {}),
        ("reps", [1.5], {"study": "horn"}),
        ("arms", "lem", {"study": "horn"}),
        ("label_added_lines", "yes", {}),
        ("label_answer_tokens", 1, {}),
        ("job_ids", ["@empty.txt"], {}),
        ("job_ids", ["@missing.txt"], {}),
        ("instance_types", [], {}),
        ("mode", "rows", {}),
        ("capture_max_model_len", 0, {}),
        ("study", "proof", {}),
        ("gate_tol", "x", {}),
        ("execute_model_timeout_s", 1.5, {}),
        ("gpu_memory_utilization", "high", {}),
        # The launch decision is a word of the command line, never a key.
        ("approved", True, {}),
        # Keys that no longer exist: every model needs only --approved, and an
        # audit opens every array.
        ("allow_unverified_serve", True, {"model": DSV31}),
        ("audit_arrays", "sample", {}),
        # Valid values in the wrong place: deduction keys in the induction
        # study, serve keys in an audit.
        ("horn_rows", "x.jsonl", {}),
        ("rungs_dir", "r", {}),
        ("arms", ["intens"], {}),
        ("reps", "0", {}),
        ("fill", True, {"smoke": True}),
        ("fill", True, AUDIT | {"job_ids": ["a"]}),
        ("gate_tol", 0.05, AUDIT),
        ("gate_tol", 0, AUDIT),
        ("execute_model_timeout_s", 3600, AUDIT),
        ("gpu_memory_utilization", 0.9, AUDIT),
    ],
)
def test_a_bad_value_is_an_error_naming_the_key(
    cli, main, tmp_path, monkeypatch, key, value, others
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty.txt").write_text("\n \n")
    for name in ("replay_model", "plan_replay", "audit_existing"):
        monkeypatch.setattr(cli.ar, name, raiser(RAN))
    with pytest.raises(
        SystemExit, match=rf"config\.yaml:\n  runs\.one\b.*\b{key}\b"
    ) as caught:
        main("--approved", **others, **{key: value})
    # A message, so the process exits with 1.
    assert isinstance(caught.value.code, str)


@pytest.mark.parametrize("switches", [[], ["--approved"]])
@pytest.mark.parametrize(
    "key, others",
    [
        *(
            (name, {name: bad})
            for name in ("batch_timeout_s", "url_ttl_s")
            for bad in (0, -1, 1.5, True)
        ),
        *(
            ("url_ttl_s", {"url_ttl_s": ttl, "batch_timeout_s": 2400})
            for ttl in (100, 2400)
        ),
        # Against the default of the other key.
        ("url_ttl_s", {"url_ttl_s": 2400}),
        ("url_ttl_s", {"batch_timeout_s": 3600}),
    ],
)
def test_a_bad_time_limit_is_refused_by_a_plan_only_run_too(
    cli, main, monkeypatch, switches, key, others
) -> None:
    for name in ("replay_model", "plan_replay"):
        monkeypatch.setattr(cli.ar, name, raiser(RAN))
    with pytest.raises(SystemExit, match=rf"\n  runs\.one\b.*\b{key}\b"):
        main(*switches, **others)


def test_the_committed_file_holds_the_documented_replays(cli) -> None:
    path = ABLATIONS / "configs" / "attention.yaml"
    horn = {
        "seeds": list(range(100, 190)),
        "arms": ["lem", "pad", "both", "tjunk"],
        "reps": [0, 1, 2],
    }
    for study, keys in (("induction", {"mode": "summary"}), ("horn", horn)):
        run = cli.AttentionRun(model=GEMMA, study=study, **keys)
        assert load_run(path, study, cli.AttentionRun) == run
        # The longest DeepSeek cells need this context and memory share.
        run = cli.AttentionRun(
            model=DSV31,
            study=study,
            capture_max_model_len=122880,
            gpu_memory_utilization=0.98,
            **keys,
        )
        assert load_run(path, f"deepseek-{study}", cli.AttentionRun) == run


def test_the_entropy_plot_reads_the_captures_only_when_asked(monkeypatch):
    plot = load_by_path(
        ABLATIONS / "plot_entropy.py", "plot_entropy_under_test"
    )
    calls = []
    monkeypatch.setattr(plot, "recompute", lambda: calls.append("recompute"))
    monkeypatch.setattr(plot, "plot", lambda: calls.append("plot") or [])
    assert plot.main([]) == 0 and calls == ["plot"]
    config = str(ABLATIONS / "configs" / "plot_entropy.yaml")
    assert plot.main([config, "recompute"]) == 0
    assert calls == ["plot", "recompute", "plot"]


def test_a_recompute_pulls_the_captures_and_reads_that_mirror(
    tmp_path, monkeypatch, capsys
):
    plot = load_by_path(
        ABLATIONS / "plot_entropy.py", "plot_entropy_under_test"
    )
    monkeypatch.setitem(sys.modules, "attention_replay", ar)
    monkeypatch.setattr(plot, "RESULTS_DIR", tmp_path)
    mirror, pulled = tmp_path / "attention-v2", []

    def pull(*_args, study, **_kw):
        pulled.append(study)
        return 7

    def read(key, folder):
        assert (key, folder) == (GEMMA, mirror)
        assert pulled == ["induction", "horn"]
        stats = {name: 0.5 for _, name, _ in plot.STATISTICS}
        stats |= {
            "prompt_entropy_jobs": 2,
            "prompt_entropy_global_per_job": [1.0, 3.0],
            "job_labels": [f"m64/lem/s{s}.rep0" for s in (0, 1)],
        }
        return {("horn", "lem"): stats}

    pull = _spy(monkeypatch, "pull_captures", pull)
    monkeypatch.setattr(ar, "read_entropy_table", read)
    plot.recompute(plot.MODELS[:1])
    assert pull.call_args == call(
        ar.DEFAULT_S3_URI, mirror, [GEMMA], study="horn"
    )
    saved = json.loads((tmp_path / f"attention_ci--{GEMMA}.json").read_text())
    assert saved["horn/lem"]["mean"] == 2.0
    out = capsys.readouterr().out
    assert "horn: 7 capture files copied" in out
    assert "horn lem: n 2, prompt H 0.500, sd 0.500, global 0.500" in out


def test_without_approved_the_plan_is_printed_and_nothing_is_built(
    cli, main, tmp_path, monkeypatch, capsys
) -> None:
    root = _root(tmp_path)
    seen = _wrap(monkeypatch, "plan_replay")
    for target in ("replay_model", "_default_s3_factory"):
        monkeypatch.setattr(ar, target, raiser(RAN))
    monkeypatch.setattr("boto3.session.Session", raiser(RAN))
    keys = {"results_root": root, "report_dir": tmp_path / "reports"}
    labels = {"label_added_lines": True, "label_answer_tokens": True}
    main(**keys, **labels, seeds="0-1")
    out = capsys.readouterr().out
    assert f"{GEMMA}: 2 runs, 3 marks -> 3 jobs" in out
    assert "plan only" in out
    assert "selected jobs" not in out
    assert "label_added_lines: the extens listing is class 1" in out
    assert "class-4 tokens" in out
    # The defaults --approved would launch with.
    settings = out[out.index("serve settings") :]
    assert "3600" in settings and "0.03" in settings
    # The plan got what the run would: seeds, root, labels and the default
    # destination.
    want = {
        "seeds": [0, 1],
        "mode": None,
        "job_ids": None,
    } | labels
    given = seen.call_args.kwargs
    s3_uri = cli.default_locations(False)[1]
    assert seen.call_args.args == (GEMMA, root, s3_uri)
    assert "study" not in given
    assert {name: given[name] for name in want} == want
    assert not (tmp_path / "reports").exists()
    for bad, word in (
        ({"gate_tol": 0.2}, "gate_tol"),
        ({"model": "no-such-model"}, "no-such-model"),
        ({"job_ids": ["s9.intens.nope.q0"]}, "s9.intens.nope.q0"),
    ):
        main(code=1, **keys, **bad)
        captured = capsys.readouterr()
        assert word in captured.err and "plan only" not in captured.out


#: Every keyword the driver passes to ``replay_model``, at its default.
DEFAULTS = {
    "approved": True,
    "instance_types": None,
    "batch_timeout_s": 2400,
    "url_ttl_s": 3600,
    "audit_workers": 8,
    "run_label": None,
    "mode": None,
    "fill": False,
    "gate_tol": None,
    "execute_model_timeout_s": None,
    "gpu_memory_utilization": None,
    "seeds": None,
    "job_ids": None,
    "capture_max_model_len": None,
    "label_added_lines": False,
    "label_answer_tokens": False,
}


def test_an_approved_run_passes_every_key_and_names_its_report(
    cli, main, tmp_path, monkeypatch
) -> None:
    root, seen = _root(tmp_path), _record(monkeypatch, "replay_model")
    results = tmp_path / "results"
    main("--approved", results_root=root)
    s3_uri = cli.default_locations(False)[1]
    assert seen.call_args == call(
        GEMMA, root, s3_uri, **DEFAULTS, engine_log_dir=results
    )
    (path,) = _saved(tmp_path)
    assert path.name.startswith(f"attention_report--{GEMMA}--")

    (tmp_path / "ids.txt").write_text(f"{HORN_IDS[0]}\n\n  {HORN_IDS[3]}  \n")
    passed = {
        "study": "horn",
        "arms": ["lem", "pad"],
        "mode": "summary",
        "capture_max_model_len": 65536,
        "run_label": "lem",
        "fill": True,
        "gate_tol": 0.05,
        "execute_model_timeout_s": 7200,
        "gpu_memory_utilization": 0.95,
        "instance_types": ["p5.48xlarge"],
        "audit_workers": 2,
        "batch_timeout_s": 5,
        "url_ttl_s": 6,
        "label_added_lines": True,
        "label_answer_tokens": True,
    }
    main(
        "--approved",
        **_horn(tmp_path) | passed,
        reps="0-1",
        seeds="100",
        smoke=True,
        job_ids=[f"@{tmp_path / "ids.txt"}", HORN_IDS[5]],
        report_dir=tmp_path / "out",
    )
    want = DEFAULTS | passed
    want |= {
        "engine_log_dir": tmp_path / "out",
        "horn_rows": results / "horn" / f"{GEMMA}.jsonl",
        "rungs_dir": tmp_path / "rungs",
        "reps": [0, 1],
        "seeds": [100],
        "job_ids": [HORN_IDS[0], HORN_IDS[3], HORN_IDS[5]],
    }
    s3_uri = cli.default_locations(True)[1]
    assert seen.call_args == call(GEMMA, root, s3_uri, **want)
    (path,) = _saved(tmp_path, folder="out")
    assert path.name.startswith(f"attention_report--horn--{GEMMA}--")


COUNTS = (
    f"{GEMMA}: 3 verified, 0 failed, 0 failed the audit, "
    "0 already stored, 0 partial, 2 manifests"
)
REFUSAL = "TerminateInstances denied"
DENIED = [RuntimeError(REFUSAL)]


@pytest.mark.parametrize(
    "box_kw, code, printed, error, saved",
    [
        ({}, 0, COUNTS, "", "verified"),
        # An old plugin: the audit refuses every capture.
        ({"meta_version": 1}, 3, "3 failed the audit", "", "audit_failures"),
        ({"attn_exc": RuntimeError("no route")}, 1, "", "no route", None),
        ({"shutdown_script": DENIED}, 4, "3 verified", REFUSAL, "verified"),
    ],
)
def test_approved_run_prints_saves_its_counts_maps_failures_to_exit_codes(
    main, tmp_path, monkeypatch, capsys, box_kw, code, printed, error, saved
) -> None:
    box, _ = _boxed(monkeypatch, **box_kw)
    main("--approved", code=code, results_root=_root(tmp_path))
    out, err = capsys.readouterr()
    assert printed in out and error in err
    assert box.calls[-1] == "shutdown"
    if saved is None:
        assert not _saved(tmp_path)
        return
    report = _report(tmp_path)
    assert len(report[saved]) == report["plan"]["jobs"] == 3
    assert len(report["manifests"]) == 2
    for arm in ("intens", "noise_intens"):
        assert f"arm {arm}: 0 over the" in out


def test_a_report_that_cannot_be_written_does_not_turn_exit_code_4_into_1(
    main, tmp_path, monkeypatch, capsys
) -> None:
    _boxed(monkeypatch, shutdown_script=DENIED)
    blocker = tmp_path / "blocker"  # a file where the report folder should be
    blocker.write_text("")
    main("--approved", code=4, results_root=_root(tmp_path), report_dir=blocker)
    assert "could not be written" in capsys.readouterr().err


DEATH = {
    "failed": {"a": "engine died during this job"},
    "not_sent": ["b", "c"],
    "engine_died": "a: HTTP Error 500",
    "engine_log": "x.log",
}


@pytest.mark.parametrize(
    "fields, printed",
    [
        ({"failed": {"a": "gate"}}, ["1 failed, ", "a: gate"]),
        ({"not_sent": ["b"]}, ["1 not sent"]),
        (DEATH, ["2 not sent", "engine died: a: HTTP", "engine log: x.log"]),
    ],
)
def test_failed_or_unsent_jobs_and_an_engine_death_are_printed_and_exit_3(
    main, tmp_path, monkeypatch, capsys, fields, printed
) -> None:
    report = ar.ReplayReport(GEMMA, **fields)
    seen = _record(monkeypatch, "replay_model", report)
    labels = {"label_added_lines": True, "label_answer_tokens": True}
    main("--approved", code=3, results_root=_root(tmp_path), **labels)
    # The labels reach an induction run too.
    assert seen.call_args.kwargs.items() >= labels.items()
    out = capsys.readouterr().out
    assert all(text in out for text in printed), out
    assert _report(tmp_path).items() >= fields.items()


def test_deepseek_launches_on_the_approval_switch_alone(
    main, tmp_path, monkeypatch
) -> None:
    box, _ = _boxed(monkeypatch)
    main("--approved", model=DSV31, results_root=_root(tmp_path, DSV31))
    assert box.calls[-1] == "shutdown"


@pytest.fixture(name="audit_cli")
def fixture_audit_cli(cli, no_ec2, monkeypatch):
    """The driver with every route to a box or a plan failing the test."""
    del no_ec2  # Unused: requested for its patches, which refuse every box.
    for name in ("replay_model", "plan_replay"):
        monkeypatch.setattr(cli.ar, name, raiser(RAN))
    return cli


@pytest.mark.parametrize("switches", [[], ["--approved"]])
def test_audit_only_audits_the_stored_captures_and_never_launches(
    audit_cli, main, tmp_path, monkeypatch, capsys, switches
) -> None:
    root, s3 = _root(tmp_path), FakeAws()
    s3_uri = audit_cli.default_locations(False)[1]
    seen = _wrap(monkeypatch, "audit_existing", s3_client_factory=lambda: s3)
    keys = AUDIT | {"results_root": root}
    # Nothing captured is no failure.
    main(*switches, **keys, report_dir=tmp_path / "empty")
    assert "3 planned job(s) have no capture" in capsys.readouterr().out
    assert not s3.puts
    assert _report(tmp_path, "audit", "empty")["not_captured"] == 3

    # Three captures under the default destination with no manifest: the audit
    # never ran.
    items, *_ = build_jobs(root, ar.parse_s3_uri(s3_uri)[1])
    jobs = [item.job for item in items]
    for job in jobs:
        store_capture(s3, job)
    set_meta(s3, jobs[1], 0, n_tokens=999)
    main(*switches, code=3, **keys)
    out = capsys.readouterr().out
    assert (
        f"{GEMMA}: 2 verified, 0 failed, 1 failed the audit, "
        "0 already stored, 0 partial, 2 manifests" in out
    )
    assert jobs[1].job_id in out
    # Defaults: 8 workers, every seed, the default destination.
    args, kw = seen.call_args
    assert args == (GEMMA, root, s3_uri)
    assert (kw["workers"], kw["seeds"]) == (8, None)
    (path,) = _saved(tmp_path, "audit")
    assert path.name.startswith(f"attention_audit--{GEMMA}--")
    assert not _saved(tmp_path)
    saved = json.loads(path.read_text())
    assert list(saved["audit_failures"]) == [jobs[1].job_id]
    assert saved["instance_type"] is None


def test_audit_only_passes_its_options_through_for_both_studies(
    audit_cli, main, tmp_path, monkeypatch, capsys
) -> None:
    seen = _record(monkeypatch, "audit_existing")
    root = tmp_path / "results" / "induction"
    options = AUDIT | {"audit_workers": 3}
    keys = options | {"results_root": root, "smoke": True, "seeds": "0"}
    main(**keys, report_dir=tmp_path / "out")
    want = {
        "workers": 3,
        "job_ids": None,
        "capture_max_model_len": None,
        "label_added_lines": False,
        "label_answer_tokens": False,
    }
    s3_uri = audit_cli.default_locations(True)[1]
    assert seen.call_args == call(GEMMA, root, s3_uri, **want, seeds=[0])
    assert len(_saved(tmp_path, "audit", "out")) == 1
    main(
        **options,
        **_horn(tmp_path),
        arms=["pad"],
        seeds="101",
        reps="1",
        job_ids=[HORN_IDS[7]],
        s3_uri=S3_URI,
    )
    want |= {
        "study": "horn",
        "arms": ["pad"],
        "seeds": [101],
        "reps": [1],
        "job_ids": [HORN_IDS[7]],
        "rungs_dir": tmp_path / "rungs",
        "horn_rows": tmp_path / "results" / "horn" / f"{GEMMA}.jsonl",
    }
    assert seen.call_args == call(GEMMA, root, S3_URI, **want)
    (path,) = _saved(tmp_path, "audit")
    assert path.name.startswith(f"attention_audit--horn--{GEMMA}--")
    path.unlink()
    unreachable = raiser(RuntimeError("S3 unreachable"))
    monkeypatch.setattr(ar, "audit_existing", unreachable)
    main(code=1, **keys)
    assert "S3 unreachable" in capsys.readouterr().err
    assert not _saved(tmp_path, "audit")


def test_the_horn_plan_takes_every_filter_and_lists_selected_jobs(
    cli, main, tmp_path, monkeypatch, capsys
):
    seen = _wrap(monkeypatch, "plan_replay")
    monkeypatch.setattr(cli.ar, "replay_model", raiser(RAN))
    keys = _horn(tmp_path, torn="{")
    other = tmp_path / "elsewhere.jsonl"
    other.write_text((tmp_path / f"results/horn/{GEMMA}.jsonl").read_text())
    want = {"arms": ["lem", "pad"], "horn_rows": other, "mode": "mass"}
    main(**keys, **want, seeds="100", reps="0")
    want |= {"study": "horn", "seeds": [100], "reps": [0]}
    given = seen.call_args.kwargs
    assert {name: given[name] for name in want} == want
    out = capsys.readouterr().out
    assert "arm lem: 1 jobs" in out
    assert "arm pad: 1 jobs" in out
    assert "capture mode: mass" in out
    assert "class-1 tokens" not in out
    main(**keys, label_added_lines=True, label_answer_tokens=True)
    given = seen.call_args.kwargs
    assert given["label_added_lines"] is given["label_answer_tokens"] is True
    out = capsys.readouterr().out
    assert "label_added_lines: the added lines of every padded arm" in out
    assert "class-1 tokens 0 total" in out
    picked = [HORN_IDS[7], HORN_IDS[0]]
    main(
        **keys,
        job_ids=picked,
        fill=True,
        execute_model_timeout_s=7200,
        gate_tol=0.05,
        gpu_memory_utilization=0.95,
        capture_max_model_len=5000,
    )
    out = capsys.readouterr().out
    given = seen.call_args.kwargs
    assert sorted(given["job_ids"]) == sorted(picked)
    assert given["horn_rows"].parent.name == "horn"
    for job_id in HORN_IDS:
        assert (job_id in out) == (job_id in picked), job_id
    assert "selected jobs (2)" in out and "plan only" in out
    assert "  error: " in out and "torn" in out
    # What --approved would launch with.
    settings = out[out.index("serve settings") :]
    for needle in ("7200", "0.05", "0.95", "5000", "fill"):
        assert needle in settings, needle
