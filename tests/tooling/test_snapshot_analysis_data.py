"""Offline contracts for ``snapshot_analysis_data.py``."""

import json

import pytest

from scripts.results import snapshot_analysis_data as snap
from tests._paths import NOTEBOOKS
from tests.fakes import FakeAws, client_error, raiser


@pytest.fixture(name="argv")
def fixture_argv(tmp_path):
    (tmp_path / "c.yaml").write_text("runs: {t: {dest: analysis/t}}")
    return [str(tmp_path / "c.yaml"), "t"]


def run_snapshot(monkeypatch, argv, fake=None):
    fake = fake or FakeAws(
        {"induction/glm-4.7/seed=0/intens--x.yaml": b"x" * 10}
    )
    monkeypatch.setattr(snap, "_s3", lambda: fake)
    assert snap.main(argv) == 0
    (key,) = [k for k in fake.objects if k.endswith("MANIFEST.json")]
    return fake, json.loads(fake.objects[key])


def test_manifest_and_provenance(monkeypatch, argv):
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3", raising=False)
    fake, manifest = run_snapshot(monkeypatch, argv)
    expected = {
        "snapshot_prefix": "analysis/t",
        "source_bucket": "smolbench-results-414266451290",
        "total_objects": 1,
        "total_bytes": 10,
        "copied": 1,
        "skipped_already_present": 0,
        "provenance_docs": 1,
        "per_model": {"induction/glm-4.7": {"objects": 1, "bytes": 10}},
        "provenance_keys": ["analysis/t/provenance/README.md"],
    }
    assert list(manifest.items()) == list(expected.items())
    assert fake.puts == [
        "analysis/t/provenance/README.md",
        "analysis/t/MANIFEST.json",
    ]
    assert (
        fake.objects["analysis/t/provenance/README.md"]
        == (NOTEBOOKS / "README.md").read_bytes()
    )
    assert (
        fake.objects["analysis/t/induction/glm-4.7/seed=0/intens--x.yaml"]
        == b"x" * 10
    )
    # a rerun copies nothing; a missing document ends the run before the
    # manifest
    assert run_snapshot(monkeypatch, argv, fake)[1] == expected | {
        "copied": 0,
        "skipped_already_present": 1,
    }
    monkeypatch.setattr(snap, "PROVENANCE_DOCS", ("notebooks/no-such-file.md",))
    puts = list(fake.puts)
    with pytest.raises(FileNotFoundError, match="no-such-file.md"):
        snap.main(argv)
    assert fake.puts == puts


def test_a_failed_look_at_the_destination_is_not_read_as_absent(monkeypatch):
    fake = FakeAws({"induction/m/a.yaml": b"x"})
    denied = client_error("403", "HeadObject", 403)
    monkeypatch.setattr(fake, "head_object", raiser(denied))
    with pytest.raises(type(denied), match="403"):
        snap.copy_one(fake, "b", "induction/m/a.yaml", "t/a.yaml", 1)
    assert not fake.sent("copy_object")


def test_the_bucket_follows_smolbench_results_s3(monkeypatch, argv):
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://redirected-bucket/base")
    fake, manifest = run_snapshot(monkeypatch, argv)
    assert manifest["source_bucket"] == "redirected-bucket"
    for operation in ("list_objects_v2", "put_object", "copy_object"):
        assert {c["Bucket"] for c in fake.sent(operation)} == {
            "redirected-bucket"
        }
    assert {c["CopySource"]["Bucket"] for c in fake.sent("copy_object")} == {
        "redirected-bucket"
    }
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")  # the documented fallback
    assert (
        run_snapshot(monkeypatch, argv)[1]["source_bucket"]
        == "smolbench-results-414266451290"
    )


def test_a_dry_run_writes_nothing(monkeypatch, argv):
    fake = FakeAws({"induction/glm-4.7/seed=0/intens--x.yaml": b"x" * 10})
    monkeypatch.setattr(snap, "_s3", lambda: fake)
    assert snap.main([*argv, "--dry-run"]) == 0
    assert (
        fake.sent("list_objects_v2")
        and not fake.puts
        and not fake.sent("copy_object")
    )


def test_the_client_comes_from_the_shared_factory(fake_s3, argv):
    fake_s3.objects["induction/glm-4.7/seed=0/intens--x.yaml"] = b"x" * 10
    assert snap.main([*argv, "--dry-run"]) == 0
    assert fake_s3.sent("fresh_client") == [{"service": "s3", "region": None}]
