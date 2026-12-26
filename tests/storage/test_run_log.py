"""The raw S3 run log: text in, bytes out, whatever the text holds."""

import pytest

from smolbench.storage.results import S3RunLog, survivors

RUN = "team/base/induction/m/seed=3/intens--v2--{}"


def test_runs_and_markers_are_text_under_their_keys(fake_s3):
    log = S3RunLog("b", "team/base", "induction", "us-west-2")
    keys = [
        log.write_run("m", 3, "intens--v2", stamp, f"not yaml: {stamp}")
        for stamp in ("T2", "T1")
    ]
    assert keys == [RUN.format("T2.yaml"), RUN.format("T1.yaml")]
    assert log.write_marker("m", 3, "intens--v2", "T1", "why") == RUN.format(
        "T1.superseded"
    )
    assert fake_s3.objects[RUN.format("T1.superseded")] == b"why"
    runs, markers = cell = log.cell("m", 3, "intens--v2")
    assert (
        sorted(runs) == ["T1", "T2"]
        and markers == {"T1"}
        and survivors(cell) == ["T2"]
    )
    key, etag = runs["T2"]
    assert log.read(key) == b"not yaml: T2" and etag
    # A caller with many reads shares one client; every other operation builds
    # its own.
    built = len(fake_s3.sent("fresh_client"))
    assert log.read(key, client=fake_s3) == b"not yaml: T2"
    assert len(fake_s3.sent("fresh_client")) == built == 5
    assert log.cell("m", 4, "intens--v2") == ({}, set())


def test_a_log_without_a_prefix_is_refused():
    with pytest.raises(ValueError, match="ENTIRE bucket"):
        S3RunLog("b", "", "")
