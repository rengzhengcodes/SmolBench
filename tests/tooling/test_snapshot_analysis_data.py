import json
import sys

from scripts.results import snapshot_analysis_data as snap
from tests._paths import NOTEBOOKS
from tests.fakes import FakeAws


def run_snapshot(monkeypatch, fake=None):
    fake = fake or FakeAws({"induction/glm-4.7/seed=0/intens--x.yaml": b"x" * 10})
    monkeypatch.setattr(snap, "_s3", lambda: fake)
    assert snap.main() == 0
    (key,) = [k for k in fake.objects if k.endswith("MANIFEST.json")]
    return fake, json.loads(fake.objects[key])


def test_manifest_and_provenance(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot_analysis_data.py", "--dest", "analysis/t"])
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3", raising=False)
    fake, manifest = run_snapshot(monkeypatch)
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
    assert fake.puts == ["analysis/t/provenance/README.md", "analysis/t/MANIFEST.json"]
    assert fake.objects["analysis/t/provenance/README.md"] == (NOTEBOOKS / "README.md").read_bytes()
    assert fake.objects["analysis/t/induction/glm-4.7/seed=0/intens--x.yaml"] == b"x" * 10
    # a rerun copies nothing; a document missing on disk is not claimed as uploaded
    monkeypatch.setattr(snap, "PROVENANCE_DOCS", ("notebooks/no-such-file.md",))
    assert run_snapshot(monkeypatch, fake)[1] == expected | {
        "copied": 0, "skipped_already_present": 1, "provenance_docs": 0, "provenance_keys": []}


def test_the_bucket_follows_smolbench_results_s3(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["snapshot_analysis_data.py", "--dest", "analysis/t"])
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://redirected-bucket/base")
    fake, manifest = run_snapshot(monkeypatch)
    assert manifest["source_bucket"] == "redirected-bucket"
    for operation in ("list_objects_v2", "put_object", "copy_object"):
        assert {c["Bucket"] for c in fake.sent(operation)} == {"redirected-bucket"}
    assert {c["CopySource"]["Bucket"] for c in fake.sent("copy_object")} == {"redirected-bucket"}
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")  # the documented fallback
    assert run_snapshot(monkeypatch)[1]["source_bucket"] == "smolbench-results-414266451290"
