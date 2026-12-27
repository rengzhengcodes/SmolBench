"""The replicate results store: local tree, S3 log, resolution, sync_down."""

import dataclasses
import functools
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.results import sync_results
from smolbench.common import study_config
from smolbench.common.paths import parse_s3_uri
from smolbench.experiments import replicates
from smolbench.experiments.run_config import load_run
from smolbench.io import results_store as rs
from smolbench.io.result_files import marks_to_yaml, read_marks, write_marks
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
    _argv,
    attention_replay,
    graded_marks,
    make_quizzes,
    stub_study,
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
BODY, RERUN = (marks_to_yaml(marks).encode() for marks in (RIGHT, WRONG))
#: ``ADDR`` with other fields.
at = functools.partial(dataclasses.replace, ADDR)


def log_key(
    model: str,
    seed: int,
    info: str,
    ts: datetime = TS1,
    experiment: str = "periodic",
) -> str:
    return f"{experiment}/{model}/seed={seed}/{info}--{format_run_ts(ts)}.yaml"


moe_key = functools.partial(log_key, "stub-model", experiment="periodic_moe")


@pytest.fixture(autouse=True)
def _no_ambient_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SMOLBENCH_RESULTS_S3_REGION", "AWS_REGION"):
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
    """Keyed by tag/info/seed only, not model or run_ts; last write wins."""
    store = LocalResultsStore(tmp_path)
    assert not store.exists(ADDR)
    store.dump_marks(RIGHT, ADDR, TS1)
    cell, reference = tmp_path / "decode_intens", tmp_path / "reference.yaml"
    write_marks(RIGHT, reference)
    assert (cell / "rep_1776.yaml").read_bytes() == reference.read_bytes()
    assert store.exists(ADDR) and store.load_marks(ADDR) == RIGHT
    LocalResultsStore(tmp_path, "one_hop_").dump_marks(RIGHT, ADDR, TS1)
    assert (tmp_path / "one_hop_decode_intens" / "rep_1776.yaml").is_file()
    store.dump_marks(WRONG, at(model="model-b"), TS2)
    assert sorted(p.name for p in cell.glob("*")) == ["rep_1776.yaml"]
    assert store.load_marks(ADDR).marks[0].score == 0
    # Only direct replicate seeds are listed.
    (cell / "nested").mkdir()
    for name in ("rep_2", "rep_10", "summary", "rep_abc", "nested/rep_9"):
        (cell / f"{name}.yaml").write_text("x")
    assert store.list_seeds(None, "decode", "intens") == [2, 10, 1776]
    assert store.list_seeds(None, "never_ran", "intens") == []
    assert store.supersede_all(at(seed=999), "gone") == 0  # nothing to retire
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
    """A re-run adds a key of a pinned scheme; readers take the earliest."""
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    with pytest.raises(FileNotFoundError):
        store.load_marks(ADDR)
    moe = at(tag="moe", info="extens", model="gpt-oss-120b")
    store.dump_marks(RIGHT, moe, TS1)
    store.dump_marks(WRONG, moe, TS2)
    assert sorted(fake_s3.objects) == [
        f"periodic_moe/gpt-oss-120b/seed=1776/extens--{STAMP1}.yaml",
        f"periodic_moe/gpt-oss-120b/seed=1776/extens--{STAMP2}.yaml",
    ]
    assert store.load_marks(moe).marks[0].score == 1
    store.dump_marks(RIGHT, ADDR, TS1)
    other = at(seed=1777)
    store.dump_marks(WRONG, other, TS2)  # newer, written first
    store.dump_marks(RIGHT, other, TS1)
    assert store.load_marks(other).marks[0].score == 1
    store.dump_marks(RIGHT, at(seed=1778, info="extens"), TS1)
    assert store.list_seeds("stub-model", "decode", "intens") == [1776, 1777]
    assert store.list_seeds("stub-model", "decode", "extens") == [1778]
    assert store.list_seeds("never-served", "decode", "intens") == []
    based = S3ResultsStore(BUCKET, "team/base", "periodic_moe", "us-west-2")
    based.dump_marks(RIGHT, at(seed=1), TS1)
    assert (
        f"team/base/periodic_moe/stub-model/seed=1/intens--{STAMP1}.yaml"
        in fake_s3.objects
    )
    assert store.exists(ADDR)
    # A probe lists one model only.
    listed = fake_s3.sent("list_objects_v2")[-1]["Prefix"]
    assert listed == "periodic_moe/stub-model/"
    assert {
        (c["service"], c["region"]) for c in fake_s3.sent("fresh_client")
    } == {("s3", "us-west-2")}
    noise = at(info="noise_intens")
    store.dump_marks(RIGHT, noise, TS1)
    assert store.exists(noise)
    # "--" stops a prefix-of-info match.
    assert not store.exists(at(info="int"))


@pytest.mark.parametrize(
    "method, args, message",
    [
        (
            "dump_marks",
            (RIGHT, at(model=None), TS1),
            "dump_marks: .*model=None",
        ),
        ("exists", (at(model=None),), "exists: .*model=None"),
        (
            "list_seeds",
            (None, "decode", "intens"),
            "list_seeds: no model given for decode/intens",
        ),
    ],
)
def test_the_s3_log_refuses_an_address_without_a_model(
    fake_s3: FakeAws, method: str, args: tuple, message: str
) -> None:
    """Such an address is for local storage only, so nothing is sent."""
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    with pytest.raises(ValueError, match=f"S3ResultsStore.{message}"):
        getattr(store, method)(*args)
    assert not fake_s3.calls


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
        # The folder need not exist.
        (URI, "notebooks/brand_new/results", "", "", "brand_new"),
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
    for bad, message in (
        ("bucket", "must start with"),
        ("https://bucket/x", "must start with"),
        ("s3://", "empty bucket name"),
        ("s3://buck//base", "empty prefix segment"),
        (f"{URI}/team//", "empty prefix segment"),
        ("s3://bu ck", "contains whitespace"),
    ):
        with pytest.raises(ValueError, match=message):
            parse_s3_uri(bad)
    # A typo fails loudly even outside the repository.
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://")
    with pytest.raises(ValueError):
        resolve_store(tmp_path / "somewhere-else")


@pytest.mark.usefixtures("s3_env")
def test_sync_down_translates_and_guards(
    monkeypatch: pytest.MonkeyPatch,
    fake_repo: Path,
    fake_s3: FakeAws,
    tmp_path: Path,
) -> None:
    """Earliest run only, to ``{prefix}{tag}_{info}/rep_{seed}.yaml``."""
    results = fake_repo / "notebooks/periodic/results"
    fake_s3.objects[log_key("gpt-oss-120b", 1776, "extens")] = BODY
    fake_s3.objects[log_key("stub-model", 1777, "intens")] = BODY
    fake_s3.objects[log_key("stub-model", 1777, "intens", TS2)] = RERUN
    assert sync_down(results, TAGS) == 2
    assert (results / "moe_extens" / "rep_1776.yaml").read_bytes() == BODY
    assert (results / "decode_intens" / "rep_1777.yaml").read_bytes() == BODY
    divisor = fake_repo / "notebooks/divisor/results"
    for model, info in (("stub-model", "intens"), ("gpt-oss-120b", "extens")):
        key = log_key(model, 1776, info, experiment="divisor/one_hop")
        fake_s3.objects[key] = BODY
    keys = {"results_dir": str(divisor), "tags": TAGS, "prefix": "one_hop_"}
    assert sync_results.main(_argv(tmp_path, **keys)) == 0
    for cell in ("decode_intens", "moe_extens"):
        path = divisor / f"one_hop_{cell}" / "rep_1776.yaml"
        assert path.read_bytes() == BODY
    argv = _argv(tmp_path, **keys | {"tags": ["stub-model"]})
    with pytest.raises(SystemExit, match="runs.one.tags"):
        sync_results.main(argv)
    # Refetch on unverifiable ETags or changed same-length regrades.
    assert len(RERUN) == len(BODY) and RERUN != BODY, "premise"
    for seed, local, suffix, downloads in [
        (1, BODY, "", 0),
        (2, RERUN, "", 1),
        (3, BODY, "-2", 1),
    ]:
        fake_s3.objects.clear()
        key = log_key("stub-model", seed, "intens")
        fake_s3.objects[key] = BODY
        if suffix:
            fake_s3.etags[key] = f'"{hashlib.md5(BODY).hexdigest()}{suffix}"'
        rep = results / "decode_intens" / f"rep_{seed}.yaml"
        rep.write_bytes(local)
        assert sync_down(results, TAGS) == downloads, seed
        assert rep.read_bytes() == BODY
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
        S3ResultsStore(BUCKET, "", "", "us-west-2").list_seeds("m", "", "i")
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")
    with pytest.raises(RuntimeError, match=URI):  # names the URI it needs
        sync_down(results, TAGS)


def test_a_sync_run_without_tags_is_refused(tmp_path: Path) -> None:
    argv = _argv(tmp_path, results_dir="notebooks/periodic/results")
    with pytest.raises(SystemExit, match="runs.one.tags: Field required"):
        sync_results.main(argv)


def test_the_committed_sync_run_names_real_models_and_the_study_folder():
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


@pytest.mark.usefixtures("s3_env")
def test_harness_runs_summarizes_and_syncs_down(
    fake_repo: Path,
    fake_s3: FakeAws,
    evaluated: list,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run logs only to S3, once; sync_down lands it."""
    harness = replicates.ReplicateHarness(
        results_dir=fake_repo / "notebooks/periodic_moe/results",
        seeds=(1, 2),
        **stub_study(),
    )
    assert isinstance(harness.store, S3ResultsStore)
    assert harness.store.experiment == "periodic_moe"
    assert harness.store is harness.store  # cached_property
    monkeypatch.setattr(replicates, "utcnow", lambda: TS1)
    assert harness.has_outstanding("stub-model")
    for info in ("intens", "extens"):
        fake_s3.objects[moe_key(1, info)] = BODY
    harness.run_replicates("stub-model")
    assert evaluated == [(2, 3, {})]  # seed 1 skipped, seed 2 pooled
    assert sorted(fake_s3.objects) == [
        f"periodic_moe/stub-model/seed={seed}/{info}--{STAMP1}.yaml"
        for seed in (1, 2)
        for info in ("extens", "intens")
    ]
    assert not harness.has_outstanding("stub-model")
    assert not harness.results_dir.exists()
    fake_s3.objects[moe_key(1776, "extens")] = BODY
    assert harness.sync_down() == 5
    landed = harness.results_dir / "decode_extens" / "rep_1776.yaml"
    assert landed.read_bytes() == BODY
    fake_s3.objects.clear()
    for seed in (1, 2):
        for ts, body in ((TS1, BODY), (TS2, RERUN)):
            fake_s3.objects[moe_key(seed, "intens", ts)] = body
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
    # One per pooled call: a per-dump utcnow() would exhaust this.
    stamps = iter([TS1, TS2])
    monkeypatch.setattr(replicates, "utcnow", lambda: next(stamps))
    harness.run_replicates("stub-model")
    assert sorted(fake_s3.objects) == [
        moe_key(seed, info, ts)
        for seed, ts in ((1, TS1), (2, TS2))
        for info in ("extens", "intens")
    ]


@pytest.mark.usefixtures("s3_env")
@pytest.mark.parametrize(
    "info, other", [("intens", "intens--v2"), ("intens--v2", "intens")]
)
def test_a_marker_retires_one_run_for_every_reader(
    fake_repo: Path, fake_s3: FakeAws, info: str, other: str
) -> None:
    """The earliest survivor is read; a ``.superseded`` key is never a run.

    Two writes inside one second are two runs. An arm whose name holds the
    separator and its namesake never read each other's runs.
    """
    results = fake_repo / "notebooks/periodic_moe/results"
    store, addr = resolve_store(results), at(info=info)
    lane, why = "periodic_moe/stub-model", "re-collected"
    early, late = (TS1.replace(microsecond=n) for n in (100_000, 900_000))
    assert store.supersede_all(addr, why) == 0  # nothing logged yet
    store.dump_marks(WRONG, addr, late)
    store.dump_marks(RIGHT, addr, early)
    # A wholly retired sibling seed is never listed.
    store.dump_marks(RIGHT, at(info=info, seed=1777), TS1)
    store.supersede(at(info=info, seed=1777), STAMP1, why)
    # A marker without a run retires nothing, so that cell's local file stays.
    fake_s3.objects[f"{lane}/seed=2/{info}--x.superseded"] = b"{}"
    stray, synced = (results / f"decode_{info}/rep_{n}.yaml" for n in (2, 1776))
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"local")
    logged = dict(fake_s3.objects)
    stamps = ["20260810T193000.100000Z", "20260810T193000.900000Z"]
    for left, marks in ((stamps, RIGHT), (stamps[1:], WRONG)):
        assert store.list_runs(addr) == left and store.load_marks(addr) == marks
        assert store.list_seeds("stub-model", "decode", info) == [1776]
        assert store.list_seeds("stub-model", "decode", other) == []
        with pytest.raises(FileNotFoundError, match="no logged run"):
            store.load_marks(at(info=other))
        assert sync_down(results, TAGS) == 1 and read_marks(synced) == marks
        marker = f"{lane}/seed=1776/{info}--{left[0]}.superseded"
        assert store.supersede(addr, left[0], why) == marker
        body = json.loads(fake_s3.objects[marker])
        when = datetime.fromisoformat(body.pop("superseded_at"))
        assert when.tzinfo is not None and body == {"reason": why}
        logged[marker] = fake_s3.objects[marker]
    assert store.list_runs(addr) == [] and store.supersede_all(addr, why) == 0
    assert fake_s3.objects == logged  # no run is mutated, no marker rewritten
    assert store.list_seeds("stub-model", "decode", info) == []
    for arm, reason in ((info, "superseded"), (other, "no logged run")):
        with pytest.raises(FileNotFoundError, match=reason) as exc:
            store.load_marks(at(info=arm))
        assert f"{lane}/seed=1776/{arm}--" in str(exc.value)
    # Once every run of a cell is retired, its local copy goes.
    assert sync_down(results, TAGS) == 0 and not synced.exists()
    assert stray.read_bytes() == b"local"
    # Presence probes stay marker-blind for resume skipping.
    assert store.exists(addr)
    assert store.exists(at(info=info, seed=2))
    # Replacement runs restore the seed until they are retired together.
    for ts in (TS2, TS2 + timedelta(days=1)):
        store.dump_marks(RIGHT, addr, ts)
        key = f"{lane}/seed=1776/{info}--{format_run_ts(ts)}"
        logged |= dict.fromkeys((f"{key}.yaml", f"{key}.superseded"))
    assert store.list_seeds("stub-model", "decode", info) == [1776]
    assert store.supersede_all(addr, why) == 2 and store.list_runs(addr) == []
    assert sorted(fake_s3.objects) == sorted(logged)
    before = dict(fake_s3.objects)
    assert store.supersede_all(addr, why) == 0 and fake_s3.objects == before


@pytest.mark.usefixtures("s3_env")
def test_all_four_readers_resolve_one_tree_alike(
    fake_repo: Path,
    fake_s3: FakeAws,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Store, ``exists``, ``repro.select_runs`` and ``find_runs`` agree."""
    arms = ("intens", "intens--v2", "extens")
    expected = {
        # And no "intens" run at seed 1.
        (1, "intens--v2"): f"seed=1/intens--v2--{STAMP1}.yaml",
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
        # The body names its file.
        body = marks_to_yaml(dataclasses.replace(RIGHT, model=name)).encode()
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
    """It cannot stop a lane, though the local readers refuse such a folder."""
    store = S3ResultsStore(BUCKET, "", "periodic_moe", "us-west-2")
    store.dump_marks(RIGHT, ADDR, TS1)
    for folder in ("seed=x", "seed=", "1776", "seed=1776/nested"):
        key = f"periodic_moe/stub-model/{folder}/intens--0.yaml"
        fake_s3.objects[key] = b"x"
    assert store.list_seeds("stub-model", "decode", "intens") == [1776]
    assert store.list_seeds("stub-model", "decode", "nested/intens") == []
    assert store.exists(ADDR) and store.load_marks(ADDR) == RIGHT
