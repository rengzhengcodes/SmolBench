"""Offline tests of the command line ``notebooks/ablations/run_attention.py``, run against the shared fakes."""
import functools
import inspect
import json
import os
import subprocess
import sys
import textwrap

import pytest

from tests._paths import REPO_ROOT, load_by_path
from tests.fakes import (
    DSV31, GEMMA, HORN_PROMPTS, S3_URI, CaptureBox, FakeAws, attention_replay, build_jobs, horn_row, raiser,
    set_meta, store_capture, stubs, write_results, write_rows, write_rung)

ar = attention_replay()
CLI_PATH = REPO_ROOT / "notebooks" / "ablations" / "run_attention.py"
HORN_IDS = [f"horn.m20.{a}.s{s}.rep{r}" for s in (100, 101) for a in HORN_PROMPTS for r in (0, 1)]
RAN = AssertionError("the capture path was reached")


@pytest.fixture
def cli(monkeypatch):
    # The module shares ``ar`` with the fakes; ``snapshot_env`` stops its ``EC2_*`` defaults from leaking.
    monkeypatch.setitem(sys.modules, "attention_replay", ar)
    return load_by_path(CLI_PATH, "run_attention_under_test", snapshot_env=True)


def _wrap(monkeypatch, cli, name, **fakes) -> dict:
    """Run ``cli.ar.<name>`` against the fakes; return what the command line passed to it."""
    seen, real = {}, getattr(ar, name)

    @functools.wraps(real)
    def call(*args, **kw):
        seen.update(kw, args=args)
        return real(*args, **kw, **fakes)

    monkeypatch.setattr(cli.ar, name, call)
    return seen


def _record(monkeypatch, cli, name, report=None) -> dict:
    """Replace ``cli.ar.<name>`` by a recorder that returns ``report`` and takes only what the real one takes."""
    seen, real = {}, getattr(ar, name)

    @functools.wraps(real)
    def call(*args, **kw):
        bound = inspect.signature(real).bind(*args, **kw).arguments
        ar.ReplaySelection(**bound.get("select", {}))  # an unknown selection field is a TypeError here
        seen.update(kw, args=args)
        return report or ar.ReplayReport(GEMMA)

    monkeypatch.setattr(cli.ar, name, call)
    return seen


def _root(tmp_path, model=GEMMA):
    write_results(tmp_path / "results" / "induction", model)
    return tmp_path / "results" / "induction"


def _horn_argv(tmp_path, *extra, torn=""):
    """The arguments of a deduction run over eight cells whose rows sit at the default place."""
    write_rows(tmp_path / "results" / "horn" / f"{GEMMA}.jsonl",
               [horn_row(s, a, r) for s in (100, 101) for a in HORN_PROMPTS for r in (0, 1)], torn=torn)
    return ["--model", GEMMA, "--study", "horn", "--results-root", str(tmp_path / "results" / "induction"),
            "--rungs-dir", str(write_rung(tmp_path / "rungs")), *extra]


def _saved(tmp_path, kind="report", folder="results") -> list:
    return sorted((tmp_path / folder).glob(f"attention_{kind}--*.json"))


@pytest.mark.parametrize("env, want", [
    ({}, ["s3://smolbench-model-cache-414266451290/hf", "us-west-2", 240]),
    # What the caller exported wins; only the variable left unset takes the default.
    ({"EC2_S3_MODEL_CACHE": "s3://mine/cache", "EC2_MAX_LIFETIME_MIN": "60"}, ["s3://mine/cache", "us-west-2", 60])])
def test_the_provider_defaults_are_set_before_the_provider_is_imported(env, want) -> None:
    """The provider reads its environment on import, so only a fresh process shows the order.

    Network and AWS calls raise there first: the module must import without touching either.
    """
    script = textwrap.dedent(f"""
        import importlib.util, json, socket, sys
        sys.path[:0] = [{str(REPO_ROOT)!r}]

        def refuse(*a, **k):
            raise AssertionError("network or AWS touched at import")

        socket.socket.connect = socket.getaddrinfo = refuse
        import botocore.client
        botocore.client.ClientCreator.create_client = refuse
        assert "smolbench.core.ec2.lifecycle" not in sys.modules
        spec = importlib.util.spec_from_file_location("run_attention_probe", {str(CLI_PATH)!r})
        module = importlib.util.module_from_spec(spec)
        sys.modules["run_attention_probe"] = module
        spec.loader.exec_module(module)
        from smolbench.core.ec2 import lifecycle as ec2
        print(json.dumps([ec2.EC2_S3_MODEL_CACHE, ec2.EC2_S3_CACHE_REGION, ec2.EC2_MAX_LIFETIME_MIN]))
    """)
    clean = {k: v for k, v in os.environ.items()
             if k not in ("EC2_S3_MODEL_CACHE", "EC2_S3_CACHE_REGION", "EC2_MAX_LIFETIME_MIN")}
    done = subprocess.run([sys.executable, "-I", "-c", script], env={**clean, **env}, capture_output=True,
                          text=True, cwd=REPO_ROOT.parent, timeout=300, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == want


def test_default_locations_follow_the_notebook(cli) -> None:
    bucket = "s3://smolbench-rebuttals-414266451290/bedrock-trio"
    assert cli.default_locations(False) == (ar.bt.RESULTS_DIR / "induction", f"{bucket}/attention-v2")
    assert cli.default_locations(False)[1] == ar.DEFAULT_S3_URI
    smoke = ar.bt.SMOKE_PREFIX
    assert cli.default_locations(True) == (ar.bt.RESULTS_DIR / smoke / "induction", f"{bucket}/{smoke}/attention-v2")


@pytest.mark.parametrize("flag, value", [
    *(("--audit-workers", count) for count in ("0", "-1", "x", "1.5")),
    ("--seeds", "5-2"), ("--reps", "a"), ("--job-ids", "@empty.txt"), ("--job-ids", "@missing.txt"),
    ("--mode", "rows"), ("--capture-max-model-len", "0"), ("--study", "proof"), ("--gate-tol", "x"),
    ("--exec-timeout-s", "1.5"), ("--gpu-memory-utilization", "high"),
    # Valid values in the wrong place: deduction flags in the induction study, serve flags in an audit.
    ("--rows", "x.jsonl"), ("--rungs-dir", "r"), ("--arms", "intens"), ("--reps", "0"), ("--fill", "--smoke"),
    ("--fill", "--audit-only --job-ids a"), ("--gate-tol", "0.05 --audit-only"),
    ("--exec-timeout-s", "3600 --audit-only"), ("--gpu-memory-utilization", "0.9 --audit-only")])
def test_a_bad_value_exits_2_naming_the_flag(cli, tmp_path, monkeypatch, capsys, flag, value) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty.txt").write_text("\n \n")
    with pytest.raises(SystemExit) as caught:
        cli.main(["--model", GEMMA, flag, *value.split()])
    # The last line is the error itself; the usage above it names every flag.
    assert caught.value.code == 2 and flag in capsys.readouterr().err.strip().splitlines()[-1]


def test_without_approved_the_plan_is_printed_and_nothing_is_built(cli, tmp_path, monkeypatch, capsys) -> None:
    root = _root(tmp_path)
    seen = _wrap(monkeypatch, cli, "plan_replay", **stubs())
    for target in ("replay_model", "_default_s3_factory"):
        monkeypatch.setattr(ar, target, raiser(RAN))
    monkeypatch.setattr("boto3.session.Session", raiser(RAN))
    argv = ["--model", GEMMA, "--results-root", str(root), "--report-dir", str(tmp_path / "reports")]
    assert cli.main([*argv, "--seeds", "0-1", "--label-added-lines", "--label-answer-tokens"]) == 0
    out = capsys.readouterr().out
    assert f"{GEMMA}: 2 runs, 3 marks -> 3 jobs" in out and "plan only" in out and "selected jobs" not in out
    assert "label_added_lines: the extens listing is class 1" in out and "class-4 tokens" in out
    settings = out[out.index("serve settings"):]  # the defaults --approved would launch with
    assert "3600" in settings and "0.03" in settings
    # The plan got what the run would: seeds, root, labels and the default destination.
    want = {"args": (root, [GEMMA]), "seeds": [0, 1], "s3_uri": cli.default_locations(False)[1], "mode": None,
            "job_ids": None, "label_added_lines": True, "label_answer_tokens": True}
    assert {name: seen[name] for name in want} == want and "study" not in seen
    assert not (tmp_path / "reports").exists()
    for bad, word in ((["--gate-tol", "0.2"], "gate_tol"), (["--model", "no-such-model"], "no-such-model"),
                      (["--job-ids", "s9.intens.nope.q0"], "s9.intens.nope.q0")):
        assert cli.main([*argv, *bad]) == 1
        captured = capsys.readouterr()
        assert word in captured.err and "plan only" not in captured.out


#: Every keyword the command line passes to ``replay_model``, at its default.
DEFAULTS = {
    "approved": True, "allow_unverified_serve": False, "instance_types": None, "batch_timeout_s": 2400,
    "url_ttl_s": 3600, "audit_arrays": "all", "audit_workers": 8, "run_label": None, "mode": None, "fill": False,
    "gate_tol": None, "execute_model_timeout_s": None, "gpu_memory_utilization": None, "seeds": None,
    "job_ids": None, "capture_max_model_len": None, "label_added_lines": False, "label_answer_tokens": False}


def test_an_approved_run_passes_every_flag_and_names_its_report(cli, tmp_path, monkeypatch) -> None:
    root, seen = _root(tmp_path), _record(monkeypatch, cli, "replay_model")
    results = tmp_path / "results"
    assert cli.main(["--model", GEMMA, "--results-root", str(root), "--approved"]) == 0
    s3_uri = cli.default_locations(False)[1]
    assert seen == DEFAULTS | {"args": (GEMMA, root, s3_uri), "engine_log_dir": results}
    (path,) = _saved(tmp_path)
    assert path.name.startswith(f"attention_report--{GEMMA}--")

    seen.clear()
    (tmp_path / "ids.txt").write_text(f"{HORN_IDS[0]}\n\n  {HORN_IDS[3]}  \n")
    argv = _horn_argv(tmp_path, *"""--approved --arms lem pad --reps 0-1 --seeds 100 --mode summary
        --capture-max-model-len 65536 --run-label lem --fill --gate-tol 0.05 --exec-timeout-s 7200
        --gpu-memory-utilization 0.95 --instance-types p5.48xlarge --audit-workers 2 --audit-arrays sample
        --batch-timeout-s 5 --url-ttl-s 6 --allow-unverified-serve --label-added-lines --label-answer-tokens
        --smoke""".split(), "--job-ids", f"@{tmp_path / 'ids.txt'}", HORN_IDS[5], "--report-dir", str(tmp_path / "out"))
    assert cli.main(argv) == 0
    assert seen == DEFAULTS | {
        "args": (GEMMA, root, cli.default_locations(True)[1]), "engine_log_dir": tmp_path / "out", "study": "horn",
        "horn_rows": results / "horn" / f"{GEMMA}.jsonl", "rungs_dir": tmp_path / "rungs", "arms": ["lem", "pad"],
        "reps": [0, 1], "seeds": [100], "mode": "summary", "capture_max_model_len": 65536, "run_label": "lem",
        "fill": True, "gate_tol": 0.05, "execute_model_timeout_s": 7200, "gpu_memory_utilization": 0.95,
        "instance_types": ["p5.48xlarge"], "audit_workers": 2, "audit_arrays": "sample", "batch_timeout_s": 5,
        "url_ttl_s": 6, "allow_unverified_serve": True, "label_added_lines": True, "label_answer_tokens": True,
        "job_ids": [HORN_IDS[0], HORN_IDS[3], HORN_IDS[5]]}
    (path,) = _saved(tmp_path, folder="out")
    assert path.name.startswith(f"attention_report--horn--{GEMMA}--")


def test_an_approved_run_prints_and_saves_its_counts_and_maps_failures_to_exit_codes(
        cli, tmp_path, monkeypatch, capsys) -> None:
    s3 = FakeAws()
    box = CaptureBox(s3)
    _wrap(monkeypatch, cli, "replay_model", ec2=box, s3_client_factory=lambda: s3, poll_s=0, **stubs())
    argv = ["--model", GEMMA, "--results-root", str(_root(tmp_path)), "--approved", "--report-dir"]
    assert cli.main([*argv, str(tmp_path / "ok")]) == 0
    out = capsys.readouterr().out
    assert f"{GEMMA}: 3 verified, 0 failed, 0 failed the audit, 0 already stored, 0 partial, 2 manifests" in out
    assert "arm intens: 0 over the" in out and "arm noise_intens: 0 over the" in out
    saved = json.loads(_saved(tmp_path, folder="ok")[0].read_text())
    assert len(saved["verified"]) == 3 and len(saved["manifests"]) == 2 and saved["plan"]["jobs"] == 3

    s3.objects.clear()
    box.meta_version = 1  # an old plugin: the audit refuses every capture
    assert cli.main([*argv, str(tmp_path / "bad")]) == 3
    assert "3 failed the audit" in capsys.readouterr().out
    assert len(json.loads(_saved(tmp_path, folder="bad")[0].read_text())["audit_failures"]) == 3

    s3.objects.clear()
    box.attn_exc = RuntimeError("box unreachable")
    assert cli.main([*argv, str(tmp_path / "none")]) == 1
    assert "box unreachable" in capsys.readouterr().err
    assert box.calls[-1] == "shutdown" and not _saved(tmp_path, folder="none")
    _record(monkeypatch, cli, "replay_model", ar.ReplayReport(GEMMA, not_sent=["b"]))
    assert cli.main([*argv, str(tmp_path / "unsent")]) == 3, "unsent jobs alone are a failure"


def test_a_shutdown_failure_exits_4_after_writing_the_report(cli, tmp_path, monkeypatch, capsys) -> None:
    s3 = FakeAws()
    box = CaptureBox(s3, shutdown_script=[RuntimeError("TerminateInstances denied")])
    _wrap(monkeypatch, cli, "replay_model", ec2=box, s3_client_factory=lambda: s3, poll_s=0, **stubs())
    code = cli.main(["--model", GEMMA, "--results-root", str(_root(tmp_path)), "--approved"])
    captured = capsys.readouterr()
    assert code == 4 and "TerminateInstances denied" in captured.err
    assert "3 verified" in captured.out
    (path,) = (tmp_path / "results").glob("attention_report--*.json")
    assert len(json.loads(path.read_text())["verified"]) == 3
    # A report that cannot be written does not turn the exit code into 1.
    (tmp_path / "blocker").write_text("")  # a file where the report folder should be
    s3.objects.clear()
    box.shutdown_script = [RuntimeError("TerminateInstances denied")]
    argv = ["--model", GEMMA, "--results-root", str(_root(tmp_path)), "--approved"]
    assert cli.main([*argv, "--report-dir", str(tmp_path / "blocker")]) == 4
    assert "could not be written" in capsys.readouterr().err


def test_an_unverified_serve_is_refused_unless_the_flag_is_given(cli, tmp_path, monkeypatch, capsys) -> None:
    s3 = FakeAws()
    box = CaptureBox(s3)
    seen = _wrap(monkeypatch, cli, "replay_model", ec2=box, s3_client_factory=lambda: s3, poll_s=0, **stubs())
    argv = ["--model", DSV31, "--results-root", str(_root(tmp_path, DSV31)), "--approved"]
    assert cli.main(argv) == 1
    assert "ServeUnverified" in capsys.readouterr().err
    assert box.calls == [] and seen["allow_unverified_serve"] is False
    assert cli.main([*argv, "--allow-unverified-serve"]) == 0
    assert seen["allow_unverified_serve"] is True and box.calls[-1] == "shutdown"


@pytest.fixture
def audit_cli(cli, no_ec2, monkeypatch):
    """The command line with every route to a box or a plan failing the test."""
    for name in ("replay_model", "plan_replay"):
        monkeypatch.setattr(cli.ar, name, raiser(RAN))
    return cli


@pytest.mark.parametrize("extra", [[], ["--approved"]])
def test_audit_only_audits_the_stored_captures_and_never_launches(
        audit_cli, tmp_path, monkeypatch, capsys, extra) -> None:
    root, s3 = _root(tmp_path), FakeAws()
    s3_uri = audit_cli.default_locations(False)[1]
    seen = _wrap(monkeypatch, audit_cli, "audit_existing", s3_client_factory=lambda: s3, **stubs())
    argv = ["--model", GEMMA, "--results-root", str(root), "--audit-only", *extra]
    assert audit_cli.main([*argv, "--report-dir", str(tmp_path / "empty")]) == 0, "nothing captured is no failure"
    assert "3 planned job(s) have no capture" in capsys.readouterr().out and not s3.puts
    assert json.loads(_saved(tmp_path, "audit", "empty")[0].read_text())["not_captured"] == 3

    # Three captures under the default destination with no manifest: the audit never ran.
    jobs = [item.job for item in build_jobs(root, ar.parse_s3_uri(s3_uri)[1])[0]]
    for job in jobs:
        store_capture(s3, job)
    set_meta(s3, jobs[1], 0, n_tokens=999)
    assert audit_cli.main(argv) == 3
    out = capsys.readouterr().out
    assert f"{GEMMA}: 2 verified, 0 failed, 1 failed the audit, 0 already stored, 0 partial, 2 manifests" in out
    assert jobs[1].job_id in out
    # Defaults: every array, 8 workers, every seed, the notebook's destination.
    assert (seen["arrays"], seen["workers"], seen["seeds"], seen["args"]) == ("all", 8, None, (GEMMA, root, s3_uri))
    (path,) = _saved(tmp_path, "audit")
    assert path.name.startswith(f"attention_audit--{GEMMA}--") and not _saved(tmp_path)
    saved = json.loads(path.read_text())
    assert list(saved["audit_failures"]) == [jobs[1].job_id] and saved["instance_type"] is None


def test_audit_only_passes_its_options_through_for_both_studies(audit_cli, tmp_path, monkeypatch, capsys) -> None:
    seen = _record(monkeypatch, audit_cli, "audit_existing")
    root = tmp_path / "results" / "induction"
    options = ["--audit-only", "--audit-arrays", "sample", "--audit-workers", "3"]
    argv = ["--model", GEMMA, "--results-root", str(root), *options, "--smoke", "--seeds", "0"]
    assert audit_cli.main([*argv, "--report-dir", str(tmp_path / "out")]) == 0
    want = {"arrays": "sample", "workers": 3, "job_ids": None, "capture_max_model_len": None,
            "label_added_lines": False, "label_answer_tokens": False}
    assert seen == want | {"args": (GEMMA, root, audit_cli.default_locations(True)[1]), "seeds": [0]}
    assert len(_saved(tmp_path, "audit", "out")) == 1
    seen.clear()
    assert audit_cli.main(_horn_argv(tmp_path, *options, "--arms", "pad", "--seeds", "101", "--reps", "1",
                                     "--job-ids", HORN_IDS[7], "--s3-uri", S3_URI)) == 0
    assert seen == want | {"args": (GEMMA, root, S3_URI), "study": "horn", "arms": ["pad"], "seeds": [101],
                           "reps": [1], "job_ids": [HORN_IDS[7]], "rungs_dir": tmp_path / "rungs",
                           "horn_rows": tmp_path / "results" / "horn" / f"{GEMMA}.jsonl"}
    (path,) = _saved(tmp_path, "audit")
    assert path.name.startswith(f"attention_audit--horn--{GEMMA}--")
    path.unlink()
    monkeypatch.setattr(ar, "audit_existing", raiser(RuntimeError("S3 unreachable")))
    assert audit_cli.main(argv) == 1
    assert "S3 unreachable" in capsys.readouterr().err and not _saved(tmp_path, "audit")


def test_the_horn_plan_takes_every_filter_and_lists_selected_jobs(cli, tmp_path, monkeypatch, capsys):
    seen = _wrap(monkeypatch, cli, "plan_replay", **stubs())
    monkeypatch.setattr(cli.ar, "replay_model", raiser(RAN))
    argv = _horn_argv(tmp_path, torn="{")
    other = tmp_path / "elsewhere.jsonl"
    other.write_text((tmp_path / "results" / "horn" / f"{GEMMA}.jsonl").read_text())
    assert cli.main([*argv, "--arms", "lem", "pad", "--seeds", "100", "--reps", "0", "--rows", str(other),
                     "--mode", "mass"]) == 0
    want = {"study": "horn", "horn_rows": other, "arms": ["lem", "pad"], "seeds": [100], "reps": [0], "mode": "mass"}
    assert {name: seen[name] for name in want} == want
    out = capsys.readouterr().out
    assert "arm lem: 1 jobs" in out and "arm pad: 1 jobs" in out and "capture mode: mass" in out
    assert "class-1 tokens" not in out
    assert cli.main([*argv, "--label-added-lines", "--label-answer-tokens"]) == 0
    assert seen["label_added_lines"] is seen["label_answer_tokens"] is True
    out = capsys.readouterr().out
    assert "label_added_lines: the added lines of every padded arm" in out and "class-1 tokens 0 total" in out
    picked = [HORN_IDS[7], HORN_IDS[0]]
    code = cli.main([*argv, "--job-ids", *picked, "--fill", "--exec-timeout-s", "7200", "--gate-tol", "0.05",
                     "--gpu-memory-utilization", "0.95", "--capture-max-model-len", "5000"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert sorted(seen["job_ids"]) == sorted(picked) and seen["horn_rows"].parent.name == "horn"
    for job_id in HORN_IDS:
        assert (job_id in out) == (job_id in picked), job_id
    assert "selected jobs (2)" in out and "plan only" in out
    assert "  error: " in out and "torn" in out
    settings = out[out.index("serve settings"):]  # what --approved would launch with
    for needle in ("7200", "0.05", "0.95", "5000", "fill"):
        assert needle in settings, needle


def test_an_engine_death_is_printed_and_exits_3(cli, tmp_path, monkeypatch, capsys) -> None:
    report = ar.ReplayReport(
        GEMMA, failed={"a": "engine died during this job: 'HTTP Error 500: Internal Server Error'"},
        not_sent=["b", "c"], engine_died="a: HTTP Error 500: Internal Server Error",
        engine_log=str(tmp_path / "attention_engine_log--x.log"))
    seen = _record(monkeypatch, cli, "replay_model", report)
    assert cli.main(["--model", GEMMA, "--results-root", str(_root(tmp_path)), "--approved",
                     "--label-added-lines", "--label-answer-tokens"]) == 3
    assert seen["label_added_lines"] is True and seen["label_answer_tokens"] is True
    out = capsys.readouterr().out
    assert "2 not sent" in out and "engine died" in out and report.engine_log in out
    (path,) = (tmp_path / "results").glob("attention_report--*.json")
    saved = json.loads(path.read_text())
    assert saved["not_sent"] == ["b", "c"] and saved["engine_died"].startswith("a:")
