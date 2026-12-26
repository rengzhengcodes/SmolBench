"""Replicate results store.

Local tree, S3 append-only log, env resolution, sync_down.
"""

import dataclasses
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts.results import sync_results
from smolbench.common import Marks, study_config
from smolbench.common.paths import parse_s3_uri
from smolbench.experiments import replicates
from smolbench.experiments.run_config import load_run
from smolbench.serving import provider
from smolbench.io import results_store as rs
from smolbench.io.result_files import (
    marks_to_yaml,
    read_marks,
    write_marks,
    yaml_dumps,
)
from smolbench.io.results_store import (
    LocalResultsStore,
    ReplicateAddress,
    S3ResultsStore,
    experiment_name,
    format_run_ts,
    resolve_store,
    sync_down,
)
from smolbench.induction import repro
from tests._paths import REPO_ROOT, SCRIPTS
from tests.fakes import (
    GEMMA,
    FakeAws,
    attention_replay,
    graded_marks,
    make_quizzes,
)

BUCKET = "smolbench-results-414266451290"
URI = f"s3://{BUCKET}"
TS1 = datetime(2026, 8, 10, 19, 30, 0, tzinfo=timezone.utc)
TS2 = datetime(2026, 8, 11, 4, 5, 6, tzinfo=timezone.utc)
STAMP1, STAMP2 = "20260810T193000.000000Z", "20260811T040506.000000Z"
TAGS = {"gpt-oss-120b": "moe", "stub-model": "decode"}
ADDR = ReplicateAddress(
    tag="decode", info="intens", seed=1776, model="stub-model"
)
QUIZ = make_quizzes(1776, "stub-model")["intens"]
# A pinned date keeps equality and dumped bytes exact.
RIGHT, WRONG = (
    dataclasses.replace(graded_marks(QUIZ, "stub-model", right=r), date=TS1)
    for r in (True, False)
)


def log_key(
    model: str,
    seed: int,
    info: str,
    ts: datetime = TS1,
    experiment: str = "periodic",
) -> str:
    return f"{experiment}/{model}/seed={seed}/{info}--{format_run_ts(ts)}.yaml"


@pytest.fixture(autouse=True)
def _no_ambient_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "SMOLBENCH_RESULTS_S3",
        "SMOLBENCH_RESULTS_S3_REGION",
        "AWS_REGION",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(name="s3_env")
def fixture_s3_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", URI)
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3_REGION", "us-west-2")


@pytest.fixture(name="fake_repo")
def fixture_fake_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A temporary repository root, so nothing is written to the checkout."""
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(rs, "repo_root", lambda: root)
    return root


def test_local_layout_is_the_unchanged_analysis_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyed by tag/info/seed only; last write wins.

    model and run_ts do not appear.
    """
    store = LocalResultsStore(tmp_path)
    assert not store.exists(ADDR)
    store.dump_marks(RIGHT, ADDR, TS1)
    cell = tmp_path / "decode_intens"
    write_marks(RIGHT, tmp_path / "reference.yaml")
    assert (cell / "rep_1776.yaml").read_bytes() == (
        tmp_path / "reference.yaml"
    ).read_bytes()
    assert store.exists(ADDR) and store.load_marks(ADDR) == RIGHT
    LocalResultsStore(tmp_path, "one_hop_").dump_marks(RIGHT, ADDR, TS1)
    assert (tmp_path / "one_hop_decode_intens" / "rep_1776.yaml").is_file()
    store.dump_marks(WRONG, dataclasses.replace(ADDR, model="model-b"), TS2)
    assert sorted(p.name for p in cell.glob("*")) == ["rep_1776.yaml"]
    assert store.load_marks(ADDR).marks[0].score == 0
    # Only direct replicate seeds are listed.
    (cell / "nested").mkdir()
    for name in (
        "rep_2.yaml",
        "rep_10.yaml",
        "summary.yaml",
        "rep_abc.yaml",
        "nested/rep_9.yaml",
    ):
        (cell / name).write_text("x")
    assert store.list_seeds(None, "decode", "intens") == [2, 10, 1776]
    assert store.list_seeds(None, "never_ran", "intens") == []
    assert (
        store.supersede_all(dataclasses.replace(ADDR, seed=999), "gone") == 0
    )  # nothing to retire
    # Retiring renames the file and keeps its bytes.
    monkeypatch.setattr(rs, "utcnow", lambda: TS1)
    live = (cell / "rep_1776.yaml").read_bytes()
    assert store.supersede_all(ADDR, "regraded") == 1 and not store.exists(ADDR)
    assert {p.name: p.read_bytes() for p in cell.glob("rep_1776*")} == {
        f"rep_1776.SUPERSEDED-{STAMP1}.yaml": live
    }
    assert store.supersede_all(ADDR, "regraded") == 0
    with pytest.raises(FileNotFoundError):
        store.load_marks(ADDR)
    assert store.list_seeds(None, "decode", "intens") == [2, 10]


def test_s3_log_is_append_only_and_earliest_wins(fake_s3: FakeAws) -> None:
    """A re-run adds a key; reads and list_seeds take the earliest.

    Pinned key scheme.
    """
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    with pytest.raises(FileNotFoundError):
        store.load_marks(ADDR)
    moe = ReplicateAddress(
        tag="moe", info="extens", seed=1776, model="gpt-oss-120b"
    )
    store.dump_marks(RIGHT, moe, TS1)
    store.dump_marks(WRONG, moe, TS2)
    assert sorted(fake_s3.objects) == [
        f"periodic_moe/gpt-oss-120b/seed=1776/extens--{STAMP1}.yaml",
        f"periodic_moe/gpt-oss-120b/seed=1776/extens--{STAMP2}.yaml",
    ]
    assert store.load_marks(moe).marks[0].score == 1
    store.dump_marks(RIGHT, ADDR, TS1)
    other = dataclasses.replace(ADDR, seed=1777)
    store.dump_marks(WRONG, other, TS2)  # newer, written first
    store.dump_marks(RIGHT, other, TS1)
    assert store.load_marks(other).marks[0].score == 1
    store.dump_marks(
        RIGHT, dataclasses.replace(ADDR, seed=1778, info="extens"), TS1
    )
    assert store.list_seeds("stub-model", "decode", "intens") == [1776, 1777]
    assert store.list_seeds("stub-model", "decode", "extens") == [1778]
    assert store.list_seeds("never-served", "decode", "intens") == []
    based = S3ResultsStore(BUCKET, "team/base", "periodic_moe", "us-west-2")
    based.dump_marks(RIGHT, dataclasses.replace(ADDR, seed=1), TS1)
    assert (
        f"team/base/periodic_moe/stub-model/seed=1/intens--{STAMP1}.yaml"
        in fake_s3.objects
    )
    assert store.exists(ADDR)
    assert (
        fake_s3.sent("list_objects_v2")[-1]["Prefix"]
        == "periodic_moe/stub-model/"
    )  # one model only
    assert {
        (c["service"], c["region"]) for c in fake_s3.sent("fresh_client")
    } == {("s3", "us-west-2")}
    noise = dataclasses.replace(ADDR, info="noise_intens")
    store.dump_marks(RIGHT, noise, TS1)
    assert store.exists(noise)
    assert not store.exists(
        dataclasses.replace(ADDR, info="int")
    )  # "--" stops a prefix-of-info match
    # A model-less address is for local storage only.
    logged = len(fake_s3.objects)
    with pytest.raises(ValueError):
        store.dump_marks(RIGHT, dataclasses.replace(ADDR, model=None), TS1)
    assert (
        len(fake_s3.objects) == logged
    ), "a refused write must leave no object behind"
    with pytest.raises(ValueError, match="S3ResultsStore.exists: .*model=None"):
        store.exists(dataclasses.replace(ADDR, model=None))


def test_a_seed_listing_without_a_model_is_refused(fake_s3: FakeAws) -> None:
    with pytest.raises(
        ValueError, match="list_seeds: no model given for decode/intens"
    ):
        S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2").list_seeds(
            None, "decode", "intens"
        )
    assert fake_s3.calls == []


def test_resolve_store(
    monkeypatch: pytest.MonkeyPatch, fake_repo: Path, tmp_path: Path
) -> None:
    """Unset env is local; a non-repo dir is refused with the S3 env set."""
    assert (format_run_ts(TS1), format_run_ts(TS2)) == (STAMP1, STAMP2)
    now = rs.utcnow()
    assert now.tzinfo is not None and now.utcoffset().total_seconds() == 0
    assert experiment_name(fake_repo / "somewhere/else") == "somewhere/else"
    local = resolve_store(tmp_path)
    assert isinstance(local, LocalResultsStore) and local.root == tmp_path
    assert resolve_store(tmp_path, "one_hop_").prefix == "one_hop_"
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", URI)
    with pytest.raises(ValueError, match=f"{tmp_path}/results.*{fake_repo}"):
        resolve_store(tmp_path / "results")
    for uri, rel, prefix, base, experiment in [
        (URI, "notebooks/periodic_moe/results", "", "", "periodic_moe"),
        (URI, "notebooks/divisor/results", "one_hop_", "", "divisor/one_hop"),
        (
            URI,
            "notebooks/brand_new/results",
            "",
            "",
            "brand_new",
        ),  # need not exist
        (
            f"{URI}/team/base",
            "notebooks/periodic/results",
            "",
            "team/base",
            "periodic",
        ),
    ]:
        monkeypatch.setenv("SMOLBENCH_RESULTS_S3", uri)
        store = resolve_store(fake_repo / rel, prefix)
        assert (store.bucket, store.base_prefix, store.experiment) == (
            BUCKET,
            base,
            experiment,
        )
        assert store.describe() == f"s3://{BUCKET}/" + "/".join(
            p for p in (base, experiment) if p
        )
    results = fake_repo / "notebooks/periodic/results"
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", URI)
    # Only the project bucket uses the configured region fallback.
    assert (
        resolve_store(results).region
        == study_config.load_study_config().results.region
    )
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://a-different-bucket")
    assert resolve_store(results).region is None
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", URI)
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    assert resolve_store(results).region == "eu-central-1"
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3_REGION", "us-west-2")
    assert resolve_store(results).region == "us-west-2"
    assert parse_s3_uri(f"s3://{BUCKET}/") == (BUCKET, "")
    assert parse_s3_uri(f"s3://{BUCKET}/team/base/") == (BUCKET, "team/base")
    for bad in (
        "bucket",
        "https://bucket/x",
        "s3://",
        "s3://buck//base",
        "s3://bu ck",
    ):
        with pytest.raises(ValueError):
            parse_s3_uri(bad)
    # A typo fails loudly even outside the repository.
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://")
    with pytest.raises(ValueError):
        resolve_store(tmp_path / "somewhere-else")


def test_a_uri_with_two_trailing_slashes_is_malformed() -> None:
    with pytest.raises(ValueError, match="empty prefix segment"):
        parse_s3_uri(f"s3://{BUCKET}/team//")


def test_sync_down_translates_and_guards(
    monkeypatch: pytest.MonkeyPatch,
    s3_env: None,
    fake_repo: Path,
    fake_s3: FakeAws,
    tmp_path: Path,
) -> None:
    """model -> tag, earliest run only.

    The run goes into ``{prefix}{tag}_{info}/rep_{seed}.yaml``.
    """
    del s3_env  # Unused: the fixture points the results store at S3.
    results = fake_repo / "notebooks/periodic/results"
    body, rerun = marks_to_yaml(RIGHT).encode(), marks_to_yaml(WRONG).encode()
    fake_s3.objects[log_key("gpt-oss-120b", 1776, "extens")] = body
    fake_s3.objects[log_key("stub-model", 1777, "intens")] = body
    fake_s3.objects[log_key("stub-model", 1777, "intens", TS2)] = rerun
    assert sync_down(results, TAGS) == 2
    assert (results / "moe_extens" / "rep_1776.yaml").read_bytes() == body
    assert (results / "decode_intens" / "rep_1777.yaml").read_bytes() == body
    divisor = fake_repo / "notebooks/divisor/results"
    for model, info in (("stub-model", "intens"), ("gpt-oss-120b", "extens")):
        fake_s3.objects[
            log_key(model, 1776, info, experiment="divisor/one_hop")
        ] = body
    config = tmp_path / "config.yaml"
    keys = {"results_dir": str(divisor), "tags": TAGS, "prefix": "one_hop_"}
    config.write_text(yaml_dumps({"runs": {"one": keys}}))
    assert sync_results.main([str(config), "one"]) == 0
    assert (
        divisor / "one_hop_decode_intens" / "rep_1776.yaml"
    ).read_bytes() == body
    assert (
        divisor / "one_hop_moe_extens" / "rep_1776.yaml"
    ).read_bytes() == body
    config.write_text(
        yaml_dumps({"runs": {"one": keys | {"tags": ["stub-model"]}}})
    )
    with pytest.raises(SystemExit, match="runs.one.tags"):
        sync_results.main([str(config), "one"])
    # Refetch on unverifiable ETags or changed same-length regrades.
    assert len(rerun) == len(body) and rerun != body, "premise"
    for seed, local, suffix, downloads in [
        (1, body, "", 0),
        (2, rerun, "", 1),
        (3, body, "-2", 1),
    ]:
        fake_s3.objects.clear()
        key = log_key("stub-model", seed, "intens")
        fake_s3.objects[key] = body
        if suffix:
            fake_s3.etags[key] = f'"{hashlib.md5(body).hexdigest()}{suffix}"'
        rep = results / "decode_intens" / f"rep_{seed}.yaml"
        rep.write_bytes(local)
        assert sync_down(results, TAGS) == downloads, seed
        assert rep.read_bytes() == body
    fake_s3.objects.clear()
    # Path traversal, folders outside the repository and empty log prefixes are
    # refused.
    fake_s3.objects[log_key("evil-model", 1776, "intens")] = b"pwned"
    with pytest.raises(ValueError):
        sync_down(results, {"evil-model": "../../ESCAPED"})
    assert not (fake_repo / "ESCAPED_intens").exists()
    with pytest.raises(ValueError, match="elsewhere"):
        sync_down(tmp_path / "elsewhere", TAGS)
    with pytest.raises(ValueError):
        sync_down(fake_repo, TAGS)
    with pytest.raises(ValueError):
        S3ResultsStore(BUCKET, "", "", "us-west-2")
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")
    with pytest.raises(RuntimeError, match=URI):  # names the URI it needs
        sync_down(results, TAGS)


def test_a_sync_run_without_tags_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("runs: {one: {results_dir: notebooks/periodic/results}}")
    with pytest.raises(SystemExit, match="runs.one.tags: Field required"):
        sync_results.main([str(config), "one"])


def test_the_committed_sync_run_names_real_models_and_the_study_folder() -> (
    None
):
    run = load_run(
        SCRIPTS / "results" / "configs" / "sync_results.yaml",
        "induction",
        sync_results.SyncRun,
    )
    assert set(run.model_fields_set) == set(sync_results.SyncRun.model_fields)
    assert run.tags == {key: study_config.tag_for(key) for key in run.tags}
    assert (
        experiment_name(REPO_ROOT / run.results_dir, run.prefix) == "induction"
    )


def test_harness_runs_summarizes_and_syncs_down(
    s3_env: None,
    fake_repo: Path,
    fake_s3: FakeAws,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The store is the cached log store; a run logs only to S3.

    sync_down lands it.
    """
    del s3_env  # Unused: the fixture points the results store at S3.
    evaluated: list[tuple[int, int]] = []

    def evaluate(quiz: Any, model: str, seed: int, **_kwargs: Any) -> Marks:
        evaluated.append((seed, len(quiz)))
        return graded_marks(quiz, model)

    monkeypatch.setattr(provider, "evaluate", evaluate)
    harness = replicates.ReplicateHarness(
        results_dir=fake_repo / "notebooks/periodic_moe/results",
        seeds=(1, 2),
        archetype_tags={"stub-model": "decode"},
        info_types=("intens", "extens"),
        make_quizzes=make_quizzes,
    )
    assert isinstance(harness.store, S3ResultsStore)
    assert harness.store.experiment == "periodic_moe"
    assert harness.store is harness.store  # cached_property
    monkeypatch.setattr(replicates, "utcnow", lambda: TS1)
    assert harness.has_outstanding("stub-model")
    body = marks_to_yaml(RIGHT).encode()
    for info in ("intens", "extens"):
        fake_s3.objects[
            log_key("stub-model", 1, info, experiment="periodic_moe")
        ] = body
    harness.run_replicates("stub-model")
    assert evaluated == [(2, 3)]  # seed 1 skipped, seed 2 pooled
    assert sorted(fake_s3.objects) == [
        f"periodic_moe/stub-model/seed={seed}/{info}--{STAMP1}.yaml"
        for seed in (1, 2)
        for info in ("extens", "intens")
    ]
    assert not harness.has_outstanding("stub-model")
    assert not harness.results_dir.exists()
    fake_s3.objects[
        log_key("stub-model", 1776, "extens", experiment="periodic_moe")
    ] = body
    assert harness.sync_down() == 5
    assert (
        harness.results_dir / "decode_extens" / "rep_1776.yaml"
    ).read_bytes() == body
    fake_s3.objects.clear()
    for seed in (1, 2):
        for ts, marks in ((TS1, RIGHT), (TS2, WRONG)):
            key = log_key("stub-model", seed, "intens", ts, "periodic_moe")
            fake_s3.objects[key] = marks_to_yaml(marks).encode()
    harness.summarize("stub-model")
    out = capsys.readouterr().out
    assert (
        "decode/intens: 2/2 replicates -- "
        "correct=4 incorrect=0 invalid=0 acc=1.000" in out
    )
    assert (
        "decode/extens: 0/2 replicates -- "
        "correct=0 incorrect=0 invalid=0 acc=n/a" in out
    )
    fake_s3.objects.clear()
    stamps = iter(
        [TS1, TS2]
    )  # one per pooled call: a per-dump utcnow() would exhaust this
    monkeypatch.setattr(replicates, "utcnow", lambda: next(stamps))
    harness.run_replicates("stub-model")
    keys = {
        seed: [k for k in fake_s3.objects if f"seed={seed}/" in k]
        for seed in (1, 2)
    }
    assert [len(v) for v in keys.values()] == [
        2,
        2,
    ]  # both infos logged, per seed
    stamps_of = {
        seed: {k.rsplit("--", 1)[1] for k in v} for seed, v in keys.items()
    }
    assert (
        len(stamps_of[1]) == len(stamps_of[2]) == 1
        and stamps_of[1] != stamps_of[2]
    )


def test_superseded_runs_are_retired_and_markers_are_not_runs(
    fake_s3: FakeAws,
) -> None:
    """A ``.superseded`` key is never listed, loaded or counted as a run."""
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    reason = "re-collected past the resume-skip"
    assert store.supersede_all(ADDR, reason) == 0  # nothing logged yet
    store.dump_marks(RIGHT, ADDR, TS1)
    store.dump_marks(RIGHT, ADDR, TS2)
    assert store.supersede_all(ADDR, reason) == 2
    assert store.list_runs(ADDR) == []
    assert sorted(fake_s3.objects) == [
        f"periodic_moe/stub-model/seed=1776/intens--{stamp}{suffix}"
        for stamp in (STAMP1, STAMP2)
        for suffix in (".superseded", ".yaml")
    ]
    before = dict(fake_s3.objects)
    assert store.supersede_all(ADDR, reason) == 0
    assert fake_s3.objects == before
    assert store.exists(
        ADDR
    )  # presence probes stay marker-blind for resume skipping
    assert store.list_seeds("stub-model", "decode", "intens") == []
    with pytest.raises(FileNotFoundError) as exc:
        store.load_marks(ADDR)
    assert "periodic_moe/stub-model/seed=1776/intens--" in str(exc.value)
    assert "superseded" in str(exc.value)
    # A replacement run restores the seed; a wholly-retired sibling stays out.
    store.dump_marks(RIGHT, ADDR, TS2 + timedelta(days=1))
    sibling = dataclasses.replace(ADDR, seed=1777)
    store.dump_marks(RIGHT, sibling, TS1)
    store.supersede(sibling, STAMP1, reason)
    assert store.list_seeds("stub-model", "decode", "intens") == [1776]


def test_the_earliest_survivor_is_read_and_the_marker_names_one_run(
    fake_s3: FakeAws,
) -> None:
    """Two writes inside one second are two runs.

    A marker retires exactly one of them.
    """
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    early, late = TS1.replace(microsecond=100_000), TS1.replace(
        microsecond=900_000
    )
    store.dump_marks(WRONG, ADDR, late)
    store.dump_marks(RIGHT, ADDR, early)
    assert store.list_runs(ADDR) == [
        "20260810T193000.100000Z",
        "20260810T193000.900000Z",
    ]
    assert store.load_marks(ADDR) == RIGHT
    runs = dict(fake_s3.objects)
    marker = (
        "periodic_moe/stub-model/seed=1776/"
        "intens--20260810T193000.100000Z.superseded"
    )
    assert store.supersede(ADDR, format_run_ts(early), "re-collected") == marker
    body = json.loads(fake_s3.objects[marker])
    assert (
        set(body) == {"superseded_at", "reason"}
        and body["reason"] == "re-collected"
    )
    assert datetime.fromisoformat(body["superseded_at"]).tzinfo is not None
    assert {
        k: v for k, v in fake_s3.objects.items() if k != marker
    } == runs  # never mutated
    assert store.list_runs(ADDR) == ["20260810T193000.900000Z"]
    assert store.load_marks(ADDR) == WRONG
    assert store.list_seeds("stub-model", "decode", "intens") == [1776]


def test_an_info_name_may_hold_the_separator(
    s3_env: None, fake_repo: Path, fake_s3: FakeAws
) -> None:
    """Every reader resolves an info name to its own earliest survivor.

    ``intens--v2`` resolves to its own, and ``intens`` to its own.
    """
    del s3_env  # Unused: the fixture points the results store at S3.
    del fake_s3  # Unused: the fixture replaces the S3 client with a fake.
    results = fake_repo / "notebooks/periodic_moe/results"
    store = resolve_store(results)
    arm = dataclasses.replace(ADDR, info="intens--v2")
    store.dump_marks(WRONG, arm, TS2)
    store.dump_marks(RIGHT, arm, TS1)
    with pytest.raises(FileNotFoundError):  # never another arm's run
        store.load_marks(ADDR)
    assert store.list_seeds("stub-model", "decode", "intens") == []
    assert store.list_seeds("stub-model", "decode", arm.info) == [1776]
    synced = results / "decode_intens--v2" / "rep_1776.yaml"
    for runs, expected in (([STAMP1, STAMP2], RIGHT), ([STAMP2], WRONG)):
        assert store.list_runs(arm) == runs
        assert store.load_marks(arm) == expected
        assert sync_down(results, TAGS) == 1
        assert read_marks(synced) == expected
        store.supersede(arm, runs[0], "re-collected")
    assert (
        store.list_runs(arm) == []
        and store.list_seeds("stub-model", "decode", arm.info) == []
    )
    assert sync_down(results, TAGS) == 0 and not synced.exists()


def test_all_four_readers_resolve_one_tree_alike(
    s3_env: None,
    fake_repo: Path,
    fake_s3: FakeAws,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The S3 store, ``select_runs`` and ``find_runs`` share one naming rule.

    The store's ``exists`` shares it too; ``select_runs`` is
    ``repro.select_runs``.
    """
    del s3_env  # Unused: the fixture points the results store at S3.
    arms = ("intens", "intens--v2", "extens")
    expected = {
        (
            1,
            "intens--v2",
        ): f"seed=1/intens--v2--{STAMP1}.yaml",  # and no "intens" run at seed 1
        (3, "intens"): f"seed=3/intens--{STAMP2}.yaml",
        (7, "intens"): f"seed=07/intens--{STAMP1}.yaml",
        (7, "extens"): f"seed=07/extens--{STAMP2}.yaml",
    }
    names = [
        *expected.values(),
        f"seed=1/intens--v2--{STAMP2}.yaml",  # a later stamp of the same arm
        "seed=2/intens--.yaml",
        "seed=3/intens--.yaml",  # an empty stamp is no run
        f"seed=3/--{STAMP1}.yaml",
        "seed=3/notes.txt",
        "README.txt",
        "seed=4",  # a file, not a folder
        f"seed=5/extens--{STAMP1}.yaml",
        f"seed=5/extens--{STAMP1}.superseded",  # all retired
        f"seed=7/intens--{STAMP2}.yaml",  # the same seed as seed=07
        f"seed=07/extens--{STAMP1}.yaml",
        f"seed=7/extens--{STAMP1}.superseded",
    ]
    model_dir = tmp_path / "induction" / GEMMA
    for name in names:
        body = marks_to_yaml(
            dataclasses.replace(RIGHT, model=name)
        ).encode()  # the body names its file
        fake_s3.objects[f"induction/{GEMMA}/{name}"] = body
        (model_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (model_dir / name).write_bytes(body)

    selected = repro.select_runs(tmp_path, arms)
    assert {
        key[1:]: str(path.relative_to(model_dir))
        for key, path in selected.items()
    } == expected
    replay = attention_replay()
    monkeypatch.setattr(replay, "ARMS", arms)
    found = replay.find_runs(tmp_path, GEMMA)
    assert {
        (run.seed, run.arm): str(run.path.relative_to(model_dir))
        for run in found
    } == expected
    assert len(found) == len(expected)
    assert all(run.path.name == f"{run.arm}--{run.stamp}.yaml" for run in found)

    store = S3ResultsStore(BUCKET, "", "induction", "us-west-2")
    for arm in arms:
        assert store.list_seeds(GEMMA, "g", arm) == sorted(
            s for s, a in expected if a == arm
        )
        for seed in range(9):
            addr = ReplicateAddress(tag="g", info=arm, seed=seed, model=GEMMA)
            # Only ``exists`` counts a retired run, so that resume does not pay
            # for it again.
            assert store.exists(addr) == (
                (seed, arm) in expected or (seed, arm) == (5, "extens")
            ), addr
            if (seed, arm) in expected:
                assert store.load_marks(addr).model == expected[seed, arm]
            else:
                with pytest.raises(FileNotFoundError):
                    store.load_marks(addr)
    results = fake_repo / "induction"
    assert sync_down(results, {GEMMA: "g"}) == len(expected)
    assert {
        str(p.relative_to(results)): read_marks(p).model
        for p in results.rglob("*.yaml")
    } == {
        f"g_{arm}/rep_{seed}.yaml": name
        for (seed, arm), name in expected.items()
    }


def test_a_malformed_seed_key_in_the_log_is_skipped(fake_s3: FakeAws) -> None:
    """A stray object cannot stop a lane.

    The local readers refuse such a folder.
    """
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    store.dump_marks(RIGHT, ADDR, TS1)
    for folder in ("seed=x", "seed=", "1776", "seed=1776/nested"):
        fake_s3.objects[f"periodic_moe/stub-model/{folder}/intens--0.yaml"] = (
            b"x"
        )
    assert store.list_seeds("stub-model", "decode", "intens") == [1776]
    assert store.list_seeds("stub-model", "decode", "nested/intens") == []
    assert store.exists(ADDR) and store.load_marks(ADDR) == RIGHT


def test_sync_down_skips_superseded_runs(
    fake_repo: Path, s3_env: None, fake_s3: FakeAws
) -> None:
    del s3_env  # Unused: the fixture points the results store at S3.
    results = fake_repo / "notebooks/periodic_moe/results"
    for ts, marks in ((TS1, RIGHT), (TS2, WRONG)):
        fake_s3.objects[
            log_key("stub-model", 1, "intens", ts, "periodic_moe")
        ] = marks_to_yaml(marks).encode()
    store = resolve_store(results)
    address = dataclasses.replace(ADDR, seed=1)
    store.supersede(address, STAMP1, "re-collected")
    # A marker without a run retires nothing, so the local file of that cell
    # stays.
    fake_s3.objects["periodic_moe/stub-model/seed=2/intens--x.superseded"] = (
        b"{}"
    )
    assert store.exists(dataclasses.replace(ADDR, seed=2))
    stray = results / "decode_intens" / "rep_2.yaml"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"local")
    assert sync_down(results, {"stub-model": "decode"}) == 1
    landed = read_marks(results / "decode_intens" / "rep_1.yaml")
    assert landed.marks[0].score == 0
    assert landed == store.load_marks(address)
    assert stray.read_bytes() == b"local"
    # Once every run of a cell is retired, its local copy goes.
    store.supersede(address, STAMP2, "re-collected")
    assert sync_down(results, {"stub-model": "decode"}) == 0
    assert (
        not (results / "decode_intens" / "rep_1.yaml").exists()
        and stray.exists()
    )
