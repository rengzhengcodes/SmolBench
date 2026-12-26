"""The committed study configuration, and the rejection of malformed ones."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

import re
import tomllib
from pathlib import Path

import pytest

from smolbench.common import study_config as sc
from smolbench.hosting import lifecycle as ec2
from smolbench.serving.vllm import EC2_DEPLOY_SPECS
from smolbench.io.results_store import default_results_uri
from tests._paths import REPO_ROOT

GOOD_TOML = """
[results]
bucket = "b"
region = "r"
base_prefix = ""
[fleet]
regions = ["us-east-1"]
tag_prefix = "scaling-"
standalone_tag = "induction-scaling"
[roster.families]
fam = ["a", "b"]
[roster.tags]
a = "a_tag"
b = "b_tag"
[study]
n_replicates = 30
base_seed = 0
n_harmonics = 9
[analysis]
seed = 0
alpha = 0.05
power_targets = [0.80, 0.90]
equivalence_deltas = [0.10, 0.15, 0.20]
"""


def test_the_committed_config_is_the_studys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bucket, fleet and roster are pinned.

    No environment variable changes them.
    """
    config = sc.load_study_config()
    assert config.results == sc.ResultsConfig(
        "smolbench-results-414266451290", "us-west-2", ""
    )
    assert default_results_uri() == "s3://smolbench-results-414266451290"
    regions = ("us-east-1", "us-east-2", "us-west-2")
    assert config.fleet == sc.FleetConfig(
        regions, "scaling-", "induction-scaling"
    )
    assert ec2._DEFAULT_REGIONS == ",".join(
        dict.fromkeys((ec2.AWS_REGION, *regions))
    )
    assert set(regions) <= set(ec2.EC2_REGIONS)
    # Every deploy spec but the smoke entry is a rung: seven families of three,
    # flattened in order.
    keys, families = sc.roster_keys(), config.roster.families
    assert len(keys) == 21 and set(keys) == set(EC2_DEPLOY_SPECS) - {
        "qwen2.5-1.5b"
    }
    assert [len(rungs) for rungs in families.values()] == [3] * 7
    assert keys == tuple(key for rungs in families.values() for key in rungs)
    assert len({sc.tag_for(key) for key in keys}) == 21
    with pytest.raises(KeyError):
        sc.tag_for("not-a-checkpoint")
    monkeypatch.setenv("EC2_REGIONS", "eu-west-1")
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://somebody-elses-bucket")
    assert sc._load_cached.__wrapped__(sc._DEFAULT_CONFIG_PATH) == config
    # A non-editable install must ship the file.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    assert (
        "*.toml"
        in pyproject["tool"]["setuptools"]["package-data"]["smolbench.common"]
    )


def test_a_well_formed_file_loads_once_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "study_config.toml"
    path.write_text(GOOD_TOML)
    config = sc.load_study_config(path)
    assert config.results.bucket == "b"
    assert (config.roster.families["fam"], config.roster.tags["b"]) == (
        ("a", "b"),
        "b_tag",
    )
    assert config.roster.n_rungs == 2
    assert config.study == sc.StudyParams(
        n_replicates=30, base_seed=0, n_harmonics=9
    )
    assert config.analysis == sc.AnalysisParams(
        seed=0,
        alpha=0.05,
        power_targets=(0.80, 0.90),
        equivalence_deltas=(0.10, 0.15, 0.20),
    )
    # Equivalent paths share the cached object; None names the committed file.
    monkeypatch.chdir(tmp_path)
    assert sc.load_study_config(Path("study_config.toml")) is config
    assert sc.load_study_config(None) is sc.load_study_config()


@pytest.mark.parametrize(
    "expected, edits",
    [
        ("fleet", {"[fleet]": "[fleet_typo]"}),
        ("tag_prefix", {'tag_prefix = "scaling-"\n': ""}),
        (
            "c",
            {'fam = ["a", "b"]': 'fam = ["a", "c"]'},
        ),  # a family checkpoint needs a tag
        (
            "z",
            {'b = "b_tag"': 'b = "b_tag"\nz = "z_tag"'},
        ),  # every tag needs a family checkpoint
        (
            "a_tag",
            {'b = "b_tag"': 'b = "a_tag"'},
        ),  # colliding tags would share results directories
        (
            "unequal rung counts",
            {
                'fam = ["a", "b"]': 'fam = ["a", "b"]\nsolo = ["c"]',
                'b = "b_tag"': 'b = "b_tag"\nc = "c_tag"',
            },
        ),
        (
            "more than one",
            {
                'fam = ["a", "b"]': 'fam = ["a", "b"]\nother = ["b", "c"]',
                'b = "b_tag"': 'b = "b_tag"\nc = "c_tag"',
            },
        ),
        (
            "at least two rungs",
            {'fam = ["a", "b"]': 'fam = ["a"]', 'b = "b_tag"\n': ""},
        ),
        (
            "no family",
            {
                'fam = ["a", "b"]\n': "",
                'a = "a_tag"\n': "",
                'b = "b_tag"\n': "",
            },
        ),
        ("n_replicates", {"n_replicates = 30": "n_replicates = 0"}),
        ("seed", {"seed = 0\nalpha": "seed = -1\nalpha"}),
        (
            "seed",
            {"seed = 0\nalpha": "seed = true\nalpha"},
        ),  # ``true`` is a typo, not a seed
        ("base_seed", {"base_seed = 0": "base_seed = -1"}),
        ("alpha", {"alpha = 0.05": "alpha = 1.5"}),
        ("power_targets", {"[0.80, 0.90]": "[0.90, 0.80]"}),  # levels ascend
        ("in (0, 1)", {"[0.10, 0.15, 0.20]": "[0.10, 1.5]"}),
        ("equivalence_deltas", {"[0.10, 0.15, 0.20]": "[]"}),
        (
            "exactly two",
            {"[0.80, 0.90]": "[0.80]"},
        ),  # the sizing tables print two power columns
    ],
)
def test_a_malformed_config_raises_naming_the_defect(
    tmp_path: Path, expected: str, edits: dict[str, str]
) -> None:
    text = GOOD_TOML
    for old, new in edits.items():
        text = text.replace(old, new)
    path = tmp_path / "study_config.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match=re.escape(expected)):
        sc.load_study_config(path)
