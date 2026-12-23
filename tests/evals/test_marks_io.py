"""Test result-file round trips through the safe plain-dict format."""

import dataclasses
from datetime import datetime, timezone

import yaml

from smolbench.evals import Mark, Marks
from smolbench.evals.quiz import COMPLIANT


def test_marks_round_trip_through_safe_yaml(tmp_path):
    marks = Marks(model="stub-model", date=datetime(2026, 7, 1, tzinfo=timezone.utc), marks=(
        Mark(query="q1", answer=7, response="7", score=1, compliance=COMPLIANT, reasoning="think\nlines"),
        Mark(query="q2", answer=True, response="banana", score=None, compliance="empty"),
        Mark(query="q3", answer=1, response="1 2", score=None, compliance="multiple-values"),
    ))
    assert marks.noncompliant == 2  # every label but COMPLIANT counts
    out = tmp_path / "rep_1.yaml"
    marks.dump(out)
    text = out.read_text()
    yaml.safe_load(text)
    assert "!!python/object" not in text  # such a tag would force readers onto yaml.unsafe_load
    assert "compliance: compliant" in text  # a written label, not an overloaded None
    assert marks.dumps() == text
    assert Marks.load(out) == Marks.loads(text) == marks
    assert marks.server_config is Marks.loads(text).server_config is None
    stamped = dataclasses.replace(marks, server_config={"instance_type": "p6-b200.48xlarge", "tp": 8})
    loaded = Marks.loads(stamped.dumps())
    assert loaded.server_config == stamped.server_config
    assert loaded == stamped
