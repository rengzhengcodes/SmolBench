"""What the induction tables (``induction_results.py``) refuse."""

import re

import pytest

from tests._paths import load_by_path


@pytest.fixture(name="mod", scope="module")
def _mod():
    return load_by_path(
        "notebooks/induction/analysis/induction_results.py", "induction_results"
    )


def test_an_unknown_spread_is_refused(mod):
    with pytest.raises(ValueError, match="unknown spread '3sd'"):
        mod.spread_of(0.1, 30, "3sd")


def test_a_model_without_an_arm_is_refused_by_name(mod):
    cells = {("glm-4.7", arm): {0: 0.5, 1: 0.25} for arm in mod.ARMS}
    assert mod.summarise(cells)["glm-4.7"]["n"] == 2
    del cells["glm-4.7", "noise_intens"]
    missing = re.escape("('glm-4.7', 'noise_intens')")
    with pytest.raises(KeyError, match=missing):
        mod.summarise(cells)


@pytest.mark.parametrize(
    "part, key", [("arms", "noise_intens"), ("deltas", "intens-extens")]
)
def test_the_markdown_table_has_no_empty_cell(mod, part, key):
    cells = {("glm-4.7", arm): {0: 0.5, 1: 0.25} for arm in mod.ARMS}
    summary = mod.summarise(cells)
    del summary["glm-4.7"][part][key]
    with pytest.raises(KeyError, match=key):
        mod.markdown_table(summary)
