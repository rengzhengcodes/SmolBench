"""Test result-file round trips through the safe plain-dict format."""

import dataclasses
from datetime import datetime, timezone

import pytest

from smolbench.common import Mark, Marks
from smolbench.common.quiz import COMPLIANT
from smolbench.io.result_files import (
    marks_from_yaml,
    marks_to_yaml,
    read_marks,
    write_marks,
    yaml_loads,
)

LINE = "word " * 19
#: What PyYAML 6.0.3 wrote for the marks of the test below.
PYYAML_BYTES = (
    r"""date: 2026-07-01 12:00:00.000005+00:00
marks:
-   answer: '1:30'
    compliance: '~'
    query: word word word word word word word word word word word word word """
    r"""word word
        word word word word end
    reasoning: "\L \xE9word word word word word word word word word word """
    r"""word word\
        \ word word word word word word word # x"
    response: 'it''s:

        two'
    score: null
model: 1e3
regraded_from: null
server_config:
    ? ''
    :   - []
        - {}
        - y
        - 1.0e-05
    'yes': '010'
"""
)


def test_marks_round_trip_through_safe_yaml(tmp_path):
    marks = Marks(
        model="stub-model",
        date=datetime(2026, 7, 1, tzinfo=timezone.utc),
        marks=(
            Mark(
                query="q1",
                answer=7,
                response="7",
                score=1,
                compliance=COMPLIANT,
                reasoning="think\nlines",
            ),
            Mark(
                query="q2",
                answer=True,
                response="banana",
                score=None,
                compliance="empty",
            ),
            Mark(
                query="q3",
                answer=1,
                response="1 2",
                score=None,
                compliance="multiple-values",
            ),
        ),
    )
    assert marks.noncompliant == 2  # every label but COMPLIANT counts
    out = tmp_path / "rep_1.yaml"
    write_marks(marks, out)
    text = out.read_text()
    assert (
        "!!python/object" not in text
    )  # such a tag would force readers onto yaml.unsafe_load
    assert (
        "compliance: compliant" in text
    )  # a written label, not an overloaded None
    # Raw bytes: read_text would turn CRLF line ends back into LF.
    assert out.read_bytes() == marks_to_yaml(marks).encode()
    assert read_marks(out) == marks_from_yaml(text) == marks
    assert marks.server_config is marks_from_yaml(text).server_config is None
    stamped = dataclasses.replace(
        marks, server_config={"instance_type": "p6-b200.48xlarge", "tp": 8}
    )
    loaded = marks_from_yaml(marks_to_yaml(stamped))
    assert loaded.server_config == stamped.server_config
    assert loaded == stamped


def test_the_stored_format_is_the_one_pyyaml_wrote():
    """Folding, quoting and spacing where ruamel.yaml's own defaults differ."""
    marks = Marks(
        model="1e3",
        date=datetime(2026, 7, 1, 12, 0, 0, 5, timezone.utc),
        marks=(
            Mark(
                query=LINE + "end",
                answer="1:30",
                response="it's:\ntwo",
                score=None,
                compliance="~",
                reasoning=f"\u2028 \xe9{LINE}# x",
            ),
        ),
        server_config={"": [[], {}, "y", 1e-05], "yes": "010"},
    )
    assert marks_to_yaml(marks) == PYYAML_BYTES
    assert marks_from_yaml(PYYAML_BYTES) == marks


@pytest.mark.parametrize(
    "text, value",
    [
        ("1e3", "1e3"),
        ("0o17", "0o17"),
        ("y", "y"),
        ("yes", True),
        ("010", 8),
        ("1_000", 1000),
        ("1:30", 90),
        ("~", None),
        (".inf", float("inf")),
        (
            "2026-07-01T12:00:00.1234567+00:00",
            datetime(2026, 7, 1, 12, 0, 0, 123456, timezone.utc),
        ),
    ],
)
def test_plain_scalars_have_the_types_pyyaml_gave_them(text, value):
    assert repr(yaml_loads(f"k: {text}")) == repr({"k": value})
