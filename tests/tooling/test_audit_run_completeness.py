"""Offline contracts for ``audit_run_completeness.py``."""

# Tests read private members of the code under test.
# pylint: disable=protected-access

from types import SimpleNamespace

import pytest

from scripts.results import audit_run_completeness as audit
from smolbench.io.results_store import default_results_uri
from tests._paths import REPO_ROOT as REPO, load_by_path
from tests.fakes import raiser


def _store(default=range(30), short=None) -> SimpleNamespace:
    """``list_seeds`` answers ``short[(model, info)]``, else ``default``.

    Cells land in ``calls``.
    """
    calls = []

    def list_seeds(model, tag, info):
        calls.append((model, tag, info))
        return list((short or {}).get((model, info), default))

    return SimpleNamespace(list_seeds=list_seeds, calls=calls)


def _main(store, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(
        audit, "load_dotenv", lambda *_a, **_kw: None
    )  # keep the real keys.env out
    monkeypatch.setattr(audit, "_induction_store", lambda: store)
    return audit.main([])


def test_the_drivers_grid_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    driver = load_by_path(
        "notebooks/induction/run_study.py",
        "induction_run_study",
        snapshot_env=True,
    )
    assert (len(driver.MODELS), len(driver.INFO_TYPES)) == (21, 4)
    assert (driver.BASE_SEED, driver.N_REPLICATES) == (0, 30)
    store = _store()
    assert _main(store, monkeypatch) == 0
    assert len(store.calls) == 84
    assert store.calls == [
        (m, tag, info)
        for m, tag in driver.MODELS.items()
        for info in driver.INFO_TYPES
    ]


def test_the_drivers_keys_env_is_loaded_before_the_store_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    monkeypatch.setattr(
        audit, "load_dotenv", lambda path, **_kw: events.append(path)
    )
    monkeypatch.setattr(
        audit, "_induction_store", lambda: events.append("store") or _store()
    )
    assert audit.main([]) == 0
    assert events == [REPO / "notebooks" / "induction" / "keys.env", "store"]


def test_the_audit_follows_smolbench_results_s3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMOLBENCH_RESULTS_S3", "s3://redirected-bucket/base")
    store = audit._induction_store()
    assert (store.bucket, store.base_prefix) == ("redirected-bucket", "base")
    assert store.experiment == audit.INDUCTION_EXPERIMENT
    monkeypatch.delenv("SMOLBENCH_RESULTS_S3")
    assert (
        audit._induction_store().bucket == default_results_uri().split("/")[2]
    )


@pytest.mark.parametrize(
    "seeds,line",
    [
        (range(29), "missing seeds [29], unexpected seeds []"),
        (range(31), "missing seeds [], unexpected seeds [30]"),
        ((), f"missing seeds {list(range(30))}, unexpected seeds []"),
    ],
    ids=["missing", "unexpected", "nothing landed"],
)
def test_a_wrong_seed_set_fails_the_audit(
    seeds, line, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    model = audit.roster_keys()[0]
    assert _main(_store(short={(model, "intens"): seeds}), monkeypatch) == 1
    out = capsys.readouterr().out
    assert f"FAULT {model} intens" in out and line in out


def test_a_store_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """A credentials or throttling error must not read as "no seeds landed"."""
    store = SimpleNamespace(list_seeds=raiser(RuntimeError("AccessDenied")))
    with pytest.raises(RuntimeError, match="AccessDenied"):
        _main(store, monkeypatch)


def test_an_empty_grid_is_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audit, "roster_keys", lambda: ())
    assert _main(_store(), monkeypatch) == 1
